"""Unit tests for spray_search_eval metrics and empty/all-negative bucket safety."""

from __future__ import annotations

import math
import unittest

from salt_spray_index.spray_search_eval.contracts import (
    EvalMetricStatus,
    EvalQueryCase,
    SprayEvalError,
)
from salt_spray_index.spray_search_eval.service import SpraySearchEvalService


class TestSpraySearchEval(unittest.TestCase):
    """Verify Recall@k, MRR, NDCG@k calculations and empty-set / negative-bucket safety."""

    def test_exact_recall_mrr_ndcg_calculation(self) -> None:
        svc = SpraySearchEvalService()
        case = EvalQueryCase(
            query_id="Q1",
            predicted_ids=("CH-X", "CH-NSS-01", "CH-NSS-02"),
            relevant_ids=frozenset({"CH-NSS-01", "CH-NSS-03"}),
        )
        detail = svc.evaluate_case(case, k=3)
        self.assertEqual(detail.status, EvalMetricStatus.OK)
        self.assertAlmostEqual(detail.recall_at_k or 0.0, 0.5, places=6)
        self.assertAlmostEqual(detail.mrr or 0.0, 0.5, places=6)
        expected_dcg = 1.0 / math.log2(3)
        expected_idcg = 1.0 / math.log2(2) + 1.0 / math.log2(3)
        self.assertAlmostEqual(detail.ndcg_at_k or 0.0, expected_dcg / expected_idcg, places=6)

    def test_empty_relevant_and_all_negative_buckets(self) -> None:
        svc = SpraySearchEvalService()
        report = svc.evaluate_suite(
            [
                {
                    "query_id": "Q-EMPTY-HIT",
                    "predicted_ids": [],
                    "relevant_ids": ["CH-NSS-01"],
                },
                {
                    "query_id": "Q-EMPTY-REL",
                    "predicted_ids": ["CH-NSS-01", "CH-NSS-02"],
                    "relevant_ids": [],
                },
                {
                    "query_id": "Q-ALL-NEG",
                    "predicted_ids": ["CH-CASS-01", "CH-CASS-02"],
                    "relevant_ids": ["CH-NSS-01"],
                },
            ],
            k=3,
        )
        self.assertEqual(report.empty_hit_pool_count, 1)
        self.assertEqual(report.empty_relevant_count, 1)
        self.assertEqual(report.all_negative_bucket_count, 1)
        self.assertEqual(report.valid_queries, 2)
        self.assertEqual(report.status, "ALL_NEGATIVE_SUITE")
        self.assertEqual(report.macro_recall_at_k, 0.0)
        self.assertIsNone(report.details[1].recall_at_k)
        self.assertEqual(report.details[0].status, EvalMetricStatus.EMPTY_HIT_POOL)
        self.assertEqual(report.details[1].status, EvalMetricStatus.EMPTY_RELEVANT_SET)
        self.assertEqual(report.details[2].status, EvalMetricStatus.ALL_NEGATIVE_BUCKET)

    def test_empty_eval_suite_returns_safe_zero_report(self) -> None:
        svc = SpraySearchEvalService()
        report = svc.evaluate_suite([], k=3)
        self.assertEqual(report.status, "EMPTY_EVAL_SET")
        self.assertEqual(report.total_queries, 0)
        self.assertEqual(report.macro_ndcg_at_k, 0.0)

    def test_all_empty_relevant_queries_do_not_divide_by_zero(self) -> None:
        svc = SpraySearchEvalService()
        report = svc.evaluate_suite(
            [
                {"query_id": "Q1", "predicted_ids": ["CH-A"], "relevant_ids": []},
                {"query_id": "Q2", "predicted_ids": [], "relevant_ids": []},
            ],
            k=2,
        )
        self.assertEqual(report.status, "ALL_EMPTY_RELEVANT")
        self.assertEqual(report.valid_queries, 0)
        self.assertEqual(report.empty_relevant_count, 2)
        self.assertEqual(report.macro_mrr, 0.0)

    def test_duplicate_predictions_deduplicated_before_scoring(self) -> None:
        svc = SpraySearchEvalService()
        case = EvalQueryCase(
            query_id="Q-DUP",
            predicted_ids=("CH-NSS-01", "CH-NSS-01", "CH-NSS-02"),
            relevant_ids=frozenset({"CH-NSS-01", "CH-NSS-02"}),
        )
        detail = svc.evaluate_case(case, k=3)
        self.assertEqual(detail.hit_count, 2)
        self.assertEqual(detail.predicted_count, 2)
        self.assertAlmostEqual(detail.recall_at_k or 0.0, 1.0, places=6)

    def test_invalid_k_or_missing_query_id_raises(self) -> None:
        svc = SpraySearchEvalService()
        with self.assertRaises(SprayEvalError):
            svc.evaluate_suite([{"query_id": "Q1", "predicted_ids": ["A"], "relevant_ids": ["A"]}], k=0)
        with self.assertRaises(SprayEvalError):
            EvalQueryCase.from_dict({"query_id": "", "predicted_ids": [], "relevant_ids": []})

    def test_macro_average_excludes_empty_relevant_queries(self) -> None:
        svc = SpraySearchEvalService()
        report = svc.evaluate_suite(
            [
                {"query_id": "Q-OK", "predicted_ids": ["CH-NSS-01"], "relevant_ids": ["CH-NSS-01"]},
                {"query_id": "Q-EMPTY-REL", "predicted_ids": ["CH-NSS-01"], "relevant_ids": []},
            ],
            k=1,
        )
        self.assertEqual(report.valid_queries, 1)
        self.assertAlmostEqual(report.macro_recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(report.macro_mrr, 1.0, places=6)
        self.assertAlmostEqual(report.macro_ndcg_at_k, 1.0, places=6)
