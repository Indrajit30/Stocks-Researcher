#!/usr/bin/env python3
"""Optional real-SDK smoke test: in-memory metadata export, never a collector."""
import json
import sys
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    except ImportError:
        raise SystemExit('Install requirements-observability.txt alongside requirements.lock first.') from None
    from backend.services.telemetry import Trace
    from backend.services.telemetry_export import export_trace
    provider = TracerProvider()
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    try:
        trace = Trace()
        trace.timings['collect'] = 1.2
        trace.event('source', cache='hit', document='DO-NOT-EXPORT-DOCUMENT', api_key='DO-NOT-EXPORT-SECRET')
        with patch('backend.services.telemetry_export.exporter', return_value=provider.get_tracer('offline-smoke')):
            export_trace(trace)
        spans = memory.get_finished_spans()
        assert len(spans) == 1 and spans[0].attributes['request.id'] == trace.request_id
        assert 'DO-NOT-EXPORT' not in str(spans[0].events)
        print(json.dumps({'sdk': version('opentelemetry-sdk'), 'metadata_redaction': 'passed', 'collector_calls': 0}))
    finally:
        provider.shutdown()


if __name__ == '__main__': main()
