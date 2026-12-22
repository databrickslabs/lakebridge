"""Run the BigQuery storage collector over synthetic metadata to check its physical-byte rollup."""

from pathlib import Path

import duckdb
import pandas as pd
import pytest
from sqlglot import transpile

from databricks.labs.lakebridge.resources.assessments.common.sql_substituter import substitute

_TABLE_STORAGE_SQL = (
    Path(__file__).resolve().parents[3]
    / "src/databricks/labs/lakebridge/resources/assessments/bigquery/resources/table_storage.sql"
)


@pytest.mark.parametrize(
    ("storage_rows", "expected_bytes"),
    [
        pytest.param([(100, 40, 30, 10)], 150, id="time-travel-included-in-active"),
        pytest.param([(100, 40, 0, 10)], 150, id="no-time-travel"),
        pytest.param([(30, 0, 30, 0)], 30, id="all-active-bytes-are-time-travel"),
        pytest.param([(100, 40, 30, 10), (20, 60, 5, 15)], 245, id="multiple-tables"),
    ],
)
def test_physical_storage_counts_time_travel_once(storage_rows: list[tuple[int, int, int, int]], expected_bytes: int):
    # Google defines ACTIVE_PHYSICAL_BYTES as including TIME_TRAVEL_PHYSICAL_BYTES.
    # https://cloud.google.com/bigquery/docs/information-schema-table-storage
    storage = pd.DataFrame(
        storage_rows,
        columns=[
            "active_physical_bytes",
            "long_term_physical_bytes",
            "time_travel_physical_bytes",
            "fail_safe_physical_bytes",
        ],
    )
    storage["table_schema"] = "test_dataset"
    storage["table_type"] = "BASE TABLE"
    storage["deleted"] = False
    storage["total_physical_bytes"] = storage["active_physical_bytes"] + storage["long_term_physical_bytes"]
    storage["active_logical_bytes"] = 0
    storage["long_term_logical_bytes"] = 0
    schemata = pd.DataFrame([{"schema_name": "test_dataset", "ddl": "CREATE SCHEMA test_dataset"}])

    query = substitute(_TABLE_STORAGE_SQL.read_text(encoding="utf-8"), {"project_region": "test-project.region-us"})
    query = query.replace("`test-project.region-us`.INFORMATION_SCHEMA.SCHEMATA", "schemata_fixture")
    query = query.replace("`test-project.region-us`.INFORMATION_SCHEMA.TABLE_STORAGE", "storage_fixture")
    query = transpile(query, read="bigquery", write="duckdb")[0]

    with duckdb.connect() as conn:
        conn.register("schemata_fixture", schemata)
        conn.register("storage_fixture", storage)
        result = conn.execute(query).fetchdf()

    assert len(result) == 1
    assert result.loc[0, "total_physical_tb_to_migrate"] == expected_bytes / 1024**4
