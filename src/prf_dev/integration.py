from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable
from prf_dev.dispositions import DispositionError, verify_cycle_ledger


_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_WORKSPACE_ROW = re.compile(r"([^|;]+)\|([0-9a-f]{40});")
_OPID = re.compile(r"^[0-9a-f]{128}$")
_STABILITY_REPORT_MAX_AGE_SECONDS = 600


class IntegrationError(Exception):
    pass


def _run(argv: list[str], *, cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=False)
    except OSError as exc:
        raise IntegrationError(f"cannot run {argv[0]}: {exc}") from exc
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise IntegrationError(f"{argv[0]} failed: {message}")
    return result.stdout.strip()


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class JJRepository:
    """Read-only JJ/Git identity adapter plus one explicit bookmark move."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        if not (self.root / ".jj").is_dir():
            raise IntegrationError(f"not a JJ workspace: {self.root}")

    def jj(self, *args: str) -> str:
        return _run(["jj", "--ignore-working-copy", "-R", str(self.root), *args], cwd=self.root)

    def resolve(self, ref: str) -> str:
        value = self.jj("log", "--no-graph", "-r", ref, "-T", "commit_id")
        if not _HEX40.fullmatch(value):
            raise IntegrationError(f"ref is missing, conflicted, or ambiguous: {ref}")
        return value

    def refresh_remote_bookmark(self, ref: str) -> None:
        """Fetch the exact remote bookmark used as the published-main baseline."""
        if "@" not in ref:
            raise IntegrationError(f"published main ref must be a remote-tracking bookmark: {ref}")
        bookmark, remote = ref.rsplit("@", 1)
        if not bookmark or not remote:
            raise IntegrationError(f"malformed remote-tracking bookmark: {ref}")
        argv = ["jj", "--config", "git.abandon-unreachable-commits=false", "--ignore-working-copy",
                "-R", str(self.root), "git", "fetch", "--remote", remote, "--branch", bookmark]
        try:
            result = subprocess.run(argv, cwd=self.root, text=True, capture_output=True,
                                    timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IntegrationError(f"could not refresh published main bookmark {ref}: {exc}") from exc
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise IntegrationError(f"could not refresh published main bookmark {ref}: {detail}")

    def git_root(self) -> Path:
        pointer = self.root / ".jj" / "repo"
        if pointer.is_file():
            store = (pointer.parent / pointer.read_text(encoding="utf-8").strip()).resolve()
            for candidate in (store.parent.parent, *store.parents):
                if (candidate / ".git").exists():
                    return candidate
            raise IntegrationError("JJ repository has no discoverable backing Git worktree")
        if (self.root / ".git").exists():
            return self.root
        raise IntegrationError("JJ repository has no discoverable backing Git worktree")

    def tree(self, commit: str) -> str:
        value = _run(["git", "-C", str(self.git_root()), "rev-parse", f"{commit}^{{tree}}"], cwd=self.root)
        if not _HEX40.fullmatch(value):
            raise IntegrationError(f"cannot resolve immutable Git tree for {commit}")
        return value

    def between(self, ancestor: str, descendant: str) -> list[str]:
        output = self.jj("log", "--no-graph", "--reversed", "-r", f"{ancestor}..{descendant}", "-T", 'commit_id ++ "\\n"')
        values = output.splitlines()
        if any(not _HEX40.fullmatch(value) for value in values) or len(values) != len(set(values)):
            raise IntegrationError("JJ returned malformed or duplicate commit identities for ancestry range")
        return values

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        if not _HEX40.fullmatch(ancestor) or not _HEX40.fullmatch(descendant):
            raise IntegrationError("ancestry checks require full, resolved commit IDs")
        output = self.jj("log", "--no-graph", "-r", f"({ancestor}) & ancestors({descendant})", "-T", 'commit_id ++ "\\n"')
        values = output.splitlines()
        if any(not _HEX40.fullmatch(value) for value in values) or len(values) > 1:
            raise IntegrationError("JJ returned malformed ancestry membership")
        return values == [ancestor]

    def classify_ancestry(self, baseline: str, tip: str) -> str:
        """Classify the tip relative to baseline without guessing on lookup errors."""
        try:
            if baseline == tip:
                return "equal"
            if self.is_ancestor(baseline, tip):
                return "ahead"
            if self.is_ancestor(tip, baseline):
                return "behind"
            return "diverged"
        except Exception:
            return "unknown"

    def merge_bases(self, left: str, right: str) -> list[str]:
        """Return maximal common ancestors; callers fail closed on ambiguous criss-cross bases."""
        output = self.jj("log", "--no-graph", "-r",
                         f"heads(ancestors({left}) & ancestors({right}))", "-T", 'commit_id ++ "\\n"')
        values = output.splitlines()
        if any(not _HEX40.fullmatch(value) for value in values) or len(values) != len(set(values)):
            raise IntegrationError("JJ returned malformed merge-base identities")
        return values

    def parents(self, commit: str) -> list[str]:
        output = self.jj("log", "--no-graph", "-r", commit, "-T", 'parents.map(|p| p.commit_id()).join("\\n")')
        values = output.splitlines() if output else []
        if any(not _HEX40.fullmatch(value) for value in values) or len(values) != len(set(values)):
            raise IntegrationError(f"JJ returned malformed parent identities for {commit}")
        return values

    def patch_digest(self, commit: str) -> str:
        """Hash changed paths and edit hunks without base line numbers or blob ids.

        This remains stable when the same change is selectively replayed onto a
        different base tree, unlike a full commit tree hash. For merge commits,
        the identity is the tree delta against the first parent; cycle planning
        still rejects merge commits in a selected replay range.
        """
        resolved = self.resolve(commit)
        parents = self.parents(resolved)
        if not parents:
            raise IntegrationError(f"patch identity requires a commit with a parent: {resolved}")
        # Lane ledgers must also bind non-empty merge commits that are held.
        # A first-parent tree delta gives them an exact, deterministic identity.
        output = self.jj("diff", "--git", "--context", "0", "--from", parents[0], "--to", resolved)
        normalized: list[str] = []
        for line in output.splitlines():
            if line.startswith("index ") or line.startswith("--- ") or line.startswith("+++ "):
                continue
            if line.startswith("@@"):
                normalized.append("@@")
            elif line.startswith(("diff --git ", "new file mode ", "deleted file mode ", "old mode ",
                                  "new mode ", "rename from ", "rename to ", "copy from ", "copy to ",
                                  "similarity index ", "dissimilarity index ", "Binary files ",
                                  "GIT binary patch", "literal ", "delta ")):
                normalized.append(line)
            elif line.startswith(("+", "-", "\\ ")):
                normalized.append(line)
            elif line:
                raise IntegrationError(f"JJ returned unrecognized patch data for {resolved}: {line[:80]}")
        return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()

    def is_empty(self, commit: str) -> bool:
        value = self.jj("log", "--no-graph", "-r", commit, "-T", "empty")
        if value not in {"true", "false"}:
            raise IntegrationError(f"cannot determine whether commit is empty: {commit}")
        return value == "true"

    def workspace_heads(self) -> list[dict[str, str]]:
        """Return exact working-copy commits for all registered workspaces."""
        output = self.jj("workspace", "list", "-T", 'name ++ "|" ++ target.commit_id() ++ ";"')
        rows: list[dict[str, str]] = []
        offset = 0
        for match in _WORKSPACE_ROW.finditer(output):
            if match.start() != offset:
                raise IntegrationError("JJ returned malformed workspace identities")
            rows.append({"name": match.group(1), "commit": match.group(2)})
            offset = match.end()
        if offset != len(output) or not rows:
            raise IntegrationError("JJ returned malformed or empty workspace inventory")
        return rows

    def commits_outside(self, head: str, protected_ref: str) -> list[str]:
        """Return commits reachable from a workspace head but not a protected ref."""
        output = self.jj("log", "--no-graph", "-r",
                         f"ancestors({head}) ~ ancestors({protected_ref})", "-T", "commit_id")
        if len(output) % 40:
            raise IntegrationError("JJ returned malformed commit identities for workspace audit")
        return [output[index:index + 40] for index in range(0, len(output), 40)]

    def workspace_commit(self, commit: str) -> dict[str, Any]:
        description = self.jj("log", "--no-graph", "-r", commit, "-T", "description")
        change_id = self.jj("log", "--no-graph", "-r", commit, "-T", "change_id")
        empty = self.jj("log", "--no-graph", "-r", commit, "-T", "empty")
        if empty not in {"true", "false"}:
            raise IntegrationError(f"cannot determine whether workspace commit is empty: {commit}")
        if not change_id:
            raise IntegrationError(f"cannot determine JJ change identity for workspace commit: {commit}")
        return {"commit": commit, "change_id": change_id, "tree": self.tree(commit), "description": description,
                "empty": empty == "true", "conflicted": self.conflict(commit)}

    def conflict(self, commit: str) -> bool:
        value = self.jj("log", "--no-graph", "-r", commit, "-T", "conflict")
        if value not in {"true", "false"}:
            raise IntegrationError(f"cannot determine conflict state for {commit}")
        return value == "true"

    def change(self, commit: str) -> dict[str, Any]:
        resolved = self.resolve(commit)
        description = self.jj("log", "--no-graph", "-r", resolved, "-T", "description")
        parents_output = self.jj("log", "--no-graph", "-r", resolved, "-T", 'parents.map(|p| p.commit_id()).join(" ")')
        parents = parents_output.split() if parents_output else []
        if any(not _HEX40.fullmatch(parent) for parent in parents) or len(parents) != len(set(parents)):
            raise IntegrationError(f"JJ returned malformed parent identities for {resolved}")
        files: set[str] = set()
        for parent in parents:
            for row in self.jj("diff", "--from", parent, "--to", resolved, "--summary").splitlines():
                if not row or " " not in row:
                    raise IntegrationError(f"JJ returned malformed diff summary for {resolved}")
                status, path = row.split(" ", 1)
                if status not in {"A", "D", "M", "R", "C"} or not path:
                    raise IntegrationError(f"JJ returned ambiguous diff summary for {resolved}")
                files.add(row)
        return {"commit": resolved, "description": description, "files": sorted(files), "conflicted": self.conflict(resolved)}

    def operation_id(self) -> str:
        value = self.jj("op", "log", "--no-graph", "-n", "1", "-T", "id")
        if not _OPID.fullmatch(value):
            raise IntegrationError(f"could not identify the JJ operation created by promotion: {value!r}")
        return value

    def move_bookmark(self, name: str, expected_old: str, commit: str) -> None:
        self.jj("bookmark", "move", name, "--from", expected_old, "--to", commit)

    def bookmark_exists(self, name: str) -> bool:
        names = self.jj("bookmark", "list", "-T", 'name ++ "\\n"').splitlines()
        return name in names

    def create_bookmark(self, name: str, commit: str) -> None:
        self.jj("bookmark", "create", name, "--revision", commit)

    def op_exists(self, operation_id: str) -> bool:
        output = self.jj("op", "log", "--no-graph", "-T", "id ++ \"\\n\"")
        return operation_id in output.splitlines()


def _admission_blockers(document: Any, source: str, target: str, tree: str, target_tree: str,
                        commits: list[str], base_dir: Path, *,
                        history_only_recovery: bool = False) -> tuple[list[str], dict[str, Any]]:
    blockers: list[str] = []
    summary: dict[str, Any] = {"schema": None, "issues": [], "evidence": [], "tests": [], "reviewer": None}
    if not isinstance(document, dict):
        return ["admission record must be a JSON object"], summary
    summary["schema"] = document.get("schema")
    if document.get("schema") == "symphony-issue-eligibility.v1":
        check = document.get("last_check") or {}
        review = document.get("review") or {}
        staging = document.get("staging")
        if check.get("status") != "ready":
            blockers.append(f"staging eligibility is {check.get('status', 'unknown')}: {check.get('reason', 'no ready status')}")
        if not review.get("approved_at") or not review.get("candidate_sha") or not review.get("reviewer"):
            blockers.append("independent review decision is absent or incomplete")
        if not staging:
            blockers.append("staging admission receipt is absent")
        blockers.append("eligibility state is not an integration admission receipt")
        summary["issues"] = [document.get("issue")] if document.get("issue") else []
        summary["reviewer"] = review.get("reviewer")
        return blockers, summary

    if document.get("schema") != "prf-dev.integration-admission.v2":
        return ["unsupported admission record schema"], summary
    expected_fields = {"schema", "status", "source_commit", "source_tree", "target_commit", "target_tree", "reviewed_commits",
                       "review", "staging", "qualification", "issues", "evidence"}
    if set(document) != expected_fields:
        blockers.append("admission record fields do not match the v2 contract")

    def evidence_path(item: Any, label: str) -> Path | None:
        if not isinstance(item, dict) or not isinstance(item.get("ref"), str):
            blockers.append(f"{label} evidence reference is missing")
            return None
        digest = str(item.get("sha256", ""))
        if not _HEX64.fullmatch(digest):
            blockers.append(f"{label} evidence digest is malformed")
            return None
        path = Path(item["ref"]).expanduser()
        if not path.is_absolute():
            path = base_dir / path
        try:
            if path.is_symlink() or not path.is_file() or _sha(path.read_bytes()) != digest:
                blockers.append(f"{label} evidence reference is missing or has a digest mismatch")
                return None
            return path
        except OSError:
            blockers.append(f"{label} evidence reference cannot be read")
            return None

    def check_file_ref(item: Any, label: str) -> None:
        evidence_path(item, label)

    def check_recovery_review(actual: Any, expected: dict[str, Any]) -> bool:
        if (not history_only_recovery or not isinstance(actual, dict)
                or actual.get("schema") != "prf-main-integration-recovery-independent-review.v1"
                or actual.get("status") != "approved"
                or actual.get("source_commit") != expected["target_commit"]
                or actual.get("target_commit") != expected["source_commit"]
                or actual.get("source_tree") != expected["target_tree"]
                or actual.get("target_tree") != expected["source_tree"]
                or actual.get("source_tree") != actual.get("target_tree")
                or actual.get("reviewed_commits") != expected["reviewed_commits"]
                or actual.get("reviewed_commit_count") != len(expected["reviewed_commits"])
                or actual.get("reviewer") != expected["reviewer"]
                or actual.get("protected_refs_moved") is not False
                or "history-only" not in str(actual.get("decision", "")).lower()):
            return False
        evidence = actual.get("evidence")
        if not isinstance(evidence, dict):
            return False
        for name, path_key, digest_key in (
                ("packet", "packet", "packet_sha256"),
                ("prior_review", "prior_review", "prior_review_sha256"),
                ("qualification_receipt", "qualification_receipt", "qualification_receipt_sha256")):
            item = evidence.get(name)
            if not isinstance(item, str) or not isinstance(evidence.get(digest_key), str):
                return False
            path = Path(item).expanduser()
            if not path.is_absolute():
                path = base_dir / path
            try:
                if path.is_symlink() or not path.is_file() or _sha(path.read_bytes()) != evidence[digest_key]:
                    return False
            except OSError:
                return False
        return True

    def check_aggregate_ref(item: Any, label: str, expected: dict[str, Any]) -> None:
        path = evidence_path(item, label)
        if path is None:
            return
        try:
            actual = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            blockers.append(f"{label} aggregate evidence is not valid JSON")
            return
        if label != "staging":
            if (not isinstance(actual, dict) or (actual != expected
                    and not (label == "review" and check_recovery_review(actual, expected)))):
                blockers.append(f"{label} aggregate evidence does not bind the exact source, target, trees, and commit range")
            return
        if not isinstance(actual, dict):
            blockers.append(f"{label} aggregate evidence does not bind the exact source, target, trees, and commit range")
            return
        actual_validation = actual.pop("validation_evidence", None)
        if actual != expected:
            blockers.append(f"{label} aggregate evidence does not bind the exact source, target, trees, and commit range")
            return
        expected_tests = qualification.get("tests") if isinstance(qualification, dict) else None
        if (not isinstance(actual_validation, list) or not isinstance(expected_tests, list)
                or len(actual_validation) != len(expected_tests)):
            blockers.append("staging aggregate validation receipts do not match admission qualification")
            return
        for index, (actual_test, expected_test) in enumerate(zip(actual_validation, expected_tests, strict=True)):
            required = {"command", "status", "tree", "ref", "sha256"}
            if (not isinstance(actual_test, dict) or set(actual_test) != required
                    or not isinstance(expected_test, dict) or set(expected_test) != required
                    or any(not isinstance(record.get(key), str)
                           for record in (actual_test, expected_test) for key in required)
                    or any(actual_test.get(key) != expected_test.get(key)
                           for key in ("command", "status", "tree", "sha256"))):
                blockers.append(f"staging aggregate validation receipt {index} differs from qualification")
                continue
            actual_ref = Path(actual_test["ref"]).expanduser()
            if not actual_ref.is_absolute():
                actual_ref = path.parent / actual_ref
            expected_ref = Path(expected_test["ref"]).expanduser()
            if not expected_ref.is_absolute():
                expected_ref = base_dir / expected_ref
            try:
                if (actual_ref.is_symlink() or expected_ref.is_symlink()
                        or actual_ref.resolve() != expected_ref.resolve()):
                    blockers.append(f"staging aggregate validation receipt {index} reference differs from qualification")
            except OSError:
                blockers.append(f"staging aggregate validation receipt {index} reference cannot be resolved")
    if document.get("status") != "admitted":
        blockers.append("candidate is not marked admitted")
    if (document.get("source_commit") != source or document.get("target_commit") != target
            or document.get("source_tree") != tree or document.get("target_tree") != target_tree):
        blockers.append("admission record source/target commits do not match current bookmarks")
    review = document.get("review")
    if not isinstance(review, dict):
        blockers.append("review evidence fields do not match the v2 contract")
        review = {}
    elif set(review) != {"status", "candidate_commit", "reviewer", "reviewed_commits", "ref", "sha256"}:
        blockers.append("review evidence fields do not match the v2 contract")
    if (review.get("status") != "approved" or review.get("candidate_commit") != source
            or not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip()
            or not _HEX64.fullmatch(str(review.get("sha256", "")))):
        blockers.append("independent review evidence is missing, stale, or not bound to the exact candidate")
    check_file_ref(review, "review")
    reviewed = document.get("reviewed_commits")
    if not isinstance(reviewed, list) or reviewed != commits:
        blockers.append("review does not cover the exact ordered set of included commits")
    if review.get("reviewed_commits") != commits:
        blockers.append("review record does not bind the exact ordered set of included commits")
    check_aggregate_ref(review, "review", {
        "schema": "prf-dev.integration-review.v1", "status": "approved",
        "source_commit": source, "target_commit": target, "source_tree": tree,
        "target_tree": target_tree, "reviewed_commits": commits,
        "reviewer": review.get("reviewer"), "issues": document.get("issues"),
    })
    qualification = document.get("qualification")
    if not isinstance(qualification, dict):
        blockers.append("qualification evidence fields do not match the v2 contract")
        qualification = {}
    elif set(qualification) != {"status", "commit", "tree", "tests"}:
        blockers.append("qualification evidence fields do not match the v2 contract")
    if qualification.get("status") != "passed" or qualification.get("commit") != source or qualification.get("tree") != tree:
        blockers.append("integration qualification is missing or does not bind the exact staged tree")
    tests = qualification.get("tests")
    if (not isinstance(tests, list) or not tests
            or any(not isinstance(test, dict) or set(test) != {"command", "status", "tree", "ref", "sha256"}
                   or not isinstance(test.get("command"), str) or not test.get("command")
                   or test.get("status") != "passed" or test.get("tree") != tree for test in tests)):
        blockers.append("passing validation execution receipts for the exact staged tree are missing")
    else:
        for index, test in enumerate(tests):
            check_file_ref(test, f"qualification.tests[{index}]")
    stage = document.get("staging")
    if not isinstance(stage, dict):
        blockers.append("staging evidence fields do not match the v2 contract")
        stage = {}
    elif set(stage) != {"status", "source_commit", "target_commit", "source_tree", "target_tree", "included_commits", "ref", "sha256"}:
        blockers.append("staging evidence fields do not match the v2 contract")
    if (stage.get("status") != "admitted" or stage.get("source_commit") != source
            or stage.get("target_commit") != target
            or stage.get("source_tree") != tree
            or not _HEX40.fullmatch(str(stage.get("target_tree", "")))
            or stage.get("included_commits") != commits
            or not _HEX64.fullmatch(str(stage.get("sha256", "")))):
        blockers.append("staging admission evidence is missing or stale")
    check_file_ref(stage, "staging")
    check_aggregate_ref(stage, "staging", {
        "schema": "prf-dev.staging-admission.v1", "status": "admitted",
        "source_commit": source, "target_commit": target, "source_tree": tree,
        "target_tree": stage.get("target_tree"), "included_commits": commits,
        "issues": document.get("issues"),
    })
    issues = document.get("issues")
    if not isinstance(issues, list) or not issues or any(not isinstance(issue, str) or not issue.strip() for issue in issues):
        blockers.append("associated issue IDs are missing")
    elif len(issues) != len(set(issues)):
        blockers.append("associated issue IDs must be unique")
    evidence = document.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        blockers.append("content-addressed evidence references are missing")
    else:
        for index, item in enumerate(evidence):
            if not isinstance(item, dict) or set(item) != {"ref", "sha256"}:
                blockers.append(f"evidence[{index}] fields do not match the v1 contract")
            check_file_ref(item, f"evidence[{index}]")
    summary.update({"issues": issues if isinstance(issues, list) else [],
                    "evidence": evidence if isinstance(evidence, list) else [],
                    "tests": tests if isinstance(tests, list) else [],
                    "reviewer": review.get("reviewer")})
    return blockers, summary


def preflight(repo: JJRepository, source_ref: str, target_ref: str, admission_path: str | Path,
              staging_refs: tuple[str, ...] = ("agent-c-staging",),
              main_ref: str = "main@origin", allow_main_recovery: bool = False,
              stability_report: str | Path | None = None,
              require_stability: bool = False,
              cycle_assembly: str | Path | None = None,
              disposition_ledger: str | Path | None = None) -> dict[str, Any]:
    blockers: list[str] = []
    admission_file = Path(admission_path).expanduser().resolve()
    workspace_audit: dict[str, Any] | None = None
    stability_evidence = None
    if require_stability:
        if stability_report is None:
            blockers.append("a successful staging stability report is required for integration preflight")
        else:
            try:
                stability_evidence = verify_stability_report(repo, stability_report, staging_refs)
            except IntegrationError as exc:
                blockers.append(str(exc))
    try:
        admission_bytes = admission_file.read_bytes()
        admission = json.loads(admission_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        admission_bytes, admission = b"", None
        blockers.append(f"cannot read valid admission evidence: {type(exc).__name__}")
    try:
        repo.refresh_remote_bookmark(main_ref)
        source, target = repo.resolve(source_ref), repo.resolve(target_ref)
        main = repo.resolve(main_ref)
        source_tree, target_tree = repo.tree(source), repo.tree(target)
        commits = repo.between(target, source)
        if repo.conflict(target):
            blockers.append(f"integration target contains conflicts: {target}")
        main_is_in_target = repo.is_ancestor(main, target)
        recovery_ready = False
        if not main_is_in_target:
            recovery_ready = (allow_main_recovery and repo.is_ancestor(target, source)
                              and repo.is_ancestor(main, source))
            if not recovery_ready:
                blockers.append(f"published main ({main_ref}) is not an ancestor of integration target ({target_ref}); synchronize or use documented divergence recovery with an explicit recovery preflight")
        if source == target:
            blockers.append("source and target are identical; no promotion is allowed")
        elif not repo.is_ancestor(target, source):
            blockers.append("integration target is not an ancestor of staged source")
        if not commits:
            blockers.append("source and target contain no promotable changes")
        changes = [repo.change(commit) for commit in commits]
        cycle_evidence = None
        is_cycle = any("PRF cycle replay source:" in change["description"] for change in changes)
        if is_cycle and (cycle_assembly is None or disposition_ledger is None):
            blockers.append("selective cycle candidates require exact assembly and disposition-ledger evidence")
        elif cycle_assembly is not None or disposition_ledger is not None:
            if cycle_assembly is None or disposition_ledger is None:
                blockers.append("cycle assembly and disposition ledger must be supplied together")
            else:
                try:
                    cycle_evidence = verify_cycle_ledger(repo, cycle_assembly, disposition_ledger, source, target)
                except DispositionError as exc:
                    blockers.append(str(exc))
        for change in changes:
            if change["conflicted"]:
                blockers.append(f"included commit contains conflicts: {change['commit']}")
        # The submitted source may be an immutable candidate ID. The lineage
        # audit must still compare agent workspaces to the protected bookmarks.
        workspace_audit = audit_workspaces(repo, staging_refs=staging_refs)
        admission_reasons, summary = _admission_blockers(admission, source, target, source_tree, target_tree,
                                                         commits, admission_file.parent,
                                                         history_only_recovery=(recovery_ready and source_tree == target_tree))
        blockers.extend(admission_reasons)
        report: dict[str, Any] = {
            "schema": "prf-dev.integration-preflight.v2",
            "status": "ready" if not blockers else "blocked",
            "repository": str(repo.root),
            "source": {"ref": source_ref, "commit": source, "tree": source_tree},
            "target": {"ref": target_ref, "commit": target, "tree": target_tree},
            "main": {"ref": main_ref, "commit": main, "tree": repo.tree(main)},
            "main_recovery": recovery_ready,
            "staging_refs": workspace_audit.get("staging_refs", []),
            # Immutable point-in-time checkpoint for the staging streams. The
            # preflight digest binds these tips; promote recomputes preflight
            # under the promotion lock and rejects any changed stream tip.
            "staging_stream_snapshot": workspace_audit.get("staging_refs", []),
            "stability_report": stability_evidence,
            "cycle_evidence": cycle_evidence,
            "included_changes": changes,
            "workspace_audit": workspace_audit,
            "admission_record": {"path": str(admission_file), "sha256": _sha(admission_bytes), **summary},
            "blockers": blockers,
        }
    except IntegrationError as exc:
        report = {"schema": "prf-dev.integration-preflight.v2", "status": "blocked",
                  "repository": str(repo.root), "source_ref": source_ref, "target_ref": target_ref,
                  "staging_refs": [],
                  "staging_stream_snapshot": [],
                  "stability_report": stability_evidence,
                  "cycle_evidence": None,
                  "admission_record": {"path": str(admission_file), "sha256": _sha(admission_bytes)},
                  "included_changes": [], "workspace_audit": workspace_audit,
                  "blockers": blockers + [str(exc)]}
    digest = _sha(_json_bytes(report))
    report["report_sha256"] = digest
    return report


def audit_workspaces(repo: JJRepository, staging_ref: str = "agent-c-staging",
                     integration_ref: str = "integration", *,
                     staging_refs: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Find committed agent-workspace changes absent from every staging stream and integration."""
    refs = staging_refs or (staging_ref,)
    if not refs or len(set(refs)) != len(refs):
        raise IntegrationError("at least one distinct staging ref is required")
    staging_commits = {ref: repo.resolve(ref) for ref in refs}
    staging = staging_commits[refs[0]]
    integration = repo.resolve(integration_ref)
    workspaces = sorted(
        (workspace for workspace in repo.workspace_heads()
         if workspace["name"].startswith("agent-")
         or (workspace["name"].startswith("symphony-") and "-coding-" in workspace["name"])),
        key=lambda workspace: workspace["name"],
    )
    commit_cache: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    outstanding_ids: set[str] = set()
    outstanding_occurrences = 0

    for workspace in workspaces:
        missing_by_ref = [set(repo.commits_outside(workspace["commit"], commit))
                          for commit in staging_commits.values()]
        missing_staging = set.intersection(*missing_by_ref)
        missing_integration = set(repo.commits_outside(workspace["commit"], integration))
        # A workspace commit already contained in integration is complete for
        # this audit, even if it is no longer an ancestor of a staging tip.
        # Report only commits still absent from integration, then annotate
        # whether they are staged or remain outstanding agent work.
        commits = []
        for commit in sorted(missing_integration):
            if commit not in commit_cache:
                commit_cache[commit] = repo.workspace_commit(commit)
            details = commit_cache[commit]
            if details["empty"]:
                continue
            commits.append({**details, "in_staging": commit not in missing_staging,
                            "in_staging_refs": [ref for ref, staging_commit in staging_commits.items()
                                                if repo.is_ancestor(commit, staging_commit)],
                            "in_integration": commit not in missing_integration})
        if commits:
            outstanding_ids.update(item["commit"] for item in commits)
            outstanding_occurrences += len(commits)
            results.append({"name": workspace["name"], "head": workspace["commit"],
                            "unlanded_commits": commits})

    return {
        "schema": "prf-dev.integration-workspace-audit.v1",
        "status": "attention" if outstanding_ids else "clear",
        "repository": str(repo.root),
        "staging": {"ref": refs[0], "commit": staging},
        "staging_refs": [{"ref": ref, "commit": commit} for ref, commit in staging_commits.items()],
        "integration": {"ref": integration_ref, "commit": integration},
        "workspace_filter": ["agent-*", "symphony-*-coding-*"],
        "workspaces_scanned": len(workspaces),
        "unlanded_commit_count": len(outstanding_ids),
        "workspace_commit_occurrences": outstanding_occurrences,
        "workspaces": results,
        "claim_boundary": (
            "audits non-empty commits reachable from currently registered matching workspaces; "
            "does not discover deleted/unregistered workspaces or prove feature behavior"
        ),
    }


