#!/usr/bin/env python3
"""Build a local personal report. This file can contain excerpts. Do not share it."""
from __future__ import annotations

import hashlib
import json
import platform
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import local_paths as local
from pipeline.cli_diagnostics import RedactingArgumentParser, run_cli
from pipeline.redaction import redact_text
from pipeline.validate import agent_labels
from semantic import budget, run_usage
from semantic.submission import load_bound_snapshot
from semantic.pipeline import _atomic_write_text
from semantic.report_cases import project_evidence, select_cases
from semantic.report_data import project_session
from semantic.report_html import render_html
from semantic.report_review import export_host_review, review_cases


_SWIFT_HTML_TO_PDF = r"""
import AppKit
import Foundation
import WebKit

let args = CommandLine.arguments
guard args.count >= 3 else { exit(2) }
let htmlURL = URL(fileURLWithPath: args[1])
let pdfURL = URL(fileURLWithPath: args[2])

class PDFRenderer: NSObject, WKNavigationDelegate {
    let webView: WKWebView
    let pdfURL: URL
    let window: NSWindow
    init(pdfURL: URL) {
        self.pdfURL = pdfURL
        let rect = NSRect(x: 0, y: 0, width: 794, height: 1123)
        self.window = NSWindow(contentRect: rect, styleMask: [], backing: .buffered, defer: false)
        let cfg = WKWebViewConfiguration()
        self.webView = WKWebView(frame: rect, configuration: cfg)
        super.init()
        self.webView.navigationDelegate = self
    }
    func start(_ url: URL) {
        webView.loadFileURL(url, allowingReadAccessTo: url.deletingLastPathComponent())
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
            let printInfo = NSPrintInfo()
            printInfo.paperSize = NSSize(width: 595.28, height: 841.89) // A4
            printInfo.topMargin = 26
            printInfo.bottomMargin = 26
            printInfo.leftMargin = 26
            printInfo.rightMargin = 26
            printInfo.isHorizontallyCentered = true
            printInfo.isVerticallyCentered = false
            printInfo.horizontalPagination = .fit
            printInfo.verticalPagination = .automatic
            printInfo.jobDisposition = .save
            printInfo.dictionary()[NSPrintInfo.AttributeKey.jobSavingURL] = self.pdfURL

            let op = webView.printOperation(with: printInfo)
            op.showsPrintPanel = false
            op.showsProgressPanel = false
            op.runModal(
                for: self.window,
                delegate: self,
                didRun: #selector(self.didRun(_:success:contextInfo:)),
                contextInfo: nil
            )
        }
    }
    @objc func didRun(_ op: NSPrintOperation, success: Bool, contextInfo: UnsafeMutableRawPointer?) {
        exit(success ? 0 : 1)
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        fputs("Load error: \(error)\n", stderr)
        exit(1)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let renderer = PDFRenderer(pdfURL: pdfURL)
renderer.start(htmlURL)
app.run()
"""


