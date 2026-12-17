"""Writes a conversion's outputs from the workspace into the local output folder, flat, as the converter wrote them."""

import io
import json
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.geniemigrate import DestinationKind
from databricks.sdk.service.workspace import ExportFormat

QUERY_SUFFIX = ".dbquery.ipynb"
"""The suffix of a converted Databricks SQL query's workspace name."""
NOTEBOOK_EXTENSIONS = ("py", "sql", "scala", "r")
"""The extensions a downloaded notebook gets, by language."""


@dataclass(frozen=True)
class ConvertedFile:
    """A converted file in the workspace."""

    source: PurePosixPath
    """Its source file, relative to the input folder."""
    destination: str
    """The workspace path of the converted file."""
    kind: DestinationKind | None


class OutputWriter:
    """Downloads the converted folder and writes its files into the output folder, flat.

    The folder is downloaded in format AUTO, the only one that includes Databricks SQL queries. A query is written as
    `<name>.sql`, from the notebook cells it downloads as.
    """

    def __init__(self, ws: WorkspaceClient, output_folder: Path) -> None:
        self._ws = ws
        self._output_folder = output_folder

    def write(
        self, converted_folder: str, files: Sequence[ConvertedFile]
    ) -> tuple[dict[PurePosixPath, Path], list[str]]:
        """Writes the outputs; returns the local path written for each source, and the errors."""
        if not files:
            return {}, []
        try:
            download = self._ws.workspace.download(converted_folder, format=ExportFormat.AUTO)
            archive = download.read()
            entries = _top_level_entries(archive)
        except (OSError, zipfile.BadZipFile) as err:
            return {}, [f"Could not download the converted files from {converted_folder}: {err}"]
        self._output_folder.mkdir(parents=True, exist_ok=True)
        written: dict[PurePosixPath, Path] = {}
        errors: list[str] = []
        for file in files:
            local = _local_file(file, entries)
            if local is None:
                errors.append(f"The download of {converted_folder} doesn't have {file.destination}.")
                continue
            name, content = local
            path = self._output_folder / name
            path.write_bytes(content)
            written[file.source] = path
        return written, errors


def _top_level_entries(raw: bytes) -> dict[str, bytes]:
    """A downloaded folder's files by name: not its subfolders, the manifest, or the converter's internal files."""
    entries = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            name = PurePosixPath(info.filename)
            if not info.is_dir() and len(name.parts) == 2:
                entries[name.name] = archive.read(info)
    return entries


def _local_file(file: ConvertedFile, entries: dict[str, bytes]) -> tuple[str, bytes] | None:
    """A converted file's local name and content, from the folder download."""
    name = PurePosixPath(file.destination).name
    if file.kind == DestinationKind.DESTINATION_KIND_NOTEBOOK:
        # A notebook downloads with its language's extension.
        name = next((f"{name}.{ext}" for ext in NOTEBOOK_EXTENSIONS if f"{name}.{ext}" in entries), name)
    if name not in entries:
        return None
    if file.kind == DestinationKind.DESTINATION_KIND_QUERY:
        return f"{name.removesuffix(QUERY_SUFFIX)}.sql", _query_sql(entries[name])
    return name, entries[name]


def _query_sql(notebook_json: bytes) -> bytes:
    """A query's SQL: the code cells of the notebook it downloads as, in order."""
    notebook = json.loads(notebook_json)
    sources = []
    for cell in notebook.get("cells", []):
        if cell.get("cell_type") == "code":
            # A cell's source is a string or a list of lines.
            lines = cell.get("source", "")
            sources.append("".join(lines))
    sql = "\n\n".join(source.rstrip("\n") for source in sources if source.strip())
    return f"{sql}\n".encode() if sql else b""
