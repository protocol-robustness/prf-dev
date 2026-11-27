import json
import hashlib
import contextlib
import io
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
from unittest import mock
from typing import Any
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from prf_dev.candidates import (CandidateRegistryError, dependency_closed_selection,
                                capture, integration_cycle_plan, list_admissions, list_candidates, register,
                                register_lane_admission,
                                verify_candidate_objects)
from prf_dev import candidates as candidate_module
from prf_dev.dispositions import (DispositionError, latest_dispositions, list_dispositions,
                                  record_disposition, verify_cycle_ledger)


def candidate(*, lane="symphony", source="1", dependencies=None):
    return {
        "schema": "prf-dev.candidate-submission.v1",
        "lane": lane,
        "repository_id": "prf",
        "workspace_id": "agent-c-1",
        "source_commit": source * 40,
        "source_tree": "a" * 40,
        "integration_base_commit": "b" * 40,
        "integration_base_tree": "c" * 40,
        "lane_base_commit": "d" * 40,
        "lane_base_tree": "e" * 40,
        "dependencies": dependencies or [],
        "issue_refs": ["PRO-123"],
        "scope": "PRO-123: fixture",
        "evidence_refs": ["file:review.json"],
    }


def disposition(lane, commit, tree, status, candidate_id=None, *, reason="fixture"):
    return {"event": {"lane": lane, "commit": commit, "tree": tree,
        "patch_sha256": hashlib.sha256(commit.encode()).hexdigest(), "status": status,
        "issue_refs": ["PRO-123"], "reason": reason, "candidate_id": candidate_id,
        "integrated_as_commit": None, "integrated_as_tree": None,
        "superseded_by_commit": None, "superseded_by_tree": None}}


