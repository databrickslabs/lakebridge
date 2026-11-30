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
    SourceDialect,
    SourceFileRef,
    TargetFramework,
    WorkspaceLocation,
)
from databricks.sdk.service.workspace import ExportFormat, ImportFormat, ObjectInfo

from databricks.labs.lakebridge.transpiler.agentic import converter as converter_module
from databricks.labs.lakebridge.transpiler.agentic.converter import (
    AgenticConversionError,
    AgenticConverter,
    validate_skill_paths,
)
from databricks.labs.lakebridge.transpiler.agentic.sources import SourceFiles

USER = "someone@example.com"
RUN = f"/Users/{USER}/migrations/snowflake/run_2026-11-26_093000"
PROJECT = "projects/7"
URL = "https://example.cloud.databricks.com/editor/migrations/7"
NO_FILES = BadRequest("No files need conversion")
NOTEBOOK = DestinationKind.DESTINATION_KIND_NOTEBOOK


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


def _run(state: ConversionRunState, *statuses: FileStatus, error_code: ConversionRunErrorCode | None = None):
    files = [ConversionRunFile(name=f"{PROJECT}/files/{i}", status=status) for i, status in enumerate(statuses)]
    return ConversionRun(project=PROJECT, state=state, files=files, error_code=error_code)


ACTIVE = ConversionRunState.CONVERSION_RUN_STATE_ACTIVE
COMPLETED = ConversionRunState.CONVERSION_RUN_STATE_COMPLETED


def _completed_operation(*statuses: FileStatus) -> FakeOperation:
    queued = [FileStatus.FILE_STATUS_QUEUED for _ in statuses]
    return FakeOperation(_run(ACTIVE, *queued), _run(COMPLETED, *statuses))


def _added_files(project: str, refs: list[SourceFileRef]) -> AddProjectFilesResponse:
    """What files:add returns: a project file for each source."""
    files = []
    for ref in refs:
        assert ref.workspace and ref.workspace.path
        files.append(ProjectFile(name=f"{project}/files/{ref.workspace.path.split('/src/', 1)[1]}"))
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
    workspace.workspace.list.side_effect = NotFound("does not exist")
    workspace.workspace.get_status.return_value = ObjectInfo(path=RUN, object_id=42)
    workspace.genie_migrate.create.return_value = Project(
        name=PROJECT,
        display_name="ignored",
        project_config=ProjectConfig(target_framework=TargetFramework.TARGET_FRAMEWORK_PYSPARK),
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


def _converter(ws: WorkspaceClient) -> AgenticConverter:
    now = datetime(2026, 11, 26, 9, 30, tzinfo=timezone.utc)
    return AgenticConverter(ws, sleep=lambda _: None, now=lambda: now)


def _convert(converter: AgenticConverter, sources: SourceFiles, tmp_path: Path, target: str = "PYSPARK", **kwargs):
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
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS, FileStatus.FILE_STATUS_PARTIAL_SUCCESS),
    ]
    ws.genie_migrate.list_files.return_value = [
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_PARTIAL_SUCCESS, f"{RUN}/converted/orders", NOTEBOOK),
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK),
    ]
    ws.workspace.download.return_value = _folder(**{"customers.py": "# c", "orders.py": "# o"})

    with caplog.at_level(logging.INFO):
        result = _convert(_converter(ws), sources, tmp_path, skill_paths=["/Workspace/skills/style"])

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
    ws.workspace.upload.assert_called_once_with(f"{RUN}/src.zip", sources.archive("src"), format=ImportFormat.AUTO)
    ws.genie_migrate.add_files.assert_called_once_with(
        PROJECT,
        [
            SourceFileRef(workspace=WorkspaceLocation(path=f"{RUN}/src/customers.sql")),
            SourceFileRef(workspace=WorkspaceLocation(path=f"{RUN}/src/nested/orders.sql")),
        ],
    )
    assert ws.genie_migrate.convert_project_files.call_args_list == [
        call(parent=PROJECT, skill_paths=["/Workspace/skills/style"]),
        call(
            parent=PROJECT,
            names=[f"{PROJECT}/files/customers.sql", f"{PROJECT}/files/nested/orders.sql"],
            skill_paths=["/Workspace/skills/style"],
        ),
    ]
    ws.workspace.download.assert_called_once_with(f"{RUN}/converted", format=ExportFormat.AUTO)
    assert URL in caplog.text


