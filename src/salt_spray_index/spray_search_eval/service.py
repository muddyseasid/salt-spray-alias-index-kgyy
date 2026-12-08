"""Recall@k, MRR, and NDCG@k evaluation with explicit empty and negative-bucket handling."""

from __future__ import annotations

import math
from typing import Any

from .contracts import (
    EvalMetricStatus,
    EvalQueryCase,
    EvalSummaryReport,
    QueryEvalDetail,
    SprayEvalError,
)


class SpraySearchEvalService:
    """Evaluates chamber retrieval rankings without 0/0 crashes or hidden empty buckets."""

    @staticmethod
    def _dedup_ordered(items: tuple[str, ...]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def evaluate_case(self, case: EvalQueryCase, k: int = 3) -> QueryEvalDetail:
        """Compute Recall@k, MRR, and NDCG@k for one query with empty-set protection."""
        if int(k) <= 0:
            raise SprayEvalError(f"INVALID_K: k must be > 0, got {k}")

        rel_count = len(case.relevant_ids)
        preds = self._dedup_ordered(case.predicted_ids)
        pred_count = len(preds)

        if rel_count == 0:
            return QueryEvalDetail(
                query_id=case.query_id,
                status=EvalMetricStatus.EMPTY_RELEVANT_SET,
                k=k,
                recall_at_k=None,
                mrr=None,
                ndcg_at_k=None,
                hit_count=0,
                relevant_count=0,
                predicted_count=pred_count,
            )

        if pred_count == 0:
            return QueryEvalDetail(
                query_id=case.query_id,
                status=EvalMetricStatus.EMPTY_HIT_POOL,
                k=k,
                recall_at_k=0.0,
                mrr=0.0,
                ndcg_at_k=0.0,
                hit_count=0,
                relevant_count=rel_count,
                predicted_count=0,
            )

        top_k = preds[:k]
        hits_at_k = [item for item in top_k if item in case.relevant_ids]
        first_rank = next((idx for idx, item in enumerate(preds, 1) if item in case.relevant_ids), None)

        if first_rank is None:
            return QueryEvalDetail(
                query_id=case.query_id,
                status=EvalMetricStatus.ALL_NEGATIVE_BUCKET,
                k=k,
                recall_at_k=0.0,
                mrr=0.0,
                ndcg_at_k=0.0,
                hit_count=0,
                relevant_count=rel_count,
                predicted_count=pred_count,
            )

        recall_val = len(hits_at_k) / rel_count
        mrr_val = 1.0 / first_rank
        dcg = sum(
            1.0 / math.log2(rank_idx + 1)
            for rank_idx, item in enumerate(top_k, 1)
            if item in case.relevant_ids
        )
        ideal_hits = min(k, rel_count)
        idcg = sum(1.0 / math.log2(rank_idx + 1) for rank_idx in range(1, ideal_hits + 1))
        ndcg_val = dcg / idcg if idcg > 0.0 else 0.0

        status = EvalMetricStatus.OK if hits_at_k else EvalMetricStatus.ALL_NEGATIVE_BUCKET
        return QueryEvalDetail(
            query_id=case.query_id,
            status=status,
            k=k,
            recall_at_k=recall_val,
            mrr=mrr_val,
            ndcg_at_k=ndcg_val,
            hit_count=len(hits_at_k),
            relevant_count=rel_count,
            predicted_count=pred_count,
        )

    def evaluate_suite(self, raw_cases: list[dict[str, Any]] | list[EvalQueryCase], k: int = 3) -> EvalSummaryReport:
        """Aggregate macro Recall@k, MRR, NDCG@k and bucket diagnostics over a query suite."""
        if int(k) <= 0:
            raise SprayEvalError(f"INVALID_K: k must be > 0, got {k}")
        if not raw_cases:
            return EvalSummaryReport(
                status="EMPTY_EVAL_SET",
                k=k,
                total_queries=0,
                valid_queries=0,
                macro_recall_at_k=0.0,
                macro_mrr=0.0,
                macro_ndcg_at_k=0.0,
                empty_hit_pool_count=0,
                empty_relevant_count=0,
                all_negative_bucket_count=0,
                details=[],
            )

        details: list[QueryEvalDetail] = []
        empty_hit = 0
        empty_rel = 0
        all_neg = 0
        recalls: list[float] = []
        mrrs: list[float] = []
        ndcgs: list[float] = []

        for item in raw_cases:
            case = item if isinstance(item, EvalQueryCase) else EvalQueryCase.from_dict(item)
            detail = self.evaluate_case(case, k=k)
            details.append(detail)
            if detail.status == EvalMetricStatus.EMPTY_RELEVANT_SET:
                empty_rel += 1
            else:
                if detail.status == EvalMetricStatus.EMPTY_HIT_POOL:
                    empty_hit += 1
                elif detail.status == EvalMetricStatus.ALL_NEGATIVE_BUCKET:
                    all_neg += 1
                recalls.append(float(detail.recall_at_k or 0.0))
                mrrs.append(float(detail.mrr or 0.0))
                ndcgs.append(float(detail.ndcg_at_k or 0.0))

        valid_n = len(recalls)
        if valid_n == 0:
            return EvalSummaryReport(
                status="ALL_EMPTY_RELEVANT",
                k=k,
                total_queries=len(details),
                valid_queries=0,
                macro_recall_at_k=0.0,
                macro_mrr=0.0,
                macro_ndcg_at_k=0.0,
                empty_hit_pool_count=empty_hit,
                empty_relevant_count=empty_rel,
                all_negative_bucket_count=all_neg,
                details=details,
            )

        overall_status = "ALL_NEGATIVE_SUITE" if all_neg + empty_hit == valid_n else "OK"
        return EvalSummaryReport(
            status=overall_status,
            k=k,
            total_queries=len(details),
            valid_queries=valid_n,
            macro_recall_at_k=sum(recalls) / valid_n,
            macro_mrr=sum(mrrs) / valid_n,
            macro_ndcg_at_k=sum(ndcgs) / valid_n,
            empty_hit_pool_count=empty_hit,
            empty_relevant_count=empty_rel,
            all_negative_bucket_count=all_neg,
            details=details,
        )
