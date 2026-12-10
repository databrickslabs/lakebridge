"""Apache Ranger Admin helpers shared by the ``ranger_*`` steps.

The original profiler reads the legacy v1 API, which under-reports: it leaves out the YARN and tag services and some
policies, despite its ``totalCount``. So the v2 API is read, and v1 only when v2 answers 404, with a warning.

v1 bodies (``vXRepositories``/``vXPolicies``) are translated to the v2 array shape, so the SQL reads one shape; v1 has
only allow items. As the original, only services and policies are read.

The masking rules run on each raw page before it is parsed, as the original's ``SEARCH_REPLACE`` pipe, so a rule written
against Ranger's own output (v1 or v2) matches; the steps then store the pages' rows as compact JSON.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from databricks.labs.lakebridge.resources.assessments.hadoop.rest_client import HadoopHttpError, RestClient, parse_json

logger = logging.getLogger(__name__)

V2_SERVICE_PATH = "/service/public/v2/api/service"
V2_POLICY_PATH = "/service/public/v2/api/policy"
V1_REPOSITORY_PATH = "/service/public/api/repository"
V1_POLICY_PATH = "/service/public/api/policy"

PAGE_SIZE = 500
_NOT_FOUND = 404
_V1_WARNING = (
    "Ranger's v2 %s API is not available (HTTP 404), so the profiler reads the legacy v1 API. "
    "On Ranger 2.x the v1 API under-reports YARN and tag services and policies; the result may be incomplete."
)

# A page fetcher: start index -> (rows, the server's total or None).
PageFetch = Callable[[int], tuple[list[Any], int | None]]
# The masking rules, applied to each raw page before it is parsed.
Mask = Callable[[str], str]


def _unmasked(text: str) -> str:
    return text


def list_services(client: RestClient, *, mask: Mask = _unmasked) -> list[dict[str, Any]]:
    """Every Ranger service, in the v2 shape (v1 when v2 is absent)."""
    try:
        return _page_through(_list_page(client, V2_SERVICE_PATH, mask))
    except HadoopHttpError as e:
        if e.status_code != _NOT_FOUND:
            raise
        logger.warning(_V1_WARNING % "service")
        repositories = _page_through(_wrapped_page(client, V1_REPOSITORY_PATH, "vXRepositories", mask))
        return [_repository_as_service(repository) for repository in repositories]


def list_policies(client: RestClient, *, mask: Mask = _unmasked) -> list[dict[str, Any]]:
    """Every policy, in the v2 shape (v1, translated, when v2 is absent)."""
    try:
        return _page_through(_list_page(client, V2_POLICY_PATH, mask))
    except HadoopHttpError as e:
        if e.status_code != _NOT_FOUND:
            raise
    logger.warning(_V1_WARNING % "policy")
    policies = _page_through(_wrapped_page(client, V1_POLICY_PATH, "vXPolicies", mask))
    return [_policy_as_v2(policy) for policy in policies]


def _get_page(client: RestClient, path: str, start: int, mask: Mask) -> Any:
    """One page, masked as Ranger sent it, then parsed."""
    text = client.get_text(path, {"pageSize": PAGE_SIZE, "startIndex": start})
    return parse_json(mask(text), path, client.base_url)


def _list_page(client: RestClient, path: str, mask: Mask) -> PageFetch:
    """One page of a v2 endpoint, which answers with a top-level array."""

    def fetch(start: int) -> tuple[list[Any], int | None]:
        body = _get_page(client, path, start, mask)
        return (body if isinstance(body, list) else []), None

    return fetch


def _wrapped_page(client: RestClient, path: str, key: str, mask: Mask) -> PageFetch:
    """One page of an endpoint that wraps its rows in ``key`` and reports ``totalCount``."""

    def fetch(start: int) -> tuple[list[Any], int | None]:
        body = _get_page(client, path, start, mask)
        if not isinstance(body, dict):
            return [], None
        rows = body.get(key)
        total = body.get("totalCount")
        return (rows if isinstance(rows, list) else []), (total if isinstance(total, int) else None)

    return fetch


def _page_through(fetch_page: PageFetch) -> list[dict[str, Any]]:
    """Read pages until one adds no new rows or the total is reached, deduplicating by ``id`` (or content).

    The next start is the count returned, so a smaller server page size still reads to the end, and a server or proxy
    that ignores ``startIndex`` stops instead of looping: its next page repeats rows already read, which a row without
    an ``id`` is recognised by too.
    """
    collected: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    start = 0
    while True:
        rows, total = fetch_page(start)
        added = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = _row_key(row)
            if key in seen:
                continue
            seen.add(key)
            collected.append(row)
            added += 1
        if rows and not added:
            # Ranger answers a start past the end with no rows; repeating rows means startIndex was ignored.
            logger.warning(
                f"Ranger returned only rows already read for startIndex={start}, so it (or a proxy in front of it) "
                f"ignores startIndex; the {len(collected)} rows read so far are kept, and any later rows are missing"
            )
            break
        start += len(rows)
        if not rows:
            break
        if total is not None and start >= total:
            break
    return collected


def _row_key(row: dict[str, Any]) -> tuple[str, Any]:
    """A row's identity: its ``id``, or, without a usable one, its whole content."""
    row_id = row.get("id")
    if isinstance(row_id, (str, int)) and not isinstance(row_id, bool):
        return ("id", row_id)
    return ("content", json.dumps(row, sort_keys=True, default=str))


