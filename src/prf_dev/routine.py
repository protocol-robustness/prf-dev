from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from typing import Any

from prf_dev.integration import IntegrationError, JJRepository


_HEX40 = re.compile(r"^[0-9a-f]{40}$")


class RoutineError(Exception):
    pass


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _policy(path: Path) -> tuple[dict, str]:
    value = _read(path)
    if (set(value) != {"schema", "policy_id", "principals"}
            or value.get("schema") != "prf-dev.routine-trust-policy.v1"
            or not isinstance(value.get("policy_id"), str) or not value["policy_id"].strip()
            or not isinstance(value.get("principals"), dict) or not value["principals"]):
        raise RoutineError("unsupported routine trust policy")
    for principal, entry in value["principals"].items():
        if (not isinstance(principal, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+", principal) or not isinstance(entry, dict)
                or set(entry) != {"public_key", "roles", "repositories", "status"}
                or not isinstance(entry.get("public_key"), str)
                or not entry["public_key"].startswith("ssh-ed25519 ")
                or not isinstance(entry.get("roles"), list) or not entry["roles"]
                or any(not isinstance(role, str) or role not in {"routine-coder", "routine-reviewer", "routine-stager"} for role in entry["roles"])
                or not isinstance(entry.get("repositories"), list) or not entry["repositories"]
                or any(not isinstance(repo, str) or not repo for repo in entry["repositories"])
                or entry.get("status") not in {"active", "revoked", "retired"}):
            raise RoutineError(f"malformed routine trust principal: {principal}")
    return value, _digest(value)


def _read(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise RoutineError(f"expected regular non-symlink file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RoutineError(f"cannot read JSON record {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RoutineError(f"expected JSON object: {path}")
    return value


def _run(argv: list[str], *, cwd: Path, input_data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(argv, cwd=cwd, input=input_data, capture_output=True, check=False)
    except OSError as exc:
        raise RoutineError(f"cannot run {argv[0]}: {exc}") from exc
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip() or result.stdout.decode(errors="replace").strip()
        raise RoutineError(f"{argv[0]} failed: {message}")
    return result.stdout


def _signed(record: dict, *, role: str, principal: str, key: Path, output: Path) -> dict:
    payload = _canonical(record)
    with tempfile.TemporaryDirectory(prefix="prf-routine-sign-") as raw:
        payload_path = Path(raw) / "payload"
        payload_path.write_bytes(payload)
        sig_path = _run(["ssh-keygen", "-Y", "sign", "-f", str(key.expanduser()), "-n", role, str(payload_path)], cwd=Path(raw))
        del sig_path
        signature = payload_path.with_name("payload.sig").read_bytes()
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    signature_name = output.name + ".sig"
    signature_path = output.parent / signature_name
    if output.exists() or signature_path.exists():
        raise RoutineError(f"refusing to overwrite existing routine record or signature: {output}")
    signature_path.write_bytes(signature)
    signed = {**record, "signature": {"principal": principal, "role": role, "namespace": role,
                                       "payload_digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                                       "file": signature_name,
                                       "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(_canonical(signed))
    return signed


def submission(repo: JJRepository, *, repository_id: str, issue: str, base_ref: str, candidate_ref: str,
               principal: str, key: Path, evidence: Path, trust_path: Path, output: Path) -> dict:
    base, candidate = repo.resolve(base_ref), repo.resolve(candidate_ref)
    reverse = repo.between(candidate, base)
    commits = repo.between(base, candidate)
    if reverse or not commits:
        raise RoutineError("candidate must be a non-empty descendant of the declared base")
    if any(repo.conflict(commit) for commit in commits):
        raise RoutineError("candidate contains a conflicted change")
    if evidence.is_symlink() or not evidence.is_file():
        raise RoutineError("submission evidence must be a regular file")
    _, trust_root = _policy(trust_path)
    record = {"schema": "prf-dev.routine-submission.v1", "repository_id": repository_id,
              "issue": issue, "base_commit": base, "candidate_commit": candidate,
              "candidate_tree": repo.tree(candidate), "included_commits": commits,
              "trust_policy_root": trust_root,
              "evidence_ref": evidence.name, "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
              "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    return _signed(record, role="routine-coder", principal=principal, key=key, output=output)


def review(submission_path: Path, *, verdict: str, principal: str, key: Path, evidence: Path,
           trust_path: Path, output: Path) -> dict:
    candidate = _read(submission_path)
    if candidate.get("schema") != "prf-dev.routine-submission.v1":
        raise RoutineError("unsupported submission schema")
    if verdict not in {"approved", "rejected"}:
        raise RoutineError("review verdict must be approved or rejected")
    if evidence.is_symlink() or not evidence.is_file():
        raise RoutineError("review evidence must be a regular file")
    _, trust_root = _policy(trust_path)
    if candidate.get("trust_policy_root") != trust_root:
        raise RoutineError("submission trust policy differs from review policy")
    record = {"schema": "prf-dev.routine-review.v1", "issue": candidate["issue"],
              "repository_id": candidate["repository_id"], "submission_digest": _digest(candidate),
              "trust_policy_root": trust_root,
              "candidate_commit": candidate["candidate_commit"], "candidate_tree": candidate["candidate_tree"],
              "verdict": verdict, "evidence_ref": evidence.name,
              "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
              "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    return _signed(record, role="routine-reviewer", principal=principal, key=key, output=output)


def staging(repo: JJRepository, submission_path: Path, review_path: Path, *, staging_base_ref: str,
            staged_ref: str, principal: str, key: Path, execution_receipts: list[dict], trust_path: Path,
            output: Path, execution_waiver: dict | None = None) -> dict:
    submitted, reviewed = _read(submission_path), _read(review_path)
    if reviewed.get("verdict") != "approved" or reviewed.get("submission_digest") != _digest(submitted):
        raise RoutineError("staging requires approval bound to the exact submission")
    reviewer_signature = reviewed.get("signature")
    if not isinstance(reviewer_signature, dict) or not isinstance(reviewer_signature.get("principal"), str):
        raise RoutineError("staging requires a signed independent review")
    if submitted["signature"]["principal"] == reviewer_signature["principal"]:
        raise RoutineError("coder cannot review their own submission")
    if (reviewed.get("candidate_commit") != submitted.get("candidate_commit")
            or reviewed.get("candidate_tree") != submitted.get("candidate_tree")):
        raise RoutineError("review candidate identity differs from the signed submission")
    base, staged = repo.resolve(staging_base_ref), repo.resolve(staged_ref)
    included = repo.between(base, staged)
    if not included or repo.between(staged, base):
        raise RoutineError("staging result must be a non-empty descendant of its declared base")
    if any(repo.conflict(commit) for commit in included):
        raise RoutineError("staging result contains a conflicted change")
    source = submitted["candidate_commit"]
    source_tree = submitted["candidate_tree"]
    successor = next((commit for commit in included if repo.tree(commit) == source_tree), None)
    if not successor:
        raise RoutineError("staging does not include a same-tree successor for the reviewed candidate")
    staging_tree = repo.tree(staged)
    if execution_waiver is None:
        _verify_execution_receipts(execution_receipts, {source_tree, staging_tree}, output.parent)
    else:
        if execution_receipts:
            raise RoutineError("staging cannot combine execution receipts with an execution waiver")
        _verify_execution_waiver(execution_waiver, source, source_tree, staged, staging_tree, output.parent)
    _, trust_root = _policy(trust_path)
    if submitted.get("trust_policy_root") != trust_root or reviewed.get("trust_policy_root") != trust_root:
        raise RoutineError("submission/review trust policy differs from staging policy")
    record = {"schema": "prf-dev.routine-staging-receipt.v1", "issue": submitted["issue"],
              "repository_id": submitted["repository_id"], "submission_digest": _digest(submitted),
              "trust_policy_root": trust_root,
              "review_digest": _digest(reviewed), "source_commit": source,
              "source_tree": source_tree, "staged_successor_commit": successor,
              "staged_successor_tree": repo.tree(successor), "staging_base_commit": base,
              "staging_result_commit": staged, "staging_result_tree": staging_tree,
              "included_commits": included, "execution_receipts": execution_receipts,
              "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    if execution_waiver is not None:
        record["execution_waiver"] = execution_waiver
    return _signed(record, role="routine-stager", principal=principal, key=key, output=output)


def _verify_execution_waiver(waiver: Any, source_commit: str, source_tree: str,
                             staging_commit: str, staging_tree: str, base: Path) -> None:
    required = {"schema", "reason", "candidate_commit", "candidate_tree", "staging_commit",
                "staging_tree", "evidence_ref", "evidence_sha256"}
    if not isinstance(waiver, dict) or set(waiver) != required or waiver.get("schema") != "prf-dev.routine-execution-waiver.v1":
        raise RoutineError("execution waiver is malformed")
    if (waiver.get("candidate_commit") != source_commit or waiver.get("candidate_tree") != source_tree
            or waiver.get("staging_commit") != staging_commit or waiver.get("staging_tree") != staging_tree):
        raise RoutineError("execution waiver does not bind the exact candidate and staging commits/trees")
    if not isinstance(waiver.get("reason"), str) or not waiver["reason"].strip():
        raise RoutineError("execution waiver requires a non-empty exception reason")
    if not isinstance(waiver.get("evidence_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", waiver["evidence_sha256"]):
        raise RoutineError("execution waiver evidence digest is malformed")
    ref = Path(waiver.get("evidence_ref", "")).expanduser()
    if not ref.is_absolute():
        ref = base / ref
    if ref.is_symlink() or not ref.is_file() or hashlib.sha256(ref.read_bytes()).hexdigest() != waiver["evidence_sha256"]:
        raise RoutineError("execution waiver evidence is missing or its digest does not match")


def _verify_signature(record: dict, path: Path, trust: dict, role: str) -> str:
    sig = record.get("signature")
    if not isinstance(sig, dict) or set(sig) != {"principal", "role", "namespace", "payload_digest", "file", "signed_at"}:
        raise RoutineError(f"missing or malformed {role} signature")
    principal = sig["principal"]
    key = trust.get("principals", {}).get(principal)
    if not key or key.get("status") != "active" or role not in key.get("roles", []):
        raise RoutineError(f"principal is not trusted for {role}: {principal}")
    if key.get("repositories") and record.get("repository_id") not in key["repositories"]:
        raise RoutineError(f"principal is outside trusted repository scope: {principal}")
    if role not in {"routine-coder", "routine-reviewer", "routine-stager"} or sig["role"] != role or sig["namespace"] != role:
        raise RoutineError("signature role or domain namespace mismatch")
    unsigned = {name: value for name, value in record.items() if name != "signature"}
    payload = _canonical(unsigned)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    if digest != sig["payload_digest"]:
        raise RoutineError("signed payload digest mismatch")
    signature_path = path.parent / sig["file"]
    if signature_path.is_symlink() or not signature_path.is_file() or signature_path.parent.resolve() != path.parent.resolve():
        raise RoutineError("signature file missing or unsafe")
    public = key.get("public_key", "")
    if not public.startswith("ssh-ed25519 ") or "\n" in public or "\r" in public:
        raise RoutineError("unsupported trusted public key")
    with tempfile.TemporaryDirectory(prefix="prf-routine-verify-") as raw:
        temp = Path(raw)
        allowed = temp / "allowed_signers"
        allowed.write_text(f"{principal} {public}\n", encoding="utf-8")
        allowed.chmod(0o600)
        payload_file = temp / "payload"
        payload_file.write_bytes(payload)
        signature_copy = temp / "signature"
        signature_copy.write_bytes(signature_path.read_bytes())
        _run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", principal,
              "-n", role, "-s", str(signature_copy)], cwd=temp, input_data=payload)
    return principal


def _verify_evidence(record: dict, record_path: Path) -> None:
    name = record.get("evidence_ref")
    if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
        raise RoutineError("evidence reference must be a sibling filename")
    evidence = record_path.parent / name
    if evidence.is_symlink() or not evidence.is_file():
        raise RoutineError("signed evidence artifact is missing or unsafe")
    if hashlib.sha256(evidence.read_bytes()).hexdigest() != record.get("evidence_sha256"):
        raise RoutineError("signed evidence digest mismatch")


def _verify_execution_receipts(receipts: Any, trees: str | set[str], base: Path) -> None:
    if not isinstance(receipts, list) or not receipts:
        raise RoutineError("staging requires digest-bound qualification execution receipts")
    required_trees = {trees} if isinstance(trees, str) else set(trees)
    if not required_trees or any(not _HEX40.fullmatch(tree) for tree in required_trees):
        raise RoutineError("qualification execution receipt tree set is malformed")
    observed_trees: set[str] = set()
    for index, item in enumerate(receipts):
        if (not isinstance(item, dict) or set(item) != {"command", "status", "tree", "ref", "sha256"}
                or not isinstance(item.get("command"), str) or not item["command"].strip()
                or item.get("status") != "passed" or item.get("tree") not in required_trees
                or not isinstance(item.get("ref"), str) or not item["ref"]
                or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256", "")))):
            raise RoutineError(f"qualification execution receipt {index} is malformed or does not bind the candidate tree")
        path = Path(item["ref"]).expanduser()
        if not path.is_absolute():
            path = base / path
        if path.is_symlink() or not path.is_file():
            raise RoutineError(f"qualification execution artifact is missing or unsafe: {path}")
        artifact_bytes = path.read_bytes()
        if hashlib.sha256(artifact_bytes).hexdigest() != item["sha256"]:
            raise RoutineError(f"qualification execution artifact digest mismatch: {path}")
        try:
            artifact = json.loads(artifact_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RoutineError(f"qualification execution artifact is not structured command evidence: {path}") from exc
        argv = artifact.get("argv") if isinstance(artifact, dict) else None
        runner = artifact.get("runner_argv") if isinstance(artifact, dict) else None
        masked_keys = artifact.get("masked_signer_keys") if isinstance(artifact, dict) else None
        cwd = artifact.get("cwd") if isinstance(artifact, dict) else None

        def has_sequence(values: list[str], expected: list[str]) -> bool:
            return any(values[index:index + len(expected)] == expected
                       for index in range(len(values) - len(expected) + 1))

        def isolated_runner_valid() -> bool:
            if (not isinstance(runner, list) or not runner
                    or not all(isinstance(part, str) and part for part in runner)
                    or Path(runner[0]).name != "bwrap" or not Path(runner[0]).is_absolute()
                    or not isinstance(cwd, str) or not Path(cwd).is_absolute()
                    or not isinstance(argv, list) or not argv
                    or not all(isinstance(part, str) and part for part in argv)
                    or not isinstance(masked_keys, list) or len(masked_keys) != 3
                    or not all(isinstance(key, str) and Path(key).is_absolute() for key in masked_keys)
                    or len(set(masked_keys)) != 3):
                return False
            prefix = [
                "--die-with-parent", "--unshare-user", "--unshare-pid", "--unshare-net",
                "--cap-drop", "ALL", "--ro-bind", "/", "/", "--proc", "/proc",
                "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/tmp",
                "--tmpfs", "/home",
            ]
            if runner[1:1 + len(prefix)] != prefix:
                return False
            if "--" not in runner:
                return False
            separator = runner.index("--")
            if runner[separator + 1:] != argv:
                return False

            tail = runner[1 + len(prefix):separator]
            masked_paths: set[str] = set()
            binds = chdirs = tool_binds = 0
            executable = artifact.get("executable")
            index = 0
            while index < len(tail):
                option = tail[index]
                if option == "--dir" and index + 1 < len(tail):
                    path = Path(tail[index + 1])
                    if path not in {Path("/run/symphony-tools"), Path("/workspace")}:
                        return False
                    index += 2
                elif option == "--tmpfs" and index + 1 < len(tail):
                    path = Path(tail[index + 1])
                    if path not in {Path("/run"), Path("/tmp"), Path("/home")}:
                        return False
                    index += 2
                elif option == "--bind" and index + 2 < len(tail):
                    if tail[index + 1:index + 3] != [cwd, "/workspace"]:
                        return False
                    binds += 1
                    index += 3
                elif option == "--chdir" and index + 1 < len(tail):
                    if tail[index + 1] != "/workspace":
                        return False
                    chdirs += 1
                    index += 2
                elif option == "--ro-bind" and index + 2 < len(tail):
                    source, destination = tail[index + 1:index + 3]
                    if source == "/dev/null" and Path(destination).is_absolute():
                        masked_paths.add(destination)
                    elif (isinstance(executable, str) and Path(executable).is_absolute()
                          and source == executable and destination == "/run/symphony-tools/command"):
                        tool_binds += 1
                    else:
                        return False
                    index += 3
                else:
                    return False
            hidden_by_home = lambda key: Path(key) == Path("/home") or Path("/home") in Path(key).parents
            return (binds == 1 and chdirs == 1 and tool_binds == 1
                    and artifact.get("argv", [None])[0] == "/run/symphony-tools/command"
                    and all(key in masked_paths or hidden_by_home(key) for key in masked_keys))

        isolated_runner = isolated_runner_valid()
        if (not isinstance(artifact, dict)
                or artifact.get("schema") != "symphony.command-execution.v1"
                or not isinstance(argv, list) or not argv
                or not all(isinstance(part, str) and part for part in argv)
                or artifact.get("command") != item["command"]
                or artifact.get("command") != shlex.join(argv)
                or not isinstance(cwd, str)
                or not Path(cwd).is_absolute()
                or not isolated_runner
                or isinstance(artifact.get("exit_code"), bool)
                or artifact.get("exit_code") != 0
                or artifact.get("candidate_tree_before") != item["tree"]
                or artifact.get("candidate_tree_after") != item["tree"]
                or not isinstance(artifact.get("started_at_unix_ns"), int)
                or isinstance(artifact.get("started_at_unix_ns"), bool)
                or not isinstance(artifact.get("finished_at_unix_ns"), int)
                or isinstance(artifact.get("finished_at_unix_ns"), bool)
                or artifact["started_at_unix_ns"] < 0
                or artifact["finished_at_unix_ns"] < artifact["started_at_unix_ns"]
                or not isinstance(artifact.get("output"), str)):
            raise RoutineError(
                f"qualification execution artifact does not record a successful isolated command on the exact candidate tree: {path}"
            )
        observed_trees.add(item["tree"])
    if observed_trees != required_trees:
        raise RoutineError("qualification execution receipts must cover both the exact source candidate and staging result trees")


def verify(repo: JJRepository, submission_path: Path, review_path: Path, staging_path: Path, *, trust_path: Path,
           repository_id: str, issue: str, source_ref: str, target_ref: str) -> dict:
    trust, trust_root = _policy(trust_path)
    submission_record, review_record, staging_record = _read(submission_path), _read(review_path), _read(staging_path)
    for record, expected, schema, path in [(submission_record, "routine-coder", "prf-dev.routine-submission.v1", submission_path),
                                           (review_record, "routine-reviewer", "prf-dev.routine-review.v1", review_path),
                                           (staging_record, "routine-stager", "prf-dev.routine-staging-receipt.v1", staging_path)]:
        if record.get("schema") != schema:
            raise RoutineError("unsupported routine record schema")
        _verify_signature(record, path, trust, expected)
    _verify_evidence(submission_record, submission_path)
    _verify_evidence(review_record, review_path)
    waiver = staging_record.get("execution_waiver")
    if waiver is None:
        _verify_execution_receipts(
            staging_record.get("execution_receipts"),
            {submission_record.get("candidate_tree", ""), staging_record.get("staging_result_tree", "")},
            staging_path.parent,
        )
    else:
        if staging_record.get("execution_receipts"):
            raise RoutineError("staging receipt cannot combine execution receipts with an execution waiver")
        _verify_execution_waiver(waiver, staging_record.get("source_commit", ""),
            staging_record.get("source_tree", ""), staging_record.get("staging_result_commit", ""),
            staging_record.get("staging_result_tree", ""), staging_path.parent)
    if any(item.get("repository_id") != repository_id for item in (submission_record, review_record, staging_record)):
        raise RoutineError("record is outside the requested repository scope")
    if any(item.get("issue") != issue for item in (submission_record, review_record, staging_record)):
        raise RoutineError("record issue does not match requested issue")
    if any(item.get("trust_policy_root") != trust_root for item in (submission_record, review_record, staging_record)):
        raise RoutineError("routine records do not bind to the independently supplied trust policy")
    if review_record.get("submission_digest") != _digest(submission_record):
        raise RoutineError("review does not bind to the exact signed submission")
    if (review_record.get("candidate_commit") != submission_record.get("candidate_commit")
            or review_record.get("candidate_tree") != submission_record.get("candidate_tree")):
        raise RoutineError("review candidate identity differs from the signed submission")
    if review_record.get("verdict") != "approved":
        raise RoutineError("independent review did not approve candidate")
    if staging_record.get("submission_digest") != _digest(submission_record) or staging_record.get("review_digest") != _digest(review_record):
        raise RoutineError("staging receipt does not bind the verified submission and review")
    if (staging_record.get("source_commit") != submission_record.get("candidate_commit")
            or staging_record.get("source_tree") != submission_record.get("candidate_tree")):
        raise RoutineError("staging source identity differs from the signed candidate")
    principals = [item["signature"]["principal"] for item in (submission_record, review_record, staging_record)]
    if len(set(principals)) != 3:
        raise RoutineError("coder, reviewer, and staging signer must be distinct")
    coder, reviewer, stager = principals
    source, target = repo.resolve(source_ref), repo.resolve(target_ref)
    if source != submission_record.get("candidate_commit") or repo.tree(source) != submission_record.get("candidate_tree"):
        raise RoutineError("current candidate commit/tree differs from signed submission")
    if target != staging_record.get("staging_result_commit"):
        raise RoutineError("requested staging ref does not match signed staging result")
    if repo.tree(target) != staging_record.get("staging_result_tree"):
        raise RoutineError("current staging result tree differs from signed receipt")
    included = repo.between(staging_record.get("staging_base_commit", ""), target)
    if staging_record.get("staging_base_commit") != submission_record.get("base_commit"):
        raise RoutineError("staging receipt base differs from the signed submission base")
    if included != staging_record.get("included_commits"):
        raise RoutineError("staging lineage differs from signed receipt")
    successor = staging_record.get("staged_successor_commit")
    if successor not in included or repo.tree(successor) != submission_record["candidate_tree"]:
        raise RoutineError("staging result does not contain a same-tree successor for the reviewed candidate")
    source_commits = repo.between(submission_record.get("base_commit", ""), source)
    if source_commits != submission_record.get("included_commits"):
        raise RoutineError("candidate lineage differs from signed submission")
    return {"schema": "prf-dev.routine-verification.v1", "status": "verified",
            "repository_id": repository_id, "issue": issue, "candidate_commit": source,
            "candidate_tree": repo.tree(source), "staging_commit": target,
            "staged_successor_commit": successor, "coder": coder, "reviewer": reviewer, "stager": stager,
            "claim_boundary": "verifies credential signatures and current candidate inclusion; does not prove process identity or signer isolation"}