def test_writes_each_databricks_sql_query_as_a_sql_file(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]
    query = DestinationKind.DESTINATION_KIND_QUERY
    ws.genie_migrate.list_files.return_value = [
        _project_file(
            "nested/orders.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/orders.dbquery.ipynb", query
        )
    ]
    notebook = {"cells": [{"cell_type": "code", "source": ["SELECT 1;\n", "SELECT 2;\n"]}, {"cell_type": "markdown"}]}
    ws.workspace.download.return_value = _folder(**{"orders.dbquery.ipynb": json.dumps(notebook)})

    result = _convert(_converter(ws), sources, tmp_path, target="SPARKSQL")

    assert (tmp_path / "output" / "orders.sql").read_text() == "SELECT 1;\nSELECT 2;\n"
    assert result.written == {PurePosixPath("nested/orders.sql"): tmp_path / "output" / "orders.sql"}
    assert ws.genie_migrate.create.call_args.args[0].display_name == "Migration Project - Snowflake to DBSQL"


def test_starts_runs_one_after_another_each_naming_its_files(
    ws, sources, tmp_path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    monkeypatch.setattr(converter_module, "FILES_PER_RUN", 1)
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
        _completed_operation(FileStatus.FILE_STATUS_ERROR),
    ]

    with caplog.at_level(logging.INFO):
        result = _convert(_converter(ws), sources, tmp_path)

    assert result.error is None
    started = [c.kwargs["names"] for c in ws.genie_migrate.convert_project_files.call_args_list[1:]]
    assert started == [[f"{PROJECT}/files/customers.sql"], [f"{PROJECT}/files/nested/orders.sql"]]
    assert "Conversion run 2 of 2 ended COMPLETED" in caplog.text


def test_adds_the_files_in_batches(ws, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(converter_module, "FILES_PER_ADD", 2)
    root = tmp_path / "input"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / f"{name}.sql").write_text("SELECT 1;")
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]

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
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, FakeOperation(_run(ACTIVE), final)]
    ws.genie_migrate.list_files.return_value = [
        _project_file(
            "customers.sql",
            FileStatus.FILE_STATUS_SUCCESS,
            f"{RUN}/converted/customers.json",
            DestinationKind.DESTINATION_KIND_FILE,
        ),
        _project_file("nested/orders.sql", FileStatus.FILE_STATUS_STOPPED),
    ]
    ws.workspace.download.return_value = _folder(**{"customers.json": "{}"})

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"{expected} The project: {URL}"
    assert (tmp_path / "output" / "customers.json").read_text() == "{}"
    assert result.summary["generation_error_count"] == 1


def test_stops_when_a_conversion_run_is_already_active(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, AlreadyExists("a run is active")]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == (
        f"A conversion run is already active in the project, so another can't start yet (a run is active). "
        f"The project: {URL}"
    )
    assert ws.genie_migrate.convert_project_files.call_count == 2


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout("timed out"), NO_FILES])
def test_stops_when_a_run_cant_start(ws, sources, tmp_path: Path, error: OSError) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, error]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Could not start a conversion run: {error} The project: {URL}"


@pytest.mark.parametrize(
    "error",
    [
        DatabricksError("Conversion runs are not enabled for this workspace", error_code="FEATURE_DISABLED"),
        BadRequest("Conversion runs require an EntityStore project"),
    ],
)
def test_fails_before_uploading_when_the_workspace_cant_convert(ws, sources, tmp_path, error) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [error]

    with pytest.raises(AgenticConversionError, match="can't convert files in this workspace"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)
    ws.workspace.delete.assert_called_once_with(RUN, recursive=True)
    ws.workspace.upload.assert_not_called()


def test_refuses_a_run_folder_that_already_has_content(ws, sources, tmp_path: Path) -> None:
    ws.workspace.list.side_effect = None
    ws.workspace.list.return_value = iter([ObjectInfo(path=f"{RUN}/src")])

    with pytest.raises(AgenticConversionError, match="already has content"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.create.assert_not_called()


def test_deletes_the_project_when_the_upload_fails(ws, sources, tmp_path: Path) -> None:
    ws.workspace.upload.side_effect = DatabricksError("Workspace files are disabled", error_code="FEATURE_DISABLED")
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES]

    with pytest.raises(AgenticConversionError, match="Could not upload the sources"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)


