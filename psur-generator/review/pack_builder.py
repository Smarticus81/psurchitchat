"""Review Pack Builder — deterministic compiler of ``review_pack.json``.

Runs once per completed generation run. Reads ONLY the run's persisted
artifacts (PSUR JSON, statistics JSON, validation report, traceability
matrix, event stream) plus the regulatory constraint files, and compiles
the pack the voice agent's tools read from. Contract:

  * Section map — every section in template order with anchored blocks.
  * Claim index — quantitative claims linked to anchors and to the
    deterministic statistic that produced them; narrative numbers with no
    deterministic source are marked ``provenance: "extracted"``.
  * Findings register — validator findings with severity + anchors.
  * Open items — unresolved sentinels with anchor and context.
  * Threshold register — every RACT / occurrence threshold comparison.
  * Regulatory hooks — MDCG 2022-21 knowledge + section guidance per section.
  * Review agenda — ordered stops, attention-flagged.

The pack (plus live edit state) is the agent's entire world: tools never
read raw input CSVs and never rely on the LLM's parametric memory.
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import MDCG_KB_PATH, SECTION_GUIDANCE_PATH
from review.anchors import (
    SECTION_ORDER,
    cover_blocks,
    find_open_items,
    section_blocks,
    section_letter,
)

PACK_VERSION = "1.0"

# ── Artifact resolution ──────────────────────────────────────────────

_ARTIFACT_SUFFIXES = ("_statistics", "_validation", "_traceability")


class ReviewPackError(RuntimeError):
    """Raised when a run workspace lacks the artifacts a pack needs."""


def resolve_run_artifacts(run_dir: Path) -> Dict[str, Optional[Path]]:
    """Locate a completed run's artifacts inside its workspace.

    Works for both live-registry runs and orphaned on-disk workspaces:
    only the directory layout is consulted. Raises ReviewPackError when
    no PSUR JSON exists (the run has not completed).
    """
    run_dir = Path(run_dir)
    out_dir = run_dir / "output"
    if not out_dir.is_dir():
        raise ReviewPackError(f"no output directory in {run_dir}")

    psur_json: Optional[Path] = None
    named: Dict[str, Optional[Path]] = {
        "statistics": None, "validation": None, "traceability": None,
        "docx": None, "tables_docx": None,
    }
    for path in sorted(out_dir.iterdir()):
        name = path.name
        if name.startswith("PSUR_Tables_") and name.endswith(".docx"):
            named["tables_docx"] = path
        elif name.endswith(".docx"):
            named["docx"] = path
        elif name.endswith(".orig.json"):
            continue  # pre-review snapshot kept by the edit engine
        elif name.endswith(".json"):
            stem = path.stem
            matched = False
            for suffix in _ARTIFACT_SUFFIXES:
                if stem.endswith(suffix):
                    named[suffix.lstrip("_")] = path
                    matched = True
                    break
            if not matched and stem.startswith("PSUR_"):
                psur_json = path
    if psur_json is None:
        raise ReviewPackError(
            f"no PSUR JSON artifact found in {out_dir} — has the run completed?")

    events = run_dir / "events.json"
    return {
        "psur_json": psur_json,
        "events": events if events.exists() else None,
        **named,
    }


def _load_json(path: Optional[Path]) -> Any:
    if path is None or not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ── Claim index ──────────────────────────────────────────────────────

# Stat-path prefix → the input dataset that produced it.
_DATASET_BY_PREFIX: List[Tuple[str, str]] = [
    ("total_units_sold", "sales"),
    ("units_by", "sales"),
    ("eea_units", "sales"),
    ("eea_countries", "sales"),
    ("uk_units", "sales"),
    ("section_c_region_rows", "sales"),
    ("countries_above_5pct", "sales"),
    ("reusable_units", "sales"),
    ("single_use_units", "sales"),
    ("total_complaints", "complaints"),
    ("complaints_by", "complaints"),
    ("harm_by", "complaints"),
    ("serious_", "complaints"),
    ("uk_complaints", "complaints"),
    ("uk_serious_incidents", "complaints"),
    ("table7_rows", "complaints"),
    ("eu_uk_serious_incident_count", "complaints"),
    ("fda_mdr_count", "complaints"),
    ("reusable_complaints", "complaints"),
    ("single_use_complaints", "complaints"),
]
_DEFAULT_DATASET = "sales + complaints"
_SOURCE_MODULE = "statistics.py::compute_psur_statistics"

# Stat paths excluded from narrative matching: identifiers and label-like
# values that would create false provenance links.
_SKIP_PATH_RE = re.compile(
    r"(surveillance_period|denominator_type|denominator_description|"
    r"complaint_number_format|_display$|_labels|monthly_labels|"
    r"occurrence_code|occurrence_label|occurrence_description)"
)

# Lookbehind excludes digits glued to words (model names like "X100").
_NUM_TOKEN_RE = re.compile(r"(?<![\w.\-])\d[\d,]*(?:\.\d+)?%?")
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")


def _dataset_for(path: str) -> str:
    for prefix, dataset in _DATASET_BY_PREFIX:
        if path.startswith(prefix):
            return dataset
    return _DEFAULT_DATASET


def _walk_numeric_leaves(value: Any, path: str,
                         out: List[Tuple[str, float]]) -> None:
    """Collect (dotted_path, numeric_value) for every numeric leaf."""
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        out.append((path, float(value)))
    elif isinstance(value, dict):
        for k, v in value.items():
            _walk_numeric_leaves(v, f"{path}.{k}" if path else str(k), out)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _walk_numeric_leaves(item, f"{path}.{i}", out)


def build_claim_table(stats: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Every deterministic quantitative fact, keyed by claim id.

    Claim ids are ``clm-<stat_path>`` — a pure function of the statistics
    artifact, so they are stable across pack rebuilds.
    """
    leaves: List[Tuple[str, float]] = []
    _walk_numeric_leaves(stats, "", leaves)
    claims: Dict[str, Dict[str, Any]] = {}
    for path, value in leaves:
        if _SKIP_PATH_RE.search(path):
            continue
        claims[f"clm-{path}"] = {
            "stat_path": path,
            "value": value,
            "source_module": _SOURCE_MODULE,
            "source_dataset": _dataset_for(path),
        }
    return claims


