from functools import lru_cache
import os
import time

import openai

from backend.services.config import settings
from backend.services.execution import retry_call
from backend.services.telemetry import Trace, current_trace, timed


class LLMError(Exception):
    pass


@lru_cache(maxsize=1)
def shared_client():
    if not os.getenv('OPENAI_API_KEY'):
        raise LLMError('OPENAI_API_KEY not set')
    return openai.OpenAI(api_key=os.environ['OPENAI_API_KEY'],
                         timeout=settings.provider_timeout, max_retries=0)


class LLMClient:
    def __init__(self, model=None):
        self.client = shared_client()
        self.model = model or settings.model

    def summarize(self, system, user):
        trace = current_trace.get() or Trace()

        def call():
            reservation = trace.reserve(self.model, len((system + user).encode()) + 64,
                                        settings.max_output_tokens)
            with timed('llm'):
                started = time.monotonic()
                try:
                    response = self.client.chat.completions.create(
                        model=self.model,
                        messages=[{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                        temperature=0.2, max_tokens=settings.max_output_tokens,
                        timeout=min(settings.provider_timeout, trace.remaining()))
                except Exception:
                    trace.usage(self.model, None, reservation, elapsed_ms=round((time.monotonic() - started) * 1000, 3))
                    raise
                trace.usage(self.model, response.usage, reservation, elapsed_ms=round((time.monotonic() - started) * 1000, 3))
                if getattr(response.choices[0], 'finish_reason', None) == 'length':
                    raise LLMError('Model output exceeded configured limit')
                text = response.choices[0].message.content
                if not text:
                    raise LLMError('Empty model response')
                return text.strip()
        return retry_call('openai', call)
