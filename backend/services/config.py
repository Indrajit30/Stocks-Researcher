"""Environment-only configuration; model and retrieval defaults match v1."""
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / '.env')


@dataclass(frozen=True)
class Settings:
    model: str = os.getenv('OPENAI_MODEL', 'gpt-4o-mini')
    embedding_model: str = os.getenv('EMBEDDING_MODEL', 'text-embedding-3-small')
    embedding_dimensions: int = int(os.getenv('EMBEDDING_DIMENSIONS', '1536'))
    workers: int = int(os.getenv('REPORT_WORKERS', '8'))
    max_reports: int = int(os.getenv('MAX_ACTIVE_REPORTS', '4'))
    deadline: float = float(os.getenv('REPORT_TIMEOUT_SECONDS', '180'))
    provider_timeout: float = float(os.getenv('PROVIDER_TIMEOUT_SECONDS', '20'))
    retries: int = int(os.getenv('PROVIDER_RETRIES', '1'))
    max_calls: int = int(os.getenv('REPORT_MAX_MODEL_CALLS', '24'))
    max_tool_calls: int = int(os.getenv('REPORT_MAX_TOOL_CALLS', '40'))
    max_tokens: int = int(os.getenv('REPORT_MAX_TOKENS', '1000000'))
    max_output_tokens: int = int(os.getenv('LLM_MAX_OUTPUT_TOKENS', '4096'))
    max_cost: float = float(os.getenv('REPORT_MAX_COST_USD', '0.25'))
    min_interval: float = float(os.getenv('PROVIDER_MIN_INTERVAL', '0.15'))
    news_ttl: int = int(os.getenv('NEWS_TTL_SECONDS', '1800'))
    financial_ttl: int = int(os.getenv('FINANCIAL_TTL_SECONDS', '3600'))
    profile_ttl: int = int(os.getenv('PROFILE_TTL_SECONDS', '86400'))
    filing_check_ttl: int = int(os.getenv('FILING_CHECK_TTL_SECONDS', '300'))
    report_ttl: int = int(os.getenv('REPORT_TTL_SECONDS', '21600'))
    retrieval_mode: str = os.getenv('RETRIEVAL_MODE', 'dense')
    retrieval_candidates: int = int(os.getenv('RETRIEVAL_CANDIDATES', '20'))
    retrieval_max_tokens: int = int(os.getenv('RETRIEVAL_MAX_TOKENS', '24000'))
    reranker_path: str = os.getenv('RERANKER_LOCAL_PATH', '')
    reranker_revision: str = os.getenv('RERANKER_REVISION', '')
    rerank_reports: bool = os.getenv('RERANK_REPORTS', 'false').lower() == 'true'
    history_limit: int = int(os.getenv('FILING_HISTORY_LIMIT', '8'))
    history_archives: int = int(os.getenv('FILING_HISTORY_ARCHIVES', '2'))
    research_enabled: bool = os.getenv('RESEARCH_ENABLED', 'true').lower() == 'true'
    research_llm_planner: bool = os.getenv('RESEARCH_LLM_PLANNER', 'true').lower() == 'true'
    research_judge: bool = os.getenv('RESEARCH_LLM_JUDGE', 'true').lower() == 'true'
    research_exact_cache: bool = os.getenv('RESEARCH_EXACT_CACHE', 'false').lower() == 'true'
    verify_reports: bool = os.getenv('REPORT_VERIFY_CLAIMS', 'false').lower() == 'true'
    model_fast: str = os.getenv('MODEL_FAST', os.getenv('OPENAI_MODEL', 'gpt-4o-mini'))
    model_balanced: str = os.getenv('MODEL_BALANCED', os.getenv('OPENAI_MODEL', 'gpt-4o-mini'))
    model_strong: str = os.getenv('MODEL_STRONG', '')
    research_fanout: int = int(os.getenv('RESEARCH_MAX_FANOUT', str(min(4, int(os.getenv('REPORT_WORKERS', '8'))))))
    prompt_version: str = 'v1'
    schema_version: str = 'phase1-v1'
    parser_version: str = 'tables-sections-v2'
    chunk_version: str = '4000-400-tables-v2'

    def __post_init__(self):
        positive = ('embedding_dimensions', 'workers', 'max_reports', 'deadline',
                    'provider_timeout', 'max_calls', 'max_tool_calls', 'max_tokens', 'max_output_tokens', 'max_cost',
                    'news_ttl', 'financial_ttl', 'profile_ttl', 'filing_check_ttl', 'report_ttl')
        if any(getattr(self, name) <= 0 for name in positive) or not 0 <= self.retries <= 3 or self.min_interval < 0:
            raise ValueError('Invalid report limits or TTL configuration')
        if any(not math.isfinite(getattr(self, name)) for name in ('deadline', 'provider_timeout', 'max_cost', 'min_interval')):
            raise ValueError('Report limits must be finite')
        if self.workers > 64 or self.max_reports > 16:
            raise ValueError('Report worker limits exceed local safety bounds')
        if (self.retrieval_mode not in ('dense', 'hybrid') or not 1 <= self.retrieval_candidates <= 40
                or not 1 <= self.history_limit <= 16 or not 0 <= self.history_archives <= 4
                or not 1000 <= self.retrieval_max_tokens <= 64000):
            raise ValueError('Invalid retrieval or history limits')
        if not 1 <= self.research_fanout <= min(8, self.workers):
            raise ValueError('Invalid research fan-out')


settings = Settings()


def pricing_table():
    path = Path(os.getenv('MODEL_PRICING_FILE', str(ROOT / 'backend/model_pricing.json')))
    table = json.loads(path.read_text())
    if not table.get('version'):
        raise ValueError('Pricing table needs a version')
    for rates in table['models'].values():
        if any(not math.isfinite(rates[key]) or rates[key] < 0 for key in ('input', 'cached_input', 'output')):
            raise ValueError('Pricing rates must be finite and nonnegative')
    return table
