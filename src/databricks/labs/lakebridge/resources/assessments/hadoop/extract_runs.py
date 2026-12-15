"""Initial and incremental runs, decided as the original profiler decides them.

As with the original's ``ExtractTracker/initialrun.txt``, the initial extract is recorded only when a run completes it
after the ResourceManager check; until then every run is initial. Later runs are incremental: recent history only, and
no inventory already collected. The tracker is ``hadoop_extract_tracker.json`` next to the run's DuckDB file:

* ``initial_run_db``: the file of the run doing, or last doing, the initial extract, so a run's steps agree.
* ``initial_completed``: set by the final step when this initial run's ``yarn_cluster_info`` succeeded.
* ``yarn_cluster_info_run_db``: the run whose ``yarn_cluster_info`` last succeeded.
* ``completed_inventory_steps``: inventory steps (``STEP_KINDS``) done in the initial extract; incremental runs skip
  them, and the rest run again, which finishes a partly failed initial extract.
* ``started_runs``: the runs that started an initial extract in this tracker (the last ``STARTED_RUNS_KEPT``).
* ``active_resource_manager``: the run, and the URL, of the ResourceManager a run's first YARN step found ACTIVE, so its
  later YARN steps use it without probing every RM again; any run records its own, on any kind of run.

A run that finds another run's unfinished initial extract starts it again, but only once: at its first step, before it
has started one. A run whose extract another run has since started again does not take it back; it extracts into its
own DuckDB file and records nothing, so two overlapping initial runs cannot keep resetting each other and the later one
completes the extract. A run that crashed is replaced by the next run, which has not started one yet. Deleting the
tracker forces a new one. A run records into the tracker only while it is the one it resolved (same
``initial_run_db``, same completion), so overlapping runs in one folder cannot credit a step to a DuckDB file that does
not hold its data. Each read and update
of the tracker holds an operating-system lock on ``hadoop_extract_tracker.json.lock``, so a scheduled run and a manual
one cannot interleave them; the system releases the lock when a process ends, so a crashed run leaves no lock behind.
The lock file is kept: removing it while another run holds it would let a third run lock a new file.
"""

import contextlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

TRACKER_FILE_NAME = "hadoop_extract_tracker.json"
LOCK_FILE_NAME = f"{TRACKER_FILE_NAME}.lock"
# A run holds the lock only to read and update the tracker, so a long wait means a stuck process.
LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_RETRY_SECONDS = 0.05
# Run file names are unique (the run's start time), and only overlapping runs need to be told apart.
STARTED_RUNS_KEPT = 20
SKIPPED_INCREMENTAL = "skipped: incremental run (initial extract already collected)"
# Its success completes the initial extract (the original's active-RM check).
INITIAL_GATE_STEP = "yarn_cluster_info"
# A run's final step: it writes no table, only the tracker.
RECORD_STEP = "hadoop_extract_tracker"


class StepKind(Enum):
    """When a step runs: every run, or the initial run only (inventory)."""

    EVERY_RUN = "every_run"
    INITIAL_ONLY = "initial_only"


_E = StepKind.EVERY_RUN
_I = StepKind.INITIAL_ONLY

# Every step of pipeline_config.yml, exactly once. Tests check this against the pipeline file.
STEP_KINDS: Mapping[str, StepKind] = {
    # YARN: the cluster identity and the application history run every time. The inventory is initial only.
    "yarn_cluster_info": _E,
    "yarn_applications": _E,
    "yarn_cluster_metrics": _I,
    "yarn_nodes": _I,
    "yarn_scheduler_queues": _I,
    "yarn_scheduler_queue_partitions": _I,
    # Spark History Server: every run, with a shorter window on incremental runs.
    "spark_applications": _E,
    "spark_application_attempts": _E,
    # Cloudera Manager: clusters, timeseries and Impala queries run every time.
    "cm_clusters": _E,
    "cm_timeseries": _E,
    "cm_impala_queries": _E,
    "cm_services": _I,
    "cm_hosts": _I,
    "cm_host_config": _I,
    "cm_cluster_export": _I,
    # Ranger: the services and policies are inventory.
    "ranger_services": _I,
    "ranger_policies": _I,
    "ranger_policy_items": _I,
    # Direct Impala: the query log is workload; the daemon, catalogd and statestore configuration is inventory.
    "impala_queries": _E,
    "impala_backends": _I,
    "impala_daemon_config": _I,
    "impala_catalog": _I,
    "impala_statestore": _I,
    # Ambari: the blueprint, hosts, services, components, stack and metrics are all inventory.
    "ambari_blueprint": _I,
    "ambari_blueprint_configurations": _I,
    "ambari_hosts": _I,
    "ambari_services": _I,
    "ambari_host_components": _I,
    "ambari_stack_versions": _I,
    "ambari_component_metrics": _I,
}


