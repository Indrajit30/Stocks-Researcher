"""Public progress only. Callbacks inherit worker context; no model reasoning."""
from contextvars import ContextVar

progress_sink = ContextVar('progress_sink', default=None)


def progress(stage, status, *, kind='stage', **fields):
    sink = progress_sink.get()
    if sink:
        sink({'type': kind, 'stage': stage, 'status': status, **fields})


def provisional_section(stage, value):
    if stage.startswith('rag_') and isinstance(value, dict):
        progress(stage, 'completed', kind='section', verification='provisional',
                 text=str(value.get('answer', ''))[:3000])