def test_deletes_the_project_when_adding_the_files_fails(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES]
    ws.genie_migrate.add_files.side_effect = BadRequest("duplicate sources")

    with pytest.raises(AgenticConversionError, match="Could not add the sources"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)


def test_reports_converted_files_that_couldnt_be_downloaded(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK)
    ]
    ws.workspace.download.side_effect = DatabricksError("Size of archive exceeds 209715200 bytes")

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Some converted files couldn't be written locally; they're in the project: {URL}"
    assert not result.written


def test_appends_the_files_that_were_not_converted_to_the_error_file(ws, sources, tmp_path: Path) -> None:
    error_path = tmp_path / "errors.log"
    error_path.write_text("earlier\n")
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_ERROR, FileStatus.FILE_STATUS_SUCCESS),
    ]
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

    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, Interrupted(_run(ACTIVE))]

    with pytest.raises(AgenticConversionError, match=f"keeps running in the project: {URL}"):
        _convert(_converter(ws), sources, tmp_path)


class FlakyOperation(FakeOperation):
    """An operation whose first status checks fail."""

    def __init__(self, failures: int, *states: ConversionRun, error: OSError | None = None) -> None:
        super().__init__(*states)
        self._failures = failures
        self._error = error or InternalError("status check failed")

    def done(self) -> bool:
        if self._failures:
            self._failures -= 1
            raise self._error
        return super().done()


def test_keeps_waiting_through_a_few_failed_status_checks(ws, sources, tmp_path: Path) -> None:
    run = FlakyOperation(
        2, _run(ACTIVE, FileStatus.FILE_STATUS_QUEUED), _run(COMPLETED, FileStatus.FILE_STATUS_SUCCESS)
    )
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, run]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error is None


def test_stops_following_after_repeated_failed_checks_and_reports_what_finished(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, FlakyOperation(100, _run(ACTIVE))]
    ws.genie_migrate.list_files.return_value = [
        _project_file("customers.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/customers", NOTEBOOK)
    ]
    ws.workspace.download.return_value = _folder(**{"customers.py": "# c"})

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Could not check on the conversion (status check failed). The project: {URL}"
    assert (tmp_path / "output" / "customers.py").read_text() == "# c"


def test_treats_a_failed_token_refresh_like_any_failed_check(ws, sources, tmp_path: Path) -> None:
    token_fails = FlakyOperation(100, _run(ACTIVE), error=OSError("cannot get access token"))
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, token_fails]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error == f"Could not check on the conversion (cannot get access token). The project: {URL}"


def test_names_the_project_when_the_results_cant_be_read(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]
    ws.genie_migrate.list_files.side_effect = InternalError("listing failed")

    with pytest.raises(AgenticConversionError, match=f"Could not read the conversion's results.*{URL}"):
        _convert(_converter(ws), sources, tmp_path)


def test_accepts_the_availability_answer_whatever_its_error_code(ws, sources, tmp_path: Path) -> None:
    no_files = DatabricksError("No files need conversion", error_code="FAILED_PRECONDITION")
    ws.genie_migrate.convert_project_files.side_effect = [
        no_files,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.error is None
    assert ws.genie_migrate.convert_project_files.call_count == 2


def test_fails_cleanly_when_the_run_folder_cant_be_created(ws, sources, tmp_path: Path) -> None:
    ws.workspace.mkdirs.side_effect = PermissionDenied("not allowed")

    with pytest.raises(AgenticConversionError, match=f"Could not create the run folder {RUN}: not allowed"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.create.assert_not_called()


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout("read timed out"), InternalError("server error")])
def test_says_it_couldnt_check_when_the_availability_check_fails(ws, sources, tmp_path, error) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [error]

    with pytest.raises(AgenticConversionError, match="Could not check whether the agentic code converter is available"):
        _convert(_converter(ws), sources, tmp_path)

    ws.genie_migrate.delete.assert_called_once_with(PROJECT)
    ws.workspace.delete.assert_called_once_with(RUN, recursive=True)
    ws.workspace.upload.assert_not_called()


