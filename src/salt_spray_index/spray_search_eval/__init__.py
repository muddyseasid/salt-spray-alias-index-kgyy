"""Offline search quality evaluation with empty-set and all-negative safeguards."""

from .contracts import (
    EvalMetricStatus,
    EvalQueryCase,
    EvalSummaryReport,
    QueryEvalDetail,
    SprayEvalError,
)
from .service import SpraySearchEvalService

__all__ = [
    "EvalMetricStatus",
    "EvalQueryCase",
    "EvalSummaryReport",
    "QueryEvalDetail",
    "SprayEvalError",
    "SpraySearchEvalService",
]
