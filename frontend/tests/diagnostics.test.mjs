import test from 'node:test';
import assert from 'node:assert/strict';
import { explainReportError } from '../src/lib/diagnostics.ts';

test('FMP plan restrictions explain the missing metrics and next step', () => {
  const explanation = explainReportError({ step: 'financial_snapshot', error_type: 'HTTPError', http_status: 402 });
  assert.equal(explanation.title, 'Financial statements');
  assert.match(explanation.explanation, /FMP requires a subscription/);
  assert.match(explanation.impact, /financial metrics are missing/);
});

test('old errors with no status do not invent a subscription or key problem', () => {
  const explanation = explainReportError({ step: 'financial_snapshot', error_type: 'HTTPError' });
  assert.match(explanation.explanation, /exact cause was not recorded/);
  assert.doesNotMatch(explanation.explanation, /subscription|API key/);
});

test('timeout, authorization, rate and server failures have distinct advice', () => {
  for (const [http_status, expected] of [[403, /denied access/], [429, /request allowance/], [504, /too long/], [503, /temporary problem/]]) {
    assert.match(explainReportError({ step: 'news', error_type: 'HTTPError', http_status }).explanation, expected);
  }
  assert.match(explainReportError({ step: 'rag_2', error_type: 'BudgetExceeded' }).explanation, /time or usage limit/);
});
