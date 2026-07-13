"""Shared pytest fixtures for the PSUR generator test suite."""
import sys
from pathlib import Path

# Make psur-generator/ importable regardless of where pytest is invoked from.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402

import pytest  # noqa: E402


# ── Stub installers (shared by function- and session-scoped fixtures) ──

def _install_llm_stub(monkeypatch, calls):
    """Stub every LLM call site with a deterministic offline fake.

    - IMDRF coding prompts get a valid coding array back.
    - Everything else gets "{}" (parses as an empty JSON object).
    """
    import llm_client
    from llm_client import _NormalisedResponse, _ContentBlock, _Usage

    def _fake_create_message(*, model, max_tokens, messages, system=None,
                             temperature=0.1):
        user_text = ""
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                user_text += content
        calls.append(user_text[:120])

        if "Code these complaints" in user_text:
            n = len(re.findall(r"COMPLAINT \d+:", user_text))
            codings = [
                {
                    "complaint_number": i + 1,
                    "annex_a_code": "A030101",
                    "annex_a_term": "Cosmetic / aesthetic issue only",
                    "annex_f_code": "F0101",
                    "annex_f_term": "No Harm",
                }
                for i in range(n)
            ]
            text = json.dumps(codings)
        else:
            text = "{}"

        return _NormalisedResponse(
            content=[_ContentBlock(text=text)],
            usage=_Usage(input_tokens=10, output_tokens=10),
            model=model,
            provider="stub",
        )

    # Patch the canonical entry point and every module that imported the
    # function directly into its own namespace.
    monkeypatch.setattr(llm_client, "create_message", _fake_create_message)
    import parsers.pms_plan
    monkeypatch.setattr(parsers.pms_plan, "create_message", _fake_create_message)
    import pipeline.discovery
    monkeypatch.setattr(pipeline.discovery, "create_message", _fake_create_message)


class FakeSectionAgent:
    """Instant offline replacement for the 13 LLM section agents."""

    def __init__(self, section_key, global_context="",
                 uk_market_detected=False, class_i_no_nb=False):
        self.section_key = section_key

    def generate(self, statistics=None, device_context=None,
                 parsed_data=None):
        return {"summary": f"Stub content for {self.section_key}."}

    def remediate(self, section_content=None, remediation_prompt=None,
                  statistics=None, device_context=None, parsed_data=None):
        return section_content or {}


class NumericFakeSectionAgent(FakeSectionAgent):
    """Offline section agent whose narrative embeds the run's real
    deterministic statistics — used by review-layer tests so the claim
    index has genuine numbers to link back to their sources."""

    def generate(self, statistics=None, device_context=None,
                 parsed_data=None):
        stats = statistics or {}
        total = stats.get("total_complaints", 0)
        units = stats.get("total_units_sold", 0)
        rate_pct = round(stats.get("overall_complaint_percentage", 0.0), 4)
        si = stats.get("serious_incident_count", 0)
        trend = (stats.get("trend_analysis") or {})
        return {"summary": (
            f"During the reporting period, {total} complaints were received "
            f"against {units:,} units distributed, an overall complaint rate "
            f"of {rate_pct} percent. {si} events met the serious incident "
            f"definition. The monthly trend status was "
            f"{trend.get('status', 'STABLE')}."
        )}


def _install_section_agent_stub(monkeypatch, agent_cls=FakeSectionAgent):
    import agents.orchestrator as orchestrator_mod
    monkeypatch.setattr(orchestrator_mod, "SectionAgent", agent_cls)


def _install_audit_stub(monkeypatch):
    """Make the audit-remediation loop pass instantly without LLM calls."""
    import psur_auditor

    class _FakeReport:
        compliance_score = 96
        gap = 0

    def _fake_run_json_audit(psur, uk_market_detected=False, use_llm=True,
                             verbose=False):
        return [], _FakeReport()

    monkeypatch.setattr(psur_auditor, "run_json_audit", _fake_run_json_audit)
    return _fake_run_json_audit


# ── Function-scoped fixtures (existing API, unchanged behaviour) ─────

@pytest.fixture
def stub_llm(monkeypatch):
    """Stub every LLM call site with a deterministic offline fake."""
    calls = []
    _install_llm_stub(monkeypatch, calls)
    return calls


@pytest.fixture
def stub_section_agents(monkeypatch):
    """Replace the 13 LLM section agents with an instant offline fake."""
    _install_section_agent_stub(monkeypatch)
    return FakeSectionAgent


@pytest.fixture
def stub_audit(monkeypatch):
    """Make the audit-remediation loop pass instantly without LLM calls."""
    return _install_audit_stub(monkeypatch)


# ── Session-scoped sample run for the review-layer tests ────────────

@pytest.fixture(scope="session")
def review_run_workspace(tmp_path_factory):
    """A completed run workspace (input/ + output/ + events.json) built
    once per test session with the LLM fully stubbed. Section narratives
    embed the run's real deterministic statistics so claim-index
    provenance can be asserted against known values."""
    from config import INPUT_DIR

    mp = pytest.MonkeyPatch()
    try:
        _install_llm_stub(mp, [])
        _install_section_agent_stub(mp, NumericFakeSectionAgent)
        _install_audit_stub(mp)

        from events import QueueEmitter
        from pipeline.run import run_generation

        workspace = tmp_path_factory.mktemp("review_run") / "ab12cd34ef56"
        input_dir = workspace / "input"
        input_dir.mkdir(parents=True)
        for src in Path(INPUT_DIR).iterdir():
            if src.is_file():
                shutil.copy2(src, input_dir / src.name)

        emitter = QueueEmitter()
        run_generation(
            start_date="2023-01-01",
            end_date="2023-12-31",
            input_dir=input_dir,
            output_dir=workspace / "output",
            emitter=emitter,
        )
        emitter.close()
        (workspace / "events.json").write_text(
            json.dumps(emitter.events_since(0), indent=2, default=str),
            encoding="utf-8")
        return workspace
    finally:
        mp.undo()
