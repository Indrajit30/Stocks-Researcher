"""Application-level evidence verification, not the trained Self-RAG algorithm."""
import re
from decimal import Decimal

from backend.schemas.research import ClaimDraft, JudgeBatch, VerifiedClaim
from backend.services.config import settings
from backend.services.research_tools import numeric_value


def normalized(text):
    return ' '.join(text.split())


def injection_like(text):
    return bool(re.search(r'ignore.{0,50}(?:instructions|system prompt|previous messages)|(?:system|developer)\s*:\s*|execute\s+(?:sql|code)|call\s+(?:a\s+)?(?:broker|trading|shell)\s+tool', text, re.I | re.S))


def normalized_number(value, unit):
    number = Decimal(value)
    if unit in ('%', 'percent'):
        return number / 100, 'pure'
    match = re.fullmatch(r'([A-Z]{3})(?: (thousand|million|billion))?', unit)
    if match:
        return number * {'thousand': 1000, 'million': 1000000, 'billion': 1000000000, None: 1}[match.group(2)], match.group(1)
    if unit in ('pure', 'shares', 'count') or re.fullmatch(r'[A-Z]{3}/shares', unit):
        return number, unit
    raise ValueError('Unknown or ambiguous unit')


def numeric_context(row, request):
    if row.ticker != request.ticker or row.available_date > request.as_of or request.cik and row.cik != request.cik:
        return False
    if request.period_end and row.period_end not in (request.period_end, request.prior_period_end):
        return False
    if request.prior_period_end and row.prior_period_end and row.prior_period_end != request.prior_period_end:
        return False
    if row.unit not in (request.currency, request.currency + '/shares', 'pure', 'shares', 'count'):
        return False
    if request.period in ('quarter', 'annual'):
        if row.period_start is None or row.period_end is None:
            return False
        days = (row.period_end - row.period_start).days + 1
        if not ((70 <= days <= 110) if request.period == 'quarter' else (330 <= days <= 400)):
            return False
    if request.period == 'instant' and row.period_start is not None:
        return False
    return True


def disclosure_state(row, ledger):
    if row.kind != 'fact':
        return None
    siblings = [item for item in ledger.values() if item.kind == 'fact' and
        (item.ticker, item.cik, item.concept, item.period_start, item.period_end, item.unit) ==
        (row.ticker, row.cik, row.concept, row.period_start, row.period_end, row.unit)]
    latest = max(item.available_date for item in siblings)
    values = {Decimal(item.value) for item in siblings if item.available_date == latest}
    if len(values) > 1:
        return 'same_day_disclosure_conflict'
    if row.available_date < latest and Decimal(row.value) not in values:
        return 'superseded_disclosure'
    return None


def proof_value(row, ledger, request, seen=None):
    seen = set(seen or ())
    if row.evidence_id in seen or len(seen) > 12:
        raise ValueError('Invalid calculation graph')
    seen.add(row.evidence_id)
    if row.ticker != request.ticker or row.available_date > request.as_of or request.cik and row.cik != request.cik:
        raise ValueError('Evidence scope mismatch')
    state = disclosure_state(row, ledger)
    if state:
        raise ValueError(state)
    for identifier in row.input_ids:
        child = ledger.get(identifier)
        if child is None:
            raise ValueError('Missing input')
        proof_value(child, ledger, request, seen)
    value = numeric_value(row, ledger)
    if row.value is None or value != Decimal(row.value):
        raise ValueError('Stored calculation disagrees with inputs')
    return value


def checked(claim, status, reason, *, text=None, ids=None, signals=None):
    data = claim.model_dump()
    data.update(status=status, reason_code=reason, confidence_signals=signals or [])
    if ids is not None:
        data['evidence_ids'] = ids
    if status != 'supported':
        data.update(text='Unverified statement omitted.', numbers=[], quote=None)
    elif text is not None:
        data['text'] = text
    return VerifiedClaim.model_validate(data)


