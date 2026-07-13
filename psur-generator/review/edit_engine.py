"""Edit engine — staged narrative edits with an audit-grade ledger.

Canonical edit target is the STRUCTURED section content (the PSUR JSON
the renderers consume) — never the docx binary and never the HTML. Each
applied edit rewrites the affected paragraph inside the section field,
persists the PSUR JSON (keeping a ``*.orig.json`` snapshot of the
pre-review document), rebuilds the review pack, and re-validates.

Hard constraints enforced HERE (not just in the agent prompt):

  * Edits may never alter a deterministically computed value. Every
    numeric token in the edited paragraph that the claim index links to a
    statistic (``provenance: "deterministic"``) must survive the edit
    verbatim; otherwise the edit is rejected with the value's provenance
    chain so the agent can explain it.
  * Table anchors (``tbl-*``) are rejected outright — table figures are
    deterministic output (editing tables is a v1 non-goal).

Re-validation note (stated deviation from a per-mixin scoped run): the
validator's consistency checks are inherently cross-sectional, so the
engine re-runs the full offline validator on the pre- and post-edit
document and reports the DELTA (findings introduced / resolved by the
edit). The full run is sub-second and cannot miss a cross-reference a
scoped run would.

Ledger: append-only JSONL at ``<run_dir>/review/edit_ledger.jsonl`` —
one line per applied edit with UTC timestamp, session id, anchor,
before/after text, rationale, initiator, and the validation delta. It is
exposed as a run artifact.
"""
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from review.anchors import split_paragraphs
from review.pack_builder import resolve_run_artifacts

_ANCHOR_RE = re.compile(r"^sec-([A-M]|cover)\.(.+)\.p(\d+)$")
_NUM_TOKEN_RE = re.compile(r"(?<![\w.\-])\d[\d,]*(?:\.\d+)?%?")