def _compute_breakdowns(eval_dir: Path, snap_dir: Path | None) -> dict:
    rep = json.loads(local.checked(eval_dir / "score_report.json").read_text(encoding="utf-8"))
    with local.open_read(eval_dir / "l2_episodes.jsonl", encoding="utf-8") as fh:
        l2s = [json.loads(l) for l in fh if l.strip()]
    with local.open_read(eval_dir / "l3_judgements.jsonl", encoding="utf-8") as fh:
        l3s = [json.loads(l) for l in fh if l.strip()]

    card = rep.get("m_layer_context") or {}
    sess_meta: dict[tuple[str, str], dict] = {}
    sessions, evidence = [], []
    raw, timezone, verified = {}, None, False
    # Reuse the verified load for monthly counts and only retain short slices
    # explicitly referenced by a non-full-credit item. No tool payloads in memory.
    wanted = {tuple(rec["session_key"]): set() for rec in l3s}
    for rec in l3s:
        for ep in rec.get("episodes", []):
            for item in ep.get("checks", []):
                if item.get("verdict") in ("BASIC", "FAIL"):
                    wanted[tuple(rec["session_key"])].update(
                        i for i in (item.get("evidence_turns") or []) if type(i) is int and i > 0)

    def project(session):
        key = session["client"], session["session_id"]
        index = wanted.get(key)
        return project_session(session), project_evidence(session, indices=index) if index is not None else None

    if snap_dir:
        rows, raw, verified = load_bound_snapshot(rep, snap_dir, project_session=project)
        if verified:
            sessions = [s for s, _ in rows]
            evidence = [s for _, s in rows if s is not None]
            sess_meta = {(row["client"], row["session_id"]): row for row in sessions}
            manifest_file = local.checked(snap_dir / "manifest.json")
            card_file = local.checked(snap_dir / "card_summary.json")
            if manifest_file.is_file():
                manifest = json.loads(manifest_file.read_bytes())
                timezone = (manifest.get("window") or {}).get("timezone")
                expected = manifest.get("files", {}).get("card_summary.json", {}).get("sha256")
                if expected and card_file.is_file():
                    payload = card_file.read_bytes()
                    if hashlib.sha256(payload).hexdigest() != expected:
                        raise ValueError("Report card does not match the snapshot manifest")
                    card = json.loads(payload)

    by_client = defaultdict(lambda: {"points": 0.0, "weight": 0.0, "sess": 0, "turns": 0, "s": 0, "b": 0, "f": 0, "ex": 0})
    by_month = defaultdict(lambda: {"points": 0.0, "weight": 0.0, "sess": 0, "s": 0, "b": 0, "f": 0})
    cond_deleg = {"STRONG": 0, "BASIC": 0, "FAIL": 0}
    # Only the old combined question attributed delegation to D4-C1.
    delegation_check = "D4-C2" if "D4-C2" in (rep.get("checks") or {}) else "D4-C1"
    ai_select = {"STRONG": 0, "BASIC": 0, "FAIL": 0}

    l3_by_key = {tuple(s["session_key"]): s for s in l3s}
    for s2 in l2s:
        s3 = l3_by_key.get(tuple(s2["session_key"]), {})
        cl, sid = s2["session_key"]
        by_client[cl]["sess"] += 1
        by_client[cl]["turns"] += s2.get("total_turns", 0)
        month = (sess_meta.get((cl, sid), {}).get("started_at") or "")[:7]
        if month:
            by_month[month]["sess"] += 1
        for ep in s3.get("episodes") or []:
            by_client[cl]["ex"] += len(ep.get("excluded_model_only") or [])
            for c in ep.get("checks") or []:
                v = c.get("verdict")
                if v not in ("STRONG", "BASIC", "FAIL"):
                    continue
                k = "s" if v == "STRONG" else ("b" if v == "BASIC" else "f")
                weight = ep.get("inclusion_weight", 1.0)
                points = weight * {"s": 1.0, "b": 0.5, "f": 0.0}[k]
                by_client[cl]["points"] += points
                by_client[cl]["weight"] += weight
                by_client[cl][k] += 1
                if month:
                    by_month[month]["points"] += points
                    by_month[month]["weight"] += weight
                    by_month[month][k] += 1
                attr = c.get("actor_attribution")
                if c.get("check_id") == delegation_check and attr == "human_conditional_delegation":
                    cond_deleg[v] += 1
                elif attr == "human_selected_ai_proposal":
                    ai_select[v] += 1

    client_rows = []
    labels = agent_labels(set(by_client) | {key[0] for key in sess_meta})
    for cl, st in sorted(by_client.items(), key=lambda kv: -(kv[1]["s"] + kv[1]["b"] + kv[1]["f"])):
        n = st["s"] + st["b"] + st["f"]
        score = (st["points"] / st["weight"] * 100.0) if n else None
        client_rows.append(
            {
                "client": cl,
                "label": labels[cl],
                "sessions": st["sess"],
                "turns": st["turns"],
                "n": n,
                "score": round(score, 1) if score is not None else None,
                "strong": st["s"],
                "basic": st["b"],
                "fail": st["f"],
                "excluded": st["ex"],
            }
        )

    month_rows = []
    for m in sorted(by_month):
        st = by_month[m]
        n = st["s"] + st["b"] + st["f"]
        if n == 0:
            continue
        score = st["points"] / st["weight"] * 100.0
        month_rows.append(
            {
                "month": m,
                "short": m[5:] + "月",
                "sessions": st["sess"],
                "n": n,
                "score": round(score, 1),
            }
        )

    return {
        "report": rep, "sessions": sessions, "l2": l2s, "l3": l3s,
        "rawM1": raw.get("M1"), "timezone": timezone,
        "materials": (raw.get("M3") or {}).get("material_session_counts"),
        "unlocatedWrites": (raw.get("M3") or {}).get("successful_write_steps_without_path"),
        "cases": select_cases(rep, l3s, eval_dir, snap_dir, sessions=evidence) if verified else [],
        "card": card,
        "clients": client_rows,
        "months": month_rows,
        "cond_deleg": cond_deleg,
        "ai_select": ai_select,
    }


