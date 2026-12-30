"""SQLite SEC company facts and conservative, Decimal-based financial functions."""
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from backend.schemas.financial import FinancialFact, FinancialRequest
from backend.services.cache import digest, key_lock, normalize_ticker, remember
from backend.services.config import settings
from backend.services.execution import checkpoint
from backend.services.sec_client import SECClient

FACTS_DB = Path('data/financial_facts.sqlite3')
MAX_FACTS = 100000
CONCEPTS = {
    'revenue': ('RevenueFromContractWithCustomerExcludingAssessedTax', 'RevenueFromContractWithCustomerIncludingAssessedTax', 'Revenues', 'SalesRevenueNet'),
    'operating_income': ('OperatingIncomeLoss',),
    'eps': ('EarningsPerShareDiluted',),
    'operating_cash_flow': ('NetCashProvidedByUsedInOperatingActivities',),
    'capex': ('PaymentsToAcquirePropertyPlantAndEquipment',),
    'debt_current': ('LongTermDebtCurrent',),
    'debt_noncurrent': ('LongTermDebtNoncurrent',),
    'short_term_borrowings': ('ShortTermBorrowings',),
}
DEFINITIONS = {
    'revenue': 'Entity-wide US GAAP revenue. Conflicting mapped tags are not silently reconciled.',
    'eps': 'Diluted GAAP EPS; never inferred by subtracting YTD per-share amounts.',
    'capex': 'Cash payments to acquire property, plant and equipment; excludes unspecified intangible investments.',
    'debt': 'Long-term debt current + long-term debt noncurrent + short-term borrowings. All three components required; lease-only debt tags are not substituted.',
    'free_cash_flow': 'Operating cash flow minus cash PP&E acquisition payments; this is a defined calculation, not a GAAP measure.',
    'operating_margin': 'Operating income divided by positive revenue, matching actual dates and currency.',
    'revenue_growth': 'Revenue change divided by a positive comparable prior-period revenue, matching taxonomy/concept and duration.',
}


