"""Shared runner for the Hadoop profiler steps.

A step fetches REST bodies, loads them as JSON documents into a temporary DuckDB table, runs ``<step>.sql`` over them and
writes the result as a table typed by ``<step>_ddl.sql`` (the SQL produces the columns in the DDL's order). It prints
one JSON status line last, for ``pipeline.py``.

The Impala steps are streamed one body at a time, so their SQL must work on one document. The direct Impala steps wrap
each body as ``{"coordinator": <base URL>, "body": ...}`` so rows name their daemon. A daemon that cannot be read is
skipped and reported, so the others' rows are kept; the step fails only when none can be read.
"""

import json
import sys
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import duckdb
import pandas as pd
from databricks.labs.blueprint.entrypoint import get_logger

from databricks.labs.lakebridge.resources.assessments.common.cli import arguments_loader
from databricks.labs.lakebridge.resources.assessments.common.duckdb_helpers import connect_to_profiler_db
from databricks.labs.lakebridge.resources.assessments.hadoop.extract_runs import (
    INITIAL_GATE_STEP,
    SKIPPED_INCREMENTAL,
    STEP_KINDS,
    ExtractRun,
    StepKind,
    finish_run,
    record_active_resource_manager,
    record_initial_gate,
    record_inventory_step,
    resolve_run,
)
from databricks.labs.lakebridge.resources.assessments.hadoop.hadoop_config import (
    HadoopConfig,
    HadoopConfigError,
    ImpalaConfig,
    load_hadoop_config,
)
from databricks.labs.lakebridge.resources.assessments.hadoop.rest_client import (
    HadoopApiError,
    RestClient,
    probe_active_resource_manager,
)

logger = get_logger(__file__)

Endpoint = Literal[
    "yarn",
    "spark_history",
    "cloudera_manager",
    "impala",
    "ranger",
    "impala_daemons",
    "impala_catalogd",
    "impala_statestored",
    "ambari",
]
# The Impala web UIs read directly (hadoop.impala), not through Cloudera Manager.
IMPALA_DIRECT_ENDPOINTS: tuple[str, ...] = ("impala_daemons", "impala_catalogd", "impala_statestored")
# Direct Impala steps that read only the first daemon that answers: every daemon reports the same cluster membership.
FIRST_DAEMON_STEPS: frozenset[str] = frozenset({"impala_backends"})
Fetch = Callable[[RestClient, HadoopConfig, ExtractRun], Iterable[str]]


class PartialFetch(Iterable[str]):
    """A fetch's bodies, read part by part; a part that cannot be read is logged, named in ``skipped``, and passed over.

    ``parts`` gives each part's name and a function that reads its bodies; ``what`` names a part in messages. The parts
    read before a failing one are kept, so one bad answer does not lose the rest. After ``MAX_FAILURES_IN_A_ROW``
    failures in a row the service is taken to be down and the remaining parts are not read (``stopped_after``), rather
    than waiting out every part's retries. When no part was read, the first error is raised.
    """

    MAX_FAILURES_IN_A_ROW = 3

    def __init__(self, what: str, parts: Iterable[tuple[str, Callable[[], Iterable[str]]]]) -> None:
        self._what = what
        self._parts = parts
        self.skipped: list[str] = []
        self.stopped_after: str | None = None

    def __iter__(self) -> Iterator[str]:
        read = 0
        in_a_row = 0
        first: HadoopApiError | None = None
        for name, read_part in self._parts:
            try:
                yield from read_part()
            except HadoopApiError as e:
                logger.warning(f"Skipping the {self._what} {name}: {e}")
                self.skipped.append(f"{name} ({e})")
                first = first or e
                in_a_row += 1
                if in_a_row >= self.MAX_FAILURES_IN_A_ROW:
                    self.stopped_after = name
                    logger.warning(f"{in_a_row} {self._what}s failed in a row; not reading the ones after {name}")
                    break
                continue
            read += 1
            in_a_row = 0
        if first is not None and not read:
            raise first

    def summary(self) -> str:
        """What was not read, for the step's status; empty when everything was."""
        if not self.skipped:
            return ""
        text = f"skipped {len(self.skipped)} unreadable {self._what}(s): " + "; ".join(self.skipped)
        if self.stopped_after is not None:
            text += f"; stopped after {self.MAX_FAILURES_IN_A_ROW} failed in a row, so those after {self.stopped_after} were not read"
        return text