def _split_values(values: Any) -> list[str]:
    """v1 resource values as a list: v1 sends one comma-separated string (``"db_a,db_b"``), v2 a list."""
    if isinstance(values, str):
        return [value.strip() for value in values.split(",") if value.strip()]
    return [str(value) for value in values or []]


def _policy_as_v2(policy: dict[str, Any]) -> dict[str, Any]:
    """A v1 policy in the v2 shape. v1 lists resources by kind or name; ``permMapList`` ``admin`` is delegate admin.

    Each v1 resource is one comma-separated string, ``resourceName`` included: HDFS lists its paths, and Hive one
    ``/db/table/column`` path per combination of the listed databases, tables and columns.
    """
    resources: dict[str, Any] = {}
    for kind, key in (
        ("resourceName", "resourceName"),
        ("database", "databases"),
        ("table", "tables"),
        ("column", "columns"),
        ("udf", "udfs"),
    ):
        values = _split_values(policy.get(key))
        if values:
            resources[kind] = {"values": values}

    items = []
    for grant in policy.get("permMapList") or []:
        perms = grant.get("permList") or []
        items.append(
            {
                "users": list(grant.get("userList") or []),
                "groups": list(grant.get("groupList") or []),
                "accesses": [{"type": perm, "isAllowed": True} for perm in perms if perm != "admin"],
                "delegateAdmin": "admin" in perms,
            }
        )
    return {
        "id": policy.get("id"),
        "guid": None,
        "isEnabled": policy.get("isEnabled"),
        "version": _int_or_none(policy.get("version")),
        "service": policy.get("repositoryName"),
        "serviceType": policy.get("repositoryType"),
        "name": policy.get("policyName"),
        "policyType": _int_or_none(policy.get("policyType")) or 0,
        "description": policy.get("description"),
        "isAuditEnabled": policy.get("isAuditEnabled"),
        "resources": resources,
        "policyItems": items,
    }


def _repository_as_service(repository: dict[str, Any]) -> dict[str, Any]:
    """A v1 repository as the v2 service shape."""
    return {
        "id": repository.get("id"),
        "name": repository.get("name"),
        "type": repository.get("repositoryType"),
        "displayName": repository.get("name"),
        "description": repository.get("description"),
        "isEnabled": repository.get("isActive"),
        "version": _int_or_none(repository.get("version")),
        "createTime": _epoch_ms(repository.get("createDate")),
        "updateTime": _epoch_ms(repository.get("updateDate")),
        "createdBy": repository.get("owner"),
        "updatedBy": repository.get("updatedBy"),
        "configs": _json_object(repository.get("config")),
    }


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _epoch_ms(text: Any) -> int | None:
    """A v1 ISO-8601 UTC timestamp as v2's epoch milliseconds."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _json_object(text: Any) -> dict[str, Any]:
    """A v1 repository's configs, which v1 sends as a JSON string."""
    if isinstance(text, dict):
        return text
    if not isinstance(text, str) or not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
