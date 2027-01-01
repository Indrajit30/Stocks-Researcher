"""Allowlisted read-only tools and immutable evidence. No arbitrary SQL or code."""
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext

from backend.schemas.evidence import FilingSearchRequest
from backend.schemas.financial import FinancialFact
from backend.schemas.research import ResearchEvidence, ToolStatus
from backend.services.cache import digest, remember
from backend.services.config import settings
from backend.services.filing_history import search_history
from backend.services.financial_facts import CONCEPTS, financial_metric
from backend.services.news import get_stock_news, filter_news
from backend.services.providers import get_company_profile
from backend.services.temporal import compare_filings


class EvidenceLedger:
    def __init__(self, request):
        self.request = request
        self.rows = {}
        self.lock = threading.RLock()

    def add(self, evidence):
        row = evidence if isinstance(evidence, ResearchEvidence) else ResearchEvidence.model_validate(evidence)
        if (row.ticker != self.request.ticker or row.available_date > self.request.as_of
                or row.period_end and row.period_end > self.request.as_of
                or self.request.cik and row.cik != self.request.cik):
            raise ValueError('Evidence company/date scope mismatch')
        if row.period_start and (not row.period_end or row.period_start > row.period_end):
            raise ValueError('Invalid evidence period')
        if row.accepted_at:
            accepted = datetime.fromisoformat(row.accepted_at.replace('Z', '+00:00'))
            if accepted.tzinfo is None or accepted > datetime.combine(self.request.as_of, time.max, timezone.utc):
                raise ValueError('Evidence acceptance timestamp is outside scope')
        with self.lock:
            known_ciks = {item.cik for item in self.rows.values() if item.cik}
            if row.cik and known_ciks and row.cik not in known_ciks:
                raise ValueError('Conflicting company identifiers')
            if row.evidence_id in self.rows and self.rows[row.evidence_id] != row:
                raise ValueError('Evidence identifier collision')
            if row.evidence_id not in self.rows and len(self.rows) >= 96:
                raise ValueError('Evidence ledger bound exceeded')
            self.rows[row.evidence_id] = row
        return row.evidence_id

    def values(self):
        with self.lock:
            return list(self.rows.values())

    def get(self, identifier):
        with self.lock:
            return self.rows.get(identifier)


@dataclass
class ToolOutcome:
    status: ToolStatus
    root_ids: list[str] = field(default_factory=list)


def source_concepts(row, ledger, seen=None):
    seen = set(seen or ())
    if row is None or row.evidence_id in seen or len(seen) > 12:
        raise ValueError('Invalid concept dependency graph')
    seen.add(row.evidence_id)
    if row.kind == 'fact':
        return {(row.taxonomy, row.concept)}
    return set().union(*(source_concepts(ledger.get(identifier), ledger, seen) for identifier in row.input_ids))