def _token_to_float(token: str) -> Optional[float]:
    t = token.rstrip("%").replace(",", "")
    try:
        return float(t)
    except ValueError:
        return None


def _decimals(token: str) -> int:
    t = token.rstrip("%")
    return len(t.split(".", 1)[1]) if "." in t else 0


def match_token(token: str,
                value_index: Dict[float, List[str]]) -> List[str]:
    """Claim ids whose value matches a narrative number token.

    Matching rules (deliberately conservative — a wrong provenance link is
    worse than an ``extracted`` mark):
      * years (1900–2099) never match;
      * integers < 10 match only when exactly one claim has that value;
      * decimals match a claim when the claim's value rounds to the token
        at the token's displayed precision;
      * percent tokens additionally try value*100 (rate → percentage).
    """
    if _YEAR_RE.match(token.rstrip("%")):
        return []
    tv = _token_to_float(token)
    if tv is None:
        return []
    dec = _decimals(token)

    def _lookup(target: float) -> List[str]:
        exact = value_index.get(target, [])
        if exact:
            return list(exact)
        if dec > 0:
            return [cid for v, cids in value_index.items()
                    if round(v, dec) == target
                    for cid in cids]
        return []

    matches = _lookup(tv)
    if not matches and token.endswith("%"):
        matches = [cid for v, cids in value_index.items()
                   if round(v * 100, max(dec, 1) if dec else 4) ==
                   round(tv, max(dec, 1) if dec else 4)
                   for cid in cids]
    if dec == 0 and tv < 10 and len(matches) != 1:
        return []
    return matches