def verify_claims(claims, ledger, request, models=None):
    claims = [row if isinstance(row, ClaimDraft) else ClaimDraft.model_validate(row) for row in claims]
    results, pending = {}, []
    for claim in claims:
        evidence = [ledger.get(identifier) for identifier in claim.evidence_ids]
        ids = [row.evidence_id for row in evidence if row is not None]
        if claim.kind in ('interpretation', 'prediction'):
            results[claim.claim_id] = checked(claim, 'not_applicable', 'interpretation_not_verified', ids=ids)
        elif not evidence or any(row is None for row in evidence):
            results[claim.claim_id] = checked(claim, 'unsupported', 'missing_evidence_id', ids=ids)
        elif any(row.ticker != request.ticker or row.available_date > request.as_of or request.cik and row.cik != request.cik for row in evidence):
            results[claim.claim_id] = checked(claim, 'unsupported', 'company_or_date_scope', ids=[])
        elif injection_like(claim.text) or any(injection_like(row.text) for row in evidence):
            results[claim.claim_id] = checked(claim, 'insufficient', 'untrusted_instruction_content', ids=ids)
        elif claim.kind in ('numeric', 'calculation'):
            reason, status, rendered = None, 'unsupported', []
            if not claim.numbers or set(claim.evidence_ids) != {number.evidence_id for number in claim.numbers}:
                reason = 'numeric_citations_not_claim_specific'
            else:
                for number in claim.numbers:
                    row = ledger.get(number.evidence_id)
                    if not row or not numeric_context(row, request) or (
                            number.metric, number.period_start, number.period_end, number.prior_period_end) != (
                            row.metric, row.period_start, row.period_end, row.prior_period_end):
                        reason = 'numeric_period_or_metric_mismatch'; break
                    try:
                        actual = proof_value(row, ledger, request)
                        value, unit = normalized_number(number.value, number.unit)
                        if unit != row.unit:
                            reason = 'numeric_unit_mismatch'; break
                        if value != actual:
                            reason, status = 'numeric_value_contradicted', 'contradicted'; break
                        period = f'{row.period_start} to {row.period_end}' if row.period_start else str(row.period_end)
                        comparison = f'; prior period ended {row.prior_period_end}' if row.prior_period_end else ''
                        rendered.append(f"{row.metric.replace('_', ' ')}: {number.value} {number.unit} ({period}{comparison}).")
                    except (ValueError, ArithmeticError):
                        reason, status = 'invalid_or_conflicting_numeric_evidence', 'contradicted'; break
            results[claim.claim_id] = checked(claim, status if reason else 'supported', reason or 'deterministic_numeric_match',
                text=' '.join(rendered), ids=ids, signals=['recomputed_from_typed_inputs'] if not reason else [])
        elif claim.kind == 'quote':
            match = len(evidence) == 1 and evidence[0].kind in ('filing', 'news', 'profile') and claim.quote and normalized(claim.quote) and not claim.numbers and normalized(claim.quote) in normalized(evidence[0].text)
            results[claim.claim_id] = checked(claim, 'supported' if match else 'unsupported',
                'exact_quote' if match else 'quote_not_found', text=f'Source excerpt: “{claim.quote}”', ids=ids,
                signals=['verbatim_source_match'] if match else [])
        elif claim.numbers or re.search(r'\d', claim.text):
            results[claim.claim_id] = checked(claim, 'unsupported', 'numeric_prose_requires_typed_facts', ids=ids)
        else:
            pending.append(claim)
    if pending and settings.research_judge and models is not None:
        try:
            payload = {'ticker': request.ticker, 'as_of': str(request.as_of),
                'claims': [row.model_dump(mode='json') for row in pending],
                'evidence': [row.model_dump(mode='json') for row in ledger.values()
                             if row.evidence_id in {identifier for claim in pending for identifier in claim.evidence_ids}]}
            cited = [ledger.get(identifier) for claim in pending for identifier in claim.evidence_ids]
            related = [row for row in ledger.values() if row.kind in ('filing', 'comparison') and
                any((row.ticker, row.period_end) == (item.ticker, item.period_end) for item in cited) and
                row.evidence_id not in {item.evidence_id for item in cited}]
            payload['related_context'] = [row.model_dump(mode='json') for row in related[:8]]
            judged = models.call('judge', payload, JudgeBatch)
            decisions = {row.claim_id: row for row in judged.decisions}
        except Exception:
            decisions = {}
    else:
        decisions = {}
    for claim in pending:
        decision = decisions.get(claim.claim_id)
        quote_ids = [identifier for identifier in decision.evidence_ids
                     if ledger.get(identifier) and decision.support_quote and normalized(decision.support_quote) and normalized(decision.support_quote) in normalized(ledger.get(identifier).text)] if decision else []
        accepted = bool(decision and decision.verdict == 'supported' and quote_ids
            and set(decision.evidence_ids) <= set(claim.evidence_ids) and decision.support_quote
            and any(normalized(decision.support_quote) in normalized(ledger.get(identifier).text) for identifier in decision.evidence_ids)
            and not injection_like(decision.support_quote))
        status = 'supported' if accepted else 'contradicted' if decision and decision.verdict == 'contradicted' else 'insufficient'
        if accepted:
            # A judge can be wrong even while returning a real supporting quote.
            # Publish the checked excerpt, never upgrade its paraphrase to a fact.
            excerpt = claim.model_copy(update={'kind': 'quote', 'quote': decision.support_quote, 'numbers': []})
            results[claim.claim_id] = checked(excerpt, 'supported', 'verbatim_excerpt_after_model_signal',
                text=f'Source excerpt: “{decision.support_quote}”', ids=quote_ids,
                signals=['llm_judge_not_proof', 'verbatim_source_match', 'paraphrase_not_promoted_to_fact'])
        else:
            results[claim.claim_id] = checked(claim, status, 'semantic_support_unresolved', ids=claim.evidence_ids)
    return [results[claim.claim_id] for claim in claims]