# Every masked response body a step read, as the original profiler saved it, so nothing it kept is lost. Each step
# replaces its own rows and commits them before it builds its table from them. A step that reuses an earlier step's
# response (SHARED_RESPONSE_STEPS) stores none: the response is stored once, under the step that read it.
RAW_RESPONSES_TABLE = "hadoop_raw_responses"
RAW_RESPONSES_DDL = (
    f"CREATE TABLE IF NOT EXISTS {RAW_RESPONSES_TABLE} "
    "(step VARCHAR, sequence INTEGER, extracted_at TIMESTAMP, body JSON)"
)
# Endpoints whose fetch applies the masking rules to each raw response itself, because it parses the responses before
# returning them (Ranger pages are paged through and v1 is translated to v2).
SELF_MASKED_ENDPOINTS: frozenset[str] = frozenset({"ranger"})
# Steps that read the same response as an earlier step: they reuse its stored bodies from this run's extract instead
# of asking the service again, and fetch only when it stored none (it failed, or an incremental run skipped it).
SHARED_RESPONSE_STEPS: dict[str, str] = {
    "spark_application_attempts": "spark_applications",
    "yarn_scheduler_queue_partitions": "yarn_scheduler_queues",
    "ranger_policy_items": "ranger_policies",
    "ambari_blueprint_configurations": "ambari_blueprint",
}

# TEMP macros, so they never persist into the extract. Each takes a JSON value.
HELPER_MACROS: tuple[str, ...] = (
    # The RM writes a list as an array, a single object, or "\n"/null when empty; anything else is an empty list.
    """CREATE TEMP MACRO hadoop_records(doc, path) AS (
        CASE json_type(doc, path)
            WHEN 'ARRAY' THEN CAST(json_extract(doc, path) AS JSON[])
            WHEN 'OBJECT' THEN [json_extract(doc, path)]
            ELSE CAST([] AS JSON[])
        END)""",
    # A YARN resource map as {"memory-mb":n,...}. The RM may repeat "entry" keys (a parser keeps only the last), so the
    # pairs are read from the text. Values may be quoted. NULL when absent.
    r"""CREATE TEMP MACRO yarn_resource_map(m) AS (
        CASE WHEN m IS NULL THEN NULL ELSE CAST(to_json(map_from_entries(list_transform(
            regexp_extract_all(CAST(m AS VARCHAR), '"key"\s*:\s*"[^"]*"\s*,\s*"value"\s*:\s*"?-?[0-9]+"?'),
            e -> {'k': regexp_extract(e, '"key"\s*:\s*"([^"]*)"', 1),
                  'v': CAST(regexp_extract(e, '"value"\s*:\s*"?(-?[0-9]+)', 1) AS BIGINT)}))) AS VARCHAR) END)""",
    # A Spark attempt time in epoch ms: <name>Epoch, or the text form when only that is reported. An unset time
    # (-1, or 1969-12-31T23:59:59.999GMT) becomes NULL.
    r"""CREATE TEMP MACRO spark_time_ms(att, name) AS (
        NULLIF(COALESCE(
            TRY_CAST(json_extract_string(att, '$.' || name || 'Epoch') AS BIGINT),
            epoch_ms(try_strptime(regexp_replace(json_extract_string(att, '$.' || name), 'GMT$', ''),
                                  '%Y-%m-%dT%H:%M:%S.%g'))
        ), -1))""",
    # A queue's children: queues.queue (capacity scheduler), or childQueues, wrapped as childQueues.queue or bare (fair).
    """CREATE TEMP MACRO child_queues(node) AS (
        CASE
            WHEN json_type(node, '$.queues.queue') IS NOT NULL THEN hadoop_records(node, '$.queues.queue')
            WHEN json_type(node, '$.childQueues.queue') IS NOT NULL THEN hadoop_records(node, '$.childQueues.queue')
            ELSE hadoop_records(node, '$.childQueues')
        END)""",
    # Impala prints up to nanoseconds; DuckDB reads microseconds, so the rest is cut. 1970-01-01 00:00:00 means unset.
    r"""CREATE TEMP MACRO impala_timestamp(s) AS (
        CASE
            WHEN s IS NULL OR trim(s) = '' OR trim(s) LIKE '1970-01-01 00:00:00%' THEN NULL
            ELSE TRY_CAST(regexp_replace(trim(s), '(\.[0-9]{6})[0-9]+$', '\1') AS TIMESTAMP)
        END)""",
    # Impala's compound durations ("257.995ms", "1s156ms", "1m5s") in ms. A bare number, such as "0", is ms.
    r"""CREATE TEMP MACRO impala_duration_ms(s) AS (
        CASE
            WHEN s IS NULL OR trim(s) = '' THEN NULL
            WHEN regexp_full_match(trim(s), '[0-9]+(\.[0-9]+)?') THEN CAST(trim(s) AS DOUBLE)
            WHEN regexp_matches(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$')
            THEN
                COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 1), '') AS DOUBLE), 0) * 3600000
              + COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 2), '') AS DOUBLE), 0) * 60000
              + COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 3), '') AS DOUBLE), 0) * 1000
              + COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 4), '') AS DOUBLE), 0)
              + COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 5), '') AS DOUBLE), 0) / 1000
              + COALESCE(TRY_CAST(NULLIF(regexp_extract(trim(s), '^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+(?:\.[0-9]+)?)s)?(?:([0-9]+(?:\.[0-9]+)?)ms)?(?:([0-9]+(?:\.[0-9]+)?)us)?(?:([0-9]+(?:\.[0-9]+)?)ns)?$', 6), '') AS DOUBLE), 0) / 1000000
            ELSE NULL
        END)""",
    # Impala's binary-unit sizes ("4.11 MB", "205.00 B", "0") in bytes.
    r"""CREATE TEMP MACRO impala_bytes(s) AS (
        CASE
            WHEN s IS NULL OR trim(s) = '' THEN NULL
            WHEN regexp_matches(trim(s), '^[0-9]+(\.[0-9]+)?\s*(B|KB|MB|GB|TB)?$') THEN CAST(ROUND(
                CAST(regexp_extract(trim(s), '^([0-9.]+)', 1) AS DOUBLE) * CASE regexp_extract(trim(s), '([KMGT]?B)$', 1)
                    WHEN 'KB' THEN 1024
                    WHEN 'MB' THEN 1048576
                    WHEN 'GB' THEN 1073741824
                    WHEN 'TB' THEN 1099511627776
                    ELSE 1
                END) AS BIGINT)
            ELSE NULL
        END)""",
)


