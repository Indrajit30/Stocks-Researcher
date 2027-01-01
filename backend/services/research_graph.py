"""Explicit bounded state machine. Standard report orchestration never calls it."""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from backend.schemas.evidence import FilingCompareRequest, FilingSearchRequest
from backend.schemas.financial import FinancialRequest
from backend.schemas.research import (ClaimDraft, ClaimNumber, CompareArgs, CompareTask, DraftAnswer, FactTask, NewsArgs, NewsTask,
    ProfileArgs, ProfileTask, RatioArgs, RatioTask, ResearchPlan, ResearchRequest, ResearchResponse, SearchTask, SectionTask)
from backend.services.cache import digest, save_cache, versioned_key, load_cache
from backend.services.config import settings
from backend.services.execution import parallel
from backend.services.research_budget import ResearchBudget
from backend.services.research_models import ResearchModels
from backend.services.research_tools import ResearchTools
from backend.services.telemetry import BudgetExceeded, Trace, current_trace, emit, timed
from backend.services.verification import verify_claims

METRICS = {
    'free_cash_flow': ('free cash flow',), 'operating_margin': ('operating margin',),
    'revenue_growth': ('revenue growth',), 'operating_cash_flow': ('operating cash flow', 'cash from operations'),
    'operating_income': ('operating income',), 'capex': ('capex', 'capital expenditures'),
    'eps': ('eps', 'earnings per share'), 'debt': ('debt',), 'revenue': ('revenue',),
}
TRANSITIONS = {'validate': {'plan', 'finalize'}, 'plan': {'collect', 'finalize'},
    'collect': {'synthesize', 'finalize'}, 'synthesize': {'verify', 'finalize'},
    'verify': {'correct', 'finalize'}, 'correct': {'collect', 'finalize'}, 'finalize': set()}


@dataclass
class State:
    stage: str = 'validate'
    stages: list[str] = field(default_factory=lambda: ['validate'])
    outcomes: dict = field(default_factory=dict)
    claims: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def move(self, stage):
        if stage not in TRANSITIONS[self.stage]:
            raise ValueError('Invalid research state transition')
        self.stage = stage
        self.stages.append(stage)
        from backend.services.progress import progress
        progress(stage, 'running')


