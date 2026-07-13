"""Anchored HTML rendering of the PSUR document view.

Renders the review pack's own section blocks — the SAME structures the
pack builder anchored — so every element id in the HTML is identical to
the anchor id in ``review_pack.json`` by construction. No third-party
docx conversion is involved: the anchor contract matters more than pixel
fidelity, so the document is rendered from the structured section
content, paginated per template section.

Contract:
  * every paragraph block → ``<p id="<anchor>">``
  * every table block     → ``<table id="<anchor>">`` with
    ``<tr id="<anchor>.rN">`` rows
  * every section         → ``<section id="sec-<L>" class="psur-page">``

``render_document_html`` produces the full document view;
``render_section_html`` produces one section's inner HTML for live DOM
patching after an edit.
"""
import html
import re
from typing import Any, Dict, List

from review.anchors import OPEN_ITEM_SENTINELS

_SENTINEL_RE = re.compile(
    "(" + "|".join(re.escape(s) for s in OPEN_ITEM_SENTINELS) + ")")


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _label(raw: str) -> str:
    """``complaint_rate_calculation`` → ``Complaint rate calculation``."""
    text = raw.replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else text


def _render_paragraph_text(text: str) -> str:
    """Escape narrative text and wrap open-item sentinels for styling."""
    escaped = _esc(text)
    return _SENTINEL_RE.sub(
        r'<mark class="open-item">\1</mark>', escaped)


def render_block(block: Dict[str, Any]) -> str:
    """One anchored content block → HTML fragment."""
    if block["kind"] == "paragraph":
        return (f'<p id="{_esc(block["anchor"])}" class="psur-para" '
                f'data-field="{_esc(block["field"])}">'
                f'{_render_paragraph_text(block["text"])}</p>')

    columns: List[str] = block["columns"]
    head = "".join(f"<th>{_esc(_label(c))}</th>" for c in columns)
    rows_html: List[str] = []
    for row, row_anchor in zip(block["rows"], block["row_anchors"]):
        cells = "".join(
            f'<td data-col="{_esc(c)}">{_esc(row.get(c, ""))}</td>'
            for c in columns)
        rows_html.append(f'<tr id="{_esc(row_anchor)}">{cells}</tr>')
    return (
        f'<div class="psur-table-wrap">'
        f'<div class="psur-table-caption">{_esc(_label(block["field"]))}</div>'
        f'<table id="{_esc(block["anchor"])}" class="psur-table" '
        f'data-field="{_esc(block["field"])}">'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table></div>"
    )


def render_section_body(section_entry: Dict[str, Any]) -> str:
    """Inner HTML of one section (blocks only, no <section> wrapper).
    Used both for the initial render and for post-edit DOM patches."""
    parts: List[str] = []
    current_field = None
    for block in section_entry["blocks"]:
        top_field = block["field"].split(".", 1)[0]
        if top_field != current_field:
            current_field = top_field
            parts.append(
                f'<h3 class="psur-field-heading">{_esc(_label(top_field))}</h3>')
        parts.append(render_block(block))
    if not parts:
        parts.append('<p class="psur-empty">No content generated '
                     'for this section.</p>')
    return "".join(parts)


def render_section_html(section_entry: Dict[str, Any]) -> str:
    """One full section as a paginated ``<section>`` element."""
    anchor = section_entry["anchor"]
    return (
        f'<section id="{_esc(anchor)}" class="psur-page" '
        f'data-section="{_esc(section_entry["section"])}">'
        f'<h2 class="psur-section-header">'
        f'{_esc(section_entry["header_text"])}</h2>'
        f'<div class="psur-section-body">'
        f'{render_section_body(section_entry)}</div>'
        f"</section>"
    )


def render_cover_html(pack: Dict[str, Any]) -> str:
    """Cover page rendered from the pack's anchored cover blocks."""
    parts = [
        '<section id="cover" class="psur-page psur-cover" '
        'data-section="cover">',
        f'<h1 class="psur-title">Periodic Safety Update Report</h1>',
        f'<div class="psur-device-name">{_esc(pack.get("device_name", ""))}</div>',
    ]
    period = pack.get("surveillance_period") or {}
    if period:
        parts.append(
            f'<div class="psur-period">Reporting period: '
            f'{_esc(period.get("start_date", ""))} to '
            f'{_esc(period.get("end_date", ""))}</div>')
    current_field = None
    for block in pack.get("cover_blocks", []):
        top_field = block["field"].split(".", 1)[0]
        if top_field != current_field:
            current_field = top_field
            parts.append(
                f'<h3 class="psur-field-heading">{_esc(_label(top_field))}</h3>')
        parts.append(render_block(block))
    parts.append("</section>")
    return "".join(parts)


def render_document_html(pack: Dict[str, Any]) -> str:
    """The full paginated document view (inner HTML for #document)."""
    parts = [render_cover_html(pack)]
    for entry in pack["section_map"]:
        parts.append(render_section_html(entry))
    return "".join(parts)