class FactStore:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else FACTS_DB

    def ingest(self, payload, ticker, expected_cik=None):
        ticker = normalize_ticker(ticker)
        cik = str(int(payload['cik'])).zfill(10)
        if len(cik) != 10 or expected_cik and cik != expected_cik:
            raise ValueError('Company facts CIK mismatch')
        facts, rejected = {}, 0
        count = 0
        for taxonomy, concepts in payload.get('facts', {}).items():
            if taxonomy not in ('us-gaap', 'ifrs-full'):
                continue
            for concept, data in concepts.items():
                checkpoint()
                for unit, rows in data.get('units', {}).items():
                    for row in rows:
                        count += 1
                        if count > MAX_FACTS:
                            raise ValueError('Company facts exceed configured local row bound')
                        try:
                            if isinstance(row.get('val'), bool):
                                raise ValueError('Boolean numeric value')
                            acc = row['accn']
                            if not isinstance(acc, str) or not isinstance(row.get('form'), str):
                                raise ValueError('Invalid filing identity')
                            identity = {'cik': cik, 'taxonomy': taxonomy, 'concept': concept, 'unit': unit,
                                        'start': row.get('start'), 'end': row['end'], 'filed': row['filed'],
                                        'accession': acc, 'value': str(row['val']), 'form': row['form']}
                            fact = FinancialFact(
                                evidence_id='fact_' + digest(identity), cik=cik, taxonomy=taxonomy, concept=concept,
                                value=Decimal(str(row['val'])), unit=unit, start=row.get('start'), end=row['end'],
                                fiscal_year=row.get('fy'), fiscal_period=row.get('fp'), filed=row['filed'],
                                accession_number=acc, form=row['form'], frame=row.get('frame'),
                                source_url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json',
                                filing_url=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}-index.html",
                                amended=row['form'].endswith('/A'))
                            facts[fact.evidence_id] = fact
                        except (KeyError, TypeError, ValueError, ArithmeticError):
                            rejected += 1
        revision = digest(payload)
        with key_lock(f'facts_{cik}.json'):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
                connection.executescript('''
                    CREATE TABLE IF NOT EXISTS facts (
                      evidence_id TEXT PRIMARY KEY, cik TEXT NOT NULL, taxonomy TEXT NOT NULL,
                      concept TEXT NOT NULL, unit TEXT NOT NULL, start TEXT, end TEXT NOT NULL,
                      filed TEXT NOT NULL, payload TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS fact_scope ON facts(cik,taxonomy,concept,unit,end,filed);
                    CREATE TABLE IF NOT EXISTS sources (
                      ticker TEXT PRIMARY KEY, cik TEXT NOT NULL, revision TEXT NOT NULL, status TEXT NOT NULL);
                ''')
                checkpoint()
                connection.executemany('INSERT OR REPLACE INTO facts VALUES (?,?,?,?,?,?,?,?,?)', [
                    (fact.evidence_id, fact.cik, fact.taxonomy, fact.concept, fact.unit,
                     fact.start.isoformat() if fact.start else None, fact.end.isoformat(), fact.filed.isoformat(),
                     fact.model_dump_json()) for fact in facts.values()])
                connection.execute('INSERT OR REPLACE INTO sources VALUES (?,?,?,?)',
                                   (ticker, cik, revision, 'partial' if rejected else 'complete'))
        return {'ticker': ticker, 'cik': cik, 'facts': len(facts), 'rejected': rejected,
                'status': 'partial' if rejected else 'complete', 'revision': revision}

    def source(self, ticker):
        if not self.path.exists():
            return None
        try:
            with self._read() as connection:
                row = connection.execute('SELECT cik,revision,status FROM sources WHERE ticker=?', (normalize_ticker(ticker),)).fetchone()
        except sqlite3.OperationalError:
            return None
        return {'cik': row[0], 'revision': row[1], 'status': row[2]} if row else None

    @contextmanager
    def _read(self):
        connection = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        connection.execute('PRAGMA query_only=ON')
        try:
            yield connection
        finally:
            connection.close()

    def _rows(self, cik, concepts, end, as_of, unit, exact=True):
        if not self.path.exists():
            return []
        placeholders = ','.join('?' for _ in concepts)
        # Only the operator and placeholder count are generated internally; every
        # company, date, unit and concept is a bound SQL parameter.
        operator = '=' if exact else '<='
        with self._read() as connection:
            rows = connection.execute(
                f"SELECT payload FROM facts WHERE cik=? AND taxonomy='us-gaap' AND concept IN ({placeholders}) AND unit=? AND end{operator}? AND filed<=? ORDER BY filed DESC LIMIT 5001",
                (cik, *concepts, unit, end.isoformat(), as_of.isoformat())).fetchall()
        if len(rows) > 5000:
            raise ValueError('Fact candidate bound exceeded')
        return [FinancialFact.model_validate_json(row[0]) for row in rows]

    def metric(self, request):
        request = request if isinstance(request, FinancialRequest) else FinancialRequest.model_validate(request)
        source = self.source(request.ticker)
        base = {'ticker': request.ticker, 'metric': request.metric, 'period_end': request.period_end.isoformat(),
                'as_of': request.as_of.isoformat(), 'definition': DEFINITIONS.get(request.metric, 'Entity-wide US GAAP disclosed fact.'),
                'source_status': source['status'] if source else 'missing'}
        if source is None:
            return {**base, **unknown('Company facts are not ingested.')}
        with localcontext() as context:
            context.prec = 34
            try:
                result = self._calculate(source['cik'], request)
            except (ValueError, ArithmeticError):
                result = unknown('Stored fact contexts exceed query bounds or cannot be reconciled.')
        return {**base, **result}

    def _value(self, cik, metric, request):
        unit = request.currency + '/shares' if metric == 'eps' else request.currency
        rows = self._rows(cik, CONCEPTS[metric], request.period_end, request.as_of, unit)
        period = 'instant' if metric.startswith('debt_') or metric == 'short_term_borrowings' else request.period
        candidates = [row for row in rows if period_matches(row, period)]
        chosen, reason = choose(candidates, CONCEPTS[metric])
        if chosen:
            result = fact_result(chosen)
            revised = [row for row in candidates if row.concept == chosen.concept and row.start == chosen.start
                       and row.end == chosen.end and row.value != chosen.value and row.filed < chosen.filed]
            result['revised_from_prior_disclosure'] = bool(revised)
            result['prior_disclosures'] = [row.model_dump(mode='json') for row in revised]
            return result
        if candidates or period != 'quarter' or metric == 'eps':
            return unknown(reason or 'No matching fact, unit or actual period context.', evidence=candidates)
        # Quarterly cash-flow disclosures commonly supply YTD. Derive only from
        # compatible cumulative contexts, never from fiscal labels or EPS deltas.
        cumulative = [row for row in rows if row.start and 110 < (row.end - row.start).days + 1 <= 400]
        current, reason = choose(cumulative, CONCEPTS[metric])
        if not current:
            return unknown(reason or 'No standalone quarter or compatible YTD context.')
        prior_rows = self._rows(cik, (current.concept,), request.period_end, request.as_of, unit, exact=False)
        prior_rows = [row for row in prior_rows if row.start == current.start and 70 <= (current.end - row.end).days <= 110]
        if not prior_rows:
            return unknown('Quarter requires a compatible preceding YTD baseline.')
        prior_end = min({row.end for row in prior_rows}, key=lambda end: abs((current.end - end).days - 91))
        prior, reason = choose([row for row in prior_rows if row.end == prior_end], (current.concept,))
        if not prior or prior.filed > current.filed:
            return unknown(reason or 'Prior YTD was restated after the current YTD; reconciliation unavailable.')
        value = current.value - prior.value
        if metric == 'capex' and value < 0:
            return unknown('Negative PP&E payments cannot be silently sign-normalized.')
        return derived(value, unit, prior.end + timedelta(days=1), current.end, [current, prior],
                       'current YTD minus prior YTD', ['Same concept, currency and fiscal-year start; uses latest disclosed contexts available as of query date.'])

    def _calculate(self, cik, request):
        metric = request.metric
        if metric in CONCEPTS:
            result = self._value(cik, metric, request)
            if metric == 'capex' and result['value'] is not None and Decimal(result['value']) < 0:
                return unknown('Negative PP&E payments cannot be silently sign-normalized.')
            return result
        if metric == 'debt':
            parts = [self._value(cik, key, request) for key in ('debt_current', 'debt_noncurrent', 'short_term_borrowings')]
            if any(part['value'] is None or Decimal(part['value']) < 0 for part in parts):
                return unknown('All debt components must be disclosed, same-date, nonnegative values.',
                               evidence=[row for part in parts for row in part['evidence']])
            return combine(parts, sum(Decimal(part['value']) for part in parts), request.currency, 'current long-term debt + noncurrent long-term debt + short-term borrowings')
        if metric in ('operating_margin', 'free_cash_flow'):
            names = ('operating_income', 'revenue') if metric == 'operating_margin' else ('operating_cash_flow', 'capex')
            parts = [self._value(cik, name, request) for name in names]
            if not comparable(parts):
                return unknown('Calculation inputs are missing or have noncomparable dates/units.',
                               evidence=[row for part in parts for row in part['evidence']])
            first, second = [Decimal(part['value']) for part in parts]
            if metric == 'operating_margin':
                if second <= 0:
                    return unknown('Revenue denominator must be positive.')
                return combine(parts, first / second, 'pure', 'operating income / revenue')
            if second < 0:
                return unknown('CAPEX payments must be a nonnegative cash outflow.')
            return combine(parts, first - second, request.currency, 'operating cash flow - PP&E payments')
        current = self._value(cik, 'revenue', request)
        if current['value'] is None:
            return unknown('Current revenue unavailable.')
        prior_end = request.prior_period_end
        if prior_end is None:
            rows = self._rows(cik, CONCEPTS['revenue'], request.period_end, request.as_of, request.currency, exact=False)
            annual_gap = request.comparison == 'yoy' or request.period == 'annual'
            lower, upper, target = (330, 400, 365) if annual_gap else (70, 110, 91)
            ends = {row.end for row in rows if lower <= (request.period_end - row.end).days <= upper and period_matches(row, request.period)}
            prior_end = min(ends, key=lambda end: (abs((request.period_end - end).days - target), end)) if ends else None
        if prior_end is None:
            return unknown('Comparable prior revenue period unavailable.')
        prior_request = request.model_copy(update={'period_end': prior_end})
        prior = self._value(cik, 'revenue', prior_request)
        if prior['value'] is None or Decimal(prior['value']) <= 0:
            return unknown('Prior revenue is unavailable or not a positive denominator.')
        current_days, prior_days = duration(current), duration(prior)
        if abs(current_days - prior_days) > 14 or {row['concept'] for row in current['evidence']} != {row['concept'] for row in prior['evidence']}:
            return unknown('Prior/current revenue durations or concept definitions differ.')
        return derived((Decimal(current['value']) - Decimal(prior['value'])) / Decimal(prior['value']),
                       'pure', date.fromisoformat(current['start']), request.period_end,
                       current['evidence'] + prior['evidence'], '(current revenue - prior revenue) / prior revenue',
                       ['Actual reporting periods and concept definitions matched; no currency conversion.'],
                       prior_period_end=prior_end.isoformat())


