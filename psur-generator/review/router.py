"""FastAPI routes for the Senior Reviewer experience.

Mounted by ``server.app`` under ``/review``. Surface:

  POST /review/{run_id}/pack           — build (or rebuild) the review pack
  GET  /review/{run_id}                — the review UI (single-page app)
  GET  /review/{run_id}/pack           — pack JSON
  GET  /review/{run_id}/document       — anchored document HTML fragment
  WS   /review/{run_id}/control        — viewport commands, DOM patches,
                                         diff previews, ledger + agenda state
  POST /review/{run_id}/voice-session  — mint ephemeral Realtime credentials
  POST /review/{run_id}/tool           — voice-agent tool execution
  POST /review/{run_id}/finalize       — regenerate docx + full validation +
                                         session summary artifact
  GET  /review/{run_id}/artifacts      — review artifacts (ledger, summary)
  GET  /review/static/{path}           — UI assets

Tool-call wiring (documented choice): the browser owns the WebRTC peer
connection and its data channel; when the model emits a function call the
browser relays it to ``POST /review/{run_id}/tool`` and returns the JSON
result as the function-call output. This is the simplest reliable wiring —
the backend stays the single authority for pack reads, edit enforcement,
and UI broadcasting (navigation reaches every connected viewer through
the control WebSocket), while no OpenAI credential ever rests in the
browser beyond its short-lived ephemeral session token.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from review.agent_instructions import build_instructions, tool_schemas
from review.edit_engine import EditEngine, EditRejected
from review.html_renderer import render_document_html, render_section_html
from review.pack_builder import ReviewPackError, resolve_run_artifacts, \
    write_review_pack
from review.session import SESSIONS, ReviewSession
from server.runs import RUNS_DIR, is_valid_run_id

router = APIRouter(prefix="/review", tags=["review"])

UI_DIR = Path(__file__).parent / "ui"

# The OpenAI Realtime model for the voice loop. Verified default at build
# time (July 2026): "gpt-realtime-2.1" is the current GA realtime model in
# the WebRTC guide. If the voice session errors with an unknown-model
# message, check the current model list and set OPENAI_REALTIME_MODEL in
# .env.
OPENAI_REALTIME_MODEL = os.environ.get(
    "OPENAI_REALTIME_MODEL", "gpt-realtime-2.1")
_OPENAI_CLIENT_SECRETS_URL = "https://api.openai.com/v1/realtime/client_secrets"


# ── Helpers ──────────────────────────────────────────────────────────

def _run_dir_or_404(run_id: str) -> Path:
    if not is_valid_run_id(run_id):
        raise HTTPException(status_code=404, detail=f"invalid run id '{run_id}'")
    run_dir = RUNS_DIR / run_id
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"unknown run '{run_id}'")
    return run_dir


def _session(run_id: str) -> ReviewSession:
    return SESSIONS.get(run_id, _run_dir_or_404(run_id))


def _section_key(pack: Dict[str, Any], section_id: str) -> Optional[str]:
    """Resolve a section key or bare letter (``F``) to the canonical key."""
    for entry in pack["section_map"]:
        if entry["section"] == section_id or entry["letter"] == section_id:
            return entry["section"]
    return None


# ── Pack + document ──────────────────────────────────────────────────

@router.post("/{run_id}/pack")
def build_pack(run_id: str) -> Dict[str, Any]:
    """Build (or rebuild) the review pack for a completed run."""
    session = _session(run_id)
    try:
        path = write_review_pack(session.run_dir, run_id=run_id)
    except ReviewPackError as ex:
        raise HTTPException(status_code=409, detail=str(ex))
    session.invalidate_pack()
    pack = session.get_pack()
    return {"run_id": run_id, "pack_path": path.name,
            "sections": len(pack["section_map"]),
            "claims": len(pack["claim_index"]["claims"]),
            "findings": len(pack["findings_register"]),
            "open_items": len(pack["open_items"])}


@router.get("/{run_id}/pack")
def get_pack(run_id: str) -> JSONResponse:
    session = _session(run_id)
    try:
        return JSONResponse(session.get_pack())
    except ReviewPackError as ex:
        raise HTTPException(status_code=409, detail=str(ex))


@router.get("/{run_id}/document", response_class=HTMLResponse)
def get_document(run_id: str) -> str:
    """The anchored, paginated document view (HTML fragment)."""
    session = _session(run_id)
    try:
        return render_document_html(session.get_pack())
    except ReviewPackError as ex:
        raise HTTPException(status_code=409, detail=str(ex))


@router.get("/{run_id}", response_class=HTMLResponse)
def review_ui(run_id: str) -> str:
    _run_dir_or_404(run_id)
    index = (UI_DIR / "index.html").read_text(encoding="utf-8")
    return index.replace("__RUN_ID__", run_id)


@router.get("/static/{name}")
def static_asset(name: str) -> FileResponse:
    path = (UI_DIR / name).resolve()
    if UI_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    media = {"js": "application/javascript", "css": "text/css",
             "html": "text/html"}.get(path.suffix.lstrip("."),
                                      "application/octet-stream")
    return FileResponse(path, media_type=media)


# ── Control WebSocket ────────────────────────────────────────────────

@router.websocket("/{run_id}/control")
async def control_ws(ws: WebSocket, run_id: str) -> None:
    """Viewport commands, DOM patches, diff previews, ledger + agenda
    state — server → UI push channel (client messages are ignored except
    ping)."""
    if not is_valid_run_id(run_id) or not (RUNS_DIR / run_id).is_dir():
        await ws.close(code=4404)
        return
    session = _session(run_id)
    await ws.accept()
    session.register_ws(ws)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        session.unregister_ws(ws)


# ── Voice session ────────────────────────────────────────────────────

@router.post("/{run_id}/voice-session")
async def voice_session(run_id: str) -> Dict[str, Any]:
    """Mint ephemeral Realtime session credentials (browser-direct WebRTC).

    The OpenAI API key stays server-side; the browser receives only a
    short-lived client secret scoped to this configured session. Session
    instructions and tools are fixed here so the browser cannot alter
    the agent's grounding rules.
    """
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="OPENAI_API_KEY is not configured server-side — "
                   "the voice loop is unavailable.")
    session = _session(run_id)
    pack = session.get_pack()

    payload = {
        "session": {
            "type": "realtime",
            "model": OPENAI_REALTIME_MODEL,
            "instructions": build_instructions(pack),
            "tools": tool_schemas(),
            "tool_choice": "auto",
            "audio": {
                "input": {
                    # Server VAD with interruption: the user barging in
                    # cuts agent audio immediately (Realtime truncation
                    # events handle the cut context).
                    "turn_detection": {
                        "type": "semantic_vad",
                        "interrupt_response": True,
                    },
                },
                "output": {"voice": "cedar"},
            },
        },
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            _OPENAI_CLIENT_SECRETS_URL,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json=payload,
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"Realtime session mint failed "
                   f"({resp.status_code}): {resp.text[:400]}")
    data = resp.json()
    return {
        "client_secret": data.get("value") or
                         (data.get("client_secret") or {}).get("value"),
        "expires_at": data.get("expires_at"),
        "model": OPENAI_REALTIME_MODEL,
        "webrtc_url": "https://api.openai.com/v1/realtime/calls",
    }


# ── Tool execution ───────────────────────────────────────────────────

class ToolCall(BaseModel):
    name: str
    arguments: Dict[str, Any] = {}


@router.post("/{run_id}/tool")
async def execute_tool(run_id: str, call: ToolCall) -> Dict[str, Any]:
    """Execute one voice-agent tool call. Always returns HTTP 200 with
    either a ``result`` or an ``error`` payload — the agent must be able
    to speak a rejection (e.g. computed-value protection) rather than
    crash the turn."""
    session = _session(run_id)
    try:
        result = await _dispatch_tool(session, call.name, call.arguments)
        return {"ok": True, "result": result}
    except EditRejected as ex:
        return {"ok": False, "error": str(ex), "detail": ex.detail}
    except (KeyError, ValueError) as ex:
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"}


async def _dispatch_tool(session: ReviewSession, name: str,
                         args: Dict[str, Any]) -> Any:
    pack = session.get_pack()
    engine = EditEngine(session)

    if name == "get_agenda":
        return {"agenda": session.agenda_with_state()}

    if name == "get_section":
        key = _section_key(pack, args["section_id"])
        if key is None:
            return {"error": f"unknown section '{args['section_id']}'"}
        entry = next(e for e in pack["section_map"] if e["section"] == key)
        findings = [f for f in pack["findings_register"]
                    if f["section"] == key]
        open_items = [o for o in pack["open_items"] if o["section"] == key]
        return {
            "section": key,
            "header_text": entry["header_text"],
            "anchor": entry["anchor"],
            "blocks": entry["blocks"],
            "regulatory_hooks": pack["regulatory_hooks"].get(key, {}),
            "findings": findings,
            "open_items": open_items,
        }

    if name == "get_claim_evidence":
        ref = args["anchor_or_claim_id"]
        claims = pack["claim_index"]["claims"]
        occurrences = pack["claim_index"]["occurrences"]
        if ref.startswith("clm-"):
            claim = claims.get(ref)
            if claim is None:
                return {"found": False,
                        "message": "the pack does not contain that claim"}
            occ = [o for o in occurrences if ref in o["claim_ids"]]
            return {"found": True, "claim_id": ref, "claim": claim,
                    "provenance_chain":
                        f"dataset '{claim['source_dataset']}' → "
                        f"{claim['source_module']} → "
                        f"statistic '{claim['stat_path']}' → narrative",
                    "appears_at": occ}
        occ = [o for o in occurrences if o["anchor"] == ref]
        if not occ:
            return {"found": False,
                    "message": "the pack does not contain quantitative "
                               "claims at that anchor"}
        detail = []
        for o in occ:
            detail.append({
                "token": o["token"],
                "provenance": o["provenance"],
                "claims": [{"claim_id": cid, **claims[cid]}
                           for cid in o["claim_ids"] if cid in claims],
            })
        return {"found": True, "anchor": ref, "claims_at_anchor": detail}

    if name == "get_findings":
        key = None
        if args.get("section_id"):
            key = _section_key(pack, args["section_id"])
        findings = [f for f in pack["findings_register"]
                    if key is None or f["section"] == key]
        open_items = [o for o in pack["open_items"]
                      if key is None or o["section"] == key]
        thresholds = [t for t in pack["threshold_register"]
                      if key is None or t["section"] == key]
        return {"findings": findings, "open_items": open_items,
                "threshold_register": thresholds,
                "followups": session.followups,
                "edits_applied": len(engine.ledger_entries())}

    if name == "navigate":
        await session.broadcast({"type": "viewport",
                                 "command": "scrollToAnchor",
                                 "anchor": args["anchor_id"]})
        return {"navigated_to": args["anchor_id"]}

    if name == "highlight":
        await session.broadcast({"type": "viewport", "command": "highlight",
                                 "anchors": args["anchor_ids"]})
        return {"highlighted": args["anchor_ids"]}

    if name == "clear_highlights":
        await session.broadcast({"type": "viewport",
                                 "command": "clearHighlights"})
        return {"cleared": True}

    if name == "propose_edit":
        diff = engine.propose_edit(
            args["anchor_id"], args["old_text"], args["new_text"],
            args.get("rationale", ""))
        await session.broadcast({"type": "edit_diff", "diff": diff})
        return {"diff_id": diff["diff_id"], "staged": True, "diff": diff}

    if name == "apply_edit":
        entry = engine.apply_edit(args["diff_id"])
        new_pack = session.get_pack()
        letter = entry["anchor"].split("-", 1)[1].split(".", 1)[0]
        patched = next((e for e in new_pack["section_map"]
                        if e["letter"] == letter), None)
        if patched is not None:
            await session.broadcast({
                "type": "dom_patch",
                "section_anchor": patched["anchor"],
                "html": render_section_html(patched),
                "edited_anchor": entry["anchor"],
            })
        await session.broadcast({"type": "ledger", "entry": entry})
        return {
            "applied": True,
            "anchor": entry["anchor"],
            "findings_introduced":
                entry["validation_delta"]["findings_introduced"],
            "findings_resolved":
                entry["validation_delta"]["findings_resolved"],
        }

    if name == "reject_edit":
        diff = engine.reject_edit(args["diff_id"])
        await session.broadcast({"type": "edit_rejected",
                                 "diff_id": diff["diff_id"]})
        return {"rejected": diff["diff_id"]}

    if name == "mark_stop_complete":
        session.mark_stop_complete(args["stop_id"])
        await session.broadcast({"type": "agenda",
                                 "agenda": session.agenda_with_state()})
        return {"completed": args["stop_id"]}

    if name == "flag_for_followup":
        item = session.add_followup(args["anchor_id"], args["note"])
        await session.broadcast({"type": "followup", "item": item})
        return {"flagged": item}

    if name == "end_review":
        summary = finalize_review(session)
        await session.broadcast({"type": "session_summary",
                                 "summary": summary})
        return summary

    raise ValueError(f"unknown tool '{name}'")


# ── Finalize ─────────────────────────────────────────────────────────

@router.post("/{run_id}/finalize")
def finalize(run_id: str) -> Dict[str, Any]:
    """Regenerate the docx from the edited structured content, run full
    validation, and write the session summary artifact."""
    return finalize_review(_session(run_id))


def finalize_review(session: ReviewSession) -> Dict[str, Any]:
    artifacts = resolve_run_artifacts(session.run_dir)
    psur_path = artifacts["psur_json"]
    assert psur_path is not None
    with open(psur_path, encoding="utf-8") as f:
        psur = json.load(f)

    # Re-render the docx from the (possibly edited) structured content.
    docx_regenerated = False
    docx_error = None
    if artifacts["docx"] is not None:
        try:
            from rendering import PSURTemplateRenderer
            chart_dir = psur_path.parent / "charts"
            chart_paths = {
                p.stem.removeprefix("chart_"): p
                for p in sorted(chart_dir.glob("chart_*.png"))
            } if chart_dir.is_dir() else {}
            renderer = PSURTemplateRenderer()
            renderer.render(psur, artifacts["docx"],
                            chart_paths=chart_paths,
                            tables_docx_path=artifacts["tables_docx"])
            docx_regenerated = True
        except Exception as ex:  # noqa: BLE001 — surfaced in the summary
            docx_error = str(ex)

    # Full offline re-validation of the edited document.
    from validation import PSURValidator
    is_valid, errors = PSURValidator().validate(psur)
    revalidation_path = session.review_dir / "revalidation.json"
    revalidation_path.write_text(json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(),
        "passed": bool(is_valid), "error_count": len(errors),
        "errors": errors,
    }, indent=2, default=str), encoding="utf-8")

    engine = EditEngine(session)
    ledger = engine.ledger_entries()
    pack = session.get_pack()
    open_items = pack["open_items"]

    lines: List[str] = [
        "# Review Session Summary",
        "",
        f"- Run: `{session.run_id}`",
        f"- Device: {pack.get('device_name', '')}",
        f"- Closed: {datetime.now(timezone.utc).isoformat()}",
        f"- Final document regenerated: "
        f"{'yes' if docx_regenerated else f'NO — {docx_error}'}",
        "",
        f"## Edits applied ({len(ledger)})",
        "",
    ]
    for e in ledger:
        lines += [f"### {e['anchor']}  ({e['ts']})",
                  f"- Initiator: {e['initiator']}",
                  f"- Rationale: {e['rationale']}",
                  f"- Before: {e['before_text']}",
                  f"- After: {e['after_text']}", ""]
        delta = e.get("validation_delta", {})
        if delta.get("findings_introduced"):
            lines.append("- Findings introduced: " +
                         "; ".join(delta["findings_introduced"]))
        if delta.get("findings_resolved"):
            lines.append("- Findings resolved: " +
                         "; ".join(delta["findings_resolved"]))
    lines += ["", f"## Flagged for follow-up ({len(session.followups)})", ""]
    for fu in session.followups:
        lines.append(f"- `{fu['anchor']}` — {fu['note']}")
    lines += ["", f"## Unresolved validator findings ({len(errors)})", ""]
    for err in errors:
        lines.append(f"- {err}")
    lines += ["", f"## Remaining open-item sentinels ({len(open_items)})", ""]
    for item in open_items:
        lines.append(f"- `{item['anchor']}` — {item['sentinel']}: "
                     f"{item['context'][:120]}")

    summary_path = session.review_dir / "review_session_summary.md"
    summary_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "run_id": session.run_id,
        "edits_applied": len(ledger),
        "followups": len(session.followups),
        "unresolved_findings": len(errors),
        "validation_passed": bool(is_valid),
        "open_items": len(open_items),
        "docx_regenerated": docx_regenerated,
        "summary_artifact": summary_path.name,
    }


# ── Review artifacts ─────────────────────────────────────────────────

@router.get("/{run_id}/artifacts")
def review_artifacts(run_id: str) -> Dict[str, Any]:
    """Review-layer artifacts for this run (ledger, pack, summary)."""
    session = _session(run_id)
    out: List[Dict[str, Any]] = []
    for path in sorted(session.review_dir.glob("*")):
        if path.is_file():
            out.append({"name": path.name,
                        "size_bytes": path.stat().st_size})
    return {"run_id": run_id, "artifacts": out}


@router.get("/{run_id}/artifacts/{name}")
def download_review_artifact(run_id: str, name: str) -> FileResponse:
    session = _session(run_id)
    path = (session.review_dir / name).resolve()
    if session.review_dir.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, filename=name)
