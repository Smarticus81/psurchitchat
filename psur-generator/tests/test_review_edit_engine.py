"""Edit engine tests — staged diffs, apply/reject, ledger, computed-value
protection, re-validation delta, finalize flow."""
import json
import shutil

import pytest

from review.edit_engine import EditEngine, EditRejected
from review.session import ReviewSession


@pytest.fixture
def session(review_run_workspace, tmp_path):
    workspace = tmp_path / "run"
    shutil.copytree(review_run_workspace, workspace)
    return ReviewSession("ab12cd34ef56", workspace)


def _narrative_anchor_with_numbers(session):
    """A paragraph anchor whose text embeds deterministic numbers."""
    pack = session.get_pack()
    for occ in pack["claim_index"]["occurrences"]:
        if occ["provenance"] == "deterministic" and \
                occ["anchor"].startswith("sec-") and occ["claim_ids"]:
            anchor = occ["anchor"]
            for entry in pack["section_map"]:
                for block in entry["blocks"]:
                    if block.get("anchor") == anchor:
                        return anchor, block["text"], occ
    pytest.fail("no deterministic narrative claim in the sample run")


def test_propose_and_apply_narrative_edit(session):
    engine = EditEngine(session)
    anchor, text, _ = _narrative_anchor_with_numbers(session)

    new_text = text + " No new or emerging risk was identified."
    diff = engine.propose_edit(anchor, text, new_text,
                               rationale="add explicit risk statement")
    assert diff["diff_id"] in session.staged_edits
    assert diff["status"] == "staged"

    entry = engine.apply_edit(diff["diff_id"], initiator="user_verbal")
    assert entry["anchor"] == anchor
    assert entry["after_text"] == new_text.strip()
    assert entry["initiator"] == "user_verbal"
    assert "findings_introduced" in entry["validation_delta"]
    assert diff["diff_id"] not in session.staged_edits

    # Ledger is an append-only JSONL artifact.
    lines = engine.ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert logged["before_text"] == text
    assert logged["docx_stale"] is True

    # Canonical structured content was edited; the original is preserved.
    psur_path = engine._psur_path()
    assert psur_path.with_suffix(".orig.json").exists()
    assert new_text in psur_path.read_text(encoding="utf-8")

    # The rebuilt pack re-anchors against the edited document.
    pack = session.get_pack()
    texts = [b["text"] for e in pack["section_map"] for b in e["blocks"]
             if b["kind"] == "paragraph"]
    assert any(new_text == t for t in texts)


def test_editing_a_computed_value_is_rejected_with_provenance(session):
    """The hard constraint: changing a deterministically computed number
    is refused by the engine (not just discouraged in the prompt)."""
    engine = EditEngine(session)
    anchor, text, occ = _narrative_anchor_with_numbers(session)
    token = occ["token"]
    tampered = text.replace(token, "999999", 1)
    assert tampered != text

    with pytest.raises(EditRejected) as exc:
        engine.propose_edit(anchor, text, tampered,
                            rationale="tamper with a computed rate")
    detail = exc.value.detail
    assert detail["constraint"] == "computed_values_immutable"
    violation = next(v for v in detail["violations"] if v["token"] == token)
    assert violation["stat_path"]
    assert violation["source_module"] == \
        "statistics.py::compute_psur_statistics"
    assert violation["source_dataset"] in (
        "sales", "complaints", "sales + complaints")
    # Nothing staged, nothing in the ledger.
    assert not session.staged_edits
    assert not engine.ledger_path.exists()


def test_table_anchors_are_immutable(session):
    engine = EditEngine(session)
    with pytest.raises(EditRejected) as exc:
        engine.propose_edit("tbl-F.table_7_complaint_rate_and_count.r1",
                            "x", "y", rationale="edit a table row")
    assert exc.value.detail["constraint"] == "tables_immutable"


def test_stale_old_text_is_rejected(session):
    engine = EditEngine(session)
    anchor, text, _ = _narrative_anchor_with_numbers(session)
    with pytest.raises(EditRejected):
        engine.propose_edit(anchor, text + " DRIFTED", text,
                            rationale="stale snapshot")


def test_reject_edit_discards_the_diff(session):
    engine = EditEngine(session)
    anchor, text, _ = _narrative_anchor_with_numbers(session)
    diff = engine.propose_edit(anchor, text, text + " Extra sentence.",
                               rationale="then changed my mind")
    engine.reject_edit(diff["diff_id"])
    assert not session.staged_edits
    assert not engine.ledger_path.exists()


def test_followups_and_agenda_state_persist(session):
    session.add_followup("sec-F", "challenge the misfire rate at source")
    session.mark_stop_complete("stop-A")
    reloaded = ReviewSession(session.run_id, session.run_dir)
    assert reloaded.followups[0]["anchor"] == "sec-F"
    assert reloaded.agenda_state["stop-A"] == "complete"
    agenda = reloaded.agenda_with_state()
    assert next(s for s in agenda if s["stop_id"] == "stop-A")["state"] == \
        "complete"


def test_finalize_writes_summary_and_regenerates_docx(session):
    from review.router import finalize_review
    engine = EditEngine(session)
    anchor, text, _ = _narrative_anchor_with_numbers(session)
    diff = engine.propose_edit(anchor, text, text + " Reviewed live.",
                               rationale="session close test")
    engine.apply_edit(diff["diff_id"])
    session.add_followup("sec-G", "verify November cluster with vigilance")

    summary = finalize_review(session)
    assert summary["edits_applied"] == 1
    assert summary["followups"] == 1
    assert summary["docx_regenerated"] is True

    md = (session.review_dir / "review_session_summary.md") \
        .read_text(encoding="utf-8")
    assert "Reviewed live." in md
    assert "verify November cluster" in md
    assert (session.review_dir / "revalidation.json").exists()
