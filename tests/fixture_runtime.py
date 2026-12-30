"""Deterministic provider doubles. No network or genuine financial data."""
import hashlib
import json
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

HTML = (Path(__file__).parent / 'fixtures/filing.html').read_text()


class FixtureRuntime:
    def __init__(self, delay=0.02):
        self.delay = delay
        self.counts = Counter()
        self.lock = threading.Lock()
        self.patches = []
        self.client = NS(chat=NS(completions=NS(create=self.chat)),
                         embeddings=NS(create=self.embed))

    def tick(self, name):
        with self.lock:
            self.counts[name] += 1
        time.sleep(self.delay)

    def chat(self, **kwargs):
        self.tick('llm_calls')
        user = kwargs['messages'][-1]['content']
        try:
            data = json.loads(user)
        except json.JSONDecodeError:
            data = {}
        if 'retrieved_chunks' in data:
            cid = data['retrieved_chunks'][0]['chunk_id'] if data['retrieved_chunks'] else 'item_2_0'
            bullet = {'label': 'Fixture', 'text': 'Synthetic investments funded by cash flow.',
                      'citations': [{'chunk_id': cid}]}
            answer = json.dumps({'capex_investment_bullets': [bullet],
                                 'financing_and_capital_allocation': [bullet], 'missing': []})
        elif 'rag_sections' in data:
            self.counts['executive_calls'] += 1
            answer = json.dumps({'as_of': data['as_of'], 'bullets': [
                {'label': f'Fixture {i}', 'text': 'Synthetic fixture summary; not real company data.',
                 'citations': []} for i in range(8)], 'notes': 'Synthetic fixture'})
        else:
            answer = '- Synthetic fixture statement.\n- Not disclosed in this filing.'
        return NS(model=kwargs.get('model'), choices=[NS(message=NS(content=answer))],
                  usage=NS(prompt_tokens=1000, completion_tokens=100,
                           prompt_tokens_details=NS(cached_tokens=0)))

    def embed(self, **kwargs):
        self.tick('embedding_requests')
        texts = kwargs['input']
        self.counts['embedded_texts'] += len(texts)
        vectors = []
        for i, text in enumerate(texts):
            digest = hashlib.sha256(text.encode()).digest()
            vectors.append(NS(index=i, embedding=[(v + 1) / 256 for v in digest[:8]]))
        return NS(data=vectors, usage=NS(prompt_tokens=100 * len(texts)))

    def fmp(self, _client, path, params=None):
        self.tick('fmp_calls')
        if path == 'profile':
            return [{'companyName': 'Synthetic Company', 'sector': 'Fixture', 'marketCap': 1000000}]
        if path == 'income-statement':
            return [{'calendarYear': '2025', 'revenue': 110, 'operatingIncome': 22, 'ebitda': 30},
                    {'calendarYear': '2024', 'revenue': 100}]
        if path == 'balance-sheet-statement':
            return [{'totalDebt': 20, 'cashAndCashEquivalents': 8}]
        return [{}]

    def metadata(self, _client, ticker, form_type='10-Q'):
        self.tick('sec_metadata_checks')
        return {'cik': '0000000001', 'form': '10-Q', 'filing_date': '2025-11-01',
                'accession_number': '0000000001-25-000001', 'primary_document': 'fixture.htm',
                'report_date': '2025-09-30'}

    def http(self, *args, **kwargs):
        self.tick('http_calls')
        response = NS(ok=True, status_code=200, text=HTML, headers={})
        response.raise_for_status = lambda: None
        response.json = lambda: {'status': 'ok', 'articles': [{
            'title': 'Microsoft Apple Nvidia synthetic fixture news', 'description': 'Fixture only',
            'publishedAt': '2025-11-02T00:00:00Z', 'url': 'https://example.test/fixture',
            'source': {'name': 'Fixture'}}]}
        return response

    def __enter__(self):
        from backend.services.fmp_client import FMPClient
        from backend.services.sec_client import SECClient
        runtime = self
        self.patches = [patch('openai.OpenAI', return_value=self.client),
                        patch.object(FMPClient, 'get', lambda client, *a, **k: runtime.fmp(client, *a, **k)),
                        patch.object(SECClient, 'latest_filing', lambda client, *a, **k: runtime.metadata(client, *a, **k)),
                        patch('requests.get', side_effect=self.http),
                        patch('requests.Session.request', side_effect=self.http)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *args):
        for p in reversed(self.patches):
            p.stop()
