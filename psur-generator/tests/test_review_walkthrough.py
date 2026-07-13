"""Scripted happy-path walkthrough — the exact tool sequence the voice
agent drives, executed against the real API. Covers the Phase-5 script:
the agent walks three stops, the user challenges twice (one accepted
edit, one computed-value edit that must be rejected), and the session
closes with a summary artifact.

The audio surface itself (WebRTC/VAD) requires live OpenAI credentials
and a microphone; everything below the conversational surface — the
grounding, navigation, edit, and close behaviour — is exercised here.
"""
import json
import shutil

import pytest
from fastapi.testclient import TestClient

import review.router as review_router_mod
from server.app import app


@pytest.fixture
def client(review_run_workspace, tmp_path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "ab12cd34ef56"
    shutil.copytree(review_run_workspace, runs_dir / run_id)
    monkeypatch.setattr(review_router_mod, "RUNS_DIR", runs_dir)
    from review.session import ReviewSessionManager
    monkeypatch.setattr(review_router_mod, "SESSIONS", ReviewSessionManager())
    with TestClient(app) as c:
        yield c, run_id


def _tool(c, run_id, name, **args):
    resp = c.post(f"/review/{run_id}/tool",
                  json={"name": name, "arguments": args})
    assert resp.status_code == 200
    return resp.json()


def test_scripted_agent_walkthrough(client):
    c, run_id = client
    c.post(f"/review/{run_id}/pack")

    with c.websocket_connect(f"/review/{run_id}/control") as ws:
        # ── Opening: the agent orients itself from the agenda ────────
        agenda = _tool(c, run_id, "get_agenda")["result"]["agenda"]
        assert len(agenda) == 14
        stops = agenda[:3]

        # ── Stops 1–3: navigate, present, hand the floor ─────────────
        for stop in stops:
            out = _tool(c, run_id, "get_section",
                        section_id=stop["section"])["result"]
            assert out["regulatory_hooks"]["mdcg_section_ref"]
            _tool(c, run_id, "navigate", anchor_id=stop["anchor"])
            assert ws.receive_json()["command"] == "scrollToAnchor"
            paragraph = next(b for b in out["blocks"]
                             if b["kind"] == "paragraph")
            _tool(c, run_id, "highlight", anchor_ids=[paragraph["anchor"]])
            assert ws.receive_json()["command"] == "highlight"

        # ── Barge-in 1: user challenges a number; the agent answers
        #    from provenance, and the challenge stands — agent concedes
        #    a wording defect and proposes an edit; user confirms. ─────
        evidence = _tool(c, run_id, "get_claim_evidence",
                         anchor_or_claim_id="clm-total_complaints")["result"]
        assert evidence["found"]
        assert "complaints" == evidence["claim"]["source_dataset"]

        section = _tool(c, run_id, "get_section",
                        section_id=stops[1]["section"])["result"]
        paragraph = next(b for b in section["blocks"]
                         if b["kind"] == "paragraph")
        staged = _tool(c, run_id, "propose_edit",
                       anchor_id=paragraph["anchor"],
                       old_text=paragraph["text"],
                       new_text=paragraph["text"] +
                       " Wording clarified during senior review.",
                       rationale="user challenge upheld — vague wording")
        assert staged["ok"]
        assert ws.receive_json()["type"] == "edit_diff"
        applied = _tool(c, run_id, "apply_edit",
                        diff_id=staged["result"]["diff_id"])
        assert applied["ok"]
        assert ws.receive_json()["type"] == "dom_patch"
        assert ws.receive_json()["type"] == "ledger"

        # ── Barge-in 2: user asks to change a computed rate — the
        #    engine must refuse with provenance, agent flags follow-up ─
        pack = c.get(f"/review/{run_id}/pack").json()
        occ = next(o for o in pack["claim_index"]["occurrences"]
                   if o["provenance"] == "deterministic"
                   and o["anchor"].startswith("sec-") and o["claim_ids"])
        block = next(b for e in pack["section_map"] for b in e["blocks"]
                     if b.get("anchor") == occ["anchor"])
        refused = _tool(c, run_id, "propose_edit",
                        anchor_id=occ["anchor"], old_text=block["text"],
                        new_text=block["text"].replace(occ["token"],
                                                       "42", 1),
                        rationale="user wants the number lower")
        assert refused["ok"] is False
        assert refused["detail"]["constraint"] == "computed_values_immutable"
        assert refused["detail"]["violations"][0]["stat_path"]
        flagged = _tool(c, run_id, "flag_for_followup",
                        anchor_id=occ["anchor"],
                        note="user disputes the computed rate — verify "
                             "the complaint export at source")
        assert flagged["ok"]
        assert ws.receive_json()["type"] == "followup"

        # ── Stops complete ───────────────────────────────────────────
        for stop in stops:
            _tool(c, run_id, "mark_stop_complete", stop_id=stop["stop_id"])
            assert ws.receive_json()["type"] == "agenda"

        # ── Session close ────────────────────────────────────────────
        summary = _tool(c, run_id, "end_review")["result"]
        assert ws.receive_json()["type"] == "session_summary"

    assert summary["edits_applied"] == 1
    assert summary["followups"] == 1
    assert summary["docx_regenerated"] is True

    # Artifacts: summary + ledger listed and downloadable.
    names = {a["name"] for a in
             c.get(f"/review/{run_id}/artifacts").json()["artifacts"]}
    assert {"review_session_summary.md", "edit_ledger.jsonl",
            "review_pack.json"} <= names
    ledger_lines = c.get(
        f"/review/{run_id}/artifacts/edit_ledger.jsonl").text.splitlines()
    entry = json.loads(ledger_lines[0])
    assert entry["initiator"] == "agent_proposed_user_confirmed"
    summary_md = c.get(
        f"/review/{run_id}/artifacts/review_session_summary.md").text
    assert "Wording clarified during senior review." in summary_md
    assert "user disputes the computed rate" in summary_md
