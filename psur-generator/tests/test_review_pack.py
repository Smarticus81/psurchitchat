"""Review Pack Builder tests — anchor stability, claim-index provenance,
agenda flagging, open-item sentinels. All against a real stubbed run of
the bundled mock pack (see the session-scoped ``review_run_workspace``
fixture in conftest.py)."""
import json
import shutil

import pytest

from review.anchors import SECTION_ORDER, section_letter
from review.pack_builder import (
    ReviewPackError,
    build_review_pack,
    resolve_run_artifacts,
    write_review_pack,
)


@pytest.fixture(scope="module")
def pack(review_run_workspace):
    return build_review_pack(review_run_workspace)


# ── Artifact resolution ──────────────────────────────────────────────

def test_resolve_artifacts(review_run_workspace):
    artifacts = resolve_run_artifacts(review_run_workspace)
    assert artifacts["psur_json"].exists()
    assert artifacts["statistics"].exists()
    assert artifacts["validation"].exists()
    assert artifacts["docx"].exists()
    assert artifacts["events"].exists()


def test_resolve_artifacts_missing_run(tmp_path):
    with pytest.raises(ReviewPackError):
        resolve_run_artifacts(tmp_path)


# ── Anchor stability ─────────────────────────────────────────────────

def test_pack_is_deterministic(review_run_workspace):
    """Rebuilding from unchanged artifacts yields an identical pack
    (modulo the generation timestamp) — the anchor contract."""
    a = build_review_pack(review_run_workspace)
    b = build_review_pack(review_run_workspace)
    a.pop("generated_at")
    b.pop("generated_at")
    assert json.dumps(a, sort_keys=True, default=str) == \
           json.dumps(b, sort_keys=True, default=str)


def test_anchor_format_and_uniqueness(pack):
    seen = set()
    for entry in pack["section_map"]:
        letter = entry["letter"]
        assert entry["anchor"] == f"sec-{letter}"
        for block in entry["blocks"]:
            anchor = block["anchor"]
            assert anchor not in seen, f"duplicate anchor {anchor}"
            seen.add(anchor)
            if block["kind"] == "paragraph":
                assert anchor.startswith(f"sec-{letter}.")
                assert block["text"].strip()
            else:
                assert anchor.startswith(f"tbl-{letter}.")
                for row_anchor in block["row_anchors"]:
                    assert row_anchor.startswith(anchor + ".r")
                    assert row_anchor not in seen
                    seen.add(row_anchor)


def test_all_13_sections_in_template_order(pack):
    assert [s["section"] for s in pack["section_map"]] == SECTION_ORDER
    assert pack["device_name"].startswith("Laparoscopic Stapler X100")


# ── Claim index provenance ───────────────────────────────────────────

def test_claim_table_provenance_complete(pack):
    claims = pack["claim_index"]["claims"]
    assert len(claims) > 100  # the mock run yields hundreds of stat leaves
    for cid, claim in claims.items():
        assert cid == f"clm-{claim['stat_path']}"
        assert claim["source_module"] == \
            "statistics.py::compute_psur_statistics"
        assert claim["source_dataset"] in (
            "sales", "complaints", "sales + complaints")
        assert isinstance(claim["value"], (int, float))


def test_known_narrative_numbers_link_to_their_statistics(
        review_run_workspace, pack):
    """The stub narratives embed total complaints and total units — the
    claim index must link those tokens to the exact statistic paths."""
    stats = json.loads(
        resolve_run_artifacts(review_run_workspace)["statistics"]
        .read_text(encoding="utf-8"))
    occurrences = pack["claim_index"]["occurrences"]

    total_units_token = f"{stats['total_units_sold']:,}"
    unit_hits = [o for o in occurrences if o["token"] == total_units_token
                 and "clm-total_units_sold" in o["claim_ids"]]
    assert unit_hits, "total units narrative token not linked to its claim"
    assert all(o["provenance"] == "deterministic" for o in unit_hits)

    total_complaints_token = str(stats["total_complaints"])
    complaint_hits = [o for o in occurrences
                      if o["token"] == total_complaints_token
                      and "clm-total_complaints" in o["claim_ids"]]
    assert complaint_hits, "total complaints token not linked to its claim"