def run_step(
    *,
    step: str,
    endpoint: Endpoint,
    fetch: Fetch,
    sql_dir: Path,
    db_path: str,
    creds_file: Path,
) -> str:
    """Extract one step and return its status message; raises on failure.

    An incremental run skips an inventory step (``STEP_KINDS``) that already succeeded; a success is recorded.
    """
    run = resolve_run(db_path)
    kind = STEP_KINDS[step]
    if kind is StepKind.INITIAL_ONLY and not run.initial and step in run.completed:
        return SKIPPED_INCREMENTAL
    message, extracted = _extract(
        step=step,
        endpoint=endpoint,
        fetch=fetch,
        sql_dir=sql_dir,
        db_path=db_path,
        creds_file=creds_file,
        run=run,
    )
    if extracted and kind is StepKind.INITIAL_ONLY:
        record_inventory_step(db_path, run, step)
    if extracted and run.initial and step == INITIAL_GATE_STEP:
        record_initial_gate(db_path, run)
    return message


def _extract(
    *,
    step: str,
    endpoint: Endpoint,
    fetch: Fetch,
    sql_dir: Path,
    db_path: str,
    creds_file: Path,
    run: ExtractRun,
) -> tuple[str, bool]:
    """Fetch and write the step. Returns its status message and whether it wrote a table."""
    config = load_hadoop_config(creds_file)
    source = SHARED_RESPONSE_STEPS.get(step)
    shared = stored_bodies(db_path, source) if source else []
    if source and shared:
        # Already masked, and stored, by the source step.
        row_count = write_table(
            step=step,
            sql_dir=sql_dir,
            db_path=db_path,
            bodies=shared,
            params={"distribution": config.distribution},
            store_raw=False,
        )
        return f"{step} extracted {row_count} rows (from the {source} response)", True
    if endpoint in IMPALA_DIRECT_ENDPOINTS:
        clients = _impala_clients(endpoint, config.impala)
        if isinstance(clients, str):
            return clients, False
        failures: list[HadoopApiError] = []
        row_count = write_table(
            step=step,
            sql_dir=sql_dir,
            db_path=db_path,
            bodies=_impala_bodies(step, clients, fetch, config, run, failures),
            params={"distribution": config.distribution},
            streaming=True,
        )
        if failures:
            skipped = "; ".join(str(e) for e in failures)
            return f"{step} extracted {row_count} rows (skipped {len(failures)} unreadable daemon(s): {skipped})", True
        return f"{step} extracted {row_count} rows", True
    if endpoint == "yarn":
        row_count = write_table(
            step=step,
            sql_dir=sql_dir,
            db_path=db_path,
            bodies=[config.mask(body) for body in _yarn_bodies(step, fetch, config, db_path, run)],
            params={"distribution": config.distribution},
        )
        return f"{step} extracted {row_count} rows", True
    if endpoint == "spark_history":
        if config.spark_history is None:
            return "skipped: not configured (hadoop.spark_history is absent)", False
        client = config.spark_history.client(config.spark_history.urls[0])
    elif endpoint == "ambari":
        if config.ambari is None:
            return "skipped: not configured (hadoop.ambari is absent)", False
        client = config.ambari.endpoint.client(config.ambari.endpoint.urls[0])
    elif endpoint == "ranger":
        if config.ranger is None:
            return "skipped: not configured (hadoop.ranger is absent)", False
        client = config.ranger.client(config.ranger.urls[0])
    else:
        cm = config.cloudera_manager
        if cm is None:
            return "skipped: not configured (hadoop.cloudera_manager is absent)", False
        if endpoint == "impala" and not cm.extract_impala_queries:
            return "skipped: not configured (hadoop.cloudera_manager.extract_impala_queries is false)", False
        client = cm.endpoint.client(cm.endpoint.urls[0])

    # Masked before parsing, as the original's SEARCH_REPLACE pipe. The Ranger steps mask each page themselves, before
    # they parse and translate it, so their bodies are not masked twice.
    fetched = fetch(client, config, run)
    masked = fetched if endpoint in SELF_MASKED_ENDPOINTS else (config.mask(body) for body in fetched)
    row_count = write_table(
        step=step,
        sql_dir=sql_dir,
        db_path=db_path,
        bodies=masked,
        params={"distribution": config.distribution},
        streaming=endpoint == "impala",
    )
    if isinstance(fetched, PartialFetch) and fetched.skipped:
        return f"{step} extracted {row_count} rows ({fetched.summary()})", True
    return f"{step} extracted {row_count} rows", True


