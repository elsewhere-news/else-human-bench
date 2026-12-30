"""Local host-worker reservations. The host alone can confirm that a worker stopped."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import secrets
import time

from pipeline import local_paths as local
from pipeline.file_lock import exclusive_lock
from pipeline.snapshot_policy import require_current
from . import budget, subagent_bridge as bridge


_STATES = ("pending", "retry_pending", "in_flight", "returned", "invalid", "partial", "untracked", "superseded")
_TASK_FIELDS = ("shard_id", "read_paths", "page_count", "page_bytes", "receipt_id", "output_path",
                "item_count", "needs_multi_read", "size_kb")


def _optional(path):
    try:
        data = bridge._read_json(local.artifact(path))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("Invalid dispatch file.")
    return data


def _active(folder, stage):
    """Only follow descendants of the current L2 export, never a prior run's manifest."""
    l2 = _optional(folder / "l2_manifest.json")
    if not l2:
        raise ValueError("No exported L2 manifest in this directory.")
    parent = l2["binding"]["run_id"]
    current = l2
    for name, key in (("l3", "l2_run_id"), ("action_review", "parent_run_id")):
        later = _optional(folder / (name + "_manifest.json"))
        if later is None:
            continue
        source = later if name == "l3" else later["binding"]
        if source.get(key) == parent:
            current = later
            break
    else:
        name = "l2"
    binding = current["binding"]
    if (stage is not None and name != stage) or binding["stage"] != name:
        raise ValueError("Stage differs from the active manifest. Check status first.")
    if not re.fullmatch("[a-f0-9]{32}", binding["run_id"]):
        raise ValueError("Invalid dispatch run.")
    return l2, current


def _authorize(folder, l2, manifest):
    state = budget.require_active(folder, backend=budget.GUI, optional=True)
    snapshot = local.checked(l2["snapshot_dir"])
    require_current(snapshot)
    model, sha = l2["judge_model"], l2["snapshot_manifest_sha256"]
    binding = manifest["binding"]
    stage = binding["stage"]
    if state:
        _check_sample(state, l2)
        quote = state["quote"]
        plan = quote["options"][state["choice"]]
        if (quote["gui_model"] != budget._hash(model) or quote["snapshot"] != sha
                or quote["manifest"] != budget._manifest_digest(snapshot)
                or l2["sampling_meta"].get("run_mode") != state["choice"]
                or l2["sample_salt"] != str(quote["seed"])
                or l2["max_decisions"] != plan["l3_decision_limit"]
                or l2["max_episodes"] != plan["arc_limit"]
                or budget._hash(sorted(l2["session_meta"])) != plan["roster"]):
            raise ValueError("Dispatch does not match the approved snapshot, host model or sample.")
    if l2["binding"] != bridge._binding("l2", model, sha, l2["binding"]["run_id"]):
        raise ValueError("L2 input or worker protocol changed.")
    if stage == "l3":
        if (not bridge._binding_matches(binding, stage, model, sha, binding["run_id"])
                or binding.get("selection_sha256") != bridge._l3_selection_sha(manifest)
                or manifest["l2_sampling_sha256"] != bridge._l2_sampling_sha(l2)):
            raise ValueError("L3 input or worker protocol changed.")
    if stage == "action_review":
        base = {k: v for k, v in binding.items() if k not in ("parent_run_id", "inventory_sha256")}
        if base != bridge._binding(stage, model, sha, binding["run_id"]):
            raise ValueError("Review input or worker protocol changed.")
    return state


def _check_sample(state, l2):
    sample = state.get("host_sample")
    if sample and sample.get("run_id") != l2["binding"]["run_id"]:
        raise ValueError("宿主用量样本不属于当前 L2 任务，请核对原评测目录。")


def _ledger_path(folder, binding):
    return local.artifact(folder / (binding["stage"] + "_shards") / binding["run_id"] / "dispatch.json")


def _shards(manifest):
    specs = manifest["shards"] + manifest.get("retry_shards", [])
    shards = {s["shard_id"]: s for s in specs}
    if len(shards) != len(specs):
        raise ValueError("Duplicate shard identifiers in the active manifest.")
    return shards


