import io
import json
import zipfile
from pathlib import Path, PurePosixPath
from unittest.mock import create_autospec

import pytest
from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import DatabricksError
from databricks.sdk.service.geniemigrate import DestinationKind
from databricks.sdk.service.workspace import ExportFormat

from databricks.labs.lakebridge.transpiler.genie_migrate.outputs import ConvertedFile, OutputWriter

CONVERTED = "/Users/someone@example.com/migrations/snowflake/run_1/converted"
NOTEBOOK = DestinationKind.DESTINATION_KIND_NOTEBOOK
QUERY = DestinationKind.DESTINATION_KIND_QUERY
FILE = DestinationKind.DESTINATION_KIND_FILE
QUERY_JSON = json.dumps(
    {"cells": [{"cell_type": "code", "source": ["SELECT 1;\n"]}, {"cell_type": "code", "source": "SELECT 2;"}]}
)


def _converted(source: str, name: str, kind: DestinationKind) -> ConvertedFile:
    return ConvertedFile(PurePosixPath(source), f"{CONVERTED}/{name}", kind)


def _folder(**entries: str) -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("converted/", b"")
        for name, content in entries.items():
            archive.writestr(f"converted/{name}", content)
        archive.writestr("manifest.mf", "Manifest-Version: 1.0\n")
    return io.BytesIO(buffer.getvalue())


@pytest.fixture(name="ws")
def fixture_ws() -> WorkspaceClient:
    return create_autospec(WorkspaceClient)


def test_writes_notebooks_queries_and_files_flat_from_one_download(ws, tmp_path: Path) -> None:
    ws.workspace.download.return_value = _folder(
        **{
            "orders.py": "# orders",
            "daily.dbquery.ipynb": QUERY_JSON,
            "lineage.json": "{}",
            ".lakebridge/chunks/orders/0.json": "internal",
        }
    )
    files = [
        _converted("nested/orders.sql", "orders", NOTEBOOK),
        _converted("daily.sql", "daily.dbquery.ipynb", QUERY),
        _converted("lineage.sql", "lineage.json", FILE),
    ]

    written, errors = OutputWriter(ws, tmp_path).write(CONVERTED, files)

    assert not errors
    assert written == {
        PurePosixPath("nested/orders.sql"): tmp_path / "orders.py",
        PurePosixPath("daily.sql"): tmp_path / "daily.sql",
        PurePosixPath("lineage.sql"): tmp_path / "lineage.json",
    }
    assert (tmp_path / "orders.py").read_text() == "# orders"
    assert (tmp_path / "daily.sql").read_text() == "SELECT 1;\n\nSELECT 2;\n"
    assert (tmp_path / "lineage.json").read_text() == "{}"
    # Only the converted files are written: not the manifest, folders or the converter's internal files.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["daily.sql", "lineage.json", "orders.py"]
    ws.workspace.download.assert_called_once_with(CONVERTED, format=ExportFormat.AUTO)


def test_reports_a_file_the_download_doesnt_have_and_writes_the_others(ws, tmp_path: Path) -> None:
    ws.workspace.download.return_value = _folder(**{"orders.py": "# orders"})
    files = [_converted("orders.sql", "orders", NOTEBOOK), _converted("customers.sql", "customers", NOTEBOOK)]

    written, errors = OutputWriter(ws, tmp_path).write(CONVERTED, files)

    assert written == {PurePosixPath("orders.sql"): tmp_path / "orders.py"}
    assert errors == [f"The download of {CONVERTED} doesn't have {CONVERTED}/customers."]


@pytest.mark.parametrize(
    "download",
    [
        DatabricksError("Size of archive exceeds 209715200 bytes"),
        io.BytesIO(b"<html>not an archive</html>"),
    ],
)
def test_reports_a_folder_that_cant_be_downloaded(ws, tmp_path: Path, download) -> None:
    if isinstance(download, Exception):
        ws.workspace.download.side_effect = download
    else:
        ws.workspace.download.return_value = download

    written, errors = OutputWriter(ws, tmp_path).write(CONVERTED, [_converted("orders.sql", "orders", NOTEBOOK)])

    assert not written
    assert len(errors) == 1 and errors[0].startswith(f"Could not download the converted files from {CONVERTED}: ")
