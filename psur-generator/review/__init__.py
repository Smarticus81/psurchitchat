"""Senior Reviewer — live voice-driven review layer for generated PSURs.

Additive to the generation pipeline (never modifies its behaviour):

  anchors.py            — the anchor-id contract shared by the review pack
                          and the HTML document view.
  pack_builder.py       — deterministic review_pack.json compiler.
  html_renderer.py      — anchored HTML rendering of the PSUR document.
  edit_engine.py        — staged narrative edits, audit ledger, re-validation.
  session.py            — per-run review session state + WebSocket hub.
  agent_instructions.py — Realtime voice-agent system instructions.
  router.py             — FastAPI routes under /review/{run_id}/...
  ui/                   — browser single-page review app (vanilla JS).
"""
