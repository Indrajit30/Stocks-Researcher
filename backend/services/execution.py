"""Bounded sync workers, cooperative cancellation and transient-only retries."""
import contextvars
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from backend.services.config import settings
from backend.services.telemetry import BudgetExceeded, current_trace, timed

workers = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix='research')
orchestrators = ThreadPoolExecutor(max_workers=settings.max_reports, thread_name_prefix='report')
admission = threading.BoundedSemaphore(settings.max_reports)
_rate_lock = threading.Lock()
_next_request = {}
_provider_slots = threading.BoundedSemaphore(settings.workers)


def checkpoint():
    trace = current_trace.get()
    if trace:
        trace.check()


def pause(seconds):
    trace = current_trace.get()
    if trace:
        if trace.cancelled.wait(min(seconds, trace.remaining())):
            trace.check()
        trace.check()
    else:
        time.sleep(seconds)


def rate_limit(provider):
    with _rate_lock:
        now = time.monotonic()
        slot = max(now, _next_request.get(provider, now))
        # Default SEC <= 6.67/sec per process; other providers configurable globally.
        interval = settings.min_interval
        _next_request[provider] = slot + interval
    if slot > now:
        pause(slot - now)
    checkpoint()


def retry_call(provider, fn):
    for attempt in range(settings.retries + 1):
        checkpoint()
        rate_limit(provider)
        try:
            while not _provider_slots.acquire(timeout=0.05):
                checkpoint()
            try:
                checkpoint()
                return fn()
            finally:
                _provider_slots.release()
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            response = getattr(exc, 'response', None)
            if status is None and response is not None:
                status = response.status_code
            transient = status in (408, 429, 500, 502, 503, 504) or type(exc).__name__ in (
                'Timeout', 'ReadTimeout', 'ConnectTimeout', 'ConnectionError', 'APITimeoutError', 'APIConnectionError')
            if not transient or attempt == settings.retries:
                raise
            trace = current_trace.get()
            if trace:
                trace.event(provider, retry=attempt + 1, error_type=type(exc).__name__)
            headers = getattr(response, 'headers', {}) or {}
            try:
                delay = min(10.0, float(headers.get('Retry-After', 0)))
            except (TypeError, ValueError):
                delay = 0
            pause(max(delay, 0.25 * 2 ** attempt + random.uniform(0, 0.1)))


def parallel(branches):
    """Return (values, safe errors). No executor context that waits after a deadline."""
    trace = current_trace.get()
    futures = {}
    for name, fn in branches.items():
        def run(fn=fn, name=name):
            with timed(name):
                result = fn()
                from backend.services.progress import provisional_section
                provisional_section(name, result)
                return result
        futures[workers.submit(contextvars.copy_context().run, run)] = name
    values, errors = {}, []
    pending = set(futures)
    while pending:
        try:
            checkpoint()
        except BudgetExceeded:
            for future in pending:
                future.cancel()
                errors.append({'step': futures[future], 'error_type': 'BudgetExceeded',
                               'message': 'Stage stopped by request deadline or cancellation.'})
            break
        done, pending = wait(pending, timeout=min(0.05, trace.remaining()) if trace else 0.05)
        for future in done:
            name = futures[future]
            try:
                values[name] = future.result()
            except Exception as exc:
                error = {'step': name, 'error_type': type(exc).__name__,
                         'message': 'Stage unavailable; retry later or check server configuration.'}
                # Provider URLs can contain API keys. Keep only safe metadata.
                response = getattr(exc, 'response', None)
                status = getattr(response, 'status_code', None)
                if isinstance(status, int) and 400 <= status <= 599:
                    error['http_status'] = status
                errors.append(error)
    return values, errors
