"""Validated search inputs and the filter shared by both retrieval branches."""

from datetime import date, datetime, time, tzinfo
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator
from qdrant_client import models

from .config import DEFAULT_DENSE_MODEL


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    embedding_model: str = Field(default=DEFAULT_DENSE_MODEL, min_length=1)
    rerank: bool = True
    document_type: list[str] | None = None
    file_type: list[str] | None = None
    created_from: date | None = None
    created_to: date | None = None
    modified_from: date | None = None
    modified_to: date | None = None
    include_private: bool = False
    limit: int = Field(default=8, ge=1)

    @model_validator(mode="after")
    def validate_request(self, info: ValidationInfo):
        self.query = self.query.strip()
        if not self.query:
            raise ValueError("query must contain text")
        self.embedding_model = self.embedding_model.strip()
        if not self.embedding_model:
            raise ValueError("embedding_model must contain text")
        raw_max = (info.context or {}).get("max_limit")
        max_limit = 20 if raw_max is None else raw_max
        if self.limit > max_limit:
            raise ValueError(f"limit must be at most {max_limit}")
        for lower, upper in ((self.created_from, self.created_to), (self.modified_from, self.modified_to)):
            if lower and upper and lower > upper:
                raise ValueError("date range must be ordered")
        return self


class SearchResult(BaseModel):
    point_id: str
    document: str
    embedding_text: str | None = Field(default=None, exclude=True, repr=False)
    source_path: str
    document_type: str
    file_type: str
    security_level: str
    created_at: str
    modified_at: str
    heading_path: list[str] = Field(default_factory=list)
    start_line: int | None = None
    end_line: int | None = None
    page: int | None = None
    paragraph_index: int | None = None
    code_blocks: list[str] = Field(default_factory=list)
    related_links_lines: str | None = None
    score: float = Field(allow_inf_nan=False, description="RRF fusion score, or raw CrossEncoder relevance score when rerank_applied=True.")
    rerank_requested: bool = False
    rerank_applied: bool = False
    rerank_error: Literal["reranker_init_failed", "reranker_inference_failed", "reranker_invalid_scores"] | None = None


def usable_embedding_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def search_filter(request: SearchRequest, *, tzinfo: tzinfo | None = None) -> models.Filter:
    effective_tz = tzinfo if tzinfo is not None else datetime.now().astimezone().tzinfo
    conditions = [models.FieldCondition(
        key="metadata.security_level",
        match=models.MatchAny(any=["public", "private"] if request.include_private else ["public"]),
    )]
    for field in ("document_type", "file_type"):
        values = getattr(request, field)
        if values is not None:
            conditions.append(models.FieldCondition(key=f"metadata.{field}", match=models.MatchAny(any=values)))
    for field, lower, upper in (
        ("created_at", request.created_from, request.created_to),
        ("modified_at", request.modified_from, request.modified_to),
    ):
        if lower or upper:
            # Date-only upper bounds include the entire calendar day in the configured timezone.
            conditions.append(models.FieldCondition(key=f"metadata.{field}", range=models.DatetimeRange(
                gte=datetime.combine(lower, time.min, effective_tz) if lower else None,
                lte=datetime.combine(upper, time.max, effective_tz) if upper else None,
            )))
    return models.Filter(must=conditions)