def test_measures_the_skill_paths_as_json() -> None:
    # 1000 bytes as written, 1001 once the quote is escaped.
    path = "/" + "a" * 994 + '"'

    with pytest.raises(ValueError, match="must fit in 1000 bytes"):
        validate_skill_paths(path)
    assert validate_skill_paths("/" + "a" * 995) == ["/" + "a" * 995]


def test_rejects_a_bad_skill_path_before_uploading(ws, sources, tmp_path: Path) -> None:
    ws.genie_migrate.convert_project_files.side_effect = [
        InvalidParameterValue("Skill path /Workspace/x must be a folder directly inside one of: [...]")
    ]

    with pytest.raises(AgenticConversionError, match="Invalid value for '--skills': Skill path /Workspace/x must be"):
        _convert(_converter(ws), sources, tmp_path, skill_paths=["/Workspace/x"])

    ws.genie_migrate.convert_project_files.assert_called_once_with(parent=PROJECT, skill_paths=["/Workspace/x"])
    ws.genie_migrate.delete.assert_called_once_with(PROJECT)
    ws.workspace.delete.assert_called_once_with(RUN, recursive=True)
    ws.workspace.upload.assert_not_called()


def test_writes_the_results_file_for_every_source(ws, tmp_path: Path) -> None:
    root = tmp_path / "input" / "nested"
    root.mkdir(parents=True)
    for name in ("a", "b", "c", "d"):
        (root / f"{name}.sql").write_text("SELECT 1;")
    sources = SourceFiles.collect(root.parent)
    ws.genie_migrate.convert_project_files.side_effect = [
        NO_FILES,
        _completed_operation(FileStatus.FILE_STATUS_SUCCESS),
    ]
    ws.genie_migrate.list_files.return_value = [
        _project_file("nested/b.sql", FileStatus.FILE_STATUS_PARTIAL_SUCCESS, f"{RUN}/converted/b", NOTEBOOK),
        _project_file("nested/a.sql", FileStatus.FILE_STATUS_SUCCESS, f"{RUN}/converted/a", NOTEBOOK),
        _project_file("nested/c.sql", FileStatus.FILE_STATUS_ERROR, error_message="Unsupported syntax"),
        _project_file("nested/d.sql", None),
    ]
    ws.workspace.download.return_value = _folder(**{"a.py": "# a", "b.py": "# b"})

    result = _convert(_converter(ws), sources, tmp_path)

    output = tmp_path / "output"
    assert result.error is None
    assert result.results_file == output / "lakebridge-agentic-results.json"
    assert json.loads(result.results_file.read_text()) == {
        "project_url": URL,
        "run_folder": RUN,
        "source_dialect": "snowflake",
        "target_technology": "PYSPARK",
        "completed": True,
        "error": None,
        "files": [
            {
                "source": "nested/a.sql",
                "status": "SUCCESS",
                "output": "a.py",
                "workspace_path": f"{RUN}/converted/a",
                "error": None,
            },
            {
                "source": "nested/b.sql",
                "status": "PARTIAL_SUCCESS",
                "output": "b.py",
                "workspace_path": f"{RUN}/converted/b",
                "error": None,
            },
            {
                "source": "nested/c.sql",
                "status": "ERROR",
                "output": None,
                "workspace_path": None,
                "error": "Unsupported syntax",
            },
            {
                "source": "nested/d.sql",
                "status": "NOT_CONVERTED",
                "output": None,
                "workspace_path": None,
                "error": None,
            },
        ],
    }
    assert result.summary["total_files_processed"] == 4
    assert result.summary["total_queries_processed"] == 2
    assert result.summary["generation_error_count"] == 2


def test_the_results_file_says_when_the_conversion_didnt_complete(ws, sources, tmp_path: Path) -> None:
    failed = _run(ConversionRunState.CONVERSION_RUN_STATE_FAILED)
    ws.genie_migrate.convert_project_files.side_effect = [NO_FILES, FakeOperation(_run(ACTIVE), failed)]
    ws.genie_migrate.list_files.return_value = [_project_file("customers.sql", FileStatus.FILE_STATUS_STOPPED)]

    result = _convert(_converter(ws), sources, tmp_path)

    assert result.results_file is not None
    document = json.loads(result.results_file.read_text())
    assert document["completed"] is False
    assert document["error"] == result.error == f"Conversion run 1 failed. The project: {URL}"
    assert [file["status"] for file in document["files"]] == ["STOPPED"]
