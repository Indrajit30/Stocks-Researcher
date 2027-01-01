"""Separate logical research limits from network/model attempt accounting."""
import threading

from backend.services.config import settings
from backend.services.telemetry import BudgetExceeded


class ResearchBudget:
    def __init__(self, request, trace):
        deep = request.mode == 'deep'
        defaults = {'timeout_seconds': 180 if deep else 90, 'max_model_calls': 10 if deep else 6,
                    'max_tokens': 500000 if deep else 250000, 'max_cost_usd': 0.25 if deep else 0.10,
                    'max_tool_calls': 12 if deep else 8, 'max_corrections': 2 if deep else 1}
        overrides = request.limits.model_dump(exclude_none=True)
        self.limits = {key: min(value, overrides.get(key, value), trace.limits.get(key, value))
                       for key, value in defaults.items()}
        trace.limits.update(self.limits)
        self.trace = trace
        self.lock = threading.Lock()
        self.tools = 0
        self.corrections = 0
        self.fanout = settings.research_fanout

    def tool(self):
        self.trace.check()
        with self.lock:
            if self.tools >= self.limits['max_tool_calls']:
                raise BudgetExceeded('Logical tool-call budget exceeded')
            self.tools += 1

    def correction(self):
        self.trace.check()
        with self.lock:
            if self.corrections >= self.limits['max_corrections']:
                raise BudgetExceeded('Correction budget exceeded')
            self.corrections += 1