def _export_pdf_chromium(html_path: Path, pdf_path: Path) -> bool:
    browsers = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        local.find_program("chromium") or "",
        local.find_program("google-chrome") or "",
    ]
    browser = next((path for b in browsers if b and (path := local.executable(b))), None)
    if not browser:
        return False
    with tempfile.TemporaryDirectory(prefix="ehb_pdf_profile_", dir=local.temporary_root()) as tmpdir:
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-pdf-header-footer",
            f"--user-data-dir={tmpdir}",
            f"--print-to-pdf={pdf_path.resolve()}",
            html_path.resolve().as_uri(),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            return False
    return proc.returncode == 0 and pdf_path.is_file() and pdf_path.stat().st_size > 1000


def _export_pdf_macos_webkit(html_path: Path, pdf_path: Path) -> bool:
    if platform.system() != "Darwin":
        return False
    swift = local.find_program("swift")
    if not swift:
        return False
    with tempfile.NamedTemporaryFile("w", dir=local.temporary_root(), suffix=".swift", delete=False, encoding="utf-8") as fh:
        fh.write(_SWIFT_HTML_TO_PDF)
        swift_script = Path(fh.name)
    try:
        proc = subprocess.run(
            [swift, str(swift_script), str(html_path.resolve()), str(pdf_path.resolve())],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False
    finally:
        swift_script.unlink(missing_ok=True)
    return proc.returncode == 0 and pdf_path.is_file() and pdf_path.stat().st_size > 1000


def _export_pdf(html_path: Path, pdf_path: Path) -> bool:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if _export_pdf_chromium(html_path, pdf_path):
        return True
    return _export_pdf_macos_webkit(html_path, pdf_path)


def main(argv: list[str] | None = None) -> int:
    parser = RedactingArgumentParser(description=__doc__)
    parser.add_argument("--eval-dir", type=Path, required=True, help="Directory with score_report.json, l2/l3 jsonl")
    parser.add_argument("--snapshot", type=Path, help="Corresponding L1 snapshot dir for M1-M5 backdrop & timestamps")
    parser.add_argument("--html-out", type=Path, help="Output HTML path")
    parser.add_argument("--pdf-out", type=Path, help="Optional output PDF path")
    parser.add_argument("--title", default="个人 AI 协作报告")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review-backend", choices=["codex_cli", "claude_cli"],
                      help="During an authorized run only, explain up to three choices in one subscription request.")
    mode.add_argument("--export-review", action="store_true", help="Prepare at most one host review for this run.")
    mode.add_argument("--host-review", type=Path, help="Read a bound review reply without a new request.")
    args = parser.parse_args(argv)
    local.check_arguments(args)

    if args.review_backend or args.export_review:
        from pipeline.snapshot_policy import require_current
        require_current(args.snapshot)
        state = budget.require_active(args.eval_dir, snapshot=args.snapshot, backend=args.review_backend or budget.GUI)
    data = _compute_breakdowns(args.eval_dir, args.snapshot)
    html_out = args.html_out or (args.eval_dir / "else-human-bench-2026-report.html")
    cases, report = data["cases"], data["report"]
    if args.review_backend:
        with run_usage.recording(args.eval_dir, state, report=True) as meter:
            data["reviews"] = review_cases(cases, report, args.eval_dir, backend=args.review_backend, meter=meter)
    else:
        data["reviews"] = review_cases(cases, report, args.eval_dir, host_review=args.host_review)
    saved = budget.read(args.eval_dir, required=False)
    if saved and saved["choice"] not in (None, budget.STOP):
        totals = run_usage.load(args.eval_dir, saved)
        if totals:
            data["run_totals"] = totals
    _atomic_write_text(html_out, render_html(data, title=args.title))
    if args.export_review:
        path = export_host_review(cases, report, args.eval_dir)
        if path:
            print("review_prompt_ready")
    if args.review_backend or args.host_review:
        print("review_applied" if data["reviews"] else "review_skipped")
    print(redact_text(f"HTML → {html_out}"))

    if args.pdf_out:
        ok = _export_pdf(html_out, args.pdf_out)
        if ok:
            print(redact_text(f"PDF  → {args.pdf_out} ({args.pdf_out.stat().st_size:,} bytes)"))
        else:
            print("PDF export skipped (no compatible renderer succeeded); open HTML in Safari/Chrome and Print → Save as PDF.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(main))
