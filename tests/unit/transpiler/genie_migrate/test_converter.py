import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from unittest.mock import call, create_autospec

import pytest
import requests
from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import (
    AlreadyExists,
    BadRequest,
    DatabricksError,
    InternalError,
    InvalidParameterValue,
    NotFound,
    PermissionDenied,
)
from databricks.sdk.service.geniemigrate import (
    AddProjectFilesResponse,
    ConversionRun,
    ConversionRunErrorCode,
    ConversionRunFile,
    ConversionRunState,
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
from databricks.sdk.service.workspace import ExportFormat, ImportFormat, ObjectInfo

from databricks.labs.lakebridge.transpiler.genie_migrate import converter as converter_module
from databricks.labs.lakebridge.transpiler.genie_migrate.converter import GenieMigrateConverter, GenieMigrateError
from databricks.labs.lakebridge.transpiler.genie_migrate.sources import SourceFiles

USER = "someone@example.com"
RUN = f"/Users/{USER}/migrations/snowflake/run_2026-11-26_093000"
PROJECT = "projects/7"
URL = "https://example.cloud.databricks.com/editor/migrations/7"
NOTEBOOK = DestinationKind.DESTINATION_KIND_NOTEBOOK
ACTIVE = ConversionRunState.CONVERSION_RUN_STATE_ACTIVE
COMPLETED = ConversionRunState.CONVERSION_RUN_STATE_COMPLETED


class FakeOperation:
    """A conversion run's operation: each `done()` moves to the next state, as re-fetching it would."""

    def __init__(self, *states: ConversionRun) -> None:
        self._states = list(states)
        self._current = 0

    def done(self) -> bool:
        if self._current < len(self._states) - 1:
            self._current += 1
        return self._current == len(self._states) - 1

    def metadata(self) -> ConversionRun:
        return self._states[self._current]


class FailingOperation(FakeOperation):
    """An operation whose status checks fail."""

    def __init__(self, error: OSError, *states: ConversionRun) -> None:
        super().__init__(*states)
        self._error = error

    def done(self) -> bool:
        raise self._error


def _run(state: ConversionRunState, *statuses: FileStatus, error_code: ConversionRunErrorCode | None = None):
    files = [ConversionRunFile(name=f"{PROJECT}/files/{i}", status=status) for i, status in enumerate(statuses)]
    return ConversionRun(project=PROJECT, state=state, files=files, error_code=error_code)


def _completed_operation(*statuses: FileStatus) -> FakeOperation:
    queued = [FileStatus.FILE_STATUS_QUEUED for _ in statuses]
    return FakeOperation(_run(ACTIVE, *queued), _run(COMPLETED, *statuses))


def _added_files(project: str, refs: list[SourceFileRef]) -> AddProjectFilesResponse:
    """What files:add returns: a project file for each source."""
    files = []
    for ref in refs:
        assert ref.workspace and ref.workspace.path
        source = ref.workspace.path.split("/src/", 1)[1]
        files.append(ProjectFile(name=f"{project}/files/{source}"))
    return AddProjectFilesResponse(files=files)


def _project_file(
    source: str,
    status: FileStatus | None,
    destination: str | None = None,
    kind: DestinationKind | None = None,
    error_message: str | None = None,
) -> ProjectFile:
    return ProjectFile(
        name=f"{PROJECT}/files/{source}",
        source=Location(workspace=WorkspaceLocation(path=f"{RUN}/src/{source}")),
        destination=Location(workspace=WorkspaceLocation(path=destination)) if destination else None,
        destination_kind=kind,
        status=status,
        error_message=error_message,
    )


def _folder(**entries: str) -> io.BytesIO:
    """What downloading the converted folder streams: a zip of its entries."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(f"converted/{name}", content)
    return io.BytesIO(buffer.getvalue())


@pytest.fixture(name="ws")
def fixture_ws() -> WorkspaceClient:
    workspace = create_autospec(WorkspaceClient)
    workspace.config.host = "https://example.cloud.databricks.com/"
    workspace.workspace.get_status.return_value = ObjectInfo(path=RUN, object_id=42)
    workspace.genie_migrate.create.return_value = Project(
        name=PROJECT,
        display_name="ignored",
        project_config=ProjectConfig(
            source_dialect=SourceDialect.SOURCE_DIALECT_SNOWFLAKE,
            target_framework=TargetFramework.TARGET_FRAMEWORK_PYSPARK,
        ),
    )
    workspace.genie_migrate.add_files.side_effect = _added_files
    workspace.genie_migrate.list_files.return_value = []
    return workspace


@pytest.fixture(name="sources")
def fixture_sources(tmp_path: Path) -> SourceFiles:
    root = tmp_path / "input"
    for path in ("customers.sql", "nested/orders.sql"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("SELECT 1;\n")
    return SourceFiles.collect(root)


def _converter(ws: WorkspaceClient) -> GenieMigrateConverter:
    now = datetime(2026, 11, 26, 9, 30, tzinfo=timezone.utc)
    return GenieMigrateConverter(ws, sleep=lambda _: None, now=lambda: now)


def _convert(converter: GenieMigrateConverter, sources: SourceFiles, tmp_path: Path, target="PYSPARK", **kwargs):
    return converter.convert(
        sources=sources,
        source_dialect="snowflake",
        target_technology=target,
        user_name=USER,
        output_folder=tmp_path / "output",
        error_path=kwargs.pop("error_path", None),
        **kwargs,
    )


def test_converts_the_sources_and_writes_each_notebook_flat(ws, sources, tmp_path: Path, caplog) -> None:
    run = _completed_operation(FileStatus.FILE_STATUS_SUCCESS, FileStatus.FILE_STATUS_PARTIAL_SUCCESS)
    ws.genie_migrate.convert_project_files.side_effect = [run]
    ws.genie_migrate.list_files.return_value = [
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_PARTIAL_SUCCESS, f"{RUN}/converted/orders", NOTEBOOK),
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK),
    ]
    ws.workspace.download.return_value = _folder(**{"customers.py": "# c", "orders.py": "# o"})
    times = iter(
        [datetime(2026, 11, 26, 9, 30, tzinfo=timezone.utc), datetime(2026, 11, 26, 9, 31, 21, tzinfo=timezone.utc)]
    )
    converter = GenieMigrateConverter(ws, sleep=lambda _: None, now=lambda: next(times))

    with caplog.at_level(logging.INFO):
        result = _convert(converter, sources, tmp_path, skill_paths=["/Workspace/skills/style"])

    output = tmp_path / "output"
    assert (output / "customers.py").read_text() == "# c"
    assert (output / "orders.py").read_text() == "# o"
    assert result.error is None
    assert result.summary == {
        "total_files_processed": 2,
        "total_queries_processed": 2,
        "analysis_error_count": 0,
        "parsing_error_count": 0,
        "validation_error_count": 0,
        "generation_error_count": 0,
        "error_log_file": None,
    }
    ws.workspace.mkdirs.assert_called_once_with(f"{RUN}/converted")
    ws.genie_migrate.create.assert_called_once_with(
        Project(
            display_name="Migration Project - Snowflake to Notebooks",
            folder="folders/42",
            project_config=ProjectConfig(
                source_dialect=SourceDialect.SOURCE_DIALECT_SNOWFLAKE,
                target_framework=TargetFramework.TARGET_FRAMEWORK_PYSPARK,
                destination_location=Location(workspace=WorkspaceLocation(path=f"{RUN}/converted")),
            ),
        )
    )
    path, archive = ws.workspace.upload.call_args.args
    assert (path, ws.workspace.upload.call_args.kwargs) == (f"{RUN}/src.zip", {"format": ImportFormat.AUTO})
    with zipfile.ZipFile(io.BytesIO(archive)) as uploaded:
        assert uploaded.namelist() == ["src/customers.sql", "src/nested/", "src/nested/orders.sql"]
    ws.genie_migrate.add_files.assert_called_once_with(
        PROJECT,
        [
            SourceFileRef(workspace=WorkspaceLocation(path=f"{RUN}/src/customers.sql")),
            SourceFileRef(workspace=WorkspaceLocation(path=f"{RUN}/src/nested/orders.sql")),
        ],
    )
    names = [f"{PROJECT}/files/customers.sql", f"{PROJECT}/files/nested/orders.sql"]
    skills = SkillSelection(mode=SkillSelectionMode.EXPLICIT, paths=["/Workspace/skills/style"])
    assert ws.genie_migrate.convert_project_files.call_args_list == [
        call(parent=PROJECT, names=names, skill_selection=skills)
    ]
    ws.workspace.download.assert_called_once_with(f"{RUN}/converted", format=ExportFormat.AUTO)
    assert [record.getMessage() for record in caplog.records if record.name == converter_module.logger.name] == [
        "Uploading 2 files…",
        "Converting 2 files…",
        "2 of 2 files converted",
        f"✓ Conversion finished · 2 files · 1m 21s\n\nOpen your migration project:\n{URL}\n\n"
        "Review the converted code there, then run data validation.",
    ]


def test_writes_each_databricks_sql_query_as_a_sql_file(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [_completed_operation(FileStatus.FILE_STATUS_SUCCESS)]
    query = DestinationKind.DESTINATION_KIND_QUERY
    destination = f"{RUN}/converted/orders.dbquery.ipynb"
    ws.genie_migrate.list_files.return_value = [
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_SUCCESS, destination, query)
    ]
    notebook = {"cells": [{"cell_type": "code", "source": ["SELECT 1;\n", "SELECT 2;\n"]}, {"cell_type": "markdown"}]}
    ws.workspace.download.return_value = _folder(**{"orders.dbquery.ipynb": json.dumps(notebook)})

    result = _convert(_converter(ws), sources, tmp_path, target="SPARKSQL")

    assert (tmp_path / "output" / "orders.sql").read_text() == "SELECT 1;\nSELECT 2;\n"
    assert result.outputs == {PurePosixPath("nested/orders.sql"): tmp_path / "output" / "orders.sql"}
    assert ws.genie_migrate.create.call_args.args[0].display_name == "Migration Project - Snowflake to DBSQL"


def test_starts_runs_one_after_another_each_naming_its_files(
    ws, sources, tmp_path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    monkeypatch.setattr(converter_module, "FILES_PER_RUN", 1)
    ws.genie_migrate.convert_project_files.side_effect = [
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
        _completed_operation(FileStatus.FILE_STATUS_ERROR),
    ]
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK),
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_ERROR, error_message="Unsupported syntax."),
    ]
    ws.workspace.download.return_value = _folder(**{"customers.py": "# c"})

    with caplog.at_level(logging.INFO):
        result = _convert(_converter(ws), sources, tmp_path)

    assert result.error is None
    calls = ws.genie_migrate.convert_project_files.call_args_list
    started = [c.kwargs["names"] for c in calls]
    assert started == [[f"{PROJECT}/files/customers.sql"], [f"{PROJECT}/files/nested/orders.sql"]]
    # Without `--skills`, the conversion discovers skills itself.
    assert [c.kwargs["skill_selection"] for c in calls] == [None, None]
    # The count runs across the runs; with a file that wasn't converted, the conversion ends with the project.
    assert [message for message in caplog.messages if message.endswith("files converted")] == ["1 of 2 files converted"]
    assert caplog.messages[-1] == f"The migration project: {URL}"


def test_adds_the_files_in_batches(ws, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(converter_module, "FILES_PER_ADD", 2)
    root = tmp_path / "input"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / f"{name}.sql").write_text("SELECT 1;")
    ws.genie_migrate.convert_project_files.side_effect = [_completed_operation(FileStatus.FILE_STATUS_SUCCESS)]

    _convert(_converter(ws), SourceFiles.collect(root), tmp_path)

    batches = [len(c.args[1]) for c in ws.genie_migrate.add_files.call_args_list]
    assert batches == [2, 1]


@pytest.mark.parametrize(
    ("final", "expected"),
    [
        (
            _run(
                ConversionRunState.CONVERSION_RUN_STATE_FAILED,
                error_code=ConversionRunErrorCode.CONVERSION_RUN_ERROR_CODE_EXPIRED,
            ),
            "Conversion run 1 failed (CONVERSION_RUN_ERROR_CODE_EXPIRED).",
        ),
        (
            _run(ConversionRunState.CONVERSION_RUN_STATE_CANCELLED, FileStatus.FILE_STATUS_STOPPED),
            "Conversion run 1 was cancelled.",
        ),
        (_run(COMPLETED, FileStatus.FILE_STATUS_STOPPED), "Conversion run 1 finished without converting any file."),
        (ConversionRun(project=PROJECT), "Conversion run 1 ended in an unknown state."),
    ],
)
def test_reports_a_run_that_did_not_complete_and_still_writes_what_was_converted(
    ws, sources, tmp_path: Path, final: ConversionRun, expected: str
) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [FakeOperation(_run(ACTIVE), final)]
    kind = DestinationKind.DESTINATION_KIND_FILE
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers.json", kind),
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_STOPPED),
    ]
    ws.workspace.download.return_value = _folder(**{"customers.json": "{}"})

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"{expected} The project: {URL}"
    assert (tmp_path / "output" / "customers.json").read_text() == "{}"
    assert result.summary["generation_error_count"] == 1


def test_stops_when_a_conversion_run_is_already_active(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [AlreadyExists("a run is active")]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == (
        f"A conversion run is already active in the project, so another can't start yet (a run is active). "
        f"The project: {URL}"
    )


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ReadTimeout("timed out"),
        NotFound("Conversion runs are not enabled for this workspace", error_code="FEATURE_DISABLED"),
        InvalidParameterValue("Skill path /Workspace/x must be a folder directly inside one of: [...]"),
    ],
)
def test_stops_when_a_run_cant_start(ws, sources, tmp_path: Path, error: OSError) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [error]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Could not start a conversion run: {error} The project: {URL}"


def test_deletes_the_project_when_the_upload_fails(ws, sources, tmp_path: Path) -> None:
    ws.workspace.upload.side_effect = DatabricksError("Workspace files are disabled", error_code="FEATURE_DISABLED")

    with pytest.raises(GenieMigrateError, match="Could not upload the sources"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)


def test_deletes_the_project_when_adding_the_files_fails(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.add_files.side_effect = BadRequest("duplicate sources")

    with pytest.raises(GenieMigrateError, match="Could not add the sources"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)


def test_reports_converted_files_that_couldnt_be_downloaded(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [_completed_operation(FileStatus.FILE_STATUS_SUCCESS)]
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK)
    ]
    ws.workspace.download.side_effect = DatabricksError("Size of archive exceeds 209715200 bytes")

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Some converted files couldn't be written locally; they're in the project: {URL}"
    assert not result.outputs


def test_appends_the_files_that_were_not_converted_to_the_error_file(ws, sources, tmp_path: Path) -> None:
    error_path = tmp_path / "errors.log"
    error_path.write_text("earlier\n")
    run = _completed_operation(FileStatus.FILE_STATUS_ERROR, FileStatus.FILE_STATUS_SUCCESS)
    ws.genie_migrate.convert_project_files.side_effect = [run]
    ws.genie_migrate.list_files.return_value = [
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_ERROR, error_message="Unsupported syntax"),
        _project_file("customers.sql", None),
    ]

    result = _convert(_converter(ws), sources, tmp_path, error_path=error_path)

    lines = error_path.read_text().splitlines()
    assert lines[0] == "earlier"
    assert "customers.sql" in lines[1] and "The file wasn't converted." in lines[1]
    assert "nested/orders.sql" in lines[2] and "Unsupported syntax" in lines[2]
    assert result.summary["generation_error_count"] == 2
    assert result.summary["error_log_file"] == str(error_path)


def test_ctrl_c_stops_waiting_and_names_the_project(ws, sources, tmp_path: Path) -> None:
    class Interrupted(FakeOperation):
        def done(self) -> bool:
            raise KeyboardInterrupt

    ws.genie_migrate.convert_project_files.side_effect = [Interrupted(_run(ACTIVE))]

    with pytest.raises(GenieMigrateError, match=f"keeps running in the project: {URL}"):
        _convert(_converter(ws), sources, tmp_path)


@pytest.mark.parametrize("error", [InternalError("status check failed"), OSError("cannot get access token")])
def test_stops_following_when_a_status_check_fails_and_reports_what_finished(
    ws, sources, tmp_path: Path, error: OSError
) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [FailingOperation(error, _run(ACTIVE))]
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK)
    ]
    ws.workspace.download.return_value = _folder(**{"customers.py": "# c"})

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Could not check on the conversion ({error}). The project: {URL}"
    assert (tmp_path / "output" / "customers.py").read_text() == "# c"


def test_names_the_project_when_the_results_cant_be_read(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [_completed_operation(FileStatus.FILE_STATUS_SUCCESS)]
    ws.genie_migrate.list_files.side_effect = InternalError("listing failed")

    with pytest.raises(GenieMigrateError, match=f"Could not read the conversion's results.*{URL}"):
        _convert(_converter(ws), sources, tmp_path)


def test_fails_cleanly_when_the_run_folder_cant_be_created(ws, sources, tmp_path: Path) -> None:
    ws.workspace.mkdirs.side_effect = PermissionDenied("not allowed")

    with pytest.raises(GenieMigrateError, match=f"Could not create the run folder {RUN}: not allowed"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.create.assert_not_called()