def _yarn_bodies(step: str, fetch: Fetch, config: HadoopConfig, db_path: str, run: ExtractRun) -> list[str]:
    """The step's bodies from the ACTIVE ResourceManager, probing the RMs only when this run has not found it yet.

    The first YARN step of a run probes ``/ws/v1/cluster/info`` on each RM and records the active one; later steps use
    it directly, and probe again (once) only when it fails, as after a failover that left it unreachable. The
    ``yarn_cluster_info`` step's own request is the probe's, so its body is reused.
    """
    yarn = config.yarn
    if yarn is None:
        raise HadoopConfigError("hadoop.yarn is not configured; the YARN steps need it")
    recorded = run.active_resource_manager
    if recorded in yarn.urls:
        try:
            return list(fetch(yarn.client(recorded), config, run))
        except HadoopApiError as e:
            logger.warning(f"{step}: the active ResourceManager found earlier in this run failed ({e}); probing again")
    client, cluster_info = probe_active_resource_manager(yarn.urls, make_client=yarn.client)
    record_active_resource_manager(db_path, run, client.base_url)
    if step == INITIAL_GATE_STEP:
        return [cluster_info]
    return list(fetch(client, config, run))


def _impala_clients(endpoint: str, impala: ImpalaConfig | None) -> list[RestClient] | str:
    """The clients an Impala step reads, or why the step is skipped."""
    if impala is None:
        return "skipped: not configured (hadoop.impala is absent)"
    if endpoint == "impala_daemons":
        return [impala.endpoint.client(url) for url in impala.endpoint.urls]
    if endpoint == "impala_catalogd":
        url, key = impala.catalogd_url, "catalogd_url"
    else:
        url, key = impala.statestored_url, "statestored_url"
    if url is None:
        return f"skipped: not configured (hadoop.impala.{key} is absent)"
    return [impala.endpoint.client(url)]


