"""Thread-local pooled HTTP sessions; central retries/timeouts/rate limits."""
import threading
from urllib.parse import urlsplit

import requests

from backend.services.config import settings
from backend.services.execution import retry_call
from backend.services.telemetry import current_trace

_local = threading.local()


def session():
    if not hasattr(_local, 'session'):
        _local.session = requests.Session()
        _local.session.mount('https://', requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0))
    return _local.session


def get(url, **kwargs):
    provider = urlsplit(url).hostname or 'http'
    if provider.endswith('sec.gov'):
        provider = 'sec.gov'

    def perform():
        trace = current_trace.get()
        if trace:
            trace.reserve_tool()
        timeout = min(settings.provider_timeout, trace.remaining()) if trace else settings.provider_timeout
        kwargs.pop('timeout', None)
        response = session().get(url, timeout=max(0.001, timeout), **kwargs)
        response.raise_for_status()
        return response
    return retry_call(provider, perform)
