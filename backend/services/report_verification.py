"""Optional conservative verification of the fixed report; no planner or graph."""
from datetime import date

from backend.schemas.research import ClaimDraft, ResearchEvidence, ResearchRequest
from backend.services.research_models import ResearchModels
from backend.services.research_tools import EvidenceLedger
from backend.services.verification import verify_claims


def verify_report(report):
    request = ResearchRequest(ticker=report['ticker'], question='Verify the fixed report against its provided filing evidence.',
                              as_of=date.fromisoformat(report['asof']))
    ledger = EvidenceLedger(request)
    for row in report.get('evidence', []):
        ledger.add(ResearchEvidence(evidence_id=row['evidence_id'], kind='filing', ticker=report['ticker'], cik=row.get('cik'),
            source_url=row['source_url'], accession_number=row.get('accession_number'), available_date=row['filing_date'],
            accepted_at=row.get('accepted_at'),
            period_end=row.get('period_end'), text=row['text'], chunk_id=row['chunk_id'], index_id=row.get('index_id'), locator=row.get('locator')))
    by_chunk = {row.chunk_id: row.evidence_id for row in ledger.values()}
    bindings, drafts = {}, []

    def add(container, key, citations, target):
        if len(drafts) >= 99:
            container[key] = 'Unverified statement omitted (verification bound reached).'
            return
        identifier = f'c{len(drafts) + 1}'
        refs = list(dict.fromkeys(citation.get('evidence_id') or by_chunk.get(citation.get('chunk_id')) for citation in citations))
        refs = [ref for ref in refs if ref in {row.evidence_id for row in ledger.values()}][:8]
        drafts.append(ClaimDraft(claim_id=identifier, kind='fact', text=str(container[key])[:1600], evidence_ids=refs))
        bindings[identifier] = (container, key, target)

    for i, section in enumerate(report.get('sections', [])):
        for j in range(len(section.get('bullets', []))):
            add(section['bullets'], j, section.get('citations', []), f'sections.{i}.bullets.{j}')
    for group in ('business', 'swot'):
        for name, block in (report.get(group) or {}).items():
            for j in range(len(block.get('bullets', []))):
                add(block['bullets'], j, block.get('citations', []), f'{group}.{name}.bullets.{j}')
    for group in ('one_page_summary', 'capex_financing'):
        block = report.get(group) or {}
        keys = ('bullets',) if group == 'one_page_summary' else ('capex_investment_bullets', 'financing_and_capital_allocation')
        for name in keys:
            for j, bullet in enumerate(block.get(name, [])):
                add(bullet, 'text', bullet.get('citations', []), f'{group}.{name}.{j}')
    models, verified = ResearchModels(), []
    for offset in range(0, len(drafts), 24):
        verified.extend(verify_claims(drafts[offset:offset + 24], ledger, request, models))
    for claim in verified:
        container, key, target = bindings[claim.claim_id]
        container[key] = claim.text
        claim.target = target
        if isinstance(container, dict):
            container['verification_status'] = claim.status
            container['claim_id'] = claim.claim_id
            container['citations'] = [citation(ledger.get(identifier)) for identifier in claim.evidence_ids] if claim.status == 'supported' else []
    for i, section in enumerate(report.get('sections', [])):
        refs = list(dict.fromkeys(identifier for claim in verified if claim.status == 'supported' and
                    claim.target.startswith(f'sections.{i}.') for identifier in claim.evidence_ids))
        section['citations'] = [citation(ledger.get(identifier)) for identifier in refs]
    for group in ('business', 'swot'):
        for name, block in (report.get(group) or {}).items():
            refs = list(dict.fromkeys(identifier for claim in verified if claim.status == 'supported' and
                claim.target.startswith(f'{group}.{name}.') for identifier in claim.evidence_ids))
            block['citations'] = [citation(ledger.get(identifier)) for identifier in refs]
    # Existing FMP metrics have no complete typed period/unit ledger in this report
    # contract. A verified view must not present them as numerically established.
    report['metrics'] = {key: None for key in report.get('metrics', {})}
    if report.get('company', {}).get('market_cap') is not None:
        report['company']['market_cap'] = None
    count = sum(claim.status == 'supported' for claim in verified)
    report['claims'] = [claim.model_dump(mode='json') for claim in verified]
    report['verification'] = {'enabled': True, 'status': 'complete' if count == len(verified) else 'partial',
                              'supported': count, 'checked': len(verified), 'metrics_status': 'unverified_removed',
                              'method': 'deterministic_gates_and_model_entailment_signal'}
    if count != len(verified) or report.get('metrics'):
        report['status'] = 'partial'
        report['_errors'].append({'step': 'claim_verification', 'error_type': 'UnverifiedClaims',
                                  'message': 'Unverified statements and metrics were omitted from the verified report.'})
    return report


def citation(row):
    return {'chunk_id': row.chunk_id or row.evidence_id, 'evidence_id': row.evidence_id,
            'section': row.locator or 'source', 'source_url': row.source_url, 'url': row.source_url,
            'filing_date': row.available_date.isoformat(), 'accession_number': row.accession_number}
