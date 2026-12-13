"""Purely fictional end-to-end fixtures for the offline stability gate."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from scripts.resample_census import (
    InvalidCensus, MARGINS, REPEATS, classify, confidence, draw, load_census,
    minimum_passes, replay, replay_v6, run, summarize,
)
from scripts import replay_sampling_candidate as comparison
from scripts.stress_sampling_candidate import prepare
from semantic.context_builder import build_session_view
from semantic.llm_client import LLMBackend, LLMCallResult
from semantic.pipeline import evaluate_snapshot
from semantic.sampler import plan_decision_sample, plan_semantic_sample
from semantic.subagent_bridge import export_l2_shards, import_l2_and_export_l3, import_l3_and_score
from tests.semantic_fixtures import scripted_checks


class Fiction(LLMBackend):
    backend_name = "fiction"
    model_id = "fiction"

    def _call_once(self, *, system_prompt, user_prompt, schema, schema_name):
        if schema_name == "l2_segmentation":
            indices = json.loads(re.search(r"window_turn_indices=(\[[\d, ]+\])", user_prompt)[1])
            empty = "no-opportunity" in user_prompt
            events = (("framing_request", 1), ("cross_session_handoff", 2),
                      ("unverified_claim_or_tradeoff", 2), ("delivery_or_release_gate", 3),
                      ("revision_feedback", 3), ("decision_fork", 4))
            data = {"episodes": [dict(
                u_start=indices[0], u_end=indices[-1], is_sim=False,
                stage="S0" if empty else "S2", goal_summary="Private fixture",
                events=[] if empty else [dict(event_type=kind, turn_indices=[i],
                                              evidence_note="Private evidence", target=f"fiction-{i}")
                                         for kind, i in events])]}
        elif schema_name == "l3_judgement":
            grade = "STRONG" if "choice-1-" in user_prompt else "BASIC"
            data = scripted_checks(user_prompt, {k: grade for k in ("D1-C1", "D2-C1", "D4-C1")})
            for item in data["checks"]:
                if item["check_id"] == "D3-C1":
                    item.update(verdict="EXCLUDED_MODEL_ONLY", actor_attribution="model_only_uncredited")
                if item["check_id"] == "D2-C1":
                    # The L2 decision cutoff, not a cited earlier turn, defines the sampling unit.
                    item["evidence_turns"] = [1]
        else:
            raise AssertionError(schema_name)
        return LLMCallResult(data, self.backend_name, self.model_id, latency_ms=1)


def fixture(snapshot, count=16):
    snapshot.mkdir()
    rows = []
    for i in range(count):
        ts = f"2026-{i%3+1:02d}-03T01:02:00Z"
        steps = [dict(outcome="success", write_paths=["AGENTS.md"], tool_name="write")] if i % 4 == 0 else []
        turns = [dict(event_id=f"ev-{i}-{j}", timestamp=ts, steps=steps if j == 0 else [],
                      user_text=f"choice-{i % 2}-{j}") for j in range(4 + (i % 5))]
        rows.append(dict(client="fiction", session_id=f"secret-{i}", turns=turns, started_at=ts,
                         workspace_path="/project"))
    rows.append(dict(client="fiction", session_id="no-opportunity", turns=[dict(user_text="no-opportunity")]))
    rows.append(dict(client="fiction", session_id="invisible", turns=[dict(user_text_status="metadata_only")]))
    (snapshot / "canonical_sessions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    telemetry = {"M1": {"sessions_total": len(rows), "human_turns_total": sum(len(s["turns"]) for s in rows)},
                 "M5": {"codify_to_reuse_conversion": {"evidence": []}}}
    (snapshot / "raw_telemetry.json").write_text(json.dumps(telemetry))


class CensusReplay(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snapshot = self.root / "snap"
        fixture(self.snapshot)
        self.full = self.root / "full"
        self.baseline = self.evaluate(self.full, force_full=True)

    def evaluate(self, path, **kwargs):
        return evaluate_snapshot(self.snapshot, path, Fiction(), batch_mode=False, workers=1,
                                 max_retries=1, **kwargs)

    def test_census_both_storage_modes_preserve_every_decision(self):
        baseline = load_census(self.snapshot, self.full)
        self.evaluate(self.root / "points")
        as_points = load_census(self.snapshot, self.root / "points")
        self.assertEqual(baseline.baseline, as_points.baseline)
        self.assertEqual(baseline.coverage["original_unit"], "work_arc")
        self.assertEqual(baseline.coverage["original_units"], 16)
        self.assertEqual(as_points.coverage["original_unit"], "decision_point")
        self.assertEqual(as_points.coverage["original_units"], 64)
        self.assertEqual(baseline.coverage["sessions"], 18)
        self.assertEqual(baseline.coverage["readable_sessions"], 17)
        self.assertEqual(baseline.coverage["sessions_without_candidates"], 1)
        self.assertEqual(baseline.coverage["source_gap_turns"], 1)
        self.assertEqual(baseline.coverage["write_sessions"], 4)
        self.assertEqual(baseline.coverage["excluded_model_only"], 16)
        self.assertEqual(baseline.coverage["not_triggered"], 32)
        self.assertEqual(baseline.coverage["valid_checks"], 80)
        self.assertEqual(baseline.points.keys(), as_points.points.keys())
        self.assertEqual([c["check_id"] for c in baseline.points["fiction:secret-0:1/decision/2"]["checks"]],
                         ["D5-C2", "D2-C1"])
        for seed in ("0", "9", "999"):
            self.assertEqual(draw(baseline, seed), draw(as_points, seed))

    def test_gui_census_replays_the_same_records(self):
        gui = self.root / "gui"
        backend = Fiction()

        def respond(plan, schema_name):
            for shard in plan["shards"]:
                packet = json.loads(Path(shard["input_path"]).read_text())
                answers = {item["item_id"]: backend._call_once(
                    system_prompt="", user_prompt=item["prompt"], schema={}, schema_name=schema_name,
                ).data for item in packet["items"]}
                Path(shard["output_path"]).write_text(json.dumps({"binding": shard["binding"], "results": answers}))

        l2 = export_l2_shards(self.snapshot, gui, judge_model=backend.model_id, force_full=True)
        respond(l2, "l2_segmentation")
        l3 = import_l2_and_export_l3(self.snapshot, gui, judge_model=backend.model_id)
        self.assertEqual(l3["status"], "ready_for_l3")
        respond(l3, "l3_judgement")
        import_l3_and_score(self.snapshot, gui, judge_model=backend.model_id, install_id_enabled=False)
        cli, host = (load_census(self.snapshot, folder) for folder in (self.full, gui))
        self.assertEqual(cli.coverage, host.coverage)
        self.assertEqual(cli.baseline, host.baseline)
        self.assertEqual(draw(cli, "937"), draw(host, "937"))

    def test_seed_by_seed_same_draw_and_weights_as_shipping_pipeline(self):
        frame = load_census(self.snapshot, self.full)
        for seed in (0, 41, 999):
            with self.subTest(seed=seed):
                expected = self.evaluate(self.root / f"regular-{seed}", max_sessions=11, max_decisions=21,
                                         sample_seed=seed)
                score, first, second = replay(frame, str(seed), sessions=11, decisions=21)
                first_direct = plan_semantic_sample(frame.sessions, max_sessions=11, salt=str(seed),
                                                    raw_telemetry=frame.telemetry, d5_cues=frame.cues)
                self.assertEqual(first, first_direct)
                direct_pairs = [(build_session_view(frame.sessions, s), frame.pairs[f"fiction:{s['session_id']}"][1])
                                for s in first_direct.selected_sessions]
                self.assertEqual(second, plan_decision_sample(direct_pairs, max_decisions=21, salt=str(seed),
                                                               session_plan=first_direct))
                self.assertEqual(second.episode_weights, {
                    ep["ep_uid"]: ep["inclusion_weight"] for r in expected["l3_sessions"] for ep in r["episodes"]})
                for key in ("checks", "dimensions", "composite"):
                    self.assertEqual(score[key], expected["score_report"][key])

    def test_design_six_census_does_not_override_replay_version(self):
        path = self.full / "score_report.json"
        data = json.loads(path.read_bytes())
        data["sampling"]["sampling_design_version"] = 6
        path.write_text(json.dumps(data))
        previous = path.read_bytes()
        frame = load_census(self.snapshot, self.full)
        self.assertEqual(frame.coverage["source_sampling_design_version"], 6)
        self.assertEqual(replay(frame, "1")[1].metadata["sampling_design_version"], 7)
        self.assertEqual(replay_v6(frame, "1")[1].metadata["sampling_design_version"], 6)
        self.assertEqual(path.read_bytes(), previous)

    def test_reject_filtered_and_incomplete_sessions_or_scores(self):
        path = self.full / "score_report.json"
        old = path.read_bytes()
        for direct, field, value in (((), "execution_status", "partial"), (("sampling",), "filtered_run", True),
                                     (("sampling",), "sampling_design_version", 5),
                                     (("sampling",), "sampling_design_version", 6.0),
                                     (("sampling",), "sampling_design_version", 8),
                                     (("coverage",), "input_limit_turns", 1),
                                     (("composite",), "final_score_pct", 99.5),
                                     (("sampling", "episodes"), "selected_episodes", 15),
                                     (("sampling", "action_review"), "failed_sessions", 1)):
            data = json.loads(old)
            node = data
            for key in direct:
                node = node[key]
            node[field] = value
            path.write_text(json.dumps(data))
            with self.subTest(field=field), self.assertRaises(InvalidCensus):
                load_census(self.snapshot, self.full)
        path.write_bytes(old)
        self.evaluate(self.root / "sampled", max_sessions=10)
        with self.assertRaises(InvalidCensus):
            load_census(self.snapshot, self.root / "sampled")

    def test_reject_missing_no_opportunity_session_and_malformed_units(self):
        for name in ("l2_episodes.jsonl", "l3_judgements.jsonl"):
            path = self.full / name
            old = path.read_bytes()
            data = [json.loads(line) for line in old.splitlines()]
            path.write_text("".join(json.dumps(row) + "\n" for row in data if row["session_key"][1] != "no-opportunity"))
            with self.assertRaises(InvalidCensus):
                load_census(self.snapshot, self.full)
            path.write_bytes(old)
        path = self.full / "l3_judgements.jsonl"
        orig = path.read_bytes().splitlines()
        for mutation in ("missing", "duplicate", "candidate", "misplaced", "weight", "source", "wrong_verdict"):
            lines = [json.loads(line) for line in orig]
            r = next(row for row in lines if row["episodes"])
            unit = r["episodes"][0]
            if mutation == "missing":
                unit["excluded_model_only"].pop()
            elif mutation == "duplicate":
                unit["checks"].append(unit["checks"][0])
            elif mutation == "candidate":
                unit["checks"][0]["candidate_id"] = "fabricated"
            elif mutation == "misplaced":
                unit["checks"][0]["evidence_turns"] = [4]
            elif mutation == "weight":
                unit["inclusion_weight"] = 2.0
            elif mutation == "source":
                r["snapshot_manifest_sha256"] = "not-this-snapshot"
            else:
                unit["checks"][0]["verdict"] = "INVALID"
            path.write_text("".join(json.dumps(row) + "\n" for row in lines))
            with self.subTest(mutation=mutation), self.assertRaises(InvalidCensus):
                load_census(self.snapshot, self.full)

    def test_reject_snapshot_drift(self):
        (self.snapshot / "raw_telemetry.json").write_text("{}")
        with self.assertRaises(InvalidCensus):
            load_census(self.snapshot, self.full)

    def test_missing_project_instruction_is_not_restored_as_an_extra_candidate(self):
        path = self.snapshot / "canonical_sessions.jsonl"
        records = [json.loads(line) for line in path.read_bytes().splitlines()]
        records[0].update(client="claude_chat", claude_project_context={"membership": "confirmed"})
        records[0]["turns"][0].update(user_text="", parent_status="root", attached_files=["fiction.pdf"])
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        self.evaluate(self.full, force_full=True)
        frame = load_census(self.snapshot, self.full)
        group = frame.points["claude_chat:secret-0:1/decision/1"]
        self.assertEqual(group["checks"], [])
        self.assertEqual([c["check_id"] for c in group["not_triggered"]], ["D1-C2"])
        actual, _, _ = replay(frame, "991")
        self.assertEqual(actual["checks"]["D1-C1"]["n"], 15)

    def test_replay_outputs_1000_rows_without_dialogue_or_local_identifiers(self):
        with contextlib.redirect_stdout(io.StringIO()):
            report = run(self.snapshot, self.full, self.root / "results")
        self.assertTrue(report["joint"]["accepted"])
        self.assertEqual(report["versions"]["sampling_design_version"], 7)
        self.assertEqual(report["census"]["source_sampling_design_version"], 7)
        self.assertEqual((report["session_limit"], report["point_limit"]), (260, 555))
        self.assertEqual(report["joint"]["successes"], REPEATS)
        self.assertEqual(report["d4_coverage"]["direction_only"], 1000)
        draws = (self.root / "results/draws.jsonl").read_bytes()
        self.assertEqual(hashlib.sha256(draws).hexdigest(), report["draws_sha256"])
        self.assertEqual([json.loads(line)["seed"] for line in draws.splitlines()], list(map(str, range(1000))))
        for f in (self.root / "results").iterdir():
            for phrase in ("secret-", "ev-", "/project", "Private evidence", "Private fixture", "choice-"):
                self.assertNotIn(phrase, f.read_text())
        with self.assertRaises(InvalidCensus):
            run(self.snapshot, self.full, self.root / "results")


class Gate(unittest.TestCase):
    def test_production_draws_reproduce_original_candidate_and_keep_v6_control(self):
        trial = prepare("mix")
        for seed in ("0", "501000", "503999"):
            with self.subTest(seed=seed):
                report, first, second = replay(trial.frame, seed)
                expected, p1, p2 = trial.sample(seed, 260, 435)
                self.assertEqual((len(p1), len(p2)), (260, 435))
                self.assertEqual(first.session_weights, {sid: float(1 / p) for sid, p in p1.items()})
                self.assertEqual(second.selected_ids, set(p2))
                for sid in p1:
                    for uid in trial.keys[sid]:
                        if uid in p2:
                            self.assertEqual(second.episode_weights[uid], float(1 / (p1[sid] * p2[uid])))
                for field in ("checks", "dimensions", "composite"):
                    self.assertEqual(report[field], expected[field])
                control = trial.draw(seed, comparison.CONTROL)
                current = trial.draw(seed, comparison.CANDIDATE)
                self.assertEqual((control["sessions"], control["points"]), (140, 555))
                self.assertEqual((current["sessions"], current["points"]), (260, 435))
        for arm, row, limit, version in ((comparison.CONTROL, control, (140, 555), 6),
                                         (comparison.CANDIDATE, current, (260, 435), 7)):
            rows = [{**row, "seed": str(i)} for i in range(1000, 2000)]
            summary = comparison.summarize(trial, arm, rows, 1000)
            self.assertEqual(summary["design"], f"design-{version}")
            self.assertEqual(summary["versions"]["sampling_design_version"], version)
            self.assertEqual((summary["session_limit"], summary["point_limit"]), limit)
            self.assertEqual(summary["seeds"], {"first": "1000", "last": "1999"})

    def test_dynamic_and_unbounded_point_limits_are_distinct(self):
        frame = prepare("mix").frame
        for count, limit in ((140, 555), (200, 495), (260, 435)):
            with self.subTest(sessions=count):
                _, first, second = replay(frame, "budget", sessions=count)
                self.assertEqual(len(first.session_weights), count)
                self.assertEqual(len(second.selected_ids), limit)
        self.assertEqual(len(replay(frame, "budget", sessions=200, decisions=13)[2].selected_ids), 13)
        self.assertGreater(len(replay(frame, "budget", sessions=200, decisions=None)[2].selected_ids), 555)

    def test_high_marginal_pass_rates_do_not_override_the_joint_gate(self):
        baseline = dict.fromkeys(MARGINS, 50)
        rows = []
        for i in range(REPEATS):
            observed = baseline.copy()
            if i < 30:
                observed["D1"] = None
            if 30 <= i < 60:
                observed["D3"] += 8
            errors, status = classify(baseline, observed)
            rows.append({"seed": str(i), "scores": observed, "error_pp": errors, "passed": status,
                         "joint_pass": all(status.values()), "d4_check_counts": {"D4-C1": 8, "D4-C2": 8}})
        summary = summarize(SimpleNamespace(coverage={"readable_sessions": 200}, baseline=baseline, hashes={}), rows)
        self.assertEqual(summary["point_limit"], 495)
        self.assertTrue(all(m["one_sided_lower_95"] >= .95 for m in summary["metrics"].values()))
        self.assertEqual(summary["metrics"]["D1"]["missing"], 30)
        self.assertEqual(summary["joint"]["successes"], 940)
        self.assertFalse(summary["joint"]["accepted"])
        self.assertEqual(summary["failure_patterns"], {"D1": 30, "D3": 30})

    def test_joint_uses_all_scores_no_float_off_by_one_and_missing_is_not_zero(self):
        full = dict.fromkeys(MARGINS, 64.11)
        delta, status = classify(full, {"total": 67.11, **dict.fromkeys(list(MARGINS)[1:], 57.11)})
        self.assertTrue(all(status.values()))
        self.assertEqual(delta["D1"], -7)
        delta, status = classify(full, {**full, "D1": None, "D5": 57.10, "total": 67.12})
        self.assertIsNone(delta["D1"])
        self.assertEqual([k for k, ok in status.items() if not ok], ["total", "D1", "D5"])

    def test_exact_binomial_threshold(self):
        self.assertEqual(minimum_passes(1000), 962)
        self.assertAlmostEqual(confidence(961, 1000)["one_sided_lower_95"], 0.9493659932, places=9)
        self.assertAlmostEqual(confidence(962, 1000)["one_sided_lower_95"], 0.9504871297, places=9)
        self.assertAlmostEqual(confidence(962, 1000)["two_sided_95"][0], 0.9482128964, places=9)
        self.assertEqual(confidence(0, 1000)["two_sided_95"][0], 0)
        self.assertEqual(confidence(1000, 1000)["two_sided_95"][1], 1)
        with self.assertRaises(ValueError):
            confidence(2, 1)
        with self.assertRaises(InvalidCensus):
            summarize(None, [])


if __name__ == "__main__":
    unittest.main()
