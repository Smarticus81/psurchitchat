"""Create a persistent sample run workspace with the LLM fully stubbed.

Produces a real run workspace under ``data/runs/<run_id>/`` (input copied
from ``data/input/``, artifacts in ``output/``) by executing the actual
pipeline with the same deterministic offline stubs the test suite uses.
Useful for developing the review layer without an LLM API key.

Usage (from psur-generator/):
    python scripts/make_sample_run.py [run_id]

``run_id`` defaults to ``ab12cd34ef56`` (a fixed, valid 12-hex id so the
review UI URL is stable across regenerations).
"""
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_RUN_ID = "ab12cd34ef56"


def _install_stubs() -> None:
    """Install the same offline LLM stubs as tests/conftest.py."""
    import llm_client
    from llm_client import _NormalisedResponse, _ContentBlock, _Usage

    def _fake_create_message(*, model, max_tokens, messages, system=None,
                             temperature=0.1):
        user_text = ""
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                user_text += content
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

    llm_client.create_message = _fake_create_message
    import parsers.pms_plan
    parsers.pms_plan.create_message = _fake_create_message
    import pipeline.discovery
    pipeline.discovery.create_message = _fake_create_message

    # Section agents: deterministic offline narratives (richer than the
    # test stub so the review pack has prose worth anchoring).
    import agents.orchestrator as orchestrator_mod

    class FakeSectionAgent:
        def __init__(self, section_key, global_context="",
                     uk_market_detected=False, class_i_no_nb=False):
            self.section_key = section_key

        def generate(self, statistics=None, device_context=None,
                     parsed_data=None):
            stats = statistics or {}
            total = stats.get("total_complaints", 0)
            units = stats.get("total_units_sold", 0)
            rate_pct = round(stats.get("overall_complaint_percentage", 0.0), 4)
            si = stats.get("serious_incident_count", 0)
            trend = (stats.get("trend_analysis") or {})
            name = (device_context or {}).get("device_name", "the device")
            return {"summary": (
                f"During the reporting period, {total} complaints were "
                f"received against {units:,} units distributed for {name}, "
                f"an overall complaint rate of {rate_pct} percent. "
                f"{si} events met the serious incident definition. "
                f"The monthly complaint-rate trend status was "
                f"{trend.get('status', 'STABLE')}. This narrative was "
                f"generated offline for review-layer development; the "
                f"figures above are the pipeline's deterministic statistics."
            )}

        def remediate(self, section_content=None, remediation_prompt=None,
                      statistics=None, device_context=None, parsed_data=None):
            return section_content or {}

    orchestrator_mod.SectionAgent = FakeSectionAgent

    # Audit loop: pass instantly without LLM calls.
    import psur_auditor

    class _FakeReport:
        compliance_score = 96
        gap = 0

    def _fake_run_json_audit(psur, uk_market_detected=False, use_llm=True,
                             verbose=False):
        return [], _FakeReport()

    psur_auditor.run_json_audit = _fake_run_json_audit


def main() -> None:
    run_id = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_RUN_ID
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        raise SystemExit(f"run_id must be 12 hex chars, got: {run_id!r}")

    _install_stubs()

    from config import INPUT_DIR
    from events import QueueEmitter
    from pipeline.run import run_generation

    workspace = ROOT / "data" / "runs" / run_id
    if workspace.exists():
        shutil.rmtree(workspace)
    input_dir = workspace / "input"
    output_dir = workspace / "output"
    input_dir.mkdir(parents=True)

    for src in Path(INPUT_DIR).iterdir():
        if src.is_file():
            shutil.copy2(src, input_dir / src.name)

    emitter = QueueEmitter()
    result = run_generation(
        start_date="2023-01-01",
        end_date="2023-12-31",
        input_dir=input_dir,
        output_dir=output_dir,
        emitter=emitter,
    )
    emitter.close()

    # Persist the event stream + a result manifest so the review layer can
    # rebuild run state without the in-memory registry.
    events = emitter.events_since(0)
    (workspace / "events.json").write_text(
        json.dumps(events, indent=2, default=str), encoding="utf-8")
    manifest = {
        "run_id": run_id,
        "device_name": result["device_name"],
        "report_type": result["report_type"],
        "is_valid": result["is_valid"],
        "error_count": len(result["errors"]),
        "artifacts": {k: str(v) for k, v in result["artifacts"].items()},
    }
    (workspace / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")

    print(f"\nSample run ready: {workspace}")
    print(f"  device: {result['device_name']}")
    print(f"  valid:  {result['is_valid']} ({len(result['errors'])} findings)")
    print(f"  events: {len(events)}")


if __name__ == "__main__":
    main()
