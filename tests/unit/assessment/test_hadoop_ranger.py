"""Ranger steps: v2 reads and paging, the v1 fallback, the step SQL over the ranger_*.json captures, and the runner."""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest

from databricks.labs.lakebridge.resources.assessments.hadoop import endpoints, extract, hadoop_config, ranger
from databricks.labs.lakebridge.resources.assessments.hadoop.extract_runs import ExtractRun
from databricks.labs.lakebridge.resources.assessments.hadoop.hadoop_config import parse_hadoop_config
from databricks.labs.lakebridge.resources.assessments.hadoop.rest_client import HadoopHttpError, RestClient

RUN = ExtractRun(run_db="extract.db", initial=True)  # the direct calls below read the initial run

_FIXTURES = Path(__file__).resolve().parents[2] / "resources" / "assessments" / "hadoop"
_SQL_DIR = Path(extract.__file__).resolve().parent
_RANGER_URL = "https://ranger.example.net:6182"
_V2_SERVICE = "/service/public/v2/api/service"
_V2_POLICY = "/service/public/v2/api/policy"
_V1_REPOSITORY = "/service/public/api/repository"
_V1_POLICY = "/service/public/api/policy"

Handler = Callable[[str, dict], str]


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _fixture_json(name: str) -> Any:
    return json.loads(_fixture(name))


class _Ranger:
    """Stands in for RestClient: answers each GET from a handler and records the path and parameters."""

    base_url = _RANGER_URL

    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self.requests: list[tuple[str, dict]] = []

    def get_text(self, path: str, params: dict | None = None) -> str:
        request_params = dict(params or {})
        self.requests.append((path, request_params))
        return self._handler(path, request_params)

    def get_json(self, path: str, params: dict | None = None) -> Any:
        return json.loads(self.get_text(path, params))

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]


def _client(handler: Handler) -> tuple[RestClient, _Ranger]:
    fake = _Ranger(handler)
    return cast(RestClient, fake), fake


def _not_found(path: str) -> HadoopHttpError:
    return HadoopHttpError(f"GET {path} from {_RANGER_URL} returned HTTP 404", status_code=404, body="")


def _page(rows: list[Any], params: dict, *, cap: int | None = None) -> list[Any]:
    start = int(params.get("startIndex", 0))
    size = int(params.get("pageSize", len(rows)))
    if cap is not None:
        size = min(size, cap)
    return rows[start : start + size]


def _ranger_2_9(path: str, params: dict) -> str:
    """The v2 API answers the service and policy lists."""
    if path == _V2_SERVICE:
        return _fixture("ranger_services_v2.json")
    if path == _V2_POLICY:
        return json.dumps(_page(_fixture_json("ranger_policies_v2.json"), params))
    raise AssertionError(f"unexpected request {path} {params}")


def _config() -> Any:
    return parse_hadoop_config(
        {"distribution": "hdp", "ranger": {"url": _RANGER_URL, "auth": "basic", "username": "admin", "password": "pw"}}
    )


def _load(step: str, bodies: list[str], tmp_path: Path) -> duckdb.DuckDBPyConnection:
    tmp_path.mkdir(parents=True, exist_ok=True)
    write: dict[str, Any] = {
        "step": step,
        "sql_dir": _SQL_DIR,
        "db_path": str(tmp_path / "extract.db"),
        "bodies": bodies,
        "params": {"distribution": "hdp"},
    }
    extract.write_table(**write)
    return duckdb.connect(write["db_path"], read_only=True)


def _extract(step: str, fetch: Callable[[RestClient, Any, ExtractRun], list[str]], handler: Handler, tmp_path: Path):
    client, _ = _client(handler)
    return _load(step, fetch(client, _config(), RUN), tmp_path)


# ---- v2 reads against the Ranger capture -------------------------------------------------------------------------


