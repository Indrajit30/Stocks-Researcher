from functools import lru_cache
import os
import time
import hashlib
import json

import openai

from backend.services.config import settings
from backend.services.execution import retry_call
from backend.services.telemetry import Trace, current_trace, timed


class LLMError(Exception):
    pass


class StructuredOutputError(LLMError):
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
        from backend.services.model_router import capabilities
        profile = capabilities()['models'].get(self.model)
        if not profile:
            raise LLMError('Configure model capabilities before generation')
        options = {profile['token_parameter']: settings.max_output_tokens}
        if profile.get('temperature') is not None:
            options['temperature'] = profile['temperature']
        if profile.get('reasoning_effort'):
            options['reasoning_effort'] = profile['reasoning_effort']

        def call():
            reservation = trace.reserve(self.model, len((system + user).encode()) + 64,
                                        settings.max_output_tokens)
            with timed('llm'):
                started = time.monotonic()
                try:
                    response = self.client.chat.completions.create(
                        model=self.model,
                        messages=[{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                        **options,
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

    def structured(self, system, user, schema, *, profile, cache_key=None, max_output_tokens=3072):
        """Strict provider JSON schema plus bounded local validation/one repair."""
        wire_schema = strict_schema(schema.model_json_schema())
        response_format = {'type': 'json_schema', 'json_schema': {'name': schema.__name__, 'strict': True, 'schema': wire_schema}}
        trace = current_trace.get() or Trace()
        output_cap = min(max_output_tokens, settings.max_output_tokens)
        cache_digest = hashlib.sha256((system + json.dumps(wire_schema, sort_keys=True)).encode()).hexdigest()[:32]
        for repair in range(2):
            prompt = user if not repair else user + '\nReturn a valid object matching the schema; do not add facts or fields.'
            def call():
                reservation = trace.reserve(self.model, len((system + prompt + json.dumps(response_format)).encode()) + 128, output_cap)
                with timed('structured_llm'):
                    start = time.monotonic()
                    kwargs = {'model': self.model, 'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}],
                              'response_format': response_format, profile['token_parameter']: output_cap,
                              'prompt_cache_key': cache_key or 'research-v1-' + cache_digest,
                              'timeout': min(settings.provider_timeout, trace.remaining())}
                    if profile.get('temperature') is not None:
                        kwargs['temperature'] = profile['temperature']
                    if profile.get('reasoning_effort'):
                        kwargs['reasoning_effort'] = profile['reasoning_effort']
                    try:
                        response = self.client.chat.completions.create(**kwargs)
                    except Exception:
                        trace.usage(self.model, None, reservation, elapsed_ms=round((time.monotonic() - start) * 1000, 3))
                        raise
                    trace.usage(self.model, response.usage, reservation, elapsed_ms=round((time.monotonic() - start) * 1000, 3))
                    message = response.choices[0].message
                    if getattr(message, 'refusal', None):
                        raise LLMError('Structured request refused')
                    if getattr(response.choices[0], 'finish_reason', 'stop') != 'stop':
                        raise StructuredOutputError('Incomplete structured response')
                    return message.content
            try:
                raw = retry_call('openai', call)
                return schema.model_validate_json(raw)
            except (ValueError, StructuredOutputError) as exc:
                if repair:
                    raise StructuredOutputError('Structured output did not pass validation') from None
                trace.event('structured_schema', retry=1, error_type=type(exc).__name__)


def strict_schema(value):
    if isinstance(value, list):
        return [strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: strict_schema(item) for key, item in value.items() if key not in ('default', 'discriminator')}
    if 'oneOf' in result:
        result['anyOf'] = result.pop('oneOf')
    if 'const' in result:
        result['enum'] = [result.pop('const')]
    if result.get('type') == 'object':
        result['additionalProperties'] = False
        result['required'] = list(result.get('properties', {}))
    return result
