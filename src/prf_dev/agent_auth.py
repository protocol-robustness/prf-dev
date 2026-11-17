from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import uuid
from typing import Any

from prf_dev.integration import JJRepository


class AgentAuthError(Exception):
    pass


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise AgentAuthError(f"expected regular non-symlink file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentAuthError(f"cannot read JSON record {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise AgentAuthError(f"expected JSON object: {path}")
    return value


def _policy(path: Path) -> tuple[dict, str]:
    value = _read_json(path)
    if (set(value) != {"schema", "policy_id", "agents"}
            or value.get("schema") != "prf-dev.interactive-agent-policy.v1"
            or not isinstance(value.get("policy_id"), str) or not value["policy_id"].strip()
            or not isinstance(value.get("agents"), dict) or not value["agents"]):
        raise AgentAuthError("unsupported interactive agent policy")
    for agent, entry in value["agents"].items():
        if (not isinstance(agent, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+", agent)
                or not isinstance(entry, dict) or set(entry) != {"recipient", "repositories", "roles", "status"}
                or not isinstance(entry.get("recipient"), str)
                or not re.fullmatch(r"age1[0-9a-z]{50,}", entry["recipient"])
                or not isinstance(entry.get("repositories"), list) or not entry["repositories"]
                or any(not isinstance(repo, str) or not repo for repo in entry["repositories"])
                or not isinstance(entry.get("roles"), list) or not entry["roles"]
                or any(not isinstance(role, str) or role not in {"interactive-agent", "integration-promoter"} for role in entry["roles"])
                or len(entry["roles"]) != len(set(entry["roles"]))
                or entry.get("status") not in {"active", "revoked", "retired"}):
            raise AgentAuthError(f"malformed interactive agent policy entry: {agent}")
    recipients = [entry["recipient"] for entry in value["agents"].values()]
    if len(recipients) != len(set(recipients)):
        raise AgentAuthError("interactive agent recipients must be unique")
    return value, "sha256:" + _sha(_canonical(value))


def _timestamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise AgentAuthError("malformed challenge timestamp") from exc
    if parsed.tzinfo is None:
        raise AgentAuthError("challenge timestamp must include a timezone")
    return parsed.astimezone(dt.timezone.utc)


def _write_new(path: Path, data: bytes) -> None:
    path = path.expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise AgentAuthError(f"refusing to overwrite existing file: {path}") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise AgentAuthError(f"cannot write {path}: {exc}") from exc


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise AgentAuthError(f"challenge state directory must be owned by the current user and mode 700: {path}")


def issue_challenge(repo: JJRepository, *, repository_id: str, workspace_id: str,
                    trust_path: Path, challenge_file: Path, state_file: Path,
                    ref: str = "@", ttl_seconds: int = 90,
                    role: str = "interactive-agent", target_ref: str | None = None) -> dict:
    """Encrypt a fresh scoped challenge to one agent and retain a private verifier state."""
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", workspace_id):
        raise AgentAuthError("workspace id must be a simple registered identifier")
    if not isinstance(ttl_seconds, int) or not 10 <= ttl_seconds <= 300:
        raise AgentAuthError("challenge lifetime must be between 10 and 300 seconds")
    policy, policy_root = _policy(trust_path)
    agent = policy["agents"].get(workspace_id)
    if not agent or agent["status"] != "active":
        raise AgentAuthError(f"agent is not active in the trust policy: {workspace_id}")
    if repository_id not in agent["repositories"]:
        raise AgentAuthError(f"agent is outside trusted repository scope: {workspace_id}")
    if role not in agent["roles"]:
        raise AgentAuthError(f"agent is not authorized for role {role}: {workspace_id}")
    if role == "integration-promoter" and not target_ref:
        raise AgentAuthError("integration-promoter challenge requires an explicit target ref")
    state_path = state_file.expanduser().absolute()
    resolved_state_parent = state_path.parent.resolve()
    if repo.root == resolved_state_parent or repo.root in resolved_state_parent.parents:
        raise AgentAuthError("plaintext challenge state must be stored outside the JJ workspace")
    state_path = resolved_state_parent / state_path.name
    _private_directory(resolved_state_parent)
    if state_path.exists() or state_path.is_symlink():
        raise AgentAuthError(f"refusing to overwrite existing challenge state: {state_path}")
    encrypted_path = challenge_file.expanduser().absolute()
    encrypted_path = encrypted_path.parent.resolve() / encrypted_path.name
    if encrypted_path.exists() or encrypted_path.is_symlink():
        raise AgentAuthError(f"refusing to overwrite existing encrypted challenge: {encrypted_path}")

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    expires = now + dt.timedelta(seconds=ttl_seconds)
    commit = repo.resolve(ref)
    target_commit = repo.resolve(target_ref) if target_ref else None
    challenge_id = str(uuid.uuid4())
    payload = {"schema": "prf-dev.interactive-agent-challenge.v1",
               "challenge_id": challenge_id, "workspace_id": workspace_id,
               "role": role,
               "repository_id": repository_id, "source_ref": ref,
               "target_ref": target_ref, "target_commit": target_commit,
               "commit": commit, "tree": repo.tree(commit),
               "nonce": secrets.token_urlsafe(32), "issued_at": _timestamp(now),
               "expires_at": _timestamp(expires), "trust_policy_root": policy_root}
    age = shutil.which("age")
    if not age:
        raise AgentAuthError("age executable is required to issue interactive agent challenges")
    try:
        encrypted = subprocess.run([age, "-r", agent["recipient"]], cwd=repo.root,
                                   input=_canonical(payload), capture_output=True,
                                   timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentAuthError(f"could not encrypt agent challenge: {exc}") from exc
    if encrypted.returncode:
        detail = encrypted.stderr.decode(errors="replace").strip()
        raise AgentAuthError(f"age challenge encryption failed: {detail}")

    state = {"schema": "prf-dev.interactive-agent-challenge-state.v1",
             "status": "pending", "policy_root": policy_root, "payload": payload}
    _write_new(state_path, _canonical(state))
    try:
        _write_new(encrypted_path, encrypted.stdout)
    except Exception:
        state_path.unlink(missing_ok=True)
        raise
    return {"schema": "prf-dev.interactive-agent-challenge-receipt.v1",
            "status": "issued", "challenge_id": challenge_id,
            "workspace_id": workspace_id, "role": role, "repository_id": repository_id,
            "source_ref": ref, "commit": commit, "tree": payload["tree"],
            "target_ref": target_ref, "target_commit": target_commit,
            "expires_at": payload["expires_at"], "challenge_file": str(encrypted_path),
            "state_file": str(state_path), "claim_boundary": "encrypted challenge issued to the registered age recipient; no agent response has yet been verified"}


def verify_response(repo: JJRepository, *, repository_id: str, workspace_id: str,
                    trust_path: Path, state_file: Path, response_file: Path,
                    ref: str = "@", role: str = "interactive-agent",
                    target_ref: str | None = None) -> dict:
    """Verify a decrypted one-use challenge response and consume its verifier state."""
    policy, policy_root = _policy(trust_path)
    state_path = state_file.expanduser().absolute()
    response_path = response_file.expanduser()
    if response_path.is_symlink() or not response_path.is_file():
        raise AgentAuthError("agent response must be a regular non-symlink file")
    lock_path = state_path.with_name(state_path.name + ".lock")
    _private_directory(lock_path.parent.resolve())
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state = _read_json(state_path)
        if (set(state) != {"schema", "status", "policy_root", "payload"}
                or state.get("schema") != "prf-dev.interactive-agent-challenge-state.v1"
                or state.get("status") != "pending" or not isinstance(state.get("payload"), dict)):
            raise AgentAuthError("challenge is malformed, expired, or already consumed")
        payload = state["payload"]
        if payload.get("schema") != "prf-dev.interactive-agent-challenge.v1":
            raise AgentAuthError("unsupported challenge schema")
        if not isinstance(payload.get("challenge_id"), str) or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                payload["challenge_id"]):
            raise AgentAuthError("malformed challenge id")
        if (payload.get("workspace_id") != workspace_id or payload.get("role") != role
                or workspace_id not in policy["agents"]
                or payload.get("repository_id") != repository_id
                or payload.get("source_ref") != ref
                or payload.get("target_ref") != target_ref):
            raise AgentAuthError("challenge workspace or repository scope mismatch")
        agent = policy["agents"][workspace_id]
        if (agent.get("status") != "active" or repository_id not in agent.get("repositories", [])
                or role not in agent.get("roles", [])):
            raise AgentAuthError("agent is no longer authorized for this repository")
        if state.get("policy_root") != policy_root or payload.get("trust_policy_root") != policy_root:
            raise AgentAuthError("challenge trust policy differs from current policy")
        issued_at = _parse_timestamp(payload.get("issued_at", ""))
        expires_at = _parse_timestamp(payload.get("expires_at", ""))
        now = dt.datetime.now(dt.timezone.utc)
        if issued_at > now + dt.timedelta(seconds=5) or expires_at <= issued_at or expires_at - issued_at > dt.timedelta(minutes=5):
            raise AgentAuthError("challenge lifetime or issued time is invalid")
        if expires_at <= now:
            raise AgentAuthError("agent challenge has expired")
        current_commit = repo.resolve(ref)
        if current_commit != payload.get("commit") or repo.tree(current_commit) != payload.get("tree"):
            raise AgentAuthError("current workspace commit/tree differs from the challenged state")
        target_commit = None
        if target_ref:
            target_commit = repo.resolve(target_ref)
            if target_commit != payload.get("target_commit"):
                raise AgentAuthError("current promotion target differs from the challenged state")
        elif payload.get("target_commit") is not None:
            raise AgentAuthError("challenge contains an unexpected target ref")
        try:
            if response_path.stat().st_size > 16_384:
                raise AgentAuthError("agent response exceeds the size limit")
            response = response_path.read_bytes()
        except OSError as exc:
            raise AgentAuthError(f"cannot read agent response: {exc}") from exc
        if response != _canonical(payload):
            raise AgentAuthError("agent response does not match the issued challenge")

        state["status"] = "consumed"
        state["consumed_at"] = _timestamp(dt.datetime.now(dt.timezone.utc))
        fd, raw_temp = tempfile.mkstemp(prefix=state_path.name + ".", dir=state_path.parent)
        temp_path = Path(raw_temp)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(_canonical(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, state_path)
            directory_fd = os.open(state_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            temp_path.unlink(missing_ok=True)
            raise AgentAuthError(f"could not consume challenge state: {exc}") from exc
        return {"schema": "prf-dev.interactive-agent-authentication.v1",
                "status": "authenticated", "principal": workspace_id, "role": role,
                "repository_id": repository_id, "workspace_id": workspace_id,
                "commit": payload["commit"], "tree": payload["tree"],
                "source_ref": ref, "target_ref": target_ref, "target_commit": target_commit,
                "challenge_id": payload["challenge_id"], "trust_policy_root": policy_root,
                "consumed_at": state["consumed_at"],
                "claim_boundary": "the registered age identity decrypted a fresh scoped challenge; this does not identify a model or process and is not a signed durable attestation"}
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
