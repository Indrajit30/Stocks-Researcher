"""Local MCP requests use the existing company/financial/evidence scope rules."""
from datetime import date
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from backend.schemas.evidence import FilingSearchRequest
from backend.schemas.financial import FinancialRequest, Metric
from backend.schemas.research import ResearchEvidence, StrictModel
from backend.services.cache import normalize_ticker


class ProfileRequest(StrictModel):
    ticker: str
    as_of: date = Field(default_factory=date.today)

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)

    @model_validator(mode='after')
    def dates_valid(self):
        if self.as_of > date.today():
            raise ValueError('Future as-of date')
        return self


class MetricsRequest(ProfileRequest):
    metrics: list[Metric] = Field(min_length=1, max_length=4)
    period: Literal['quarter', 'annual', 'instant']
    period_end: date
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')

    @model_validator(mode='after')
    def metrics_valid(self):
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError('Duplicate metrics')
        for metric in self.metrics:
            FinancialRequest(ticker=self.ticker, metric=metric, period=self.period,
                             period_end=self.period_end, as_of=self.as_of, currency=self.currency)
        return self


class CompanyPeriod(StrictModel):
    ticker: str
    period_end: date

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)


class ComparisonRequest(StrictModel):
    companies: list[CompanyPeriod] = Field(min_length=2, max_length=4)
    metrics: list[Metric] = Field(min_length=1, max_length=3)
    period: Literal['quarter', 'annual', 'instant']
    as_of: date = Field(default_factory=date.today)
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')

    @model_validator(mode='after')
    def scope_valid(self):
        if len({row.ticker for row in self.companies}) != len(self.companies):
            raise ValueError('Duplicate company')
        for row in self.companies:
            MetricsRequest(ticker=row.ticker, metrics=self.metrics, period=self.period,
                           period_end=row.period_end, as_of=self.as_of, currency=self.currency)
        return self


class RiskRequest(ProfileRequest):
    period_end: date | None = None
    question: str = Field(default='What financial risks and liquidity uncertainties are disclosed in the filing?', min_length=3, max_length=1000)
    generate: bool = False

    @model_validator(mode='after')
    def scope_valid(self):
        FilingSearchRequest(ticker=self.ticker, as_of=self.as_of, period_end=self.period_end, question=self.question)
        return self


class EquityRequest(StrictModel):
    ticker: str
    report_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    generate: bool = False

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)

    @model_validator(mode='after')
    def intent_valid(self):
        if self.report_id and self.generate:
            raise ValueError('Choose a stored snapshot or generation')
        return self


class MetricResult(StrictModel):
    ticker: str
    metric: Metric
    period: str
    as_of: date
    status: Literal['supported', 'unknown', 'error']
    value: str | None = None
    unit: str | None = None
    period_start: date | None = None
    period_end: date
    definition: str
    evidence_ids: list[str] = Field(default_factory=list)
    evidence: list[ResearchEvidence] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ToolResult(StrictModel):
    schema_version: str = 'local-mcp-v1'
    request_id: str
    tool: str
    status: Literal['complete', 'partial', 'unknown', 'error', 'disabled', 'busy', 'abstained', 'clarification_required']
    # Legacy report and research response schemas are preserved inside this envelope.
    data: dict[str, Any] | None = None
    error_type: str | None = None
    message: str | None = None
    telemetry: dict[str, Any] = Field(default_factory=dict)