def test_services_are_read_from_v2_with_all_four_services(tmp_path: Path) -> None:
    with _extract("ranger_services", endpoints.ranger_services, _ranger_2_9, tmp_path) as conn:
        rows = conn.execute(
            "SELECT name, service_type, is_enabled, tag_service FROM ranger_services ORDER BY id"
        ).fetchall()

    # sim_yarn and sim_tag are the services the v1 API leaves out.
    assert rows == [
        ("sim_hadoop", "hdfs", True, "sim_tag"),
        ("sim_tag", "tag", True, None),
        ("sim_hive", "hive", True, "sim_tag"),
        ("sim_yarn", "yarn", True, "sim_tag"),
    ]


def test_service_configs_are_kept_as_ranger_returns_them(tmp_path: Path) -> None:
    with _extract("ranger_services", endpoints.ranger_services, _ranger_2_9, tmp_path) as conn:
        configs = conn.execute("SELECT configs FROM ranger_services WHERE name = 'sim_hadoop'").fetchone()[0]

    parsed = json.loads(configs)
    # Ranger masks the password itself; the profiler does not redact anything else.
    assert parsed["password"] == "*****"
    assert parsed["fs.default.name"] == "hdfs://ranger-sim-nn:8020"


def test_policies_are_one_row_each_with_masking_and_row_filter_mapped(tmp_path: Path) -> None:
    with _extract("ranger_policies", endpoints.ranger_policies, _ranger_2_9, tmp_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM ranger_policies").fetchone()
        by_type = conn.execute(
            "SELECT policy_type, policy_type_code, COUNT(*) FROM ranger_policies GROUP BY ALL ORDER BY policy_type_code"
        ).fetchall()
        by_service = conn.execute(
            "SELECT service, COUNT(*) FROM ranger_policies GROUP BY service ORDER BY service"
        ).fetchall()
        masking = conn.execute("SELECT name, resources FROM ranger_policies WHERE policy_type = 'masking'").fetchall()
        row_filter = conn.execute("SELECT name FROM ranger_policies WHERE policy_type = 'row_filter'").fetchall()

    assert total == (24,)
    assert by_type == [("access", 0, 22), ("masking", 1, 1), ("row_filter", 2, 1)]
    # Every service's policies are present, including the YARN and tag ones that the v1 API drops.
    assert by_service == [("sim_hadoop", 7), ("sim_hive", 13), ("sim_tag", 1), ("sim_yarn", 3)]
    assert [name for name, _ in masking] == ["customers-email-mask"]
    assert json.loads(masking[0][1])["column"]["values"] == ["email"]
    assert row_filter == [("orders-emea-rowfilter",)]


def test_disabled_policies_are_kept_and_flagged(tmp_path: Path) -> None:
    with _extract("ranger_policies", endpoints.ranger_policies, _ranger_2_9, tmp_path) as conn:
        disabled = conn.execute(
            "SELECT name, service FROM ranger_policies WHERE NOT is_enabled ORDER BY name"
        ).fetchall()

    assert disabled == [("legacy-tmp-open", "sim_hadoop"), ("queue-admin", "sim_yarn")]


def test_policy_items_are_flattened_one_row_per_item(tmp_path: Path) -> None:
    with _extract("ranger_policy_items", endpoints.ranger_policies, _ranger_2_9, tmp_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM ranger_policy_items").fetchone()
        kinds = conn.execute(
            "SELECT item_kind, COUNT(*) FROM ranger_policy_items GROUP BY item_kind ORDER BY item_kind"
        ).fetchall()
        mask = conn.execute(
            "SELECT policy_name, mask_type, users, groups FROM ranger_policy_items WHERE item_kind = 'data_mask'"
        ).fetchall()
        row_filter = conn.execute(
            "SELECT policy_name, row_filter_expr, groups FROM ranger_policy_items WHERE item_kind = 'row_filter'"
        ).fetchall()
        deny = conn.execute(
            "SELECT policy_name, groups FROM ranger_policy_items WHERE item_kind = 'deny' ORDER BY policy_name"
        ).fetchall()

    assert total == (31,)
    assert kinds == [("allow", 26), ("data_mask", 1), ("deny", 3), ("row_filter", 1)]
    assert mask == [("customers-email-mask", "MASK_HASH", None, '["analysts"]')]
    assert row_filter == [("orders-emea-rowfilter", "region = 'EMEA'", '["analysts"]')]
    assert {name for name, _ in deny} == {"finance-readers", "EXPIRES_ON", "payroll-hr-only"}


def test_policy_item_accesses_and_delegate_admin_are_kept_as_json(tmp_path: Path) -> None:
    with _extract("ranger_policy_items", endpoints.ranger_policies, _ranger_2_9, tmp_path) as conn:
        hdfs_root = conn.execute(
            "SELECT users, accesses, delegate_admin FROM ranger_policy_items "
            "WHERE policy_name = 'all - path' AND item_kind = 'allow'"
        ).fetchone()

    users, accesses, delegate_admin = hdfs_root
    assert json.loads(users) == ["hdfs"]
    assert [a["type"] for a in json.loads(accesses)] == ["read", "write", "execute"]
    assert delegate_admin is True


# ---- paging ----------------------------------------------------------------------------------------------------------


def test_v2_paging_reads_past_a_capped_page_and_dedupes_repeated_rows() -> None:
    policies = _fixture_json("ranger_policies_v2.json")

    def capped(path: str, params: dict) -> str:
        # The server caps pages at 10 rows and repeats the row before each page, as a shifted cursor can.
        if path != _V2_POLICY:
            raise AssertionError(path)
        start = int(params["startIndex"])
        first = max(start - 1, 0)
        return json.dumps(policies[first : start + min(int(params["pageSize"]), 10)])

    client, fake = _client(capped)
    rows = ranger.list_policies(client)

    ids = [row["id"] for row in rows]
    assert len(ids) == 24 and len(set(ids)) == 24
    assert [params["startIndex"] for path, params in fake.requests] == [0, 10, 21, 25]
    assert all(params["pageSize"] == ranger.PAGE_SIZE for _, params in fake.requests)


def test_v2_paging_stops_when_the_server_ignores_the_start_index(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    policies = _fixture_json("ranger_policies_v2.json")[:5]
    client, fake = _client(lambda path, params: json.dumps(policies))

    assert len(ranger.list_policies(client)) == 5
    assert len(fake.requests) == 2  # the second page adds nothing, so the read ends
    assert "ignores startIndex; the 5 rows read so far are kept" in caplog.text


def test_v2_paging_to_the_end_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    policies = _fixture_json("ranger_policies_v2.json")
    client, _ = _client(lambda path, params: json.dumps(_page(policies, params, cap=10)))

    assert len(ranger.list_policies(client)) == 24
    assert "startIndex" not in caplog.text


@pytest.mark.parametrize("missing_id", [None, "absent", ["not", "hashable"]], ids=["null", "absent", "a list"])
def test_v2_paging_stops_when_the_server_ignores_the_start_index_and_rows_have_no_id(missing_id: Any) -> None:
    rows = []
    for policy in _fixture_json("ranger_policies_v2.json")[:5]:
        row = {key: value for key, value in policy.items() if key != "id"}
        if missing_id != "absent":
            row["id"] = missing_id
        rows.append(row)
    client, fake = _client(lambda path, params: json.dumps(rows))

    assert len(ranger.list_policies(client)) == 5
    assert len(fake.requests) == 2  # the second page repeats the first, so the read ends


def test_v2_paging_keeps_distinct_rows_without_an_id_across_pages() -> None:
    rows = [{"name": f"policy-{i}", "service": "sim_hive"} for i in range(7)]
    client, fake = _client(lambda path, params: json.dumps(_page(rows, params, cap=3)))

    assert [row["name"] for row in ranger.list_policies(client)] == [f"policy-{i}" for i in range(7)]
    assert [params["startIndex"] for _, params in fake.requests] == [0, 3, 6, 7]


def test_v2_services_are_paged_like_policies() -> None:
    """Ranger caps list pages (ranger.db.maxrows.default); services must be read past the first page."""
    services = [{"id": i, "name": f"svc{i}", "type": "hdfs"} for i in range(1, 8)]

    def capped(path: str, params: dict) -> str:
        if path != ranger.V2_SERVICE_PATH:
            raise AssertionError(path)
        start = int(params["startIndex"])
        return json.dumps(services[start : start + 3])

    client, fake = _client(capped)

    assert [row["id"] for row in ranger.list_services(client)] == list(range(1, 8))
    assert len(fake.requests) > 1


def test_v1_paging_follows_total_count() -> None:
    """The legacy v1 lists report totalCount; a server that caps its pages is read page by page."""
    repositories = _fixture_json("ranger_repository_v1.json")["vXRepositories"]

    def capped(path: str, params: dict) -> str:
        if path.startswith("/service/public/v2/"):
            raise _not_found(path)
        return json.dumps({"vXRepositories": _page(repositories, params, cap=1), "totalCount": len(repositories)})

    client, fake = _client(capped)
    rows = ranger.list_services(client)

    assert len(rows) == len(repositories) == 2
    assert [params["startIndex"] for path, params in fake.requests if path == _V1_REPOSITORY] == [0, 1]


# ---- v1 fallback and errors ------------------------------------------------------------------------------------------


def _ranger_v1_only(path: str, params: dict) -> str:
    """A Ranger with no v2 API: v2 answers 404, and the v1 calls answer from the 2.9.0 capture."""
    if path.startswith("/service/public/v2/"):
        raise _not_found(path)
    if path == _V1_REPOSITORY:
        return _fixture("ranger_repository_v1.json")
    if path == _V1_POLICY:
        return _fixture("ranger_policy_v1.json")
    return _ranger_2_9(path, params)


def test_services_fall_back_to_v1_with_a_warning(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    caplog.set_level(logging.WARNING)
    with _extract("ranger_services", endpoints.ranger_services, _ranger_v1_only, tmp_path) as conn:
        rows = conn.execute(
            "SELECT name, service_type, is_enabled, create_time FROM ranger_services ORDER BY id"
        ).fetchall()
        configs = conn.execute("SELECT configs FROM ranger_services WHERE name = 'sim_hadoop'").fetchone()[0]

    assert [row[:3] for row in rows] == [("sim_hadoop", "hdfs", True), ("sim_hive", "hive", True)]
    assert rows[0][3] is not None  # v1 gives ISO timestamps, which are converted to the v2 epoch form
    assert json.loads(configs)["fs.default.name"] == "hdfs://ranger-sim-nn:8020"
    assert "v2" in caplog.text and "under-reports" in caplog.text


def test_policies_fall_back_to_v1_and_translate_permission_maps(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    caplog.set_level(logging.WARNING)
    with _extract("ranger_policy_items", endpoints.ranger_policies, _ranger_v1_only, tmp_path) as conn:
        items = conn.execute("SELECT COUNT(*) FROM ranger_policy_items").fetchone()
        kinds = conn.execute("SELECT DISTINCT item_kind FROM ranger_policy_items").fetchall()
        root = conn.execute(
            "SELECT users, accesses, delegate_admin FROM ranger_policy_items WHERE policy_name = 'all - path'"
        ).fetchone()
    with _extract("ranger_policies", endpoints.ranger_policies, _ranger_v1_only, tmp_path / "policies") as conn:
        policies = conn.execute("SELECT COUNT(*), COUNT(DISTINCT policy_type) FROM ranger_policies").fetchone()

    # v1 returned 20 of its 24 policies in the capture; the translated policies are the 20 it returned.
    assert policies == (20, 1)
    assert items[0] > 0 and kinds == [("allow",)]
    users, accesses, delegate_admin = root
    assert json.loads(users) == ["hdfs"]
    assert [a["type"] for a in json.loads(accesses)] == ["read", "write", "execute"]
    assert delegate_admin is True  # the v1 "admin" permission is the delegate-admin flag
    assert "v2" in caplog.text


def test_v1_policy_resources_are_split_on_commas() -> None:
    client, _ = _client(_ranger_v1_only)
    resources = {policy["id"]: policy["resources"] for policy in ranger.list_policies(client)}

    def values(policy_id: int) -> dict[str, list[str]]:
        return {kind: resource["values"] for kind, resource in resources[policy_id].items()}

    assert values(16) == {"resourceName": ["/data/staging", "/data/warehouse"]}
    assert values(20) == {"resourceName": ["/hr_db/payroll/"], "database": ["hr_db"], "table": ["payroll"]}
    assert values(21) == {
        "resourceName": ["/sales/customers/email"],
        "database": ["sales"],
        "table": ["customers"],
        "column": ["email"],
    }
    assert values(6) == {"resourceName": ["/*/*/*"], "database": ["*"], "table": ["*"], "column": ["*"]}


def test_v1_multi_value_hive_policy_is_split_into_each_value() -> None:
    # The shape Ranger 2.9.0's v1 API returns for a Hive policy on two databases, tables and columns.
    policy = {
        "id": 25,
        "policyName": "multi-db",
        "repositoryType": "hive",
        "resourceName": "/db_a/t1/c1, /db_b/t1/c1,/db_a/t2/c1,,/db_b/t2/c1",
        "databases": "db_a,db_b",
        "tables": "t1,t2",
        "columns": "c1,c2",
        "permMapList": [],
    }

    def v1_only(path: str, _params: dict) -> str:
        if path.startswith("/service/public/v2/"):
            raise _not_found(path)
        return json.dumps({"vXPolicies": [policy], "totalCount": 1})

    client, _ = _client(v1_only)
    [translated] = ranger.list_policies(client)
    resources = {kind: resource["values"] for kind, resource in translated["resources"].items()}

    assert resources == {
        "resourceName": ["/db_a/t1/c1", "/db_b/t1/c1", "/db_a/t2/c1", "/db_b/t2/c1"],
        "database": ["db_a", "db_b"],
        "table": ["t1", "t2"],
        "column": ["c1", "c2"],
    }


def test_other_policy_errors_are_not_treated_as_a_missing_v2_api() -> None:
    def server_error(path: str, params: dict) -> str:
        raise HadoopHttpError(f"GET {path} returned HTTP 500", status_code=500, body="")

    client, fake = _client(server_error)
    with pytest.raises(HadoopHttpError, match="500"):
        ranger.list_policies(client)
    assert fake.paths() == [_V2_POLICY]


# ---- the step runner -----------------------------------------------------------------------------------------------


def test_ranger_steps_are_skipped_when_ranger_is_absent(tmp_path: Path) -> None:
    creds = tmp_path / ".credentials.yml"
    creds.write_text("hadoop:\n  distribution: hdp\n", encoding="utf-8")
    db_path = tmp_path / "extract.db"

    message = extract.run_step(
        step="ranger_policies",
        endpoint="ranger",
        fetch=lambda *_: pytest.fail("no request should be made"),
        sql_dir=_SQL_DIR,
        db_path=str(db_path),
        creds_file=creds,
    )

    assert message == "skipped: not configured (hadoop.ranger is absent)"
    assert not db_path.exists()


def test_run_step_writes_the_policies_table_from_the_configured_ranger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, fake = _client(_ranger_2_9)
    built: list[tuple] = []

    def build(base_url: str, **kwargs: Any) -> RestClient:
        built.append((base_url, kwargs["username"], kwargs["password"]))
        return client

    monkeypatch.setattr(hadoop_config, "RestClient", build)
    creds = tmp_path / ".credentials.yml"
    creds.write_text(
        "hadoop:\n  distribution: hdp\n  ranger:\n    url: "
        + _RANGER_URL
        + "\n    username: admin\n    password: pw\n",
        encoding="utf-8",
    )

    message = extract.run_step(
        step="ranger_policies",
        endpoint="ranger",
        fetch=endpoints.ranger_policies,
        sql_dir=_SQL_DIR,
        db_path=str(tmp_path / "extract.db"),
        creds_file=creds,
    )

    assert message == "ranger_policies extracted 24 rows"
    assert built == [(_RANGER_URL, "admin", "pw")]
    assert _V2_POLICY in fake.paths()


# ---- masking -------------------------------------------------------------------------------------------------------


def _run_masked_policies(handler: Handler, rules: str, tmp_path: Path) -> duckdb.DuckDBPyConnection:
    """Run the ranger_policies step against ``handler`` with ``rules`` as the masking rules file."""
    client, _ = _client(handler)
    rules_file = tmp_path / "sed.txt"
    rules_file.write_text(rules, encoding="utf-8")
    creds = tmp_path / ".credentials.yml"
    creds.write_text(
        "hadoop:\n  distribution: hdp\n"
        f"  search_replace_file: {rules_file}\n"
        f"  ranger:\n    url: {_RANGER_URL}\n    username: admin\n    password: pw\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "extract.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hadoop_config, "RestClient", lambda *_args, **_kwargs: client)
        extract.run_step(
            step="ranger_policies",
            endpoint="ranger",
            fetch=endpoints.ranger_policies,
            sql_dir=_SQL_DIR,
            db_path=str(db_path),
            creds_file=creds,
        )
    return duckdb.connect(str(db_path), read_only=True)


def test_masking_rules_run_once_on_the_raw_v2_body(tmp_path: Path) -> None:
    # As Ranger writes it: no spaces after separators, and non-ASCII text as is.
    body = (
        '[{"id":1,"service":"sim_hadoop","name":"etl","description":"Données de la société",'
        '"resources":{"path":{"values":["/data/société"]}},"policyItems":[{"users":["etl_svc"]}]}]'
    )

    def ranger_v2(_path: str, params: dict) -> str:
        return body if int(params.get("startIndex", 0)) == 0 else "[]"

    rules = 's/"description":"[^"]*"/"description":"x"/g\ns/société/masked-1/g\ns/etl_svc/etl_svc_m/g\n'
    with _run_masked_policies(ranger_v2, rules, tmp_path) as conn:
        [(description, resources)] = conn.execute("SELECT description, resources FROM ranger_policies").fetchall()
        [(stored,)] = conn.execute("SELECT CAST(body AS VARCHAR) FROM hadoop_raw_responses").fetchall()

    assert description == "x"
    assert json.loads(resources) == {"path": {"values": ["/data/masked-1"]}}
    assert "soci" not in stored and "\\u00e9" not in stored
    assert "etl_svc_m" in stored and "etl_svc_m_m" not in stored  # the rules ran once


def test_masking_rules_match_the_raw_v1_body(tmp_path: Path) -> None:
    # A rule written against v1's own field names, which the translation renames to the v2 ones.
    rules = 's/"policyName":"payroll-hr-only"/"policyName":"masked-policy"/g\ns/hr_db/masked_db/g\n'
    with _run_masked_policies(_ranger_v1_only, rules, tmp_path) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM ranger_policies").fetchall()}
        [(resources,)] = conn.execute("SELECT resources FROM ranger_policies WHERE name = 'masked-policy'").fetchall()

    assert "masked-policy" in names and "payroll-hr-only" not in names
    assert json.loads(resources)["database"] == {"values": ["masked_db"]}
