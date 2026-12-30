#!/usr/bin/env python3
"""CLI for the Host-Native Concurrent Subagent Bridge (Phase 3 / L4).

Subcommands:
  preflight             Check L1 snapshot readiness (low-log / web-only / capture-degraded) & tracks
  confirm-budget        Record the explicit choice for this local preview
  calibrate-host        Re-estimate from actual usage of the first approved L2 worker(s)
  status                Inspect the active stage and reservations without consuming receipts
  resume                Reserve a batch of unclaimed packets and print the worker paths
  release               Replace a reservation only after its worker is confirmed stopped
  export-canary         Check canary cache or export 20-case synthetic canary prompts for host subagents
  score-canary          Score host-subagent synthetic canary outputs and update persistent SQLite cache
  export-l2             Export cache-aware L2 windows in bounded worker packets
  import-l2-export-l3   Validate L2, request action reviews if needed, then export L3 (exit 2 on receipt errors)
  import-l3-score       Validate L3 outputs (exit 2 w/ retry shards on error), score, build submission & optional HTML
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import local_paths as local
from pipeline.cli_diagnostics import RedactingArgumentParser, run_cli
from pipeline.redaction import redact_data, redact_text
from semantic import budget, dispatch, run_usage
from semantic.canary import DEFAULT_CANARY_CACHE_PATH
from semantic.sampler import DEFAULT_MAX_DECISIONS, DEFAULT_MAX_SESSIONS
from semantic.subagent_bridge import (
    DEFAULT_MAX_ITEMS_PER_SHARD,
    DEFAULT_SOFT_MAX_BYTES,
    DEFAULT_TARGET_WORKERS,
    export_canary_pack,
    export_l2_shards,
    import_l2_and_export_l3,
    import_l3_and_score,
    preflight_snapshot,
    score_canary_pack,
)


def main(argv: list[str] | None = None) -> int:
    try:
        return execute(argv)
    except run_usage.BudgetPause as pause:
        print(json.dumps(pause.event, ensure_ascii=False))
        return 3


def _dispatch_summary(result, enabled):
    """Keep hundreds of private file paths out of a host's parent context."""
    if not enabled:
        return result
    summary = {k: result[k] for k in (
        "status", "retry_stage", "total_sessions", "cached_sessions", "total_work_items",
        "total_episodes", "cached_episodes", "input_limit_episodes", "decision_work_items", "budget_update",
    ) if k in result}
    if "binding" in result:
        summary.update(run_id=result["binding"]["run_id"], stage=result["binding"]["stage"])
    summary["shard_count"] = len(result.get("retry_shards", result.get("shards", [])))
    summary["next"] = "status"
    return summary


