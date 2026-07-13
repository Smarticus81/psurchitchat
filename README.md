# bestpsurgenerator

Automated generator for **Periodic Safety Update Reports (PSURs)** for
medical devices — EU MDR Article 86 / MDCG 2022-21 compliant, with
UK MDR 2024 (Part 4A) support — plus **Senior Reviewer**, a live
voice-driven review experience for the generated report.

## PSUR generation

All commands run from `psur-generator/`:

```bash
cd psur-generator
pip install -r requirements.txt

# Generate a full PSUR (requires ANTHROPIC_API_KEY in .env)
python main.py generate --start 2025-01-01 --end 2025-12-31

# Validate / re-render / audit
python main.py validate path/to/PSUR.json
python main.py render path/to/PSUR.json
python main.py audit path/to/PSUR.docx

# FastAPI service (runs + SSE progress + Senior Reviewer)
uvicorn server.app:app

# Test suite (LLM fully stubbed — no network)
pytest
```

See [CLAUDE.md](CLAUDE.md) for the full architecture.

## Senior Reviewer — live voice-driven PSUR review

After a generation run completes, open the run in the browser for an
**agent-led, voice-first walkthrough** of the draft — the way a senior
PMS technical writer walks a colleague through a report before Notified
Body submission:

```
http://localhost:8000/review/<run_id>
```

- The agent **leads a structured agenda** (template order, extra
  attention on validator findings, threshold exceedances, and open
  items), presents each section, states the evidentiary basis, and
  invites challenge at every stop.
- **Barge in any time** — OpenAI Realtime over WebRTC with server-side
  semantic VAD cuts the agent off mid-sentence when you speak.
- The agent **drives the document view live**: it scrolls, jumps between
  sections, and highlights the exact paragraph or table row it is
  discussing over a control WebSocket.
- **Grounded defense**: every number the agent speaks traces through the
  review pack to the deterministic statistics layer. It defends the
  report from provenance, concedes real defects, and never invents data.
- **Live edits with an audit ledger**: narrative edits are staged as
  inline diffs, applied only on verbal confirmation, re-validated
  immediately, and recorded in an append-only `edit_ledger.jsonl`.
  Deterministically computed values are **hard-protected** — the edit
  engine rejects any change to them with the full provenance chain.
- **Session close** writes `review_session_summary.md` and regenerates
  the final docx from the edited structured content.

### Review-layer architecture (`psur-generator/review/`)

| Module | Role |
|---|---|
| `pack_builder.py` | Deterministic `review_pack.json`: section map with stable anchors, claim index with provenance, findings register, open items, threshold register, regulatory hooks, review agenda |
| `anchors.py` | The anchor-id contract shared by the pack and the HTML view |
| `html_renderer.py` | Anchored, paginated HTML document view (no lossy docx conversion) |
| `edit_engine.py` | Staged diffs, computed-value protection, JSONL ledger, post-edit re-validation |
| `session.py` | Per-run session state + control-WebSocket hub |
| `agent_instructions.py` | Realtime session instructions + tool schemas |
| `router.py` | `/review/{run_id}/…` FastAPI surface (pack, document, control WS, voice-session mint, tool relay, finalize) |
| `ui/` | Vanilla-JS single-page review app (document viewport, agenda rail, edit ledger drawer, voice HUD) |

### Voice environment

Server-side only, in `psur-generator/.env`:

```
OPENAI_API_KEY=sk-...            # required for the voice loop
OPENAI_REALTIME_MODEL=gpt-realtime-2.1   # optional override
```

The browser receives only a short-lived ephemeral client secret; the
API key never leaves the server. Without a key, the review UI still
works fully (viewport, findings, edits) — only the voice loop is
unavailable.

### Developing without any API key

```bash
cd psur-generator
python scripts/make_sample_run.py      # stubbed offline run → data/runs/ab12cd34ef56
uvicorn server.app:app
# open http://localhost:8000/review/ab12cd34ef56
```
