"""Review API tests — pack/document endpoints, the anchor contract
between pack and HTML, WebSocket viewport control, tool execution, and
the voice-session guard."""
import shutil

import pytest
from fastapi.testclient import TestClient

import review.router as review_router_mod
from server.app import app


@pytest.fixture
def client(review_run_workspace, tmp_path, monkeypatch):
    """TestClient with RUNS_DIR pointed at a copy of the sample run."""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_id = "ab12cd34ef56"
    shutil.copytree(review_run_workspace, runs_dir / run_id)
    monkeypatch.setattr(review_router_mod, "RUNS_DIR", runs_dir)
    # Fresh session registry per test so state never leaks across tests.
    from review.session import ReviewSessionManager
    monkeypatch.setattr(review_router_mod, "SESSIONS",
                        ReviewSessionManager())
    with TestClient(app) as c:
        yield c, run_id


def test_build_and_get_pack(client):
    c, run_id = client
    resp = c.post(f"/review/{run_id}/pack")
    assert resp.status_code == 200
    body = resp.json()
    assert body["sections"] == 13
    assert body["claims"] > 100

    pack = c.get(f"/review/{run_id}/pack").json()
    assert pack["run_id"] == run_id
    assert len(pack["agenda"]) == 14  # 13 sections + open items


def test_document_html_honours_the_anchor_contract(client):
    """Every anchor in the pack appears as an element id in the rendered
    HTML exactly once — the contract that lets the agent point at what
    it is saying."""
    c, run_id = client
    pack = c.get(f"/review/{run_id}/pack").json()
    html = c.get(f"/review/{run_id}/document").text

    anchors = []
    for entry in pack["section_map"]:
        anchors.append(entry["anchor"])
        for block in entry["blocks"]:
            anchors.append(block["anchor"])
            anchors.extend(block.get("row_anchors", []))
    for block in pack["cover_blocks"]:
        anchors.append(block["anchor"])
        anchors.extend(block.get("row_anchors", []))

    assert anchors, "pack has no anchors"
    for anchor in anchors:
        assert html.count(f'id="{anchor}"') == 1, f"anchor {anchor} broken"


def test_review_ui_served(client):
    c, run_id = client
    resp = c.get(f"/review/{run_id}")
    assert resp.status_code == 200
    assert f'data-run-id="{run_id}"' in resp.text
    assert c.get("/review/static/app.js").status_code == 200
    assert c.get("/review/static/app.css").status_code == 200
    assert c.get("/review/static/../router.py").status_code in (403, 404)


def test_unknown_run_is_404(client):
    c, _ = client
    assert c.get("/review/ffffffffffff/pack").status_code == 404
    assert c.get("/review/not-a-run-id").status_code == 404


def test_ws_viewport_commands_reach_the_ui(client):
    """navigate/highlight tool calls broadcast viewport commands over the
    control WebSocket — the server-drivable document view."""
    c, run_id = client
    c.post(f"/review/{run_id}/pack")
    with c.websocket_connect(f"/review/{run_id}/control") as ws:
        resp = c.post(f"/review/{run_id}/tool",
                      json={"name": "navigate",
                            "arguments": {"anchor_id": "sec-F"}})
        assert resp.json()["ok"]
        msg = ws.receive_json()
        assert msg == {"type": "viewport", "command": "scrollToAnchor",
                       "anchor": "sec-F"}

        c.post(f"/review/{run_id}/tool",
               json={"name": "highlight",
                     "arguments": {"anchor_ids": ["sec-F", "sec-G"]}})
        msg = ws.receive_json()
        assert msg["command"] == "highlight"
        assert msg["anchors"] == ["sec-F", "sec-G"]

        c.post(f"/review/{run_id}/tool", json={"name": "clear_highlights"})
        assert ws.receive_json()["command"] == "clearHighlights"


def test_tool_get_section_and_claim_evidence(client):
    c, run_id = client
    c.post(f"/review/{run_id}/pack")

    resp = c.post(f"/review/{run_id}/tool",
                  json={"name": "get_section",
                        "arguments": {"section_id": "F"}})
    body = resp.json()
    assert body["ok"]
    assert body["result"]["section"] == \
        "F_product_complaint_types_counts_and_rates"
    assert body["result"]["regulatory_hooks"]["mdcg_section_ref"]

    resp = c.post(f"/review/{run_id}/tool",
                  json={"name": "get_claim_evidence",
                        "arguments":
                            {"anchor_or_claim_id": "clm-total_complaints"}})
    body = resp.json()["result"]
    assert body["found"]
    assert body["claim"]["source_dataset"] == "complaints"
    assert "provenance_chain" in body

    resp = c.post(f"/review/{run_id}/tool",
                  json={"name": "get_claim_evidence",
                        "arguments": {"anchor_or_claim_id": "clm-nonsense"}})
    assert resp.json()["result"]["found"] is False