def execute(argv):
    parser = RedactingArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--snapshot", type=Path, required=True)
    p_pre.add_argument("--output", type=Path)

    p_pre.add_argument("--backend", default="auto", choices=("auto", *budget.SUBSCRIPTIONS, *budget.PAID, budget.GUI))
    p_pre.add_argument("--judge-model", help="Host model for native GUI dispatch")
    p_pre.add_argument("--host-billing", choices=("unknown", "api", "subscription"),
                       help="How the host bills its own child sessions, if known")
    p_pre.add_argument("--host-overhead-tokens", type=int,
                       help="Known fixed context tokens per host child session, excluding its task")
    p_pre.add_argument("--quota-reference", type=Path, help="Previous exclusive Codex evaluation directory")
    p_pre.add_argument("--read-quota", action="store_true", help="Read Codex time windows without a model turn")
    p_pre.add_argument("--model")
    p_pre.add_argument("--l2-model")
    p_pre.add_argument("--l3-model")
    p_pre.add_argument("--reasoning-effort")
    p_pre.add_argument("--base-url")
    p_pre.add_argument("--max-retries", type=int, default=3)
    p_pre.add_argument("--focused-context", action="store_true", help="Experimental local CLI comparison")
    p_pre.add_argument("--skip-canary", action="store_true")
    p_pre.add_argument("--batch", action=argparse.BooleanOptionalAction, default=True)
    p_pre.add_argument("--codex-judge-only", action=argparse.BooleanOptionalAction, default=None)

    p_confirm = sub.add_parser("confirm-budget")
    p_confirm.add_argument("--output", type=Path, required=True)
    p_confirm.add_argument("--quote-id", required=True)
    p_confirm.add_argument("--mode", required=True, choices=("standard", "light", "custom", "full", "continue", budget.STOP))

    p_host = sub.add_parser("calibrate-host", help="Update the budget using completed L2 child sessions")
    p_host.add_argument("--output", type=Path, required=True)
    p_host.add_argument("--quote-id", required=True, help="ID of the original approved estimate")
    p_host.add_argument("--run-id", required=True, help="Active L2 run ID from status or resume")
    p_host.add_argument("--sample-shards", type=int, required=True, help="First N initial L2 shards")
    p_host.add_argument("--sample-tokens", type=int, required=True, help="Total usage of these N full sessions")
    p_host.add_argument("--elapsed-seconds", type=float, help="Sum of individual session durations")

    for action in ("status", "resume", "release"):
        progress = sub.add_parser(action)
        progress.add_argument("--output", type=Path, required=True)
        progress.add_argument("--stage", choices=("l2", "action_review", "l3"),
                              help="Require this specific stage to still be active")
        if action == "resume":
            progress.add_argument("--limit", type=int, default=1, help="Maximum new reservations")
            progress.add_argument("--confirmed-idle", action="store_true",
                                  help="Include legacy untracked work after checking no worker is running")
        if action == "release":
            progress.add_argument("--claim-id", required=True,
                                  help="Reservation of a worker confirmed stopped by the host")

    p_ec = sub.add_parser("export-canary")
    p_ec.add_argument("--output", type=Path, required=True)
    p_ec.add_argument("--judge-model", required=True)
    p_ec.add_argument("--canary-cache", type=Path, default=DEFAULT_CANARY_CACHE_PATH)
    p_ec.add_argument("--no-cache", action="store_true")

    p_sc = sub.add_parser("score-canary")
    p_sc.add_argument("--output", type=Path, required=True)
    p_sc.add_argument("--judge-model", required=True)
    p_sc.add_argument("--canary-cache", type=Path, default=DEFAULT_CANARY_CACHE_PATH)
    p_sc.add_argument("--no-cache", action="store_true")

    p_l2 = sub.add_parser("export-l2")
    p_l2.add_argument("--snapshot", type=Path, required=True)
    p_l2.add_argument("--output", type=Path, required=True)
    p_l2.add_argument("--judge-model", required=True)
    p_l2.add_argument("--cache", type=Path)
    for stage in (p_pre, p_l2):
        stage.add_argument("--workers", type=int, default=DEFAULT_TARGET_WORKERS)
        stage.add_argument("--soft-max-bytes", type=int, default=DEFAULT_SOFT_MAX_BYTES)
        stage.add_argument("--max-items-per-shard", type=int, default=DEFAULT_MAX_ITEMS_PER_SHARD,
                          help="Cap on work items per GUI packet; L2 groups only eligible short sessions, up to 3; 1 isolates each item")
        stage.add_argument("--session-id", action="append", default=[])
        stage.add_argument("--client", action="append", default=[])
        stage.add_argument("--limit", type=int)
        stage.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
        l3_sample = stage.add_mutually_exclusive_group()
        l3_sample.add_argument("--max-decisions", type=int,
                               help=f"Override the L3 point cap (default: 435 to {DEFAULT_MAX_DECISIONS}, based on selected sessions)")
        l3_sample.add_argument("--max-episodes", type=int, help="Use work-arc sampling with this L3 limit")
        stage.add_argument("--full", action="store_true", help="Use all readable sessions and judge all eligible work arcs")
        stage.add_argument("--sample-stratified", type=int)
        stage.add_argument("--seed", type=int, default=20261127)

    p_l3 = sub.add_parser("import-l2-export-l3")
    p_l3.add_argument("--snapshot", type=Path, required=True)
    p_l3.add_argument("--output", type=Path, required=True)
    p_l3.add_argument("--judge-model", required=True)
    p_l3.add_argument("--l3-judge-model")
    p_l3.add_argument("--workers", type=int, default=DEFAULT_TARGET_WORKERS)
    p_l3.add_argument("--soft-max-bytes", type=int, help="Override the soft byte limit inherited from L2")
    p_l3.add_argument("--max-items-per-shard", type=int, help="Override the GUI item limit inherited from L2")
    p_l3.add_argument("--allow-partial", action="store_true")

    p_sc3 = sub.add_parser("import-l3-score")
    p_sc3.add_argument("--snapshot", type=Path, required=True)
    p_sc3.add_argument("--output", type=Path, required=True)
    p_sc3.add_argument("--judge-model")
    p_sc3.add_argument("--host-harness", default="gui_agent")
    p_sc3.add_argument("--execution-mode", default="host_subagent")
    p_sc3.add_argument("--allow-partial", action="store_true")
    p_sc3.add_argument("--build-html", action="store_true", help="Generate the local personal HTML report")
    p_sc3.add_argument("--export-review", action="store_true",
                       help="Offer one short explanation request after the local report is saved")
    p_sc3.add_argument("--no-install-id", action="store_true", help="Omit the anonymous installation deduplication hash")
    for stage in (p_l2, p_l3, p_sc3):
        stage.add_argument("--summary-only", action="store_true",
                           help="Print counts instead of dispatch paths. Use status and resume for batches.")

    args = parser.parse_args(argv)
    local.check_arguments(args)

    if args.cmd in {"preflight", "export-l2", "import-l2-export-l3"} or getattr(args, "export_review", False):
        from pipeline.snapshot_policy import require_current
        require_current(args.snapshot)
    if args.cmd == "preflight":
        res = preflight_snapshot(args.snapshot, output_dir=args.output, budget_args=args)
        print(json.dumps(redact_data(res), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "confirm-budget":
        print(json.dumps(budget.confirm(args.output, args.quote_id, args.mode), ensure_ascii=False))
        return 0

    if args.cmd == "calibrate-host":
        res = run_usage.calibrate_host(args.output, args.quote_id, args.sample_shards, args.sample_tokens,
                                       args.elapsed_seconds, args.run_id)
        print(json.dumps(redact_data(res), ensure_ascii=False, indent=2))
        return 0

    if args.cmd in {"status", "resume", "release"}:
        if args.cmd == "status":
            res = dispatch.status(args.output, stage=args.stage)
        else:
            budget.require_active(args.output, backend=budget.GUI)
            if args.cmd == "resume":
                res = dispatch.resume(args.output, stage=args.stage, limit=args.limit,
                                      confirmed_idle=args.confirmed_idle)
            else:
                res = dispatch.release(args.output, stage=args.stage, claim_id=args.claim_id)
        print(json.dumps(redact_data(res), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export-canary":
        budget.apply(args, gui=True, canary=True)
        res = export_canary_pack(
            args.output,
            judge_model=args.judge_model,
            canary_cache_path=None if args.no_cache else args.canary_cache,
        )
        print(json.dumps(redact_data(res), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "score-canary":
        budget.apply(args, gui=True, canary=True)
        res = score_canary_pack(
            args.output,
            judge_model=args.judge_model,
            canary_cache_path=None if args.no_cache else args.canary_cache,
        )
        compact = {k: v for k, v in res.items() if k not in ("l2_canary", "l3_canary")}
        compact["l2"] = {
            k: res["l2_canary"].get(k)
            for k in ("passed", "stage_accuracy", "event_recall", "forbidden_failures", "valid_cases", "total_cases")
        }
        compact["l3"] = {
            k: res["l3_canary"].get(k)
            for k in ("passed", "verdict_agreement", "leniency_bias", "guard_failures", "valid_cases", "total_cases")
        }
        print(json.dumps(redact_data(compact), ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 1

    if args.cmd == "export-l2":
        state = budget.apply(args, gui=True)
        manifest = export_l2_shards(
            args.snapshot,
            args.output,
            judge_model=args.judge_model,
            target_workers=args.workers,
            soft_max_bytes=args.soft_max_bytes,
            max_items_per_shard=args.max_items_per_shard,
            cache_path=args.cache,
            session_ids=set(args.session_id) or None,
            clients=set(args.client) or None,
            limit=args.limit,
            max_sessions=args.max_sessions,
            max_episodes=args.max_episodes,
            max_decisions=args.max_decisions,
            force_full=args.full,
            stratified_sample=args.sample_stratified,
            sample_seed=args.seed, budget_state=state,
        )
        compact = {k: v for k, v in manifest.items() if k not in ("session_meta", "session_weights")}
        print(json.dumps(redact_data(_dispatch_summary(compact, args.summary_only)), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "import-l2-export-l3":
        state = budget.apply(args, gui=True, canary=True)
        res = import_l2_and_export_l3(
            args.snapshot,
            args.output,
            judge_model=args.judge_model,
            l3_judge_model=args.l3_judge_model, budget_state=state,
            target_workers=args.workers,
            soft_max_bytes=args.soft_max_bytes,
            max_items_per_shard=args.max_items_per_shard,
            allow_partial=args.allow_partial,
        )
        compact = {k: v for k, v in res.items() if k not in ("ep_meta", "episode_weights")}
        print(json.dumps(redact_data(_dispatch_summary(compact, args.summary_only)), ensure_ascii=False, indent=2))
        return 2 if res.get("status") == "needs_retry" else 0

    if args.cmd == "import-l3-score":
        state = budget.require_active(args.output, backend=budget.GUI, snapshot=args.snapshot)
        if args.judge_model and budget._hash(args.judge_model) != state["quote"]["gui_model"]:
            raise ValueError("当前宿主模型与预检不一致。")
        res = import_l3_and_score(
            args.snapshot,
            args.output,
            judge_model=args.judge_model,
            host_harness=args.host_harness,
            execution_mode=args.execution_mode,
            allow_partial=args.allow_partial,
            install_id_enabled=not args.no_install_id,
        )
        if res.get("status") == "needs_retry":
            print(json.dumps(redact_data(_dispatch_summary(res, args.summary_only)), ensure_ascii=False, indent=2))
            return 2

        if args.build_html:
            html_out = args.output / "else-human-bench-report.html"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "scripts" / "build_report.py"),
                    "--eval-dir",
                    str(args.output),
                    "--snapshot",
                    str(args.snapshot),
                    "--html-out",
                    str(html_out),
                    *(["--export-review"] if args.export_review else []),
                ],
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            if proc.returncode == 0:
                res["html_report_path"] = str(html_out)
                if args.export_review and "review_prompt_ready" in proc.stdout.splitlines():
                    res["review_prompt_path"] = str(args.output / "report_review_prompt.json")
            else:
                res["html_report_error"] = redact_text((proc.stderr or proc.stdout).strip())[:300]

        print(json.dumps(redact_data(res), ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(run_cli(main))
