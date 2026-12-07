from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re

from prf_dev.integration import IntegrationError, JJRepository, audit_workspaces as integration_audit_workspaces, check_staging_stability as integration_check_staging_stability, staging_stability_snapshot as integration_staging_stability_snapshot, preflight as integration_preflight, promote as integration_promote, verify as integration_verify, trigger as integration_trigger, sync_main as integration_sync_main, developer_merge as integration_developer_merge
from prf_dev.routine import RoutineError, submission as routine_submission, review as routine_review, staging as routine_staging, verify as routine_verify
from prf_dev.agent_auth import AgentAuthError, issue_challenge as issue_agent_challenge, verify_response as verify_agent_response
from prf_dev.candidates import (CandidateRegistryError, register as register_candidate, list_candidates,
                                dependency_closed_selection, integration_cycle_plan, verify_candidate_objects,
                                register_lane_admission, list_admissions,
                                capture as capture_candidate)
from prf_dev.dispositions import DispositionError, latest_dispositions, list_dispositions, record_disposition
import shutil
import subprocess
import sys
import tempfile
import tomllib


ROOT = Path(__file__).resolve().parents[2]
_DATA_CANDIDATES = (ROOT, Path(sys.prefix) / "share" / "prf-dev")
DATA_ROOT = next((candidate for candidate in _DATA_CANDIDATES if (candidate / "schemas").is_dir()), ROOT)
SCHEMA_DIR = DATA_ROOT / "schemas"
PROFILE_DIR = DATA_ROOT / "profiles"
POLICY_DIR = DATA_ROOT / "policies"
EXAMPLE_DIR = DATA_ROOT / "examples"
SCHEMA = "workspace-snapshot.v1"
HASH_INTENT = ":evidence-record"
IMAGE_RE = re.compile(r"^[^@\s]+@sha256:[a-f0-9]{64}$")


