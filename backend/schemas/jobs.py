"""Additive job envelope; synchronous report/research contracts remain intact."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from backend.schemas.research import ResearchRequest
from backend.services.cache import normalize_ticker


class JobRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['report', 'research'] = 'research'
    research: ResearchRequest | None = None
    ticker: str | None = Field(default=None, max_length=15)
    refresh: bool = False
    reindex: bool = False

    @model_validator(mode='after')
    def validate_scope(self):
        if self.kind == 'research':
            if self.research is None or self.ticker is not None or self.refresh or self.reindex:
                raise ValueError('Research jobs require only the research request')
        elif not self.ticker or self.research is not None:
            raise ValueError('Report jobs require only a ticker and report options')
        else:
            self.ticker = normalize_ticker(self.ticker)
        return self