def _ledger(path, manifest, shards):
    signature = bridge._digest(manifest["binding"])
    record = _optional(path)
    if record is None:
        return {"binding_digest": signature, "claims": {}}
    if (record.get("binding_digest") != signature or not isinstance(record.get("claims"), dict)
            or not isinstance(record.get("finished", {}), dict)):
        raise ValueError("Invalid dispatch ledger for this run.")
    claims = set()
    for sid, row in record["claims"].items():
        if (sid not in shards or not isinstance(row, dict)
                or not re.fullmatch(r"(?:shard|retry)_[0-9]+", sid)
                or row.get("input") != shards[sid]["binding"]["input_sha256"]
                or not isinstance(row.get("claim_id"), str)
                or not re.fullmatch("[a-f0-9]{16}", row["claim_id"]) or row["claim_id"] in claims
                or type(row.get("claimed_at")) is not int):
            raise ValueError("Reservation does not match the active packet.")
        claims.add(row["claim_id"])
    return record


def _report_digest(folder):
    try:
        with local.open_read(local.artifact(folder / "score_report.json"), "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except FileNotFoundError:
        return None


def mark_complete(output, manifest, execution_status):
    """Called under the bridge lock after a successful score and submission build."""
    folder = local.artifact(output)
    path = _ledger_path(folder, manifest["binding"])
    shards = _shards(manifest)
    ledger = _ledger(path, manifest, shards)
    ledger["finished"] = dict(status=execution_status, report=_report_digest(folder),
                              inventory=bridge._digest(list(shards)))
    budget.save(path, ledger)


def _inspect(folder, manifest):
    """Return structural status only. Import still performs full per-item validation."""
    binding = manifest["binding"]
    stage = binding["stage"]
    shards = _shards(manifest)
    path = _ledger_path(folder, binding)
    ledger = _ledger(path, manifest, shards)
    items, results, problems = bridge._read_shards(manifest, folder, read_only=True)
    # Each retry supersedes only its own items. Keep the unchallenged portion
    # of a partial parent receipt. Never redispatch a whole partial packet.
    latest = {key: sid for sid, shard in shards.items() for key in shard["item_ids"]}
    states = {}
    for sid, shard in shards.items():
        active = {key for key in shard["item_ids"] if latest[key] == sid}
        if not active:
            state = "superseded"
        elif active <= results.keys() and all(isinstance(results[key], dict) for key in active):
            state = "returned"
        elif any(key in results for key in active):
            state = "partial" if any(isinstance(results.get(key), dict) for key in active) else "invalid"
        elif any(key in problems for key in active) or len(active) != len(shard["item_ids"]):
            state = "invalid"
        elif sid in ledger["claims"]:
            state = "in_flight"
        elif "receipt_id" not in shard:
            # Legacy hosts may already be working without a dispatch ledger.
            state = "untracked"
        else:
            state = "retry_pending" if sid.startswith("retry_") else "pending"
        states[sid] = state
    finished = ledger.get("finished", {})
    completion = None
    if (stage == "l3" and finished.get("status") in ("completed", "partial")
            and finished.get("inventory") == bridge._digest(list(shards))
            and finished.get("report") and finished["report"] == _report_digest(folder)):
        completion = finished["status"]
    return shards, states, items, path, ledger, completion


def _summary(binding, states, ledger, workers, completion):
    counts = {key: 0 for key in _STATES}
    in_flight, untracked, needs_import = [], [], []
    for sid, state in states.items():
        counts[state] += 1
        if state == "in_flight":
            row = ledger["claims"][sid]
            in_flight.append(dict(shard_id=sid, claim_id=row["claim_id"], claimed_at=row["claimed_at"]))
        elif state == "untracked":
            untracked.append(sid)
        elif state in ("invalid", "partial"):
            needs_import.append(sid)
    stage = binding["stage"]
    command = "import-l3-score" if stage == "l3" else "import-l2-export-l3"
    if completion:
        command = "done"
    elif counts["in_flight"] >= workers:
        command = "wait"
    elif counts["pending"] or counts["retry_pending"]:
        command = "resume"
    elif untracked:
        command = "check_host"
    elif in_flight:
        command = "wait"
    return dict(stage=stage, run_id=binding["run_id"], validation="receipt_only",
                counts=dict(total=len(states), **counts), in_flight=in_flight,
                untracked=untracked, needs_import=needs_import, next=command, completion=completion)


def status(output, *, stage=None):
    """Inspect only. Do not sanitize, rewrite or create any receipts or ledgers."""
    folder = local.artifact(output)
    lock = local.artifact(folder / ".bridge.lock")
    if not lock.is_file():
        raise ValueError("No exported run. Check the output directory.")
    with local.open_read(lock, "rb") as stream, exclusive_lock(stream):
        l2, manifest = _active(folder, stage)
        _, states, _, _, ledger, completion = _inspect(folder, manifest)
        result = _summary(manifest["binding"], states, ledger, l2["suggested_workers"], completion)
        state = budget.read(folder, required=False)
        if state and state.get("revision"):
            result.update(next="confirm-budget", budget_status="needs_budget_confirmation",
                          quote_id=state["revision"]["quote_id"])
        elif state and state.get("choice") == budget.STOP:
            result.update(next="stopped", budget_status="stopped")
        elif state and not state.get("choice"):
            result.update(next="confirm-budget", budget_status="awaiting_confirmation",
                          quote_id=state["quote"]["id"])
        return result


@contextmanager
def _locked(output, stage):
    folder = local.artifact(output)
    with bridge._locked_eval_dir(folder) as stream, exclusive_lock(stream), budget.lock(folder):
        l2, manifest = _active(folder, stage)
        state = _authorize(folder, l2, manifest)
        workers = state["quote"]["workers"] if state else l2["suggested_workers"]
        yield manifest, workers, _inspect(folder, manifest)


def resume(output, *, stage=None, limit=1, confirmed_idle=False):
    """Atomically reserve up to limit new packets before the host actually spawns them."""
    if type(limit) is not int or limit < 1:
        raise ValueError("Dispatch limit must be a positive integer.")
    with _locked(output, stage) as (manifest, workers, scanned):
        shards, states, _, path, ledger, completion = scanned
        available = min(limit, workers - sum(s == "in_flight" for s in states.values()))
        tasks = []
        for sid, state in states.items():
            if completion or len(tasks) >= available:
                break
            if state not in ("pending", "retry_pending") and not (state == "untracked" and confirmed_idle):
                continue
            shard = shards[sid]
            claim = secrets.token_hex(8)
            ledger["claims"][sid] = dict(claim_id=claim, claimed_at=int(time.time()),
                                         input=shard["binding"]["input_sha256"])
            states[sid] = "in_flight"
            keys = _TASK_FIELDS if "receipt_id" in shard else (*_TASK_FIELDS, "input_path", "worker_prompt_path")
            tasks.append(dict(claim_id=claim, **{k: shard[k] for k in keys if k in shard}))
        if tasks:
            budget.save(path, ledger)
        return dict(_summary(manifest["binding"], states, ledger, workers, completion), shards=tasks)


def release(output, *, stage=None, claim_id):
    """After host-side cancellation, issue a new path. A late reply cannot overwrite it."""
    with _locked(output, stage) as (manifest, _, scanned):
        shards, states, items, path, ledger, completion = scanned
        sid = next((sid for sid, row in ledger["claims"].items()
                    if row["claim_id"] == claim_id and states[sid] == "in_flight"), None)
        if not sid or completion:
            raise ValueError("No pending reservation with that ID. Check status.")
        stage = manifest["binding"]["stage"]
        errors = [dict(item_id=k, errors=["Prior worker stopped without a receipt."])
                  for k in shards[sid]["item_ids"]]
        retries = bridge._retry_failed(local.artifact(Path(output) / (stage + "_manifest.json")),
                                       manifest, errors, items)
        # The manifest is authoritative even if interrupted before recording this timestamp.
        ledger["claims"][sid]["released_at"] = int(time.time())
        budget.save(path, ledger)
        return dict(released=sid, stage=stage, retry_shard_ids=[s["shard_id"] for s in retries])


def guard_import(output, stage):
    """Caller holds .bridge.lock. Do not generate retries or replace a live export."""
    folder = local.artifact(output)
    state = budget.read(folder, required=False) or {}
    if stage == "all" and state.get("host_sample"):
        raise ValueError("已用首批分片校准预算。请用 status / resume 续跑，或在新目录预检。")
    if not local.artifact(folder / "l2_manifest.json").is_file():
        return
    l2, manifest = _active(folder, None)
    _check_sample(state, l2)
    binding = manifest["binding"]
    path = _ledger_path(folder, binding)
    if not path.is_file():
        return
    shards = _shards(manifest)
    ledger = _ledger(path, manifest, shards)
    latest = {key: sid for sid, shard in shards.items() for key in shard["item_ids"]}
    # An existing receipt (valid or not) will be checked by the importer under
    # this same lock. Don't parse the full set of worker prompts twice.
    for sid in set(latest.values()).intersection(ledger["claims"]):
        if not local.artifact(path.parent / (sid + "_out.json")).is_file():
            raise ValueError(f"Workers still in flight. Check status before changing {stage}. "
                             "Release only confirmed stopped workers.")
