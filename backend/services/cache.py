"""Atomic local cache with process/thread single-flight and versioned identities."""
import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from backend.services.execution import checkpoint, pause
from backend.services.telemetry import current_trace

CACHE_DIR = Path('data/cache')
_locks = weakref.WeakValueDictionary()
_locks_guard = threading.Lock()


def normalize_ticker(ticker):
    ticker = ticker.strip().upper()
    if not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', ticker) or '..' in ticker:
        raise ValueError('Invalid ticker')
    return ticker


def safe_component(value):
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', str(value)) or '..' in str(value):
        raise ValueError('Invalid cache identifier')
    return str(value)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def versioned_key(namespace, dependencies):
    return f'{safe_component(namespace)}_{digest(dependencies)}.json'


def make_key(endpoint, ticker, asof=None):
    return versioned_key(endpoint.replace('/', '_').replace(' ', '_'),
                         {'ticker': normalize_ticker(ticker), 'asof': asof or date.today().isoformat()})


@contextmanager
def key_lock(key):
    safe_component(key)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
    while not lock.acquire(timeout=0.05):
        checkpoint()
    try:
        with (CACHE_DIR / f'{key}.lock').open('a') as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pause(0.05)
            try:
                checkpoint()
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        lock.release()


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        checkpoint()
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_cache(key, ttl_seconds=None):
    path = CACHE_DIR / safe_component(key)
    try:
        if ttl_seconds is not None and time.time() - path.stat().st_mtime >= ttl_seconds:
            return None
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def save_cache(key, obj):
    atomic_write(CACHE_DIR / safe_component(key), json.dumps(obj, default=str).encode())


def remember(namespace, dependencies, loader, ttl=None, refresh=False):
    key = versioned_key(namespace, dependencies)
    trace = current_trace.get()
    with key_lock(key):
        cached = load_cache(key, ttl)
        coalesced = bool(cached and refresh and trace and cached['fetched_at'] >= trace.started_wall)
        if cached is not None and (not refresh or coalesced):
            if trace:
                trace.event(namespace, cache='coalesced' if coalesced else 'hit')
            return {**cached, '_cache_status': 'coalesced' if coalesced else 'hit'}
        value = loader()
        entry = {'value': value, 'revision': digest(value), 'fetched_at': time.time()}
        save_cache(key, entry)
        if trace:
            trace.event(namespace, cache='refresh' if refresh else 'miss')
        return {**entry, '_cache_status': 'refresh' if refresh else 'miss'}


def clear_old_cache(days_to_keep=7):
    cutoff = time.time() - days_to_keep * 86400
    if CACHE_DIR.exists():
        for path in CACHE_DIR.glob('*.json'):
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
