"""The Redshift `query_view` classifies statements as Redshift records them in `sys_query_history`.

The view runs unchanged on DuckDB over a stand-in `sys_query_history`. Each case is a statement's
`query_text` and `query_type` as a Redshift cluster recorded them: a line break in the text is a
backslash and `n`. COPY and UNLOAD use the types AWS documents.
"""

from pathlib import Path

import duckdb
import pytest

_QUERY_VIEW_SQL = (
    Path(__file__).resolve().parents[3]
    / "src/databricks/labs/lakebridge/resources/assessments/redshift/sql/0_query_view.sql"
)

CASES = [
    ("select count(*) from src", "SELECT", "BI Query"),
    ("with x as (select id from src) select count(*) from x", "SELECT", "BI Query"),
    ("select * from stv_recents", "SELECT", "System"),
    ("create table ctas_plain as select * from src", "CTAS", "Transform"),
    ("CREATE TABLE ctas_ml\\nAS\\nSELECT * FROM src", "CTAS", "Transform"),
    ("select * into sel_into from src", "CTAS", "Transform"),
    ("/* job */ select * into sel_into_c from src", "CTAS", "Transform"),
    ("refresh materialized view mv", "CTAS", "Transform"),
    ("insert into tgt select * from src", "INSERT", "Transform"),
    ("update tgt set v = 'u' where id = 1", "UPDATE", "Transform"),
    ("delete from tgt where id = 2", "DELETE", "Transform"),
    ("merge into tgt using src on tgt.id = src.id remove duplicates", "OTHER", "Transform"),
    ("-- nightly job\\nmerge into tgt using src on tgt.id = src.id remove duplicates", "OTHER", "Transform"),
    ("call p_load()", "UTILITY", "Transform"),
    ("/* job */ refresh materialized view mv", "UTILITY", "Transform"),
    ("copy t from 's3://bucket/key'", "COPY", "Ingestion"),
    ("unload ('select 1') to 's3://bucket/key'", "UNLOAD", "Extract and Load"),
    ("create table t (id int)", "DDL", "Unknown"),
]


def _query_view_rows(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "CREATE TABLE sys_query_history (user_id INTEGER, query_id INTEGER, query_text VARCHAR, "
        "query_type VARCHAR, start_time TIMESTAMP, end_time TIMESTAMP, query_label VARCHAR, status VARCHAR)"
    )
    rows = [
        (1, i, text, type_, "2026-01-01", "2026-01-01", "default", "success")
        for i, (text, type_, _) in enumerate(CASES)
    ]
    conn.executemany("INSERT INTO sys_query_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.execute(_QUERY_VIEW_SQL.read_text(encoding="utf-8"))


@pytest.fixture(name="query_types", scope="module")
def fixture_query_types() -> dict[str, str]:
    with duckdb.connect() as conn:
        _query_view_rows(conn)
        return dict(conn.execute("SELECT query_text, query_type FROM query_view").fetchall())


@pytest.mark.parametrize(("query_text", "recorded_type", "expected"), CASES)
def test_query_view_classifies_statement(
    query_types: dict[str, str], query_text: str, recorded_type: str, expected: str
) -> None:
    assert query_types[query_text] == expected, recorded_type


def test_query_view_drops_placeholder_start_but_keeps_failed_queries() -> None:
    """Failed/canceled queries with real start times stay in query_view; rows with a placeholder 2000-01-01 start are dropped."""
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE sys_query_history (user_id INTEGER, query_id INTEGER, query_text VARCHAR, "
            "query_type VARCHAR, start_time TIMESTAMP, end_time TIMESTAMP, query_label VARCHAR, status VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO sys_query_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "select ok", "SELECT", "2026-01-01 10:00:00", "2026-01-01 10:01:00", "default", "success"),
                (1, 2, "select failed", "SELECT", "2026-01-01 10:00:00", "2026-01-01 10:05:00", "default", "failed"),
                (
                    1,
                    3,
                    "select canceled",
                    "SELECT",
                    "2026-01-01 10:00:00",
                    "2026-01-01 10:02:00",
                    "default",
                    "canceled",
                ),
                (1, 4, "select epoch", "SELECT", "2000-01-01 00:00:00", "2026-01-01 10:00:00", "default", "failed"),
            ],
        )
        conn.execute(_QUERY_VIEW_SQL.read_text(encoding="utf-8"))
        kept = [row[0] for row in conn.execute("SELECT query_text FROM query_view ORDER BY query_id").fetchall()]
    assert kept == ["select ok", "select failed", "select canceled"]


def test_cpu_charts_drop_placeholder_start_segments_and_keep_failed_query_cpu() -> None:
    """CPU charts keep real segment durations from failed/canceled queries and drop rows with a placeholder 2000-01-01 start."""
    sql_dir = _QUERY_VIEW_SQL.parent
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE sys_query_history (user_id INTEGER, query_id INTEGER, query_text VARCHAR, "
            "query_type VARCHAR, start_time TIMESTAMP, end_time TIMESTAMP, query_label VARCHAR, status VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO sys_query_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, "select ok", "SELECT", "2026-01-01 15:00:00", "2026-01-01 15:01:00", "default", "success"),
                (1, 2, "select failed", "SELECT", "2026-01-01 15:00:00", "2026-01-01 15:05:00", "default", "failed"),
            ],
        )
        conn.execute(
            "CREATE TABLE sys_query_detail (user_id INTEGER, query_id INTEGER, step_id INTEGER, "
            "start_time TIMESTAMP, end_time TIMESTAMP, duration BIGINT)"
        )
        conn.executemany(
            "INSERT INTO sys_query_detail VALUES (?, ?, ?, ?, ?, ?)",
            [
                # Real segment from successful query: 100 ms
                (1, 1, -1, "2026-01-01 15:00:00", "2026-01-01 15:00:00.1", 100_000),
                # Real segment from failed query before failure: 250 ms
                (1, 2, -1, "2026-01-01 15:00:00", "2026-01-01 15:00:00.25", 250_000),
                # Segment that never started (placeholder 2000-01-01 start): ~27 years
                (1, 2, -1, "2000-01-01 00:00:00", "2026-01-01 15:00:00", 849_547_094_240_000),
            ],
        )
        conn.execute(_QUERY_VIEW_SQL.read_text(encoding="utf-8"))
        by_type = conn.execute(
            (sql_dir / "7_chart_cpu_consumption_by_query_type.sql").read_text(encoding="utf-8")
        ).fetchall()
        by_hour_sql = (sql_dir / "9_chart_cpu_consumption_by_hour_and_query_type.sql").read_text(encoding="utf-8")
        by_hour = conn.execute(
            by_hour_sql.replace("date_part(hour,start_time)", 'date_part(\'hour\',"CAST(start_time AS TIMESTAMP)")')
        ).fetchall()
    assert by_type == [("chart_cpu_consumption_by_query_type", "BI Query", 350.0)]
    assert by_hour == [("chart_cpu_consumption_by_hour_and_query_type", "BI Query", 350.0, 15)]
