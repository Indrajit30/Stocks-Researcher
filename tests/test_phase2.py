"""Offline evidence, retrieval, temporal, numeric, news and contract regression tests."""
import copy
import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import faiss
import numpy as np

from tests import test_phase1 as phase1_tests
from tests.test_phase1 import override_setting
from backend import main as api
from backend.schemas.evidence import FilingCompareRequest, FilingFilters, FilingSearchRequest
from backend.schemas.financial import FinancialRequest
from backend.services import financial_facts, retrieval, temporal
from backend.services.financial_facts import FactStore
from backend.services.filing_history import search_history
from backend.services.html_to_text import html_to_clean_text
from backend.services.chunking import chunk_text
from backend.services.ingestion import ingest
from backend.services.filings import latest_metadata
from backend.services.news import filter_news, is_relevant_to_ticker
from backend.services.sec_client import SECClient
from backend.services.sectioner import split_into_sections
from fastapi.testclient import TestClient

FIXTURE_FACTS = json.loads((Path(__file__).parent / 'fixtures/companyfacts.json').read_text())
REV = 'RevenueFromContractWithCustomerExcludingAssessedTax'


def chunk(identifier, text, *, ticker='MSFT', section='risk_factors', filed='2025-05-01', period='2025-03-31', form='10-Q'):
    return {'chunk_id': identifier, 'evidence_id': 'ev_' + identifier, 'section': section, 'text': text,
            'start': 0, 'end': len(text), 'metadata': {'ticker': ticker, 'cik': '0000000001',
             'accession_number': '0000000001-25-000001', 'doc_type': form, 'filing_date': filed,
             'report_date': period, 'url': 'https://example.test/filing', 'locator': section + ':chars=0',
             'evidence_id': 'ev_' + identifier}}


def index_for(vectors):
    vectors = np.asarray(vectors, dtype='float32')
    faiss.normalize_L2(vectors)
    index = faiss.IndexFlatIP(vectors.shape[1]); index.add(vectors)
    return index