@dataclass(frozen=True)
class ExtractRun:
    """What a step needs to know about the run it belongs to."""

    run_db: str
    initial: bool
    completed: frozenset[str] = frozenset()
    # The tracker's initial_run_db when this run resolved it; a run records only while it is unchanged.
    tracker_owner: str | None = None
    # The URL of the ResourceManager this run's earlier YARN step found ACTIVE, if any.
    active_resource_manager: str | None = None


def resolve_run(db_path: str | Path) -> ExtractRun:
    """This run's kind. A run that finds an unfinished initial extract starts it again, as the original does, once."""
    path = Path(db_path)
    run_db = path.name
    tracker_path = path.parent / TRACKER_FILE_NAME
    with _tracker_lock(tracker_path):
        tracker = _read_tracker(tracker_path)
        if tracker is None:
            tracker = _fresh_tracker(run_db)
            _write_tracker(tracker_path, tracker)
        elif (
            not tracker["initial_completed"]
            and tracker["initial_run_db"] != run_db
            and run_db not in tracker["started_runs"]
        ):
            tracker = _fresh_tracker(run_db, started_before=tracker["started_runs"])
            _write_tracker(tracker_path, tracker)
    owner = tracker["initial_run_db"]
    recorded_rm = tracker["active_resource_manager"]
    active_rm = recorded_rm["url"] if recorded_rm and recorded_rm["run_db"] == run_db else None
    if not tracker["initial_completed"]:
        if owner != run_db:
            # Another run started the extract again after this one did: extract, but record nothing (the owner never
            # matches this run's own name).
            logger.warning(
                f"Run {run_db} does not record its initial extract: a later run ({owner}) started it again; "
                f"this run's data stays in {run_db}"
            )
            return ExtractRun(run_db=run_db, initial=True, tracker_owner=run_db, active_resource_manager=active_rm)
        return ExtractRun(run_db=run_db, initial=True, tracker_owner=owner, active_resource_manager=active_rm)
    completed = frozenset(tracker["completed_inventory_steps"])
    return ExtractRun(
        run_db=run_db, initial=False, completed=completed, tracker_owner=owner, active_resource_manager=active_rm
    )


def record_active_resource_manager(db_path: str | Path, run: ExtractRun, url: str) -> None:
    """Record the ResourceManager this run found ACTIVE, for its later YARN steps."""
    tracker_path = Path(db_path).parent / TRACKER_FILE_NAME
    with _tracker_lock(tracker_path):
        tracker = _read_tracker(tracker_path)
        if tracker is None:
            return
        _write_tracker(tracker_path, {**tracker, "active_resource_manager": {"run_db": run.run_db, "url": url}})


def record_initial_gate(db_path: str | Path, run: ExtractRun) -> None:
    """Record that this run's yarn_cluster_info succeeded."""
    tracker_path = Path(db_path).parent / TRACKER_FILE_NAME
    with _tracker_lock(tracker_path):
        tracker = _require_tracker(tracker_path, run, "yarn_cluster_info")
        if tracker is None:
            return
        _write_tracker(tracker_path, {**tracker, "yarn_cluster_info_run_db": run.run_db})


def record_inventory_step(db_path: str | Path, run: ExtractRun, step: str) -> None:
    """Record an inventory step's success, so incremental runs skip it."""
    tracker_path = Path(db_path).parent / TRACKER_FILE_NAME
    with _tracker_lock(tracker_path):
        tracker = _require_tracker(tracker_path, run, step)
        if tracker is None:
            return
        completed = sorted(set(tracker["completed_inventory_steps"]) | {step})
        _write_tracker(tracker_path, {**tracker, "completed_inventory_steps": completed})


def finish_run(db_path: str | Path) -> str:
    """The final step: mark the initial extract complete if this initial run's yarn_cluster_info succeeded.

    Returns the status message; any other run writes nothing.
    """
    run_db = Path(db_path).name
    tracker_path = Path(db_path).parent / TRACKER_FILE_NAME
    with _tracker_lock(tracker_path):
        tracker = _read_tracker(tracker_path)
        if tracker is None:
            return "nothing to record: no extract tracker"
        owner = tracker["initial_run_db"]
        if tracker["initial_completed"]:
            # An incremental run, or an initial run that overlapped the run that completed it.
            return f"nothing to record: the initial extract was already recorded by {owner}"
        if owner != run_db:
            return f"initial extract not recorded: another run ({owner}) took over the extract tracker"
        if tracker.get("yarn_cluster_info_run_db") != run_db:
            # Taking the tracker back from an overlapping run starts it afresh, so the success can be gone too.
            return (
                "initial extract not recorded: yarn_cluster_info did not succeed in this run, "
                "or another run took over the extract tracker after it did"
            )
        _write_tracker(tracker_path, {**tracker, "initial_completed": True})
        return "initial extract recorded"


