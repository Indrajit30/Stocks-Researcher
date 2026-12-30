"""Evidence and read-only research request contracts; dates denote UTC day-end."""
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.services.cache import normalize_ticker

FilingForm = Literal['10-Q', '10-Q/A', '10-K', '10-K/A']


class Evidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    evidence_id: str
    chunk_id: str
    ticker: str
    cik: str = Field(pattern=r'^\d{10}$')
    accession_number: str = Field(pattern=r'^\d{10}-\d{2}-\d{6}$')
    form: str
    filing_date: date
    period_end: date | None = None
    accepted_at: str | None = None
    source_url: str
    section: str
    locator: str
    text: str
    retrieval_method: str
    scores: dict[str, float] = Field(default_factory=dict)
    index_id: str | None = None

    @field_validator('source_url')
    @classmethod
    def source_valid(cls, value):
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Invalid evidence URL')
        return value


class FilingFilters(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ticker: str
    as_of: date = Field(default_factory=date.today)
    forms: list[FilingForm] = Field(default_factory=lambda: ['10-Q', '10-Q/A', '10-K', '10-K/A'], min_length=1, max_length=4)
    sections: list[str] = Field(default_factory=list, max_length=8)
    period_end: date | None = None

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)

    @field_validator('sections')
    @classmethod
    def sections_valid(cls, values):
        import re
        if any(not re.fullmatch(r'[a-z0-9_]{1,64}', value) for value in values):
            raise ValueError('Invalid section')
        return list(dict.fromkeys(values))

    @model_validator(mode='after')
    def dates_valid(self):
        if self.as_of > date.today() or self.period_end and self.period_end > self.as_of:
            raise ValueError('Future as-of or reporting period')
        return self


class FilingSearchRequest(FilingFilters):
    question: str = Field(min_length=3, max_length=1000)
    mode: Literal['dense', 'hybrid'] | None = None
    rerank: bool = False
    top_k: int = Field(default=6, ge=1, le=8)
    history_limit: int = Field(default=8, ge=1, le=16)

    @field_validator('question')
    @classmethod
    def question_valid(cls, value):
        if not value.strip():
            raise ValueError('Empty question')
        return value.strip()


class FilingCompareRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ticker: str
    as_of: date = Field(default_factory=date.today)
    period_end: date
    form: Literal['10-Q', '10-K'] = '10-Q'
    section: str = Field(default='risk_factors', pattern=r'^[a-z0-9_]{1,64}$')
    comparison: Literal['previous', 'yoy'] = 'yoy'
    history_limit: int = Field(default=8, ge=2, le=16)

    @field_validator('ticker')
    @classmethod
    def ticker_valid(cls, value):
        return normalize_ticker(value)

    @model_validator(mode='after')
    def dates_valid(self):
        if self.as_of > date.today() or self.period_end > self.as_of:
            raise ValueError('Future as-of or reporting period')
        return self
