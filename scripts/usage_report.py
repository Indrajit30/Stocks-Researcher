#!/usr/bin/env python3
"""Read private local token/spend estimates; never contacts a provider."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.services.usage_ledger import ledger_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=ledger_path())
    args = parser.parse_args()
    if not args.db.exists():
        print('No usage recorded yet.')
        return
    db = sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        models = [dict(row) for row in db.execute('''SELECT model, COUNT(*) AS calls,
            SUM(input_tokens) AS input_tokens, SUM(cached_input_tokens) AS cached_input_tokens,
            SUM(output_tokens) AS output_tokens, SUM(estimated_cost_usd) AS estimated_cost_usd,
            SUM(usage_status != 'provider') AS missing_usage_calls
            FROM usage_calls GROUP BY model ORDER BY model''')]
        totals = dict(db.execute('''SELECT COUNT(*) AS requests,
            COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd,
            COALESCE(SUM(reserved_cost_usd), 0) AS accounted_cost_bound_usd,
            COALESCE(SUM(reserved_calls - recorded_calls), 0) AS pending_or_interrupted_calls,
            COALESCE(SUM(NOT usage_complete), 0) AS incomplete_requests FROM usage_requests''').fetchone())
        print(json.dumps({'note': 'Estimated USD from versioned local prices; not account credit balance. Cached tokens are included in input tokens. When cache-write usage is omitted, new-model estimates conservatively price noncached input as 30-minute cache writes; see usage_call_details.cost_basis.',
                          'totals': totals, 'models': models}, indent=2))
    finally:
        db.close()


if __name__ == '__main__':
    main()