def index_narrative_claims(
    blocks_by_section: Dict[str, List[Dict[str, Any]]],
    claims: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Scan every narrative paragraph for quantitative claims.

    Structured section values are the preferred provenance path — but the
    stub-safe general case is that narrative prose embeds the numbers, so
    each numeric token is matched back to the deterministic claim table.
    Tokens with no deterministic source are recorded with
    ``provenance: "extracted"`` and an empty claim list.
    """
    value_index: Dict[float, List[str]] = {}
    for cid, claim in claims.items():
        value_index.setdefault(claim["value"], []).append(cid)
    for cids in value_index.values():
        cids.sort()

    occurrences: List[Dict[str, Any]] = []
    for section_key, blocks in blocks_by_section.items():
        for block in blocks:
            if block["kind"] == "paragraph":
                for m in _NUM_TOKEN_RE.finditer(block["text"]):
                    token = m.group(0)
                    cids = match_token(token, value_index)
                    occurrences.append({
                        "anchor": block["anchor"],
                        "section": section_key,
                        "token": token,
                        "char_offset": m.start(),
                        "claim_ids": cids,
                        "provenance": "deterministic" if cids else "extracted",
                    })
            elif block["kind"] == "table":
                # Table cells come straight from structured section output:
                # deterministic by construction.
                for row, row_anchor in zip(block["rows"],
                                           block["row_anchors"]):
                    for col, cell in row.items():
                        if isinstance(cell, bool) or not isinstance(
                                cell, (int, float)):
                            continue
                        cids = sorted(value_index.get(float(cell), []))
                        occurrences.append({
                            "anchor": row_anchor,
                            "section": section_key,
                            "token": str(cell),
                            "column": col,
                            "claim_ids": cids,
                            "provenance": "deterministic",
                        })
    return occurrences


# ── Findings register ────────────────────────────────────────────────

_SECTION_TAG_RE = re.compile(r"\[([A-M]_[a-z0-9_]+)\]")
_SECTION_WORD_RE = re.compile(r"\bSection ([A-M])\b")
_LETTER_TO_KEY = {section_letter(k): k for k in SECTION_ORDER}


def _finding_section(message: str) -> Optional[str]:
    m = _SECTION_TAG_RE.search(message)
    if m and m.group(1) in SECTION_ORDER:
        return m.group(1)
    m = _SECTION_WORD_RE.search(message)
    if m:
        return _LETTER_TO_KEY.get(m.group(1))
    return None


def _finding_severity(message: str) -> str:
    lower = message.lower()
    if "fabricat" in lower:
        return "critical"
    if lower.startswith("schema") or "traceab" in lower or "leakage" in lower:
        return "major"
    if "consisten" in lower or "contradic" in lower:
        return "major"
    return "minor"


def build_findings_register(
        validation: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Validator findings with severity + affected anchors."""
    findings: List[Dict[str, Any]] = []
    for i, message in enumerate((validation or {}).get("errors", [])):
        section = _finding_section(str(message))
        findings.append({
            "id": f"fnd-{i + 1}",
            "message": str(message),
            "severity": _finding_severity(str(message)),
            "section": section,
            "anchors": [f"sec-{section_letter(section)}"] if section else [],
        })
    return findings


# ── Threshold register ───────────────────────────────────────────────

def build_threshold_register(
    stats: Dict[str, Any],
    events: Optional[List[Dict[str, Any]]],
    table_anchor_by_field: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Every RACT / occurrence threshold comparison in the run.

    Sources: Table-8 rows (occurrence codes O1–O5 with max expected rates),
    the UCL trend verdict, and — when the event stream is available —
    the pipeline's own RACT occurrence-classification decisions.
    """
    register: List[Dict[str, Any]] = []

    for i, row in enumerate(stats.get("table8_rows") or []):
        observed = row.get("worldwide_rate")
        threshold = row.get("occurrence_max_expected_rate")
        if observed is None or threshold is None:
            continue
        register.append({
            "id": f"thr-t8-{i + 1}",
            "kind": "occurrence_code",
            "section": "F_product_complaint_types_counts_and_rates",
            "harm": row.get("harm"),
            "medical_device_problem": row.get("medical_device_problem"),
            "observed_rate": observed,
            "threshold": threshold,
            "occurrence_code": row.get("occurrence_code"),
            "occurrence_label": row.get("occurrence_label"),
            "exceeded": bool(observed > threshold),
            "anchor": table_anchor_by_field.get(
                "table8", "sec-F"),
            "source": "statistics.py table8_rows (RACT occurrence codes)",
        })

    trend = stats.get("trend_analysis") or {}
    if trend:
        register.append({
            "id": "thr-trend-ucl",
            "kind": "ucl_trend",
            "section": "G_information_from_trend_reporting",
            "observed_rate": trend.get("current_rate"),
            "threshold": trend.get("ucl_3sigma"),
            "status": trend.get("status"),
            "western_electric_violations":
                trend.get("western_electric_violations", []),
            "exceeded": trend.get("status") == "ALERT",
            "anchor": "sec-G",
            "source": "statistics.py trend_analysis (Western Electric rules)",
        })

    for ev in events or []:
        if ev.get("kind") != "decision":
            continue
        if ev.get("decision") == "ract_occurrence_classification":
            out = ev.get("output") or {}
            inputs = ev.get("inputs_summary") or {}
            register.append({
                "id": f"thr-ract-{len(register) + 1}",
                "kind": "ract_decision",
                "section": "F_product_complaint_types_counts_and_rates",
                "harm": inputs.get("harm"),
                "medical_device_problem":
                    inputs.get("medical_device_problem"),
                "observed_rate": inputs.get("observed_rate"),
                "threshold": inputs.get("ract_max_expected_rate"),
                "complaint_count": inputs.get("complaint_count"),
                "occurrence_code": out.get("occurrence_code"),
                "occurrence_label": out.get("occurrence_label"),
                "rate_vs_ract": out.get("rate_vs_ract"),
                "exceeded": out.get("rate_vs_ract") == "EXCEEDS",
                "reason": ev.get("reason"),
                "regulatory_basis": ev.get("regulatory_basis", []),
                "anchor": "sec-F",
                "source": "pipeline decision event "
                          "(ract_occurrence_classification)",
            })
    return register


# ── Regulatory hooks ─────────────────────────────────────────────────

def build_regulatory_hooks() -> Dict[str, Dict[str, Any]]:
    """Per-section MDCG 2022-21 knowledge + section guidance headers.

    These constraint files are the ONLY regulatory sources the review
    agent may cite.
    """
    kb = _load_json(Path(MDCG_KB_PATH)) or {}
    guidance = _load_json(Path(SECTION_GUIDANCE_PATH)) or {}
    kb_sections = kb.get("section_knowledge", {})
    guide_sections = guidance.get("sections", {})

    hooks: Dict[str, Dict[str, Any]] = {}
    for key in SECTION_ORDER:
        g = guide_sections.get(key, {})
        k = kb_sections.get(key, {})
        hooks[key] = {
            "section_title": g.get("section_title"),
            "purpose": g.get("purpose"),
            "mdcg_section_ref": k.get("mdcg_section_ref"),
            "regulatory_purpose": k.get("regulatory_purpose"),
            "required_elements": k.get("required_elements", []),
        }
    return hooks


# ── Agenda ───────────────────────────────────────────────────────────

# Spoken stop titles, in template order — mirrors the default agenda in
# the behaviour spec (admin/scope → sales → complaints → trend → vigilance
# → FSCA → CAPA → literature → external data → PMCF → benefit-risk →
# conclusions → open items). Template order already tells that story.
_STOP_TITLES = {
    "A_executive_summary": "Executive summary and benefit-risk conclusion",
    "B_scope_and_device_description": "Administrative scope and device description",
    "C_volume_of_sales_and_population_exposure": "Sales volume and market exposure",
    "D_information_on_serious_incidents": "Serious incidents and vigilance",
    "E_customer_feedback": "Customer feedback",
    "F_product_complaint_types_counts_and_rates":
        "Complaint types, counts, rates and IMDRF distribution",
    "G_information_from_trend_reporting": "Trend analysis and threshold exceedances",
    "H_information_from_fsca": "Field safety corrective actions",
    "I_corrective_and_preventive_actions": "Corrective and preventive actions",
    "J_scientific_literature_review": "Scientific literature and external data",
    "K_review_of_external_databases_and_registries":
        "External databases and registries",
    "L_pmcf": "Post-market clinical follow-up",
    "M_findings_and_conclusions": "Findings, benefit-risk impact and conclusions",
}


def build_agenda(
    findings: List[Dict[str, Any]],
    thresholds: List[Dict[str, Any]],
    open_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Ordered review stops; sections with validator findings, threshold
    exceedances, or open items are flagged ``attention: true``."""
    findings_by_section: Dict[Optional[str], int] = {}
    for f in findings:
        findings_by_section[f["section"]] = \
            findings_by_section.get(f["section"], 0) + 1
    exceeded_sections = {t["section"] for t in thresholds if t.get("exceeded")}
    open_sections = {o["section"] for o in open_items}

    agenda: List[Dict[str, Any]] = []
    for key in SECTION_ORDER:
        reasons: List[str] = []
        n = findings_by_section.get(key, 0)
        if n:
            reasons.append(f"{n} validator finding(s)")
        if key in exceeded_sections:
            reasons.append("threshold exceedance")
        if key in open_sections:
            reasons.append("open item(s)")
        agenda.append({
            "stop_id": f"stop-{section_letter(key)}",
            "section": key,
            "title": _STOP_TITLES.get(key, key),
            "anchor": f"sec-{section_letter(key)}",
            "attention": bool(reasons),
            "attention_reasons": reasons,
        })
    agenda.append({
        "stop_id": "stop-open-items",
        "section": None,
        "title": "Open items and follow-ups",
        "anchor": None,
        "attention": bool(open_items),
        "attention_reasons":
            [f"{len(open_items)} open item(s)"] if open_items else [],
    })
    return agenda


# ── Pack assembly ────────────────────────────────────────────────────

def build_review_pack(run_dir: Path,
                      run_id: Optional[str] = None) -> Dict[str, Any]:
    """Compile the full review pack for a completed run workspace."""
    run_dir = Path(run_dir)
    artifacts = resolve_run_artifacts(run_dir)
    psur = _load_json(artifacts["psur_json"]) or {}
    stats = _load_json(artifacts["statistics"]) or psur.get("_statistics", {})
    validation = _load_json(artifacts["validation"])
    events = _load_json(artifacts["events"])

    sections = psur.get("sections", {})
    cover = psur.get("psur_cover_page", {})

    # Section map with anchored blocks.
    blocks_by_section: Dict[str, List[Dict[str, Any]]] = {}
    section_map: List[Dict[str, Any]] = []
    open_items: List[Dict[str, Any]] = []
    hooks = build_regulatory_hooks()

    for key in SECTION_ORDER:
        data = sections.get(key)
        blocks = section_blocks(key, data) if isinstance(data, dict) else []
        blocks_by_section[key] = blocks
        narrative = "\n\n".join(
            b["text"] for b in blocks if b["kind"] == "paragraph")
        for block in blocks:
            if block["kind"] != "paragraph":
                continue
            for sentinel in find_open_items(block["text"]):
                open_items.append({
                    "id": f"open-{len(open_items) + 1}",
                    "sentinel": sentinel,
                    "section": key,
                    "anchor": block["anchor"],
                    "context": block["text"][:280],
                })
        section_map.append({
            "section": key,
            "letter": section_letter(key),
            "anchor": f"sec-{section_letter(key)}",
            "header_text": hooks[key]["section_title"] or key,
            "narrative_text": narrative,
            "blocks": blocks,
            "tables": [b["anchor"] for b in blocks if b["kind"] == "table"],
        })

    claims = build_claim_table(stats)
    occurrences = index_narrative_claims(blocks_by_section, claims)
    findings = build_findings_register(validation)

    table_anchor_by_field: Dict[str, str] = {}
    for blocks in blocks_by_section.values():
        for b in blocks:
            if b["kind"] == "table" and "table_8" in b["field"]:
                table_anchor_by_field["table8"] = b["anchor"]
    thresholds = build_threshold_register(stats, events, table_anchor_by_field)
    agenda = build_agenda(findings, thresholds, open_items)

    device_name = (
        (psur.get("form", {}).get("document_control", {}) or {})
        .get("product_or_product_family")
        or (cover.get("document_information") or {}).get("device_name")
        or ""
    )
    pack: Dict[str, Any] = {
        "pack_version": PACK_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id or run_dir.name,
        "device_name": device_name,
        "surveillance_period": stats.get("surveillance_period", {}),
        "validation_passed": bool((validation or {}).get("passed", False)),
        "artifacts": {k: (v.name if v else None)
                      for k, v in artifacts.items()},
        "cover_blocks": cover_blocks(cover) if isinstance(cover, dict) else [],
        "section_map": section_map,
        "claim_index": {"claims": claims, "occurrences": occurrences},
        "findings_register": findings,
        "open_items": open_items,
        "threshold_register": thresholds,
        "regulatory_hooks": hooks,
        "agenda": agenda,
    }
    return pack


def write_review_pack(run_dir: Path,
                      run_id: Optional[str] = None) -> Path:
    """Build the pack and persist it to ``<run_dir>/review/review_pack.json``."""
    pack = build_review_pack(run_dir, run_id=run_id)
    review_dir = Path(run_dir) / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    path = review_dir / "review_pack.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(pack, f, indent=2, default=str)
    return path