def _impala_bodies(
    step: str,
    clients: list[RestClient],
    fetch: Fetch,
    config: HadoopConfig,
    run: ExtractRun,
    failures: list[HadoopApiError],
) -> Iterator[str]:
    """Each daemon's bodies, wrapped with its URL and masked.

    Each daemon is read on its own: one that cannot be read is logged and added to ``failures``, and the others are still
    read, since each coordinator knows only the queries it ran and keeps only the recent ones. When none can be read, the
    error is raised here, while the bodies are being stored, so nothing is stored.
    """
    for client in clients:
        try:
            bodies = list(fetch(client, config, run))
        except HadoopApiError as e:
            logger.warning(f"{step}: skipping the Impala daemon at {client.base_url}: {e}")
            failures.append(e)
            continue
        for body in bodies:
            # Wrapped with the daemon's URL, then masked as a whole so the rules also reach that URL.
            yield config.mask(coordinator_envelope(client.base_url, body))
        if step in FIRST_DAEMON_STEPS:
            return
    if len(failures) == len(clients):
        if len(failures) == 1:
            raise failures[0]
        raise HadoopApiError("No Impala daemon could be read: " + "; ".join(str(e) for e in failures))


def coordinator_envelope(base_url: str, body: str) -> str:
    return '{"coordinator":' + json.dumps(base_url) + ',"body":' + body + "}"


def run_step_script(*, step: str, endpoint: Endpoint, fetch: Fetch, sql_dir: Path) -> None:
    """Step script entry point: run the step and print its status line."""
    db_path, creds_file = arguments_loader(desc=f"Hadoop {step} extract")
    try:
        message = run_step(
            step=step,
            endpoint=endpoint,
            fetch=fetch,
            sql_dir=sql_dir,
            db_path=db_path,
            creds_file=creds_file,
        )
    except Exception as e:  # noqa: BLE001  (reported to the pipeline as a status line, then a non-zero exit)
        logger.error(f"Failed to extract {step}: {e}")
        print(json.dumps({"status": "error", "message": str(e)}))
        sys.exit(1)
    print(json.dumps({"status": "success", "message": message}))


def run_finish_script() -> None:
    """The run's final step: record the run in the tracker and print the status line."""
    db_path, _creds_file = arguments_loader(desc="Hadoop extract tracker")
    try:
        message = finish_run(db_path)
    except Exception as e:  # noqa: BLE001  (reported to the pipeline as a status line, then a non-zero exit)
        logger.error(f"Failed to record the Hadoop extract run: {e}")
        print(json.dumps({"status": "error", "message": str(e)}))
        sys.exit(1)
    print(json.dumps({"status": "success", "message": message}))


def stored_bodies(db_path: str, step: str) -> list[str]:
    """The bodies ``step`` stored in this extract's ``hadoop_raw_responses``, in order."""
    with connect_to_profiler_db(db_path) as conn:
        exists = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?", [RAW_RESPONSES_TABLE]
        ).fetchone()
        if not exists or not exists[0]:
            return []
        rows = conn.execute(
            f"SELECT CAST(body AS VARCHAR) FROM {RAW_RESPONSES_TABLE} WHERE step = ? ORDER BY sequence", [step]
        ).fetchall()
    return [row[0] for row in rows]


def write_table(
    *,
    step: str,
    sql_dir: Path,
    db_path: str,
    bodies: Iterable[str],
    params: dict[str, str],
    streaming: bool = False,
    store_raw: bool = True,
) -> int:
    """Write the step's table from ``bodies``; with ``store_raw``, first keep each body in ``hadoop_raw_responses``.

    The raw bodies are committed before the table is built from them, so a body the step's SQL cannot read (a field of
    an unexpected type, say) fails the step but keeps what was fetched. Storing them replaces the step's earlier bodies
    and drops its earlier table, so the two never disagree. With ``streaming``, one body is in memory at a time.
    """
    sql = (sql_dir / f"{step}.sql").read_text(encoding="utf-8").strip().rstrip(";")
    ddl = (sql_dir / f"{step}_ddl.sql").read_text(encoding="utf-8").strip()
    # DuckDB rejects unused named parameters.
    bound = {name: value for name, value in params.items() if f"${name}" in sql} or None
    with connect_to_profiler_db(db_path) as conn:
        if not store_raw:
            return _build_table(conn, step=step, ddl=ddl, sql=sql, bound=bound, sql_dir=sql_dir, bodies=bodies)
        stored = _store_raw(conn, step=step, bodies=bodies, streaming=streaming)
        try:
            return _build_table(
                conn, step=step, ddl=ddl, sql=sql, bound=bound, sql_dir=sql_dir, stored=stored, streaming=streaming
            )
        except Exception as e:
            raise RuntimeError(
                f"{step}: the {stored} response(s) read are kept in {RAW_RESPONSES_TABLE}, but building the table "
                f"from them failed: {e}"
            ) from e


