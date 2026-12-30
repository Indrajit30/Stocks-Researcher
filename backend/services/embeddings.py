from backend.services.config import settings
from backend.services.execution import retry_call
from backend.services.llm import shared_client
from backend.services.telemetry import Trace, current_trace, timed
import time


class EmbeddingError(Exception):
    pass


class EmbeddingsClient:
    def __init__(self, model=None):
        self.client = shared_client()
        self.model = model or settings.embedding_model

    def embed_texts(self, texts):
        if not texts:
            return []
        trace = current_trace.get() or Trace()

        def call():
            reservation = trace.reserve(self.model, sum(len(t.encode()) for t in texts) + 32, 0)
            with timed('embedding'):
                started = time.monotonic()
                try:
                    response = self.client.embeddings.create(
                        model=self.model, input=texts, dimensions=settings.embedding_dimensions,
                        timeout=min(settings.provider_timeout, trace.remaining()))
                except Exception:
                    trace.usage(self.model, None, reservation, elapsed_ms=round((time.monotonic() - started) * 1000, 3))
                    raise
                trace.usage(self.model, response.usage, reservation, elapsed_ms=round((time.monotonic() - started) * 1000, 3))
                data = sorted(response.data, key=lambda d: d.index)
                if len(data) != len(texts) or any(len(d.embedding) != settings.embedding_dimensions for d in data):
                    raise EmbeddingError('Invalid embedding batch/dimension')
                return [d.embedding for d in data]
        return retry_call('openai', call)
