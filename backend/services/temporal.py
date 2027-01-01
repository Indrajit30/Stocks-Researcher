"""Comparable filing selection and bounded, cited textual changes, without a judge."""
import difflib
from datetime import date

from backend.schemas.evidence import FilingCompareRequest
from backend.services.filing_history import load_history
from backend.services.retrieval import available


def select_pair(filings, request):
    request = request if isinstance(request, FilingCompareRequest) else FilingCompareRequest.model_validate(request)
    periods = {}
    for row in filings:
        if row.get('ticker') != request.ticker or row['form'].removesuffix('/A') != request.form or not available(row, request.as_of):
            continue
        if not row.get('report_date'):
            continue
        key = row['report_date']
        if key not in periods or (row['filing_date'], row['accession_number']) > (
                periods[key]['filing_date'], periods[key]['accession_number']):
            periods[key] = row
    current = periods.get(request.period_end.isoformat())
    if current is None:
        return None, None
    prior = []
    for end, row in periods.items():
        gap = (request.period_end - date.fromisoformat(end)).days
        lower, upper = (330, 400) if request.comparison == 'yoy' or request.form == '10-K' else (70, 110)
        if lower <= gap <= upper:
            prior.append((abs(gap - (365 if lower == 330 else 91)), end, row))
    return current, sorted(prior, key=lambda item: (item[0], item[1]))[0][2] if prior else None


def compare_filings(request):
    request = request if isinstance(request, FilingCompareRequest) else FilingCompareRequest.model_validate(request)
    _, _, filings, errors = load_history(request.ticker, request.as_of,
                                         [request.form, request.form + '/A'], request.history_limit)
    current, prior = select_pair(filings, request)
    base = {'ticker': request.ticker, 'as_of': request.as_of.isoformat(), 'section': request.section,
            'comparison': request.comparison, 'errors': errors, 'interpretation': 'Textual changes only; no substantive financial inference.',
            'comparability': 'Same base form and reporting-end proximity; fiscal calendar transitions are not inferred.'}
    if current is None or prior is None:
        return {**base, 'status': 'unknown', 'reason': 'Comparable current/prior filing not available within the bounded history.', 'changes': [], 'evidence': []}

    def section(row):
        chunks = [chunk for chunk in row['chunks'] if chunk['section'] == request.section]
        # De-overlap exact adjacent characters; repeated table headings are retained
        # as disclosed context. Limit the diff input/output independently.
        text, end = '', 0
        for chunk in sorted(chunks, key=lambda item: item['start']):
            overlap = max(0, end - chunk['start'])
            text += '\n' + chunk['text'][overlap:]
            end = max(end, chunk['end'])
        # Prefer the exact parsed section over overlapping/repeated table chunks.
        text = row.get('sections', {}).get(request.section, text)
        citations = [{'evidence_id': chunk['evidence_id'], 'chunk_id': chunk['chunk_id'],
                      'index_id': row['index_id'], 'source_url': row['url'],
                      'filing_date': row['filing_date'], 'period_end': row['report_date'],
                      'accession_number': row['accession_number'], 'form': row['form']} for chunk in chunks]
        return text, citations
    previous_text, previous_cites = section(prior)
    current_text, current_cites = section(current)
    if not previous_text.strip() or not current_text.strip():
        return {**base, 'status': 'unknown', 'reason': 'Requested section is missing in one filing.', 'changes': [], 'evidence': previous_cites + current_cites}
    before = previous_text[:64000].splitlines()[:2000]
    after = current_text[:64000].splitlines()[:2000]
    changes = list(difflib.unified_diff(before, after, fromfile=prior['report_date'], tofile=current['report_date'], lineterm=''))
    truncated = len(changes) > 200 or len(previous_text) > 64000 or len(current_text) > 64000 or len(previous_text.splitlines()) > 2000 or len(current_text.splitlines()) > 2000
    return {**base, 'status': 'partial' if errors or truncated else 'complete', 'changes': changes[:200],
            'truncated': truncated, 'evidence': previous_cites + current_cites,
            'prior': {key: prior[key] for key in ('report_date', 'filing_date', 'accession_number', 'url')},
            'current': {key: current[key] for key in ('report_date', 'filing_date', 'accession_number', 'url')}}
