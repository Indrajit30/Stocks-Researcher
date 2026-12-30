"""Public research contracts contain plans/results, never hidden model reasoning."""
import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.schemas.evidence import FilingCompareRequest, FilingSearchRequest
from backend.schemas.financial import FinancialRequest, Metric
from backend.services.cache import normalize_ticker


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class ResearchLimits(StrictModel):
    timeout_seconds: float | None = Field(default=None, gt=0, le=180)
    max_model_calls: int | None = Field(default=None, ge=0, le=12)
    max_tool_calls: int | None = Field(default=None, ge=0, le=12)
    max_tokens: int | None = Field(default=None, ge=1, le=500000)
    max_cost_usd: float | None = Field(default=None, gt=0, le=0.25)
    max_corrections: int | None = Field(default=None, ge=0, le=2)


class ResearchRequest(StrictModel):
    ticker: str | None = None
    cik: str | None = Field(default=None, pattern=r'^\d{10}$')
    company_name: str | None = Field(default=None, min_length=1, max_length=150)
    question: str = Field(min_length=3, max_length=2000)
    as_of: date = Field(default_factory=date.today)
    mode: Literal['standard', 'deep'] = 'standard'
    metric: Metric | None = None
    period: Literal['quarter', 'annual', 'instant'] | None = None
    period_end: date | None = None
    prior_period_end: date | None = None
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')
    limits: ResearchLimits = Field(default_factory=ResearchLimits)

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value) if value else None

    @field_validator('question', mode='before')
    @classmethod
    def question_valid(cls, value):
        if not isinstance(value, str) or not re.search(r'\w', value):
            raise ValueError('A research question is required')
        return value.strip()

    @model_validator(mode='after')
    def dates_valid(self):
        if self.as_of > date.today() or self.period_end and self.period_end > self.as_of:
            raise ValueError('Future dates are not supported')
        if self.prior_period_end and (not self.period_end or self.prior_period_end >= self.period_end):
            raise ValueError('Prior period must precede current period')
        return self


class ProfileArgs(StrictModel):
    ticker: str
    as_of: date

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)


class NewsArgs(ProfileArgs):
    date_from: date
    date_to: date

    @model_validator(mode='after')
    def window_valid(self):
        if not self.date_from <= self.date_to <= self.as_of or (self.date_to - self.date_from).days >= 30:
            raise ValueError('Invalid news date window')
        return self


class CompareArgs(StrictModel):
    ticker: str
    metric: Metric
    period: Literal['quarter', 'annual', 'instant']
    period_end: date
    prior_period_end: date
    as_of: date
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)

    @model_validator(mode='after')
    def scope_valid(self):
        if self.prior_period_end >= self.period_end:
            raise ValueError('Invalid prior period')
        for end in (self.period_end, self.prior_period_end):
            FinancialRequest(ticker=self.ticker, metric=self.metric, period=self.period,
                             period_end=end, as_of=self.as_of, currency=self.currency)
        return self


class RatioArgs(StrictModel):
    numerator_task: str = Field(pattern=r'^t[1-9]\d?$')
    denominator_task: str = Field(pattern=r'^t[1-9]\d?$')


class TaskBase(StrictModel):
    task_id: str = Field(pattern=r'^t[1-9]\d?$')


class SearchTask(TaskBase):
    tool: Literal['search_filings']
    args: FilingSearchRequest


class FactTask(TaskBase):
    tool: Literal['get_financial_facts']
    args: FinancialRequest


class CompareTask(TaskBase):
    tool: Literal['compare_periods']
    args: CompareArgs


class RatioTask(TaskBase):
    tool: Literal['compute_ratio']
    args: RatioArgs


class NewsTask(TaskBase):
    tool: Literal['search_company_news']
    args: NewsArgs


class SectionTask(TaskBase):
    tool: Literal['compare_filing_sections']
    args: FilingCompareRequest


class ProfileTask(TaskBase):
    tool: Literal['get_company_profile']
    args: ProfileArgs


ResearchTask = Annotated[Union[SearchTask, FactTask, CompareTask, RatioTask, NewsTask, SectionTask, ProfileTask], Field(discriminator='tool')]


class ResearchPlan(StrictModel):
    tasks: list[ResearchTask] = Field(max_length=8)

    @model_validator(mode='after')
    def dependencies_valid(self):
        ids = set()
        for task in self.tasks:
            if task.task_id in ids:
                raise ValueError('Duplicate task identifier')
            if task.tool == 'compute_ratio' and not {task.args.numerator_task, task.args.denominator_task} <= ids:
                raise ValueError('Ratio dependencies must be earlier tasks')
            ids.add(task.task_id)
        return self