def numeric_value(row, ledger, seen=None):
    """Recompute the calculation DAG from source values; reject cycles/context drift."""
    seen = set(seen or ())
    if row.evidence_id in seen or len(seen) > 12:
        raise ValueError('Invalid calculation dependency graph')
    seen.add(row.evidence_id)
    if (row.kind == 'fact' and row.method == 'disclosed' and row.value is not None and row.accession_number
            and row.taxonomy == 'us-gaap' and row.concept in CONCEPTS.get(row.metric, ())):
        return Decimal(row.value)
    if row.kind != 'calculation' or not row.input_ids:
        raise ValueError('Evidence is not a numeric fact/calculation')
    inputs = [ledger.get(identifier) for identifier in row.input_ids]
    if any(item is None for item in inputs):
        raise ValueError('Missing calculation input')
    if len({(item.ticker, item.cik, item.unit) for item in inputs}) != 1:
        raise ValueError('Noncomparable calculation units/company')
    values = [numeric_value(item, ledger, seen) for item in inputs]
    same_period = len({(item.period_start, item.period_end) for item in inputs}) == 1
    with localcontext() as context:
        context.prec = 34
        if row.method == 'ratio' and len(values) == 2 and same_period and values[1] > 0:
            if (row.period_start, row.period_end, row.unit) != (inputs[0].period_start, inputs[0].period_end, 'pure'):
                raise ValueError('Ratio period/unit mismatch')
            return values[0] / values[1]
        if row.method == 'sum' and same_period and all(value >= 0 for value in values):
            if (row.period_start, row.period_end, row.unit) != (inputs[0].period_start, inputs[0].period_end, inputs[0].unit):
                raise ValueError('Sum context mismatch')
            return sum(values)
        if row.method == 'growth' and len(values) == 2 and values[1] > 0:
            if (inputs[0].metric != inputs[1].metric or inputs[0].period_end <= inputs[1].period_end
                    or source_concepts(inputs[0], ledger) != source_concepts(inputs[1], ledger)
                    or inputs[0].period_start is None or inputs[1].period_start is None
                    or abs((inputs[0].period_end - inputs[0].period_start).days - (inputs[1].period_end - inputs[1].period_start).days) > 14
                    or row.period_end != inputs[0].period_end or row.prior_period_end != inputs[1].period_end or row.unit != 'pure'):
                raise ValueError('Growth contexts mismatch')
            return (values[0] - values[1]) / values[1]
        if row.method == 'difference' and len(values) == 2:
            if row.unit != inputs[0].unit:
                raise ValueError('Difference unit mismatch')
            if same_period:
                if (row.period_start, row.period_end) != (inputs[0].period_start, inputs[0].period_end):
                    raise ValueError('Difference period mismatch')
                if row.metric == 'free_cash_flow' and values[1] < 0:
                    raise ValueError('Invalid CAPEX sign')
                return values[0] - values[1]
            if (inputs[0].metric == inputs[1].metric and inputs[0].period_start == inputs[1].period_start
                    and inputs[0].period_start is not None and inputs[0].period_end > inputs[1].period_end
                    and row.period_start == inputs[1].period_end + timedelta(days=1) and row.period_end == inputs[0].period_end):
                value = values[0] - values[1]
                if inputs[1].available_date > inputs[0].available_date or row.metric == 'capex' and value < 0:
                    raise ValueError('Unreconciled cumulative disclosure')
                return value
            if (row.prior_period_end == inputs[1].period_end and row.period_end == inputs[0].period_end
                    and inputs[0].metric == inputs[1].metric and inputs[0].period_end > inputs[1].period_end):
                if source_concepts(inputs[0], ledger) != source_concepts(inputs[1], ledger):
                    raise ValueError('Incompatible comparison definitions')
                if (inputs[0].period_start is None) != (inputs[1].period_start is None):
                    raise ValueError('Incompatible period types')
                if inputs[0].period_start is not None and abs((inputs[0].period_end - inputs[0].period_start).days - (inputs[1].period_end - inputs[1].period_start).days) > 14:
                    raise ValueError('Incompatible comparison durations')
                return values[0] - values[1]
    raise ValueError('Unsupported calculation or incompatible contexts')


