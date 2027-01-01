"""SDK-independent MCP boundary. Six fixed services, bounded execution and opt-ins."""
import asyncio
import contextvars
import json
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone

from pydantic import ValidationError

from backend.schemas.evidence import FilingSearchRequest
from backend.schemas.mcp import ComparisonRequest, EquityRequest, MetricsRequest, ProfileRequest, RiskRequest, ToolResult
from backend.schemas.research import ResearchLimits, ResearchRequest
from backend.services.cache import digest, load_cache, remember, versioned_key
from backend.services.cached_research import cached_search
from backend.services.company_comparison import compare_companies, financial_metrics
from backend.services.config import settings
from backend.services.execution import admission, orchestrators
from backend.services.filing_history import search_history
from backend.services.providers import get_company_profile
from backend.services.report_workflow import get_report, stored_report
from backend.services.research_graph import run_research
from backend.services.telemetry import BudgetExceeded, Trace, current_trace, emit, timed

SCHEMAS = {'get_company_profile': ProfileRequest, 'get_financial_metrics': MetricsRequest,
           'search_filings': FilingSearchRequest, 'compare_companies': ComparisonRequest,
           'analyze_financial_risks': RiskRequest, 'generate_equity_report': EquityRequest}


@dataclass(frozen=True)
class MCPPolicy:
    enabled: bool = False
    allow_live: bool = False
    allow_generation: bool = False
    timeout_seconds: float = 180
    max_cost_usd: float = .05
    max_model_calls: int = 24
    session_cost_usd: float = .25
    requests_per_minute: int = 30
    max_output_bytes: int = 1_000_000

    def __post_init__(self):
        if self.allow_generation and not self.allow_live:
            raise ValueError('MCP generation requires explicit live access')
        if (not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 180
                or not math.isfinite(self.max_cost_usd) or not 0 < self.max_cost_usd <= .25
                or not math.isfinite(self.session_cost_usd) or not 0 < self.session_cost_usd <= .25
                or not 0 <= self.max_model_calls <= 24 or not 1 <= self.requests_per_minute <= 120
                or not 1024 <= self.max_output_bytes <= 2_000_000):
            raise ValueError('Invalid local MCP limits')

    @classmethod
    def from_env(cls):
        def boolean(name):
            value = os.getenv(name, 'false').lower()
            if value not in ('true', 'false'): raise ValueError('MCP flags must be true or false')
            return value == 'true'
        return cls(enabled=boolean('MCP_ENABLED'), allow_live=boolean('MCP_ALLOW_LIVE'),
            allow_generation=boolean('MCP_ALLOW_GENERATION'), timeout_seconds=float(os.getenv('MCP_TIMEOUT_SECONDS', '180')),
            max_cost_usd=float(os.getenv('MCP_MAX_COST_USD', '.05')), max_model_calls=int(os.getenv('MCP_MAX_MODEL_CALLS', '24')),
            session_cost_usd=float(os.getenv('MCP_SESSION_COST_USD', '.25')),
            requests_per_minute=int(os.getenv('MCP_REQUESTS_PER_MINUTE', '30')),
            max_output_bytes=int(os.getenv('MCP_MAX_OUTPUT_BYTES', '1000000')))


