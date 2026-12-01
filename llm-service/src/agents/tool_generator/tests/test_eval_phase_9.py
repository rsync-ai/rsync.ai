"""
Phase 9 — Regression eval gate for the protocol detector + telemetry.

Loads the curated `eval_dataset.jsonl` and replays each case through
`detect_protocol`. Asserts:
  - `detected_protocol == expected_protocol`
  - `confidence >= min_confidence`

Pass-rate threshold: 95%. Drops below on prompt or detector regression
→ CI fails. Individual case failures are reported with full evidence
chain for debugging.

Telemetry tests verify that:
  - discovery_span never raises when OTEL is unavailable
  - record_contract_state writes the per-dimension attributes we expect

VERSION: 1.0.0
"""

from __future__ import annotations

import json
import os
import sys
from typing import List

import pytest

_TOOLGEN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _TOOLGEN not in sys.path:
    sys.path.insert(0, _TOOLGEN)

from utils.protocol_detector import (
    Evidence,
    ProtocolGuess,
    detect_protocol,
)
from utils.discovery_telemetry import (
    discovery_span,
    record_contract_state,
)
from schemas.contract import (
    Dimension,
    Fact,
    FactSource,
    empty_contract,
)


_DATASET_PATH = os.path.join(os.path.dirname(__file__), "eval", "eval_dataset.jsonl")
PASS_RATE_THRESHOLD = 0.95


# =============================================================================
# Eval runner
# =============================================================================


def _load_cases():
    cases = []
    with open(_DATASET_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cases.append(json.loads(line))
    return cases


def _run_case(case) -> tuple[bool, str, ProtocolGuess]:
    """Returns (passed, reason, guess)."""
    kind = case["kind"]
    expected = case["expected_protocol"]
    min_conf = float(case.get("min_confidence", 0.0))

    if kind == "url_only":
        guess = detect_protocol(url=case["url"], html=None)
    elif kind == "html_only":
        guess = detect_protocol(url=None, html=case["html"])
    elif kind == "url_and_html":
        guess = detect_protocol(url=case["url"], html=case["html"])
    elif kind == "live_evidence":
        evidence = [Evidence(
            signal="introspection_probe",
            protocol=case["evidence_protocol"],
            weight=float(case["evidence_weight"]),
        )]
        guess = detect_protocol(url=None, html=None, extra_evidence=evidence)
    else:
        return False, f"unknown kind: {kind}", ProtocolGuess(protocol="unknown", confidence=0.0)

    if guess.protocol != expected:
        return False, f"protocol mismatch: got '{guess.protocol}', expected '{expected}'", guess
    if guess.confidence < min_conf:
        return False, f"confidence {guess.confidence:.3f} < min {min_conf:.3f}", guess
    return True, "ok", guess


class TestEvalGate:
    def test_dataset_loads(self):
        cases = _load_cases()
        # Phase 5 follow-up (#9): expanded from 20 → 80 with tier-2 vendor
        # URLs (Notion/Airtable/Asana/HubSpot/Intercom/Zendesk/Slack/Trello/
        # Pipedrive/Twilio/SendGrid/Mailchimp/Salesforce/Atlassian/Monday/
        # Contentful/Fauna/Dgraph/Supabase), more OpenAPI patterns,
        # negative cases (login/marketing/blog/status/terms), edge cases
        # (jsonrpc/grpc/soap), and additional SDL/HTML signals.
        assert len(cases) >= 80, "eval dataset must have ≥80 cases"

    def test_pass_rate_meets_threshold(self):
        cases = _load_cases()
        results: List[tuple[str, bool, str, ProtocolGuess]] = []
        for c in cases:
            passed, reason, guess = _run_case(c)
            results.append((c["id"], passed, reason, guess))

        passed_count = sum(1 for _, p, _, _ in results if p)
        rate = passed_count / len(results)

        if rate < PASS_RATE_THRESHOLD:
            failures = [
                f"  ❌ {cid}: {reason} (got conf={g.confidence:.3f})"
                for cid, p, reason, g in results if not p
            ]
            pytest.fail(
                f"Pass rate {rate*100:.1f}% < threshold {PASS_RATE_THRESHOLD*100:.1f}%\n"
                f"Failures ({len(failures)}/{len(results)}):\n"
                + "\n".join(failures)
            )

    @pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["id"])
    def test_individual_case(self, case):
        passed, reason, guess = _run_case(case)
        if not passed:
            pytest.fail(
                f"{case['id']}: {reason}; "
                f"got protocol={guess.protocol}, confidence={guess.confidence:.3f}, "
                f"evidence={[e.signal for e in guess.evidence]}"
            )


