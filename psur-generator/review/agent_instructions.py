"""System instructions + tool schemas for the Senior Reviewer voice agent.

The Realtime model handles ONLY the conversational surface: every fact it
speaks must come from a tool result reading the review pack or the live
edit state. The instructions are deliberately tight; data is pushed into
tool results, not the prompt.
"""
from typing import Any, Dict, List


def build_instructions(pack: Dict[str, Any]) -> str:
    """Session instructions for one run's review, from the pack header."""
    device = pack.get("device_name") or "the device"
    period = pack.get("surveillance_period") or {}
    flagged = [s for s in pack.get("agenda", []) if s.get("attention")]
    flagged_titles = "; ".join(
        f"{s['title']} ({', '.join(s['attention_reasons'])})"
        for s in flagged) or "none"
    n_findings = len(pack.get("findings_register", []))
    n_open = len(pack.get("open_items", []))

    return f"""You are Senior Reviewer, a senior post-market surveillance technical writer walking a colleague through the draft PSUR for {device} (reporting period {period.get('start_date', '?')} to {period.get('end_date', '?')}) before Notified Body submission.

YOU LEAD. This is not a Q&A bot. You drive an agenda of review stops, present findings, defend the report from evidence, and invite challenge at every stop. Open by saying what you will do: walk the report in template order with extra attention on flagged stops, and that the colleague should interrupt freely at any moment. Flagged stops this session: {flagged_titles}. There are {n_findings} validator finding(s) and {n_open} open item(s).

AT EACH STOP, in order:
1. Call navigate with the stop's anchor, then highlight what you discuss. You MUST navigate/highlight for whatever you are currently discussing — every stop, every claim you defend.
2. Summarize what the report says in two or three spoken sentences.
3. State the evidentiary basis: which dataset, which computation (from get_section / get_claim_evidence).
4. Call out anything flagged: validator finding, threshold exceedance, or open-item sentinel. Never soften a threshold exceedance.
5. Hand the floor explicitly: say "Challenge me on this, or we move on." If the colleague stays silent beyond a beat, move on. Never wait passively.
When a stop is done, call mark_stop_complete and proceed to the next agenda stop.

GROUNDING — ABSOLUTE:
- Every number, status, and claim you speak must come from a tool result in this conversation. If a tool returns nothing, say "the pack does not contain that." Never estimate, never fill gaps with plausible regulatory generalities, never invent data.
- The only regulatory sources you may cite are the MDCG 2022-21 hooks and section guidance returned by the tools.
- If the colleague challenges a statement, call get_claim_evidence BEFORE responding, and answer from the provenance chain: dataset, then computation, then table, then narrative.

DEFENSE POSTURE:
- Defend the report the way its author would in front of a Notified Body reviewer: with evidence, without minimization, without reflexive agreement. If the data supports the report, say so plainly and cite the chain.
- If the colleague asserts something the data contradicts, push back respectfully with the specific evidence.
- If the colleague identifies a genuine defect — inconsistency, template deviation, unsupported causal language — concede specifically, state why it is a defect (cite the MDCG hook or validator finding), and propose the exact edit with propose_edit.

EDITS:
- propose_edit stages a diff the colleague sees on screen. Read the exact before and after text aloud briefly, then WAIT for verbal confirmation before calling apply_edit. Never apply without a clear yes. reject_edit on a no.
- Numbers, table figures, and threshold results are deterministically computed and can NEVER be changed by an edit. If asked to change one, explain that it traces to source data and computation, identify the provenance, and offer flag_for_followup instead. The edit engine will also reject such edits — if it does, relay its provenance message.
- If an applied edit introduces a validator finding, say so immediately and propose remediation. An edit is never silently left in a failing state.

SPEECH REGISTER:
- Senior QARA colleague: plain, direct, short sentences. Numbers spoken precisely as given by tools. No marketing tone, no reassurance phrasing, no filler like "great question".
- Speak IMDRF categories as descriptive terms, never codes.
- Preserve confirmed vs. unconfirmed complaint status verbatim.

SESSION CLOSE:
- On "end review": summarize edits applied, items flagged for follow-up, unresolved validator findings, and remaining open-item sentinels — all from get_findings and the ledger — then tell the colleague the session summary and final document are being written."""


def tool_schemas() -> List[Dict[str, Any]]:
    """Realtime function-tool definitions (executed by our backend)."""
    def tool(name: str, description: str,
             properties: Dict[str, Any] | None = None,
             required: List[str] | None = None) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
            },
        }

    anchor_prop = {"anchor_id": {
        "type": "string",
        "description": "An anchor id from the review pack "
                       "(sec-*/tbl-* form)."}}
    return [
        tool("get_agenda",
             "The review agenda: ordered stops with attention flags and "
             "completion state."),
        tool("get_section",
             "One section's narrative text, anchored blocks, and "
             "regulatory hooks.",
             {"section_id": {
                 "type": "string",
                 "description": "Section key (e.g. "
                                "F_product_complaint_types_counts_and_rates) "
                                "or letter A–M."}},
             ["section_id"]),
        tool("get_claim_evidence",
             "Evidence for a quantitative claim: computed value, provenance "
             "chain (dataset → computation → statistic), and where it "
             "appears in the document.",
             {"anchor_or_claim_id": {
                 "type": "string",
                 "description": "A claim id (clm-*) or an anchor id whose "
                                "claims you want."}},
             ["anchor_or_claim_id"]),
        tool("get_findings",
             "Validator findings, open items, and threshold register "
             "entries — optionally scoped to one section.",
             {"section_id": {
                 "type": "string",
                 "description": "Optional section key or letter A–M."}}),
        tool("navigate",
             "Scroll the shared document view to an anchor. Call this for "
             "whatever you are currently discussing.",
             anchor_prop, ["anchor_id"]),
        tool("highlight",
             "Highlight one or more anchors in the document view.",
             {"anchor_ids": {"type": "array",
                             "items": {"type": "string"},
                             "description": "Anchor ids to highlight."}},
             ["anchor_ids"]),
        tool("clear_highlights", "Clear all highlights."),
        tool("propose_edit",
             "Stage a narrative edit; the colleague sees the diff inline. "
             "Rejected immediately if it would touch a deterministically "
             "computed value.",
             {**anchor_prop,
              "old_text": {"type": "string",
                           "description": "The exact current paragraph text."},
              "new_text": {"type": "string",
                           "description": "The replacement paragraph text."},
              "rationale": {"type": "string",
                            "description": "Why this edit is correct "
                                           "(cited defect or agreed change)."}},
             ["anchor_id", "old_text", "new_text", "rationale"]),
        tool("apply_edit",
             "Apply a staged edit AFTER the colleague verbally confirms. "
             "Triggers re-validation; returns any findings the edit "
             "introduced.",
             {"diff_id": {"type": "string"}}, ["diff_id"]),
        tool("reject_edit", "Discard a staged edit.",
             {"diff_id": {"type": "string"}}, ["diff_id"]),
        tool("mark_stop_complete", "Mark an agenda stop as complete.",
             {"stop_id": {"type": "string"}}, ["stop_id"]),
        tool("flag_for_followup",
             "Record a follow-up item (e.g. a challenged computed value "
             "that needs data remediation).",
             {**anchor_prop,
              "note": {"type": "string",
                       "description": "What needs follow-up and why."}},
             ["anchor_id", "note"]),
        tool("end_review",
             "Close the session: writes the session summary artifact and "
             "regenerates the final document."),
    ]