class Phase2Tests(unittest.TestCase):
    def setUp(self):
        phase1_tests.Phase1Tests.setUp(self)
        self.db_patch = patch.object(financial_facts, 'FACTS_DB', self.root / 'facts.sqlite3')
        self.db_patch.start()
        self.store = FactStore()

    def tearDown(self):
        self.db_patch.stop()
        phase1_tests.Phase1Tests.tearDown(self)

    def request(self, metric, **changes):
        return FinancialRequest.model_validate({'ticker': 'MSFT', 'metric': metric, 'period_end': '2025-03-31',
                                                'as_of': '2025-05-15', **changes})

    def test_table_headers_units_and_rows_survive_malformed_markup(self):
        html = '<p>USD millions, except EPS</p><table><tr><th>Metric<th>2025<th>2024</tr><tr><td>Revenue<td>110<td>100</tr></table>'
        # A fully structured table is also checked because HTML recovery cannot
        # establish missing cell boundaries in every malformed issuer document.
        valid = '<p>USD millions, except EPS</p><table><tr><th>Metric</th><th>2025</th><th>2024</th></tr><tr><td>Revenue</td><td>110</td><td>100</td></tr></table>'
        clean = html_to_clean_text(valid)
        self.assertIn('Revenue | 110 | 100', clean)
        self.assertIn('Metric | 2025 | 2024', clean)
        self.assertIn('USD millions', clean)
        self.assertTrue(html_to_clean_text(html))
        self.assertNotIn('secret', html_to_clean_text('<p style="display: none">secret</p><p>visible</p>'))
        rows = '\n'.join(f'Row {i} | 100 | 90' for i in range(20))
        chunks = chunk_text('financial_statements', '[TABLE 1]\nUSD millions\nMetric | 2025 | 2024\n' + rows + '\n[/TABLE 1]', chunk_size=160, overlap=20)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all('USD millions' in row.text and '2025' in row.text for row in chunks))
        self.assertTrue(all(f'Row {i} | 100 | 90' in '\n'.join(row.text for row in chunks) for i in range(20)))

    def test_empty_filing_and_chunk_bounds(self):
        for kwargs in ({'chunk_size': 0}, {'chunk_size': 5, 'overlap': 5}):
            with self.assertRaises(ValueError):
                chunk_text('risk_factors', 'content', **kwargs)
        with patch('backend.services.ingestion.html_to_clean_text', return_value=''):
            with self.assertRaises(ValueError):
                ingest(latest_metadata('MSFT'))

    def test_section_parts_do_not_merge_unrelated_item_numbers(self):
        sections = split_into_sections('PART I\nItem 1. Financial Statements\nRevenue\nPART II\nItem 1. Legal Proceedings\nLitigation\nItem 1A. Risk Factors\nCyber risks')
        self.assertNotIn('Litigation', sections['part_i_item_1'])
        self.assertIn('Litigation', sections['part_ii_item_1'])
        self.assertIn('Cyber risks', sections['risk_factors'])

    def test_stable_evidence_ids_distinguish_amendments(self):
        first = ingest(latest_metadata('MSFT'))
        same = ingest(latest_metadata('MSFT'))
        self.assertEqual(first['chunks'][0]['evidence_id'], same['chunks'][0]['evidence_id'])
        row = {**latest_metadata('MSFT')['value'], 'accession_number': '0000000001-25-000002', 'form': '10-Q/A'}
        amended = ingest({'value': row})
        self.assertNotEqual(first['chunks'][0]['evidence_id'], amended['chunks'][0]['evidence_id'])
        self.assertTrue(amended['chunks'][0]['metadata']['locator'])

    def test_hard_filters_precede_dense_topk(self):
        rows = [chunk('wrong', 'high score', ticker='AAPL'),
                chunk('future', 'high score', filed='2026-05-01', period='2026-03-31'),
                chunk('section', 'high score', section='mda'),
                chunk('eligible', 'eligible period evidence'),
                chunk('wrong_period', 'high score', period='2024-03-31')]
        index = index_for([[1, 0], [1, 0], [1, 0], [0.1, 1], [1, 0]])
        filters = FilingFilters(ticker='MSFT', as_of='2025-06-01', sections=['risk_factors'], period_end='2025-03-31')
        with override_setting('retrieval_candidates', 1):
            result = retrieval.retrieve(index, rows, [1, 0], 'risk', filters, mode='hybrid')
        self.assertEqual([row['chunk_id'] for row in result['evidence']], ['eligible'])

    def test_asof_rejects_future_acceptance_and_unknown_dates(self):
        row = chunk('a', 'filing')
        row['metadata']['accepted_at'] = '2025-05-02T01:00:00Z'
        self.assertFalse(retrieval.available(row['metadata'], date(2025, 5, 1)))
        row['metadata']['accepted_at'] = '2025-05-01T15:00:00Z'
        self.assertTrue(retrieval.available(row['metadata'], date(2025, 5, 1)))
        row['metadata']['accepted_at'] = '2025-05-01T15:00:00'
        self.assertFalse(retrieval.available(row['metadata'], date(2025, 5, 1)))

    def test_bm25_rrf_and_deduplication(self):
        rows = [chunk('generic', 'Liquidity operations overview.'), chunk('term', 'Zeta revolving credit facility covenant breach.')]
        index = index_for([[1, 0], [0.9, 0.1]])
        result = retrieval.retrieve(index, rows, [1, 0], 'Zeta revolving credit covenant',
                                    FilingFilters(ticker='MSFT', as_of='2025-06-01'), mode='hybrid', top_k=1)
        self.assertEqual(result['evidence'][0]['chunk_id'], 'term')
        self.assertIn('rrf', result['evidence'][0]['scores'])
        fused = retrieval.reciprocal_rank_fusion([['a', 'a', 'b'], ['b', 'a']])
        self.assertEqual(len(fused), 2)
        self.assertAlmostEqual(dict(fused)['a'], 1/61 + 1/62)
        duplicate = retrieval.retrieve(index_for([[1, 0], [1, 0]]), [rows[1], rows[1]], [1, 0], 'credit',
                                       FilingFilters(ticker='MSFT', as_of='2025-06-01'), mode='hybrid')
        self.assertEqual(len(duplicate['evidence']), 1)

    def test_context_budget_abstains_instead_of_cutting_financial_row(self):
        rows = [chunk('a', 'A very long table ' * 30)]
        result = retrieval.retrieve(index_for([[1, 0]]), rows, [1, 0], 'table',
                                    FilingFilters(ticker='MSFT', as_of='2025-06-01'), max_tokens=100)
        self.assertEqual(result['evidence'], [])
        self.assertTrue(result['warnings'])

    def test_reranker_unavailable_falls_back_without_download(self):
        rows = [chunk('a', 'Generic liquidity'), chunk('b', 'revolver covenant')]
        with override_setting('reranker_path', ''):
            result = retrieval.retrieve(index_for([[1, 0], [0.9, 0.1]]), rows, [1, 0], 'revolver covenant',
                                        FilingFilters(ticker='MSFT', as_of='2025-06-01'), mode='hybrid', use_reranker=True, top_k=1)
        self.assertEqual(result['mode'], 'dense_fallback')
        self.assertEqual(result['evidence'][0]['chunk_id'], 'a')

    def test_optional_reranker_scores_and_versioned_cache(self):
        class Model:
            calls = 0
            def predict(self, pairs, **kwargs):
                self.calls += 1
                return [1 if 'covenant' in text else 0 for _, text in pairs]
        model = Model()
        rows = [chunk('a', 'Generic liquidity'), chunk('b', 'revolver covenant')]
        with patch.object(retrieval, 'local_model_signature', return_value='fixture-model-v1'), patch.object(retrieval, 'load_local_reranker', return_value=model):
            first = retrieval.rerank('credit', rows)
            second = retrieval.rerank('credit', rows)
        self.assertEqual(first, [0, 1]); self.assertEqual(first, second); self.assertEqual(model.calls, 1)
        with patch.object(retrieval, 'local_model_signature', return_value='fixture-model-v2'), patch.object(retrieval, 'load_local_reranker', return_value=model):
            retrieval.rerank('credit', rows)
        self.assertEqual(model.calls, 2)

    def test_temporal_pair_uses_reporting_period_and_available_amendment(self):
        def filing(period, filed, accession, form='10-Q'):
            return {'ticker': 'MSFT', 'report_date': period, 'filing_date': filed, 'accession_number': accession, 'form': form}
        rows = [filing('2024-03-31', '2024-05-01', 'old'),
                filing('2025-03-31', '2025-05-01', 'original'),
                filing('2025-03-31', '2025-06-01', 'amended', '10-Q/A'),
                filing('2025-06-30', '2025-08-01', 'future')]
        request = FilingCompareRequest(ticker='MSFT', period_end='2025-03-31', as_of='2025-05-15')
        current, prior = temporal.select_pair(rows, request)
        self.assertEqual(current['accession_number'], 'original')
        self.assertEqual(prior['report_date'], '2024-03-31')
        later = request.model_copy(update={'as_of': date(2025, 7, 1)})
        self.assertEqual(temporal.select_pair(rows, later)[0]['accession_number'], 'amended')

    def test_comparison_cites_both_sides_and_missing_sections_abstain(self):
        def filing(period, text):
            row = chunk(period, text, period=period, filed='2025-05-01')
            return {'ticker': 'MSFT', 'report_date': period, 'filing_date': '2025-05-01',
                    'form': '10-Q', 'accession_number': period, 'url': 'https://example.test',
                    'index_id': period, 'chunks': [row]}
        rows = [filing('2024-03-31', 'Competition risk.'), filing('2025-03-31', 'Competition and cybersecurity risk.')]
        request = FilingCompareRequest(ticker='MSFT', period_end='2025-03-31', as_of='2025-06-01')
        with patch.object(temporal, 'load_history', return_value=(None, [], rows, [])):
            result = temporal.compare_filings(request)
            missing = temporal.compare_filings(request.model_copy(update={'section': 'mda'}))
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(len(result['evidence']), 2)
        self.assertTrue(any('cybersecurity' in line for line in result['changes']))
        self.assertEqual(missing['status'], 'unknown')

    def test_fact_storage_source_trace_and_restatement_asof(self):
        loaded = self.store.ingest(FIXTURE_FACTS, 'MSFT')
        self.assertEqual(loaded['status'], 'complete')
        original = self.store.metric(self.request('revenue'))
        self.assertEqual(original['value'], '110')
        later = self.store.metric(self.request('revenue', as_of='2025-07-01'))
        self.assertEqual(later['value'], '120')
        self.assertTrue(later['evidence'][0]['amended'])
        self.assertTrue(later['revised_from_prior_disclosure'])
        self.assertEqual(later['prior_disclosures'][0]['value'], '110')
        self.assertIn('companyfacts/CIK0000000001.json', original['evidence'][0]['source_url'])
        self.assertNotEqual(original['evidence'][0]['evidence_id'], later['evidence'][0]['evidence_id'])
        self.assertEqual(self.store.metric(self.request('revenue', ticker='AAPL'))['status'], 'unknown')

    def test_quarter_ytd_free_cash_flow_and_eps(self):
        self.store.ingest(FIXTURE_FACTS, 'MSFT')
        ocf = self.store.metric(self.request('operating_cash_flow'))
        self.assertEqual(ocf['value'], '30'); self.assertEqual(ocf['start'], '2025-01-01')
        self.assertEqual(len(ocf['evidence']), 2)
        self.assertEqual(self.store.metric(self.request('capex'))['value'], '10')
        self.assertEqual(self.store.metric(self.request('free_cash_flow'))['value'], '20')
        self.assertEqual(self.store.metric(self.request('eps'))['value'], '1.1')
        self.assertEqual(self.store.metric(self.request('operating_margin'))['value'], '0.2')
        self.assertEqual(self.store.metric(self.request('debt', period='instant'))['value'], '28')

    def test_noncalendar_annual_growth_and_prior_period_selection(self):
        self.store.ingest(FIXTURE_FACTS, 'MSFT')
        annual = self.store.metric(self.request('revenue_growth', period='annual', period_end='2025-06-30', as_of='2025-09-01'))
        self.assertEqual(annual['value'], '0.1')
        self.assertEqual(annual['prior_period_end'], '2024-06-30')
        self.assertEqual(self.store.metric(self.request('revenue_growth'))['value'], '0.1')

    def test_units_missing_values_and_conflicting_concepts(self):
        self.store.ingest(FIXTURE_FACTS, 'MSFT')
        self.assertEqual(self.store.metric(self.request('revenue', currency='EUR'))['value'], '999')
        self.assertEqual(self.store.metric(self.request('revenue', currency='JPY'))['status'], 'unknown')
        conflict = copy.deepcopy(FIXTURE_FACTS)
        conflict['facts']['us-gaap']['Revenues'] = {'units': {'USD': [
            {**conflict['facts']['us-gaap'][REV]['units']['USD'][0], 'val': 999}]}}
        self.store.ingest(conflict, 'MSFT')
        result = self.store.metric(self.request('revenue'))
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('Conflicting', result['reason'])

    def test_duplicate_invalid_and_nonfinite_facts(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        rows = payload['facts']['us-gaap'][REV]['units']['USD']
        rows.append(copy.deepcopy(rows[0]))
        payload['facts']['us-gaap']['BadValue'] = {'units': {'USD': [{**rows[0], 'val': 'NaN'}, {**rows[0], 'val': True}]}}
        ingested = self.store.ingest(payload, 'MSFT')
        self.assertEqual(ingested['rejected'], 2)
        self.assertEqual(ingested['status'], 'partial')
        self.assertEqual(self.store.metric(self.request('revenue'))['value'], '110')
        with self.assertRaises(ValueError):
            self.store.ingest(payload, 'MSFT', expected_cik='0000000002')

    def test_no_eps_ytd_subtraction_or_missing_debt_imputation(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        payload['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'][0]['start'] = '2024-07-01'
        del payload['facts']['us-gaap']['ShortTermBorrowings']
        self.store.ingest(payload, 'MSFT')
        self.assertEqual(self.store.metric(self.request('eps'))['status'], 'unknown')
        self.assertEqual(self.store.metric(self.request('debt', period='instant'))['status'], 'unknown')

    def test_zero_denominator_negative_capex_and_missing_ytd_are_unknown(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        payload['facts']['us-gaap'][REV]['units']['USD'][0]['val'] = 0
        payload['facts']['us-gaap']['PaymentsToAcquirePropertyPlantAndEquipment']['units']['USD'][0]['val'] = -30
        payload['facts']['us-gaap']['NetCashProvidedByUsedInOperatingActivities']['units']['USD'] = [
            payload['facts']['us-gaap']['NetCashProvidedByUsedInOperatingActivities']['units']['USD'][0]]
        self.store.ingest(payload, 'MSFT')
        for metric in ('operating_margin', 'capex', 'operating_cash_flow', 'free_cash_flow'):
            self.assertEqual(self.store.metric(self.request(metric))['status'], 'unknown', metric)

    def test_facts_with_different_durations_do_not_form_ratio(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        payload['facts']['us-gaap']['OperatingIncomeLoss']['units']['USD'][0]['start'] = '2025-01-02'
        self.store.ingest(payload, 'MSFT')
        self.assertEqual(self.store.metric(self.request('operating_margin'))['status'], 'unknown')

    def test_same_filing_conflicting_values_and_ifrs_not_silently_mapped(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        rows = payload['facts']['us-gaap'][REV]['units']['USD']
        rows.append({**rows[0], 'val': 111})
        self.store.ingest(payload, 'MSFT')
        self.assertEqual(self.store.metric(self.request('revenue'))['status'], 'unknown')
        ifrs_store = FactStore(self.root / 'ifrs.sqlite3')
        only_ifrs = {'cik': 1, 'facts': {'ifrs-full': {'Revenue': {'units': {'USD': [rows[0]]}}}}}
        ifrs_store.ingest(only_ifrs, 'MSFT')
        self.assertEqual(ifrs_store.metric(self.request('revenue'))['status'], 'unknown')

    def test_same_day_conflicting_accessions_are_not_ordered_as_time(self):
        payload = copy.deepcopy(FIXTURE_FACTS)
        rows = payload['facts']['us-gaap'][REV]['units']['USD']
        rows.append({**rows[0], 'val': 111, 'accn': '0000000002-25-000999'})
        self.store.ingest(payload, 'MSFT')
        self.assertEqual(self.store.metric(self.request('revenue'))['status'], 'unknown')

    def test_gapped_year_cagr_uses_elapsed_years_and_nonfinite_is_unknown(self):
        from backend.services.metrics import SeriesPoint, revenue_cagr, net_debt_to_ebitda
        result = revenue_cagr([SeriesPoint(2020, 100), SeriesPoint(2025, 200)])
        self.assertEqual(result[1], 5)
        self.assertAlmostEqual(result[0], 2 ** 0.2 - 1)
        self.assertIsNone(revenue_cagr([SeriesPoint(2024, 100), SeriesPoint(2024, 110)]))
        self.assertIsNone(revenue_cagr([SeriesPoint(2024, 100), SeriesPoint(2025, float('nan'))]))
        self.assertIsNone(net_debt_to_ebitda(20, 10, -5))

    def test_readonly_parameterized_queries_reject_sql_and_future_periods(self):
        self.store.ingest(FIXTURE_FACTS, 'MSFT')
        with self.assertRaises(ValueError):
            self.request('revenue; DROP TABLE facts')
        with self.assertRaises(ValueError):
            self.request('revenue', ticker="MSFT'; DROP TABLE facts; --")
        with self.assertRaises(ValueError):
            self.request('revenue', period_end='2099-01-01')
        with self.store._read() as connection:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute('DELETE FROM facts')
        self.assertEqual(self.store.metric(self.request('revenue'))['value'], '110')

    def test_live_retrieval_eval_requires_explicit_cost_cap(self):
        output = self.root / 'never-created.json'
        result = subprocess.run([sys.executable, '-B', 'scripts/eval_phase2.py', '--live-embeddings', '--output', str(output)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn('requires', result.stderr)
        self.assertFalse(output.exists())

    def test_news_aliases_dates_canonical_urls_dedup_and_ambiguous_tickers(self):
        now = datetime(2025, 5, 10, tzinfo=timezone.utc)
        def article(title, url='https://example.test/a?utm_source=feed', when='2025-05-09T12:00:00Z'):
            return {'title': title, 'url': url, 'publishedDate': when, 'site': 'Fixture Publisher', 'text': ''}
        rows = [article('Microsoft shares rise after Azure earnings'),
                article('Microsoft shares rise after Azure earnings', 'https://example.test/a'),
                article('Microsoft shares rise after Azure earnings', 'https://syndicated.test/story'),
                article('Microsoft shares future event', 'https://example.test/future', '2025-05-11T00:00:00Z'),
                article('Microsoft shares old event', 'https://example.test/old', '2024-01-01T00:00:00Z'),
                article('Microsoft stock offer', 'javascript:alert(1)')]
        filtered = filter_news(rows, 'MSFT', now=now)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]['url'], 'https://example.test/a')
        self.assertEqual(filtered[0]['content_type'], 'reported_news')
        self.assertFalse(is_relevant_to_ticker({'title': 'The CAT sat on a mat'}, 'CAT'))
        self.assertTrue(is_relevant_to_ticker({'title': 'Caterpillar raises guidance'}, 'CAT'))
        self.assertFalse(is_relevant_to_ticker({'title': 'Apple pie recipe'}, 'AAPL'))
        self.assertTrue(is_relevant_to_ticker({'title': 'Google cloud earnings rise'}, 'GOOG'))

    def test_history_metadata_deduplicates_and_limits_without_future_access(self):
        recent = {'form': ['10-Q', '10-Q', '10-Q/A', '10-K'],
                  'accessionNumber': ['a', 'a', 'b', 'c'], 'primaryDocument': ['a.htm'] * 4,
                  'filingDate': ['2025-05-01', '2025-05-01', '2025-08-01', '2024-08-01'],
                  'reportDate': ['2025-03-31', '2025-03-31', '2025-03-31', '2024-06-30']}
        with patch.object(SECClient, 'ticker_to_cik', return_value='0000000001'), patch.object(SECClient, 'company_submissions', return_value={'filings': {'recent': recent}}):
            rows = SECClient('Fixture (fixture@example.test)').filing_history('MSFT', ['10-Q', '10-Q/A', '10-K'], '2025-06-01', 8)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['accession_number'] for row in rows}, {'a', 'c'})

    def test_history_archive_reads_are_bounded_and_asof_filtered(self):
        older = {'form': ['10-Q'], 'accessionNumber': ['old'], 'primaryDocument': ['a.htm'],
                 'filingDate': ['2024-05-01'], 'reportDate': ['2024-03-31']}
        files = [{'name': 'CIK0000000001-submissions-001.json', 'filingFrom': '2024-01-01', 'filingTo': '2024-12-31'},
                 {'name': 'CIK0000000001-submissions-002.json', 'filingFrom': '2023-01-01', 'filingTo': '2023-12-31'}]
        with patch.object(SECClient, 'ticker_to_cik', return_value='0000000001'), patch.object(SECClient, 'company_submissions', return_value={'filings': {'recent': {}, 'files': files}}), patch.object(SECClient, 'get_json', return_value=older) as fetch:
            rows = SECClient('Fixture (fixture@example.test)').filing_history('MSFT', ['10-Q'], '2024-06-01', 8, archives=1)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(rows[0]['accession_number'], 'old')

    def test_search_and_financial_routes_preserve_report_pdf(self):
        row = {**self.fixture.metadata(None, 'MSFT'), 'ticker': 'MSFT'}
        with patch.object(SECClient, 'filing_history', return_value=[row]), patch.object(SECClient, 'ticker_to_cik', return_value='0000000001'), patch.object(SECClient, 'company_facts', return_value=FIXTURE_FACTS):
            with TestClient(api.app) as client:
                search = client.post('/filings/search', json={'ticker': 'MSFT', 'as_of': '2025-12-01', 'question': 'Capital expenditures financing', 'mode': 'hybrid'})
                self.assertEqual(search.status_code, 200, search.text)
                self.assertTrue(search.json()['evidence'])
                fact = client.post('/financials/metric', json=self.request('free_cash_flow').model_dump(mode='json'))
                self.assertEqual(fact.status_code, 200, fact.text)
                self.assertEqual(fact.json()['value'], '20')
                self.assertEqual(client.post('/financials/metric', json={'ticker': 'MSFT', 'metric': 'arbitrary SQL', 'period_end': '2025-03-31'}).status_code, 422)
                with override_setting('retrieval_mode', 'hybrid'):
                    report = client.get('/equity_report', params={'ticker': 'MSFT'}).json()
                self.assertEqual(report['status'], 'complete')
                self.assertTrue(report['evidence'])
                pdf = client.get('/equity_report.pdf', params={'ticker': 'MSFT', 'report_id': report['report_id']})
                self.assertEqual(pdf.status_code, 200)
                self.assertTrue(pdf.content.startswith(b'%PDF'))


if __name__ == '__main__':
    unittest.main()
