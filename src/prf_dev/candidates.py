"""Shared, append-only inventory of exact cross-lane candidate submissions.

The registry is coordination metadata only. It does not admit candidates to a
staging lane or qualify/promote an integration revision.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from prf_dev.dispositions import latest_dispositions


_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_LANES = {"interactive", "symphony"}


class CandidateRegistryError(Exception):
    """Invalid or inconsistent candidate registry data."""


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _validate_candidate(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CandidateRegistryError("candidate submission must be a JSON object")
    required = {"schema", "lane", "repository_id", "workspace_id", "source_commit", "source_tree",
                "integration_base_commit", "integration_base_tree", "lane_base_commit", "lane_base_tree",
                "dependencies", "issue_refs", "scope", "evidence_refs"}
    if set(value) != required or value.get("schema") != "prf-dev.candidate-submission.v1":
        raise CandidateRegistryError("candidate submission fields or schema do not match v1")
    if value["lane"] not in _LANES:
        raise CandidateRegistryError("candidate lane must be interactive or symphony")
    for field in ("repository_id", "workspace_id", "scope"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise CandidateRegistryError(f"candidate {field} must be a non-empty string")
    for field in ("source_commit", "integration_base_commit", "lane_base_commit"):
        if not isinstance(value[field], str) or not _HEX40.fullmatch(value[field]):
            raise CandidateRegistryError(f"candidate {field} must be a full commit id")
    for field in ("source_tree", "integration_base_tree", "lane_base_tree"):
        if not isinstance(value[field], str) or not _HEX40.fullmatch(value[field]):
            raise CandidateRegistryError(f"candidate {field} must be a full tree id")
    dependencies = value["dependencies"]
    if (not isinstance(dependencies, list) or any(not isinstance(item, str) or not _HEX64.fullmatch(item)
                                                  for item in dependencies)
            or len(set(dependencies)) != len(dependencies)):
        raise CandidateRegistryError("candidate dependencies must be unique candidate ids")
    if not isinstance(value["evidence_refs"], list) or any(not isinstance(item, str) or not item
                                                             for item in value["evidence_refs"]):
        raise CandidateRegistryError("candidate evidence_refs must be non-empty strings")
    if (not isinstance(value["issue_refs"], list)
            or any(not isinstance(item, str) or not item.strip() for item in value["issue_refs"])):
        raise CandidateRegistryError("candidate issue_refs must be non-empty strings")
    return value


def verify_candidate_objects(repo: Any, candidate: dict[str, Any]) -> None:
    """Resolve all commit/tree pairs from the supplied JJ repository before registration."""
    candidate = _validate_candidate(candidate)
    for commit_field, tree_field in (
            ("source_commit", "source_tree"),
            ("integration_base_commit", "integration_base_tree"),
            ("lane_base_commit", "lane_base_tree")):
        commit = candidate[commit_field]
        try:
            actual_tree = repo.tree(commit)
        except Exception as exc:
            raise CandidateRegistryError(f"cannot resolve {commit_field} in supplied repository: {commit}") from exc
        if actual_tree != candidate[tree_field]:
            raise CandidateRegistryError(f"{tree_field} does not match {commit_field}")


def capture(repo: Any, *, lane: str, repository_id: str, workspace_id: str, source_ref: str,
            integration_base_ref: str, lane_base_ref: str, issue_refs: list[str], scope: str,
            dependencies: list[str], evidence_refs: list[str]) -> dict[str, Any]:
    """Build a submission from explicit refs, resolving exact immutable identities."""
    values = {
        "schema": "prf-dev.candidate-submission.v1", "lane": lane,
        "repository_id": repository_id, "workspace_id": workspace_id,
        "source_commit": repo.resolve(source_ref),
        "integration_base_commit": repo.resolve(integration_base_ref),
        "lane_base_commit": repo.resolve(lane_base_ref),
        "issue_refs": issue_refs, "scope": scope, "dependencies": dependencies,
        "evidence_refs": evidence_refs,
    }
    values["source_tree"] = repo.tree(values["source_commit"])
    values["integration_base_tree"] = repo.tree(values["integration_base_commit"])
    values["lane_base_tree"] = repo.tree(values["lane_base_commit"])
    return _validate_candidate(values)


def _read(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink():
        raise CandidateRegistryError("candidate registry must not be a symlink")
    if not path.exists():
        return []
    records = []
    previous = "0" * 64
    candidate_ids: set[str] = set()
    try:
        with path.open("rb") as stream:
            for seq, line in enumerate(stream, 1):
                row = json.loads(line)
                if (not isinstance(row, dict) or set(row) != {"schema", "seq", "previous_digest", "candidate",
                                                               "candidate_id", "recorded_at", "record_digest"}
                        or row.get("schema") != "prf-dev.candidate-registry-entry.v1"
                        or row.get("seq") != seq or row.get("previous_digest") != previous
                        or not isinstance(row.get("recorded_at"), int)
                        or isinstance(row.get("recorded_at"), bool)):
                    raise CandidateRegistryError(f"candidate registry chain is invalid at entry {seq}")
                unsigned = {key: value for key, value in row.items() if key != "record_digest"}
                if row.get("record_digest") != _digest(unsigned):
                    raise CandidateRegistryError(f"candidate registry digest is invalid at entry {seq}")
                candidate = _validate_candidate(row.get("candidate"))
                if row.get("candidate_id") != _digest(candidate):
                    raise CandidateRegistryError(f"candidate identity is invalid at entry {seq}")
                if row["candidate_id"] in candidate_ids:
                    raise CandidateRegistryError(f"candidate registry repeats identity at entry {seq}")
                candidate_ids.add(row["candidate_id"])
                previous = row["record_digest"]
                records.append(row)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CandidateRegistryError(f"cannot read candidate registry: {exc}") from exc
    return records


def register(path: str | Path, candidate: dict[str, Any], *, recorded_at: int | None = None) -> dict[str, Any]:
    """Durably register an immutable candidate; an identical retry returns the original record."""
    candidate = _validate_candidate(candidate)
    target = Path(path).expanduser()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    if lock_path.is_symlink():
        raise CandidateRegistryError("candidate registry lock must not be a symlink")
    try:
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            records = _read(target)
            candidate_id = _digest(candidate)
            for row in records:
                if row["candidate_id"] == candidate_id:
                    return row
            unsigned = {"schema": "prf-dev.candidate-registry-entry.v1", "seq": len(records) + 1,
                        "previous_digest": records[-1]["record_digest"] if records else "0" * 64,
                        "candidate": candidate, "candidate_id": candidate_id,
                        "recorded_at": int(time.time()) if recorded_at is None else recorded_at}
            row = {**unsigned, "record_digest": _digest(unsigned)}
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if not target.exists():
                flags |= os.O_EXCL
            fd = os.open(target, flags, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "ab") as stream:
                stream.write(_canonical(row) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return row
    except OSError as exc:
        raise CandidateRegistryError(f"cannot update candidate registry: {exc}") from exc


def list_candidates(path: str | Path) -> list[dict[str, Any]]:
    """Return and verify all immutable candidate records."""
    target = Path(path).expanduser()
    return _read(target)


def _read_admissions(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink():
        raise CandidateRegistryError("candidate admissions journal must not be a symlink")
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    previous = "0" * 64
    try:
        with path.open("rb") as stream:
            for seq, line in enumerate(stream, 1):
                row = json.loads(line)
                if (not isinstance(row, dict) or set(row) != {"schema", "seq", "previous_digest", "admission", "digest"}
                        or row.get("schema") != "prf-dev.candidate-admission-entry.v1"
                        or row.get("seq") != seq or isinstance(row.get("seq"), bool)
                        or row.get("previous_digest") != previous or not _HEX64.fullmatch(str(row.get("digest", "")))
                        or not isinstance(row.get("admission"), dict)):
                    raise CandidateRegistryError(f"candidate admissions chain is invalid at entry {seq}")
                admission = row["admission"]
                required = {"candidate_id", "lane", "lane_ref", "candidate_commit", "candidate_tree", "staging_commit",
                            "staging_tree", "receipt_ref", "receipt_sha256", "receipt_schema", "verified_at",
                            "verification_boundary"}
                if (set(admission) != required or not _HEX64.fullmatch(str(admission.get("candidate_id", "")))
                        or admission.get("lane") not in _LANES
                        or any(not _HEX40.fullmatch(str(admission.get(field, ""))) for field in
                               ("candidate_commit", "candidate_tree", "staging_commit", "staging_tree"))
                        or not _HEX64.fullmatch(str(admission.get("receipt_sha256", "")))
                        or not isinstance(admission.get("receipt_ref"), str) or not admission["receipt_ref"]
                        or not isinstance(admission.get("lane_ref"), str) or not admission["lane_ref"]
                        or not isinstance(admission.get("verified_at"), int) or isinstance(admission["verified_at"], bool)
                        or admission.get("receipt_schema") not in {"prf-dev.routine-staging-receipt.v1", "symphony-staging-receipt.v1"}
                        or not isinstance(admission.get("verification_boundary"), str)):
                    raise CandidateRegistryError(f"candidate admissions record is malformed at entry {seq}")
                unsigned = {key: value for key, value in row.items() if key != "digest"}
                if row.get("digest") != _digest(unsigned):
                    raise CandidateRegistryError(f"candidate admissions digest is invalid at entry {seq}")
                previous = row["digest"]
                rows.append(row)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CandidateRegistryError(f"cannot read candidate admissions journal: {exc}") from exc
    return rows


def list_admissions(registry_path: str | Path) -> list[dict[str, Any]]:
    """Return and verify candidate lane-admission records."""
    return _read_admissions(Path(str(registry_path) + ".admissions.jsonl").expanduser())


def register_lane_admission(registry_path: str | Path, repo: Any, *, candidate_id: str,
                            lane_ref: str, receipt_path: str | Path,
                            submission_path: str | Path | None = None,
                            review_path: str | Path | None = None,
                            trust_policy_path: str | Path | None = None) -> dict[str, Any]:
    """Record a candidate's existing lane admission after verifying its receipt and live ref."""
    records = list_candidates(registry_path)
    row = next((item for item in records if item["candidate_id"] == candidate_id), None)
    if row is None:
        raise CandidateRegistryError("candidate ID is not registered")
    candidate = row["candidate"]
    receipt_file = Path(receipt_path).expanduser()
    if receipt_file.is_symlink() or not receipt_file.is_file():
        raise CandidateRegistryError("lane receipt must be a regular non-symlink file")
    try:
        receipt_bytes = receipt_file.read_bytes()
        receipt = json.loads(receipt_bytes)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CandidateRegistryError("lane receipt is not readable JSON") from exc
    if not isinstance(receipt, dict):
        raise CandidateRegistryError("lane receipt must be a JSON object")
    tip = repo.resolve(lane_ref)
    verification: dict[str, Any] | None = None
    if candidate["lane"] == "interactive" and receipt.get("schema") == "prf-dev.routine-staging-receipt.v1":
        if not submission_path or not review_path or not trust_policy_path:
            raise CandidateRegistryError("interactive admission requires the signed submission, review, and trust policy")
        try:
            from prf_dev.routine import verify as verify_routine
            verification = verify_routine(repo, Path(submission_path), Path(review_path), receipt_file,
                trust_path=Path(trust_policy_path), repository_id=candidate["repository_id"],
                issue=receipt.get("issue", ""), source_ref=candidate["source_commit"], target_ref=lane_ref)
        except Exception as exc:
            raise CandidateRegistryError(f"interactive routine receipt verification failed: {exc}") from exc
        source, tree = verification.get("candidate_commit"), verification.get("candidate_tree")
        admitted_tip = verification.get("staging_commit")
    elif candidate["lane"] == "symphony" and receipt.get("schema") == "symphony-staging-receipt.v1":
        source = receipt.get("candidate_sha")
        if not isinstance(source, str) or not _HEX40.fullmatch(source):
            raise CandidateRegistryError("Symphony receipt has a malformed candidate commit")
        actual_source_tree = repo.tree(source)
        tree = actual_source_tree
        admitted_tip = receipt.get("new_staging_sha")
    else:
        raise CandidateRegistryError("receipt schema does not match the candidate lane")
    if source != candidate["source_commit"] or tree != candidate["source_tree"]:
        raise CandidateRegistryError("lane receipt candidate commit/tree differs from registered candidate")
    if (verification or receipt).get("repository_id", (verification or receipt).get("repo")) != candidate["repository_id"]:
        raise CandidateRegistryError("lane receipt repository differs from registered candidate")
    if (verification or receipt).get("issue") not in candidate["issue_refs"]:
        raise CandidateRegistryError("lane receipt issue is absent from registered candidate scope")
    if not isinstance(admitted_tip, str) or not _HEX40.fullmatch(admitted_tip):
        raise CandidateRegistryError("lane receipt has a malformed staging commit")
    if receipt.get("schema") == "symphony-staging-receipt.v1":
        if receipt.get("staging_bookmark") != lane_ref:
            raise CandidateRegistryError("Symphony receipt names a different staging bookmark")
        if receipt.get("validated_tree") != repo.tree(admitted_tip):
            raise CandidateRegistryError("Symphony receipt validation tree differs from admitted staging tip")
    if repo.resolve(lane_ref) != admitted_tip:
        raise CandidateRegistryError("current lane ref differs from the exact tip in the admission receipt")
    if not repo.is_ancestor(source, tip):
        raise CandidateRegistryError("registered candidate is not in current lane staging history")
    if not repo.is_ancestor(candidate["integration_base_commit"], source):
        raise CandidateRegistryError("candidate source does not descend from its declared integration base")
    admission = {
        "candidate_id": candidate_id, "lane": candidate["lane"], "lane_ref": lane_ref,
        "candidate_commit": source, "candidate_tree": tree, "staging_commit": tip,
        "staging_tree": repo.tree(tip), "receipt_ref": str(receipt_file.resolve()),
        "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
        "receipt_schema": receipt.get("schema"), "verified_at": int(time.time()),
        "verification_boundary": ("routine signatures and current inclusion verified by local verifier" if verification
                                  else "existing Symphony staging receipt structurally matched; process identity is not established"),
    }
    target = Path(str(registry_path) + ".admissions.jsonl").expanduser()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    if lock_path.is_symlink():
        raise CandidateRegistryError("candidate admissions lock must not be a symlink")
    with lock_path.open("a+b") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        previous_rows = _read_admissions(target)
        for prior in previous_rows:
            prior_admission = prior["admission"]
            if all(prior_admission.get(key) == admission.get(key) for key in
                   ("candidate_id", "lane", "lane_ref", "candidate_commit", "candidate_tree", "staging_commit",
                    "staging_tree", "receipt_sha256", "receipt_schema")):
                return prior
        unsigned = {"schema": "prf-dev.candidate-admission-entry.v1", "seq": len(previous_rows) + 1,
                    "previous_digest": previous_rows[-1]["digest"] if previous_rows else "0" * 64,
                    "admission": admission}
        entry = {**unsigned, "digest": _digest(unsigned)}
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(_canonical(entry) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return entry


def dependency_closed_selection(records: list[dict[str, Any]], selected_ids: list[str]) -> dict[str, Any]:
    """Return a deterministic dependency-closed candidate selection or its blockers."""
    by_id = {row["candidate_id"]: row for row in records}
    if len(by_id) != len(records):
        raise CandidateRegistryError("candidate registry contains duplicate identities")
    missing = sorted(set(selected_ids) - set(by_id))
    if missing:
        return {"status": "blocked", "blockers": [f"unknown candidate: {item}" for item in missing], "candidates": [],
                "claim_boundary": "dependency closure only; no staging or integration readiness is asserted"}
    closure: set[str] = set()
    visiting: set[str] = set()
    ordered_ids: list[str] = []
    blockers: list[str] = []

    def visit(candidate_id: str) -> None:
        if candidate_id in closure:
            return
        if candidate_id in visiting:
            blockers.append(f"dependency cycle at {candidate_id}")
            return
        visiting.add(candidate_id)
        for dependency in by_id[candidate_id]["candidate"]["dependencies"]:
            if dependency not in by_id:
                blockers.append(f"missing dependency {dependency} for {candidate_id}")
            else:
                visit(dependency)
        visiting.remove(candidate_id)
        closure.add(candidate_id)
        ordered_ids.append(candidate_id)

    for item in selected_ids:
        visit(item)
    ordered = [by_id[candidate_id] for candidate_id in ordered_ids]
    return {"status": "blocked" if blockers else "dependency-closed", "blockers": sorted(set(blockers)),
            "candidates": ordered,
            "claim_boundary": "dependency closure only; no staging or integration readiness is asserted"}


def _ancestry(repo: Any, baseline: str, tip: str) -> str:
    classifier = getattr(repo, "classify_ancestry", None)
    if classifier:
        value = classifier(baseline, tip)
        return value if value in {"equal", "behind", "ahead", "diverged", "unknown"} else "unknown"
    try:
        if baseline == tip:
            return "equal"
        if repo.is_ancestor(baseline, tip):
            return "ahead"
        if repo.is_ancestor(tip, baseline):
            return "behind"
        return "diverged"
    except Exception:
        return "unknown"


def _lane_delta(repo: Any, baseline: str, tip: str, relation: str) -> list[str]:
    if relation == "equal" or relation == "behind":
        return []
    if relation == "ahead":
        return repo.between(baseline, tip)
    if relation == "diverged":
        bases = repo.merge_bases(baseline, tip)
        if len(bases) != 1:
            raise CandidateRegistryError("diverged staging ancestry has no unique merge base")
        return repo.between(bases[0], tip)
    raise CandidateRegistryError("staging ancestry is unknown")


def integration_cycle_plan(repo: Any, records: list[dict[str, Any]], selected_ids: list[str], *,
                           admission_rows: list[dict[str, Any]],
                           disposition_rows: list[dict[str, Any]],
                           integration_ref: str, interactive_ref: str,
                           symphony_ref: str) -> dict[str, Any]:
    """Plan a cross-lane cycle from pinned lane tips without moving refs.

    Every non-empty lane commit needs a digest-verified disposition. Only
    INCLUDE commits belonging to the dependency-closed selection are replayed;
    HOLD, EXCLUDE, INTEGRATED, and SUPERSEDED commits remain unapplied.
    """
    selection = dependency_closed_selection(records, selected_ids)
    blockers = list(selection["blockers"])
    latest_admissions = {row["admission"]["candidate_id"]: row["admission"] for row in admission_rows}
    latest_by_lane_commit = latest_dispositions(disposition_rows)
    selected_candidate_ids = {row["candidate_id"] for row in selection["candidates"]}
    selected_ranges: dict[str, set[str]] = {"interactive": set(), "symphony": set()}
    replay_plan: list[dict[str, Any]] = []
    replayed_source_commits: set[str] = set()
    try:
        integration = repo.resolve(integration_ref)
        interactive = repo.resolve(interactive_ref)
        symphony = repo.resolve(symphony_ref)
        snapshots = {
            "integration": {"ref": integration_ref, "commit": integration, "tree": repo.tree(integration)},
            "interactive": {"ref": interactive_ref, "commit": interactive, "tree": repo.tree(interactive)},
            "symphony": {"ref": symphony_ref, "commit": symphony, "tree": repo.tree(symphony)},
        }
        ancestry = {"interactive": _ancestry(repo, integration, interactive),
                    "symphony": _ancestry(repo, integration, symphony)}
        lane_tips = {"interactive": interactive, "symphony": symphony}
        lane_ranges: dict[str, list[str]] = {}
        for lane, tip in lane_tips.items():
            if ancestry[lane] == "unknown":
                blockers.append(f"{lane} staging ancestry is unknown")
                lane_ranges[lane] = []
                continue
            try:
                lane_ranges[lane] = _lane_delta(repo, integration, tip, ancestry[lane])
            except Exception as exc:
                blockers.append(f"cannot classify {lane} staging range: {exc}")
                lane_ranges[lane] = []
        for row in selection["candidates"]:
            candidate = row["candidate"]
            lane = candidate["lane"]
            lane_tip = interactive if lane == "interactive" else symphony
            source = candidate["source_commit"]
            admission = latest_admissions.get(row["candidate_id"])
            if admission is None:
                blockers.append(f"{row['candidate_id']} has no verified lane admission receipt")
                continue
            try:
                receipt_file = Path(admission.get("receipt_ref", ""))
                if (receipt_file.is_symlink() or not receipt_file.is_file()
                        or hashlib.sha256(receipt_file.read_bytes()).hexdigest() != admission.get("receipt_sha256")):
                    blockers.append(f"{row['candidate_id']} lane admission evidence is missing or changed")
                    continue
            except OSError:
                blockers.append(f"{row['candidate_id']} lane admission evidence cannot be read")
                continue
            if (admission.get("candidate_commit") != source or admission.get("candidate_tree") != candidate["source_tree"]
                    or admission.get("lane") != lane):
                blockers.append(f"{row['candidate_id']} lane admission does not bind its exact source")
                continue
            expected_lane_ref = interactive_ref if lane == "interactive" else symphony_ref
            if admission.get("lane_ref") != expected_lane_ref:
                blockers.append(f"{row['candidate_id']} admission is for a different lane ref")
                continue
            if not repo.is_ancestor(admission.get("staging_commit", ""), lane_tip):
                blockers.append(f"{row['candidate_id']} recorded staging admission is not in the current {lane} history")
                continue
            if not repo.is_ancestor(source, lane_tip):
                blockers.append(f"{row['candidate_id']} source is not admitted in its current {lane} staging history")
                continue
            lane_base = candidate["lane_base_commit"]
            if not repo.is_ancestor(lane_base, source) or not repo.is_ancestor(lane_base, lane_tip):
                blockers.append(f"{row['candidate_id']} lane base is not an ancestor of its source and current staging tip")
                continue
            baseline_relation = _ancestry(repo, integration, candidate["integration_base_commit"])
            if baseline_relation not in {"equal", "behind"}:
                blockers.append(f"{row['candidate_id']} was captured against a future, diverged, or unknown integration baseline")
                continue
            if not repo.is_ancestor(candidate["integration_base_commit"], source):
                blockers.append(f"{row['candidate_id']} source does not descend from its declared integration baseline")
                continue
            candidate_range = repo.between(lane_base, source)
            if not candidate_range:
                blockers.append(f"{row['candidate_id']} has no candidate changes after its lane base")
                continue
            expected_parent = lane_base
            replay_commits: list[dict[str, str]] = []
            for commit in candidate_range:
                if hasattr(repo, "is_empty") and repo.is_empty(commit):
                    expected_parent = commit
                    continue
                if hasattr(repo, "conflict") and repo.conflict(commit):
                    blockers.append(f"{row['candidate_id']} selected range contains conflicted commit {commit}")
                    continue
                parents = repo.parents(commit) if hasattr(repo, "parents") else []
                if parents and len(parents) != 1:
                    blockers.append(f"{row['candidate_id']} selected range contains merge commit {commit}; replay a linear candidate")
                    continue
                if parents and parents[0] != expected_parent:
                    blockers.append(f"{row['candidate_id']} selected range is not a linear stack at {commit}")
                    continue
                expected_parent = commit
                disposition = latest_by_lane_commit.get((lane, commit))
                if not disposition or disposition.get("status") != "INCLUDE" or disposition.get("candidate_id") not in selected_candidate_ids:
                    blockers.append(f"{row['candidate_id']} selected commit lacks matching INCLUDE disposition: {commit}")
                    continue
                if disposition.get("tree") != repo.tree(commit):
                    blockers.append(f"{row['candidate_id']} disposition tree is stale for {commit}")
                    continue
                if disposition.get("patch_sha256") != repo.patch_digest(commit):
                    blockers.append(f"{row['candidate_id']} disposition patch identity is stale for {commit}")
                    continue
                selected_ranges[lane].add(commit)
                if commit not in replayed_source_commits:
                    replay_commits.append({"source_commit": commit, "source_tree": repo.tree(commit)})
                    replayed_source_commits.add(commit)
            if replay_commits:
                replay_plan.append({"candidate_id": row["candidate_id"], "lane": lane,
                    "lane_base_commit": lane_base, "source_commit": source,
                    "commits": replay_commits})
        for lane, lane_commits in lane_ranges.items():
            for commit in lane_commits:
                if hasattr(repo, "is_empty") and repo.is_empty(commit):
                    continue
                disposition = latest_by_lane_commit.get((lane, commit))
                if not disposition:
                    blockers.append(f"{lane} commit has no disposition: {commit}")
                    continue
                if disposition.get("tree") != repo.tree(commit):
                    blockers.append(f"{lane} disposition tree is stale for {commit}")
                    continue
                if disposition.get("patch_sha256") != repo.patch_digest(commit):
                    blockers.append(f"{lane} disposition patch identity is stale for {commit}")
                    continue
                status = disposition["status"]
                if status == "INCLUDE" and (commit not in selected_ranges[lane]
                                              or disposition.get("candidate_id") not in selected_candidate_ids):
                    blockers.append(f"{lane} commit is INCLUDE but is outside the selected dependency closure: {commit}")
                elif status == "INTEGRATED":
                    integrated_as = disposition.get("integrated_as_commit")
                    integrated_tree = disposition.get("integrated_as_tree")
                    if (not integrated_as or not repo.is_ancestor(integrated_as, integration)
                            or repo.tree(integrated_as) != integrated_tree):
                        blockers.append(f"{lane} INTEGRATED disposition is not present in current integration: {commit}")
                elif status == "SUPERSEDED":
                    superseded_by = disposition.get("superseded_by_commit")
                    superseded_tree = disposition.get("superseded_by_tree")
                    if (not superseded_by or not repo.is_ancestor(superseded_by, integration)
                            or repo.tree(superseded_by) != superseded_tree):
                        blockers.append(f"{lane} SUPERSEDED replacement is stale or absent from integration: {commit}")
                elif status not in {"INCLUDE", "HOLD", "EXCLUDE"}:
                    blockers.append(f"{lane} commit has unsupported disposition {status}: {commit}")
        # Detect duplicate application even when a replayed source has a new commit id or base tree.
        integrated_patches = {event.get("patch_sha256") for event in latest_by_lane_commit.values()
                              if event.get("status") == "INTEGRATED"}
        selected_patches: dict[str, tuple[str, str]] = {}
        for lane in ("interactive", "symphony"):
            for commit in selected_ranges[lane]:
                patch = latest_by_lane_commit[(lane, commit)].get("patch_sha256")
                if patch in integrated_patches:
                    blockers.append(f"selected {lane} commit duplicates an already integrated patch: {commit}")
                previous = selected_patches.get(patch)
                if previous and previous != (lane, commit):
                    blockers.append(f"selected changes duplicate patch {patch}: {previous[1]} and {commit}")
                selected_patches[patch] = (lane, commit)
        status = "ready-for-assembly" if not blockers else "blocked"
    except Exception as exc:
        snapshots = {}
        blockers.append(f"cannot resolve current integration/lane snapshots: {type(exc).__name__}: {exc}")
        status = "blocked"
    return {
        "schema": "prf-dev.integration-cycle-plan.v1",
        "status": status,
        "snapshots": snapshots,
        "ancestry": ancestry if "ancestry" in locals() else {"interactive": "unknown", "symphony": "unknown"},
        "selected_commits": {lane: sorted(commits) for lane, commits in selected_ranges.items()},
        "replay_plan": replay_plan,
        "disposition_ledger_sha256": hashlib.sha256(_canonical(disposition_rows)).hexdigest(),
        "selected_candidate_ids": [row["candidate_id"] for row in selection["candidates"]],
        "candidates": selection["candidates"],
        "blockers": sorted(set(blockers)),
        "next_step": "replay the explicitly included dependency-closed commits onto the pinned integration target in an isolated workspace, then use existing aggregate review, qualification, admission, and promotion gates" if not blockers else None,
        "claim_boundary": "read-only readiness plan; does not assemble, qualify, review, admit, promote, or synchronize agents",
    }