def test_every_occurrence_has_valid_provenance(pack):
    claims = pack["claim_index"]["claims"]
    for occ in pack["claim_index"]["occurrences"]:
        assert occ["provenance"] in ("deterministic", "extracted")
        if occ["provenance"] == "deterministic" and occ["claim_ids"]:
            for cid in occ["claim_ids"]:
                assert cid in claims, f"occurrence references unknown {cid}"
        if occ["provenance"] == "extracted":
            assert occ["claim_ids"] == []


# ── Findings, thresholds, agenda ─────────────────────────────────────

def test_findings_register_covers_validation_report(
        review_run_workspace, pack):
    validation = json.loads(
        resolve_run_artifacts(review_run_workspace)["validation"]
        .read_text(encoding="utf-8"))
    findings = pack["findings_register"]
    assert len(findings) == validation["error_count"]
    for f in findings:
        assert f["severity"] in ("critical", "major", "minor")
        if f["section"]:
            assert f["section"] in SECTION_ORDER
            assert f["anchors"] == [f"sec-{section_letter(f['section'])}"]


def test_threshold_register_flags_the_november_exceedance(pack):
    """The mock pack's November misfire cluster genuinely exceeds RACT —
    the register must carry at least one exceedance and the ALERT trend."""
    register = pack["threshold_register"]
    # Occurrence-code band comparisons exist for every Table-8 row.
    assert any(t["kind"] == "occurrence_code" for t in register)
    trend = [t for t in register if t["kind"] == "ucl_trend"]
    assert len(trend) == 1 and trend[0]["exceeded"]
    assert any("Rule 1" in v
               for v in trend[0]["western_electric_violations"])
    ract = [t for t in register if t["kind"] == "ract_decision"]
    assert any(t["rate_vs_ract"] == "EXCEEDS" for t in ract)


def test_agenda_order_and_attention_flags(pack):
    agenda = pack["agenda"]
    assert [s["section"] for s in agenda[:-1]] == SECTION_ORDER
    assert agenda[-1]["stop_id"] == "stop-open-items"

    flagged = {s["section"]: s for s in agenda if s["attention"]}
    # F carries the RACT exceedance; G carries the ALERT trend verdict.
    assert "F_product_complaint_types_counts_and_rates" in flagged
    assert "G_information_from_trend_reporting" in flagged
    assert any("threshold exceedance" in r
               for r in flagged["G_information_from_trend_reporting"]
               ["attention_reasons"])
    # Sections with validator findings are flagged with a count.
    sections_with_findings = {f["section"] for f in pack["findings_register"]
                              if f["section"]}
    for section in sections_with_findings:
        assert flagged[section]["attention"]


# ── Open items ───────────────────────────────────────────────────────

def test_open_item_sentinels_are_registered(review_run_workspace, tmp_path):
    """Injecting a sentinel into a narrative surfaces it as an open item
    and flags the section's agenda stop."""
    workspace = tmp_path / "run"
    shutil.copytree(review_run_workspace, workspace)
    psur_path = resolve_run_artifacts(workspace)["psur_json"]
    psur = json.loads(psur_path.read_text(encoding="utf-8"))
    section = psur["sections"]["L_pmcf"]
    field = next(iter(section))
    section[field] = str(section[field]) + \
        " Device lifetime statement pending: [HUMAN_RESOLUTION_REQUIRED]"
    psur_path.write_text(json.dumps(psur, indent=2), encoding="utf-8")

    pack = build_review_pack(workspace)
    items = [o for o in pack["open_items"]
             if o["sentinel"] == "[HUMAN_RESOLUTION_REQUIRED]"]
    assert len(items) == 1
    assert items[0]["section"] == "L_pmcf"
    assert items[0]["anchor"].startswith("sec-L.")

    stop_l = next(s for s in pack["agenda"] if s["section"] == "L_pmcf")
    assert stop_l["attention"]
    assert any("open item" in r for r in stop_l["attention_reasons"])
    assert pack["agenda"][-1]["attention"]


# ── Persistence ──────────────────────────────────────────────────────

def test_write_review_pack(review_run_workspace, tmp_path):
    workspace = tmp_path / "run"
    shutil.copytree(review_run_workspace, workspace)
    path = write_review_pack(workspace, run_id="ab12cd34ef56")
    assert path.name == "review_pack.json"
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert pack["run_id"] == "ab12cd34ef56"
    assert len(pack["section_map"]) == 13