def _atomic_write_json(path: Path, value: dict, *, create_only: bool = False) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create_only:
            os.link(temp_name, path)
            os.unlink(temp_name)
        else:
            os.replace(temp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


class PrfDevError(Exception):
    pass


def config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "prf-dev" / "local.toml"


def state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "prf-dev"


def cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "prf-dev"


def load_config(required: bool = True) -> dict:
    path = config_path()
    if not path.exists():
        if required:
            raise PrfDevError(f"local config is missing; run `prf-dev init` first ({path})")
        return {}
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PrfDevError(f"cannot read local config {path}: {exc}") from exc


def run(argv: list[str], *, cwd: Path | None = None, timeout: int = 30, input_text: str | None = None) -> str:
    try:
        result = subprocess.run(argv, cwd=cwd, input=input_text, text=True, capture_output=True,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PrfDevError(f"could not run {argv[0]}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise PrfDevError(f"{argv[0]} failed: {detail}")
    return result.stdout.strip()


def canonical_hash(value: object, config: dict) -> str:
    """Delegate canonical hashing to PRF's registered evidence-record intent."""
    framework = config.get("repositories", {}).get("protocol-robustness-framework")
    if not framework:
        raise PrfDevError("local config must set repositories.protocol-robustness-framework for PRF canonical hashing")
    framework = Path(framework).expanduser().resolve()
    if not (framework / "deps.edn").is_file() or not (framework / "src/resolver_sim/hash/canonical.clj").is_file():
        raise PrfDevError(f"configured PRF framework checkout is incomplete: {framework}")
    expression = (
        "(require '[clojure.data.json :as json] '[resolver-sim.hash.canonical :as hc]) "
        "(let [v (json/read-str (slurp *in*) :key-fn keyword)] "
        "(println (hc/hash-with-intent {:hash/intent :evidence-record} v)))"
    )
    result = run(["clojure", "-M", "-e", expression], cwd=framework, timeout=180,
                 input_text=json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    if not re.fullmatch(r"[0-9a-f]{64}", result):
        raise PrfDevError("PRF canonical hasher returned a malformed digest")
    return f"sha256:{result}"


def _profile(name: str) -> dict:
    path = PROFILE_DIR / f"{name}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError(f"invalid profile {path}: {exc}") from exc


def _profile_chain(name: str) -> list[dict]:
    chain = []
    seen = set()
    while name:
        if name in seen:
            raise PrfDevError(f"profile inheritance cycle at {name}")
        seen.add(name)
        profile = _profile(name)
        chain.append(profile)
        name = profile.get("extends")
    return chain


def cmd_doctor(args: argparse.Namespace) -> int:
    chain = _profile_chain(args.profile)
    profile = chain[0]
    checks = []
    tools = {}
    contracts = {}
    optional_contracts = {}
    for item in chain:
        tools.update({tool["executable"]: tool["required"] for tool in item["tools"]})
        contracts.update(item.get("repository_contracts", {}))
        optional_contracts.update(item.get("optional_repository_contracts", {}))
    for executable, required in sorted(tools.items()):
        found = shutil.which(executable)
        checks.append({"tool": executable, "required": required,
                       "found": bool(found), "path": found or None})
    config = load_config(required=False)
    for repo_id, contract in contracts.items():
        repo = config.get("repositories", {}).get(repo_id)
        root = Path(repo).expanduser() if repo else None
        present = bool(root and root.is_dir())
        checks.append({"repository": repo_id, "required": bool(contract), "lock_inputs": contract, "found": present,
                       "path": str(root) if present else None})
    for repo_id, contract in optional_contracts.items():
        repo = config.get("repositories", {}).get(repo_id)
        root = Path(repo).expanduser() if repo else None
        present = bool(root and root.is_dir())
        checks.append({"repository": repo_id, "required": False, "lock_inputs": contract,
                       "found": present, "path": str(root) if present else None})
    failures = [c for c in checks if c.get("required") and not c.get("found")]
    report = {"profile": args.profile, "suitable": not failures, "checks": checks,
              "claim_boundary": "environment suitability only; this does not authenticate future executions"}
    print(json.dumps(report, indent=2 if args.json else None, sort_keys=True))
    return 1 if failures else 0


def cmd_init(args: argparse.Namespace) -> int:
    target = config_path()
    if target.exists():
        raise PrfDevError(f"refusing to overwrite existing local config: {target}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    cache_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace = str(Path(args.workspace_root).expanduser().resolve()) if args.workspace_root else str((Path.home() / "src").resolve())
    content = f'''# Local paths only. Verification and integration policy is versioned in prf-dev.
workspace_root = {json.dumps(workspace)}
trust_policy = ""
development_mode = "developer"

[repositories]
# Add absolute checkout paths as needed, for example:
# protocol-robustness-framework = "{workspace}/protocol-robustness-framework"
# protocol-deployments = "{workspace}/protocol-deployments"
# symphony = "{workspace}/symphony"
'''
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    print(target)
    return 0


def _development_mode_policy() -> dict:
    try:
        value = json.loads((POLICY_DIR / "development-mode-policy.v1.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("development mode policy is unavailable or invalid") from exc
    if value.get("schema") != "prf-dev.development-mode-policy.v1":
        raise PrfDevError("unsupported development mode policy")
    return value


def cmd_mode(args: argparse.Namespace) -> int:
    policy = _development_mode_policy()
    config = load_config(required=False)
    current = config.get("development_mode", policy["default_mode"])
    if current not in policy["modes"]:
        raise PrfDevError(f"unknown configured development mode: {current}")
    if args.mode_command == "set":
        path = config_path()
        if not path.is_file():
            raise PrfDevError("local config is missing; run `prf-dev init` first")
        content = path.read_text(encoding="utf-8")
        setting = f"development_mode = {json.dumps(args.mode)}"
        if re.search(r"(?m)^development_mode\s*=.*$", content):
            content = re.sub(r"(?m)^development_mode\s*=.*$", setting, content, count=1)
        else:
            content = content.rstrip() + "\n" + setting + "\n"
        path.write_text(content, encoding="utf-8")
        current = args.mode
    print(json.dumps({"schema": policy["schema"], "policy_id": policy["policy_id"],
                      "mode": current, "settings": policy["modes"][current],
                      "claim_boundary": policy["claim_boundary"]}, indent=2, sort_keys=True))
    return 0


def cmd_developer_merge(args: argparse.Namespace) -> int:
    config = load_config(required=False)
    selected_mode = config.get("development_mode", "developer")
    if selected_mode != "developer":
        raise PrfDevError("`prf-dev merge` is available only in developer mode; select it with `prf-dev mode set developer`")
    repo = JJRepository(args.repo)
    repo_key = hashlib.sha256(str(repo.root).encode()).hexdigest()[:16]
    record_dir = state_root() / "developer-merges" / repo_key
    dev_workspace = (Path(args.workspace).expanduser() if args.workspace
                     else Path("/home/user/Code/.workspaces/integration-dev"))
    result = integration_developer_merge(repo, args.source_ref, record_dir,
        skip_qualification=args.skip_qualification, developer_override=args.developer_override,
        reason=args.reason, workspace_path=dev_workspace)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("status") != "conflicted" else 2


def _git(repo: Path, *args: str) -> str:
    return run(["git", "-C", str(repo), *args], timeout=30)


def _git_bytes(repo: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                                timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PrfDevError(f"could not run git {args[0]}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip() or f"exit {result.returncode}"
        raise PrfDevError(f"git {args[0]} failed: {detail}")
    return result.stdout


def _working_tree_evidence(repo: Path, config: dict) -> dict:
    """Digest tracked/index diffs and enumerate every non-ignored untracked file."""
    status = _git_bytes(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    tracked_patch = _git_bytes(repo, "diff", "--binary", "HEAD")
    index_patch = _git_bytes(repo, "diff", "--cached", "--binary")
    paths = _git_bytes(repo, "ls-files", "--others", "--exclude-standard", "-z")
    entries = []
    for raw_path in filter(None, paths.split(b"\0")):
        rel = os.fsdecode(raw_path)
        lexical = repo / rel
        resolved = lexical.resolve(strict=True)
        if repo.resolve() not in resolved.parents:
            raise PrfDevError(f"untracked path escapes repository: {rel}")
        metadata = lexical.lstat()
        if lexical.is_symlink():
            target = os.fsencode(os.readlink(lexical))
            entry = {"path": rel, "kind": "symlink", "mode": metadata.st_mode & 0o777,
                     "target_sha256": hashlib.sha256(target).hexdigest()}
        elif lexical.is_file():
            entry = {"path": rel, "kind": "file", "mode": metadata.st_mode & 0o777,
                     "sha256": hashlib.sha256(lexical.read_bytes()).hexdigest()}
        else:
            raise PrfDevError(f"unsupported untracked filesystem object: {rel}")
        entries.append(entry)
    manifest = {"status_sha256": hashlib.sha256(status).hexdigest(),
                "tracked_patch_sha256": hashlib.sha256(tracked_patch).hexdigest(),
                "index_patch_sha256": hashlib.sha256(index_patch).hexdigest(),
                "untracked_files": entries}
    manifest["manifest_root"] = canonical_hash(manifest, config)
    return manifest


def cmd_snapshot(args: argparse.Namespace) -> int:
    config = load_config()
    repositories = config.get("repositories", {})
    catalog_path = DATA_ROOT / "repos.yaml"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    profile_chain = _profile_chain(args.profile)
    profile = profile_chain[0]
    profile_contracts = {}
    for profile_part in profile_chain:
        profile_contracts.update(profile_part.get("repository_contracts", {}))
        profile_contracts.update(profile_part.get("optional_repository_contracts", {}))
    if not repositories:
        raise PrfDevError(f"no repository checkouts configured in {config_path()}")
    records = []
    for repo_id, location in sorted(repositories.items()):
        path = Path(location).expanduser().resolve()
        if not path.is_dir():
            if args.strict:
                raise PrfDevError(f"configured checkout is missing: {repo_id} ({path})")
            records.append({"repository_id": repo_id, "available": False})
            continue
        revision = _git(path, "rev-parse", "HEAD")
        tree = _git(path, "rev-parse", "HEAD^{tree}")
        worktree_evidence = _working_tree_evidence(path, config)
        dirty = bool(_git_bytes(path, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
        if args.strict and dirty:
            raise PrfDevError(f"strict snapshot rejects dirty checkout: {repo_id}")
        record = {"repository_id": repo_id, "available": True, "git_commit": revision,
                  "git_tree": tree, "working_tree_clean": not dirty,
                  "working_tree_evidence": worktree_evidence}
        if repo_id not in catalog["repositories"]:
            raise PrfDevError(f"configured repository is absent from the public catalog: {repo_id}")
        record["identity"] = catalog["repositories"][repo_id]
        for rel in profile_contracts.get(repo_id, []):
            lexical_source = path / rel
            source = lexical_source.resolve()
            if path not in source.parents or lexical_source.is_symlink() or not source.is_file():
                if args.strict:
                    raise PrfDevError(f"component lock input missing or unsafe: {repo_id}/{rel}")
                record.setdefault("component_lock_inputs", {})[rel] = None
            else:
                record.setdefault("component_lock_inputs", {})[rel] = hashlib.sha256(source.read_bytes()).hexdigest()
        if (path / ".jj").exists() and shutil.which("jj"):
            try:
                record["jj_change_id"] = run(["jj", "--ignore-working-copy", "--no-pager", "-R", str(path),
                                                "log", "--no-graph", "-r", "@", "-T", "change_id"], timeout=30)
                record["jj_commit_id"] = run(["jj", "--ignore-working-copy", "--no-pager", "-R", str(path),
                                                "log", "--no-graph", "-r", "@", "-T", "commit_id"], timeout=30)
                record["jj_operation_id"] = run(["jj", "--ignore-working-copy", "--no-pager", "-R", str(path),
                                                   "op", "log", "--limit", "1", "-T", "id"], timeout=30)
            except PrfDevError as exc:
                record["jj_observation"] = f"unavailable: {exc}"
        records.append(record)
    profile = _profile(args.profile)
    policy_hashes = {}
    for file in sorted(POLICY_DIR.glob("*.json")):
        data = json.loads(file.read_text(encoding="utf-8"))
        policy_hashes[file.name] = canonical_hash(data, config)
    snapshot = {
        "schema": SCHEMA,
        "created_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "profile": {"id": args.profile, "sha256": hashlib.sha256((PROFILE_DIR / f"{args.profile}.json").read_bytes()).hexdigest()},
        "toolchain_catalog_sha256": hashlib.sha256((PROFILE_DIR / "toolchains.lock").read_bytes()).hexdigest(),
        "repository_catalog_sha256": hashlib.sha256(catalog_path.read_bytes()).hexdigest(),
        "repositories": records,
        "toolchain_sources": profile_contracts,
        "policy_roots": policy_hashes,
        "trust_policy_root": canonical_hash(_load_json(Path(config["trust_policy"]).expanduser()), config) if config.get("trust_policy") else None,
        "procedure": {"id": "prf-dev.snapshot", "version": "0.1.0", "strict": bool(args.strict)},
        "claim_boundary": "declared input identity only; this root does not attest to execution or trustworthiness",
    }
    snapshot["snapshot_root"] = canonical_hash(snapshot, config)
    output = Path(args.output).expanduser() if args.output else state_root() / "snapshots" / f"{snapshot['snapshot_root'].split(':')[1][:16]}.json"
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    print(output)
    return 0


def _safe_file_tree(root: Path) -> tuple[str, list[dict]]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise PrfDevError(f"reproduction outputs may not contain symlinks: {path}")
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            files.append({"path": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"sha256:{digest}", files


def cmd_reproduce(args: argparse.Namespace) -> int:
    if not args.isolated:
        raise PrfDevError("reproduction requires explicit --isolated")
    recipe_path = EXAMPLE_DIR / args.case / "reproduction.json"
    try:
        recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError(f"cannot load reproduction recipe: {exc}") from exc
    image = recipe.get("image", "")
    if not IMAGE_RE.fullmatch(image):
        raise PrfDevError("recipe image must be pinned by sha256 digest")
    runtime = shutil.which("docker") or shutil.which("podman")
    if not runtime:
        raise PrfDevError("isolated reproduction requires Docker or Podman")
    source = recipe_path.parent.resolve()
    command = recipe.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(v, str) for v in command):
        raise PrfDevError("recipe command must be a non-empty argv array")
    with tempfile.TemporaryDirectory(prefix="prf-dev-reproduce-") as temp:
        output = Path(temp) / "output"
        output.mkdir(mode=0o700)
        args_run = [runtime, "run", "--rm", "--network=none", "--read-only", "--user",
                    f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL",
                    "--security-opt=no-new-privileges", "--pids-limit=96", "--memory=512m", "--cpus=1",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "--mount",
                    f"type=bind,src={source},dst=/input,readonly", "--mount",
                    f"type=bind,src={output},dst=/output", "--workdir=/input", image, *command]
        run(args_run, timeout=int(recipe.get("timeout_seconds", 120)))
        root, files = _safe_file_tree(output)
        expected = recipe.get("expected_output_root")
        status = "verified" if root == expected else "failed"
        result = {"schema": "reproduction-result.v1", "case": args.case, "status": status,
                  "image": image, "output_root": root, "expected_output_root": expected,
                  "files": files, "claim_boundary": "execution repeated in an isolated, network-disabled container"}
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if status == "verified" else 1


def _verify_ssh_signature(*, digest: str, principal: str, signature: Path, namespace: str,
                          public_key: str, tempdir: Path) -> None:
    if signature.is_symlink() or not signature.is_file():
        raise PrfDevError(f"signature missing or unsafe: {signature.name}")
    allowed = tempdir / "allowed_signers"
    allowed.write_text(f"{principal} {public_key}\n", encoding="utf-8")
    allowed.chmod(0o600)
    run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", principal,
         "-n", namespace, "-s", str(signature)], cwd=signature.parent,
        timeout=30, input_text=digest)


def cmd_repair_sign(args: argparse.Namespace) -> int:
    """Sign a repair record digest with an explicit OpenSSH Ed25519 key.

    This creates a credential signature only. Trust, role, scope, expiry, and
    separation are enforced later by the offline verifier against external
    trust material.
    """
    key_path = _assert_private_key_custody(Path(args.key))
    input_path = Path(args.record).expanduser()
    record = _load_json(input_path)
    output = Path(args.output).expanduser()
    if output.is_symlink() or output.exists():
        raise PrfDevError(f"refusing to overwrite repair record: {output}")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    signature_path = output.with_name(output.name + ".sig")
    if signature_path.is_symlink() or signature_path.exists():
        raise PrfDevError(f"refusing to overwrite repair signature: {signature_path}")

    role_by_kind = {"authorization": "repair-authorizer",
                    "execution": "repair-executor",
                    "review": "independent-reviewer",
                    "publication-authorization": "publication-authorizer"}
    if args.kind == "governance-approval":
        if "signature" in record or not record.get("authority_claim"):
            raise PrfDevError("governance approval requires an unsigned authority-bearing authorization")
        _check_schema({**record, "signature": {"principal": "pending", "namespace": "pending",
            "payload_digest": "sha256:" + "0" * 64, "file": "pending.sig",
            "signed_at": "2000-01-01T00:00:00Z"}}, "authorization.v1.json")
        if len(record.get("governance_signatures", [])) >= 3:
            raise PrfDevError("authorization already has the required three governance signatures")
        payload = _governance_payload(record)
        role = "governance-member"
    else:
        role = role_by_kind[args.kind]
        if "signature" in record:
            raise PrfDevError("record is already signed")
        schema_by_kind = {"authorization": "authorization.v1.json",
                          "execution": "execution.v1.json", "review": "review.v1.json",
                          "publication-authorization": "publication-authorization.v1.json"}
        placeholder = {"principal": args.signer, "namespace": role,
                       "payload_digest": "sha256:" + "0" * 64,
                       "file": signature_path.name,
                       "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
        _check_schema({**record, "signature": placeholder}, schema_by_kind[args.kind])
        if args.kind in {"authorization", "publication-authorization"}:
            expiry = dt.datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00"))
            if expiry <= dt.datetime.now(dt.timezone.utc):
                raise PrfDevError("cannot sign an expired authorization")
            if (args.kind == "authorization" and record.get("authority_claim")
                    and len(record.get("governance_signatures", [])) < 3):
                raise PrfDevError("authority-bearing authorization needs three governance signatures before authorizer signing")
        payload = record

    config = load_config()
    digest = canonical_hash(payload, config)
    signed_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with tempfile.TemporaryDirectory(prefix="prf-dev-repair-sign-") as raw:
        temp = Path(raw)
        message = temp / "payload"
        message.write_text(digest, encoding="utf-8")
        run(["ssh-keygen", "-Y", "sign", "-f", str(key_path),
             "-n", role, str(message)], cwd=temp, timeout=60)
        signature_bytes = message.with_name("payload.sig").read_bytes()
    signature_fd = os.open(signature_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(signature_fd, "wb") as stream:
        stream.write(signature_bytes)
        stream.flush()
        os.fsync(stream.fileno())
    signature = {"principal": args.signer, "namespace": role, "payload_digest": digest,
                 "file": signature_path.name, "signed_at": signed_at}
    if args.kind == "governance-approval":
        result = {**record, "governance_signatures": [*record.get("governance_signatures", []), signature]}
    else:
        result = {**record, "signature": signature}
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(output, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({"record": str(output), "signature": str(signature_path),
                      "principal": args.signer, "namespace": role,
                      "payload_digest": digest}, sort_keys=True))
    return 0


def _load_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise PrfDevError(f"expected regular, non-symlink file: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PrfDevError(f"expected JSON object in {path}")
    return value


def _record_digest(record: dict, config: dict) -> str:
    unsigned = {key: value for key, value in record.items() if key != "signature"}
    return canonical_hash(unsigned, config)


def _assert_private_key_custody(key_path: Path, *, repository: Path | None = None) -> Path:
    """Require repair signing keys outside Git stores and configured agent workspaces."""
    lexical = key_path.expanduser()
    if lexical.is_symlink() or not lexical.is_file():
        raise PrfDevError("repair signing key must be an existing regular non-symlink file")
    key = lexical.resolve(strict=True)
    if key.stat().st_mode & 0o077:
        raise PrfDevError("repair signing key permissions must exclude group and other access")
    roots = []
    for variable in ("SYMPHONY_WORKSPACES_ROOT", "SYMPHONY_WORKSPACE_ROOT",
                     "SYMPHONY_CURRENT_WORKSPACE"):
        value = os.environ.get(variable)
        if value:
            root = Path(value).expanduser().resolve()
            if root.exists():
                roots.append(root)
    if repository is not None:
        roots.append(repository.expanduser().resolve())
    for root in roots:
        if key == root or root in key.parents:
            raise PrfDevError(f"repair signing key must be outside Git checkouts and agent workspaces: {root}")

    env = {name: value for name, value in os.environ.items()
           if name in {"HOME", "PATH", "LANG", "LC_ALL", "GIT_TERMINAL_PROMPT"}}
    try:
        worktree = subprocess.run(["git", "-C", str(key.parent), "rev-parse", "--show-toplevel"],
                                  text=True, capture_output=True, timeout=10, check=False, env=env)
        if worktree.returncode == 0:
            repo_root = Path(worktree.stdout.strip()).resolve()
            if key == repo_root or repo_root in key.parents:
                raise PrfDevError(f"repair signing key must be stored outside Git checkouts: {repo_root}")
            return key
        git_dir = subprocess.run(["git", "-C", str(key.parent), "rev-parse", "--absolute-git-dir"],
                                 text=True, capture_output=True, timeout=10, check=False, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PrfDevError(f"cannot confirm repair signing key is outside Git: {exc}") from exc
    if git_dir.returncode == 0:
        git_root = Path(git_dir.stdout.strip()).resolve()
        if key == git_root or git_root in key.parents:
            raise PrfDevError(f"repair signing key must be stored outside Git object stores: {git_root}")
    elif "not a git repository" not in (worktree.stderr + git_dir.stderr).lower():
        raise PrfDevError("cannot confirm repair signing key is outside Git")
    return key


def _governance_payload(authorization: dict) -> dict:
    """Return the authorization body each governance member approves.

    Governance signatures must bind the actual authority-bearing decision,
    while avoiding a circular dependency on the signatures themselves.
    """
    return {key: value for key, value in authorization.items()
            if key not in {"signature", "governance_signatures"}}


def _validate_execution_claims(authorization: dict, execution: dict) -> None:
    """Check report structure that can be compared with prior authorization."""
    for field in ("source_ref", "target_ref", "source_revision", "target_revision"):
        if execution.get(field) != authorization.get(field):
            raise PrfDevError(f"execution {field} differs from authorization")
    if execution.get("operations") != authorization.get("operations"):
        raise PrfDevError("execution operations exceed or differ from authorization")
    executed_at = dt.datetime.fromisoformat(execution["executed_at"].replace("Z", "+00:00"))
    authorization_expiry = dt.datetime.fromisoformat(authorization["expires_at"].replace("Z", "+00:00"))
    authorization_signed_at = dt.datetime.fromisoformat(
        authorization["signature"]["signed_at"].replace("Z", "+00:00"))
    if executed_at > authorization_expiry or executed_at < authorization_signed_at:
        raise PrfDevError("execution timestamp is outside the signed authorization window")

    def ref_map(field: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for item in execution[field]:
            ref, revision = item["ref"], item["revision"]
            if ref in result:
                raise PrfDevError(f"execution {field} contains duplicate ref: {ref}")
            result[ref] = revision
        return result

    before = ref_map("before_refs")
    after = ref_map("after_refs")
    if before.get(authorization["source_ref"]) != authorization["source_revision"]:
        raise PrfDevError("execution before_refs does not bind the authorized source ref and revision")
    if after.get(authorization["target_ref"]) != authorization["target_revision"]:
        raise PrfDevError("execution after_refs does not bind the authorized target ref and revision")
    for ref in (before.keys() | after.keys()) - {authorization["target_ref"]}:
        if before.get(ref) != after.get(ref):
            raise PrfDevError(f"execution changed ref outside the authorized target ref: {ref}")

    if not execution.get("operation_ids") or any(not item for item in execution["operation_ids"]):
        raise PrfDevError("execution must record nonempty JJ operation IDs")
    if len(set(execution["operation_ids"])) != len(execution["operation_ids"]):
        raise PrfDevError("execution contains duplicate JJ operation IDs")
    if any(command["exit_code"] != 0 for command in execution["commands"]):
        raise PrfDevError("execution report contains a failed command")
    if execution.get("conflicts"):
        raise PrfDevError("execution report contains unresolved conflicts")
    if any(item["status"] != "passed" for item in execution["verification_results"]):
        raise PrfDevError("execution report contains a failed or unknown verification result")
    metadata_only = any(item.startswith("rewrite_local_git_history_metadata")
                        for item in authorization["operations"])
    if metadata_only:
        if execution["before_tree"] != execution["after_tree"]:
            raise PrfDevError("metadata-only history repair changed the source tree")
        if any(item["source_tree"] != item["target_tree"]
               for item in execution["source_mapping"]):
            raise PrfDevError("metadata-only history repair changed a mapped commit tree")


def _emit_verification_result(value: dict, output: str | None, *, evidence_dir: Path | None = None) -> int:
    serialized = json.dumps(value, indent=2, sort_keys=True) + "\n"
    if output:
        lexical = Path(output).expanduser()
        if lexical.is_symlink():
            raise PrfDevError("verification report output may not be a symlink")
        path = lexical.resolve()
        if evidence_dir is not None and (path == evidence_dir or evidence_dir in path.parents):
            raise PrfDevError("final verification report must be stored outside the evidence bundle")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise PrfDevError(f"refusing to overwrite verification report: {path}") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
    print(serialized, end="")
    return 0


def _check_signature(record: dict, bundle: Path, trust: dict, config: dict, role: str,
                     used_principals: set[str], now: dt.datetime, scope: dict,
                     *, action_time: dt.datetime | None = None) -> None:
    sig = record.get("signature")
    if not isinstance(sig, dict):
        raise PrfDevError(f"missing required {role} signature")
    principal = sig.get("principal")
    key = trust.get("principals", {}).get(principal)
    if not key or role not in key.get("roles", []) or key.get("status") != "active":
        raise PrfDevError(f"principal is not active and authorized for role {role}: {principal}")
    public_key = key.get("public_key", "")
    if not public_key.startswith("ssh-ed25519 ") or "\n" in public_key or "\r" in public_key:
        raise PrfDevError(f"unsupported or malformed public key for principal {principal}")
    if principal in used_principals:
        raise PrfDevError(f"signer role collision: {principal}")
    signed_at = sig.get("signed_at")
    signed_instant = dt.datetime.fromisoformat(signed_at.replace("Z", "+00:00")) if signed_at else now
    if signed_instant > now:
        raise PrfDevError(f"{role} signature is dated in the future")
    for field in ("valid_from", "valid_until"):
        bound = key.get(field)
        if bound:
            instant = dt.datetime.fromisoformat(bound.replace("Z", "+00:00"))
            if ((field == "valid_from" and instant > signed_instant)
                    or (field == "valid_until" and instant <= signed_instant)):
                raise PrfDevError(f"principal key was not valid at signature time: {principal}")
    for field, values in (("repositories", [scope.get("repository_id")]),
                          ("refs", [scope.get("source_ref"), scope.get("target_ref")]),
                          ("operations", scope.get("operations", []))):
        allowed = key.get(field, [])
        if any(value and value not in allowed for value in values):
            raise PrfDevError(f"principal is outside its trusted {field} scope: {principal}")
    if sig.get("namespace") != role:
        raise PrfDevError(f"signature namespace does not match role {role}")
    expires = record.get("expires_at")
    if expires:
        expiry = dt.datetime.fromisoformat(expires.replace("Z", "+00:00"))
        if expiry <= (action_time or now):
            raise PrfDevError(f"{role} record has expired")
    digest = _record_digest(record, config)
    expected = sig.get("payload_digest")
    if expected != digest:
        raise PrfDevError(f"{role} payload digest mismatch")
    signature_source = bundle / sig.get("file", "")
    if signature_source.is_symlink():
        raise PrfDevError("signature file may not be a symlink")
    signature = signature_source.resolve()
    if bundle.resolve() not in signature.parents:
        raise PrfDevError("signature path escapes evidence bundle")
    with tempfile.TemporaryDirectory(prefix="prf-dev-verify-") as raw:
        _verify_ssh_signature(digest=digest, principal=principal, signature=signature,
                              namespace=role, public_key=public_key, tempdir=Path(raw))
    used_principals.add(principal)


def _verify_authorization_signatures(authorization: dict, bundle: Path, trust: dict,
                                    config: dict, scope: dict, now: dt.datetime,
                                    used_principals: set[str],
                                    *, action_time: dt.datetime | None = None) -> None:
    _check_signature(authorization, bundle, trust, config, "repair-authorizer",
                     used_principals, now, scope, action_time=action_time)
    if not authorization.get("authority_claim", False):
        return
    threshold = trust.get("governance_threshold")
    if threshold != 3:
        raise PrfDevError("authority-bearing acceptance requires the independently configured three-member threshold")
    signatures = authorization.get("governance_signatures", [])
    if len(signatures) < threshold:
        raise PrfDevError("authority-bearing acceptance requires three governance signatures")
    principals = set()
    for signature in signatures:
        principal = signature.get("principal")
        if principal in principals or principal in used_principals:
            raise PrfDevError("governance approval identities must be distinct")
        principals.add(principal)
        governance_record = {**_governance_payload(authorization), "signature": signature}
        _check_signature(governance_record, bundle, trust, config, "governance-member",
                         used_principals, now, scope, action_time=action_time)
    if len(principals) < threshold:
        raise PrfDevError("authority-bearing acceptance requires the independently configured three-member threshold")


def cmd_repair_preflight(args: argparse.Namespace) -> int:
    """Verify a prior signed authorization and exact current source state."""
    config = load_config()
    authorization_path = Path(args.authorization).expanduser()
    authorization = _load_json(authorization_path)
    _check_schema(authorization, "authorization.v1.json")
    trust = _load_json(Path(args.trust_policy).expanduser())
    _check_schema(trust, "trust-policy.v1.json")
    policy_root = canonical_hash(trust, config)
    if authorization.get("trust_policy_root") != policy_root:
        raise PrfDevError("authorization is not bound to the independently supplied trust policy")

    snapshot = _load_json(Path(args.snapshot).expanduser())
    _check_schema(snapshot, "workspace-snapshot.v1.json")
    snapshot_root = snapshot.get("snapshot_root")
    snapshot_body = {key: value for key, value in snapshot.items() if key != "snapshot_root"}
    if not snapshot_root or canonical_hash(snapshot_body, config) != snapshot_root:
        raise PrfDevError("workspace snapshot commitment mismatch")
    _verify_worktree_manifests(snapshot_body, config)
    if authorization.get("snapshot_root") != snapshot_root:
        raise PrfDevError("authorization does not bind the supplied workspace snapshot")
    if authorization.get("source_ref") != authorization.get("target_ref"):
        raise PrfDevError("repair preflight v1 supports a single ref rewrite; source_ref must equal target_ref")

    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        raise PrfDevError(f"repository checkout does not exist: {repo}")
    ref = authorization["source_ref"]
    if not ref.startswith("refs/") or _git(repo, "check-ref-format", ref) != "":
        raise PrfDevError("authorization ref is not a valid fully qualified Git ref")
    current_revision = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    current_tree = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{current_revision}^{{tree}}")
    if current_revision != authorization["source_revision"]:
        raise PrfDevError("current source ref differs from the authorized source revision")

    repo_records = [item for item in snapshot.get("repositories", [])
                    if item.get("repository_id") == authorization["repository_id"]]
    if len(repo_records) != 1 or not repo_records[0].get("available"):
        raise PrfDevError("workspace snapshot does not identify exactly one available target repository")
    repo_record = repo_records[0]
    if (repo_record.get("git_commit") != current_revision
            or repo_record.get("git_tree") != current_tree):
        raise PrfDevError("workspace snapshot commit/tree differs from the current source ref")
    expected_worktree = repo_record.get("working_tree_evidence")
    if not expected_worktree or _working_tree_evidence(repo, config) != expected_worktree:
        raise PrfDevError("current worktree does not match the snapshot evidence")

    now = dt.datetime.now(dt.timezone.utc)
    scope = {"repository_id": authorization["repository_id"],
             "source_ref": authorization["source_ref"],
             "target_ref": authorization["target_ref"],
             "operations": authorization["operations"]}
    used: set[str] = set()
    _verify_authorization_signatures(authorization, authorization_path.parent, trust,
                                     config, scope, now, used)
    print(json.dumps({"schema": "repair-preflight.v1", "status": "authorized-for-execution",
                      "repository_id": authorization["repository_id"],
                      "ref": ref, "source_revision": current_revision,
                      "source_tree": current_tree, "target_revision": authorization["target_revision"],
                      "snapshot_root": snapshot_root, "trust_policy_root": policy_root,
                      "authorizer": authorization["signature"]["principal"],
                      "claim_boundary": "authorization and current source state verified; no rewrite was executed"},
                     indent=2, sort_keys=True))
    return 0


def _remote_ref(repo: Path, remote: str, ref: str) -> str | None:
    result = subprocess.run(["git", "-C", str(repo), "ls-remote", "--refs", remote, ref],
                            capture_output=True, timeout=60, check=False)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip() or f"exit {result.returncode}"
        raise PrfDevError(f"cannot inspect remote ref {ref}: {detail}")
    matches = []
    for line in result.stdout.decode("utf-8", errors="strict").splitlines():
        fields = line.split("\t")
        if len(fields) == 2 and fields[1] == ref:
            matches.append(fields[0])
    if len(matches) > 1:
        raise PrfDevError(f"remote returned duplicate entries for {ref}")
    return matches[0] if matches else None


def _validate_publication_executor(*, repo: Path, principal: str, key: Path, trust: dict,
                                   config: dict, scope: dict, used: set[str]) -> None:
    key = _assert_private_key_custody(key, repository=repo)
    if principal in used:
        raise PrfDevError("publication authorizer and executor must be distinct")
    body = {"repository_id": scope["repository_id"], "source_ref": scope["source_ref"],
            "target_ref": scope["target_ref"], "operations": scope["operations"],
            "challenge": hashlib.sha256(os.urandom(32)).hexdigest()}
    digest = canonical_hash(body, config)
    with tempfile.TemporaryDirectory(prefix="prf-dev-publication-keycheck-") as raw:
        bundle = Path(raw)
        payload = bundle / "challenge"
        payload.write_text(digest, encoding="utf-8")
        run(["ssh-keygen", "-Y", "sign", "-f", str(key.expanduser()),
             "-n", "publication-executor", str(payload)], cwd=bundle, timeout=60)
        signature_file = payload.with_name(payload.name + ".sig")
        signature_file.rename(bundle / "challenge.sig")
        signed = {"principal": principal, "namespace": "publication-executor",
                  "payload_digest": digest, "file": "challenge.sig",
                  "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
        _check_signature({**body, "signature": signed}, bundle, trust, config,
                         "publication-executor", used, dt.datetime.now(dt.timezone.utc), scope)


def cmd_repair_publish(args: argparse.Namespace) -> int:
    """Publish one authorized ref with a Git force-with-lease and signed receipt."""
    config = load_config()
    repo = Path(args.repo).expanduser().resolve()
    key_path = _assert_private_key_custody(Path(args.key), repository=repo)
    authorization_path = Path(args.authorization).expanduser()
    if authorization_path.name != "publication-authorization.v1.json":
        raise PrfDevError("publication authorization must be named publication-authorization.v1.json")
    authorization = _load_json(authorization_path)
    _check_schema(authorization, "publication-authorization.v1.json")
    trust = _load_json(Path(args.trust_policy).expanduser())
    _check_schema(trust, "trust-policy.v1.json")
    policy_root = canonical_hash(trust, config)
    if authorization["trust_policy_root"] != policy_root:
        raise PrfDevError("publication authorization is not bound to the independently supplied trust policy")
    if authorization["source_ref"] != authorization["target_ref"]:
        raise PrfDevError("publication v1 supports a single protected ref update")
    if "publish-protected-ref" not in authorization["operations"]:
        raise PrfDevError("publication authorization does not permit publish-protected-ref")
    ref = authorization["target_ref"]
    if not ref.startswith("refs/heads/") or _git(repo, "check-ref-format", ref) != "":
        raise PrfDevError("publication target must be a fully qualified branch ref")

    snapshot = _load_json(Path(args.snapshot).expanduser())
    _check_schema(snapshot, "workspace-snapshot.v1.json")
    snapshot_root = snapshot.get("snapshot_root")
    snapshot_body = {key: value for key, value in snapshot.items() if key != "snapshot_root"}
    if not snapshot_root or canonical_hash(snapshot_body, config) != snapshot_root:
        raise PrfDevError("workspace snapshot commitment mismatch")
    _verify_worktree_manifests(snapshot_body, config)
    if authorization["snapshot_root"] != snapshot_root:
        raise PrfDevError("publication authorization does not bind the supplied snapshot")
    repo_records = [item for item in snapshot.get("repositories", [])
                    if item.get("repository_id") == authorization["repository_id"]]
    if len(repo_records) != 1 or not repo_records[0].get("available"):
        raise PrfDevError("workspace snapshot does not identify exactly one available target repository")
    target_revision = authorization["target_revision"]
    if repo_records[0].get("git_commit") != target_revision:
        raise PrfDevError("publication snapshot does not identify the authorized target revision")
    current_tree = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{target_revision}^{{tree}}")
    if repo_records[0].get("git_tree") != current_tree:
        raise PrfDevError("publication snapshot tree differs from the target revision")
    if not repo_records[0].get("working_tree_clean"):
        raise PrfDevError("publication requires a clean target checkout")
    worktree = repo_records[0].get("working_tree_evidence")
    if not worktree or _working_tree_evidence(repo, config) != worktree:
        raise PrfDevError("publication checkout does not match the bound snapshot worktree")
    if _git(repo, "cat-file", "-e", f"{target_revision}^{{commit}}") != "":
        raise PrfDevError("authorized publication target is not present in the local repository")

    remote_url = _git(repo, "remote", "get-url", "--push", authorization["remote"])
    if "\n" in remote_url or "\r" in remote_url:
        raise PrfDevError("publication v1 requires a single configured push URL")
    remote_url_sha256 = hashlib.sha256(remote_url.encode()).hexdigest()
    if remote_url_sha256 != authorization["remote_url_sha256"]:
        raise PrfDevError("configured remote endpoint differs from the signed publication authorization")
    receipt_path = Path(args.receipt).expanduser()
    if receipt_path.name != "publication-receipt.v1.json":
        raise PrfDevError("publication receipt must be named publication-receipt.v1.json")
    receipt_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    signature_path = receipt_path.with_name(receipt_path.name + ".sig")
    if receipt_path.exists() or receipt_path.is_symlink():
        raise PrfDevError(f"refusing to overwrite publication receipt: {receipt_path}")
    if signature_path.exists() or signature_path.is_symlink():
        raise PrfDevError(f"refusing to overwrite publication signature: {signature_path}")
    if authorization_path.parent.resolve() != receipt_path.parent.resolve():
        raise PrfDevError("publication authorization and receipt must be stored in the same evidence bundle")
    now = dt.datetime.now(dt.timezone.utc)
    scope = {"repository_id": authorization["repository_id"], "source_ref": ref,
             "target_ref": ref, "operations": authorization["operations"]}
    used: set[str] = set()
    _check_signature(authorization, authorization_path.parent, trust, config,
                     "publication-authorizer", used, now, scope)
    _validate_publication_executor(repo=repo, principal=args.signer, key=key_path,
                                   trust=trust, config=config, scope=scope, used=used)

    before = _remote_ref(repo, authorization["remote"], ref)
    if before != authorization["source_revision"]:
        raise PrfDevError("remote ref differs from the authorized lease value; no push attempted")
    argv = ["git", "push", f"--force-with-lease={ref}:{before}", "--atomic",
            authorization["remote"], f"{target_revision}:{ref}"]
    result = subprocess.run(argv, cwd=repo, capture_output=True, timeout=300, check=False)
    after = None
    try:
        after = _remote_ref(repo, authorization["remote"], ref)
    except PrfDevError:
        pass
    if result.returncode == 0 and after == target_revision:
        status = "published"
    elif after is None:
        status = "uncertain"
    else:
        status = "failed"

    receipt = {"schema": "repair-publication-receipt.v1",
        "authorization_root": _record_digest(authorization, config),
        "repository_id": authorization["repository_id"], "remote": authorization["remote"],
        "remote_url_sha256": remote_url_sha256, "ref": ref,
        "before_revision": before, "after_revision": after,
        "lease_expected_revision": authorization["source_revision"],
        "lease_observed_revision": before, "push_argv": argv,
        "push_exit_code": result.returncode,
        "push_stdout_sha256": hashlib.sha256(result.stdout).hexdigest(),
        "push_stderr_sha256": hashlib.sha256(result.stderr).hexdigest(),
        "status": status,
        "published_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    receipt_digest = canonical_hash(receipt, config)
    with tempfile.TemporaryDirectory(prefix="prf-dev-publication-sign-") as raw:
        temp = Path(raw)
        payload = temp / "payload"
        payload.write_text(receipt_digest, encoding="utf-8")
        run(["ssh-keygen", "-Y", "sign", "-f", str(key_path),
             "-n", "publication-executor", str(payload)], cwd=temp, timeout=60)
        signature_bytes = payload.with_name("payload.sig").read_bytes()
    signature_fd = os.open(signature_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(signature_fd, "wb") as stream:
        stream.write(signature_bytes)
        stream.flush()
        os.fsync(stream.fileno())
    signature = {"principal": args.signer, "namespace": "publication-executor",
                 "payload_digest": receipt_digest, "file": signature_path.name,
                 "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    signed_receipt = {**receipt, "signature": signature}
    receipt_fd = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(receipt_fd, "w", encoding="utf-8") as stream:
        json.dump(signed_receipt, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({"schema": "repair-publication-result.v1", "status": status,
                      "receipt": str(receipt_path), "remote": authorization["remote"],
                      "ref": ref, "before_revision": before, "after_revision": after},
                     indent=2, sort_keys=True))
    return 0 if status == "published" else 2


def cmd_repair_verify_publication(args: argparse.Namespace) -> int:
    config = load_config()
    bundle = Path(args.bundle).expanduser().resolve()
    authorization = _load_json(bundle / "publication-authorization.v1.json")
    receipt = _load_json(bundle / "publication-receipt.v1.json")
    trust = _load_json(Path(args.trust_policy).expanduser())
    _check_schema(authorization, "publication-authorization.v1.json")
    _check_schema(receipt, "publication-receipt.v1.json")
    _check_schema(trust, "trust-policy.v1.json")
    policy_root = canonical_hash(trust, config)
    if authorization["trust_policy_root"] != policy_root:
        raise PrfDevError("publication authorization is not bound to the independently supplied trust policy")
    if receipt["authorization_root"] != _record_digest(authorization, config):
        raise PrfDevError("publication receipt does not bind the exact authorization")
    for field in ("repository_id", "remote", "remote_url_sha256"):
        if receipt[field] != authorization[field]:
            raise PrfDevError(f"publication receipt {field} differs from authorization")
    if (receipt["ref"] != authorization["target_ref"]
            or receipt["before_revision"] != authorization["source_revision"]
            or receipt["after_revision"] != authorization["target_revision"]
            or receipt["lease_expected_revision"] != authorization["source_revision"]
            or receipt["lease_observed_revision"] != authorization["source_revision"]
            or receipt["push_exit_code"] != 0 or receipt["status"] != "published"):
        raise PrfDevError("publication receipt does not prove the authorized lease update")
    if "publish-protected-ref" not in authorization["operations"]:
        raise PrfDevError("publication authorization does not permit publish-protected-ref")
    scope = {"repository_id": authorization["repository_id"],
             "source_ref": authorization["source_ref"], "target_ref": authorization["target_ref"],
             "operations": authorization["operations"]}
    used: set[str] = set()
    now = dt.datetime.now(dt.timezone.utc)
    published_at = dt.datetime.fromisoformat(receipt["published_at"].replace("Z", "+00:00"))
    _check_signature(authorization, bundle, trust, config, "publication-authorizer", used,
                     now, scope, action_time=published_at)
    _check_signature(receipt, bundle, trust, config, "publication-executor", used, now, scope)
    print(json.dumps({"schema": "repair-publication-verification.v1", "status": "verified",
                      "repository_id": authorization["repository_id"], "remote": authorization["remote"],
                      "ref": receipt["ref"], "before_revision": receipt["before_revision"],
                      "after_revision": receipt["after_revision"], "trust_policy_root": policy_root,
                      "claim_boundary": "signatures and record linkage verify the authorized lease update; the reported remote state remains executor-attested"},
                     indent=2, sort_keys=True))
    return 0


def _schema_type_matches(value: object, kind: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "null": value is None,
    }.get(kind, False)


def _validate_schema_value(value: object, schema: dict, label: str, root_schema: dict) -> None:
    ref = schema.get("$ref")
    if ref:
        file_name, _, fragment = ref.partition("#")
        ref_schema = _load_json(SCHEMA_DIR / file_name) if file_name else root_schema
        for component in filter(None, fragment.split("/")):
            ref_schema = ref_schema[component.replace("~1", "/").replace("~0", "~")]
        _validate_schema_value(value, ref_schema, label, ref_schema if file_name else root_schema)
        return
    expected = schema.get("type")
    type_matches = (any(_schema_type_matches(value, kind) for kind in expected)
                    if isinstance(expected, list) else
                    _schema_type_matches(value, expected) if isinstance(expected, str) else True)
    if not type_matches:
        raise PrfDevError(f"{label} must be {expected}")
    if "const" in schema and value != schema["const"]:
        raise PrfDevError(f"{label} does not match its required constant")
    if "enum" in schema and value not in schema["enum"]:
        raise PrfDevError(f"{label} has an unsupported value")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise PrfDevError(f"{label} is too short")
        if schema.get("pattern") and not re.fullmatch(schema["pattern"], value):
            raise PrfDevError(f"{label} has an invalid format")
        if schema.get("format") == "date-time":
            try:
                parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise PrfDevError(f"{label} is not an ISO-8601 date-time") from exc
            if parsed.tzinfo is None:
                raise PrfDevError(f"{label} must include a timezone")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise PrfDevError(f"{label} has too few items")
        item_schema = schema.get("items", {})
        for index, item in enumerate(value):
            _validate_schema_value(item, item_schema, f"{label}[{index}]", root_schema)
    if isinstance(value, dict):
        missing = [field for field in schema.get("required", []) if field not in value]
        if missing:
            raise PrfDevError(f"{label} missing required fields: {', '.join(missing)}")
        props = schema.get("properties", {})
        extras = sorted(set(value) - set(props))
        additional = schema.get("additionalProperties", True)
        if additional is False and extras:
            raise PrfDevError(f"{label} has unsupported fields: {', '.join(extras)}")
        for key, item in value.items():
            if key in props:
                child_schema = props[key]
            elif isinstance(additional, dict):
                child_schema = additional
            else:
                continue
            _validate_schema_value(item, child_schema, f"{label}.{key}", root_schema)


def _check_schema(record: dict, name: str) -> None:
    schema = _load_json(SCHEMA_DIR / name)
    _validate_schema_value(record, schema, name, schema)


def _verify_worktree_manifests(snapshot: dict, config: dict) -> None:
    for repository in snapshot.get("repositories", []):
        evidence = repository.get("working_tree_evidence")
        if evidence is None:
            continue
        root = evidence.get("manifest_root")
        body = {key: value for key, value in evidence.items() if key != "manifest_root"}
        if not root or canonical_hash(body, config) != root:
            raise PrfDevError(f"working-tree evidence commitment mismatch: {repository.get('repository_id')}")


def cmd_verify(args: argparse.Namespace) -> int:
    if not args.offline:
        raise PrfDevError("verification is offline-only in v0; pass --offline")
    lexical_target = Path(args.artifact).expanduser()
    if lexical_target.is_symlink():
        raise PrfDevError("verification target may not be a symlink")
    target = lexical_target.resolve()
    config = load_config()
    if target.is_file():
        snapshot = _load_json(target)
        _check_schema(snapshot, "workspace-snapshot.v1.json")
        root = snapshot.pop("snapshot_root", None)
        if not root or canonical_hash(snapshot, config) != root:
            raise PrfDevError("workspace snapshot commitment mismatch")
        _verify_worktree_manifests(snapshot, config)
        result = {"schema": "snapshot-verification.v1", "status": "verified", "artifact": target.name, "claims": [
            {"claim": "declared-input-identity", "status": "verified"},
            {"claim": "execution-occurred", "status": "unknown"},
            {"claim": "authorization", "status": "unknown"}],
            "claim_boundary": "a valid snapshot root identifies declared input data only"}
        return _emit_verification_result(result, getattr(args, "output", None))

    bundle = target
    if not bundle.is_dir():
        raise PrfDevError("artifact must be a snapshot file or repair evidence directory")
    trust_path = Path(args.trust_policy).expanduser() if args.trust_policy else Path(config.get("trust_policy", "")).expanduser()
    if not str(trust_path) or not trust_path.is_file():
        raise PrfDevError("an independently supplied --trust-policy is required to verify repair evidence")
    trust_path = trust_path.resolve()
    if target == trust_path or (target.is_dir() and target in trust_path.parents):
        raise PrfDevError("trust policy must be supplied independently from the evidence bundle")
    trust = _load_json(trust_path)
    _check_schema(trust, "trust-policy.v1.json")
    names = ["assessment.v1.json", "authorization.v1.json", "execution.v1.json", "review.v1.json"]
    records = {name: _load_json(bundle / name) for name in names}
    for name, record in records.items():
        _check_schema(record, name)
    snapshot = _load_json(bundle / "workspace-snapshot.v1.json")
    _check_schema(snapshot, "workspace-snapshot.v1.json")
    snapshot_root = snapshot.pop("snapshot_root", None)
    if not snapshot_root or canonical_hash(snapshot, config) != snapshot_root:
        raise PrfDevError("snapshot commitment mismatch")
    _verify_worktree_manifests(snapshot, config)
    authorization = records["authorization.v1.json"]
    execution = records["execution.v1.json"]
    review = records["review.v1.json"]
    policy_digest = canonical_hash(trust, config)
    if authorization.get("trust_policy_root") != policy_digest:
        raise PrfDevError("authorization is not bound to the independently supplied trust policy")
    if execution.get("authorization_root") != _record_digest(authorization, config):
        raise PrfDevError("execution is not bound to the approved authorization")
    if review.get("execution_root") != _record_digest(execution, config):
        raise PrfDevError("review is not bound to the exact execution record")
    if review.get("verdict") != "approved":
        raise PrfDevError("independent review did not approve this execution")
    if authorization.get("snapshot_root") != snapshot_root or execution.get("snapshot_root") != snapshot_root:
        raise PrfDevError("records do not bind to the same workspace snapshot")
    if authorization.get("repository_id") != execution.get("repository_id"):
        raise PrfDevError("authorization and execution repository identities differ")
    if review.get("snapshot_root") != snapshot_root:
        raise PrfDevError("review does not bind the exact workspace snapshot")
    _validate_execution_claims(authorization, execution)
    evidence_records = []
    for item in execution.get("evidence", []):
        rel = item.get("path")
        if not isinstance(rel, str) or not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise PrfDevError("evidence paths must be relative and remain inside the evidence bundle")
        artifact = bundle / rel
        resolved = artifact.resolve()
        if bundle not in resolved.parents or artifact.is_symlink() or not artifact.is_file():
            raise PrfDevError(f"evidence artifact missing or unsafe: {rel}")
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        if digest != item.get("sha256"):
            raise PrfDevError(f"evidence digest mismatch: {rel}")
        evidence_records.append({"path": rel, "sha256": digest})
    if canonical_hash(evidence_records, config) != execution.get("evidence_manifest_root"):
        raise PrfDevError("evidence manifest root mismatch")
    now = dt.datetime.now(dt.timezone.utc)
    used = set()
    scope = {"repository_id": authorization["repository_id"], "source_ref": authorization["source_ref"],
             "target_ref": authorization["target_ref"], "operations": authorization["operations"]}
    executed_at = dt.datetime.fromisoformat(execution["executed_at"].replace("Z", "+00:00"))
    reviewed_at = dt.datetime.fromisoformat(review["reviewed_at"].replace("Z", "+00:00"))
    if reviewed_at < executed_at or reviewed_at > now:
        raise PrfDevError("review timestamp must follow execution and not be in the future")
    execution_signed_at = dt.datetime.fromisoformat(
        execution["signature"]["signed_at"].replace("Z", "+00:00"))
    review_signed_at = dt.datetime.fromisoformat(
        review["signature"]["signed_at"].replace("Z", "+00:00"))
    if execution_signed_at < executed_at or review_signed_at < reviewed_at or review_signed_at < execution_signed_at:
        raise PrfDevError("execution and review signatures must follow their recorded actions in order")
    _verify_authorization_signatures(authorization, bundle, trust, config, scope, now,
                                     used, action_time=executed_at)
    _check_signature(records["execution.v1.json"], bundle, trust, config,
                     "repair-executor", used, now, scope)
    _check_signature(records["review.v1.json"], bundle, trust, config,
                     "independent-reviewer", used, now, scope)
    if records["assessment.v1.json"].get("snapshot_root") != snapshot_root:
        raise PrfDevError("assessment does not refer to this workspace snapshot")
    claims = [
        {"claim": "snapshot-input-identity", "status": "verified", "required": True},
        {"claim": "authorization-signature-and-scope", "status": "verified", "required": True},
        {"claim": "execution-record-authentication", "status": "verified", "required": True},
        {"claim": "independent-review", "status": "verified", "required": True},
        {"claim": "evidence-digests", "status": "verified", "required": True},
        {"claim": "historical-source-completeness", "status": "unknown", "required": False},
        {"claim": "process-identity-beyond-signing-credential", "status": "unknown", "required": False},
    ]
    result = {"schema": "repair-verification.v1", "status": "verified-with-limitations", "artifact": str(bundle), "claims": claims,
              "trust_policy_root": policy_digest,
              "claim_boundary": "signatures authenticate credentials and scoped records, not process identity or historical truth"}
    return _emit_verification_result(result, getattr(args, "output", None), evidence_dir=bundle)


def _emit_integration_report(value: dict, output: str | None = None, repo_path: str | None = None) -> int:
    serialized = json.dumps(value, indent=2, sort_keys=True) + "\n"
    if output:
        path = Path(output).expanduser().resolve()
        if repo_path and path.is_relative_to(Path(repo_path).expanduser().resolve()):
            raise PrfDevError("integration reports must be written outside the checked-out repository")
        try:
            path.write_text(serialized, encoding="utf-8")
        except OSError as exc:
            raise PrfDevError(f"cannot write integration report: {exc}") from exc
    print(serialized, end="")
    return 0 if value.get("status") in {"ready", "promoted", "verified", "clear", "stable", "observed"} else 2


def cmd_integration_stability_snapshot(args: argparse.Namespace) -> int:
    staging_refs = tuple(args.staging_refs) if args.staging_refs else ("agent-c-staging", "symphony-staging")
    output = Path(args.output).expanduser().resolve()
    if output.exists():
        raise PrfDevError("stability snapshot output already exists; preserve the existing evidence")
    result = integration_staging_stability_snapshot(JJRepository(args.repo), staging_refs=staging_refs)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_stability_check(args: argparse.Namespace) -> int:
    output = Path(args.output).expanduser().resolve()
    snapshot = Path(args.snapshot).expanduser().resolve()
    if output.exists():
        raise PrfDevError("stability report output already exists; preserve the existing evidence")
    if output == snapshot:
        raise PrfDevError("stability report must not overwrite its source snapshot")
    result = integration_check_staging_stability(
        JJRepository(args.repo), args.snapshot, min_stable_seconds=args.min_stable_seconds
    )
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_preflight(args: argparse.Namespace) -> int:
    repo = JJRepository(args.repo)
    staging_refs = tuple(args.staging_refs) if args.staging_refs else ("agent-c-staging", "symphony-staging")
    result = integration_preflight(repo, args.source_ref, args.target_ref, args.admission_record,
                                   staging_refs=staging_refs, main_ref=args.main_ref,
                                   allow_main_recovery=args.main_recovery,
                                   stability_report=args.stability_report, require_stability=True,
                                   cycle_assembly=args.cycle_assembly,
                                   disposition_ledger=args.disposition_ledger)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_audit_workspaces(args: argparse.Namespace) -> int:
    staging_refs = tuple(args.staging_refs) if args.staging_refs else (
        (args.staging_ref,) if args.staging_ref else ("agent-c-staging", "symphony-staging")
    )
    result = integration_audit_workspaces(JJRepository(args.repo), integration_ref=args.integration_ref,
                                          staging_refs=staging_refs)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_promote(args: argparse.Namespace) -> int:
    try:
        report = json.loads(Path(args.preflight_report).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("cannot read valid integration preflight report") from exc
    source_ref = report.get("source", {}).get("ref")
    target_ref = report.get("target", {}).get("ref")
    if not source_ref or not target_ref:
        raise PrfDevError("preflight report does not name source and target refs")
    if (report.get("schema") != "prf-dev.integration-preflight.v2"
            or report.get("status") != "ready" or target_ref != "integration"):
        raise PrfDevError("promoter authorization requires a ready integration-target preflight")
    repo = JJRepository(args.repo)
    authorization = verify_agent_response(repo, repository_id=args.repository_id,
        workspace_id="agent-c-staging", role="integration-promoter",
        trust_path=Path(args.agent_trust_policy), state_file=Path(args.agent_auth_state),
        response_file=Path(args.agent_auth_response), ref=source_ref, target_ref=target_ref)
    if (authorization["commit"] != report.get("source", {}).get("commit")
            or authorization["tree"] != report.get("source", {}).get("tree")):
        raise PrfDevError("promoter authentication is not bound to the preflight candidate")
    staging_refs = tuple(args.staging_refs) if args.staging_refs else ("agent-c-staging", "symphony-staging")
    result = integration_promote(repo, source_ref, target_ref, args.admission_record,
                                 args.preflight_report, args.preflight_sha256, args.record,
                                 staging_refs=staging_refs, main_ref=report.get("main", {}).get("ref", "main@origin"),
                                 allow_main_recovery=report.get("main_recovery", False),
                                 promotion_authorization=authorization,
                                 cycle_assembly=args.cycle_assembly,
                                 disposition_ledger=args.disposition_ledger)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_verify(args: argparse.Namespace) -> int:
    result = integration_verify(JJRepository(args.repo), args.record)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_sync_main(args: argparse.Namespace) -> int:
    result = integration_sync_main(JJRepository(args.repo), args.integration_ref, args.main_ref)
    return _emit_integration_report(result, args.output, args.repo)


def cmd_integration_trigger(args: argparse.Namespace) -> int:
    repo = JJRepository(args.repo)
    def authorize_promoter() -> dict:
        return verify_agent_response(repo, repository_id=args.repository_id,
            workspace_id="agent-c-staging", role="integration-promoter",
            trust_path=Path(args.agent_trust_policy), state_file=Path(args.agent_auth_state),
            response_file=Path(args.agent_auth_response), ref=args.source_ref, target_ref=args.target_ref)
    result = integration_trigger(repo, args.source_ref, args.target_ref,
                                 args.review_decision, args.staging_receipt, args.issue,
                                 args.reviewer, args.records_dir, authorize_promoter=authorize_promoter,
                                 stability_report=args.stability_report)
    serialized = json.dumps(result, indent=2, sort_keys=True)
    print(serialized)
    return 0 if result.get("status") in {"promoted", "already-promoted"} else 2


def cmd_routine_submit(args: argparse.Namespace) -> int:
    _check_schema(_load_json(Path(args.trust_policy)), "routine-trust-policy.v1.json")
    value = routine_submission(JJRepository(args.repo), repository_id=args.repository_id, issue=args.issue,
        base_ref=args.base_ref, candidate_ref=args.candidate_ref, principal=args.signer,
        key=Path(args.key), evidence=Path(args.evidence), trust_path=Path(args.trust_policy), output=Path(args.output))
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_routine_review(args: argparse.Namespace) -> int:
    _check_routine_record(Path(args.submission), "submission")
    _check_schema(_load_json(Path(args.trust_policy)), "routine-trust-policy.v1.json")
    value = routine_review(Path(args.submission), verdict=args.verdict, principal=args.signer,
        key=Path(args.key), evidence=Path(args.evidence), trust_path=Path(args.trust_policy), output=Path(args.output))
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_routine_stage(args: argparse.Namespace) -> int:
    _check_routine_record(Path(args.submission), "submission")
    _check_routine_record(Path(args.review), "review")
    _check_schema(_load_json(Path(args.trust_policy)), "routine-trust-policy.v1.json")
    try:
        receipts = json.loads(Path(args.execution_receipts).read_text(encoding="utf-8")) if args.execution_receipts else []
        waiver = json.loads(Path(args.execution_waiver).read_text(encoding="utf-8")) if args.execution_waiver else None
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("execution evidence must be valid JSON") from exc
    if not isinstance(receipts, list):
        raise PrfDevError("--execution-receipts must be a JSON array of digest-bound execution receipts")
    if waiver is not None and not isinstance(waiver, dict):
        raise PrfDevError("--execution-waiver must be a JSON object")
    value = routine_staging(JJRepository(args.repo), Path(args.submission), Path(args.review),
        staging_base_ref=args.staging_base_ref, staged_ref=args.staged_ref, principal=args.signer,
        key=Path(args.key), execution_receipts=receipts, execution_waiver=waiver,
        trust_path=Path(args.trust_policy), output=Path(args.output))
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_routine_verify(args: argparse.Namespace) -> int:
    _check_routine_record(Path(args.submission), "submission")
    _check_routine_record(Path(args.review), "review")
    _check_routine_record(Path(args.staging_receipt), "staging")
    _check_schema(_load_json(Path(args.trust_policy)), "routine-trust-policy.v1.json")
    value = routine_verify(JJRepository(args.repo), Path(args.submission), Path(args.review), Path(args.staging_receipt),
        trust_path=Path(args.trust_policy), repository_id=args.repository_id, issue=args.issue,
        source_ref=args.candidate_ref, target_ref=args.staging_ref)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0 if value["status"] == "verified" else 1


def cmd_agent_challenge(args: argparse.Namespace) -> int:
    _check_schema(_load_json(Path(args.trust_policy)), "interactive-agent-policy.v1.json")
    value = issue_agent_challenge(JJRepository(args.repo), repository_id=args.repository_id,
        workspace_id=args.workspace_id, trust_path=Path(args.trust_policy),
        challenge_file=Path(args.challenge_file), state_file=Path(args.state_file),
        ref=args.ref, ttl_seconds=args.ttl_seconds, role=args.role, target_ref=args.target_ref)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_agent_verify(args: argparse.Namespace) -> int:
    _check_schema(_load_json(Path(args.trust_policy)), "interactive-agent-policy.v1.json")
    auth_schema = _load_json(SCHEMA_DIR / "interactive-agent-auth-records.v1.json")
    _validate_schema_value(_load_json(Path(args.state_file)), auth_schema["$defs"]["state"],
                           "interactive agent challenge state", auth_schema)
    value = verify_agent_response(JJRepository(args.repo), repository_id=args.repository_id,
        workspace_id=args.workspace_id, trust_path=Path(args.trust_policy),
        state_file=Path(args.state_file), response_file=Path(args.response_file), ref=args.ref,
        role=args.role, target_ref=args.target_ref)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0 if value["status"] == "authenticated" else 1


def cmd_candidate_register(args: argparse.Namespace) -> int:
    try:
        candidate = json.loads(Path(args.submission).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("--submission must reference a valid candidate submission JSON") from exc
    verify_candidate_objects(JJRepository(args.repo), candidate)
    value = register_candidate(args.registry, candidate)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_candidate_capture(args: argparse.Namespace) -> int:
    repo = JJRepository(args.repo)
    candidate = capture_candidate(repo, lane=args.lane, repository_id=args.repository_id,
        workspace_id=args.workspace_id, source_ref=args.source_ref,
        integration_base_ref=args.integration_base_ref, lane_base_ref=args.lane_base_ref,
        issue_refs=args.issue_refs, scope=args.scope, dependencies=args.dependencies or [],
        evidence_refs=args.evidence_refs or [])
    output = Path(args.output).expanduser()
    if output.is_symlink():
        raise PrfDevError("refusing to overwrite a symlink candidate output")
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(candidate, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise PrfDevError(f"cannot create candidate submission {output}: {exc}") from exc
    print(json.dumps({"schema": candidate["schema"], "status": "captured",
                      "output": str(output), "source_commit": candidate["source_commit"],
                      "source_tree": candidate["source_tree"]}, indent=2, sort_keys=True))
    return 0


def cmd_candidate_list(args: argparse.Namespace) -> int:
    records = list_candidates(args.registry)
    print(json.dumps({"schema": "prf-dev.candidate-registry.v1", "candidates": records,
                      "lane_admissions": list_admissions(args.registry)},
                     indent=2, sort_keys=True))
    return 0


def cmd_candidate_plan(args: argparse.Namespace) -> int:
    records = list_candidates(args.registry)
    result = dependency_closed_selection(records, args.candidate_ids)
    print(json.dumps({"schema": "prf-dev.dependency-closed-selection.v1", **result}, indent=2, sort_keys=True))
    return 0 if result["status"] == "dependency-closed" else 1


def cmd_candidate_cycle_plan(args: argparse.Namespace) -> int:
    records = list_candidates(args.registry)
    admissions = list_admissions(args.registry)
    result = integration_cycle_plan(JJRepository(args.repo), records, args.candidate_ids,
        admission_rows=admissions, disposition_rows=list_dispositions(args.ledger),
        integration_ref=args.integration_ref, interactive_ref=args.interactive_ref,
        symphony_ref=args.symphony_ref)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] == "ready-for-assembly" else 1


def cmd_candidate_cycle_assemble(args: argparse.Namespace) -> int:
    repo = JJRepository(args.repo)
    records = list_candidates(args.registry)
    output = Path(args.output).expanduser()
    resume = None
    if output.is_file() and not output.is_symlink():
        try:
            prior = json.loads(output.read_text())
            if prior.get("status") == "preparing":
                resume = prior
        except (OSError, json.JSONDecodeError) as exc:
            raise PrfDevError("existing assembly record is unreadable; preserve it") from exc
    disposition_rows = list_dispositions(args.ledger)
    if resume:
        plan = resume.get("plan") or {}
        digest = hashlib.sha256(json.dumps(disposition_rows, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        baseline = (plan.get("snapshots", {}).get("integration") or {}).get("commit")
        if (repo.resolve(args.integration_ref) != baseline
                or plan.get("disposition_ledger_sha256") != digest
                or any(snapshot.get("tree") != repo.tree(snapshot.get("commit", ""))
                    for snapshot in plan.get("snapshots", {}).values())):
            raise PrfDevError("interrupted assembly plan is stale; preserve it and create a new cycle")
        result = plan
    else:
        result = integration_cycle_plan(repo, records, args.candidate_ids,
            admission_rows=list_admissions(args.registry), disposition_rows=disposition_rows,
            integration_ref=args.integration_ref,
            interactive_ref=args.interactive_ref, symphony_ref=args.symphony_ref)
    if result["status"] != "ready-for-assembly":
        existing = Path(args.output).expanduser()
        if existing.is_file() and not existing.is_symlink():
            try:
                prior = json.loads(existing.read_text())
                prior_baseline = prior["plan"]["snapshots"]["integration"]["commit"]
                current_baseline = repo.resolve(args.integration_ref)
            except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
                raise PrfDevError("existing assembly record cannot be safely retried") from exc
            if (prior.get("schema") == "prf-dev.integration-cycle-assembly.v1"
                    and prior.get("status") == "assembled"
                    and current_baseline == prior_baseline
                    and result.get("disposition_ledger_sha256") == prior["plan"].get("disposition_ledger_sha256")):
                print(json.dumps(prior, indent=2, sort_keys=True))
                return 0
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1
    destination = Path(args.workspace).expanduser()
    if destination.is_symlink():
        raise PrfDevError("assembly workspace path must not be a symlink")
    destination_parent = destination.parent.resolve()
    destination = destination_parent / destination.name
    if (destination == repo.root or repo.root in destination.parents
            or destination in repo.root.parents):
        raise PrfDevError("assembly workspace must be outside the source checkout")
    destination_parent.mkdir(parents=True, exist_ok=True)
    if output.is_symlink():
        raise PrfDevError("assembly record path must not be a symlink")
    resolved_output = output.parent.resolve() / output.name
    if resolved_output == repo.root or repo.root in resolved_output.parents:
        raise PrfDevError("assembly record must be stored outside the source checkout")
    snapshots = result["snapshots"]
    identity = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:12]
    workspace_name = "prf-cycle-" + identity
    # `jj workspace add` must update a working copy and rejects
    # --ignore-working-copy. Require a clean source checkout before invoking it
    # so it cannot snapshot unrelated edits as a side effect.
    status = subprocess.run(["jj", "-R", str(repo.root), "status"], cwd=repo.root,
                            text=True, capture_output=True, check=False)
    if status.returncode or "The working copy has no changes." not in status.stdout:
        raise PrfDevError("source JJ workspace must be clean before assembly; inspect and preserve its working changes")
    if not output.exists():
        preparing = {"schema": "prf-dev.integration-cycle-assembly.v1", "status": "preparing",
            "plan": result, "workspace": str(destination), "workspace_name": workspace_name,
            "commit": snapshots["integration"]["commit"], "tree": snapshots["integration"]["tree"],
            "parents": [snapshots["integration"]["commit"]], "replayed_commits": [],
            "pending_replay": None, "conflicted": False,
            "claim_boundary": "incomplete isolated candidate; no validation, review, admission, promotion, or fleet sync"}
        try:
            _atomic_write_json(output, preparing, create_only=True)
        except FileExistsError as exc:
            raise PrfDevError("assembly record appeared concurrently; preserve it and retry") from exc
    if output.exists():
        try:
            prior = json.loads(output.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise PrfDevError("existing assembly record is unreadable; preserve it") from exc
        prior_baseline = (((prior.get("plan") or {}).get("snapshots") or {}).get("integration") or {}).get("commit")
        if prior.get("schema") == "prf-dev.integration-cycle-assembly.v1" and prior_baseline != repo.resolve(args.integration_ref):
            raise PrfDevError("existing assembly uses a stale integration target; preserve it and start a new cycle")
        if prior.get("schema") != "prf-dev.integration-cycle-assembly.v1" or prior.get("plan") != result:
            raise PrfDevError("existing assembly record is for a different plan")
        if prior.get("status") == "assembled":
            print(json.dumps(prior, indent=2, sort_keys=True))
            return 0
    state = prior

    def persist_preparing_state() -> None:
        _atomic_write_json(output, state)
    if not (destination / ".jj").exists():
        if destination.exists():
            raise PrfDevError("assembly workspace path exists without a JJ workspace; preserve it")
        add = subprocess.run(["jj", "-R", str(repo.root), "workspace", "add", "--name", workspace_name,
                "--revision", snapshots["integration"]["commit"], str(destination)],
                cwd=repo.root, text=True, capture_output=True, check=False)
        if add.returncode:
            raise PrfDevError("JJ could not create the isolated assembly workspace: "
                              + (add.stderr.strip() or add.stdout.strip()))
    assembled = JJRepository(destination)
    commit = assembled.resolve("@")
    baseline = snapshots["integration"]["commit"]
    if (commit != baseline and assembled.is_empty(commit)
            and assembled.parents(commit) == [baseline]):
        selected = subprocess.run(["jj", "-R", str(destination), "edit", baseline],
            cwd=destination, text=True, capture_output=True, check=False)
        if selected.returncode:
            raise PrfDevError("could not select the exact integration baseline in assembly workspace")
        commit = baseline
    if not assembled.is_ancestor(baseline, commit):
        raise PrfDevError("assembly workspace does not descend from the pinned integration target")
    replayed = []
    chain = assembled.between(baseline, commit)
    if (chain == [commit] and assembled.is_empty(commit)
            and assembled.parents(commit) == [baseline]):
        selected = subprocess.run(["jj", "-R", str(destination), "edit", baseline],
            cwd=destination, text=True, capture_output=True, check=False)
        if selected.returncode:
            raise PrfDevError("could not restore the exact integration baseline after interruption")
        commit = baseline
        chain = []
    expected_sources = [source["source_commit"] for item in result["replay_plan"] for source in item["commits"]]
    marked_sources = []
    for index, item in enumerate(chain):
        desc = assembled.jj("log", "--no-graph", "-r", item, "-T", "description")
        found = re.search(r"PRF cycle replay source: ([0-9a-f]{40})", desc)
        if not found:
            if index != len(chain) - 1 or len(marked_sources) >= len(expected_sources):
                raise PrfDevError("assembly workspace contains an untracked commit beyond integration; preserve it for inspection")
            source_commit = expected_sources[len(marked_sources)]
            source_parent = repo.parents(source_commit)
            candidate_parent = assembled.parents(item)
            if len(source_parent) != 1 or candidate_parent != ([baseline] if not chain[:-1] else [chain[-2]]):
                raise PrfDevError("interrupted replay parent does not match the selected linear plan")
            source_patch = repo.jj("diff", "--from", source_parent[0], "--to", source_commit, "--summary")
            candidate_patch = assembled.jj("diff", "--from", candidate_parent[0], "--to", item, "--summary")
            if source_patch != candidate_patch:
                raise PrfDevError("interrupted unmarked commit does not match the next selected source patch")
            marker = f"PRF cycle replay source: {source_commit}"
            description = repo.jj("log", "--no-graph", "-r", source_commit, "-T", "description")
            described = subprocess.run(["jj", "-R", str(destination), "describe", "-r", "@",
                "-m", (description + "\\n\\n" if description else "") + marker],
                cwd=destination, text=True, capture_output=True, check=False)
            if described.returncode:
                raise PrfDevError("could not recover interrupted replay identity: "
                                  + (described.stderr.strip() or described.stdout.strip()))
            item = assembled.resolve("@")
            chain[index] = item
            commit = item
            desc = assembled.jj("log", "--no-graph", "-r", item, "-T", "description")
            found = re.search(r"PRF cycle replay source: ([0-9a-f]{40})", desc)
            if not found or found.group(1) != source_commit:
                raise PrfDevError("interrupted replay marker did not persist")
        marked_sources.append(found.group(1))
    if marked_sources != expected_sources[:len(marked_sources)]:
        raise PrfDevError("assembly workspace replay chain differs from the selected plan")
    for source_item in result["replay_plan"]:
        for source in source_item["commits"]:
            source_commit = source["source_commit"]
            marker = f"PRF cycle replay source: {source_commit}"
            match = [item for item in chain if marker in assembled.jj(
                "log", "--no-graph", "-r", item, "-T", "description")]
            if len(match) > 1:
                raise PrfDevError("ambiguous interrupted replay; preserve the workspace for inspection")
            if match:
                replay_commit = match[0]
            else:
                source_parents = repo.parents(source_commit)
                if len(source_parents) != 1:
                    raise PrfDevError("selected source commit no longer has one parent")
                source_patch = repo.jj("diff", "--from", source_parents[0], "--to", source_commit, "--summary")
                pending = state.get("pending_replay")
                if pending is not None:
                    if (pending.get("source_commit") != source_commit
                            or pending.get("parent_commit") != commit
                            or pending.get("source_patch_summary") != source_patch):
                        raise PrfDevError("interrupted replay checkpoint does not match the next planned source")
                    children_before = set(pending.get("children_before", []))
                else:
                    children_before = set(assembled.jj("log", "--no-graph", "-r", f"children({commit})", "-T",
                        'commit_id ++ "\\n"').splitlines())
                    state["pending_replay"] = {"source_commit": source_commit,
                        "parent_commit": commit, "source_patch_summary": source_patch,
                        "children_before": sorted(children_before)}
                    persist_preparing_state()
                children_after = set(assembled.jj("log", "--no-graph", "-r", f"children({commit})", "-T",
                    'commit_id ++ "\\n"').splitlines())
                new_children = sorted(children_after - children_before)
                interrupted = [item for item in new_children if item and assembled.parents(item) == [commit]
                    and assembled.jj("diff", "--from", commit, "--to", item, "--summary") == source_patch]
                if len(new_children) > 1 or (new_children and len(interrupted) != 1):
                    raise PrfDevError("ambiguous interrupted replay; preserve the workspace for inspection")
                if interrupted:
                    replay_commit = assembled.resolve(interrupted[0])
                else:
                    duplicated = subprocess.run(["jj", "-R", str(destination), "duplicate", "--onto", commit,
                        source["source_commit"]], cwd=destination, text=True, capture_output=True, check=False)
                    if duplicated.returncode:
                        raise PrfDevError("JJ could not replay selected commit: "
                                          + (duplicated.stderr.strip() or duplicated.stdout.strip()))
                    output_text = duplicated.stdout + duplicated.stderr
                    match_id = re.search(r"as [^ ]+ ([0-9a-f]{8,40})", output_text)
                    if not match_id:
                        raise PrfDevError("could not identify the new selectively replayed commit: " + output_text.strip())
                    replay_commit = assembled.resolve(match_id.group(1))
                if assembled.parents(replay_commit) != [commit]:
                    raise PrfDevError("selected replay did not produce a single-parent commit")
                description = repo.jj("log", "--no-graph", "-r", source_commit, "-T", "description")
                described = subprocess.run(["jj", "-R", str(destination), "describe", "-r", replay_commit,
                    "-m", (description + "\\n\\n" if description else "") + marker],
                    cwd=destination, text=True, capture_output=True, check=False)
                if described.returncode:
                    raise PrfDevError("could not bind replayed commit to its source identity")
                edit = subprocess.run(["jj", "-R", str(destination), "edit", replay_commit],
                    cwd=destination, text=True, capture_output=True, check=False)
                if edit.returncode:
                    raise PrfDevError("JJ could not select replayed commit in assembly workspace")
                chain.append(replay_commit)
            replayed.append({"source_commit": source["source_commit"], "source_tree": source["source_tree"],
                "replayed_commit": replay_commit, "replayed_tree": assembled.tree(replay_commit)})
            commit = replay_commit
            state["pending_replay"] = None
            state["commit"] = commit
            state["tree"] = assembled.tree(commit)
            state["parents"] = assembled.parents(commit)
            state["replayed_commits"] = replayed
            persist_preparing_state()
    tree = assembled.tree(commit)
    conflicted = assembled.conflict(commit)
    parents = assembled.parents(commit)
    if len(parents) != 1 or not assembled.is_ancestor(baseline, commit):
        raise PrfDevError("selective candidate is not a linear descendant of the pinned integration target")
    record = {"schema": "prf-dev.integration-cycle-assembly.v1",
        "status": "blocked-conflicts" if conflicted else "assembled",
        "plan": result, "workspace": str(destination), "workspace_name": workspace_name,
        "commit": commit, "tree": tree, "parents": parents, "replayed_commits": replayed,
        "conflicted": conflicted,
        "claim_boundary": "isolated merge candidate only; no validation, review, admission, promotion, or fleet sync"}
    _atomic_write_json(output, record)
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0 if not conflicted else 1


def cmd_candidate_cycle_check(args: argparse.Namespace) -> int:
    source = Path(args.assembly).expanduser()
    if source.is_symlink():
        raise PrfDevError("assembly record must not be a symlink")
    try:
        original_bytes = source.read_bytes()
        original = json.loads(original_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("--assembly must reference a valid cycle assembly record") from exc
    if (not isinstance(original, dict) or original.get("schema") != "prf-dev.integration-cycle-assembly.v1"
            or not isinstance(original.get("workspace"), str) or not isinstance(original.get("parents"), list)):
        raise PrfDevError("assembly record does not match the cross-lane assembly contract")
    output = Path(args.output).expanduser()
    if output.exists() or output.is_symlink():
        raise PrfDevError("cycle check output already exists; preserve the existing evidence")
    workspace = Path(original["workspace"]).expanduser()
    if workspace.is_symlink() or not (workspace / ".jj").exists():
        raise PrfDevError("assembly workspace is missing or unsafe")
    if (output.parent.resolve() / output.name) == workspace.resolve() or workspace.resolve() in (output.parent.resolve() / output.name).parents:
        raise PrfDevError("cycle check record must be stored outside the assembly workspace")
    try:
        result = subprocess.run(["jj", "-R", str(workspace), "status"], cwd=workspace,
                                text=True, capture_output=True, check=False)
    except OSError as exc:
        raise PrfDevError(f"cannot inspect assembly workspace: {exc}") from exc
    if result.returncode:
        raise PrfDevError("JJ could not inspect the assembly workspace: " + (result.stderr.strip() or result.stdout.strip()))
    assembled = JJRepository(workspace)
    commit = assembled.resolve("@")
    parents_text = assembled.jj("log", "--no-graph", "-r", original.get("commit", "@"), "-T",
        'parents.map(|p| p.commit_id()).join("\\n")')
    parents = sorted(parents_text.splitlines())
    expected = sorted(set(original["parents"]))
    if parents != expected:
        raise PrfDevError("recorded candidate parent identities changed; preserve and reconcile the workspace")
    if not assembled.is_ancestor(original.get("commit", ""), commit):
        raise PrfDevError("assembly workspace no longer descends from its recorded candidate")
    conflicted = assembled.conflict(commit)
    if conflicted:
        record = {"schema": "prf-dev.integration-cycle-assembly.v1", "status": "blocked-conflicts",
            "plan": original.get("plan"), "workspace": str(workspace),
            "workspace_name": original.get("workspace_name"), "commit": commit,
            "tree": assembled.tree(commit), "parents": parents, "conflicted": True,
            "supersedes_sha256": hashlib.sha256(original_bytes).hexdigest(),
            "claim_boundary": "conflicted isolated merge candidate; no validation, review, admission, promotion, or fleet sync"}
    else:
        record = {"schema": "prf-dev.integration-cycle-assembly.v1", "status": "assembled",
            "plan": original.get("plan"), "workspace": str(workspace),
            "workspace_name": original.get("workspace_name"), "commit": commit,
            "tree": assembled.tree(commit), "parents": parents, "conflicted": False,
            "supersedes_sha256": hashlib.sha256(original_bytes).hexdigest(),
            "claim_boundary": "isolated merge candidate only; no validation, review, admission, promotion, or fleet sync"}
    try:
        _atomic_write_json(output, record, create_only=True)
    except FileExistsError as exc:
        raise PrfDevError("cycle check output appeared concurrently; preserve it") from exc
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0 if not conflicted else 1


def cmd_candidate_cycle_record(args: argparse.Namespace) -> int:
    assembly_path = Path(args.assembly).expanduser()
    promotion_path = Path(args.promotion).expanduser()
    output = Path(args.output).expanduser()
    if any(path.is_symlink() or not path.is_file() for path in (assembly_path, promotion_path)):
        raise PrfDevError("assembly and promotion records must be regular non-symlink files")
    if output.is_symlink():
        raise PrfDevError("integration epoch output must not be a symlink")
    try:
        assembly_bytes = assembly_path.read_bytes()
        assembly = json.loads(assembly_bytes)
        promotion_bytes = promotion_path.read_bytes()
        promotion = json.loads(promotion_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise PrfDevError("assembly or promotion record is invalid JSON") from exc
    if (not isinstance(assembly, dict) or assembly.get("schema") != "prf-dev.integration-cycle-assembly.v1"
            or assembly.get("status") != "assembled" or assembly.get("conflicted") is not False):
        raise PrfDevError("epoch recording requires a conflict-free assembled candidate")
    repo = JJRepository(args.repo)
    verification = integration_verify(repo, promotion_path)
    source = promotion.get("source") or {}
    target_before = promotion.get("target_before") or {}
    plan = assembly.get("plan") or {}
    baseline = ((plan.get("snapshots") or {}).get("integration") or {}).get("commit")
    if (source.get("commit") != assembly.get("commit") or source.get("tree") != assembly.get("tree")
            or target_before.get("commit") != baseline):
        raise PrfDevError("promotion does not bind the exact assembled candidate and integration baseline")
    lane_snapshots = plan.get("snapshots") or {}
    interactive_snapshot, symphony_snapshot = lane_snapshots.get("interactive"), lane_snapshots.get("symphony")
    if (not isinstance(baseline, str) or not isinstance(interactive_snapshot, dict)
            or not isinstance(symphony_snapshot, dict)
            or not isinstance(lane_snapshots.get("integration"), dict)
            or not isinstance(interactive_snapshot.get("commit"), str)
            or not isinstance(symphony_snapshot.get("commit"), str)):
        raise PrfDevError("assembly record lacks exact lane snapshot identities")
    parents_text = repo.jj("log", "--no-graph", "-r", assembly["commit"], "-T",
        'parents.map(|p| p.commit_id()).join("\\n")')
    expected_parents = sorted(assembly.get("parents", []))
    if (sorted(parents_text.splitlines()) != expected_parents
            or not repo.is_ancestor(baseline, assembly["commit"])
            or repo.tree(assembly["commit"]) != assembly["tree"]):
        raise PrfDevError("promotion source no longer matches the recorded selective assembly lineage/tree")
    for snapshot in (lane_snapshots["integration"], interactive_snapshot, symphony_snapshot):
        if snapshot.get("tree") != repo.tree(snapshot.get("commit", "")):
            raise PrfDevError("recorded integration/lane snapshot tree does not match its commit")
    ledger_path = Path(args.ledger).expanduser()
    rows = list_dispositions(ledger_path)
    planned_digest = plan.get("disposition_ledger_sha256")
    prefix_length = None
    for length in range(len(rows) + 1):
        digest = hashlib.sha256(json.dumps(rows[:length], sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode()).hexdigest()
        if digest == planned_digest:
            prefix_length = length
            break
    if prefix_length is None:
        raise PrfDevError("disposition ledger does not contain the exact digest-bound assembly snapshot")
    initial_rows = rows[:prefix_length]
    later_rows = rows[prefix_length:]
    initial_latest = latest_dispositions(initial_rows)
    replayed = assembly.get("replayed_commits")
    if not isinstance(replayed, list) or not replayed:
        raise PrfDevError("assembly record has no selected replay map")
    selected_sources: dict[str, dict[str, Any]] = {}
    for item in replayed:
        if not isinstance(item, dict):
            raise PrfDevError("assembly replay map is malformed")
        source_commit = item.get("source_commit")
        if not isinstance(source_commit, str) or source_commit in selected_sources:
            raise PrfDevError("assembly replay map has a missing or duplicate source commit")
        matches = [(lane, event) for (lane, commit), event in initial_latest.items() if commit == source_commit]
        if len(matches) != 1:
            raise PrfDevError(f"assembly source has no unique ledger disposition: {source_commit}")
        lane, event = matches[0]
        if (event.get("status") != "INCLUDE" or event.get("tree") != item.get("source_tree")
                or event.get("patch_sha256") != repo.patch_digest(source_commit)
                or event.get("candidate_id") not in set(plan.get("selected_candidate_ids", []))):
            raise PrfDevError(f"assembly source was not included by the pinned ledger: {source_commit}")
        selected_sources[source_commit] = {"lane": lane, **item}
    for row in later_rows:
        event = row["event"]
        expected = selected_sources.get(event["commit"])
        if (not expected or event["status"] != "INTEGRATED"
                or event.get("integrated_as_commit") != expected.get("replayed_commit")
                or event.get("integrated_as_tree") != expected.get("replayed_tree")):
            raise PrfDevError("post-assembly ledger entries are not the expected integration transitions")
    latest = latest_dispositions(rows)
    for source_commit, item in selected_sources.items():
        current = latest.get((item["lane"], source_commit))
        if current is None:
            raise PrfDevError(f"selected source is absent from the current disposition ledger: {source_commit}")
        if current["status"] == "INTEGRATED":
            if (current.get("integrated_as_commit") != item.get("replayed_commit")
                    or current.get("integrated_as_tree") != item.get("replayed_tree")):
                raise PrfDevError(f"selected source was integrated with a different replay mapping: {source_commit}")
        elif current["status"] != "INCLUDE":
            raise PrfDevError(f"selected source has an unexpected disposition after assembly: {source_commit}")
    integrated_sources = [{"lane": item["lane"], "source_commit": source_commit,
        "source_tree": item["source_tree"], "replayed_commit": item["replayed_commit"],
        "replayed_tree": item["replayed_tree"]}
        for source_commit, item in sorted(selected_sources.items())]
    record = {"schema": "prf-dev.integration-epoch.v2", "status": "integrated",
        "integration_base_commit": baseline,
        "selected_candidates": plan.get("selected_candidate_ids", []),
        "disposition_ledger_sha256": planned_digest,
        "integrated_sources": integrated_sources,
        "lane_snapshots": {lane: (plan.get("snapshots") or {}).get(lane)
                           for lane in ("interactive", "symphony")},
        "assembly": {"ref": str(assembly_path.resolve()),
                     "sha256": hashlib.sha256(assembly_bytes).hexdigest(),
                     "commit": assembly["commit"], "tree": assembly["tree"]},
        "promotion": {"ref": str(promotion_path.resolve()),
                      "sha256": hashlib.sha256(promotion_bytes).hexdigest(),
                      "verification": verification},
        "fleet_sync": "deferred",
        "claim_boundary": "records a verified integration promotion and idempotently marks included source commits integrated; no further ref mutation"}
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = output.parent.resolve() / output.name
    encoded = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()
    current_ledger_sha256 = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()
    fd, temp_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".tmp", dir=output.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, output)
        except FileExistsError:
            try:
                existing = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise PrfDevError("existing integration epoch is unreadable; preserve it") from exc
            stable_existing = json.loads(json.dumps(existing))
            stable_record = json.loads(json.dumps(record))
            completed_ledger_digest = stable_existing.pop("disposition_ledger_sha256_after", None)
            if completed_ledger_digest is not None and completed_ledger_digest != current_ledger_sha256:
                raise PrfDevError("existing integration epoch completion digest does not match the current ledger")
            if isinstance(stable_existing.get("promotion"), dict):
                stable_existing["promotion"].pop("verification", None)
            stable_record["promotion"].pop("verification", None)
            if stable_existing != stable_record:
                raise PrfDevError("existing integration epoch belongs to a different cycle")
        dir_fd = os.open(output.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    # Append the ledger transitions after the immutable epoch exists. A retry
    # can safely resume here if interruption occurs partway through the loop.
    for source_commit, item in selected_sources.items():
        current = latest_dispositions(list_dispositions(ledger_path)).get((item["lane"], source_commit))
        if current and current.get("status") == "INTEGRATED":
            continue
        record_disposition(ledger_path, repo, lane=item["lane"], commit=source_commit,
            status="INTEGRATED", issue_refs=list(initial_latest[(item["lane"], source_commit)].get("issue_refs", [])),
            reason=f"included by verified integration promotion {source.get('commit')}",
            integrated_as_commit=item.get("replayed_commit"),
            integration_ref="integration")
    final_ledger = list_dispositions(ledger_path)
    final_latest = latest_dispositions(final_ledger)
    for source_commit, item in selected_sources.items():
        current = final_latest[(item["lane"], source_commit)]
        if (current.get("status") != "INTEGRATED"
                or current.get("integrated_as_commit") != item.get("replayed_commit")
                or current.get("integrated_as_tree") != item.get("replayed_tree")):
            raise PrfDevError("integration epoch was written, but ledger completion needs recovery")
    final_record = json.loads(output.read_text(encoding="utf-8"))
    final_digest = hashlib.sha256(json.dumps(final_ledger, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()
    if final_record.get("disposition_ledger_sha256_after") == final_digest:
        print(json.dumps(final_record, indent=2, sort_keys=True))
        return 0
    final_record["disposition_ledger_sha256_after"] = final_digest
    # The final ledger digest is written as a separate completion marker so a
    # crash before this update is recoverable from the immutable epoch payload.
    fd, temp_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".complete.tmp", dir=output.parent)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(final_record, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp_name, output)
    dir_fd = os.open(output.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


def cmd_candidate_admit(args: argparse.Namespace) -> int:
    value = register_lane_admission(args.registry, JJRepository(args.repo),
        candidate_id=args.candidate_id, lane_ref=args.lane_ref, receipt_path=args.receipt,
        submission_path=args.submission, review_path=args.review,
        trust_policy_path=args.trust_policy)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_candidate_disposition_record(args: argparse.Namespace) -> int:
    value = record_disposition(args.ledger, JJRepository(args.repo), lane=args.lane,
        commit=args.commit, status=args.status, issue_refs=args.issue_refs,
        reason=args.reason, candidate_id=args.candidate_id,
        integrated_as_commit=args.integrated_as_commit,
        superseded_by_commit=args.superseded_by_commit,
        integration_ref=args.integration_ref)
    print(json.dumps(value, indent=2, sort_keys=True))
    return 0


def cmd_candidate_disposition_list(args: argparse.Namespace) -> int:
    print(json.dumps({"schema": "prf-dev.commit-disposition-ledger.v1",
                      "entries": list_dispositions(args.ledger)}, indent=2, sort_keys=True))
    return 0


def _check_routine_record(path: Path, kind: str) -> None:
    schema = _load_json(SCHEMA_DIR / "routine-records.v1.json")
    _validate_schema_value(_load_json(path), schema["$defs"][kind], f"routine {kind}", schema)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prf-dev", description="Reproducible, inspectable PRF workflows across repositories")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="check environment suitability without changing repositories")
    doctor.add_argument("--profile", choices=["core", "evm", "proving"], default="core")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=cmd_doctor)
    init = sub.add_parser("init", help="create private local configuration and XDG state/cache directories")
    init.add_argument("--workspace-root")
    init.set_defaults(func=cmd_init)
    mode = sub.add_parser("mode", help="inspect or select the local development policy mode")
    mode_sub = mode.add_subparsers(dest="mode_command", required=True)
    mode_show = mode_sub.add_parser("show", help="show the effective local development mode")
    mode_show.set_defaults(func=cmd_mode)
    mode_set = mode_sub.add_parser("set", help="select a policy mode for this local environment")
    mode_set.add_argument("mode", choices=["developer", "collaborative", "autonomous"])
    mode_set.set_defaults(func=cmd_mode)
    dev_merge = sub.add_parser("merge", help="merge a candidate into integration-dev with explicit qualification deferral")
    dev_merge.add_argument("--repo", required=True, help="PRF JJ workspace containing integration-dev and the source ref")
    dev_merge.add_argument("--workspace", help="dedicated integration-dev workspace directory (default: /home/user/Code/.workspaces/integration-dev)")
    dev_merge.add_argument("--source-ref", default="@", help="completed source commit/ref (default: current JJ working-copy commit)")
    dev_merge.add_argument("--skip-qualification", action="store_true", required=True,
                           help="explicitly defer qualification for this development merge")
    dev_merge.add_argument("--developer-override", action="store_true", required=True,
                           help="authorize this deferral under the local developer-mode policy")
    dev_merge.add_argument("--reason", default="incremental-development",
                           help="recorded reason for the developer-authorized deferral")
    dev_merge.set_defaults(func=cmd_developer_merge)
    snapshot = sub.add_parser("snapshot", help="record exact cross-repository inputs")
    snapshot.add_argument("--profile", choices=["core", "evm", "proving"], default="core")
    snapshot.add_argument("--strict", action="store_true", help="reject missing or dirty source checkouts")
    snapshot.add_argument("--output")
    snapshot.set_defaults(func=cmd_snapshot)
    reproduce = sub.add_parser("reproduce", help="re-run a pinned example in an isolated OCI container")
    reproduce.add_argument("case")
    reproduce.add_argument("--isolated", action="store_true", required=True)
    reproduce.set_defaults(func=cmd_reproduce)
    verify = sub.add_parser("verify", help="offline, non-executing evidence verification")
    verify.add_argument("artifact")
    verify.add_argument("--offline", action="store_true", required=True)
    verify.add_argument("--trust-policy")
    verify.add_argument("--output", help="write the versioned verification report to a new file")
    verify.set_defaults(func=cmd_verify)
    repair = sub.add_parser("repair", help="sign and verify protected-history repair evidence")
    repair_sub = repair.add_subparsers(dest="repair_command", required=True)
    repair_sign = repair_sub.add_parser("sign", help="sign a repair record or add one governance approval")
    repair_sign.add_argument("--kind", required=True,
        choices=["authorization", "execution", "review", "governance-approval",
                 "publication-authorization"])
    repair_sign.add_argument("--record", required=True, help="unsigned JSON record")
    repair_sign.add_argument("--signer", required=True, help="principal name from external trust policy")
    repair_sign.add_argument("--key", required=True, help="OpenSSH Ed25519 private key path")
    repair_sign.add_argument("--output", required=True, help="new signed record path")
    repair_sign.set_defaults(func=cmd_repair_sign)
    repair_preflight = repair_sub.add_parser("preflight", help="verify prior authorization and exact current source state")
    repair_preflight.add_argument("--repo", required=True, help="local source checkout")
    repair_preflight.add_argument("--authorization", required=True, help="signed repair-authorization.v1 record")
    repair_preflight.add_argument("--snapshot", required=True, help="verified workspace-snapshot.v1 record")
    repair_preflight.add_argument("--trust-policy", required=True, help="independently supplied trust policy")
    repair_preflight.set_defaults(func=cmd_repair_preflight)
    repair_publish = repair_sub.add_parser("publish", help="publish one protected ref under a signed lease authorization")
    repair_publish.add_argument("--repo", required=True)
    repair_publish.add_argument("--authorization", required=True)
    repair_publish.add_argument("--snapshot", required=True)
    repair_publish.add_argument("--trust-policy", required=True)
    repair_publish.add_argument("--signer", required=True, help="trusted publication executor principal")
    repair_publish.add_argument("--key", required=True, help="OpenSSH Ed25519 executor key")
    repair_publish.add_argument("--receipt", required=True, help="publication-receipt.v1.json output in the authorization bundle")
    repair_publish.set_defaults(func=cmd_repair_publish)
    repair_publish_verify = repair_sub.add_parser("verify-publication", help="verify signed publication authorization and receipt")
    repair_publish_verify.add_argument("--bundle", required=True)
    repair_publish_verify.add_argument("--trust-policy", required=True)
    repair_publish_verify.set_defaults(func=cmd_repair_verify_publication)
    integration = sub.add_parser("integration", help="qualify and promote reviewed staging candidates into integration")
    integration_sub = integration.add_subparsers(dest="integration_command", required=True)
    preflight = integration_sub.add_parser("preflight", help="read-only staging-to-integration qualification")
    preflight.add_argument("--repo", required=True, help="PRF JJ workspace path")
    preflight.add_argument("--source-ref", default="agent-c-staging")
    preflight.add_argument("--target-ref", default="integration")
    preflight.add_argument("--main-ref", default="main@origin", help="remote-tracking published main bookmark to fetch and require as an integration ancestor")
    preflight.add_argument("--main-recovery", action="store_true",
                           help="exceptional divergence repair: require both main and integration target as candidate ancestors")
    preflight.add_argument("--staging-refs", nargs="+",
                           help="staging streams covered by the workspace-lineage audit (default: agent-c-staging symphony-staging)")
    preflight.add_argument("--admission-record", required=True, help="review/staging/validation evidence JSON")
    preflight.add_argument("--stability-report", required=True,
                           help="successful fresh quiet-window report for all staging refs")
    preflight.add_argument("--cycle-assembly", help="exact selective cycle assembly record")
    preflight.add_argument("--disposition-ledger", help="digest-chained cycle disposition ledger")
    preflight.add_argument("--output", help="write the deterministic report outside the repository")
    preflight.set_defaults(func=cmd_integration_preflight)
    audit = integration_sub.add_parser("audit-workspaces", help="find committed agent changes not in staging or integration")
    audit.add_argument("--repo", required=True, help="PRF JJ workspace path")
    audit.add_argument("--staging-ref", help="legacy single staging ref; use --staging-refs for multiple streams")
    audit.add_argument("--staging-refs", nargs="+",
                       help="staging streams covered by the workspace-lineage audit (default: agent-c-staging symphony-staging)")
    audit.add_argument("--integration-ref", default="integration")
    audit.add_argument("--output", help="write the deterministic report outside the repository")
    audit.set_defaults(func=cmd_integration_audit_workspaces)
    stability = integration_sub.add_parser("stability", help="check whether protected staging tips stayed unchanged over a review window")
    stability_sub = stability.add_subparsers(dest="stability_command", required=True)
    stability_snapshot = stability_sub.add_parser("snapshot", help="record current staging bookmark commits and trees before review")
    stability_snapshot.add_argument("--repo", required=True, help="PRF JJ workspace path")
    stability_snapshot.add_argument("--staging-refs", nargs="+",
                                    help="staging refs to observe (default: agent-c-staging symphony-staging)")
    stability_snapshot.add_argument("--output", required=True, help="new snapshot path outside the repository")
    stability_snapshot.set_defaults(func=cmd_integration_stability_snapshot)
    stability_check = stability_sub.add_parser("check", help="verify staging refs still match a prior snapshot after a quiet interval")
    stability_check.add_argument("--repo", required=True, help="PRF JJ workspace path")
    stability_check.add_argument("--snapshot", required=True, help="snapshot captured before review and qualification")
    stability_check.add_argument("--min-stable-seconds", type=int, default=600,
                                 help="minimum unchanged interval (default: 600 seconds)")
    stability_check.add_argument("--output", required=True, help="stability report path outside the repository")
    stability_check.set_defaults(func=cmd_integration_stability_check)
    promote_cmd = integration_sub.add_parser("promote", help="fast-forward integration to a qualified staging candidate")
    promote_cmd.add_argument("--repo", required=True)
    promote_cmd.add_argument("--preflight-report", required=True)
    promote_cmd.add_argument("--preflight-sha256", required=True)
    promote_cmd.add_argument("--admission-record", required=True)
    promote_cmd.add_argument("--staging-refs", nargs="+",
                             help="staging streams covered by fresh lineage preflight (default: agent-c-staging symphony-staging)")
    promote_cmd.add_argument("--record", required=True, help="new durable promotion record path outside the repository")
    promote_cmd.add_argument("--cycle-assembly", help="exact selective cycle assembly record")
    promote_cmd.add_argument("--disposition-ledger", help="digest-chained cycle disposition ledger")
    promote_cmd.add_argument("--repository-id", required=True)
    promote_cmd.add_argument("--agent-trust-policy", required=True)
    promote_cmd.add_argument("--agent-auth-state", required=True)
    promote_cmd.add_argument("--agent-auth-response", required=True)
    promote_cmd.add_argument("--output")
    promote_cmd.set_defaults(func=cmd_integration_promote)
    verify_cmd = integration_sub.add_parser("verify", help="verify a recorded integration promotion")
    verify_cmd.add_argument("--repo", required=True)
    verify_cmd.add_argument("--record", required=True)
    verify_cmd.add_argument("--output")
    verify_cmd.set_defaults(func=cmd_integration_verify)
    sync_cmd = integration_sub.add_parser("sync-main", help="fast-forward integration to already-published main when safe")
    sync_cmd.add_argument("--repo", required=True)
    sync_cmd.add_argument("--integration-ref", default="integration")
    sync_cmd.add_argument("--main-ref", default="main@origin")
    sync_cmd.add_argument("--output")
    sync_cmd.set_defaults(func=cmd_integration_sync_main)
    trigger_cmd = integration_sub.add_parser(
        "trigger",
        help="one-shot promotion; may move the integration bookmark when all checks pass",
    )
    trigger_cmd.add_argument(
        "--repo",
        required=True,
        help="JJ workspace containing the source and target bookmarks; this command can move the target",
    )
    trigger_cmd.add_argument("--source-ref", default="agent-c-staging")
    trigger_cmd.add_argument("--target-ref", default="integration")
    trigger_cmd.add_argument("--review-decision", required=True)
    trigger_cmd.add_argument("--staging-receipt", required=True)
    trigger_cmd.add_argument("--issue", required=True)
    trigger_cmd.add_argument("--reviewer", required=True)
    trigger_cmd.add_argument("--records-dir", required=True, help="auditable records directory outside the checkout")
    trigger_cmd.add_argument("--stability-report", required=True,
                             help="successful fresh quiet-window report for all staging refs")
    trigger_cmd.add_argument("--repository-id", required=True)
    trigger_cmd.add_argument("--agent-trust-policy", required=True, help="independently managed age-recipient policy")
    trigger_cmd.add_argument("--agent-auth-state", required=True, help="controller-only one-use challenge state")
    trigger_cmd.add_argument("--agent-auth-response", required=True, help="decrypted challenge response from agent-c-staging")
    trigger_cmd.set_defaults(func=cmd_integration_trigger)
    routine = sub.add_parser("routine", help="signed workflow attestations and interactive agent authentication")
    rs = routine.add_subparsers(dest="routine_command", required=True)
    submit = rs.add_parser("submit")
    for name in ("repo", "repository-id", "issue", "base-ref", "candidate-ref", "signer", "key", "evidence", "trust-policy", "output"):
        submit.add_argument("--" + name, required=True)
    submit.set_defaults(func=cmd_routine_submit)
    review_cmd = rs.add_parser("review")
    review_cmd.add_argument("--submission", required=True); review_cmd.add_argument("--verdict", choices=["approved", "rejected"], required=True)
    for name in ("signer", "key", "evidence", "trust-policy", "output"):
        review_cmd.add_argument("--" + name, required=True)
    review_cmd.set_defaults(func=cmd_routine_review)
    stage_cmd = rs.add_parser("stage")
    for name in ("repo", "submission", "review", "staging-base-ref", "staged-ref", "signer", "key", "trust-policy", "output"):
        stage_cmd.add_argument("--" + name, required=True)
    stage_cmd.add_argument("--execution-receipts", help="JSON array of digest-bound isolated execution receipts")
    stage_cmd.add_argument("--execution-waiver", help="signed exception evidence for a specifically authorized qualification waiver")
    stage_cmd.set_defaults(func=cmd_routine_stage)
    verify_cmd = rs.add_parser("verify")
    for name in ("repo", "repository-id", "issue", "candidate-ref", "staging-ref", "submission", "review", "staging-receipt", "trust-policy"):
        verify_cmd.add_argument("--" + name, required=True)
    verify_cmd.set_defaults(func=cmd_routine_verify)
    auth_cmd = rs.add_parser("agent-challenge", help="encrypt a fresh scoped challenge to a registered age identity")
    for name in ("repo", "repository-id", "workspace-id", "trust-policy", "challenge-file", "state-file"):
        auth_cmd.add_argument("--" + name, required=True)
    auth_cmd.add_argument("--ref", default="@")
    auth_cmd.add_argument("--target-ref", help="promotion target bookmark to bind for integration-promoter challenges")
    auth_cmd.add_argument("--ttl-seconds", type=int, default=90)
    auth_cmd.add_argument("--role", choices=["interactive-agent", "integration-promoter"], default="interactive-agent")
    auth_cmd.set_defaults(func=cmd_agent_challenge)
    auth_verify_cmd = rs.add_parser("agent-verify", help="verify and consume a decrypted agent challenge response")
    for name in ("repo", "repository-id", "workspace-id", "trust-policy", "state-file", "response-file"):
        auth_verify_cmd.add_argument("--" + name, required=True)
    auth_verify_cmd.add_argument("--ref", default="@")
    auth_verify_cmd.add_argument("--target-ref")
    auth_verify_cmd.add_argument("--role", choices=["interactive-agent", "integration-promoter"], default="interactive-agent")
    auth_verify_cmd.set_defaults(func=cmd_agent_verify)
    candidate = sub.add_parser("candidate", help="shared exact-source candidate inventory (not staging admission)")
    candidate_sub = candidate.add_subparsers(dest="candidate_command", required=True)
    candidate_capture = candidate_sub.add_parser("capture", help="write a submission from explicit JJ refs")
    candidate_capture.add_argument("--repo", required=True)
    candidate_capture.add_argument("--lane", required=True, choices=["interactive", "symphony"])
    candidate_capture.add_argument("--repository-id", required=True)
    candidate_capture.add_argument("--workspace-id", required=True)
    candidate_capture.add_argument("--source-ref", required=True)
    candidate_capture.add_argument("--integration-base-ref", required=True)
    candidate_capture.add_argument("--lane-base-ref", required=True)
    candidate_capture.add_argument("--issue-refs", nargs="*", default=[])
    candidate_capture.add_argument("--scope", required=True)
    candidate_capture.add_argument("--dependencies", nargs="*", default=[])
    candidate_capture.add_argument("--evidence-refs", nargs="*", default=[])
    candidate_capture.add_argument("--output", required=True)
    candidate_capture.set_defaults(func=cmd_candidate_capture)
    candidate_register = candidate_sub.add_parser("register", help="idempotently register an immutable lane submission")
    candidate_register.add_argument("--repo", required=True, help="JJ repository that can resolve the submitted commits")
    candidate_register.add_argument("--registry", required=True, help="private or shared append-only registry JSONL path")
    candidate_register.add_argument("--submission", required=True, help="candidate-submission.v1 JSON")
    candidate_register.set_defaults(func=cmd_candidate_register)
    candidate_list = candidate_sub.add_parser("list", help="verify and list registered candidates")
    candidate_list.add_argument("--registry", required=True)
    candidate_list.set_defaults(func=cmd_candidate_list)
    candidate_plan = candidate_sub.add_parser("plan", help="compute dependency-closed selection by candidate ID")
    candidate_plan.add_argument("--registry", required=True)
    candidate_plan.add_argument("--candidate-ids", nargs="+", required=True)
    candidate_plan.set_defaults(func=cmd_candidate_plan)
    candidate_admit = candidate_sub.add_parser("admit", help="bind an existing lane staging receipt to a registered candidate")
    candidate_admit.add_argument("--repo", required=True)
    candidate_admit.add_argument("--registry", required=True)
    candidate_admit.add_argument("--candidate-id", required=True)
    candidate_admit.add_argument("--lane-ref", required=True)
    candidate_admit.add_argument("--receipt", required=True,
        help="signed routine staging receipt for interactive candidates or Symphony staging receipt JSON")
    candidate_admit.add_argument("--submission", help="signed routine submission (interactive lane)")
    candidate_admit.add_argument("--review", help="signed routine review (interactive lane)")
    candidate_admit.add_argument("--trust-policy", help="independently managed routine trust policy (interactive lane)")
    candidate_admit.set_defaults(func=cmd_candidate_admit)
    disposition_parent = candidate_sub.add_parser("disposition", help="digest-bound per-commit decisions")
    disposition_sub = disposition_parent.add_subparsers(dest="disposition_command", required=True)
    disposition_record = disposition_sub.add_parser("record", help="append a digest-bound commit disposition")
    disposition_record.add_argument("--repo", required=True)
    disposition_record.add_argument("--ledger", required=True)
    disposition_record.add_argument("--lane", choices=["interactive", "symphony"], required=True)
    disposition_record.add_argument("--commit", required=True)
    disposition_record.add_argument("--status", choices=["INCLUDE", "HOLD", "EXCLUDE", "INTEGRATED", "SUPERSEDED"], required=True)
    disposition_record.add_argument("--issue-refs", nargs="*", default=[])
    disposition_record.add_argument("--reason", required=True)
    disposition_record.add_argument("--candidate-id")
    disposition_record.add_argument("--integrated-as-commit")
    disposition_record.add_argument("--superseded-by-commit")
    disposition_record.add_argument("--integration-ref", default="integration")
    disposition_record.set_defaults(func=cmd_candidate_disposition_record)
    disposition_list = disposition_sub.add_parser("list", help="verify and list the disposition ledger")
    disposition_list.add_argument("--ledger", required=True)
    disposition_list.set_defaults(func=cmd_candidate_disposition_list)
    cycle_plan = candidate_sub.add_parser("cycle-plan", help="read-only cross-lane readiness check against pinned staging refs")
    cycle_plan.add_argument("--repo", required=True, help="JJ repository containing integration and both staging refs")
    cycle_plan.add_argument("--registry", required=True)
    cycle_plan.add_argument("--ledger", required=True, help="digest-chained commit disposition ledger")
    cycle_plan.add_argument("--candidate-ids", nargs="+", required=True)
    cycle_plan.add_argument("--integration-ref", default="integration")
    cycle_plan.add_argument("--interactive-ref", default="agent-c-staging")
    cycle_plan.add_argument("--symphony-ref", default="symphony-staging")
    cycle_plan.set_defaults(func=cmd_candidate_cycle_plan)
    cycle_assemble = candidate_sub.add_parser("cycle-assemble", help="assemble dependency-closed lane snapshots in an isolated JJ workspace")
    cycle_assemble.add_argument("--repo", required=True)
    cycle_assemble.add_argument("--registry", required=True)
    cycle_assemble.add_argument("--ledger", required=True, help="digest-chained commit disposition ledger")
    cycle_assemble.add_argument("--candidate-ids", nargs="+", required=True)
    cycle_assemble.add_argument("--workspace", required=True, help="new disposable workspace path outside the source checkout")
    cycle_assemble.add_argument("--output", required=True, help="new durable assembly record path")
    cycle_assemble.add_argument("--integration-ref", default="integration")
    cycle_assemble.add_argument("--interactive-ref", default="agent-c-staging")
    cycle_assemble.add_argument("--symphony-ref", default="symphony-staging")
    cycle_assemble.set_defaults(func=cmd_candidate_cycle_assemble)
    cycle_check = candidate_sub.add_parser("cycle-check", help="record the resolved tree after manual conflict reconciliation")
    cycle_check.add_argument("--assembly", required=True, help="prior immutable cycle assembly record")
    cycle_check.add_argument("--output", required=True, help="new immutable checked assembly record")
    cycle_check.set_defaults(func=cmd_candidate_cycle_check)
    cycle_record = candidate_sub.add_parser("cycle-record", help="link an assembled candidate to a verified promotion as an integration epoch")
    cycle_record.add_argument("--repo", required=True)
    cycle_record.add_argument("--assembly", required=True)
    cycle_record.add_argument("--promotion", required=True)
    cycle_record.add_argument("--ledger", required=True)
    cycle_record.add_argument("--output", required=True)
    cycle_record.set_defaults(func=cmd_candidate_cycle_record)
    return parser


def main() -> int:
    try:
        args = build_parser().parse_args()
        return args.func(args)
    except (PrfDevError, IntegrationError, RoutineError, AgentAuthError, CandidateRegistryError, DispositionError) as exc:
        print(f"prf-dev: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