class ResearchTools:
    def __init__(self, request, budget, *, financial_reader=None):
        self.request, self.budget = request, budget
        self.financial_reader = financial_reader
        self.ledger = EvidenceLedger(request)

    def validate_task(self, task):
        if task.tool == 'compute_ratio':
            return
        args = task.args
        if args.ticker != self.request.ticker or args.as_of != self.request.as_of:
            raise ValueError('Tool company/date scope must match the request')
        if task.tool in ('get_financial_facts', 'compare_periods'):
            if not self.request.period_end or not self.request.period:
                raise ValueError('Financial tool period must be explicitly scoped')
            if self.request.period_end and args.period_end != self.request.period_end:
                raise ValueError('Tool reporting period drift')
            if self.request.period and args.period != self.request.period:
                raise ValueError('Tool period type drift')
            if args.currency != self.request.currency:
                raise ValueError('Tool currency drift')
            if self.request.prior_period_end and getattr(args, 'prior_period_end', None) not in (None, self.request.prior_period_end):
                raise ValueError('Tool comparison period drift')
        if task.tool == 'search_filings' and args.history_limit > (4 if self.request.mode == 'deep' else 2):
            raise ValueError('Research history bound exceeded')
        if task.tool == 'search_filings' and self.request.period_end and args.period_end != self.request.period_end:
            raise ValueError('Filing search reporting period drift')
        if task.tool == 'compare_filing_sections' and (not self.request.period_end or args.period_end != self.request.period_end):
            raise ValueError('Section comparison reporting period must be explicitly scoped')

    def execute(self, task, outcomes):
        try:
            self.validate_task(task)
            self.budget.tool()
            before = set(row.evidence_id for row in self.ledger.values())
            methods = {'search_filings': self.search, 'get_financial_facts': self.facts,
                       'compare_periods': self.compare, 'compute_ratio': self.ratio,
                       'search_company_news': self.news, 'compare_filing_sections': self.sections,
                       'get_company_profile': self.profile}
            roots, status = methods[task.tool](task.args, outcomes)
            after = set(row.evidence_id for row in self.ledger.values())
            return ToolOutcome(ToolStatus(task_id=task.task_id, tool=task.tool, status=status,
                evidence_ids=sorted((after - before) | set(roots)),
                message='Requested source or compatible period was unavailable.' if status == 'unknown' else
                        'Some source items were unavailable or failed validation.' if status == 'partial' else None), roots)
        except Exception as exc:
            return ToolOutcome(ToolStatus(task_id=task.task_id, tool=task.tool, status='error',
                error_type=type(exc).__name__, message='Tool unavailable, outside scope, or stopped by budget.'))

    def search(self, args, outcomes):
        result = search_history(args)
        roots = []
        for row in result['evidence']:
            roots.append(self.ledger.add(ResearchEvidence(
                evidence_id=row['evidence_id'], kind='filing', ticker=row['ticker'], cik=row['cik'],
                source_url=row['source_url'], accession_number=row['accession_number'], available_date=row['filing_date'],
                accepted_at=row.get('accepted_at'),
                period_end=row.get('period_end'), text=row['text'], chunk_id=row['chunk_id'],
                index_id=row.get('index_id'), locator=row['locator'])))
        return roots, 'partial' if result.get('errors') else 'complete' if roots else 'unknown'

    def add_fact(self, raw):
        fact = FinancialFact.model_validate(raw)
        metric = next((name for name, names in CONCEPTS.items() if fact.concept in names), None)
        return self.ledger.add(ResearchEvidence(
            evidence_id=fact.evidence_id, kind='fact', ticker=self.request.ticker, cik=fact.cik,
            source_url=fact.source_url, filing_url=fact.filing_url, accession_number=fact.accession_number, available_date=fact.filed,
            period_start=fact.start, period_end=fact.end, value=str(fact.value), unit=fact.unit, metric=metric,
            taxonomy=fact.taxonomy, concept=fact.concept,
            method='disclosed', text=f'{fact.taxonomy}:{fact.concept} = {fact.value} {fact.unit}; actual period {fact.start} to {fact.end}.'))

    def calculation(self, metric, method, inputs, start, end, unit, prior_end=None):
        rows = [self.ledger.get(identifier) for identifier in inputs]
        if not rows or any(row is None for row in rows):
            raise ValueError('Missing calculation inputs')
        payload = {'metric': metric, 'method': method, 'input_ids': inputs, 'period_start': start,
                   'period_end': end, 'unit': unit, 'prior_period_end': prior_end}
        row = ResearchEvidence(evidence_id='calc_' + digest(payload), kind='calculation', ticker=self.request.ticker,
            cik=rows[0].cik, source_url=rows[0].source_url, available_date=max(item.available_date for item in rows),
            text=f'Deterministic {method} from referenced source inputs.', **payload)
        value = numeric_value(row, self.ledger)
        return self.ledger.add(row.model_copy(update={'value': str(value)}))

    def flow(self, metric, rows, start, end):
        eligible = [row for row in rows if row.metric == metric]
        direct = [row for row in eligible if (row.period_start, row.period_end) == (start, end)]
        if len({(row.value, row.unit) for row in direct}) == 1:
            return max(direct, key=lambda row: row.available_date).evidence_id
        current = [row for row in eligible if row.period_end == end and row.period_start and row.period_start < start]
        prior = [row for row in eligible if row.period_end == start - timedelta(days=1)] if start else []
        pairs = [(a, b) for a in current for b in prior if a.period_start == b.period_start]
        if len(pairs) != 1 or metric == 'eps':
            raise ValueError('Ambiguous or missing actual-period context')
        return self.calculation(metric, 'difference', [pairs[0][0].evidence_id, pairs[0][1].evidence_id], start, end, pairs[0][0].unit)

    def facts(self, args, outcomes):
        result = (self.financial_reader or financial_metric)(args)
        ids = [self.add_fact(row) for row in result['evidence']]
        if result['value'] is None:
            return [], 'unknown'
        for row in result.get('prior_disclosures', []):
            self.add_fact(row)
        rows = [self.ledger.get(identifier) for identifier in ids]
        start = date.fromisoformat(result['start']) if result['start'] else None
        end = date.fromisoformat(result['end'])
        metric = args.metric
        if metric in CONCEPTS:
            root = self.flow(metric, rows, start, end)
        elif metric == 'debt':
            inputs = [self.flow(name, rows, None, end) for name in ('debt_current', 'debt_noncurrent', 'short_term_borrowings')]
            root = self.calculation(metric, 'sum', inputs, None, end, result['unit'])
        elif metric in ('operating_margin', 'free_cash_flow'):
            names = ('operating_income', 'revenue') if metric == 'operating_margin' else ('operating_cash_flow', 'capex')
            inputs = [self.flow(name, rows, start, end) for name in names]
            root = self.calculation(metric, 'ratio' if metric == 'operating_margin' else 'difference', inputs, start, end, result['unit'])
        elif metric == 'revenue_growth':
            prior_end = date.fromisoformat(result['prior_period_end'])
            prior_starts = {row.period_start for row in rows if row.metric == 'revenue' and row.period_end == prior_end}
            if len(prior_starts) != 1:
                raise ValueError('Ambiguous prior growth period')
            inputs = [self.flow('revenue', rows, start, end), self.flow('revenue', rows, next(iter(prior_starts)), prior_end)]
            root = self.calculation(metric, 'growth', inputs, start, end, 'pure', prior_end)
        else:
            raise ValueError('Unsupported metric')
        if numeric_value(self.ledger.get(root), self.ledger) != Decimal(result['value']):
            raise ValueError('Calculation does not match disclosed inputs')
        return [root], 'partial' if result.get('source_status') == 'partial' else 'complete'

    def compare(self, args, outcomes):
        from backend.schemas.financial import FinancialRequest
        common = {'ticker': args.ticker, 'metric': args.metric, 'period': args.period, 'as_of': args.as_of, 'currency': args.currency}
        current, _ = self.facts(FinancialRequest(**common, period_end=args.period_end), outcomes)
        prior, _ = self.facts(FinancialRequest(**common, period_end=args.prior_period_end), outcomes)
        if len(current) != 1 or len(prior) != 1:
            return [], 'unknown'
        left, right = self.ledger.get(current[0]), self.ledger.get(prior[0])
        if (left.period_start is None) != (right.period_start is None):
            return [], 'unknown'
        if left.period_start is not None and abs((left.period_end - left.period_start).days - (right.period_end - right.period_start).days) > 14:
            return [], 'unknown'
        root = self.calculation('delta_' + args.metric, 'difference', current + prior, left.period_start, left.period_end, left.unit, right.period_end)
        return [*current, *prior, root], 'complete'

    def ratio(self, args, outcomes):
        first, second = outcomes.get(args.numerator_task), outcomes.get(args.denominator_task)
        if not first or not second or len(first.root_ids) != 1 or len(second.root_ids) != 1:
            return [], 'unknown'
        left = self.ledger.get(first.root_ids[0])
        root = self.calculation('ratio', 'ratio', first.root_ids + second.root_ids, left.period_start, left.period_end, 'pure')
        return [root], 'complete'

    def news(self, args, outcomes):
        days = (args.date_to - args.date_from).days + 1
        entry = remember('research_news_v1', args.model_dump(mode='json'),
                         lambda: get_stock_news(args.ticker, days=days, limit=10, as_of=args.date_to), ttl=settings.news_ttl)
        cutoff = min(datetime.now(timezone.utc), datetime.combine(args.date_to, time.max, timezone.utc))
        articles = filter_news(entry['value'], args.ticker, days=days, limit=10, now=cutoff)
        roots = []
        for article in articles:
            published = datetime.fromisoformat(article['publishedDate']).date()
            if not args.date_from <= published <= args.date_to:
                continue
            roots.append(self.ledger.add(ResearchEvidence(evidence_id='news_' + digest(article), kind='news', ticker=args.ticker,
                source_url=article['url'], available_date=published, text=article['title'] + '\n' + (article.get('text') or '')[:1800])))
        return roots, 'complete' if roots else 'unknown'

    def profile(self, args, outcomes):
        if args.as_of != date.today():
            return [], 'unknown'
        entry = remember('profile_v2', {'ticker': args.ticker}, lambda: get_company_profile(args.ticker), ttl=settings.profile_ttl)
        # Exclude market-cap numbers and do not backdate a current profile snapshot.
        payload = {key: entry['value'].get(key) for key in ('name', 'sector', 'industry', 'country', 'description')}
        identity = {'ticker': args.ticker, 'revision': entry['revision'], 'fetched_at': entry['fetched_at'], 'value': payload}
        root = self.ledger.add(ResearchEvidence(evidence_id='profile_' + digest(identity), kind='profile',
            ticker=args.ticker, source_url=f'https://financialmodelingprep.com/stable/profile?symbol={args.ticker}',
            available_date=datetime.fromtimestamp(entry['fetched_at'], timezone.utc).date(), text=str(payload)[:8000]))
        return [root], 'complete'

    def sections(self, args, outcomes):
        from backend.services.chunk_store import get_chunk_by_id
        result = compare_filings(args)
        if result['status'] == 'unknown':
            return [], 'unknown'
        roots = []
        for row in result['evidence']:
            chunk = get_chunk_by_id(args.ticker, row['form'], row['filing_date'], row['chunk_id'], index_id=row['index_id'])
            if not chunk:
                continue
            roots.append(self.ledger.add(ResearchEvidence(evidence_id=row['evidence_id'], kind='filing', ticker=args.ticker,
                cik=chunk['metadata'].get('cik'),
                accepted_at=chunk['metadata'].get('accepted_at'),
                source_url=row['source_url'], available_date=row['filing_date'], period_end=row['period_end'],
                accession_number=row['accession_number'], chunk_id=row['chunk_id'], index_id=row['index_id'],
                text=chunk['text'][:8000])))
        if not roots:
            return [], 'unknown'
        first = self.ledger.get(roots[0])
        comparison = self.ledger.add(ResearchEvidence(evidence_id='diff_' + digest(result), kind='comparison', ticker=args.ticker,
            cik=first.cik, source_url=result['current']['url'],
            available_date=max(self.ledger.get(identifier).available_date for identifier in roots),
            period_end=result['current']['report_date'], prior_period_end=result['prior']['report_date'],
            text=('Section text diff, not an interpretation:\n' + '\n'.join(result['changes']))[:8000], input_ids=roots[:16]))
        return [comparison], 'partial' if result['status'] == 'partial' else 'complete'