class CandidateRegistryTests(unittest.TestCase):
    def test_three_consecutive_cycles_keep_holds_and_skip_previously_integrated_commits(self):
        i0, a1, ap, b2, h3, c4, bp, cp = (value * 40 for value in "01234567")
        candidate_a, candidate_b, candidate_c, candidate_h = (value * 64 for value in "abcd")

        class Repo:
            refs = {"integration": i0, "agent-c-staging": a1, "symphony-staging": i0}
            parents_by_commit = {i0: [], a1: [i0], ap: [i0], b2: [a1], h3: [b2], c4: [i0],
                                 bp: [ap], cp: [bp]}
            trees = {i0: "0" * 40, a1: "1" * 40, ap: "1" * 40, b2: "2" * 40,
                     h3: "3" * 40, c4: "4" * 40, bp: "2" * 40, cp: "5" * 40}

            def resolve(self, ref): return self.refs[ref]
            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()
            def parents(self, commit): return self.parents_by_commit[commit]
            def conflict(self, commit): return False
            def is_empty(self, commit): return False
            def _ancestors(self, commit):
                result = {commit}
                for parent in self.parents_by_commit.get(commit, []):
                    result.update(self._ancestors(parent))
                return result
            def is_ancestor(self, ancestor, descendant): return ancestor in self._ancestors(descendant)
            def merge_bases(self, left, right):
                common = self._ancestors(left) & self._ancestors(right)
                return sorted(item for item in common if not any(item != other and self.is_ancestor(item, other) for other in common))
            def classify_ancestry(self, baseline, tip):
                if baseline == tip: return "equal"
                if self.is_ancestor(baseline, tip): return "ahead"
                if self.is_ancestor(tip, baseline): return "behind"
                return "diverged"
            def between(self, ancestor, descendant):
                remaining = self._ancestors(descendant) - self._ancestors(ancestor)
                return [item for item in (a1, b2, h3, c4, ap, bp, cp) if item in remaining]

        repo = Repo()

        def candidate_row(identity, lane, source, lane_base, dependencies=None):
            return {"candidate_id": identity, "candidate": {
                "schema": "prf-dev.candidate-submission.v1", "lane": lane,
                "repository_id": "prf", "workspace_id": f"fixture-{identity[0]}",
                "source_commit": source, "source_tree": repo.tree(source),
                "integration_base_commit": i0, "integration_base_tree": repo.tree(i0),
                "lane_base_commit": lane_base, "lane_base_tree": repo.tree(lane_base),
                "dependencies": dependencies or [], "issue_refs": ["PRO-123"],
                "scope": "repeat-cycle fixture", "evidence_refs": ["fixture-review"]}}

        candidates = {candidate_a: candidate_row(candidate_a, "interactive", a1, i0),
                      candidate_b: candidate_row(candidate_b, "interactive", b2, a1),
                      candidate_c: candidate_row(candidate_c, "symphony", c4, i0),
                      candidate_h: candidate_row(candidate_h, "interactive", h3, b2)}
        admissions = []
        with tempfile.TemporaryDirectory() as raw:
            def admit(identity, lane, source, staged):
                receipt = Path(raw) / f"{identity[0]}-{source[:4]}.json"
                receipt.write_text(json.dumps({"candidate": source, "staging": staged}))
                admissions.append({"admission": {"candidate_id": identity, "lane": lane,
                    "lane_ref": "agent-c-staging" if lane == "interactive" else "symphony-staging",
                    "candidate_commit": source, "candidate_tree": repo.tree(source),
                    "staging_commit": staged, "staging_tree": repo.tree(staged),
                    "receipt_ref": str(receipt), "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}})

            ledger: list[dict[str, Any]] = []
            def set_disposition(lane, commit, status, identity=None, integrated_as=None, reason="cycle fixture"):
                entry = record_disposition(Path(raw) / "ledger.jsonl", repo, lane=lane, commit=commit,
                    status=status, issue_refs=["PRO-123"], reason=reason, candidate_id=identity,
                    integrated_as_commit=integrated_as, recorded_at=len(ledger) + 1)
                if entry not in ledger:
                    ledger.append(entry)

            def plan(ids):
                return integration_cycle_plan(repo, list(candidates.values()), ids,
                    admission_rows=admissions, disposition_rows=ledger,
                    integration_ref="integration", interactive_ref="agent-c-staging",
                    symphony_ref="symphony-staging")

            # Cycle 1: one ready candidate, with the other lane equal to integration.
            admit(candidate_a, "interactive", a1, a1)
            set_disposition("interactive", a1, "INCLUDE", candidate_a)
            first = plan([candidate_a])
            self.assertEqual("ready-for-assembly", first["status"], first["blockers"])
            self.assertEqual({"interactive": [a1], "symphony": []}, first["selected_commits"])
            repo.refs["integration"] = ap
            set_disposition("interactive", a1, "INTEGRATED", integrated_as=ap, reason="cycle 1 promotion verified")

            # Cycle 2: both lanes contribute; H stays held and is not replayed.
            repo.refs["agent-c-staging"] = h3
            repo.refs["symphony-staging"] = c4
            admit(candidate_b, "interactive", b2, h3)
            admit(candidate_c, "symphony", c4, c4)
            set_disposition("interactive", b2, "INCLUDE", candidate_b)
            set_disposition("interactive", h3, "HOLD", reason="defer H to next cycle")
            set_disposition("symphony", c4, "INCLUDE", candidate_c)
            second = plan([candidate_b, candidate_c])
            self.assertEqual("ready-for-assembly", second["status"], second["blockers"])
            self.assertEqual({"interactive": [b2], "symphony": [c4]}, second["selected_commits"])
            self.assertIn(h3, [row["event"]["commit"] for row in ledger if row["event"]["status"] == "HOLD"])
            repo.refs["integration"] = cp
            set_disposition("interactive", b2, "INTEGRATED", integrated_as=bp, reason="cycle 2 promotion verified")
            set_disposition("symphony", c4, "INTEGRATED", integrated_as=cp, reason="cycle 2 promotion verified")

            # Cycle 3: the held commit is explicitly included; integrated source commits are skipped.
            admit(candidate_h, "interactive", h3, h3)
            set_disposition("interactive", h3, "INCLUDE", candidate_h, reason="release prior hold")
            third = plan([candidate_h])
            self.assertEqual("ready-for-assembly", third["status"], third["blockers"])
            self.assertEqual({"interactive": [h3], "symphony": []}, third["selected_commits"])

    def test_cycle_plan_rejects_patch_already_integrated_on_another_base(self):
        base, integration, staged, old_source, integrated_as = (value * 40 for value in "01234")
        candidate_id = "a" * 64

        class Repo:
            refs = {"integration": integration, "agent-c-staging": staged,
                    "symphony-staging": integration}
            trees = {base: "a" * 40, integration: "b" * 40, staged: "c" * 40,
                     old_source: "d" * 40, integrated_as: "e" * 40}
            parents_by_commit = {base: [], integration: [base], staged: [base],
                                 old_source: [base], integrated_as: [base]}

            def resolve(self, ref): return self.refs[ref]
            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit):
                if commit in {staged, old_source}:
                    return "f" * 64
                return hashlib.sha256(commit.encode()).hexdigest()
            def parents(self, commit): return self.parents_by_commit[commit]
            def conflict(self, commit): return False
            def is_empty(self, commit): return False
            def is_ancestor(self, ancestor, descendant):
                if ancestor == descendant:
                    return True
                return ancestor == base and descendant in {integration, staged, old_source, integrated_as}
            def merge_bases(self, left, right): return [base]
            def between(self, ancestor, descendant):
                return [staged] if ancestor == base and descendant == staged else []

        repo = Repo()
        row = {"candidate_id": candidate_id, "candidate": {
            "schema": "prf-dev.candidate-submission.v1", "lane": "interactive",
            "repository_id": "prf", "workspace_id": "fixture", "source_commit": staged,
            "source_tree": repo.tree(staged), "integration_base_commit": base,
            "integration_base_tree": repo.tree(base), "lane_base_commit": base,
            "lane_base_tree": repo.tree(base), "dependencies": [], "issue_refs": ["PRO-1"],
            "scope": "duplicate fixture", "evidence_refs": ["fixture-review"]}}
        with tempfile.TemporaryDirectory() as raw:
            receipt = Path(raw) / "receipt.json"
            receipt.write_text('{"ok":true}')
            admission = {"admission": {"candidate_id": candidate_id, "lane": "interactive",
                "lane_ref": "agent-c-staging", "candidate_commit": staged,
                "candidate_tree": repo.tree(staged), "staging_commit": staged,
                "receipt_ref": str(receipt),
                "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}}
            dispositions = [
                {"event": {"lane": "interactive", "commit": staged, "tree": repo.tree(staged),
                    "patch_sha256": repo.patch_digest(staged), "status": "INCLUDE",
                    "issue_refs": ["PRO-1"], "reason": "selected", "candidate_id": candidate_id,
                    "integrated_as_commit": None, "integrated_as_tree": None,
                    "superseded_by_commit": None, "superseded_by_tree": None}},
                {"event": {"lane": "symphony", "commit": old_source, "tree": repo.tree(old_source),
                    "patch_sha256": repo.patch_digest(old_source), "status": "INTEGRATED",
                    "issue_refs": ["PRO-1"], "reason": "previous cycle", "candidate_id": None,
                    "integrated_as_commit": integrated_as, "integrated_as_tree": repo.tree(integrated_as),
                    "superseded_by_commit": None, "superseded_by_tree": None}},
            ]
            result = integration_cycle_plan(repo, [row], [candidate_id],
                admission_rows=[admission], disposition_rows=dispositions,
                integration_ref="integration", interactive_ref="agent-c-staging",
                symphony_ref="symphony-staging")
        self.assertEqual("blocked", result["status"])
        self.assertTrue(any("already integrated patch" in item for item in result["blockers"]), result["blockers"])

    def test_cycle_plan_rejects_stale_superseded_replacement(self):
        base, integration, staged, source, replacement = (value * 40 for value in "01234")

        class Repo:
            refs = {"integration": integration, "agent-c-staging": staged,
                    "symphony-staging": integration}
            trees = {base: "a" * 40, integration: "b" * 40, staged: "c" * 40,
                     source: "d" * 40, replacement: "e" * 40}
            def resolve(self, ref): return self.refs[ref]
            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()
            def is_ancestor(self, ancestor, descendant):
                return ancestor == descendant or ancestor == base and descendant in {integration, staged}
            def merge_bases(self, left, right): return [base]
            def between(self, ancestor, descendant):
                return [source] if ancestor == base and descendant == staged else []
            def is_empty(self, commit): return False

        event = {"lane": "interactive", "commit": source, "tree": Repo.trees[source],
            "patch_sha256": Repo().patch_digest(source), "status": "SUPERSEDED", "issue_refs": ["PRO-4"],
            "reason": "replacement did not reach integration", "candidate_id": None,
            "integrated_as_commit": None, "integrated_as_tree": None,
            "superseded_by_commit": replacement, "superseded_by_tree": Repo.trees[replacement]}
        result = integration_cycle_plan(Repo(), [], [], admission_rows=[], disposition_rows=[{"event": event}],
            integration_ref="integration", interactive_ref="agent-c-staging", symphony_ref="symphony-staging")
        self.assertEqual("blocked", result["status"])
        self.assertTrue(any("SUPERSEDED replacement is stale" in item for item in result["blockers"]))

    def test_cycle_record_resumes_after_partial_ledger_transition(self):
        from types import SimpleNamespace
        import prf_dev.cli as cli_module

        base, source_a, source_b, replay_a, replay_b = (value * 40 for value in "01234")
        candidate_id = "a" * 64

        class Repo:
            root = Path("/fixture/repo")
            trees = {base: "a" * 40, source_a: "b" * 40, source_b: "c" * 40,
                     replay_a: "d" * 40, replay_b: "e" * 40}
            refs = {"integration": replay_b}

            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()
            def resolve(self, ref): return self.refs[ref]
            def parents(self, commit): return {replay_b: [replay_a]}.get(commit, [base])
            def is_ancestor(self, ancestor, descendant):
                ancestry = {replay_b: {replay_b, replay_a, base}, replay_a: {replay_a, base},
                    source_a: {source_a, base}, source_b: {source_b, source_a, base}, base: {base}}
                return ancestor in ancestry.get(descendant, {descendant})
            def jj(self, *args):
                if "parents.map" in args[-1]:
                    return replay_a
                raise AssertionError(args)

        repo = Repo()
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            ledger = directory / "ledger.jsonl"
            for commit in (source_a, source_b):
                record_disposition(ledger, repo, lane="interactive", commit=commit,
                    status="INCLUDE", issue_refs=["PRO-1"], reason="selected",
                    candidate_id=candidate_id, recorded_at=1 if commit == source_a else 2)
            initial_rows = list_dispositions(ledger)
            ledger_digest = hashlib.sha256(json.dumps(initial_rows, sort_keys=True,
                separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            assembly = {"schema": "prf-dev.integration-cycle-assembly.v1", "status": "assembled",
                "conflicted": False, "commit": replay_b, "tree": repo.tree(replay_b),
                "parents": [replay_a], "replayed_commits": [
                    {"source_commit": source_a, "source_tree": repo.tree(source_a),
                     "replayed_commit": replay_a, "replayed_tree": repo.tree(replay_a)},
                    {"source_commit": source_b, "source_tree": repo.tree(source_b),
                     "replayed_commit": replay_b, "replayed_tree": repo.tree(replay_b)}],
                "plan": {"snapshots": {
                    "integration": {"ref": "integration", "commit": base, "tree": repo.tree(base)},
                    "interactive": {"ref": "agent-c-staging", "commit": source_b, "tree": repo.tree(source_b)},
                    "symphony": {"ref": "symphony-staging", "commit": base, "tree": repo.tree(base)}},
                    "selected_candidate_ids": [candidate_id],
                    "disposition_ledger_sha256": ledger_digest}}
            assembly_path = directory / "assembly.json"
            assembly_path.write_text(json.dumps(assembly))
            promotion_path = directory / "promotion.json"
            promotion_path.write_text(json.dumps({"schema": "prf-dev.integration-promotion.v1",
                "status": "promoted", "repository": str(repo.root),
                "source": {"commit": replay_b, "tree": repo.tree(replay_b)},
                "target_before": {"commit": base}, "result": {"ref": "integration",
                    "commit": replay_b, "tree": repo.tree(replay_b)}}))
            output = directory / "epoch.json"
            args = SimpleNamespace(repo=str(repo.root), assembly=str(assembly_path),
                promotion=str(promotion_path), ledger=str(ledger), output=str(output))
            verification = {"schema": "prf-dev.integration-verification.v1", "status": "verified",
                "result": {"ref": "integration", "commit": replay_b, "tree": repo.tree(replay_b)}}
            real_record = cli_module.record_disposition
            calls = 0
            def interrupt_once(*call_args, **kwargs):
                nonlocal calls
                if kwargs.get("status") == "INTEGRATED":
                    calls += 1
                    if calls == 2:
                        raise OSError("simulated interruption")
                return real_record(*call_args, **kwargs)

            with mock.patch.object(cli_module, "JJRepository", return_value=repo), \
                 mock.patch.object(cli_module, "integration_verify", return_value=verification), \
                 mock.patch.object(cli_module, "record_disposition", side_effect=interrupt_once), \
                 contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(OSError):
                    cli_module.cmd_candidate_cycle_record(args)
            self.assertTrue(output.is_file())
            self.assertEqual(3, len(list_dispositions(ledger)))

            with mock.patch.object(cli_module, "JJRepository", return_value=repo), \
                 mock.patch.object(cli_module, "integration_verify", return_value=verification), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, cli_module.cmd_candidate_cycle_record(args))
                self.assertEqual(0, cli_module.cmd_candidate_cycle_record(args))
            final_rows = list_dispositions(ledger)
            self.assertEqual(4, len(final_rows))
            self.assertTrue(all(row["event"]["status"] == "INTEGRATED" for row in final_rows[-2:]))
            epoch = json.loads(output.read_text())
            self.assertEqual("prf-dev.integration-epoch.v2", epoch["schema"])
            self.assertEqual(hashlib.sha256(json.dumps(final_rows, sort_keys=True,
                separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
                epoch["disposition_ledger_sha256_after"])

    def test_disposition_ledger_is_tree_bound_idempotent_and_preserves_hold_transitions(self):
        class Repo:
            refs = {"integration": "3" * 40}
            trees = {"1" * 40: "a" * 40, "2" * 40: "b" * 40, "3" * 40: "c" * 40}
            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()
            def resolve(self, ref): return self.refs[ref]
            def is_ancestor(self, ancestor, descendant): return ancestor == descendant or ancestor == "3" * 40

        with tempfile.TemporaryDirectory() as raw:
            ledger = Path(raw) / "dispositions.jsonl"
            hold = record_disposition(ledger, Repo(), lane="interactive", commit="1" * 40,
                status="HOLD", issue_refs=["PRO-123"], reason="defer to later cycle", recorded_at=1)
            self.assertEqual(hold, record_disposition(ledger, Repo(), lane="interactive", commit="1" * 40,
                status="HOLD", issue_refs=["PRO-123"], reason="defer to later cycle", recorded_at=2))
            self.assertEqual(1, len(list_dispositions(ledger)))
            included = record_disposition(ledger, Repo(), lane="interactive", commit="1" * 40,
                status="INCLUDE", issue_refs=["PRO-123"], reason="selected in cycle 2",
                candidate_id="d" * 64, recorded_at=3)
            self.assertEqual(2, included["seq"])
            integrated = record_disposition(ledger, Repo(), lane="interactive", commit="1" * 40,
                status="INTEGRATED", issue_refs=["PRO-123"], reason="promotion verified",
                integrated_as_commit="3" * 40, recorded_at=4)
            self.assertEqual(3, integrated["seq"])
            with self.assertRaisesRegex(DispositionError, "invalid disposition transition"):
                record_disposition(ledger, Repo(), lane="interactive", commit="1" * 40,
                    status="INCLUDE", issue_refs=["PRO-123"], reason="duplicate re-application",
                    candidate_id="d" * 64, recorded_at=5)
            self.assertEqual("INTEGRATED", list_dispositions(ledger)[-1]["event"]["status"])

    def test_disposition_ledger_rejects_changed_tree_and_tampering(self):
        class Repo:
            def tree(self, commit): return "a" * 40
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()

        with tempfile.TemporaryDirectory() as raw:
            ledger = Path(raw) / "dispositions.jsonl"
            record_disposition(ledger, Repo(), lane="symphony", commit="1" * 40,
                status="EXCLUDE", issue_refs=["PRO-9"], reason="out of scope", recorded_at=1)
            changed = ledger.read_text().replace('"tree":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                                                   '"tree":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"')
            ledger.write_text(changed)
            with self.assertRaisesRegex(DispositionError, "digest is invalid"):
                list_dispositions(ledger)

    def test_capture_pins_source_and_both_baselines_by_commit_and_tree(self):
        class Repo:
            commits = {"candidate": "1" * 40, "integration": "b" * 40, "staging": "d" * 40}
            trees = {"1" * 40: "a" * 40, "b" * 40: "c" * 40, "d" * 40: "e" * 40}

            def resolve(self, ref):
                return self.commits[ref]

            def tree(self, commit):
                return self.trees[commit]

        record = capture(Repo(), lane="symphony", repository_id="prf", workspace_id="agent-c-1",
            source_ref="candidate", integration_base_ref="integration", lane_base_ref="staging",
            issue_refs=["PRO-123"], scope="test", dependencies=[], evidence_refs=[])
        self.assertEqual("a" * 40, record["source_tree"])
        self.assertEqual("b" * 40, record["integration_base_commit"])
        self.assertEqual("e" * 40, record["lane_base_tree"])

    def test_registered_commit_tree_pairs_are_resolved_from_repository(self):
        class Repo:
            def tree(self, commit):
                return {"1" * 40: "a" * 40, "b" * 40: "c" * 40, "d" * 40: "e" * 40}[commit]

        verify_candidate_objects(Repo(), candidate())
        changed = candidate()
        changed["source_tree"] = "f" * 40
        with self.assertRaisesRegex(CandidateRegistryError, "does not match"):
            verify_candidate_objects(Repo(), changed)

    def test_registration_is_durable_idempotent_and_dependency_closed(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "queue.jsonl"
            first = register(path, candidate(), recorded_at=10)
            self.assertEqual(first, register(path, candidate(), recorded_at=20))
            second_candidate = candidate(lane="interactive", source="2", dependencies=[first["candidate_id"]])
            second = register(path, second_candidate, recorded_at=30)
            self.assertEqual([first, second], list_candidates(path))
            plan = dependency_closed_selection([second, first], [second["candidate_id"]])
            self.assertEqual("dependency-closed", plan["status"])
            self.assertEqual([first["candidate_id"], second["candidate_id"]],
                             [row["candidate_id"] for row in plan["candidates"]])

    def test_unregistered_dependency_blocks_plan_and_corrupt_journal_fails_closed(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "queue.jsonl"
            dependent = register(path, candidate(dependencies=["f" * 64]), recorded_at=1)
            plan = dependency_closed_selection([dependent], [dependent["candidate_id"]])
            self.assertEqual("blocked", plan["status"])
            self.assertIn("no staging or integration readiness", plan["claim_boundary"])
            self.assertIn("missing dependency", plan["blockers"][0])
            row = register(path, candidate(), recorded_at=10)
            path.write_text(path.read_text() + json.dumps({"candidate_id": row["candidate_id"]}) + "\n")
            with self.assertRaisesRegex(CandidateRegistryError, "chain is invalid"):
                list_candidates(path)

    def test_plan_reports_missing_selected_candidate(self):
        result = dependency_closed_selection([], ["f" * 64])
        self.assertEqual("blocked", result["status"])
        self.assertIn("unknown candidate", result["blockers"][0])

    def test_cross_lane_cycle_requires_both_lane_ranges_to_be_fully_accounted(self):
        base, interactive_change, symphony_change = "b" * 40, "1" * 40, "2" * 40

        class Repo:
            refs = {"integration": base, "agent-c-staging": interactive_change,
                    "symphony-staging": symphony_change}
            trees = {base: "c" * 40, interactive_change: "a" * 40, symphony_change: "a" * 40}

            def resolve(self, ref): return self.refs[ref]
            def tree(self, commit): return self.trees[commit]
            def patch_digest(self, commit): return hashlib.sha256(commit.encode()).hexdigest()
            def is_ancestor(self, ancestor, descendant):
                return ancestor == base or ancestor == descendant
            def between(self, ancestor, descendant):
                return [] if ancestor == descendant else [descendant]

        first_candidate = candidate(lane="interactive", source="1")
        first_candidate["lane_base_commit"] = base
        first_candidate["lane_base_tree"] = "c" * 40
        first = {"candidate_id": "a" * 64, "candidate": first_candidate}
        second_candidate = candidate(lane="symphony", source="2")
        second_candidate["integration_base_commit"] = base
        second_candidate["lane_base_commit"] = base
        second_candidate["lane_base_tree"] = "c" * 40
        second = {"candidate_id": "b" * 64, "candidate": second_candidate}
        with tempfile.TemporaryDirectory() as raw:
            admissions = []
            for row, lane, commit in ((first, "interactive", interactive_change), (second, "symphony", symphony_change)):
                receipt = Path(raw) / f"{lane}.json"
                receipt.write_text(json.dumps({"receipt": lane}))
                admission = {"candidate_id": row["candidate_id"], "lane": lane,
                    "lane_ref": "agent-c-staging" if lane == "interactive" else "symphony-staging",
                    "candidate_commit": commit, "candidate_tree": "a" * 40,
                    "staging_commit": commit, "receipt_ref": str(receipt),
                    "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}
                admissions.append({"admission": admission})
            dispositions = [
                disposition("interactive", interactive_change, "a" * 40, "INCLUDE", first["candidate_id"]),
                disposition("symphony", symphony_change, "a" * 40, "INCLUDE", second["candidate_id"]),
            ]
            result = integration_cycle_plan(Repo(), [first, second], [first["candidate_id"], second["candidate_id"]],
                admission_rows=admissions, disposition_rows=dispositions,
                integration_ref="integration", interactive_ref="agent-c-staging", symphony_ref="symphony-staging")
            self.assertEqual("ready-for-assembly", result["status"], result)
            self.assertIn("read-only", result["claim_boundary"])

            blocked = integration_cycle_plan(Repo(), [first, second], [first["candidate_id"]], admission_rows=admissions,
                disposition_rows=dispositions,
                integration_ref="integration", interactive_ref="agent-c-staging", symphony_ref="symphony-staging")
            self.assertEqual("blocked", blocked["status"])
            self.assertTrue(any("INCLUDE but is outside" in item for item in blocked["blockers"]))

            missing_admission = integration_cycle_plan(Repo(), [first, second],
                [first["candidate_id"], second["candidate_id"]], admission_rows=[],
                disposition_rows=dispositions,
                integration_ref="integration", interactive_ref="agent-c-staging", symphony_ref="symphony-staging")
            self.assertEqual("blocked", missing_admission["status"])
            self.assertTrue(any("no verified lane admission receipt" in item for item in missing_admission["blockers"]))

    def test_symphony_staging_receipt_is_bound_to_candidate_and_current_lane_tip(self):
        source, stage, base = "1" * 40, "2" * 40, "b" * 40

        class Repo:
            refs = {"integration": base, "agent-c-staging": base, "symphony-staging": stage}
            trees = {source: "a" * 40, stage: "d" * 40, base: "c" * 40}
            def resolve(self, ref): return self.refs[ref]
            def tree(self, commit): return self.trees[commit]
            def is_ancestor(self, ancestor, descendant): return ancestor == descendant or (ancestor == base and descendant in {source, stage}) or (ancestor == source and descendant == stage)
            def between(self, ancestor, descendant):
                return [] if ancestor == descendant else [stage if descendant == stage else source]
            def is_empty(self, commit): return commit == stage

        with tempfile.TemporaryDirectory() as raw:
            registry = Path(raw) / "registry.jsonl"
            submission = candidate(source="1")
            submission["integration_base_commit"] = base
            submission["lane_base_commit"] = base
            submission["lane_base_tree"] = "c" * 40
            row = register(registry, submission, recorded_at=1)
            receipt = Path(raw) / "symphony-receipt.json"
            receipt.write_text(json.dumps({"schema": "symphony-staging-receipt.v1", "repo": "prf",
                "issue": "PRO-123", "candidate_sha": source, "new_staging_sha": stage,
                "staging_bookmark": "symphony-staging", "validated_tree": "d" * 40}))
            entry = register_lane_admission(registry, Repo(), candidate_id=row["candidate_id"],
                lane_ref="symphony-staging", receipt_path=receipt)
            retry = register_lane_admission(registry, Repo(), candidate_id=row["candidate_id"],
                lane_ref="symphony-staging", receipt_path=receipt)
            self.assertEqual(entry, retry)
            self.assertEqual("structurally matched; process identity is not established",
                entry["admission"]["verification_boundary"].split("receipt ")[-1])
            self.assertEqual([entry], list_admissions(registry))
            receipt.write_text("{}");
            dispositions = [disposition("symphony", source, "a" * 40, "INCLUDE", row["candidate_id"])]
            result = integration_cycle_plan(Repo(), [row], [row["candidate_id"]], admission_rows=list_admissions(registry),
                disposition_rows=dispositions,
                integration_ref="integration", interactive_ref="agent-c-staging", symphony_ref="symphony-staging")
            self.assertTrue(any("evidence is missing or changed" in item for item in result["blockers"]))

    @unittest.skipUnless(shutil.which("jj"), "JJ is required for the disposable integration-cycle test")
    def test_three_real_jj_cycles_preserve_hold_rebase_and_integrate_without_duplicates(self):
        from types import SimpleNamespace
        import prf_dev.cli as cli_module
        from prf_dev.integration import JJRepository

        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            root = directory / "repo"
            root.mkdir()
            init = subprocess.run(["jj", "git", "init", "--colocate", str(root)], cwd=root,
                capture_output=True, text=True, check=False)
            if init.returncode:
                self.fail(init.stderr or init.stdout)

            def jj(*args):
                result = subprocess.run(["jj", "-R", str(root), *args], cwd=root,
                    capture_output=True, text=True, check=False)
                if result.returncode:
                    self.fail(result.stderr or result.stdout)
                return result.stdout.strip()

            repo = JJRepository(root)
            base = repo.resolve("@")
            for ref in ("integration", "agent-c-staging", "symphony-staging"):
                jj("bookmark", "set", "--revision", base, ref)

            def new_change(parent, name, contents, description):
                jj("new", parent, "-m", description)
                (root / name).write_text(contents)
                jj("status")
                source = jj("log", "--no-graph", "-r", "@", "-T", "commit_id")
                jj("new", source, "-m", f"Clean fixture checkout after {description}")
                return source

            def move(ref, commit):
                args = ["bookmark", "set"]
                if not repo.is_ancestor(repo.resolve(ref), commit):
                    # Isolated fixture only: lane refresh deliberately replaces its old base.
                    args.append("--allow-backwards")
                jj(*args, "--revision", commit, ref)

            registry = directory / "candidates.jsonl"
            ledger = directory / "dispositions.jsonl"
            admissions = []
            candidate_rows = {}

            def register_candidate_for(lane, source, integration_base, lane_base, issue, scope):
                submission = capture(repo, lane=lane, repository_id="prf", workspace_id=f"fixture-{issue}",
                    source_ref=source, integration_base_ref=integration_base,
                    lane_base_ref=lane_base, issue_refs=[issue], scope=scope,
                    dependencies=[], evidence_refs=["fixture-exact-review"])
                row = register(registry, submission)
                candidate_rows[row["candidate_id"]] = row
                return row

            def admit(row, lane_ref, staging_tip):
                receipt = directory / f"receipt-{row['candidate_id']}.json"
                receipt.write_text(json.dumps({"candidate": row["candidate"]["source_commit"],
                    "staging_tip": staging_tip}, sort_keys=True))
                admission = {"candidate_id": row["candidate_id"],
                    "lane": row["candidate"]["lane"], "lane_ref": lane_ref,
                    "candidate_commit": row["candidate"]["source_commit"],
                    "candidate_tree": row["candidate"]["source_tree"],
                    "staging_commit": staging_tip, "staging_tree": repo.tree(staging_tip),
                    "receipt_ref": str(receipt),
                    "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
                    "receipt_schema": "fixture.admission.v1", "verified_at": 1,
                    "verification_boundary": "isolated fixture admission"}
                admissions.append({"admission": admission})
                return row["candidate_id"]

            def plan(candidate_ids):
                return integration_cycle_plan(repo, list(candidate_rows.values()), candidate_ids,
                    admission_rows=admissions, disposition_rows=list_dispositions(ledger),
                    integration_ref="integration", interactive_ref="agent-c-staging",
                    symphony_ref="symphony-staging")

            def assemble(cycle, candidate_ids):
                assembly_path = directory / f"cycle-{cycle}-assembly.json"
                args = SimpleNamespace(repo=str(root), registry=str(registry),
                    candidate_ids=candidate_ids, ledger=str(ledger),
                    workspace=str(directory / f"cycle-{cycle}-workspace"), output=str(assembly_path),
                    integration_ref="integration", interactive_ref="agent-c-staging",
                    symphony_ref="symphony-staging")
                with mock.patch.object(cli_module, "list_admissions", return_value=admissions), \
                     contextlib.redirect_stdout(io.StringIO()):
                    try:
                        self.assertEqual(0, cli_module.cmd_candidate_cycle_assemble(args))
                    except cli_module.PrfDevError as exc:
                        status = subprocess.run(["jj", "-R", str(root), "status"], cwd=root,
                            capture_output=True, text=True, check=False)
                        raise AssertionError(f"{exc}; status={status.returncode} {status.stdout!r} {status.stderr!r}") from exc
                return json.loads(assembly_path.read_text()), assembly_path

            def promote_fixture(cycle, assembly, assembly_path, previous_integration):
                candidate_commit = assembly["commit"]
                move("integration", candidate_commit)
                promotion = directory / f"cycle-{cycle}-promotion.json"
                promotion.write_text(json.dumps({"schema": "prf-dev.integration-promotion.v1",
                    "status": "promoted", "repository": str(root),
                    "source": {"commit": candidate_commit, "tree": repo.tree(candidate_commit)},
                    "target_before": {"commit": previous_integration},
                    "result": {"ref": "integration", "commit": candidate_commit,
                        "tree": repo.tree(candidate_commit)}}))
                epoch = directory / f"cycle-{cycle}-epoch.json"
                args = SimpleNamespace(repo=str(root), assembly=str(assembly_path),
                    promotion=str(promotion), ledger=str(ledger), output=str(epoch))
                verification = {"schema": "prf-dev.integration-verification.v1", "status": "verified",
                    "result": {"ref": "integration", "commit": candidate_commit,
                        "tree": repo.tree(candidate_commit)}}
                with mock.patch.object(cli_module, "integration_verify", return_value=verification), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(0, cli_module.cmd_candidate_cycle_record(args))
                return candidate_commit

            # Cycle 1: one candidate is ready; the other staging lane is equal to integration.
            source_a = new_change(base, "a.txt", "A\n", "candidate A")
            move("agent-c-staging", source_a)
            row_a = register_candidate_for("interactive", source_a, base, base, "PRO-1", "cycle 1")
            id_a = admit(row_a, "agent-c-staging", source_a)
            record_disposition(ledger, repo, lane="interactive", commit=source_a, status="INCLUDE",
                issue_refs=["PRO-1"], reason="cycle 1 selected", candidate_id=id_a)
            first_plan = plan([id_a])
            self.assertEqual("ready-for-assembly", first_plan["status"], first_plan["blockers"])
            self.assertEqual("equal", first_plan["ancestry"]["symphony"])
            first, first_path = assemble(1, [id_a])
            self.assertEqual(source_a, repo.resolve("agent-c-staging"),
                f"assembly rewrote the source staging bookmark; replayed={first['replayed_commits']}")
            base1 = base
            integration1 = promote_fixture(1, first, first_path, base1)
            self.assertTrue(repo.is_ancestor(base1, integration1))

            # Cycle 2: both lanes contribute. One additional interactive change is held.
            source_b = new_change(source_a, "b.txt", "B\n", "candidate B")
            source_h = new_change(source_b, "held.txt", "H\n", "held work H")
            move("agent-c-staging", source_h)
            source_c = new_change(base, "c.txt", "C\n", "candidate C")
            move("symphony-staging", source_c)
            row_b = register_candidate_for("interactive", source_b, base, source_a, "PRO-2", "cycle 2 B")
            row_c = register_candidate_for("symphony", source_c, base, base, "PRO-3", "cycle 2 C")
            id_b = admit(row_b, "agent-c-staging", source_h)
            id_c = admit(row_c, "symphony-staging", source_c)
            record_disposition(ledger, repo, lane="interactive", commit=source_b, status="INCLUDE",
                issue_refs=["PRO-2"], reason="cycle 2 selected", candidate_id=id_b)
            record_disposition(ledger, repo, lane="interactive", commit=source_h, status="HOLD",
                issue_refs=["PRO-4"], reason="hold until staging lane is refreshed")
            record_disposition(ledger, repo, lane="symphony", commit=source_c, status="INCLUDE",
                issue_refs=["PRO-3"], reason="cycle 2 selected", candidate_id=id_c)
            second_plan = plan([id_b, id_c])
            self.assertEqual("ready-for-assembly", second_plan["status"], second_plan["blockers"])
            self.assertEqual({"interactive": [source_b], "symphony": [source_c]}, second_plan["selected_commits"])
            self.assertIn(source_h, [row["event"]["commit"] for row in list_dispositions(ledger)
                if row["event"]["status"] == "HOLD"])
            second, second_path = assemble(2, [id_b, id_c])
            mapping2 = {item["source_commit"]: item["replayed_commit"] for item in second["replayed_commits"]}
            integration2 = promote_fixture(2, second, second_path, integration1)

            # Refresh interactive staging from the new integration tip, preserving H as held work.
            refreshed_h = new_change(integration2, "held.txt", "H\n", "replay held H on integration")
            move("agent-c-staging", refreshed_h)
            move("symphony-staging", integration2)
            self.assertEqual(repo.patch_digest(source_h), repo.patch_digest(refreshed_h))
            row_h = register_candidate_for("interactive", refreshed_h, integration2, integration2,
                "PRO-4", "release held H after lane refresh")
            id_h = admit(row_h, "agent-c-staging", refreshed_h)
            record_disposition(ledger, repo, lane="interactive", commit=refreshed_h, status="INCLUDE",
                issue_refs=["PRO-4"], reason="cycle 3 selected after refresh", candidate_id=id_h)

            # Cycle 3 includes the previously held work. Integrated sources are outside the new delta.
            third_plan = plan([id_h])
            self.assertEqual("ready-for-assembly", third_plan["status"], third_plan["blockers"])
            self.assertEqual({"interactive": [refreshed_h], "symphony": []}, third_plan["selected_commits"])
            third, third_path = assemble(3, [id_h])
            self.assertEqual([refreshed_h], [item["source_commit"] for item in third["replayed_commits"]])
            integration3 = promote_fixture(3, third, third_path, integration2)
            record_disposition(ledger, repo, lane="interactive", commit=source_h, status="SUPERSEDED",
                issue_refs=["PRO-4"], reason="held change replayed on refreshed integration",
                superseded_by_commit=third["replayed_commits"][0]["replayed_commit"])
            self.assertTrue(repo.is_ancestor(integration2, integration3))
            self.assertEqual("SUPERSEDED", latest_dispositions(list_dispositions(ledger))[
                ("interactive", source_h)]["status"])
            self.assertEqual("INTEGRATED", latest_dispositions(list_dispositions(ledger))[
                ("interactive", refreshed_h)]["status"])

    @unittest.skipUnless(shutil.which("jj"), "JJ is required for the disposable integration-cycle test")
    def test_cycle_assembly_selectively_replays_only_included_commits(self):
        from types import SimpleNamespace
        from prf_dev.cli import cmd_candidate_cycle_assemble, cmd_candidate_cycle_check
        from prf_dev.integration import JJRepository

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "repo"
            root.mkdir()
            init = subprocess.run(["jj", "git", "init", "--colocate", str(root)], cwd=root,
                capture_output=True, text=True, check=False)
            if init.returncode:
                raise AssertionError(init.stderr or init.stdout)
            def jj(*args):
                result = subprocess.run(["jj", "-R", str(root), *args], cwd=root,
                    capture_output=True, text=True, check=False)
                if result.returncode:
                    raise AssertionError(result.stderr or result.stdout)
                return result.stdout.strip()

            repo = JJRepository(root)
            base = repo.resolve("@")
            jj("bookmark", "set", "--revision", base, "integration")
            jj("new", base)
            (root / "interactive.txt").write_text("interactive\n")
            jj("status")
            interactive = repo.resolve("@")
            jj("bookmark", "set", "--revision", interactive, "agent-c-staging")
            jj("new", base)
            (root / "symphony.txt").write_text("symphony\n")
            jj("status")
            symphony = repo.resolve("@")
            jj("bookmark", "set", "--revision", symphony, "symphony-staging")
            jj("new", symphony)
            self.assertEqual("equal", repo.classify_ancestry(base, base))
            self.assertEqual("ahead", repo.classify_ancestry(base, interactive))
            self.assertEqual("behind", repo.classify_ancestry(interactive, base))
            self.assertEqual("diverged", repo.classify_ancestry(interactive, symphony))
            self.assertEqual("unknown", repo.classify_ancestry("deadbeef" * 5, base))

            registry = Path(raw) / "candidates.jsonl"
            registered = []
            admission_rows = []
            for lane, source, lane_ref in (("interactive", interactive, "agent-c-staging"),
                                           ("symphony", symphony, "symphony-staging")):
                submission = capture(repo, lane=lane, repository_id="prf", workspace_id=lane,
                    source_ref=source, integration_base_ref=base, lane_base_ref=base,
                    issue_refs=["PRO-123"], scope="disposable fixture", dependencies=[], evidence_refs=[])
                entry = register(registry, submission, recorded_at=1)
                registered.append(entry)
                receipt = Path(raw) / f"{lane}-receipt.json"
                receipt.write_text(json.dumps({"lane": lane}))
                admission = {"candidate_id": entry["candidate_id"], "lane": lane, "lane_ref": lane_ref,
                    "candidate_commit": source, "candidate_tree": repo.tree(source),
                    "staging_commit": source, "staging_tree": repo.tree(source),
                    "receipt_ref": str(receipt), "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
                    "receipt_schema": "prf-dev.routine-staging-receipt.v1" if lane == "interactive" else "symphony-staging-receipt.v1",
                    "verified_at": 1, "verification_boundary": "test fixture"}
                admission_rows.append(admission)
            previous = "0" * 64
            journal = Path(str(registry) + ".admissions.jsonl")
            for seq, admission in enumerate(admission_rows, 1):
                unsigned = {"schema": "prf-dev.candidate-admission-entry.v1", "seq": seq,
                    "previous_digest": previous, "admission": admission}
                row = {**unsigned, "digest": candidate_module._digest(unsigned)}
                with journal.open("ab") as stream:
                    stream.write(candidate_module._canonical(row) + b"\n")
                previous = row["digest"]

            ledger = Path(raw) / "dispositions.jsonl"
            for entry, source, lane in ((registered[0], interactive, "interactive"),
                                        (registered[1], symphony, "symphony")):
                record_disposition(ledger, repo, lane=lane, commit=source, status="INCLUDE",
                    issue_refs=["PRO-123"], reason="selected fixture candidate",
                    candidate_id=entry["candidate_id"], recorded_at=1)

            workspace = Path(raw) / "cycle-workspace"
            output = Path(raw) / "assembly.json"
            args = SimpleNamespace(repo=str(root), registry=str(registry),
                candidate_ids=[item["candidate_id"] for item in registered], ledger=str(ledger), workspace=str(workspace),
                output=str(output), integration_ref="integration", interactive_ref="agent-c-staging",
                symphony_ref="symphony-staging")
            import prf_dev.cli as cli_module
            real_run = subprocess.run
            interrupted_describe = False
            def interrupt_replay_checkpoint(argv, *call_args, **call_kwargs):
                nonlocal interrupted_describe
                if argv[:1] == ["jj"] and "describe" in argv and not interrupted_describe:
                    interrupted_describe = True
                    return subprocess.CompletedProcess(argv, 1, "", "simulated interruption")
                return real_run(argv, *call_args, **call_kwargs)
            with mock.patch.object(cli_module.subprocess, "run", side_effect=interrupt_replay_checkpoint):
                with self.assertRaises(cli_module.PrfDevError):
                    cmd_candidate_cycle_assemble(args)
            self.assertEqual("preparing", json.loads(output.read_text())["status"])
            retry_output = io.StringIO()
            with contextlib.redirect_stdout(retry_output):
                self.assertEqual(0, cmd_candidate_cycle_assemble(args))
            assembly = json.loads(output.read_text())
            self.assertEqual("assembled", assembly["status"])
            self.assertEqual(1, len(assembly["parents"]))
            self.assertTrue(JJRepository(workspace).is_ancestor(base, assembly["commit"]))
            self.assertEqual(assembly["parents"], sorted(JJRepository(workspace).jj(
                "log", "--no-graph", "-r", "@", "-T", 'parents.map(|p| p.commit_id()).join("\\n")').splitlines()))
            self.assertEqual({interactive, symphony}, {row["source_commit"] for row in assembly["replayed_commits"]})
            self.assertEqual(2, len(assembly["replayed_commits"]))
            self.assertEqual(2, len(verify_cycle_ledger(
                JJRepository(root), output, ledger, assembly["commit"], base)["selected_sources"]))
            self.assertTrue((workspace / "interactive.txt").exists(), repr(assembly["replayed_commits"]))
            self.assertTrue((workspace / "symphony.txt").exists(), repr(assembly["replayed_commits"]))
            checked_path = Path(raw) / "assembly-checked.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, cmd_candidate_cycle_check(SimpleNamespace(
                    assembly=str(output), output=str(checked_path))))
            checked = json.loads(checked_path.read_text())
            self.assertEqual("assembled", checked["status"])
            self.assertEqual(assembly["commit"], checked["commit"])
            retry_output = io.StringIO()
            with contextlib.redirect_stdout(retry_output):
                retry_status = cmd_candidate_cycle_assemble(args)
            self.assertEqual(0, retry_status, retry_output.getvalue())
            # A newer integration target invalidates the old immutable assembly.
            jj("new", base)
            (root / "new-integration.txt").write_text("new target\n")
            jj("status")
            newer_target = jj("log", "--no-graph", "-r", "@", "-T", "commit_id")
            jj("new", newer_target)
            jj("bookmark", "set", "--revision", newer_target, "integration")
            stale_output = io.StringIO()
            with contextlib.redirect_stdout(stale_output):
                with self.assertRaisesRegex(cli_module.PrfDevError, "stale integration target"):
                    cmd_candidate_cycle_assemble(args)


if __name__ == "__main__":
    unittest.main()
