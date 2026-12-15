"""Converts local sources with Genie Migrate, through its migration projects in the workspace."""

import logging
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import AlreadyExists, DatabricksError, ResourceAlreadyExists
from databricks.sdk.service.geniemigrate import (
    ConversionRun,
    ConversionRunState,
    ConvertProjectFilesOperation,
    DestinationKind,
    FileStatus,
    Location,
    Project,
    ProjectConfig,
    ProjectFile,
    SkillSelection,
    SkillSelectionMode,
    SourceDialect,
    SourceFileRef,
    TargetFramework,
    WorkspaceLocation,
)
from databricks.sdk.service.workspace import ImportFormat

from databricks.labs.lakebridge.transpiler.genie_migrate.outputs import ConvertedFile, OutputWriter
from databricks.labs.lakebridge.transpiler.genie_migrate.sources import SourceFiles
from databricks.labs.lakebridge.transpiler.transpile_status import ErrorKind, ErrorSeverity, TranspileError

logger = logging.getLogger(__name__)

GENIE_MIGRATE_TRANSPILER = "genie-migrate"
"""The `--transpiler` value that selects Genie Migrate."""


class _SourceChoice(NamedTuple):
    dialect: SourceDialect
    label: str
    """The name the project is named with."""


class _TargetChoice(NamedTuple):
    framework: TargetFramework
    label: str
    """The name the project is named with."""


SOURCE_DIALECTS: dict[str, _SourceChoice] = {
    "bigquery": _SourceChoice(SourceDialect.SOURCE_DIALECT_BIGQUERY, "BigQuery"),
    "mssql": _SourceChoice(SourceDialect.SOURCE_DIALECT_T_SQL, "T-SQL"),
    "oracle": _SourceChoice(SourceDialect.SOURCE_DIALECT_ORACLE, "Oracle"),
    "redshift": _SourceChoice(SourceDialect.SOURCE_DIALECT_REDSHIFT, "Redshift"),
    "snowflake": _SourceChoice(SourceDialect.SOURCE_DIALECT_SNOWFLAKE, "Snowflake"),
    "synapse": _SourceChoice(SourceDialect.SOURCE_DIALECT_T_SQL, "T-SQL"),
    "teradata": _SourceChoice(SourceDialect.SOURCE_DIALECT_TERADATA, "Teradata"),
}
"""The `--source-dialect` values Genie Migrate takes."""

TARGET_TECHNOLOGIES: dict[str, _TargetChoice] = {
    "SPARKSQL": _TargetChoice(TargetFramework.TARGET_FRAMEWORK_SQL, "DBSQL"),
    "PYSPARK": _TargetChoice(TargetFramework.TARGET_FRAMEWORK_PYSPARK, "Notebooks"),
}
"""The `--target-technology` values: Databricks SQL queries, or notebooks."""

FILES_PER_ADD = 1000
"""The most files one `files:add` request takes."""
FILES_PER_RUN = 500
"""The most files one conversion run takes."""
HTTP_TIMEOUT_SECONDS = 900
"""The HTTP timeout of the converter's client: uploading the sources and downloading the outputs can take minutes, past
the SDK's default of 60 seconds."""
POLL_SECONDS = 15
"""How often to check on a conversion run."""

_FINISHED = frozenset(
    {
        FileStatus.FILE_STATUS_SUCCESS,
        FileStatus.FILE_STATUS_PARTIAL_SUCCESS,
        FileStatus.FILE_STATUS_ERROR,
        FileStatus.FILE_STATUS_REVIEWED,
    }
)
_CONVERTED = frozenset(
    {FileStatus.FILE_STATUS_SUCCESS, FileStatus.FILE_STATUS_PARTIAL_SUCCESS, FileStatus.FILE_STATUS_REVIEWED}
)


class GenieMigrateError(Exception):
    """The conversion couldn't run to the end; the message says what happened and where to follow up."""


@dataclass
class GenieMigrateResult:
    summary: dict[str, int | str | None]
    """The `transpile` summary: the same keys as the installed transpilers report."""
    error: str | None = None
    """Why the conversion didn't run to the end, if it didn't; the summary covers what it did."""
    outputs: dict[PurePosixPath, Path] = field(default_factory=dict)
    """The local output written for each source."""
    project: str = ""
    """The migration project, `projects/<id>`."""
    run_folder: str = ""
    """The workspace folder holding the project, the uploaded sources and the converted files."""


