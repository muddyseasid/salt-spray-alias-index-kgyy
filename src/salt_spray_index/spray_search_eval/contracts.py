"""Contracts for offline chamber search evaluation metrics and bucket statuses."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SprayEvalError(ValueError):
    """Raised when evaluation input parameters are malformed."""


class EvalMetricStatus(str, Enum):
    """Explicit bucket classification preventing silent 0/0 or false-high metrics."""

    OK = "OK"
    EMPTY_HIT_POOL = "EMPTY_HIT_POOL"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class EvalQueryCase:
    """Single query evaluation tuple with ranked predicted IDs and relevant ground truth."""

    query_id: str
    predicted_ids: tuple[str, ...]
    relevant_ids: frozenset[str]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvalQueryCase":
        """Validate and parse an evaluation query case from a JSON dictionary."""
        if not isinstance(raw, dict):
            raise SprayEvalError("INVALID_EVAL_CASE: query case must be an object")
        qid = str(raw.get("query_id", "")).strip()
        if not qid:
            raise SprayEvalError("MISSING_QUERY_ID: query_id must be non-empty")
        preds = tuple(str(x).strip().upper() for x in raw.get("predicted_ids", []) if str(x).strip())
        rels = frozenset(str(x).strip().upper() for x in raw.get("relevant_ids", []) if str(x).strip())
        return cls(query_id=qid, predicted_ids=preds, relevant_ids=rels)


@dataclass(frozen=True)
class QueryEvalDetail:
    """Per-query evaluation metrics and empty-pool/negative-bucket classification."""

    query_id: str
    status: EvalMetricStatus
    k: int
    recall_at_k: float | None
    mrr: float | None
    ndcg_at_k: float | None
    hit_count: int
    relevant_count: int
    predicted_count: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize per-query metric detail."""
        return {
            "query_id": self.query_id,
            "status": self.status.value,
            "k": self.k,
            "recall_at_k": round(self.recall_at_k, 6) if self.recall_at_k is not None else None,
            "mrr": round(self.mrr, 6) if self.mrr is not None else None,
            "ndcg_at_k": round(self.ndcg_at_k, 6) if self.ndcg_at_k is not None else None,
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
            "predicted_count": self.predicted_count,
        }


@dataclass
class EvalSummaryReport:
    """Aggregated evaluation summary with explicit empty/all-negative bucket counts."""

    status: str
    k: int
    total_queries: int
    valid_queries: int
    macro_recall_at_k: float
    macro_mrr: float
    macro_ndcg_at_k: float
    empty_hit_pool_count: int
    empty_relevant_count: int
    all_negative_bucket_count: int
    details: list[QueryEvalDetail] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize full evaluation report."""
        return {
            "status": self.status,
            "k": self.k,
            "total_queries": self.total_queries,
            "valid_queries": self.valid_queries,
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "macro_ndcg_at_k": round(self.macro_ndcg_at_k, 6),
            "empty_hit_pool_count": self.empty_hit_pool_count,
            "empty_relevant_count": self.empty_relevant_count,
            "all_negative_bucket_count": self.all_negative_bucket_count,
            "details": [d.to_dict() for d in self.details],
        }