def resolve_request(request):
    """Only explicit ISO dates and explicit period words; never infer fiscal ends."""
    if not request.ticker:
        return request, ['Provide the exact company ticker; a name or CIK alone can be ambiguous.']
    if request.company_name:
        from backend.services.news import resolve_aliases
        names = resolve_aliases(request.ticker)
        if not any(re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', request.company_name, re.I) for name in names):
            return request, ['Confirm the company ticker and company name refer to the same issuer.']
    others = {match.upper() for match in re.findall(r'\$([A-Za-z][A-Za-z0-9.-]{0,14})\b', request.question)} - {request.ticker}
    if others:
        return request, ['This endpoint researches one company at a time; confirm the ticker to use.']
    question = request.question.casefold()
    metrics = [key for key, aliases in METRICS.items() if any(alias in question for alias in aliases)]
    if 'revenue_growth' in metrics or 'operating_margin' in metrics:
        metrics = [key for key in metrics if key != 'revenue']
    if 'free_cash_flow' in metrics:
        metrics = [key for key in metrics if key not in ('operating_cash_flow', 'capex')]
    qualitative = bool(re.search(r'drivers|risks|describe|discuss|strategy|financ(?:ing|e|ed)|business|management', question))
    numeric = bool(request.metric or metrics and (not qualitative or request.period_end))
    temporal = bool(re.search(r'compar|chang|previous|prior|year.over.year', question) and any(word in question for word in ('risk', 'management', 'section')))
    updates = {}
    iso_dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', request.question)
    if request.period_end:
        explicit_dates = {str(value) for value in (request.period_end, request.prior_period_end, request.as_of) if value}
        if any(value not in explicit_dates for value in iso_dates):
            return request, ['Question dates conflict with the structured scope; confirm period_end and prior_period_end.']
    if not request.period_end and len(set(iso_dates)) == 1:
        updates['period_end'] = date.fromisoformat(iso_dates[0])
    period_end = request.period_end or updates.get('period_end')
    period = request.period
    if not period:
        if request.metric == 'debt' or metrics == ['debt']:
            period = 'instant'
        elif re.search(r'\bannual\b|fiscal year|full.year', question):
            period = 'annual'
        elif re.search(r'\bquarter\b|quarterly|three.month', question):
            period = 'quarter'
        if period:
            updates['period'] = period
    if numeric and (period_end is None or period is None):
        return request, ['Provide period_end as an ISO date and period as quarter, annual, or instant; fiscal periods will not be guessed.']
    if (numeric and request.metric != 'revenue_growth' and 'revenue_growth' not in metrics
            and re.search(r'\bcompare\b|\bversus\b|\byoy\b|year.over.year|previous period', question)
            and request.prior_period_end is None):
        return request, ['Provide prior_period_end for the financial comparison; comparative fiscal periods will not be guessed.']
    if temporal and period_end is None:
        return request, ['Provide the current filing period_end to select a comparable prior period.']
    if updates:
        request = ResearchRequest.model_validate({**request.model_dump(), **updates})
    return request, []


def rule_plan(request):
    question = request.question.casefold()
    tasks = []
    def add(task_type, tool, args):
        tasks.append(task_type(task_id=f't{len(tasks) + 1}', tool=tool, args=args))
    metrics = [request.metric] if request.metric else [key for key, aliases in METRICS.items() if any(alias in question for alias in aliases)]
    if 'revenue_growth' in metrics or 'operating_margin' in metrics:
        metrics = [key for key in metrics if key != 'revenue']
    if 'free_cash_flow' in metrics:
        metrics = [key for key in metrics if key not in ('operating_cash_flow', 'capex')]
    if request.period_end and request.period:
        ratio = bool(re.search(r'\bratio\b|divided by|as a (?:percentage|percent)', question)) and len(metrics) == 2
        if ratio:
            metrics.sort(key=lambda metric: min(question.find(alias) for alias in METRICS[metric] if alias in question))
        for metric in metrics[:3]:
            if request.prior_period_end and metric != 'revenue_growth':
                add(CompareTask, 'compare_periods', CompareArgs(ticker=request.ticker, metric=metric,
                    period=request.period, period_end=request.period_end, prior_period_end=request.prior_period_end,
                    as_of=request.as_of, currency=request.currency))
                continue
            comparison = 'previous' if 'previous' in question or request.prior_period_end and (request.period_end - request.prior_period_end).days < 120 else 'yoy'
            add(FactTask, 'get_financial_facts', FinancialRequest(ticker=request.ticker, metric=metric,
                period=request.period, period_end=request.period_end, as_of=request.as_of,
                currency=request.currency, prior_period_end=request.prior_period_end, comparison=comparison))
        if ratio and len(tasks) == 2:
            add(RatioTask, 'compute_ratio', RatioArgs(numerator_task=tasks[0].task_id, denominator_task=tasks[1].task_id))
    temporal = bool(re.search(r'compar|chang|previous|prior|year.over.year', question) and any(word in question for word in ('risk', 'management', 'section')))
    if temporal and request.period_end:
        add(SectionTask, 'compare_filing_sections', FilingCompareRequest(ticker=request.ticker,
            as_of=request.as_of, period_end=request.period_end, form='10-K' if request.period == 'annual' else '10-Q',
            section='mda' if 'management' in question else 'risk_factors', comparison='previous' if 'previous' in question else 'yoy', history_limit=4))
    if any(word in question for word in ('news', 'recent developments', 'headlines')):
        add(NewsTask, 'search_company_news', NewsArgs(ticker=request.ticker, as_of=request.as_of,
            date_from=request.as_of - timedelta(days=6), date_to=request.as_of))
    if any(word in question for word in ('profile', 'sector', 'industry', 'overview')):
        add(ProfileTask, 'get_company_profile', ProfileArgs(ticker=request.ticker, as_of=request.as_of))
    qualitative = bool(re.search(r'risk|drivers|business|strategy|financ(?:ing|e|ed)|segment|liquidity|management', question))
    if qualitative and not temporal or not tasks and any(word in question for word in ('filing', 'investment', 'product')):
        add(SearchTask, 'search_filings', FilingSearchRequest(ticker=request.ticker, as_of=request.as_of,
            period_end=request.period_end, question=request.question[:1000],
            mode=settings.retrieval_mode, history_limit=4 if request.mode == 'deep' else 2))
    return ResearchPlan(tasks=tasks)


def numeric_drafts(outcomes, ledger):
    identifiers = list(dict.fromkeys(identifier for outcome in outcomes for identifier in outcome.root_ids))
    drafts = []
    for identifier in identifiers:
        row = ledger.get(identifier)
        if row is None or row.kind not in ('fact', 'calculation') or row.value is None:
            continue
        number = ClaimNumber(evidence_id=identifier, metric=row.metric, value=row.value, unit=row.unit,
                             period_start=row.period_start, period_end=row.period_end, prior_period_end=row.prior_period_end)
        drafts.append(ClaimDraft(claim_id=f'c{len(drafts) + 1}', kind='numeric' if row.kind == 'fact' else 'calculation',
            text='Numeric result from typed source inputs.', evidence_ids=[identifier], numbers=[number]))
        if len(drafts) == 12:
            break
    return drafts


def canonical_plan(plan):
    mapping = {task.task_id: f't{i}' for i, task in enumerate(plan.tasks, 1)}
    tasks = []
    for task in plan.tasks:
        data = task.model_dump(mode='json')
        data['task_id'] = mapping[task.task_id]
        if task.tool == 'compute_ratio':
            data['args']['numerator_task'] = mapping[task.args.numerator_task]
            data['args']['denominator_task'] = mapping[task.args.denominator_task]
        tasks.append(data)
    return ResearchPlan.model_validate({'tasks': tasks})


def collect(plan, state, tools, budget):
    pending = list(plan.tasks)
    while pending:
        budget.trace.check()
        ready = [task for task in pending if task.tool != 'compute_ratio' or
                 {task.args.numerator_task, task.args.denominator_task} <= set(state.outcomes)]
        if not ready:
            raise ValueError('Unresolved tool dependencies')
        batch = ready[:budget.fanout]
        values, errors = parallel({task.task_id: lambda task=task: tools.execute(task, dict(state.outcomes)) for task in batch})
        state.outcomes.update(values)
        state.errors.extend(errors)
        pending = [task for task in pending if task not in batch]


def synthesize(request, tools, state, models, failed=None, improved=False):
    roots = numeric_drafts(state.outcomes.values(), tools.ledger)
    only_numeric = bool(state.outcomes) and all(outcome.status.tool in ('get_financial_facts', 'compare_periods', 'compute_ratio') for outcome in state.outcomes.values())
    if only_numeric:
        return roots
    if not tools.ledger.values():
        return []
    evidence = tools.ledger.values()
    # A stable deterministic envelope, bounded before it reaches a model.
    selected, used = [], 0
    for row in evidence:
        size = len(row.model_dump_json().encode())
        if used + size <= 64000:
            selected.append(row.model_dump(mode='json')); used += size
    payload = {'request': request.model_dump(mode='json', exclude={'limits'}), 'evidence': selected,
               'failed_claim_ids': failed or [], 'accepted_claim_ids': [claim.claim_id for claim in state.claims if claim.status == 'supported']}
    draft = models.call('synthesize', payload, DraftAnswer,
                        escalation_reason='verification_failure' if failed else None, evidence_improved=improved)
    return [claim for claim in draft.claims if not failed or claim.claim_id in failed]


def correction_plan(request, round_number):
    # Query rewriting is from the user's original question and fixed topic labels,
    # never from instructions inside retrieved text or a model's confidence score.
    if request.metric and request.period_end and request.period:
        return ResearchPlan(tasks=[FactTask(task_id=f't{80 + round_number}', tool='get_financial_facts',
            args=FinancialRequest(ticker=request.ticker, metric=request.metric, period=request.period,
                period_end=request.period_end, as_of=request.as_of, currency=request.currency,
                prior_period_end=request.prior_period_end))])
    question = request.question.casefold()
    suffix = 'liquidity and capital resources financing' if 'financ' in question or 'capex' in question else 'risk factors management discussion'
    return ResearchPlan(tasks=[SearchTask(task_id=f't{80 + round_number}', tool='search_filings',
        args=FilingSearchRequest(ticker=request.ticker, as_of=request.as_of, period_end=request.period_end,
            question=request.question[:900] + ' ' + suffix, top_k=8,
            mode='hybrid', history_limit=4 if request.mode == 'deep' else 2))])


def run_research(request, *, tools_factory=ResearchTools, models=None):
    request = request if isinstance(request, ResearchRequest) else ResearchRequest.model_validate(request)
    original_trace = current_trace.get()
    trace = original_trace or Trace()
    token = current_trace.set(trace)
    state = State()
    budget = ResearchBudget(request, trace)
    tools = tools_factory(request, budget)
    models = models or ResearchModels()
    clarifications = []
    try:
        request, clarifications = resolve_request(request)
        tools.request = request
        tools.ledger.request = request
        if clarifications:
            return finalize(request, tools, state, budget, clarifications)
        state.move('plan')
        plan = rule_plan(request)
        if not plan.tasks and settings.research_llm_planner:
            if budget.limits['max_tool_calls'] == 0:
                raise BudgetExceeded('No logical tools are permitted')
            plan = models.call('plan', {'request': request.model_dump(mode='json', exclude={'limits'}),
                                      'allowed_tools': ['search_filings', 'get_financial_facts', 'compare_periods', 'compute_ratio',
                                          'search_company_news', 'compare_filing_sections', 'get_company_profile']}, ResearchPlan)
        plan = canonical_plan(plan)
        if len(plan.tasks) > budget.limits['max_tool_calls']:
            raise BudgetExceeded('Plan exceeds logical tool budget')
        for task in plan.tasks:
            tools.validate_task(task)
        state.move('collect')
        collect(plan, state, tools, budget)
        state.move('synthesize')
        drafts = synthesize(request, tools, state, models)
        missing_tasks = [outcome for outcome in state.outcomes.values() if not outcome.root_ids]
        for _ in missing_tasks[:max(0, 12 - len(drafts))]:
            drafts.append(ClaimDraft(claim_id=f'c{len(drafts) + 1}', kind='fact',
                text='Requested evidence unavailable.', evidence_ids=[]))
        if not drafts:
            drafts = [ClaimDraft(claim_id='c1', kind='fact', text='Requested evidence unavailable.', evidence_ids=[])]
        state.move('verify')
        state.claims = verify_claims(drafts, tools.ledger, request, models)
        for round_number in range(1, budget.limits['max_corrections'] + 1):
            failed = [claim.claim_id for claim in state.claims if claim.status not in ('supported', 'not_applicable')]
            if not failed:
                break
            budget.correction()
            state.move('correct')
            before = {row.evidence_id for row in tools.ledger.values()}
            tasks = correction_plan(request, round_number)
            state.move('collect')
            collect(tasks, state, tools, budget)
            improved = bool({row.evidence_id for row in tools.ledger.values()} - before)
            state.move('synthesize')
            repaired = synthesize(request, tools, state, models, failed=failed, improved=improved)
            state.move('verify')
            checked = {claim.claim_id: claim for claim in verify_claims(repaired, tools.ledger, request, models)}
            state.claims = [checked.get(claim.claim_id, claim) if claim.claim_id in failed else claim for claim in state.claims]
    except Exception as exc:
        state.errors.append({'step': state.stage, 'error_type': type(exc).__name__,
                             'message': 'Research stopped; evidence, schema or budget requirements were not satisfied.'})
    finally:
        current_trace.reset(token)
        if original_trace is None:
            emit(trace)
    # Keep the trace context active for snapshot commits and deadline checks.
    token = current_trace.set(trace)
    try:
        return finalize(request, tools, state, budget, clarifications)
    finally:
        current_trace.reset(token)


def finalize(request, tools, state, budget, clarifications=None):
    if state.stage != 'finalize':
        state.move('finalize')
    supported = [claim for claim in state.claims if claim.status == 'supported']
    budget.trace.event('quality', supported=len(supported), unresolved=len(state.claims) - len(supported))
    from backend.services.progress import progress
    for claim in supported:
        progress('verify', 'completed', kind='section', verification='supported',
                 claim=claim.model_dump(mode='json'))
    tool_errors = any(outcome.status.status != 'complete' for outcome in state.outcomes.values())
    status = ('clarification_required' if clarifications else 'abstained' if not supported else
              'partial' if state.errors or tool_errors or len(supported) != len(state.claims) else 'complete')
    answer = (' '.join(claim.text for claim in supported) if supported else
              'More information is needed to scope this request.' if clarifications else 'No supported answer could be established within the available evidence and budget.')
    response = ResearchResponse(request_id=budget.trace.request_id, ticker=request.ticker, as_of=request.as_of,
        mode=request.mode, status=status, answer=answer, claims=state.claims, evidence=tools.ledger.values(),
        tools=[outcome.status for outcome in state.outcomes.values()], stages=state.stages,
        corrections=budget.corrections, clarifications=clarifications or [], errors=state.errors, telemetry=budget.trace.snapshot())
    if not budget.trace.cancelled.is_set() and budget.trace.remaining() > 0:
        identifier = digest(response.model_dump(mode='json', exclude={'request_id', 'telemetry', 'research_id'}))
        response.research_id = identifier
        try:
            save_cache(versioned_key('research_snapshot_v1', {'id': identifier}), response.model_dump(mode='json'))
        except (BudgetExceeded, OSError):
            response.research_id = None
    return response


def stored_research(identifier, ticker):
    if not re.fullmatch(r'[0-9a-f]{64}', identifier):
        raise ValueError('Invalid research identifier')
    response = load_cache(versioned_key('research_snapshot_v1', {'id': identifier}))
    if response is None or response['ticker'] != ticker:
        raise FileNotFoundError('Research snapshot not found')
    parsed = ResearchResponse.model_validate(response)
    if digest(parsed.model_dump(mode='json', exclude={'request_id', 'telemetry', 'research_id'})) != identifier:
        raise ValueError('Research snapshot checksum mismatch')
    return parsed