def period_matches(fact, period):
    if period == 'instant':
        return fact.start is None
    if fact.start is None:
        return False
    days = (fact.end - fact.start).days + 1
    return 70 <= days <= 110 if period == 'quarter' else 330 <= days <= 400


def choose(rows, concepts):
    if not rows:
        return None, None
    groups = {}
    for row in rows:
        if row.form not in ('10-Q', '10-Q/A', '10-K', '10-K/A'):
            continue
        key = (row.concept, row.start, row.end, row.unit)
        # Companyfacts supplies a filing date, not an acceptance timestamp. Two
        # different values disclosed the same day cannot be ordered by accession.
        rank = row.filed
        if key not in groups or rank > groups[key][0]:
            groups[key] = (rank, [row])
        elif rank == groups[key][0]:
            groups[key][1].append(row)
    selected = []
    for _, same_context in groups.values():
        if len({row.value for row in same_context}) != 1:
            return None, 'Conflicting values in the same filing context.'
        selected.append(same_context[0])
    if not selected:
        return None, 'No supported filing form.'
    if len({(row.start, row.end, row.unit, row.value) for row in selected}) != 1:
        return None, 'Conflicting mapped concepts or ambiguous duration contexts.'
    return min(selected, key=lambda row: concepts.index(row.concept)), None