# =============================================================================
# Telemetry tests
# =============================================================================


class TestTelemetry:
    def test_discovery_span_no_otel_doesnt_raise(self):
        """In environments without OpenTelemetry we expect a graceful fallback."""
        with discovery_span("start", api_name="test", foo="bar") as span:
            # span may be None when OTEL is not installed
            assert span is None or hasattr(span, "set_attribute")

    def test_discovery_span_handles_exotic_attr_types(self):
        # None / nested dicts / sets — must not crash
        with discovery_span(
            "start",
            empty=None,
            list_val=[1, 2, "three"],
            nested={"a": 1},
        ):
            pass

    def test_record_contract_state_with_none_span(self):
        # No-op when span is None — exercises the fallback path
        c = empty_contract("s", "shopify")
        record_contract_state(None, c)  # must not raise

    def test_otel_attributes_recorded(self):
        """When OTEL is installed, verify per-dimension attributes + elapsed_ms.

        Combined into one test because OTEL refuses to override the global
        TracerProvider — so we set it once and exercise both code paths.
        """
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
                InMemorySpanExporter,
            )
        except Exception:
            pytest.skip("opentelemetry-sdk not installed in this env")

        # Set provider once; OTEL refuses to override
        exporter = InMemorySpanExporter()
        try:
            provider = TracerProvider()
            provider.add_span_processor(SimpleSpanProcessor(exporter))
            trace.set_tracer_provider(provider)
        except Exception:
            # Provider already set from a previous test — reuse but inject our exporter
            existing = trace.get_tracer_provider()
            if hasattr(existing, "add_span_processor"):
                existing.add_span_processor(SimpleSpanProcessor(exporter))
            else:
                pytest.skip("could not attach exporter to existing provider")

        # 1. Per-dimension attributes via record_contract_state
        c = empty_contract("s1", "shopify")
        c.set_fact(Fact(
            dimension=Dimension.PROTOCOL, value="graphql",
            confidence=0.95, source=FactSource.VENDOR_YAML,
        ))
        c.set_fact(Fact(
            dimension=Dimension.BASE_URL, value="https://api.example.com/graphql",
            confidence=1.0, source=FactSource.VENDOR_YAML,
        ))

        with discovery_span("start", api_name="shopify") as span:
            if span is None:
                pytest.skip("tracer returned None — OTEL not effectively configured")
            record_contract_state(span, c)

        # 2. elapsed_ms on a separate span
        with discovery_span("confirm", session_id="s2"):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) >= 2

        # Find the start-span by name + check per-dimension attrs
        start_span = next((s for s in spans if s.name == "discovery.start"), None)
        assert start_span is not None, "discovery.start span not exported"
        attrs = dict(start_span.attributes)
        assert attrs.get("contract.api_name") == "shopify"
        assert attrs.get("contract.session_id") == "s1"
        assert attrs.get("fact.protocol.source") == "vendor_yaml"
        assert attrs.get("fact.protocol.confidence") == 0.95
        assert attrs.get("fact.protocol.is_present") is True
        assert attrs.get("fact.base_url.is_present") is True
        assert "elapsed_ms" in attrs

        # Confirm span carries elapsed_ms too
        confirm_span = next((s for s in spans if s.name == "discovery.confirm"), None)
        assert confirm_span is not None
        assert "elapsed_ms" in dict(confirm_span.attributes)
