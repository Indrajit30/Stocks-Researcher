"""Typed financial evidence and conservative cross-company comparisons; no LLM."""
from decimal import Decimal, localcontext

from backend.schemas.financial import FinancialRequest
from backend.schemas.mcp import MetricResult
from backend.schemas.research import FactTask, ResearchLimits, ResearchRequest
from backend.services.financial_facts import DEFINITIONS, FactStore, financial_metric
from backend.services.research_budget import ResearchBudget
from backend.services.research_graph import numeric_drafts
from backend.services.research_tools import ResearchTools, source_concepts
from backend.services.verification import verify_claims


class NoGeneration:
    def call(self, *args, **kwargs):
        raise ValueError('Numeric evidence cannot request model generation')


def metric_evidence(request, trace, *, allow_live=False):
    scope = ResearchRequest(ticker=request.ticker, question='Typed financial evidence lookup.',
        metric=request.metric, period=request.period, period_end=request.period_end,
        as_of=request.as_of, currency=request.currency, limits=ResearchLimits(max_model_calls=0, max_corrections=0))
    budget = ResearchBudget(scope, trace)
    tools = ResearchTools(scope, budget, financial_reader=financial_metric if allow_live else FactStore().metric)
    outcome = tools.execute(FactTask(task_id='t1', tool='get_financial_facts', args=request), {})
    claims = verify_claims(numeric_drafts([outcome], tools.ledger), tools.ledger, scope, NoGeneration())
    supported = [claim for claim in claims if claim.status == 'supported']
    root = tools.ledger.get(supported[0].numbers[0].evidence_id) if len(supported) == 1 else None
    result = MetricResult(ticker=request.ticker, metric=request.metric, period=request.period, as_of=request.as_of,
        period_end=request.period_end, definition=DEFINITIONS.get(request.metric, 'Entity-wide US GAAP disclosed fact.'),
        status='supported' if root else 'error' if outcome.status.status == 'error' else 'unknown',
        value=root.value if root else None, unit=root.unit if root else None, period_start=root.period_start if root else None,
        evidence_ids=[root.evidence_id] if root else [], evidence=tools.ledger.values(),
        warnings=([outcome.status.message] if outcome.status.message else []) +
                 ([] if root else ['No unambiguous supported numeric result was established.']))
    signature = sorted(source_concepts(root, tools.ledger)) if root else []
    return result, signature


def financial_metrics(request, trace, *, allow_live=False):
    rows = []
    for metric in request.metrics:
        trace.check()
        query = FinancialRequest(ticker=request.ticker, metric=metric, period=request.period,
            period_end=request.period_end, as_of=request.as_of, currency=request.currency)
        row, _ = metric_evidence(query, trace, allow_live=allow_live)
        rows.append(row)
    return {'ticker': request.ticker, 'as_of': str(request.as_of),
            'status': 'complete' if all(row.status == 'supported' for row in rows) else 'partial' if any(row.status == 'supported' for row in rows) else 'unknown',
            'metrics': [row.model_dump(mode='json') for row in rows]}


def compare_companies(request, trace, *, allow_live=False):
    comparisons = []
    for metric in request.metrics:
        rows, signatures = [], []
        for company in request.companies:
            trace.check()
            query = FinancialRequest(ticker=company.ticker, metric=metric, period=request.period,
                period_end=company.period_end, as_of=request.as_of, currency=request.currency)
            row, signature = metric_evidence(query, trace, allow_live=allow_live)
            rows.append(row); signatures.append(signature)
        reasons = []
        if any(row.status != 'supported' for row in rows): reasons.append('missing_or_ambiguous_metric')
        else:
            if len({(row.period_start, row.period_end) for row in rows}) != 1: reasons.append('different_actual_reporting_dates')
            if len({row.unit for row in rows}) != 1: reasons.append('different_units_or_currencies')
            if any(signature != signatures[0] for signature in signatures): reasons.append('different_disclosed_concepts')
            ciks = [next(item.cik for item in row.evidence if item.evidence_id == row.evidence_ids[0]) for row in rows]
            if len(set(ciks)) != len(ciks): reasons.append('tickers_resolve_to_the_same_issuer')
        deltas = []
        if not reasons:
            with localcontext() as context:
                context.prec = 34
                base = rows[0]
                for row in rows[1:]:
                    deltas.append({'base_ticker': base.ticker, 'ticker': row.ticker,
                        'value': str(Decimal(row.value) - Decimal(base.value)), 'unit': row.unit,
                        'period_start': str(row.period_start) if row.period_start else None, 'period_end': str(row.period_end),
                        'method': 'right_minus_base', 'evidence_ids': base.evidence_ids + row.evidence_ids})
        comparisons.append({'metric': metric, 'status': 'comparable' if not reasons else 'noncomparable',
            'reasons': reasons, 'rows': [row.model_dump(mode='json') for row in rows], 'differences': deltas})
    return {'as_of': str(request.as_of), 'alignment_policy': 'exact_actual_dates_and_disclosed_concepts',
            'status': 'complete' if all(row['status'] == 'comparable' for row in comparisons) else 'partial',
            'comparisons': comparisons}