def fact_result(fact):
    return {'status': 'supported', 'value': str(fact.value), 'unit': fact.unit,
            'start': fact.start.isoformat() if fact.start else None, 'end': fact.end.isoformat(),
            'method': 'disclosed SEC company fact', 'assumptions': [], 'evidence': [fact.model_dump(mode='json')]}


def unknown(reason, evidence=None):
    return {'status': 'unknown', 'value': None, 'unit': None, 'start': None, 'end': None,
            'reason': reason, 'evidence': [row.model_dump(mode='json') if isinstance(row, FinancialFact) else row
                                         for row in evidence or []], 'assumptions': []}


def derived(value, unit, start, end, evidence, method, assumptions=None, **extra):
    rows = [row.model_dump(mode='json') if isinstance(row, FinancialFact) else row for row in evidence]
    return {'status': 'derived', 'value': str(value), 'unit': unit,
            'start': start.isoformat() if start else None, 'end': end.isoformat(),
            'method': method, 'assumptions': assumptions or [],
            'evidence': list({row['evidence_id']: row for row in rows}.values()), **extra}


def comparable(parts):
    return all(part['value'] is not None for part in parts) and len({(part['start'], part['end'], part['unit']) for part in parts}) == 1


def duration(result):
    return (date.fromisoformat(result['end']) - date.fromisoformat(result['start'])).days + 1


def combine(parts, value, unit, method):
    return derived(value, unit, date.fromisoformat(parts[0]['start']) if parts[0]['start'] else None,
                   date.fromisoformat(parts[0]['end']), [row for part in parts for row in part['evidence']], method,
                   [item for part in parts for item in part['assumptions']])


def refresh_facts(ticker, refresh=False):
    ticker = normalize_ticker(ticker)
    sec = SECClient(os.getenv('SEC_USER_AGENT', ''))
    cik = sec.ticker_to_cik(ticker)
    entry = remember('company_facts_v1', {'cik': cik}, lambda: sec.company_facts(cik),
                     ttl=settings.financial_ttl, refresh=refresh)
    store = FactStore()
    with key_lock(f'facts_refresh_{cik}.json'):
        source = store.source(ticker)
        if source and source['cik'] == cik and source['revision'] == entry['revision']:
            return {**source, 'ticker': ticker, 'cached': True}
        return {**store.ingest(entry['value'], ticker, expected_cik=cik), 'cached': False}


def financial_metric(request, refresh=False):
    request = request if isinstance(request, FinancialRequest) else FinancialRequest.model_validate(request)
    refresh_facts(request.ticker, refresh)
    return FactStore().metric(request)
