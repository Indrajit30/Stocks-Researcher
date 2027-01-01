"""Render stored, verified research only; PDF export never reruns research."""
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer


def build_research_pdf(response):
    response = response.model_dump(mode='json') if hasattr(response, 'model_dump') else response
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, title=f"{response['ticker']} research", author='Stocks Researcher')
    styles = getSampleStyleSheet()
    flow = [Paragraph(escape(f"{response['ticker']} — research and source evidence"), styles['Title']),
            Paragraph(escape(f"As of {response['as_of']} | Status: {response['status']}"), styles['Normal']), Spacer(1, 12)]
    ledger = {row['evidence_id']: row for row in response['evidence']}
    for claim in response['claims']:
        if claim['status'] != 'supported':
            continue
        flow.extend([Paragraph(escape(claim['claim_id'] + ': ' + claim['text']), styles['Heading3']),
                     Paragraph(escape('Check: ' + claim['reason_code']), styles['Normal'])])
        refs, seen = list(claim['evidence_ids']), set()
        while refs and len(seen) < 32:
            identifier = refs.pop(0)
            if identifier in seen:
                continue
            seen.add(identifier)
            row = ledger.get(identifier)
            if row is None:
                continue
            refs.extend(row.get('input_ids', []))
            label = f"{identifier} | available {row['available_date']} | period {row.get('period_start')} to {row.get('period_end')}"
            flow.append(Paragraph(escape(label), styles['Normal']))
            url = escape(row['source_url'], quote=True)
            flow.append(Paragraph(f'<link href="{url}" color="blue">{url}</link>', styles['Normal']))
            if row.get('filing_url'):
                filing_url = escape(row['filing_url'], quote=True)
                flow.append(Paragraph(f'<link href="{filing_url}" color="blue">Filing: {filing_url}</link>', styles['Normal']))
            flow.append(Paragraph(escape((row.get('text') or '')[:320]), styles['Normal']))
        flow.append(Spacer(1, 10))
    if not any(claim['status'] == 'supported' for claim in response['claims']):
        flow.append(Paragraph(escape(response['answer']), styles['Normal']))
    if any(claim['status'] != 'supported' for claim in response['claims']):
        flow.append(Paragraph('Unverified statements were omitted.', styles['Normal']))
    flow.append(Paragraph('Numeric checks validate source inputs and calculation references. Qualitative model entailment is a fallible signal, not proof; review the cited sources.', styles['Normal']))
    document.build(flow)
    return buffer.getvalue()