def staging_stability_snapshot(repo: JJRepository,
                               staging_refs: tuple[str, ...] = ("agent-c-staging", "symphony-staging"),
                               *, observed_at: int | None = None) -> dict[str, Any]:
    """Capture a timestamped, content-bound snapshot of protected staging tips."""
    if not staging_refs or len(set(staging_refs)) != len(staging_refs):
        raise IntegrationError("at least one distinct staging ref is required")
    refs = []
    for ref in staging_refs:
        commit = repo.resolve(ref)
        refs.append({"ref": ref, "commit": commit, "tree": repo.tree(commit)})
    report: dict[str, Any] = {
        "schema": "prf-dev.integration-stability-snapshot.v1",
        "status": "observed",
        "repository": str(repo.root),
        "observed_at": int(time.time()) if observed_at is None else observed_at,
        "staging_refs": refs,
    }
    report["snapshot_sha256"] = _sha(_json_bytes(report))
    return report


def load_staging_stability_snapshot(repo: JJRepository, snapshot_path: str | Path,
                                    staging_refs: tuple[str, ...]) -> dict[str, Any]:
    path = Path(snapshot_path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise IntegrationError("staging stability snapshot is missing or unsafe")
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError("cannot read valid staging stability snapshot") from exc
    if not isinstance(snapshot, dict):
        raise IntegrationError("staging stability snapshot must be a JSON object")
    digest = snapshot.get("snapshot_sha256")
    unsigned = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    if (snapshot.get("schema") != "prf-dev.integration-stability-snapshot.v1"
            or digest != _sha(_json_bytes(unsigned))):
        raise IntegrationError("staging stability snapshot schema or digest is invalid")
    observed_at = snapshot.get("observed_at")
    if not isinstance(observed_at, int) or isinstance(observed_at, bool) or observed_at < 0:
        raise IntegrationError("staging stability snapshot timestamp is malformed")
    if snapshot.get("repository") != str(repo.root):
        raise IntegrationError("staging stability snapshot belongs to a different repository")
    refs = snapshot.get("staging_refs")
    if (not isinstance(refs, list) or [item.get("ref") for item in refs if isinstance(item, dict)] != list(staging_refs)
            or len(refs) != len(staging_refs)
            or any(not isinstance(item, dict) or set(item) != {"ref", "commit", "tree"}
                   or not _HEX40.fullmatch(str(item.get("commit", "")))
                   or not _HEX40.fullmatch(str(item.get("tree", ""))) for item in refs)):
        raise IntegrationError("staging stability snapshot does not bind the required staging refs")
    return snapshot


def check_staging_stability(repo: JJRepository, snapshot_path: str | Path,
                            min_stable_seconds: int = 600, *, now: int | None = None) -> dict[str, Any]:
    """Verify staging tips still match a prior snapshot after a quiet interval."""
    blockers: list[str] = []
    try:
        snapshot = json.loads(Path(snapshot_path).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        snapshot = None
        blockers.append(f"cannot read valid stability snapshot: {type(exc).__name__}")

    current_refs: list[dict[str, str]] = []
    observed_at = None
    snapshot_digest = None
    if not isinstance(snapshot, dict):
        blockers.append("stability snapshot must be a JSON object")
    else:
        expected_digest = snapshot.get("snapshot_sha256")
        unsigned = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
        if (snapshot.get("schema") != "prf-dev.integration-stability-snapshot.v1"
                or expected_digest != _sha(_json_bytes(unsigned))):
            blockers.append("stability snapshot schema or digest is invalid")
        if snapshot.get("repository") != str(repo.root):
            blockers.append("stability snapshot belongs to a different repository")
        observed_at = snapshot.get("observed_at")
        snapshot_digest = expected_digest
        refs = snapshot.get("staging_refs")
        if (not isinstance(observed_at, int) or isinstance(observed_at, bool) or observed_at < 0
                or not isinstance(refs, list) or not refs):
            blockers.append("stability snapshot has malformed timestamp or staging refs")
        elif any(not isinstance(item, dict) or set(item) != {"ref", "commit", "tree"}
                 or not isinstance(item.get("ref"), str)
                 or not _HEX40.fullmatch(str(item.get("commit", "")))
                 or not _HEX40.fullmatch(str(item.get("tree", ""))) for item in refs):
            blockers.append("stability snapshot contains malformed ref identities")
        else:
            refs_tuple = tuple(item["ref"] for item in refs)
            if len(set(refs_tuple)) != len(refs_tuple):
                blockers.append("stability snapshot contains duplicate refs")
            try:
                current_refs = staging_stability_snapshot(repo, refs_tuple)["staging_refs"]
            except IntegrationError as exc:
                blockers.append(str(exc))

    current_time = int(time.time()) if now is None else now
    elapsed = current_time - observed_at if isinstance(observed_at, int) and not isinstance(observed_at, bool) else None
    if not isinstance(min_stable_seconds, int) or isinstance(min_stable_seconds, bool) or min_stable_seconds < 1:
        blockers.append("minimum stability interval must be a positive whole number of seconds")
    elif elapsed is not None and elapsed < min_stable_seconds:
        blockers.append(f"staging stability window is too short: {elapsed}s observed, {min_stable_seconds}s required")
    if isinstance(observed_at, int) and current_time < observed_at:
        blockers.append("stability check time precedes the snapshot time")
    if isinstance(snapshot, dict) and current_refs and current_refs != snapshot.get("staging_refs"):
        blockers.append("staging refs changed since the stability snapshot")

    report: dict[str, Any] = {
        "schema": "prf-dev.integration-stability-check.v1",
        "status": "stable" if not blockers else "blocked",
        "repository": str(repo.root),
        "checked_at": current_time,
        "snapshot_sha256": snapshot_digest,
        "snapshot_staging_refs": snapshot.get("staging_refs", []) if isinstance(snapshot, dict) else [],
        "current_staging_refs": current_refs,
        "observed_seconds": elapsed,
        "required_seconds": min_stable_seconds,
        "blockers": blockers,
    }
    report["report_sha256"] = _sha(_json_bytes(report))
    return report


def verify_stability_report(repo: JJRepository, report_path: str | Path,
                            staging_refs: tuple[str, ...], *, now: int | None = None) -> dict[str, Any]:
    """Validate a fresh, successful quiet-window report against current refs."""
    path = Path(report_path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise IntegrationError("staging stability report is missing or unsafe")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError("cannot read valid staging stability report") from exc
    if not isinstance(report, dict):
        raise IntegrationError("staging stability report must be a JSON object")
    digest = report.get("report_sha256")
    unsigned = {key: value for key, value in report.items() if key != "report_sha256"}
    if digest != _sha(_json_bytes(unsigned)):
        raise IntegrationError("staging stability report digest is invalid")
    if report.get("schema") != "prf-dev.integration-stability-check.v1" or report.get("status") != "stable":
        raise IntegrationError("staging stability report is not successful")
    if report.get("blockers") != []:
        raise IntegrationError("staging stability report contains blockers")
    if report.get("repository") != str(repo.root):
        raise IntegrationError("staging stability report belongs to a different repository")
    checked_at = report.get("checked_at")
    current_time = int(time.time()) if now is None else now
    if (not isinstance(checked_at, int) or isinstance(checked_at, bool) or checked_at < 0
            or checked_at > current_time
            or current_time - checked_at > _STABILITY_REPORT_MAX_AGE_SECONDS):
        raise IntegrationError("staging stability report is stale or has an invalid timestamp")
    observed = report.get("observed_seconds")
    required = report.get("required_seconds")
    if (not isinstance(observed, int) or isinstance(observed, bool)
            or not isinstance(required, int) or isinstance(required, bool)
            or required < 600 or observed < required):
        raise IntegrationError("staging stability report does not prove the required 600-second quiet interval")
    refs = report.get("current_staging_refs")
    if (not isinstance(refs, list) or [item.get("ref") for item in refs if isinstance(item, dict)] != list(staging_refs)
            or len(refs) != len(staging_refs)):
        raise IntegrationError("staging stability report does not cover the required staging refs")
    if any(not isinstance(item, dict) or set(item) != {"ref", "commit", "tree"}
           or not _HEX40.fullmatch(str(item.get("commit", "")))
           or not _HEX40.fullmatch(str(item.get("tree", ""))) for item in refs):
        raise IntegrationError("staging stability report contains malformed ref identities")
    snapshot_refs = report.get("snapshot_staging_refs")
    if snapshot_refs != refs:
        raise IntegrationError("staging stability report snapshot and check refs disagree")
    current = staging_stability_snapshot(repo, staging_refs=staging_refs)["staging_refs"]
    if refs != current:
        raise IntegrationError("staging refs changed after the stability check")
    return {"path": str(path.resolve()), "report_sha256": digest, "checked_at": checked_at,
            "observed_seconds": observed, "required_seconds": required, "staging_refs": current}


def _repo_lock(repo: JJRepository) -> Path:
    pointer = repo.root / ".jj" / "repo"
    if pointer.is_file():
        store = (pointer.parent / pointer.read_text(encoding="utf-8").strip()).resolve()
    else:
        store = pointer.resolve()
    return store.parent / f".{store.name}.integration-promotion.lock"


def developer_merge(repo: JJRepository, source_ref: str, record_dir: str | Path,
                    *, target_ref: str = "integration-dev", skip_qualification: bool = False,
                    developer_override: bool = False, reason: str = "incremental-development",
                    workspace_path: str | Path | None = None) -> dict[str, Any]:
    """Fast-forward the unqualified development bookmark and retain a local receipt."""
    if target_ref != "integration-dev":
        raise IntegrationError("developer merges may target only integration-dev")
    if not skip_qualification or not developer_override:
        raise IntegrationError("developer merge requires --skip-qualification and --developer-override")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise IntegrationError("developer override reason must contain 1 to 500 characters")
    if workspace_path is None:
        raise IntegrationError("a dedicated integration-dev workspace path is required")
    dev_workspace = Path(workspace_path).expanduser().resolve()
    if dev_workspace == repo.root or repo.root in dev_workspace.parents:
        raise IntegrationError("integration-dev workspace must be outside the source checkout")
    lock_path = _repo_lock(repo)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise IntegrationError("another integration ref update holds the repository lock") from exc
        source = repo.resolve(source_ref)
        source_tree = repo.tree(source)
        if repo.conflict(source):
            raise IntegrationError("developer merge source contains conflicts")
        integration = repo.resolve("integration")
        created = not repo.bookmark_exists(target_ref)
        workspace_exists = (dev_workspace / ".jj").exists()
        if not workspace_exists and dev_workspace.exists():
            raise IntegrationError("integration-dev workspace path exists but is not a JJ workspace; preserve it")
        if workspace_exists:
            dev_repo = JJRepository(dev_workspace)
            source_store = (repo.root / ".jj" / "repo")
            dev_store = (dev_workspace / ".jj" / "repo")
            source_identity = ((source_store.parent / source_store.read_text(encoding="utf-8").strip()).resolve()
                               if source_store.is_file() else source_store.resolve())
            dev_identity = ((dev_store.parent / dev_store.read_text(encoding="utf-8").strip()).resolve()
                            if dev_store.is_file() else dev_store.resolve())
            if source_identity != dev_identity:
                raise IntegrationError("integration-dev workspace belongs to a different JJ repository")
        elif not workspace_exists:
            status = subprocess.run(["jj", "-R", str(repo.root), "status"], cwd=repo.root,
                                    text=True, capture_output=True, check=False)
            if status.returncode or "The working copy has no changes." not in status.stdout:
                raise IntegrationError("source JJ workspace must be clean before creating integration-dev workspace")
        if created:
            if not repo.is_ancestor(integration, source):
                raise IntegrationError("initial integration-dev source must descend from integration")
            repo.create_bookmark(target_ref, integration)
            target = integration
        else:
            target = repo.resolve(target_ref)
        destination = Path(record_dir).expanduser().resolve() / f"{source}.v2.json"
        if destination.exists():
            try:
                prior = json.loads(destination.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise IntegrationError("existing developer merge record is unreadable; preserve it") from exc
            prior_merge_commit = prior.get("merge_commit")
            if (prior.get("schema") != "prf-dev.developer-merge.v2"
                    or prior.get("source_commit") != source
                    or prior.get("source_tree") != source_tree
                    or prior.get("target_ref") != target_ref
                    or not isinstance(prior_merge_commit, str)
                    or not _HEX40.fullmatch(prior_merge_commit)
                    or not repo.is_ancestor(prior_merge_commit, target)):
                raise IntegrationError("developer merge record path already contains different evidence")
            prior["record"] = str(destination)
            return prior
        if workspace_exists:
            status = subprocess.run(["jj", "-R", str(dev_workspace), "status"], cwd=dev_workspace,
                                    text=True, capture_output=True, check=False)
            if status.returncode:
                raise IntegrationError("could not inspect the integration-dev workspace")
            workspace_commit = dev_repo.resolve("@")
            workspace_parents = repo.parents(workspace_commit)
            pending_merge = set(workspace_parents) == {target, source}
            if "The working copy has no changes." not in status.stdout and not pending_merge:
                raise IntegrationError("integration-dev workspace has uncommitted work; preserve or commit it before merging")
            if workspace_commit not in {target, source} and not pending_merge:
                if (not dev_repo.is_empty(workspace_commit)
                        or any(not repo.is_ancestor(parent, target) for parent in workspace_parents)):
                    raise IntegrationError("integration-dev workspace has committed work outside the current lane tip; preserve or merge it first")
                reset = subprocess.run(["jj", "-R", str(dev_workspace), "edit", target], cwd=dev_workspace,
                                       text=True, capture_output=True, check=False)
                if reset.returncode:
                    raise IntegrationError("could not align the empty integration-dev workspace with its bookmark: "
                                           + (reset.stderr.strip() or reset.stdout.strip()))
        if not workspace_exists:
            added = subprocess.run(["jj", "-R", str(repo.root), "workspace", "add", "--name", "integration-dev",
                                    "--revision", target, str(dev_workspace)], cwd=repo.root,
                                   text=True, capture_output=True, check=False)
            if added.returncode:
                raise IntegrationError("could not create integration-dev JJ workspace: "
                                       + (added.stderr.strip() or added.stdout.strip()))
            dev_repo = JJRepository(dev_workspace)
            workspace_exists = True
        merge_commit = None
        if target == source or repo.is_ancestor(source, target):
            result = target
            outcome = "already-integrated"
        elif repo.is_ancestor(target, source):
            result = source
            outcome = "merged-fast-forward"
        else:
            bases = repo.merge_bases(target, source)
            if len(bases) != 1:
                raise IntegrationError("source and integration-dev must have one unambiguous shared ancestor")
            workspace_commit = dev_repo.resolve("@")
            parents = repo.parents(workspace_commit)
            if set(parents) == {target, source}:
                merge_commit = workspace_commit
            else:
                description = f"Merge {source[:12]} into integration-dev"
                merged = subprocess.run(["jj", "-R", str(dev_workspace), "new", target, source,
                                         "--message", description], cwd=dev_workspace,
                                        text=True, capture_output=True, check=False)
                if merged.returncode:
                    raise IntegrationError("could not create the integration-dev merge: "
                                           + (merged.stderr.strip() or merged.stdout.strip()))
                merge_commit = dev_repo.resolve("@")
            if dev_repo.conflict(merge_commit):
                return {"schema": "prf-dev.developer-merge.v2", "status": "conflicted",
                        "target_ref": target_ref, "target_commit": target, "source_commit": source,
                        "merge_commit": merge_commit, "workspace": str(dev_workspace),
                        "next_step": "resolve conflicts in the integration-dev workspace, then rerun the same prf-dev merge command"}
            result = merge_commit
            outcome = "merged"
        if result != target:
            repo.move_bookmark(target_ref, target, result)
        if dev_repo.resolve("@") != result:
            selected = subprocess.run(["jj", "-R", str(dev_workspace), "edit", result], cwd=dev_workspace,
                                      text=True, capture_output=True, check=False)
            if selected.returncode:
                raise IntegrationError("integration-dev advanced, but its workspace could not be moved to the merge result: "
                                       + (selected.stderr.strip() or selected.stdout.strip()))
        next_change = subprocess.run(["jj", "-R", str(dev_workspace), "new", result, "--message",
                                      "Continue integration-dev"], cwd=dev_workspace,
                                     text=True, capture_output=True, check=False)
        if next_change.returncode:
            raise IntegrationError("integration-dev merged, but could not create its next working change: "
                                   + (next_change.stderr.strip() or next_change.stdout.strip()))
        operation_id = repo.operation_id()
        record = {
            "schema": "prf-dev.developer-merge.v2", "status": outcome,
            "mode": "developer", "repository": str(repo.root),
            "target_ref": target_ref, "target_before": target,
            "source_ref": source_ref, "source_commit": source, "source_tree": source_tree,
            "merge_commit": result, "merge_tree": repo.tree(result),
            "merge_parents": repo.parents(result),
            "workspace": str(dev_workspace),
            "created_integration_dev": created, "qualification": "deferred",
            "qualification_deferral": {"authorized": True, "authorized_by": "repository-owner",
                                       "reason": reason.strip()},
            "developer_override": True,
            "independent_review": "not-performed", "authorized_by": "repository-owner",
            "reason": reason.strip(), "jj_operation_id": operation_id,
            "claim_boundary": "local developer-mode override record; not authenticated identity, technical qualification, independent review, acceptance, ratification, or release authorization"
        }
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json_exclusive(destination, record)
        record["record"] = str(destination)
        return record


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_json(path: Path, value: dict[str, Any]) -> None:
    temp = path.with_name(path.name + ".tmp")
    with temp.open("wb") as stream:
        stream.write(_json_bytes(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    _fsync_directory(path.parent)


def _write_json_exclusive(path: Path, value: dict[str, Any]) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _json_bytes(value)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise IntegrationError("cannot create promotion record: path already exists") from exc
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    _fsync_directory(path.parent)


def promote(repo: JJRepository, source_ref: str, target_ref: str, admission_path: str | Path,
            preflight_path: str | Path, expected_preflight_sha256: str, record_path: str | Path,
            staging_refs: tuple[str, ...] = ("agent-c-staging",),
            main_ref: str | None = None, allow_main_recovery: bool = False,
            promotion_authorization: dict[str, Any] | None = None,
            cycle_assembly: str | Path | None = None,
            disposition_ledger: str | Path | None = None) -> dict[str, Any]:
    if promotion_authorization is not None and target_ref != "integration":
        raise IntegrationError("authenticated interactive promotion may target only integration")
    if not _HEX64.fullmatch(expected_preflight_sha256):
        raise IntegrationError("a full preflight SHA-256 is required")
    preflight_file = Path(preflight_path).expanduser().resolve()
    try:
        saved = json.loads(preflight_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError("cannot read preflight report") from exc
    saved_digest = saved.pop("report_sha256", None)
    actual_digest = _sha(_json_bytes(saved))
    if saved_digest != expected_preflight_sha256 or actual_digest != expected_preflight_sha256:
        raise IntegrationError("preflight report digest does not match the independently supplied pin")
    if (saved.get("schema") != "prf-dev.integration-preflight.v2"
            or saved.get("status") != "ready" or saved.get("repository") != str(repo.root)):
        raise IntegrationError("preflight is not ready for this repository")
    stability = saved.get("stability_report")
    if not isinstance(stability, dict) or not stability.get("path"):
        raise IntegrationError("preflight does not contain a verified staging stability report")

    lock_path = _repo_lock(repo)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise IntegrationError("another integration promotion holds the repository lock") from exc
        fresh = preflight(repo, source_ref, target_ref, admission_path, staging_refs=staging_refs,
                          main_ref=main_ref or saved.get("main", {}).get("ref", "main@origin"),
                          allow_main_recovery=allow_main_recovery or saved.get("main_recovery", False),
                          stability_report=stability["path"], require_stability=True,
                          cycle_assembly=cycle_assembly, disposition_ledger=disposition_ledger)
        if fresh["status"] != "ready" or fresh["report_sha256"] != expected_preflight_sha256:
            raise IntegrationError("bookmarks or evidence changed since preflight; requalification required")
        record_file = Path(record_path).expanduser().resolve()
        if record_file == preflight_file:
            raise IntegrationError("promotion record must not overwrite the preflight report")
        try:
            record_file.relative_to(repo.root)
        except ValueError:
            pass
        else:
            raise IntegrationError("promotion record must be outside the checked-out repository")
        record = {"schema": "prf-dev.integration-promotion.v1", "status": "promotion-started",
                  "repository": str(repo.root), "preflight_sha256": expected_preflight_sha256,
                  "source": fresh["source"], "target_before": fresh["target"],
                  "included_changes": fresh["included_changes"], "admission_record": fresh["admission_record"],
                  "issues": fresh["admission_record"].get("issues", []), "tests": fresh["admission_record"].get("tests", [])}
        if promotion_authorization is not None:
            if (promotion_authorization.get("status") != "authenticated"
                    or promotion_authorization.get("principal") != "agent-c-staging"
                    or promotion_authorization.get("role") != "integration-promoter"
                    or promotion_authorization.get("repository_id") != "protocol-robustness-framework"
                    or promotion_authorization.get("commit") != fresh["source"]["commit"]
                    or promotion_authorization.get("tree") != fresh["source"]["tree"]
                    or promotion_authorization.get("target_ref") != target_ref
                    or promotion_authorization.get("target_commit") != fresh["target"]["commit"]):
                raise IntegrationError("promotion authorization does not bind this exact candidate")
            record["promotion_authorization"] = promotion_authorization
        _write_json_exclusive(record_file, record)
        try:
            if (repo.resolve(source_ref) != fresh["source"]["commit"]
                    or repo.resolve(target_ref) != fresh["target"]["commit"]):
                raise IntegrationError("source or target bookmark changed immediately before conditional move")
            repo.move_bookmark(target_ref, fresh["target"]["commit"], fresh["source"]["commit"])
            operation_id = repo.operation_id()
            final_commit = repo.resolve(target_ref)
            final_tree = repo.tree(final_commit)
            if final_commit != fresh["source"]["commit"] or final_tree != fresh["source"]["tree"]:
                raise IntegrationError("post-move bookmark or tree differs from the qualified candidate")
            if not repo.op_exists(operation_id):
                raise IntegrationError("JJ operation receipt is not present in operation history")
            record.update({"status": "promoted", "result": {"ref": target_ref, "commit": final_commit, "tree": final_tree},
                           "jj_operation_id": operation_id})
            _replace_json(record_file, record)
            return record
        except Exception as exc:
            record.update({"status": "promotion-failed", "failure": f"{type(exc).__name__}: {exc}"})
            _replace_json(record_file, record)
            raise


def sync_main(repo: JJRepository, integration_ref: str = "integration",
              main_ref: str = "main@origin") -> dict[str, Any]:
    """Synchronize already-published main into integration by fast-forward only."""
    lock_path = _repo_lock(repo)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise IntegrationError("another integration promotion or synchronization holds the repository lock") from exc
        repo.refresh_remote_bookmark(main_ref)
        integration = repo.resolve(integration_ref)
        main = repo.resolve(main_ref)
        if repo.is_ancestor(main, integration):
            return {"schema": "prf-dev.integration-main-sync.v1", "status": "already-synchronized",
                    "integration": {"ref": integration_ref, "commit": integration, "tree": repo.tree(integration)},
                    "main": {"ref": main_ref, "commit": main, "tree": repo.tree(main)}}
        if not repo.is_ancestor(integration, main):
            raise IntegrationError("main and integration diverged; fast-forward sync is unsafe; use documented divergence recovery")
        if repo.conflict(main):
            raise IntegrationError("published main target contains conflicts")
        repo.move_bookmark(integration_ref, integration, main)
        current = repo.resolve(integration_ref)
        if current != main:
            raise IntegrationError("integration did not reach the accepted main commit")
        operation_id = repo.operation_id()
        if not repo.op_exists(operation_id):
            raise IntegrationError("JJ synchronization operation receipt is not present in operation history")
        return {"schema": "prf-dev.integration-main-sync.v1", "status": "synchronized",
                "integration": {"ref": integration_ref, "commit": current, "tree": repo.tree(current)},
                "main": {"ref": main_ref, "commit": main, "tree": repo.tree(main)},
                "method": "conditional-fast-forward", "jj_operation_id": operation_id}


def verify(repo: JJRepository, record_path: str | Path) -> dict[str, Any]:
    try:
        record = json.loads(Path(record_path).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrationError("cannot read promotion record") from exc
    if record.get("schema") != "prf-dev.integration-promotion.v1" or record.get("status") != "promoted":
        raise IntegrationError("promotion record is missing or not successful")
    if record.get("repository") != str(repo.root):
        raise IntegrationError("promotion record belongs to a different repository")
    result = record.get("result") or {}
    current = repo.resolve(result.get("ref", ""))
    result_commit = result.get("commit", "")
    if repo.tree(result_commit) != result.get("tree"):
        raise IntegrationError("recorded promotion tree identity is invalid")
    if current != result_commit and not repo.between(result_commit, current):
        raise IntegrationError("integration bookmark no longer descends from the recorded promotion result")
    included = record.get("included_changes")
    target_before = (record.get("target_before") or {}).get("commit", "")
    if not isinstance(included, list) or not included:
        raise IntegrationError("promotion record has no included-change lineage")
    recorded_commits = [item.get("commit") for item in included if isinstance(item, dict)]
    if len(recorded_commits) != len(included) or repo.between(target_before, result_commit) != recorded_commits:
        raise IntegrationError("promotion record does not match the resulting commit lineage")
    if not repo.op_exists(record.get("jj_operation_id", "")):
        raise IntegrationError("recorded JJ operation is absent from operation history")
    result_record = {"schema": "prf-dev.integration-verification.v1", "status": "verified",
            "result": result, "current_integration_commit": current, "jj_operation_id": record["jj_operation_id"],
            "included_commits": [item["commit"] for item in included]}
    authorization = record.get("promotion_authorization")
    if authorization is not None:
        if (not isinstance(authorization, dict)
                or authorization.get("principal") != "agent-c-staging"
                or authorization.get("role") != "integration-promoter"
                or authorization.get("status") != "authenticated"
                or authorization.get("repository_id") != "protocol-robustness-framework"
                or authorization.get("commit") != record.get("source", {}).get("commit")
                or authorization.get("tree") != record.get("source", {}).get("tree")
                or authorization.get("target_ref") != "integration"
                or authorization.get("target_commit") != record.get("target_before", {}).get("commit")
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(authorization.get("trust_policy_root", "")))
                or not isinstance(authorization.get("challenge_id"), str)
                or not authorization.get("consumed_at")):
            raise IntegrationError("promotion record has invalid promoter authentication evidence")
        result_record["promotion_authorization"] = authorization
    return result_record


def trigger(repo: JJRepository, source_ref: str, target_ref: str, review_path: str | Path,
            staging_path: str | Path, issue: str, reviewer: str, records_dir: str | Path,
            authorize_promoter: Callable[[], dict[str, Any]] | None = None,
            stability_report: str | Path | None = None) -> dict[str, Any]:
    """Auto-promote only a newly admitted, exactly reviewed fast-forward candidate."""
    if target_ref != "integration":
        return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                "blockers": ["interactive integration promotion may target only the integration bookmark"]}
    records = Path(records_dir).expanduser().resolve()
    try:
        records.relative_to(repo.root)
    except ValueError:
        pass
    else:
        return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                "blockers": ["integration records must be outside the checked-out repository"]}
    records.mkdir(parents=True, exist_ok=True)
    source = repo.resolve(source_ref)
    target = repo.resolve(target_ref)
    try:
        main = repo.resolve("main@origin")
    except IntegrationError as exc:
        main = None
    source_tree = repo.tree(source)
    target_tree = repo.tree(target)
    admission_path = records / f"admission-{source[:12]}.json"
    preflight_path = records / f"preflight-{source[:12]}.json"
    promotion_path = records / f"promotion-{source[:12]}.json"

    def blocked(*reasons: str) -> dict[str, Any]:
        return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                "source": {"ref": source_ref, "commit": source, "tree": source_tree},
                "target": {"ref": target_ref, "commit": target, "tree": target_tree},
                "blockers": list(reasons)}

    if main is None:
        return blocked("published main@origin is unavailable; fetch and resolve it before integration admission")
    if not repo.is_ancestor(main, target):
        return blocked("published main@origin is not an ancestor of integration; synchronize or use documented divergence recovery")

    if source == target and promotion_path.is_file():
        try:
            verified = verify(repo, promotion_path)
        except IntegrationError as exc:
            return blocked(f"existing promotion record does not verify: {exc}")
        return {"schema": "prf-dev.integration-trigger.v1", "status": "already-promoted",
                "admission_record": str(admission_path), "promotion_record": str(promotion_path),
                "verification": verified}

    try:
        review_input = Path(review_path).expanduser()
        stage_input = Path(staging_path).expanduser()
        if review_input.is_symlink() or stage_input.is_symlink():
            return blocked("review and staging evidence must not be symlinks")
        review_file = review_input.resolve()
        review_bytes = review_file.read_bytes()
        review = json.loads(review_bytes)
        stage_file = stage_input.resolve()
        stage_bytes = stage_file.read_bytes()
        stage = json.loads(stage_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        return blocked(f"cannot read valid review and staging evidence: {type(exc).__name__}")

    review_fields = {"schema", "status", "source_commit", "target_commit", "source_tree", "target_tree",
                     "reviewed_commits", "reviewer", "issues"}
    stage_fields = {"schema", "status", "source_commit", "target_commit", "source_tree", "target_tree",
                    "included_commits", "issues", "validation_evidence"}
    if (not isinstance(review, dict) or set(review) != review_fields
            or review.get("schema") != "prf-dev.integration-review.v1"
            or review.get("status") != "approved"):
        return blocked("review input must be an exact-range prf-dev.integration-review.v1 record")
    if (not isinstance(stage, dict) or set(stage) != stage_fields
            or stage.get("schema") != "prf-dev.staging-admission.v1"
            or stage.get("status") != "admitted"):
        return blocked("staging input must be an exact-range prf-dev.staging-admission.v1 record")
    if not isinstance(issue, str) or not issue.strip():
        return blocked("single-issue trigger requires a non-empty issue identifier")
    if not isinstance(reviewer, str) or not reviewer.strip():
        return blocked("SYMPHONY_REVIEWER_ID is required to identify the independent reviewer")
    if review.get("reviewer") != reviewer.strip():
        return blocked("reviewer identity does not match the exact-range review record")
    if review.get("issues") != [issue] or stage.get("issues") != [issue]:
        return blocked("single-issue trigger requires both aggregate records to name exactly that issue")

    try:
        included = repo.between(target, source)
    except IntegrationError as exc:
        return blocked(str(exc))
    if not repo.is_ancestor(target, source) or not included:
        return blocked("staging tip is not a non-empty fast-forward descendant of integration")
    if review.get("reviewed_commits") != included:
        return blocked("reviewed commits do not exactly cover the ordered integration-to-staging range")
    expected_identity = {
        "source_commit": source, "target_commit": target,
        "source_tree": source_tree, "target_tree": target_tree,
    }
    if any(any(record.get(key) != value for key, value in expected_identity.items())
           for record in (review, stage)):
        return blocked("review or staging record does not bind the current commits and trees")
    if stage.get("included_commits") != included:
        return blocked("staging admission does not bind the exact ordered integration-to-staging range")
    executions = stage.get("validation_evidence")
    if (not isinstance(executions, list) or not executions
            or any(not isinstance(item, dict) or set(item) != {"command", "status", "tree", "ref", "sha256"}
                   or item.get("status") != "passed" or item.get("tree") != source_tree
                   or not isinstance(item.get("command"), str) or not item.get("command")
                   or not isinstance(item.get("ref"), str) or not item.get("ref")
                   or not _HEX64.fullmatch(str(item.get("sha256", ""))) for item in executions)):
        return blocked("staging receipt lacks digest-bound validation execution evidence for the exact tree")

    normalized_executions = []
    for item in executions:
        raw_path = Path(item["ref"]).expanduser()
        if not raw_path.is_absolute():
            raw_path = stage_file.parent / raw_path
        try:
            if raw_path.is_symlink() or not raw_path.is_file():
                return blocked(f"validation execution evidence is missing or unsafe: {raw_path}")
            normalized_path = raw_path.resolve()
            digest = _sha(normalized_path.read_bytes())
        except OSError:
            return blocked(f"validation execution evidence cannot be read: {raw_path}")
        if digest != item["sha256"]:
            return blocked(f"validation execution evidence digest mismatch: {raw_path}")
        normalized_executions.append({**item, "ref": str(normalized_path)})

    evidence = []
    evidence_paths = [review_file, stage_file, *[Path(item["ref"]) for item in normalized_executions]]
    log_value = stage.get("log")
    if isinstance(log_value, str) and log_value:
        log_path = Path(log_value).expanduser()
        if not log_path.is_absolute():
            log_path = stage_file.parent / log_path
        evidence_paths.append(log_path)
    for path in evidence_paths:
        try:
            if path.is_symlink() or not path.is_file():
                return blocked(f"required evidence file is missing or unsafe: {path}")
            resolved_path = path.resolve()
            evidence.append({"ref": str(resolved_path), "sha256": _sha(resolved_path.read_bytes())})
        except OSError:
            return blocked(f"required evidence file cannot be read: {path}")

    admission = {
        "schema": "prf-dev.integration-admission.v2", "status": "admitted",
        "source_commit": source, "source_tree": source_tree,
        "target_commit": target, "target_tree": target_tree,
        "reviewed_commits": included,
        "review": {"status": "approved", "candidate_commit": source, "reviewer": reviewer.strip(),
                   "reviewed_commits": included,
                   "ref": str(review_file), "sha256": _sha(review_bytes)},
        "staging": {"status": "admitted", "source_commit": source, "target_commit": target,
                    "source_tree": source_tree, "target_tree": target_tree,
                    "included_commits": included,
                    "ref": str(stage_file), "sha256": _sha(stage_bytes)},
        "qualification": {"status": "passed", "commit": source, "tree": source_tree,
                          "tests": normalized_executions},
        "issues": [issue], "evidence": evidence,
    }
    admission_bytes = _json_bytes(admission)
    try:
        if admission_path.exists():
            if admission_path.read_bytes() != admission_bytes:
                return blocked("existing admission record differs; preserve and inspect it")
        else:
            _write_json_exclusive(admission_path, admission)
    except OSError as exc:
        return blocked(f"cannot persist admission record: {type(exc).__name__}")

    staging_refs = ("agent-c-staging", "symphony-staging")
    report = preflight(repo, source_ref, target_ref, admission_path, staging_refs=staging_refs,
                       stability_report=stability_report, require_stability=True)
    _replace_json(preflight_path, report)
    if report.get("status") != "ready":
        return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                "admission_record": str(admission_path), "preflight_report": str(preflight_path),
                "blockers": report.get("blockers", [])}
    promotion_authorization = None
    if authorize_promoter is not None:
        try:
            promotion_authorization = authorize_promoter()
        except Exception as exc:
            return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                    "admission_record": str(admission_path), "preflight_report": str(preflight_path),
                    "blockers": [f"promoter authentication failed: {type(exc).__name__}: {exc}"]}
        if (promotion_authorization.get("principal") != "agent-c-staging"
                or promotion_authorization.get("role") != "integration-promoter"
                or promotion_authorization.get("repository_id") != "protocol-robustness-framework"
                or promotion_authorization.get("commit") != source
                or promotion_authorization.get("tree") != source_tree
                or promotion_authorization.get("target_ref") != target_ref
                or promotion_authorization.get("target_commit") != report.get("target", {}).get("commit")):
            return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                    "admission_record": str(admission_path), "preflight_report": str(preflight_path),
                    "blockers": ["authenticated promoter or candidate identity does not match this integration request"]}
    try:
        promoted = promote(repo, source_ref, target_ref, admission_path, preflight_path,
                           report["report_sha256"], promotion_path, staging_refs=staging_refs,
                           promotion_authorization=promotion_authorization)
        verified = verify(repo, promotion_path)
    except IntegrationError as exc:
        return {"schema": "prf-dev.integration-trigger.v1", "status": "blocked",
                "admission_record": str(admission_path), "preflight_report": str(preflight_path),
                "promotion_record": str(promotion_path), "blockers": [str(exc)]}
    return {"schema": "prf-dev.integration-trigger.v1", "status": "promoted",
            "admission_record": str(admission_path), "preflight_report": str(preflight_path),
            "promotion_record": str(promotion_path), "promotion": promoted, "verification": verified}