class EditRejected(Exception):
    """Raised when a proposed edit violates a hard constraint. The
    ``detail`` dict carries the provenance evidence for the agent to
    speak from."""

    def __init__(self, message: str, detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.detail = detail or {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EditEngine:
    """Staged-diff edit engine for one run's review session."""

    def __init__(self, session) -> None:
        """*session* is a ``review.session.ReviewSession``."""
        self.session = session
        self.run_dir = session.run_dir

    # ── Ledger ────────────────────────────────────────────────────
    @property
    def ledger_path(self) -> Path:
        return self.session.review_dir / "edit_ledger.jsonl"

    def ledger_entries(self) -> List[Dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        entries = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries

    def _append_ledger(self, entry: Dict[str, Any]) -> None:
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    # ── Anchor resolution against the structured content ─────────
    def _psur_path(self) -> Path:
        path = resolve_run_artifacts(self.run_dir)["psur_json"]
        assert path is not None
        return path

    def _load_psur(self) -> Dict[str, Any]:
        with open(self._psur_path(), encoding="utf-8") as f:
            return json.load(f)

    def _locate(self, psur: Dict[str, Any],
                anchor: str) -> Tuple[Any, str, int, str]:
        """Resolve a paragraph anchor to its structured location.

        Returns ``(container, leaf_key, paragraph_index, current_text)``
        where ``container[leaf_key]`` is the narrative string the
        paragraph lives in. Raises EditRejected for table anchors and
        unresolvable anchors.
        """
        if anchor.startswith("tbl-"):
            raise EditRejected(
                "Table content is deterministic output of the statistics "
                "layer and cannot be edited in review. Use "
                "flag_for_followup to route it to data remediation.",
                {"anchor": anchor, "constraint": "tables_immutable"})

        m = _ANCHOR_RE.match(anchor)
        if not m:
            raise EditRejected(f"Unknown anchor format: {anchor}",
                               {"anchor": anchor})
        letter, field_path, para_no = m.group(1), m.group(2), int(m.group(3))

        if letter == "cover":
            root: Any = psur.get("psur_cover_page", {})
        else:
            sections = psur.get("sections", {})
            key = next((k for k in sections if k.startswith(letter + "_")), None)
            if key is None:
                raise EditRejected(f"No section for anchor {anchor}",
                                   {"anchor": anchor})
            root = sections[key]

        segments = field_path.split(".")
        container: Any = root
        for seg in segments[:-1]:
            nxt = (container[int(seg)] if isinstance(container, list)
                   and seg.isdigit() else container.get(seg)
                   if isinstance(container, dict) else None)
            if nxt is None:
                raise EditRejected(
                    f"Anchor path not found in document: {anchor}",
                    {"anchor": anchor, "missing_segment": seg})
            container = nxt
        leaf = segments[-1]
        value = (container[int(leaf)] if isinstance(container, list)
                 and leaf.isdigit() else container.get(leaf)
                 if isinstance(container, dict) else None)
        if not isinstance(value, str):
            raise EditRejected(
                f"Anchor does not resolve to narrative text: {anchor}",
                {"anchor": anchor})
        paragraphs = split_paragraphs(value) or [value.strip()]
        if para_no < 1 or para_no > len(paragraphs):
            raise EditRejected(
                f"Paragraph {para_no} out of range for {anchor}",
                {"anchor": anchor, "paragraphs": len(paragraphs)})
        return container, leaf, para_no - 1, paragraphs[para_no - 1]

    # ── Computed-value protection ─────────────────────────────────
    def _protected_tokens(self, anchor: str) -> List[Dict[str, Any]]:
        """Deterministic claim occurrences registered on this anchor."""
        pack = self.session.get_pack()
        return [o for o in pack["claim_index"]["occurrences"]
                if o["anchor"] == anchor
                and o["provenance"] == "deterministic" and o["claim_ids"]]

    def _check_protection(self, anchor: str, old_text: str,
                          new_text: str) -> None:
        """Reject the edit if any protected numeric token is altered."""
        protected = self._protected_tokens(anchor)
        if not protected:
            return
        pack = self.session.get_pack()
        claims = pack["claim_index"]["claims"]
        old_tokens = _NUM_TOKEN_RE.findall(old_text)
        new_tokens = _NUM_TOKEN_RE.findall(new_text)
        violations = []
        seen = set()
        for occ in protected:
            token = occ["token"]
            if token in seen:
                continue
            seen.add(token)
            needed = old_tokens.count(token)
            if needed and new_tokens.count(token) < needed:
                first_claim = claims.get(occ["claim_ids"][0], {})
                violations.append({
                    "token": token,
                    "claim_ids": occ["claim_ids"],
                    "stat_path": first_claim.get("stat_path"),
                    "source_module": first_claim.get("source_module"),
                    "source_dataset": first_claim.get("source_dataset"),
                })
        if violations:
            raise EditRejected(
                "Edit rejected: it would alter deterministically computed "
                "value(s). These numbers trace to source data and "
                "computation and cannot be changed in review — "
                "flag_for_followup routes them to data remediation.",
                {"anchor": anchor, "violations": violations,
                 "constraint": "computed_values_immutable"})

    # ── Staging ───────────────────────────────────────────────────
    def propose_edit(self, anchor: str, old_text: str, new_text: str,
                     rationale: str) -> Dict[str, Any]:
        """Stage an edit; returns the diff preview. Protection checks run
        at propose time so a doomed edit is rejected immediately."""
        psur = self._load_psur()
        _, _, _, current = self._locate(psur, anchor)
        if current.strip() != (old_text or "").strip():
            raise EditRejected(
                "The document text at this anchor does not match old_text "
                "— re-read the section before proposing the edit.",
                {"anchor": anchor, "current_text": current})
        if not (new_text or "").strip():
            raise EditRejected("new_text must not be empty",
                               {"anchor": anchor})
        self._check_protection(anchor, current, new_text)

        diff_id = f"diff-{uuid.uuid4().hex[:8]}"
        diff = {
            "diff_id": diff_id,
            "anchor": anchor,
            "old_text": current,
            "new_text": new_text.strip(),
            "rationale": rationale,
            "proposed_at": _utc_now(),
            "status": "staged",
        }
        self.session.staged_edits[diff_id] = diff
        return diff

    def reject_edit(self, diff_id: str) -> Dict[str, Any]:
        diff = self.session.staged_edits.get(diff_id)
        if diff is None:
            raise EditRejected(f"Unknown diff id: {diff_id}")
        diff["status"] = "rejected"
        del self.session.staged_edits[diff_id]
        return diff

    # ── Apply + re-validate ───────────────────────────────────────
    def _validate(self, psur: Dict[str, Any]) -> List[str]:
        from validation import PSURValidator
        _, errors = PSURValidator().validate(psur)
        return errors

    def apply_edit(self, diff_id: str,
                   initiator: str = "agent_proposed_user_confirmed",
                   session_id: Optional[str] = None) -> Dict[str, Any]:
        """Apply a staged edit to the structured content and re-validate.

        Returns the ledger entry, including ``validation_delta`` with the
        findings the edit introduced or resolved. The docx is now stale —
        it is regenerated on demand / at finalize.
        """
        diff = self.session.staged_edits.get(diff_id)
        if diff is None:
            raise EditRejected(f"Unknown diff id: {diff_id}")

        psur_path = self._psur_path()
        psur = self._load_psur()
        anchor = diff["anchor"]
        container, leaf, para_idx, current = self._locate(psur, anchor)
        if current.strip() != diff["old_text"].strip():
            raise EditRejected(
                "Document changed since this edit was staged — re-propose.",
                {"anchor": anchor})
        # Protection re-check against the live pack (edits since staging
        # may have rebuilt the claim index).
        self._check_protection(anchor, current, diff["new_text"])

        before_errors = self._validate(psur)

        value = (container[int(leaf)] if isinstance(container, list)
                 else container[leaf])
        paragraphs = split_paragraphs(value) or [value.strip()]
        paragraphs[para_idx] = diff["new_text"]
        new_value = "\n\n".join(paragraphs)
        if isinstance(container, list):
            container[int(leaf)] = new_value
        else:
            container[leaf] = new_value

        # Preserve the pre-review document once, then persist the edit.
        orig = psur_path.with_suffix(".orig.json")
        if not orig.exists():
            orig.write_text(
                psur_path.read_text(encoding="utf-8"), encoding="utf-8")
        with open(psur_path, "w", encoding="utf-8") as f:
            json.dump(psur, f, indent=2, default=str)

        after_errors = self._validate(psur)
        introduced = [e for e in after_errors if e not in before_errors]
        resolved = [e for e in before_errors if e not in after_errors]

        diff["status"] = "applied"
        del self.session.staged_edits[diff_id]
        self.session.invalidate_pack()
        self.session.get_pack(rebuild=True)  # re-anchor against edited doc

        entry = {
            "ts": _utc_now(),
            "session_id": session_id or self.session.run_id,
            "diff_id": diff_id,
            "anchor": anchor,
            "before_text": diff["old_text"],
            "after_text": diff["new_text"],
            "rationale": diff["rationale"],
            "initiator": initiator,
            "validation_delta": {
                "findings_introduced": introduced,
                "findings_resolved": resolved,
            },
            "docx_stale": True,
        }
        self._append_ledger(entry)
        return entry
