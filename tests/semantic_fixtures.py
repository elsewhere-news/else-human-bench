"""Read the candidate manifest actually presented to a synthetic judge."""
import json
import re


def prompt_candidates(prompt):
    decoder = json.JSONDecoder()
    for pos in re.finditer(r"(?m)^\[\s*\{", prompt):
        try:
            candidates, _ = decoder.raw_decode(prompt[pos.start():])
        except ValueError:
            continue
        if candidates and all(isinstance(c, dict) and "candidate_id" in c for c in candidates):
            return candidates
    raise AssertionError("Missing L3 candidate manifest")


def scripted_checks(prompt, tiers=None):
    checks = []
    for candidate in prompt_candidates(prompt):
        check = {key: candidate[key] for key in ("candidate_id", "check_id", "event_type", "target")}
        verdict = (tiers or {}).get(check["check_id"], "NO_OPPORTUNITY" if candidate["conditional"] else "BASIC")
        checks.append({**check, "verdict": verdict, "actor_attribution": "human_authored",
                       "evidence_turns": candidate["event_turn_indices"] if verdict != "NO_OPPORTUNITY" else [],
                       "reason": "Synthetic response"})
    return {"checks": checks}


def bind_local_snapshot(folder):
    """Declare the same source policy as a freshly collected, fictional local snapshot."""
    from hashlib import sha256
    from pipeline.inputs import L1_REVISION
    from pipeline.snapshot_policy import POLICY

    files = {}
    for name in ("canonical_sessions.jsonl", "raw_telemetry.json", "card_summary.json", "tool_evidence.sqlite"):
        if (folder / name).is_file():
            files[name] = {"sha256": sha256((folder / name).read_bytes()).hexdigest()}
    (folder / "manifest.json").write_text(json.dumps({
        "project": "else human bench", "source_policy": POLICY, "l1_revision": L1_REVISION, "files": files,
    }), encoding="utf-8")


def confirm_fixture(snapshot, output, *extra, mode=None, host=None):
    """Exercise both real steps without discovering the developer's account."""
    import contextlib
    import io
    from unittest.mock import patch
    from scripts import subagent_bridge
    from semantic import budget
    from scripts.submit_anonymous import _record_consent
    if (output / budget.FILE).exists():
        return budget.read(output)
    _record_consent(output, "local_only", None)
    route = ["--backend", "codex_cli"] if not host else ["--backend", budget.GUI, "--judge-model", host]
    with patch("semantic.subagent_bridge.detect_available_harnesses", return_value=[]), \
            contextlib.redirect_stdout(io.StringIO()):
        subagent_bridge.main(["preflight", "--snapshot", str(snapshot), "--output", str(output),
                               *route, *(x for x in extra if x not in ("--continue-on-error", "--no-submission"))])
        info = json.loads((output / "preflight.json").read_text(encoding="utf-8"))["budget"]
        if info["status"] == "no_model_work":
            return None
        subagent_bridge.main(["confirm-budget", "--output", str(output), "--quote-id", info["quote_id"],
                              "--mode", mode or next(iter(info["options"]))])
    return budget.read(output)
