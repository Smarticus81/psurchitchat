"""Anchor-id contract for the review layer.

Every paragraph and table row in the PSUR document view carries a stable
anchor id. The SAME functions here produce the ids used in
``review_pack.json`` (pack_builder) and in the rendered HTML
(html_renderer) — that identity is the contract that lets the voice agent
point at exactly what it is discussing.

Anchor scheme (all ids are deterministic functions of the PSUR JSON):

  ``sec-<L>``                  — section container (L = section letter A–M)
  ``sec-<L>.<field>.p<n>``     — paragraph *n* (1-based) of narrative field
  ``tbl-<L>.<field>``          — table rendered from a list-of-dicts field
  ``tbl-<L>.<field>.r<n>``     — row *n* (1-based) of that table
  ``cover.<field>.p<n>``       — cover-page narrative paragraph
  ``tbl-cover.<field>[.r<n>]`` — cover-page table / row

Ids never depend on rendering state, timestamps, or iteration over
unordered structures, so rebuilding the pack from unchanged artifacts
yields byte-identical anchors (see tests/test_review_pack.py).
"""
import json
import re
from functools import lru_cache
from typing import Any, Dict, Iterator, List, Optional

from config import TEMPLATE_SCHEMA_PATH

# The 13 canonical section keys in template order.
SECTION_ORDER: List[str] = [
    "A_executive_summary",
    "B_scope_and_device_description",
    "C_volume_of_sales_and_population_exposure",
    "D_information_on_serious_incidents",
    "E_customer_feedback",
    "F_product_complaint_types_counts_and_rates",
    "G_information_from_trend_reporting",
    "H_information_from_fsca",
    "I_corrective_and_preventive_actions",
    "J_scientific_literature_review",
    "K_review_of_external_databases_and_registries",
    "L_pmcf",
    "M_findings_and_conclusions",
]

# Sentinels that mark unresolved human decisions in narrative text.
# The generation pipeline does not currently emit a fixed sentinel token,
# so the review layer recognises the documented one plus common
# placeholder forms left by templates or agents.
OPEN_ITEM_SENTINELS: List[str] = [
    "[HUMAN_RESOLUTION_REQUIRED]",
    "[HUMAN_REVIEW]",
    "[PLACEHOLDER]",
    "[TBD]",
    "[TODO]",
]

_PARA_SPLIT_RE = re.compile(r"\n{2,}|\r\n{2,}")


def section_letter(section_key: str) -> str:
    """``A_executive_summary`` → ``A``."""
    return section_key.split("_", 1)[0]


@lru_cache(maxsize=1)
def _schema_field_order() -> Dict[str, List[str]]:
    """Field order per section, as declared in template_schema.json.

    JSON object order is preserved by ``json.load``, so this reflects the
    authoritative template ordering.
    """
    with open(TEMPLATE_SCHEMA_PATH, encoding="utf-8") as f:
        schema = json.load(f)["schema"]
    sections = schema.get("properties", {}).get("sections", {}).get("properties", {})
    return {
        key: list(spec.get("properties", {}).keys())
        for key, spec in sections.items()
    }


def ordered_fields(section_key: str, section_data: Dict[str, Any]) -> List[str]:
    """Fields of *section_data* in template order; unknown fields last,
    alphabetically (deterministic)."""
    declared = _schema_field_order().get(section_key, [])
    present = [f for f in declared if f in section_data]
    extras = sorted(k for k in section_data
                    if k not in declared and not k.startswith("_"))
    return present + extras


def split_paragraphs(text: str) -> List[str]:
    """Split narrative text into display paragraphs (blank-line separated;
    single newlines are kept inside a paragraph). Empty results dropped."""
    parts = [p.strip() for p in _PARA_SPLIT_RE.split(text or "")]
    return [p for p in parts if p]


def _is_table(value: Any) -> bool:
    """A list of dicts renders as a table."""
    return (isinstance(value, list) and len(value) > 0
            and all(isinstance(r, dict) for r in value))


def _table_columns(rows: List[Dict[str, Any]]) -> List[str]:
    """Union of row keys, ordered by first appearance (deterministic)."""
    cols: List[str] = []
    for row in rows:
        for k in row:
            if k not in cols:
                cols.append(k)
    return cols


def iter_blocks(prefix: str, section_key: Optional[str],
                data: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Yield anchored content blocks for one section (or the cover page).

    *prefix* is the anchor prefix: the section letter for sections
    (``sec-A`` / ``tbl-A``) or ``cover``. Blocks are dicts:

      {"kind": "paragraph", "anchor", "field", "text"}
      {"kind": "table", "anchor", "field", "columns", "rows",
       "row_anchors": [...]}

    Nested dict fields flatten one level with dotted field names; scalar
    values become single paragraphs; tables come from list-of-dict values.
    """
    fields = (ordered_fields(section_key, data) if section_key
              else [k for k in data if not k.startswith("_")])
    for field in fields:
        yield from _blocks_for_value(prefix, field, data[field])


def _blocks_for_value(prefix: str, field: str,
                      value: Any) -> Iterator[Dict[str, Any]]:
    if value is None:
        return
    if _is_table(value):
        anchor = f"tbl-{prefix}.{field}"
        yield {
            "kind": "table",
            "anchor": anchor,
            "field": field,
            "columns": _table_columns(value),
            "rows": value,
            "row_anchors": [f"{anchor}.r{i + 1}" for i in range(len(value))],
        }
    elif isinstance(value, dict):
        for sub in sorted(value) if _field_order_unknown(value) else value:
            yield from _blocks_for_value(prefix, f"{field}.{sub}", value[sub])
    elif isinstance(value, list):
        # List of scalars: one paragraph per item.
        for i, item in enumerate(value):
            if isinstance(item, (dict, list)):
                yield from _blocks_for_value(prefix, f"{field}.{i}", item)
            else:
                yield {
                    "kind": "paragraph",
                    "anchor": f"sec-{prefix}.{field}.p{i + 1}",
                    "field": field,
                    "text": str(item),
                }
    else:
        text = str(value)
        for i, para in enumerate(split_paragraphs(text) or [text.strip()]):
            if not para:
                continue
            yield {
                "kind": "paragraph",
                "anchor": f"sec-{prefix}.{field}.p{i + 1}",
                "field": field,
                "text": para,
            }


def _field_order_unknown(d: Dict[str, Any]) -> bool:
    """Dicts loaded from JSON preserve insertion order — trust it. This
    hook exists so a future non-JSON source can force sorted order."""
    return False


def section_blocks(section_key: str,
                   section_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """All anchored blocks for one section, in template field order."""
    letter = section_letter(section_key)
    return list(iter_blocks(letter, section_key, section_data))


def cover_blocks(cover_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Anchored blocks for the PSUR cover page."""
    return list(iter_blocks("cover", None, cover_data))


def find_open_items(text: str) -> List[str]:
    """Sentinels present in *text* (exact, case-sensitive tokens)."""
    return [s for s in OPEN_ITEM_SENTINELS if s in (text or "")]