class MCPGateway:
    def __init__(self, policy=None):
        self.policy = policy or MCPPolicy.from_env()
        self.lock = threading.Lock()
        self.window, self.calls = time.monotonic(), 0
        self.session_spend, self.session_reserved = 0., 0.

    def result(self, trace, tool, status, **fields):
        return ToolResult(request_id=trace.request_id, tool=tool, status=status, telemetry=trace.snapshot(), **fields)

    async def invoke(self, tool, arguments):
        trace = Trace()
        trace.limits.update(timeout_seconds=min(settings.deadline, self.policy.timeout_seconds),
            max_model_calls=min(settings.max_calls, self.policy.max_model_calls) if self.policy.allow_live else 0,
            max_cost_usd=min(settings.max_cost, self.policy.max_cost_usd))
        if tool not in SCHEMAS:
            return self.result(trace, 'unknown', 'error', error_type='ToolNotAllowed', message='Unknown tool.')
        if not self.policy.enabled:
            return self.result(trace, tool, 'disabled', message='Local MCP tools are disabled.')
        try:
            request = SCHEMAS[tool].model_validate(arguments)
        except (ValidationError, ValueError, TypeError):
            return self.result(trace, tool, 'error', error_type='InvalidArguments', message='Invalid tool fields or scope.')
        with self.lock:
            now = time.monotonic()
            if now - self.window >= 60: self.window, self.calls = now, 0
            if self.calls >= self.policy.requests_per_minute:
                return self.result(trace, tool, 'busy', error_type='RateLimited', message='Local MCP request limit reached; retry later.')
            self.calls += 1
        if not admission.acquire(blocking=False):
            return self.result(trace, tool, 'busy', error_type='CapacityReached', message='Research capacity reached; retry later.')
        reservation = min(self.policy.max_cost_usd, self.policy.session_cost_usd) if self.policy.allow_live else 0.
        with self.lock:
            if self.session_spend + self.session_reserved + reservation > self.policy.session_cost_usd + 1e-12:
                admission.release()
                return self.result(trace, tool, 'abstained', error_type='SessionBudgetExceeded', message='Local MCP session spend limit reached.')
            self.session_reserved += reservation
        trace.limits['max_cost_usd'] = min(trace.limits['max_cost_usd'], reservation) if reservation else trace.limits['max_cost_usd']
        token = current_trace.set(trace)
        try:
            try:
                future = orchestrators.submit(contextvars.copy_context().run, self.execute, tool, request, trace, reservation)
            except Exception:
                admission.release()
                with self.lock: self.session_reserved -= reservation
                raise
            def completed(done):
                admission.release()
                if done.cancelled():
                    with self.lock: self.session_reserved = max(0., self.session_reserved - reservation)
            future.add_done_callback(completed)
            result = asyncio.wrap_future(future)
            result.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            while not result.done():
                if trace.remaining() <= 0:
                    trace.cancelled.set(); future.cancel()
                    return self.result(trace, tool, 'abstained', error_type='BudgetExceeded', message='Tool deadline exceeded; incomplete output was omitted.')
                await asyncio.wait({result}, timeout=min(.05, trace.remaining()))
            return await result
        except asyncio.CancelledError:
            trace.cancelled.set()
            if 'future' in locals(): future.cancel()
            raise
        except Exception as exc:
            trace.event('mcp', error_type=type(exc).__name__)
            return self.result(trace, tool, 'error', error_type=type(exc).__name__, message='Tool unavailable; check local configuration or source coverage.')
        finally:
            current_trace.reset(token)

    def execute(self, tool, request, trace, reservation=0):
        try:
            with timed('mcp_' + tool):
                data = self.dispatch(tool, request, trace)
                trace.check()
                oversized = len(json.dumps(data, default=str, ensure_ascii=False).encode()) > self.policy.max_output_bytes
            if oversized:
                return self.result(trace, tool, 'abstained', error_type='OutputLimitExceeded', message='Result exceeded the output limit; narrow the request.')
            return self.result(trace, tool, data.get('status', 'complete'), data=data)
        except BudgetExceeded:
            return self.result(trace, tool, 'abstained', error_type='BudgetExceeded', message='Tool stopped by deadline, cancellation or model budget.')
        except PermissionError:
            return self.result(trace, tool, 'disabled', error_type='GenerationDisabled', message='Model generation requires both server opt-ins and an explicit generate request.')
        except Exception as exc:
            trace.event('mcp', error_type=type(exc).__name__)
            return self.result(trace, tool, 'error', error_type=type(exc).__name__, message='Tool unavailable; no complete result was established.')
        finally:
            with self.lock:
                self.session_reserved = max(0., self.session_reserved - reservation)
                self.session_spend += trace.reserved_cost
            emit(trace)

    def dispatch(self, tool, request, trace):
        if tool == 'get_company_profile': return self.profile(request)
        if tool == 'get_financial_metrics': return financial_metrics(request, trace, allow_live=self.policy.allow_live)
        if tool == 'search_filings': return (search_history if self.policy.allow_live else cached_search)(request)
        if tool == 'compare_companies': return compare_companies(request, trace, allow_live=self.policy.allow_live)
        if tool == 'analyze_financial_risks':
            if not request.generate:
                result = (search_history if self.policy.allow_live else cached_search)(FilingSearchRequest(
                    ticker=request.ticker, as_of=request.as_of, period_end=request.period_end,
                    question=request.question, history_limit=2))
                return {**result, 'analysis': None, 'analysis_status': 'not_generated',
                        'message': 'Source evidence only. It does not establish a complete risk assessment.'}
            self.require_generation()
            if not settings.research_enabled:
                raise PermissionError('Research is disabled')
            scope = ResearchRequest(ticker=request.ticker, question='Financial risks and liquidity uncertainties: ' + request.question,
                as_of=request.as_of, period_end=request.period_end,
                limits=ResearchLimits(max_cost_usd=self.policy.max_cost_usd, timeout_seconds=self.policy.timeout_seconds))
            # run_research reuses this trace; its limits must only become stricter.
            response = run_research(scope)
            return response.model_dump(mode='json')
        if tool == 'generate_equity_report':
            if request.report_id:
                return stored_report(request.report_id, request.ticker)
            if not request.generate:
                return {'status': 'unknown', 'message': 'Provide a stored report_id, or explicitly request generation with server opt-ins enabled.'}
            self.require_generation()
            return get_report(request.ticker)
        raise ValueError('Tool not allowed')

    def require_generation(self):
        if not self.policy.allow_live or not self.policy.allow_generation:
            raise PermissionError('Model generation is disabled')

    def profile(self, request):
        if request.as_of != date.today():
            return {'ticker': request.ticker, 'as_of': str(request.as_of), 'status': 'unknown', 'profile': None,
                    'message': 'Current profiles cannot be backdated.'}
        dependencies = {'ticker': request.ticker}
        entry = (remember('profile_v2', dependencies, lambda: get_company_profile(request.ticker), ttl=settings.profile_ttl)
                 if self.policy.allow_live else load_cache(versioned_key('profile_v2', dependencies), settings.profile_ttl))
        if entry is None:
            return {'ticker': request.ticker, 'as_of': str(request.as_of), 'status': 'unknown', 'profile': None,
                    'message': 'No fresh cached profile is available; live source access is disabled.'}
        if digest(entry['value']) != entry['revision']:
            raise ValueError('Invalid profile cache revision')
        fetched_at = entry['fetched_at']
        if not math.isfinite(fetched_at) or fetched_at > time.time() or time.time() - fetched_at >= settings.profile_ttl:
            return {'ticker': request.ticker, 'status': 'unknown', 'profile': None,
                    'message': 'Profile snapshot is stale or has an invalid availability time.'}
        fetched = datetime.fromtimestamp(entry['fetched_at'], timezone.utc).date()
        if fetched > request.as_of:
            return {'ticker': request.ticker, 'status': 'unknown', 'profile': None, 'message': 'Profile snapshot is outside the requested day.'}
        profile = {key: entry['value'].get(key) for key in ('name', 'sector', 'industry', 'country', 'description')}
        return {'ticker': request.ticker, 'as_of': str(request.as_of), 'status': 'complete', 'profile': profile,
                'source_url': f'https://financialmodelingprep.com/stable/profile?symbol={request.ticker}',
                'fetched_at': entry['fetched_at'], 'available_date': str(fetched), 'revision': entry['revision'],
                'evidence_id': 'profile_' + digest({'ticker': request.ticker, 'revision': entry['revision'], 'fetched_at': entry['fetched_at']})}