def test_tool_edit_flow_and_dom_patch(client):
    c, run_id = client
    pack = c.get(f"/review/{run_id}/pack").json()
    block = next(b for e in pack["section_map"] for b in e["blocks"]
                 if b["kind"] == "paragraph")
    anchor, text = block["anchor"], block["text"]

    with c.websocket_connect(f"/review/{run_id}/control") as ws:
        resp = c.post(f"/review/{run_id}/tool", json={
            "name": "propose_edit",
            "arguments": {"anchor_id": anchor, "old_text": text,
                          "new_text": text + " Confirmed in live review.",
                          "rationale": "api test"}})
        body = resp.json()
        assert body["ok"], body
        diff_id = body["result"]["diff_id"]
        assert ws.receive_json()["type"] == "edit_diff"

        resp = c.post(f"/review/{run_id}/tool",
                      json={"name": "apply_edit",
                            "arguments": {"diff_id": diff_id}})
        assert resp.json()["ok"]
        patch = ws.receive_json()
        assert patch["type"] == "dom_patch"
        assert "Confirmed in live review." in patch["html"]
        assert ws.receive_json()["type"] == "ledger"

    # The edit ledger is exposed as a review artifact.
    artifacts = c.get(f"/review/{run_id}/artifacts").json()["artifacts"]
    assert any(a["name"] == "edit_ledger.jsonl" for a in artifacts)


def test_tool_rejects_computed_value_edit_via_api(client):
    c, run_id = client
    pack = c.get(f"/review/{run_id}/pack").json()
    occ = next(o for o in pack["claim_index"]["occurrences"]
               if o["provenance"] == "deterministic"
               and o["anchor"].startswith("sec-") and o["claim_ids"])
    block = next(b for e in pack["section_map"] for b in e["blocks"]
                 if b.get("anchor") == occ["anchor"])
    tampered = block["text"].replace(occ["token"], "123456789", 1)

    resp = c.post(f"/review/{run_id}/tool", json={
        "name": "propose_edit",
        "arguments": {"anchor_id": occ["anchor"],
                      "old_text": block["text"], "new_text": tampered,
                      "rationale": "tampering attempt"}})
    body = resp.json()
    assert body["ok"] is False
    assert body["detail"]["constraint"] == "computed_values_immutable"


def test_voice_session_requires_server_side_key(client, monkeypatch):
    c, run_id = client
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    resp = c.post(f"/review/{run_id}/voice-session")
    assert resp.status_code == 503


def test_agenda_and_followup_tools(client):
    c, run_id = client
    c.post(f"/review/{run_id}/tool",
           json={"name": "mark_stop_complete",
                 "arguments": {"stop_id": "stop-A"}})
    resp = c.post(f"/review/{run_id}/tool", json={"name": "get_agenda"})
    agenda = resp.json()["result"]["agenda"]
    assert next(s for s in agenda
                if s["stop_id"] == "stop-A")["state"] == "complete"

    c.post(f"/review/{run_id}/tool",
           json={"name": "flag_for_followup",
                 "arguments": {"anchor_id": "sec-G",
                               "note": "verify November cluster"}})
    resp = c.post(f"/review/{run_id}/tool", json={"name": "get_findings",
                                                  "arguments": {}})
    body = resp.json()["result"]
    assert any(f["note"] == "verify November cluster"
               for f in body["followups"])
    assert body["threshold_register"]


def test_finalize_endpoint(client):
    c, run_id = client
    resp = c.post(f"/review/{run_id}/finalize")
    assert resp.status_code == 200
    body = resp.json()
    assert body["docx_regenerated"] is True
    assert body["summary_artifact"] == "review_session_summary.md"
    # Summary is downloadable as a review artifact.
    dl = c.get(f"/review/{run_id}/artifacts/review_session_summary.md")
    assert dl.status_code == 200