def _fresh_tracker(run_db: str, started_before: list[str] | None = None) -> dict[str, Any]:
    return {
        "initial_run_db": run_db,
        "initial_completed": False,
        "yarn_cluster_info_run_db": None,
        "completed_inventory_steps": [],
        "started_runs": [*(started_before or []), run_db][-STARTED_RUNS_KEPT:],
        "active_resource_manager": None,
    }


def _require_tracker(tracker_path: Path, run: ExtractRun, step: str) -> dict[str, Any] | None:
    """The tracker this run resolved, or None when another run has since replaced it (nothing is recorded then)."""
    tracker = _read_tracker(tracker_path)
    if tracker is None:
        raise RuntimeError(f"{TRACKER_FILE_NAME} was removed during run {run.run_db}; the extract is not consistent")
    if tracker["initial_run_db"] != run.tracker_owner or tracker["initial_completed"] is run.initial:
        logger.warning(
            f"{step} is not recorded in {TRACKER_FILE_NAME}: another run ({tracker['initial_run_db']}) replaced the "
            f"tracker during run {run.run_db}; its data stays in {run.run_db}"
        )
        return None
    return tracker


@contextlib.contextmanager
def _tracker_lock(tracker_path: Path) -> Iterator[None]:
    """Hold the folder's tracker lock, waiting up to ``LOCK_TIMEOUT_SECONDS`` for another run to release it."""
    lock_path = tracker_path.parent / LOCK_FILE_NAME
    # Read-only is enough to lock, so a run can share a lock file another user created.
    fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"{lock_path} has been locked by another profiler run for {LOCK_TIMEOUT_SECONDS:.0f}s; "
                    "check for a stuck run in this folder"
                )
            time.sleep(_LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


if sys.platform == "win32":

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _read_tracker(tracker_path: Path) -> dict[str, Any] | None:
    try:
        text = tracker_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        tracker = json.loads(text)
        if not isinstance(tracker, dict) or not isinstance(tracker.get("initial_run_db"), str):
            raise ValueError("missing initial_run_db")
        steps = tracker.get("completed_inventory_steps", [])
        if not isinstance(steps, list) or not all(isinstance(step, str) for step in steps):
            raise ValueError("completed_inventory_steps must be a list of step names")
        completed = tracker.get("initial_completed", False)
        if not isinstance(completed, bool):
            raise ValueError("initial_completed must be true or false")
        gate = tracker.get("yarn_cluster_info_run_db")
        if gate is not None and not isinstance(gate, str):
            raise ValueError("yarn_cluster_info_run_db must be a file name or null")
        started = tracker.get("started_runs", [tracker["initial_run_db"]])  # absent in trackers from before it existed
        if not isinstance(started, list) or not all(isinstance(run, str) for run in started):
            raise ValueError("started_runs must be a list of file names")
        tracker = {**_fresh_tracker(tracker["initial_run_db"]), **tracker}
        tracker["completed_inventory_steps"] = steps
        tracker["initial_completed"] = completed
        tracker["started_runs"] = started
        tracker["active_resource_manager"] = _recorded_resource_manager(tracker.get("active_resource_manager"))
    except ValueError as e:
        raise RuntimeError(
            f"{tracker_path} is not a valid Hadoop extract tracker ({e}); delete it to force an initial extract"
        ) from e
    return tracker


def _recorded_resource_manager(raw: Any) -> dict[str, str] | None:
    """The recorded active ResourceManager, or None when absent or not in the expected shape (it is only a shortcut)."""
    if isinstance(raw, dict) and isinstance(raw.get("run_db"), str) and isinstance(raw.get("url"), str):
        return {"run_db": raw["run_db"], "url": raw["url"]}
    return None


def _write_tracker(tracker_path: Path, tracker: dict[str, Any]) -> None:
    """Write the tracker atomically, through a temporary file in the same folder."""
    fd, temp_name = tempfile.mkstemp(dir=tracker_path.parent, prefix=f".{TRACKER_FILE_NAME}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(tracker, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # mkstemp makes it owner-only; match the extract's 0644.
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, tracker_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_name)
        raise
