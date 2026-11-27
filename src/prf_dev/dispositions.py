"""Digest-chained per-commit staging dispositions for integration cycles."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any


_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_LANES = {"interactive", "symphony"}
_STATUSES = {"INCLUDE", "HOLD", "EXCLUDE", "INTEGRATED", "SUPERSEDED"}
_TRANSITIONS = {
    "INCLUDE": {"INCLUDE", "HOLD", "EXCLUDE", "INTEGRATED", "SUPERSEDED"},
    "HOLD": {"HOLD", "INCLUDE", "EXCLUDE", "SUPERSEDED"},
    "EXCLUDE": {"EXCLUDE", "SUPERSEDED"},
    "INTEGRATED": {"INTEGRATED"},
    "SUPERSEDED": {"SUPERSEDED"},
}


class DispositionError(Exception):
    """Invalid, stale, or inconsistent disposition evidence."""


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _validate_event(event: Any) -> dict[str, Any]:
    fields = {"lane", "commit", "tree", "patch_sha256", "status", "issue_refs", "reason", "candidate_id",
              "integrated_as_commit", "integrated_as_tree", "superseded_by_commit", "superseded_by_tree"}
    if not isinstance(event, dict) or set(event) != fields:
        raise DispositionError("disposition event fields do not match v2")
    if event["lane"] not in _LANES:
        raise DispositionError("disposition lane must be interactive or symphony")
    if event["status"] not in _STATUSES:
        raise DispositionError("unknown commit disposition")
    for key in ("commit", "tree"):
        if not isinstance(event[key], str) or not _HEX40.fullmatch(event[key]):
            raise DispositionError(f"disposition {key} must be a full object id")
    if not isinstance(event["patch_sha256"], str) or not _HEX64.fullmatch(event["patch_sha256"]):
        raise DispositionError("disposition patch_sha256 must be a content digest")
    if not isinstance(event["reason"], str) or not event["reason"].strip():
        raise DispositionError("disposition reason must be non-empty")
    issues = event["issue_refs"]
    if not isinstance(issues, list) or any(not isinstance(item, str) or not item.strip() for item in issues):
        raise DispositionError("issue_refs must be a list of non-empty strings")
    if event["status"] == "INCLUDE":
        if not isinstance(event["candidate_id"], str) or not _HEX64.fullmatch(event["candidate_id"]):
            raise DispositionError("INCLUDE requires an exact registered candidate_id")
    elif event["candidate_id"] is not None:
        raise DispositionError("candidate_id is allowed only for INCLUDE")
    for commit_key, tree_key in (("integrated_as_commit", "integrated_as_tree"),
                                 ("superseded_by_commit", "superseded_by_tree")):
        commit, tree = event[commit_key], event[tree_key]
        required = event["status"] == ("INTEGRATED" if commit_key == "integrated_as_commit" else "SUPERSEDED")
        if required and (not isinstance(commit, str) or not _HEX40.fullmatch(commit)
                         or not isinstance(tree, str) or not _HEX40.fullmatch(tree)):
            raise DispositionError(f"{event['status']} requires {commit_key} and {tree_key}")
        if not required and (commit is not None or tree is not None):
            raise DispositionError(f"{commit_key} and {tree_key} do not apply to {event['status']}")
    return event


def _read(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink():
        raise DispositionError("disposition ledger must not be a symlink")
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    previous = "0" * 64
    try:
        with path.open("rb") as stream:
            for seq, line in enumerate(stream, 1):
                row = json.loads(line)
                if (not isinstance(row, dict) or set(row) != {"schema", "seq", "previous_digest", "event", "recorded_at", "digest"}
                        or row.get("schema") != "prf-dev.commit-disposition-entry.v2"
                        or row.get("seq") != seq or isinstance(row.get("seq"), bool)
                        or row.get("previous_digest") != previous
                        or not isinstance(row.get("recorded_at"), int) or isinstance(row.get("recorded_at"), bool)
                        or not _HEX64.fullmatch(str(row.get("digest", "")))):
                    raise DispositionError(f"disposition ledger chain is invalid at entry {seq}")
                event = _validate_event(row["event"])
                unsigned = {key: value for key, value in row.items() if key != "digest"}
                if row["digest"] != _digest(unsigned):
                    raise DispositionError(f"disposition ledger digest is invalid at entry {seq}")
                previous = row["digest"]
                rows.append(row)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DispositionError(f"cannot read disposition ledger: {exc}") from exc
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        event = row["event"]
        key = (event["lane"], event["commit"])
        prior = latest.get(key)
        if prior:
            old = prior["event"]
            if old["tree"] != event["tree"] or old["patch_sha256"] != event["patch_sha256"]:
                raise DispositionError(f"commit identity changed across ledger entries for {event['commit']}")
            if event["status"] not in _TRANSITIONS[old["status"]]:
                raise DispositionError(f"invalid disposition transition {old['status']} -> {event['status']}")
            if old["status"] == "INCLUDE" and event["status"] == "INCLUDE" and old["candidate_id"] != event["candidate_id"]:
                raise DispositionError("changing an included candidate requires HOLD before reassignment")
        latest[key] = row
    return rows


def list_dispositions(path: str | Path) -> list[dict[str, Any]]:
    return _read(Path(path).expanduser())


def latest_dispositions(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        event = row["event"]
        latest[(event["lane"], event["commit"])] = event
    return latest


def verify_cycle_ledger(repo: Any, assembly_path: str | Path, ledger_path: str | Path,
                        source: str, target: str) -> dict[str, Any]:
    """Verify that a selective cycle's replay map is still authorized by its ledger."""
    assembly_file = Path(assembly_path).expanduser()
    if assembly_file.is_symlink() or not assembly_file.is_file():
        raise DispositionError("cycle assembly evidence is missing or unsafe")
    try:
        assembly_bytes = assembly_file.read_bytes()
        assembly = json.loads(assembly_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise DispositionError("cycle assembly evidence is unreadable") from exc
    rows = list_dispositions(ledger_path)
    plan = assembly.get("plan") if isinstance(assembly, dict) else None
    snapshots = (plan or {}).get("snapshots") or {}
    baseline = (snapshots.get("integration") or {}).get("commit")
    ledger_digest = hashlib.sha256(_canonical(rows)).hexdigest()
    if (assembly.get("schema") != "prf-dev.integration-cycle-assembly.v1"
            or assembly.get("status") != "assembled"
            or assembly.get("commit") != source or assembly.get("tree") != repo.tree(source)
            or baseline != target or plan.get("disposition_ledger_sha256") != ledger_digest):
        raise DispositionError("cycle assembly, integration target, or disposition ledger digest is stale")
    latest = latest_dispositions(rows)
    selected = set(plan.get("selected_candidate_ids", []))
    replayed = assembly.get("replayed_commits")
    if not isinstance(replayed, list) or not replayed:
        raise DispositionError("cycle assembly has no selective replay map")
    seen: set[str] = set()
    for item in replayed:
        source_commit = item.get("source_commit")
        if source_commit in seen:
            raise DispositionError("cycle assembly repeats a source commit")
        seen.add(source_commit)
        tree = repo.tree(source_commit)
        matches = [event for (lane, commit), event in latest.items() if commit == source_commit]
        if len(matches) != 1:
            raise DispositionError("cycle replay source has no unique disposition")
        event = matches[0]
        if (event.get("status") != "INCLUDE" or event.get("tree") != tree
                or event.get("patch_sha256") != repo.patch_digest(source_commit)
                or event.get("candidate_id") not in selected or item.get("source_tree") != tree):
            raise DispositionError("cycle replay source is not currently included by the ledger")
    return {"assembly_sha256": hashlib.sha256(assembly_bytes).hexdigest(),
            "ledger_sha256": ledger_digest, "selected_sources": sorted(seen)}


def record_disposition(path: str | Path, repo: Any, *, lane: str, commit: str, status: str,
                       issue_refs: list[str], reason: str, candidate_id: str | None = None,
                       integrated_as_commit: str | None = None, superseded_by_commit: str | None = None,
                       integration_ref: str = "integration", recorded_at: int | None = None) -> dict[str, Any]:
    """Append one tree-bound event. Exact retries are idempotent; terminal states cannot be reopened."""
    tree = repo.tree(commit)
    try:
        patch_sha256 = repo.patch_digest(commit)
    except Exception as exc:
        raise DispositionError(f"cannot compute patch identity for disposition commit {commit}") from exc
    event = _validate_event({"lane": lane, "commit": commit, "tree": tree, "patch_sha256": patch_sha256, "status": status,
        "issue_refs": issue_refs, "reason": reason, "candidate_id": candidate_id,
        "integrated_as_commit": integrated_as_commit,
        "integrated_as_tree": repo.tree(integrated_as_commit) if integrated_as_commit else None,
        "superseded_by_commit": superseded_by_commit,
        "superseded_by_tree": repo.tree(superseded_by_commit) if superseded_by_commit else None})
    target = Path(path).expanduser()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    if lock_path.is_symlink():
        raise DispositionError("disposition ledger lock must not be a symlink")
    try:
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            rows = _read(target)
            current = latest_dispositions(rows).get((lane, commit))
            if current:
                if current["tree"] != tree:
                    raise DispositionError("recorded commit tree differs from the repository")
                if current == event:
                    return next(row for row in reversed(rows)
                                if row["event"]["lane"] == lane and row["event"]["commit"] == commit
                                and row["event"] == event)
                if status not in _TRANSITIONS[current["status"]]:
                    raise DispositionError(f"invalid disposition transition {current['status']} -> {status}")
                if current["status"] == "INCLUDE" and status == "INCLUDE" and current["candidate_id"] != candidate_id:
                    raise DispositionError("changing an included candidate requires HOLD before reassignment")
            if status in {"INTEGRATED", "SUPERSEDED"}:
                target_commit = integrated_as_commit if status == "INTEGRATED" else superseded_by_commit
                if not repo.is_ancestor(target_commit, repo.resolve(integration_ref)):
                    raise DispositionError(f"{status} target is not in current integration history")
            unsigned = {"schema": "prf-dev.commit-disposition-entry.v2", "seq": len(rows) + 1,
                "previous_digest": rows[-1]["digest"] if rows else "0" * 64,
                "event": event, "recorded_at": int(time.time()) if recorded_at is None else recorded_at}
            row = {**unsigned, "digest": _digest(unsigned)}
            existing_bytes = target.read_bytes() if target.exists() else b""
            fd, temp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
            os.fchmod(fd, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(existing_bytes)
                    stream.write(_canonical(row) + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, target)
            finally:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return row
    except OSError as exc:
        raise DispositionError(f"cannot update disposition ledger: {exc}") from exc
