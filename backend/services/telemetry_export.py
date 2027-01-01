"""Opt-in metadata-only OpenTelemetry export. Never auto-instruments HTTP/LLMs."""
import os
from functools import lru_cache
from urllib.parse import urlparse


@lru_cache(maxsize=1)
def exporter():
    if os.getenv('OTEL_ENABLED', 'false').lower() != 'true':
        return None
    endpoint = os.getenv('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT', '')
    parsed = urlparse(endpoint)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query:
        raise ValueError('Set an explicit OTLP traces endpoint without credentials/query parameters')
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    provider = TracerProvider(resource=Resource.create({'service.name': 'stocks-researcher'}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=3),
                                                 max_queue_size=256, max_export_batch_size=32))
    return provider.get_tracer('stocks.metadata')


def export_trace(trace):
    tracer = exporter()
    if tracer is None:
        return
    data = trace.snapshot()
    span = tracer.start_span('stocks.request', start_time=int(trace.started_wall * 1_000_000_000),
        attributes={'request.id': trace.request_id, 'usage.complete': data['usage_complete'],
                    'model.attempts': len(data['calls']), 'cost.estimated_usd': data['estimated_cost_usd'],
                    'model.input_tokens': sum(call['input_tokens'] or 0 for call in data['calls']),
                    'model.output_tokens': sum(call['output_tokens'] or 0 for call in data['calls'])})
    for name, duration in data['stage_ms'].items():
        span.add_event('stage', {'stage.name': name, 'duration_ms': duration})
    for event in data['events']:
        # Explicit metadata allowlist, never an arbitrary event dictionary.
        fields = {key: event[key] for key in ('stage', 'cache', 'error_type', 'retry')
                  if key in event and isinstance(event[key], (str, int, float, bool))}
        span.add_event('outcome', fields)
    span.end()