@dataclass(frozen=True)
class _SourceResult:
    """A source's result, from its project file."""

    source: PurePosixPath
    status: str
    destination: str | None
    kind: DestinationKind | None
    error: str | None
    converted: bool


class GenieMigrateConverter:
    """Uploads the sources to the user's workspace, converts them in a new migration project, and writes the results.

    Each conversion gets its own run folder, `/Users/<user>/migrations/<dialect>/run_<timestamp>`, holding the project,
    the uploaded sources (`src/`) and the converted files (`converted/`). Runs convert up to `FILES_PER_RUN` files, one
    after another, each naming its files.

    A failed workspace call raises an `OSError`: the SDK's errors, network errors, timeouts and a failed token refresh
    all are one.
    """

    def __init__(
        self,
        ws: WorkspaceClient,
        *,
        poll_seconds: float = POLL_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """`ws` needs an HTTP timeout of `HTTP_TIMEOUT_SECONDS`, for the upload and the download."""
        self._ws = ws
        self._poll_seconds = poll_seconds
        self._sleep = sleep
        self._now = now

    def convert(
        self,
        *,
        sources: SourceFiles,
        source_dialect: str,
        target_technology: str,
        user_name: str,
        output_folder: Path,
        error_path: Path | None,
        skill_paths: Sequence[str] = (),
    ) -> GenieMigrateResult:
        started = self._now()
        source = SOURCE_DIALECTS[source_dialect]
        target = TARGET_TECHNOLOGIES[target_technology]
        run = self._run_folder(user_name, source_dialect, started)
        folder_id = self._prepare_run_folder(run)
        project = self._create_project(run, folder_id, source, target)
        url = self._project_url(project)
        self._upload(sources, run, project)
        names = self._add_files(sources, run, project)
        logger.info(f"Converting {_files(len(names))}…")
        error = None
        try:
            self._convert(project, names, list(skill_paths))
        except GenieMigrateError as err:
            error = f"{err} The project: {url}"
        except KeyboardInterrupt as err:
            msg = f"Stopped waiting. The conversion keeps running in the project: {url}"
            raise GenieMigrateError(msg) from err
        try:
            files = list(self._ws.genie_migrate.list_files(project))
        except OSError as err:
            msg = f"Could not read the conversion's results ({err}). The converted files are in the project: {url}"
            raise GenieMigrateError(msg) from err
        result = self._results(run, url, files, sources.root, output_folder, error_path, error, started)
        result.project, result.run_folder = project, run
        return result

    @staticmethod
    def _run_folder(user_name: str, source_dialect: str, started: datetime) -> str:
        timestamp = started.strftime("%Y-%m-%d_%H%M%S")
        return f"/Users/{user_name}/migrations/{source_dialect}/run_{timestamp}"

    def _prepare_run_folder(self, run: str) -> int:
        try:
            self._ws.workspace.mkdirs(f"{run}/converted")
            folder_id = self._ws.workspace.get_status(run).object_id
        except OSError as err:
            raise GenieMigrateError(f"Could not create the run folder {run}: {err}") from err
        assert folder_id is not None, "The workspace returns an object id for an existing folder."
        return folder_id

    def _create_project(self, run: str, folder_id: int, source: _SourceChoice, target: _TargetChoice) -> str:
        destination = Location(workspace=WorkspaceLocation(path=f"{run}/converted"))
        config = ProjectConfig(
            source_dialect=source.dialect, target_framework=target.framework, destination_location=destination
        )
        display_name = f"Migration Project - {source.label} to {target.label}"
        project = Project(display_name=display_name, folder=f"folders/{folder_id}", project_config=config)
        try:
            created = self._ws.genie_migrate.create(project)
        except OSError as err:
            raise GenieMigrateError(f"Could not create the migration project: {err}") from err
        assert created.name, "The API returns the created project's name."
        logger.debug(f"Created the migration project {created.name} in {run}")
        return created.name

    def _project_url(self, project: str) -> str:
        host = (self._ws.config.host or "").rstrip("/")
        project_id = project.removeprefix("projects/")
        return f"{host}/editor/migrations/{project_id}"

    def _upload(self, sources: SourceFiles, run: str, project: str) -> None:
        logger.info(f"Uploading {_files(len(sources.relative_paths))}…")
        archive = sources.archive("src")
        try:
            # Imported as `src.zip` with format AUTO, the workspace expands the archive into `src/`.
            self._ws.workspace.upload(f"{run}/src.zip", archive, format=ImportFormat.AUTO)
        except OSError as err:
            self._delete_project(project)
            raise GenieMigrateError(f"Could not upload the sources: {err}") from err

    def _add_files(self, sources: SourceFiles, run: str, project: str) -> list[str]:
        """Adds the uploaded sources to the project; returns their project file names."""
        paths = [f"{run}/src/{path}" for path in sources.relative_paths]
        names: list[str] = []
        try:
            for start in range(0, len(paths), FILES_PER_ADD):
                batch = paths[start : start + FILES_PER_ADD]
                refs = [SourceFileRef(workspace=WorkspaceLocation(path=path)) for path in batch]
                response = self._ws.genie_migrate.add_files(project, refs)
                names.extend(file.name for file in response.files or [] if file.name)
        except OSError as err:
            self._delete_project(project)
            raise GenieMigrateError(f"Could not add the sources to the migration project: {err}") from err
        return names

    def _convert(self, project: str, names: list[str], skill_paths: list[str]) -> None:
        """Converts the files in runs of up to `FILES_PER_RUN`, one after another, each naming its files."""
        # Without `--skills`, the conversion discovers skills itself; with it, it uses only those.
        skills = SkillSelection(mode=SkillSelectionMode.EXPLICIT, paths=skill_paths) if skill_paths else None
        runs = math.ceil(len(names) / FILES_PER_RUN)
        converted = 0
        for number, start in enumerate(range(0, len(names), FILES_PER_RUN), start=1):
            batch = names[start : start + FILES_PER_RUN]
            operation = self._start_run(project, batch, skills)
            run = self._wait(operation, number, runs, converted, len(names))
            self._check_run(run, number)
            converted += _converted(run)

    def _start_run(self, project: str, names: list[str], skills: SkillSelection | None) -> ConvertProjectFilesOperation:
        try:
            return self._ws.genie_migrate.convert_project_files(parent=project, names=names, skill_selection=skills)
        except (AlreadyExists, ResourceAlreadyExists) as err:
            # A project runs one conversion at a time, and the active one isn't this command's to follow.
            msg = f"A conversion run is already active in the project, so another can't start yet ({err})."
            raise GenieMigrateError(msg) from err
        except OSError as err:
            raise GenieMigrateError(f"Could not start a conversion run: {err}") from err

    def _wait(
        self, operation: ConvertProjectFilesOperation, number: int, runs: int, before: int, total: int
    ) -> ConversionRun | None:
        """Waits for the run, logging how many files are converted across the runs; `wait()` would say nothing until it
        ends. `before` is how many earlier runs converted, `total` how many files all the runs convert."""
        logged = before
        try:
            while not operation.done():
                current = operation.metadata()
                logged = _log_converted(current, before, total, logged)
                self._sleep(self._poll_seconds)
        except OSError as err:
            raise GenieMigrateError(f"Could not check on the conversion ({err}).") from err
        run = operation.metadata()
        _log_converted(run, before, total, logged)
        state = run.state.value.removeprefix("CONVERSION_RUN_STATE_") if run and run.state else "UNKNOWN"
        logger.debug(f"Conversion run {number} of {runs} ended {state}.")
        return run

    @staticmethod
    def _check_run(run: ConversionRun | None, number: int) -> None:
        """Fails unless the run completed and finished at least one file."""
        state = run.state if run else None
        if state == ConversionRunState.CONVERSION_RUN_STATE_COMPLETED:
            assert run is not None
            if not any(file.status in _FINISHED for file in run.files or []):
                raise GenieMigrateError(f"Conversion run {number} finished without converting any file.")
            return
        if state == ConversionRunState.CONVERSION_RUN_STATE_FAILED:
            assert run is not None
            reason = f" ({run.error_code.value})" if run.error_code else ""
            raise GenieMigrateError(f"Conversion run {number} failed{reason}.")
        if state == ConversionRunState.CONVERSION_RUN_STATE_CANCELLED:
            raise GenieMigrateError(f"Conversion run {number} was cancelled.")
        raise GenieMigrateError(f"Conversion run {number} ended in an unknown state.")

    def _results(
        self,
        run: str,
        url: str,
        files: list[ProjectFile],
        root: Path,
        output_folder: Path,
        error_path: Path | None,
        error: str | None,
        started: datetime,
    ) -> GenieMigrateResult:
        src_prefix = f"{run}/src/"
        results = [_source_result(file, src_prefix) for file in files]
        results.sort(key=lambda result: result.source)
        converted = [
            ConvertedFile(result.source, result.destination, result.kind)
            for result in results
            if result.converted and result.destination
        ]
        writer = OutputWriter(self._ws, output_folder)
        outputs, write_errors = writer.write(f"{run}/converted", converted)
        failed = _report(results, outputs, root)
        error_log_file = None
        if failed and error_path is not None:
            with error_path.open("a", encoding="utf-8") as errors:
                errors.writelines(f"{err}\n" for err in failed)
            error_log_file = str(error_path)
        for write_error in write_errors:
            logger.error(write_error)
        if write_errors and error is None:
            error = f"Some converted files couldn't be written locally; they're in the project: {url}"
        if failed or error:
            logger.info(f"The migration project: {url}")
        else:
            elapsed = self._now() - started
            logger.info(_finished(len(results), elapsed, url))
        summary: dict[str, int | str | None] = {
            "total_files_processed": len(results),
            "total_queries_processed": len(outputs),
            "analysis_error_count": 0,
            "parsing_error_count": 0,
            "validation_error_count": 0,
            "generation_error_count": len(failed),
            "error_log_file": error_log_file,
        }
        return GenieMigrateResult(summary, error, outputs)

    def _delete_project(self, project: str) -> None:
        try:
            self._ws.genie_migrate.delete(project)
        except DatabricksError as err:
            logger.warning(f"Could not delete the migration project {project}: {err}")


def _converted(run: ConversionRun | None) -> int:
    """How many of a run's files are converted."""
    files = run.files if run and run.files else []
    return sum(1 for file in files if file.status in _CONVERTED)


def _log_converted(run: ConversionRun | None, before: int, total: int, logged: int) -> int:
    """Logs how many files are converted across the runs, if it isn't the `logged` count; returns the count."""
    converted = before + _converted(run)
    if converted != logged:
        logger.info(f"{converted} of {total} files converted")
    return converted


def _files(count: int) -> str:
    return "1 file" if count == 1 else f"{count} files"


def _duration(elapsed: timedelta) -> str:
    """`1h 5m`, `1m 21s` or `45s`."""
    minutes, seconds = divmod(int(elapsed.total_seconds()), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _finished(files: int, elapsed: timedelta, url: str) -> str:
    """What a conversion that converted every file ends with: where to review the converted code."""
    return (
        f"✓ Conversion finished · {_files(files)} · {_duration(elapsed)}\n\n"
        f"Open your migration project:\n{url}\n\n"
        "Review the converted code there, then run data validation."
    )


def _source_result(file: ProjectFile, src_prefix: str) -> _SourceResult:
    """A project file's result; the project returns each source path as it was added."""
    source = file.source.workspace.path if file.source and file.source.workspace else None
    relative = (source or "").removeprefix(src_prefix)
    destination = file.destination.workspace.path if file.destination and file.destination.workspace else None
    status = file.status.value.removeprefix("FILE_STATUS_") if file.status else "NOT_CONVERTED"
    converted = file.status in _CONVERTED and destination is not None
    return _SourceResult(
        PurePosixPath(relative), status, destination, file.destination_kind, file.error_message, converted
    )


def _report(results: Sequence[_SourceResult], outputs: dict[PurePosixPath, Path], root: Path) -> list[TranspileError]:
    """Logs each source's result; returns the sources that weren't converted, as errors."""
    failed = []
    for result in results:
        if result.source in outputs:
            logger.debug(f"{result.source}: {result.status}, written to {outputs[result.source]}")
        elif result.converted:
            logger.warning(f"{result.source}: {result.status}, but its output couldn't be written locally")
        else:
            message = result.error or "The file wasn't converted."
            logger.warning(f"{result.source}: {result.status}: {message}")
            source_path = root / result.source
            error = TranspileError(
                "GENIE_MIGRATE_CONVERSION", ErrorKind.GENERATION, ErrorSeverity.ERROR, source_path, message
            )
            failed.append(error)
    return failed


def validate_skill_paths(skills: str) -> list[str]:
    """The `--skills` value, a comma-separated list of workspace skill folders; Genie Migrate checks the paths."""
    paths = [path.strip() for path in skills.split(",") if path.strip()]
    if not paths:
        raise ValueError("Invalid value for '--skills': no skill folder given.")
    return paths
