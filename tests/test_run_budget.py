"""Offline integration tests. No real subscriptions, source histories or network."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import build_report, run_semantic_eval as cli, subagent_bridge as gui, submit_anonymous
from semantic import budget, quota, run_usage
from semantic.cost_model import api_scenario
from semantic.llm_client import _request_tokens
from semantic.research_contract import validate_research_submission
from tests.semantic_fixtures import bind_local_snapshot, confirm_fixture
from tests.test_report_cases import _answer_shards
from tests.test_resample_census import Fiction, fixture
from tests.test_supervision_contract import fictional_submission
from tests.test_two_stage_pipeline import FixedTwoPassJudge


def route(backend):
    return SimpleNamespace(host_harness="codex_cli", l2_backend=backend, l3_backend=backend,
                           calibration_status="test", to_dict=lambda: {
                               "l2_model": backend.model_id, "l3_model": backend.model_id,
                               "host_harness": "codex_cli", "execution_mode": "local_cli"})


class Receipts(FixedTwoPassJudge):
    backend_name = "codex_cli"
    size = 123

    def _call_once(self, **kw):
        response = super()._call_once(**kw)
        response.usage = {"input_tokens": self.size, "cached_input_tokens": 7, "output_tokens": 3}
        return response


class BudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snap, self.out = self.root / "snap", self.root / "eval"
        fixture(self.snap, 175)
        bind_local_snapshot(self.snap)
        self.args = ["--output", str(self.out), "--snapshot", str(self.snap)]
        self.detect = patch("semantic.subagent_bridge.detect_available_harnesses", return_value=[])
        self.detect.start()
        self.addCleanup(self.detect.stop)
        self.stdout = io.StringIO()
        self.enter = contextlib.redirect_stdout(self.stdout)
        self.enter.__enter__()
        self.addCleanup(self.enter.__exit__, None, None, None)

    def preview(self, *args, backend="codex_cli"):
        gui.main(["preflight", *self.args, "--backend", backend, *args])
        return json.loads((self.out / "preflight.json").read_bytes())["budget"]

    def test_preflight_requires_choice_before_any_model_or_shard(self):
        with patch.object(cli, "resolve_routed_backends") as model, patch.object(gui, "export_canary_pack") as canary:
            for step in ("missing", "pending", "stopped"):
                if step == "pending":
                    quote = self.preview()
                    self.assertEqual(quote["status"], "awaiting_confirmation")
                if step == "stopped":
                    budget.confirm(self.out, quote["quote_id"], budget.STOP)
                with self.subTest(step=step):
                    with self.assertRaises(ValueError):
                        cli.main(self.args)
                    with self.assertRaises(ValueError):
                        gui.main(["export-canary", "--output", str(self.out), "--judge-model", "test"])
                    with self.assertRaises(ValueError):
                        gui.main(["export-l2", *self.args, "--judge-model", "test"])
            self.assertFalse((self.out/"l2_manifest.json").exists())
            model.assert_not_called()
            canary.assert_not_called()
            with self.assertRaises(ValueError):
                budget.confirm(self.out, quote["quote_id"], "light")
            with self.assertRaises(ValueError):
                build_report.main(["--eval-dir", str(self.out), "--snapshot", str(self.snap), "--export-review"])
            with self.assertRaises(ValueError), patch("urllib.request.build_opener", side_effect=AssertionError):
                submit_anonymous.main(["--file", str(self.out/"anonymous_submission.json"), "--confirm-upload"])

    def test_user_mode_caps_and_receipts_survive_resume(self):
        state = confirm_fixture(self.snap, self.out, mode="light")
        item = state["quote"]["options"]["light"]
        self.assertEqual((item["sessions"], item["l3_decision_limit"]), (170, 300))
        worker = Receipts()
        with patch.object(cli, "resolve_routed_backends", return_value=route(worker)):
            for run in (1, 2):
                self.assertEqual(cli.main([*self.args, "--no-install-id"]), 0)
                rep = json.loads((self.out/"score_report.json").read_bytes())
                upload = (self.out/"anonymous_submission.json").read_text(encoding="utf-8")
                data = json.loads(upload)
                validate_research_submission(data)
                scope = data["capability_profile"]["coverage"]["sampling"]
                self.assertEqual(scope["run_mode"], "light")
                self.assertEqual(scope["sampled_sessions"], 170)
                self.assertEqual(scope["episodes"]["selected_episodes"], 300)
                self.assertFalse(scope["filtered_run"])
                self.assertIn("轻量评测", (self.out/"profile_v1.md").read_text(encoding="utf-8"))
                self.assertEqual(rep["performance"]["l2_llm_calls"], item["l2_requests"] if run == 1 else 0)
                self.assertEqual(rep["performance"]["l3_llm_calls"], 300 if run == 1 else 0)
                totals = run_usage.load(self.out, state)
                self.assertEqual(totals["starts"], run)
                self.assertEqual(totals["combined"]["observed_tokens"]["total_tokens"], 126 * len(worker.requests))
                self.assertEqual(totals["combined"]["attempts"], item["l2_requests"] + 300)
                revised = json.loads((self.out / "budget_update.json").read_bytes())
                self.assertEqual(revised["pending_decisions"], 300 if run == 1 else 0)
                self.assertEqual(revised["observed_tokens"], totals["combined"]["observed_tokens"]["total_tokens"]
                                 - (126 * 300 if run == 1 else 0))
                for private in ("roster", "secret-", "choice-", "run_budget", "request_chars", "budget_update",
                                "quote_id", "window_projection", "remaining_pct", "observed_tokens"):
                    self.assertNotIn(private, upload)
        self.assertEqual(build_report.main(["--eval-dir", str(self.out), "--snapshot", str(self.snap),
                                            "--html-out", str(self.out/"local.html")]), 0)
        page = (self.out/"local.html").read_text(encoding="utf-8")
        self.assertIn("轻量评测", page)
        self.assertIn("评测和补跑累计", page)

    def test_gui_inherits_light_and_rejects_changed_model(self):
        backend = Fiction()
        common = ["--judge-model", backend.model_id]
        confirm_fixture(self.snap, self.out, mode="light", host=backend.model_id)
        with self.assertRaises(ValueError):
            gui.main(["export-canary", "--output", str(self.out), "--judge-model", "other"])
        with self.assertRaises(ValueError):
            gui.main(["export-l2", *self.args, *common, "--max-sessions", "5"])
        self.assertEqual(gui.main(["export-l2", *self.args, *common]), 0)
        l2 = json.loads((self.out/"l2_manifest.json").read_bytes())
        self.assertEqual((l2["total_sessions"], l2["max_decisions"]), (170, 300))
        _answer_shards(l2, backend, "l2_segmentation")
        self.assertEqual(gui.main(["import-l2-export-l3", *self.args, *common]), 0)
        l3 = json.loads((self.out/"l3_manifest.json").read_bytes())
        self.assertEqual(l3["decision_work_items"], 300)
        self.assertIsNone(l3["budget_update"]["observed_tokens"])
        _answer_shards(l3, backend, "l3_judgement")
        self.assertEqual(gui.main(["import-l3-score", *self.args, *common, "--no-install-id"]), 0)
        submission = json.loads((self.out / "anonymous_submission.json").read_bytes())
        validate_research_submission(submission)
        self.assertEqual(submission["capability_profile"]["coverage"]["sampling"]["run_mode"], "light")

    def test_overrun_pauses_before_l3_and_requires_exact_revision(self):
        worker = Receipts()
        worker.size = 500_000
        confirm_fixture(self.snap, self.out, mode="light")
        with patch.object(cli, "resolve_routed_backends", return_value=route(worker)) as router:
            self.assertEqual(cli.main([*self.args, "--no-submission"]), 3)
            self.assertNotIn("l3_judgement", worker.requests)
            self.assertEqual(cli.main([*self.args, "--no-submission"]), 3)
            self.assertEqual(router.call_count, 1)
            state = budget.read(self.out)
            with self.assertRaises(ValueError):
                budget.confirm(self.out, state["quote"]["id"], "continue")
            budget.confirm(self.out, state["revision"]["quote_id"], "continue")
            count = len(worker.requests)
            worker.size = 123
            self.assertEqual(cli.main([*self.args, "--no-submission"]), 0)
            self.assertEqual(worker.requests[count:], ["l3_judgement"]*300)
            self.assertEqual(run_usage.load(self.out, state)["combined"]["attempts"], count+300)

    def test_choice_binds_snapshot_flags_and_only_available_budgets(self):
        options = self.preview()
        fresh = self.preview()
        for snippet in ("secret-", "choice-", "/project", "roster", str(self.snap)):
            self.assertNotIn(snippet, json.dumps(options))
        with self.assertRaises(ValueError):
            budget.confirm(self.out, options["quote_id"], "light")
        with self.assertRaises(ValueError):
            budget.confirm(self.out, fresh["quote_id"], "custom")
        budget.confirm(self.out, fresh["quote_id"], "standard")
        with patch.object(cli, "resolve_routed_backends", side_effect=AssertionError):
            for extra in (["--full"], ["--workers","2"], ["--seed","42"], ["--model","different"],
                          ["--backend","claude_cli"], ["--backend","openai_http"], ["--allow-paid-api"],
                          ["--no-batch"], ["--max-sessions","100"], ["--client","other"]):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    cli.main(self.args+extra)
            with (self.snap/"manifest.json").open("a") as file:
                file.write(" ")
            with self.assertRaises(ValueError):
                cli.main(self.args)

    def test_full_is_a_first_class_choice_on_an_ordinary_preflight(self):
        preview = self.preview()
        self.assertEqual(list(preview["options"]), ["standard", "light", "full"])
        self.assertIn("标准评测（推荐）", preview["message_zh"])
        self.assertIn("大量 token", preview["message_zh"])
        self.assertNotIn("自定义", preview["message_zh"])
        option = preview["options"]["full"]
        self.assertEqual(option["sessions"], 176)
        self.assertIsNone(option["max_sessions"])
        self.assertIsNone(option["l3_decision_limit"])
        budget.confirm(self.out, preview["quote_id"], "full")
        with patch.object(cli, "resolve_routed_backends", return_value=route(Receipts())):
            self.assertEqual(cli.main([*self.args, "--no-install-id"]), 0)
        record = json.loads((self.out / "anonymous_submission.json").read_bytes())
        validate_research_submission(record)
        s = record["capability_profile"]["coverage"]["sampling"]
        self.assertEqual((s["run_mode"], s["sampled_sessions"]), ("full", 176))
        self.assertEqual((s["max_sessions"], s["episodes"]["limit"]), (None, None))
        self.assertEqual(s["episodes"]["unit"], "work_arc")

    def test_gui_full_choice_applies_without_manual_limits(self):
        judge = Fiction()
        q = confirm_fixture(self.snap, self.out, mode="full", host=judge.model_id)
        common = ["--judge-model", judge.model_id]
        self.assertEqual(gui.main(["export-l2", *self.args, *common]), 0)
        info = json.loads((self.out / "l2_manifest.json").read_bytes())
        self.assertEqual(info["total_sessions"], q["quote"]["options"]["full"]["sessions"])
        self.assertEqual(info["sampling_meta"]["run_mode"], "full")
        self.assertIsNone(info["max_decisions"])
        self.assertIsNone(info["max_episodes"])

        _answer_shards(info, judge, "l2_segmentation")
        self.assertEqual(gui.main(["import-l2-export-l3", *self.args, *common]), 0)
        l3 = json.loads((self.out/"l3_manifest.json").read_bytes())
        _answer_shards(l3, judge, "l3_judgement")
        self.assertEqual(gui.main(["import-l3-score", *self.args, *common, "--no-install-id"]), 0)
        data = json.loads((self.out/"anonymous_submission.json").read_bytes())
        validate_research_submission(data)
        meta = data["capability_profile"]["coverage"]["sampling"]
        self.assertEqual((meta["run_mode"], meta["max_sessions"], meta["episodes"]["limit"]),
                         ("full", None, None))
        self.assertEqual(meta["episodes"]["selected_episodes"], meta["episodes"]["eligible_episodes"])

    def test_custom_at_light_caps_stays_local_label_only(self):
        flags = ["--max-sessions", "170", "--max-decisions", "300"]
        preview = self.preview(*flags)
        self.assertEqual(list(preview["options"]), ["custom"])
        with self.assertRaises(ValueError):
            budget.confirm(self.out, preview["quote_id"], "light")
        budget.confirm(self.out, preview["quote_id"], "custom")
        with patch.object(cli, "resolve_routed_backends", return_value=route(Receipts())):
            self.assertEqual(cli.main([*self.args, *flags, "--no-install-id"]), 0)
        record = json.loads((self.out/"anonymous_submission.json").read_bytes())
        validate_research_submission(record)
        s = record["capability_profile"]["coverage"]["sampling"]
        self.assertNotIn("run_mode", s)
        self.assertEqual((s["max_sessions"], s["episodes"]["limit"]), (170, 300))
        self.assertIn("自定义评测", (self.out/"profile_v1.md").read_text(encoding="utf-8"))

    def test_small_history_custom_and_api(self):
        little = self.preview("--limit", "1")
        self.assertEqual(list(little["options"]), ["standard", "light", "full"])
        self.assertIn("三档预计覆盖相同", little["message_zh"])
        custom = self.preview("--max-sessions","170", "--max-decisions","300")
        self.assertEqual(list(custom["options"]), ["custom"])
        self.assertEqual(self.preview("--full")["options"]["full"]["l3_decision_limit"], None)
        quote = self.preview("--base-url", "https://api.deepseek.com/v1", "--model", "deepseek-flash",
                             backend="openai_http")
        self.assertGreater(quote["options"]["standard"]["api_price"]["peak"], 0)
        self.assertIsNone(api_scenario("openai_http", ["deepseek-flash"]*2, "https://other.example", 1000))
        self.assertIsNone(api_scenario("codex_cli", ["deepseek-flash"]*2, "https://api.deepseek.com", 1000))

    def test_quota_does_not_invent_unreported_windows_or_confuse_pct_and_pp(self):
        window = {"usedPercent": 23, "windowDurationMins": 10080, "resetsAt": 2000}
        result = {"rateLimitsByLimitId": {"codex": {"primary": window, "secondary": None, "planType": "sample"},
                                          "other": {"primary": window}}}
        before = quota.windows(result, now=500)
        self.assertEqual(before, [{"minutes": 10080, "remaining_pct": 77, "reset_at": 2000}])
        for invalid in (None, {}, [], {"rateLimits": {"primary": dict(window, usedPercent=True)}}):
            self.assertEqual(quota.windows(invalid, now=500), [])
        after = [dict(before[0],remaining_pct=72)]
        self.assertEqual(quota.window_cost(before, after, 200000, 100000, now=500)[0]["additional_window_pp"],2.5)
        for changed in ({'remaining_pct':76}, {'remaining_pct':95}, {'reset_at':3000}, {'minutes':300}):
            self.assertEqual(quota.window_cost(before, [dict(after[0], **changed)], 200000, 100000, now=500), [])
        self.assertEqual(quota.window_cost(before, after, 200000, 100000, now=2500), [])

    def test_provider_receipts_never_double_count_cached_or_reasoning_tokens(self):
        native = dict(prompt_tokens=100, completion_tokens=5, prompt_cache_hit_tokens=20, prompt_cache_miss_tokens=80)
        self.assertEqual(_request_tokens("openai_http", native),
                         dict(total_tokens=105,uncached_input_tokens=80,cache_read_tokens=20,output_tokens=5))
        for extra in ({"prompt_tokens_details":{"cached_tokens":21}}, {"prompt_cache_miss_tokens":90}):
            got = _request_tokens("openai_http", {**native, **extra})
            self.assertEqual(got, {"total_tokens":105, "output_tokens":5})

    def test_untrusted_mode_cannot_bypass_anonymous_contract(self):
        _, packet = fictional_submission()
        sampling = packet["capability_profile"]["coverage"]["sampling"]
        for kind in ("light","full","other",None):
            sampling["run_mode"] = kind
            with self.assertRaises(ValueError):
                validate_research_submission(packet)
        sampling["run_mode"] = "standard"
        validate_research_submission(packet)

    def test_quote_reference_is_private_and_matches_account_plan_model_and_window(self):
        import time
        prior = self.out
        now = int(time.time())
        tag = {"minutes": 300, "remaining_pct": 81, "reset_at": now+4500}
        before, after = [tag], [{**tag, "remaining_pct": 71}]
        account = {"account": {"type":"chatgpt", "email":"example@invalid.example", "planType":"plus"}}
        with patch("semantic.budget.read_meter", return_value=(before, None)):
            state = confirm_fixture(self.snap, prior, "--model", "example", "--read-quota")
        salt = state["quote"]["id"]
        match = quota.account_match(account, salt)
        self.assertIsNotNone(match)
        self.assertNotEqual(match, quota.account_match(account, salt+"other"))
        self.assertNotEqual(match, quota.account_match(
            {"account": {**account["account"],"planType":"pro"}}, salt))
        self.assertIsNone(quota.account_match({"account":{"type":"apikey"}},salt))
        with patch("semantic.run_usage.read_meter", side_effect=[(before,match),(after,match)]), \
                run_usage.recording(prior, state) as meter:
            meter.models = ["codex_cli:example:effort=low"]*2
            meter.observer("l2")({"total_tokens": 3_000_000}, 5000)
            meter.completed = True
        self.out = self.root / "next"
        self.args[1] = str(self.out)
        def project(model="example", identity=match):
            with patch("semantic.budget.read_meter", return_value=(after, identity)):
                return self.preview("--model", model, "--read-quota", "--quota-reference", str(prior))
        current = project()
        self.assertIn("个百分点", current["message_zh"])
        self.assertNotIn("个百分点", project(identity="different")["message_zh"])
        self.assertNotIn("个百分点", project(model="different")["message_zh"])
        self.assertNotIn(match, json.dumps(current))
        self.assertNotIn("example@", (prior/run_usage.FILE).read_text(encoding="utf-8"))
        self.assertNotIn("example@", (self.out/budget.FILE).read_text(encoding="utf-8"))
        pair = run_usage.load(prior,state)["quota_sample"]
        tokens = current["options"]["standard"]["tokens"]
        self.assertEqual(quota.reference_projection(pair, after, tokens, now=now+35*86400), [])
        self.assertEqual(quota.reference_projection(pair, [dict(tag,minutes=10080)], tokens, now=now), [])
        self.assertEqual(quota.reference_projection(dict(pair, after=[dict(tag,reset_at=now+5400)]),
                                                   after, tokens, now=now), [])

    def test_zero_usage_unreported_attempt_and_recovered_interruption(self):
        state = confirm_fixture(self.snap, self.out)
        with run_usage.recording(self.out, state) as meter:
            meter.observer("canary")({}, 600)
            update = meter.checkpoint(0, 0)
            self.assertIsNone(update["observed_tokens"])
            meter.observer("l2")({"total_tokens":0}, 1300)
        data = run_usage.load(self.out, state)
        self.assertEqual(data["combined"]["observed_tokens"]["total_tokens"], 0)
        self.assertEqual(data["combined"]["observations"]["total_tokens"], 1)
        self.assertEqual(data["combined"]["attempts"], 2)
        data["running"] = True
        budget.save(self.out/run_usage.FILE, data)
        with run_usage.recording(self.out, state) as meter:
            self.assertTrue(meter.summary()["meter_incomplete"])
            meter.observer("l3")({"total_tokens":39}, 700)
        self.assertEqual(run_usage.load(self.out,state)["combined"]["observed_tokens"]["total_tokens"], 39)

    def test_tampered_raw_snapshot_fails_before_calibration(self):
        confirm_fixture(self.snap, self.out, mode="standard")
        with (self.snap/"canonical_sessions.jsonl").open("a") as fp:
            fp.write(" ")
        with self.assertRaisesRegex(ValueError,"hash mismatch"), \
                patch.object(cli, "resolve_routed_backends", side_effect=AssertionError):
            cli.main(self.args)

    def test_no_account_access_when_omitted_and_no_automatic_paid_backend(self):
        with patch("semantic.budget.read_meter",side_effect=AssertionError):
            self.preview()
            quote = self.preview("--model","other", backend="openai_http")
            budget.confirm(self.out, quote["quote_id"], "standard")
            with self.assertRaises(ValueError), patch.object(cli, "resolve_routed_backends", side_effect=AssertionError):
                cli.main([*self.args, "--model","other"])

    def test_changed_gui_manifest_is_rejected_before_export(self):
        worker = Fiction()
        confirm_fixture(self.snap, self.out, host=worker.model_id, mode="light")
        common = [*self.args, "--judge-model", worker.model_id]
        gui.main(["export-l2", *common])
        path = self.out / "l2_manifest.json"
        row = json.loads(path.read_bytes())
        _answer_shards(row, worker, "l2_segmentation")
        row["max_decisions"] = 200
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError,"预算"):
            gui.main(["import-l2-export-l3", *common])
        self.assertFalse((self.out/"l3_manifest.json").exists())
