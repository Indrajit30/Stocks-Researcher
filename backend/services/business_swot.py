# backend/services/business_swot.py
from __future__ import annotations

from typing import Dict, List, Any

from backend.services.retriever import retrieve_chunks
from backend.services.llm import LLMClient

SYSTEM = """
You are a financial analyst.
You MUST answer strictly using the provided excerpts.
If the excerpts do not contain the answer, say "Not disclosed in this filing."
Do NOT use outside knowledge.
Return clean bullet points only.
"""


def _ask_from_filing_chunks(
    chunks: List[Dict[str, Any]],
    question: str,
    source_url: str,
    top_k: int = 8,
) -> Dict[str, Any]:
    retr = retrieve_chunks(chunks, question, top_k=top_k)

    if not retr:
        return {"bullets": ["Not disclosed in this filing."], "citations": []}

    context_blocks = []
    citations = []
    for ch in retr:
        context_blocks.append(f"[{ch['chunk_id']}]\n{ch['text']}")
        citations.append(
            {
                "chunk_id": ch["chunk_id"],
                "section": ch["section"],
                "source_url": source_url,
                "evidence_id": ch.get('evidence_id'),
                "accession_number": ch.get('metadata', {}).get('accession_number'),
                "filing_date": ch.get('metadata', {}).get('filing_date'),
                "period_end": ch.get('metadata', {}).get('report_date'),
            }
        )

    user_prompt = f"""
Question:
{question}

SEC Filing Excerpts:
{chr(10).join(context_blocks)}

Answer in 5–8 bullet points.
"""

    llm = LLMClient()
    answer = llm.summarize(SYSTEM, user_prompt)

    # normalize answer into list of bullets (safe even if model returns plain text)
    bullets = []
    for line in (answer or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("-"):
            bullets.append(line[1:].strip())
        else:
            bullets.append(line)

    if not bullets:
        bullets = ["Not disclosed in this filing."]

    return {"bullets": bullets, "citations": citations}


BUSINESS_TASKS = {
    'segments': ("Describe the company's operating segments and how each generates revenue.", 10),
    'revenue_characteristics': ('Describe revenue characteristics: recurring/subscription vs transactional, and any seasonality or cyclicality.', 8),
    'geographies': ('Where does the company operate geographically? Mention key markets/regions if stated.', 8),
    'kpis': ('List the key performance indicators (KPIs) or operating metrics the company emphasizes.', 10),
    'strengths': ("From this filing, what are the company's strengths or competitive advantages?", 10),
    'weaknesses': ("From this filing, what are the company's weaknesses, constraints, or pressure points?", 10),
    'opportunities': ('From this filing, what opportunities or growth drivers are described (new investments, products, markets)?', 10),
    'threats': ('From this filing, what threats or major risks are highlighted (competition, regulation, cyber, macro, etc.)?', 12),
}


def build_business_and_swot(ticker, filing_chunks, source_url):
    # Compatibility entry point; report_workflow flattens these tasks into its pool.
    results = {name: _ask_from_filing_chunks(filing_chunks, question, source_url, top_k=k)
               for name, (question, k) in BUSINESS_TASKS.items()}
    return {'business': {key: results[key] for key in list(BUSINESS_TASKS)[:4]},
            'swot': {key: results[key] for key in list(BUSINESS_TASKS)[4:]}}
