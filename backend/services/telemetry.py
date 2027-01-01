"""Request-scoped metadata only: never log prompts, source bodies or keys."""
import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

from backend.services.config import pricing_table, settings

current_trace = contextvars.ContextVar('report_trace', default=None)
active_stage = contextvars.ContextVar('report_stage', default='request')
logger = logging.getLogger('stocks.telemetry')


def effective_rates(rates, input_tokens):
    rates = dict(rates)
    if input_tokens > rates.get('long_context_threshold', float('inf')):
        for key in ('input', 'cached_input', 'cache_write'):
            if key in rates:
                rates[key] *= 2
        rates['output'] *= 1.5
    return rates


class BudgetExceeded(Exception):
    pass


class RequestCancelled(BudgetExceeded):
    pass


@dataclass
class Trace:
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.monotonic)
    started_wall: float = field(default_factory=time.time)
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: threading.RLock = field(default_factory=threading.RLock)
    timings: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    calls: list = field(default_factory=list)
    reserved_calls: int = 0
    reserved_tokens: int = 0
    reserved_cost: float = 0.0
    tool_calls: int = 0
    prices: dict = field(default_factory=pricing_table)
    limits: dict = field(default_factory=dict)

    def remaining(self):
        return max(0.0, min(settings.deadline, self.limits.get('timeout_seconds', settings.deadline)) - (time.monotonic() - self.started))

    def check(self):
        if self.cancelled.is_set():
            raise RequestCancelled('Request cancelled')
        if self.remaining() <= 0:
            raise BudgetExceeded('Request deadline exceeded')

    def event(self, stage, **fields):
        with self.lock:
            self.events.append({'stage': stage, **fields})

    def reserve(self, model, input_bound, output_bound):
        self.check()
        rates = self.prices['models'].get(model)
        if rates is None:
            raise BudgetExceeded('Configure model pricing before paid calls')
        rates = effective_rates(rates, input_bound)
        cost = (input_bound * max(rates['input'], rates.get('cache_write', 0)) + output_bound * rates['output']) / 1_000_000
        with self.lock:
            if (self.reserved_calls + 1 > min(settings.max_calls, self.limits.get('max_model_calls', settings.max_calls)) or
                    self.reserved_tokens + input_bound + output_bound > min(settings.max_tokens, self.limits.get('max_tokens', settings.max_tokens)) or
                    self.reserved_cost + cost > min(settings.max_cost, self.limits.get('max_cost_usd', settings.max_cost))):
                raise BudgetExceeded('Model-call, token or cost budget exceeded')
            self.reserved_calls += 1
            self.reserved_tokens += input_bound + output_bound
            self.reserved_cost += cost
        from backend.services.usage_ledger import persist
        persist(self)
        return input_bound + output_bound, cost

    def reserve_tool(self):
        self.check()
        with self.lock:
            if self.tool_calls >= settings.max_tool_calls:
                raise BudgetExceeded('Tool-call budget exceeded')
            self.tool_calls += 1

    def usage(self, model, usage, reservation, output=0, elapsed_ms=None):
        inp = getattr(usage, 'prompt_tokens', None)
        out = getattr(usage, 'completion_tokens', output)
        details = getattr(usage, 'prompt_tokens_details', None)
        cached = getattr(details, 'cached_tokens', 0) or 0
        rates = self.prices['models'].get(model)
        written = getattr(details, 'cache_write_tokens', None)
        cost_basis = 'token_rates'
        cost = None
        if inp is not None and rates is not None:
            rates = effective_rates(rates, inp)
            uncached = max(0, inp - cached)
            if 'cache_write' in rates and written is None:
                # Chat usage may omit writes: retain an explicit conservative estimate.
                input_cost = uncached * max(rates['input'], rates['cache_write'])
                cost_basis = 'cache_write_upper_bound'
            else:
                writes = min(uncached, written or 0)
                input_cost = (uncached - writes) * rates['input'] + writes * rates.get('cache_write', rates['input'])
            cost = (input_cost + cached * rates['cached_input'] + out * rates['output']) / 1_000_000
        with self.lock:
            # Failed/unknown usage remains reserved conservatively, never recorded as free.
            if inp is not None:
                self.reserved_tokens += inp + out - reservation[0]
                self.reserved_cost += cost - reservation[1]
            self.calls.append({'model': model, 'input_tokens': inp, 'cached_input_tokens': cached,
                               'output_tokens': out, 'usage_status': 'provider' if inp is not None else 'missing',
                               'estimated_cost_usd': cost, 'stage': active_stage.get(), 'elapsed_ms': elapsed_ms,
                               'cache_write_tokens': written, 'cost_basis': cost_basis})
        from backend.services.usage_ledger import persist
        persist(self)

    def snapshot(self):
        with self.lock:
            return {'request_id': self.request_id, 'pricing_version': self.prices['version'],
                    'elapsed_ms': round((time.monotonic() - self.started) * 1000, 3),
                    'calls': list(self.calls), 'events': list(self.events),
                    'estimated_cost_usd': round(sum(c['estimated_cost_usd'] or 0 for c in self.calls), 8),
                    'usage_complete': len(self.calls) == self.reserved_calls and all(c['usage_status'] == 'provider' for c in self.calls),
                    'reserved_cost_usd': round(self.reserved_cost, 8), 'tool_calls': self.tool_calls,
                    'limits': dict(self.limits), 'stage_ms': dict(self.timings)}


@contextmanager
def timed(stage):
    from backend.services.progress import progress
    trace = current_trace.get()
    start = time.monotonic()
    stage_token = active_stage.set(stage) if stage not in ('llm', 'embedding', 'retrieval') else None
    try:
        if trace:
            trace.check()
        progress(stage, 'running')
        yield
        progress(stage, 'completed')
    except Exception as exc:
        if trace:
            trace.event(stage, error_type=type(exc).__name__)
        progress(stage, 'failed', kind='error', error_type=type(exc).__name__)
        raise
    finally:
        if trace:
            with trace.lock:
                trace.timings[stage] = trace.timings.get(stage, 0) + round((time.monotonic() - start) * 1000, 3)
        if stage_token is not None:
            active_stage.reset(stage_token)


def emit(trace):
    from backend.services.usage_ledger import persist
    persist(trace)
    if os.getenv('TELEMETRY_LOG', 'true').lower() == 'true':
        logger.info(json.dumps(trace.snapshot(), separators=(',', ':')))
    from backend.services.telemetry_export import export_trace
    try:
        export_trace(trace)
    except Exception:
        logger.warning('Optional trace export unavailable; request result is unchanged.')
