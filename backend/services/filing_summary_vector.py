"""Dense retrieval stages; the legacy single-question helper remains supported."""
from backend.services.cache import key_lock, load_cache, save_cache, versioned_key
from backend.services.config import settings
from backend.services.embeddings import EmbeddingsClient
from backend.services.llm import LLMClient
from backend.services.vector_index import build_or_load_index, search_index

SYSTEM_PROMPT = """
You are a financial analyst.
You MUST answer strictly using the provided excerpts.
If the excerpts do not contain the answer, say "Not disclosed in this filing."
Do NOT use outside knowledge.
"""


def embed_questions(questions):
    keys = [versioned_key('question_embedding', {'question': ' '.join(q.split()),
                            'model': settings.embedding_model, 'dimensions': settings.embedding_dimensions}) for q in questions]
    with key_lock('question_embedding_batch.json'):
        vectors = [load_cache(key) for key in keys]
        missing = [i for i, vector in enumerate(vectors) if vector is None]
        if missing:
            batch = EmbeddingsClient().embed_texts([questions[i] for i in missing])
            for i, vector in zip(missing, batch):
                vectors[i] = vector
                save_cache(keys[i], vector)
        return vectors


def retrieve_evidence(index, meta, query_embedding, source_url):
    retrieved = search_index(index, meta, query_embedding, top_k=6)
    by_id = {chunk['chunk_id']: chunk for chunk in meta}
    retrieved = [{**row, 'evidence_id': by_id[row['chunk_id']].get('evidence_id'),
                  'metadata': by_id[row['chunk_id']].get('metadata', {})} for row in retrieved]
    citations = [{'chunk_id': r['chunk_id'], 'section': r['section'], 'score': r['score'],
                  'source_url': source_url, 'evidence_id': r.get('evidence_id'),
                  'accession_number': r['metadata'].get('accession_number'),
                  'filing_date': r['metadata'].get('filing_date'),
                  'period_end': r['metadata'].get('report_date')} for r in retrieved]
    return retrieved, citations


def generate_answer(question, retrieved, citations):
    if not retrieved:
        return {'answer': 'Not disclosed in this filing.', 'citations': []}
    context_blocks = [f"[{r['chunk_id']}]\n{r['text']}" for r in retrieved]
    user_prompt = f"""
Question:
{question}

SEC Filing Excerpts:
{chr(10).join(context_blocks)}

Answer in 6–10 bullet points.
Prefer numeric facts when available.
"""
    return {'answer': LLMClient().summarize(SYSTEM_PROMPT, user_prompt), 'citations': citations}


def summarize_filing_vector(ticker, form, filing_date, chunks, question, source_url, force_reindex=False):
    index, meta = build_or_load_index(ticker, form, filing_date, chunks, force_rebuild=force_reindex)
    retrieved, citations = retrieve_evidence(index, meta, embed_questions([question])[0], source_url)
    return generate_answer(question, retrieved, citations)
