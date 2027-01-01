"""Protocol test child: a private temp cache and fake sources, never real providers."""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(OPENAI_API_KEY='fixture', FMP_API_KEY='fixture', NEWS_API_KEY='fixture',
    SEC_USER_AGENT='Fixture (fixture@example.test)', EMBEDDING_DIMENSIONS='8', TELEMETRY_LOG='false', USAGE_LEDGER_ENABLED='false',
    OTEL_ENABLED='false', PROVIDER_MIN_INTERVAL='0', MCP_ENABLED='true', MCP_ALLOW_LIVE='false', MCP_ALLOW_GENERATION='false')


def main():
    from tests.fixture_runtime import FixtureRuntime
    from backend.mcp_server import create_server
    from backend.services import cache, financial_facts, vector_index
    from backend.services.financial_facts import FactStore
    from backend.services.mcp_gateway import MCPGateway, MCPPolicy
    with tempfile.TemporaryDirectory() as folder, FixtureRuntime(delay=0):
        root = Path(folder)
        facts = json.loads((ROOT / 'tests/fixtures/companyfacts.json').read_text())
        with patch.object(cache, 'CACHE_DIR', root / 'cache'), patch.object(financial_facts, 'FACTS_DB', root / 'facts.sqlite3'), patch.object(vector_index, 'INDEX_DIR', root / 'index'):
            FactStore().ingest(facts, 'MSFT')
            other = copy.deepcopy(facts); other['cik'] = 2
            for concept in other['facts']['us-gaap'].values():
                for entries in concept['units'].values():
                    for row in entries:
                        row['accn'] = row['accn'].replace('0000000001-', '0000000002-')
                        row['val'] *= 2
            FactStore().ingest(other, 'PEER')
            create_server(MCPGateway(MCPPolicy(enabled=True))).run(transport='stdio')


if __name__ == '__main__': main()
