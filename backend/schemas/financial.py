"""Typed facts and allowlisted calculations; no SQL or model-generated arithmetic."""
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.services.cache import normalize_ticker

Metric = Literal['revenue', 'operating_income', 'eps', 'operating_cash_flow', 'capex',
                 'free_cash_flow', 'operating_margin', 'debt', 'revenue_growth']


class CompanyRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ticker: str

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)


class FinancialRequest(CompanyRequest):
    metric: Metric
    period_end: date
    period: Literal['quarter', 'annual', 'instant'] = 'quarter'
    as_of: date = Field(default_factory=date.today)
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')
    comparison: Literal['yoy', 'previous'] = 'yoy'
    prior_period_end: date | None = None

    @model_validator(mode='after')
    def dates_valid(self):
        if self.as_of > date.today() or self.period_end > self.as_of:
            raise ValueError('Future as-of or period')
        if self.prior_period_end and self.prior_period_end >= self.period_end:
            raise ValueError('Prior period must precede current period')
        if self.prior_period_end:
            gap = (self.period_end - self.prior_period_end).days
            lower, upper = (330, 400) if self.comparison == 'yoy' or self.period == 'annual' else (70, 110)
            if not lower <= gap <= upper:
                raise ValueError('Prior period does not match requested comparison')
        if (self.metric == 'debt') != (self.period == 'instant'):
            raise ValueError('Debt requires instant; flow metrics require quarter/annual')
        return self


class FinancialFact(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    evidence_id: str
    cik: str = Field(pattern=r'^\d{10}$')
    taxonomy: str
    concept: str
    value: Decimal
    unit: str
    start: date | None = None
    end: date
    fiscal_year: int | None = None
    fiscal_period: str | None = None
    filed: date
    accession_number: str = Field(pattern=r'^\d{10}-\d{2}-\d{6}$')
    form: str
    frame: str | None = None
    provider: str = 'SEC'
    source_url: str
    filing_url: str
    amended: bool = False

    @model_validator(mode='after')
    def context_valid(self):
        if self.start and self.start > self.end or self.filed < self.end or not self.value.is_finite():
            raise ValueError('Invalid fact context/value')
        return self