def _store_raw(conn: duckdb.DuckDBPyConnection, *, step: str, bodies: Iterable[str], streaming: bool) -> int:
    """Replace the step's raw bodies and drop its table, in one transaction; returns the number of bodies stored."""
    conn.begin()
    try:
        conn.execute(f"DROP TABLE IF EXISTS {step}")
        conn.execute(RAW_RESPONSES_DDL)
        conn.execute(f"DELETE FROM {RAW_RESPONSES_TABLE} WHERE step = ?", [step])
        extracted_at = datetime.now(timezone.utc).replace(tzinfo=None)
        stored = 0
        if streaming:
            for stored, body in enumerate(bodies, start=1):
                conn.execute(
                    f"INSERT INTO {RAW_RESPONSES_TABLE} VALUES (?, ?, ?, CAST(? AS JSON))",
                    [step, stored, extracted_at, body],
                )
        else:
            docs = list(bodies)
            stored = len(docs)
            conn.register("_bodies", pd.DataFrame({"sequence": range(1, stored + 1), "doc": docs}))
            conn.execute(
                f"INSERT INTO {RAW_RESPONSES_TABLE} "
                "SELECT ?, CAST(sequence AS INTEGER), ?, CAST(doc AS JSON) FROM _bodies ORDER BY sequence",
                [step, extracted_at],
            )
            conn.unregister("_bodies")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stored


def _build_table(
    conn: duckdb.DuckDBPyConnection,
    *,
    step: str,
    ddl: str,
    sql: str,
    bound: dict[str, str] | None,
    sql_dir: Path,
    bodies: Iterable[str] | None = None,
    stored: int = 0,
    streaming: bool = False,
) -> int:
    """Build the step's table in one transaction, from ``bodies`` or else from the step's ``stored`` raw bodies.

    The SQL reads every body at once, except with ``streaming``, where it reads one body at a time.
    """
    conn.begin()
    try:
        for macro in HELPER_MACROS:
            conn.execute(macro)
        conn.execute("CREATE TEMP TABLE raw_documents (doc JSON)")
        conn.execute(f"DROP TABLE IF EXISTS {step}")
        conn.execute(ddl)
        if bodies is not None:
            docs = list(bodies)
            conn.register("_bodies", pd.DataFrame({"sequence": range(1, len(docs) + 1), "doc": docs}))
            conn.execute("INSERT INTO raw_documents SELECT CAST(doc AS JSON) FROM _bodies ORDER BY sequence")
            conn.unregister("_bodies")
            conn.execute(f"INSERT INTO {step} SELECT * FROM ({sql})", bound)
        elif not streaming:
            conn.execute(
                f"INSERT INTO raw_documents SELECT body FROM {RAW_RESPONSES_TABLE} WHERE step = ? ORDER BY sequence",
                [step],
            )
            conn.execute(f"INSERT INTO {step} SELECT * FROM ({sql})", bound)
        else:
            for sequence in range(1, stored + 1):
                conn.execute("DELETE FROM raw_documents")
                conn.execute(
                    f"INSERT INTO raw_documents SELECT body FROM {RAW_RESPONSES_TABLE} WHERE step = ? AND sequence = ?",
                    [step, sequence],
                )
                conn.execute(f"INSERT INTO {step} SELECT * FROM ({sql})", bound)
        # Optional work across all bodies, such as one row per query when a query is on several pages.
        after_load = sql_dir / f"{step}_after_load.sql"
        if after_load.exists():
            conn.execute(after_load.read_text(encoding="utf-8"))
        row_count = conn.execute(f"SELECT COUNT(*) FROM {step}").fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return int(row_count[0]) if row_count else 0