class ResearchEvidence(StrictModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, frozen=True)
    evidence_id: str = Field(min_length=1, max_length=100)
    kind: Literal['filing', 'fact', 'calculation', 'news', 'profile', 'comparison']
    ticker: str
    cik: str | None = Field(default=None, pattern=r'^\d{10}$')
    source_url: str
    filing_url: str | None = None
    accession_number: str | None = Field(default=None, pattern=r'^\d{10}-\d{2}-\d{6}$')
    available_date: date
    accepted_at: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    prior_period_end: date | None = None
    text: str = Field(default='', max_length=8000)
    value: str | None = Field(default=None, max_length=100)
    unit: str | None = Field(default=None, max_length=50)
    metric: str | None = Field(default=None, max_length=64)
    taxonomy: str | None = None
    concept: str | None = None
    method: Literal['disclosed', 'ratio', 'difference', 'sum', 'growth', 'context'] = 'context'
    input_ids: list[str] = Field(default_factory=list, max_length=16)
    chunk_id: str | None = None
    index_id: str | None = None
    locator: str | None = None

    @field_validator('source_url', 'filing_url')
    @classmethod
    def url_valid(cls, value):
        if value is None:
            return value
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Invalid evidence source')
        return value

    @field_validator('value')
    @classmethod
    def value_valid(cls, value):
        try:
            if value is not None and not Decimal(value).is_finite():
                raise ValueError('Nonfinite value')
        except ArithmeticError:
            raise ValueError('Invalid numeric value') from None
        return value


class ClaimNumber(StrictModel):
    evidence_id: str
    metric: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=100)
    unit: str = Field(min_length=1, max_length=50)
    period_start: date | None = None
    period_end: date | None = None
    prior_period_end: date | None = None

    @field_validator('value')
    @classmethod
    def finite(cls, value):
        try:
            if not Decimal(value).is_finite():
                raise ValueError('Invalid numeric claim')
        except ArithmeticError:
            raise ValueError('Invalid numeric claim') from None
        return value


class ClaimDraft(StrictModel):
    claim_id: str = Field(pattern=r'^c[1-9]\d?$')
    kind: Literal['fact', 'numeric', 'calculation', 'quote', 'interpretation', 'prediction']
    text: str = Field(min_length=1, max_length=1600)
    evidence_ids: list[str] = Field(max_length=8)
    numbers: list[ClaimNumber] = Field(default_factory=list, max_length=8)
    quote: str | None = Field(default=None, max_length=400)


class DraftAnswer(StrictModel):
    claims: list[ClaimDraft] = Field(max_length=12)

    @model_validator(mode='after')
    def ids_unique(self):
        if len({claim.claim_id for claim in self.claims}) != len(self.claims):
            raise ValueError('Duplicate claim identifier')
        return self


class JudgeDecision(StrictModel):
    claim_id: str
    verdict: Literal['supported', 'contradicted', 'insufficient']
    evidence_ids: list[str] = Field(max_length=4)
    support_quote: str | None = Field(default=None, max_length=400)


class JudgeBatch(StrictModel):
    decisions: list[JudgeDecision] = Field(max_length=24)

    @model_validator(mode='after')
    def ids_unique(self):
        if len({row.claim_id for row in self.decisions}) != len(self.decisions):
            raise ValueError('Duplicate judge decision')
        return self


class VerifiedClaim(ClaimDraft):
    status: Literal['supported', 'unsupported', 'contradicted', 'insufficient', 'not_applicable']
    reason_code: str
    confidence_signals: list[str] = Field(default_factory=list)
    target: str | None = None


class ToolStatus(StrictModel):
    task_id: str
    tool: str
    status: Literal['complete', 'partial', 'unknown', 'error']
    evidence_ids: list[str] = Field(default_factory=list)
    error_type: str | None = None
    message: str | None = None


class ResearchResponse(StrictModel):
    schema_version: str = 'research-v1'
    request_id: str
    research_id: str | None = None
    ticker: str | None
    as_of: date
    mode: str
    status: Literal['complete', 'partial', 'abstained', 'clarification_required']
    answer: str
    claims: list[VerifiedClaim] = Field(default_factory=list)
    evidence: list[ResearchEvidence] = Field(default_factory=list)
    tools: list[ToolStatus] = Field(default_factory=list)
    stages: list[str] = Field(default_factory=list)
    corrections: int = 0
    clarifications: list[str] = Field(default_factory=list)
    errors: list[dict[str, str]] = Field(default_factory=list)
    telemetry: dict = Field(default_factory=dict)
