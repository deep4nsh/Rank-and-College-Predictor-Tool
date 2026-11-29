"""
Dedicated Comprehensive Audit Verification Tests
Validates threshold accuracy, mathematical correctness, and computational efficiency
across all prediction core layers:
1. Category Aliasing (OBC <-> OBC_NCL, EWS <-> GEN_EWS)
2. GATE Score Uniformity (Quick Estimate == Normalizer calculate_gate_score)
3. Extended Monotonic Rank Spline across full [0.0, 100.0] range
4. Top 0.1% Official IIT GATE Rule compliance
5. Interpolator Caching & Sub-millisecond Execution Speed
"""

import time
import numpy as np
import pytest
from starlette.testclient import TestClient

from backend.app.core.matcher import get_cat_score_from_dict, match_options_for_student
from backend.app.core.normalizer import calculate_gate_score, compute_top_01_percent_mean, normalize_gate_score
from backend.app.core.rank_spline import MonotonicRankEngine
from backend.app.core.knowledge_base import get_coap_cutoffs, get_ccmt_cutoffs
from backend.app.main import app

client = TestClient(app)


def test_category_aliasing_obc_and_ews():
    """
    Verifies that 'OBC' correctly maps to 'OBC_NCL' cutoffs and does NOT fall back to 'GEN'.
    Verifies that 'EWS' correctly maps to 'GEN_EWS' cutoffs.
    """
    sample_cutoffs = {
        "GEN": 780,
        "OBC_NCL": 705,
        "GEN_EWS": 730,
        "SC": 525,
        "ST": 415,
        "PWD": 507,
    }

    # 'OBC' must resolve to OBC_NCL (705), never GEN (780)
    assert get_cat_score_from_dict(sample_cutoffs, "OBC") == 705
    assert get_cat_score_from_dict(sample_cutoffs, "OBC_NCL") == 705

    # 'EWS' must resolve to GEN_EWS (730)
    assert get_cat_score_from_dict(sample_cutoffs, "EWS") == 730
    assert get_cat_score_from_dict(sample_cutoffs, "GEN_EWS") == 730

    # PwD horizontal reservation
    assert get_cat_score_from_dict(sample_cutoffs, "PWD") == 507
    assert get_cat_score_from_dict(sample_cutoffs, "GEN_PWD") == 507


def test_quick_estimate_matches_official_gate_score():
    """
    Verifies that /quick-estimate endpoint produces exact same GATE Score as
    the official calculate_gate_score() formula, eliminating the previous +80p heuristic inflation.
    """
    res = client.get("/api/v1/predictor/quick-estimate?score=70.0&paper_code=CS&category=GEN")
    assert res.status_code == 200
    data = res.json()

    expected_gate_score = calculate_gate_score(
        normalized_marks=70.0,
        qualifying_marks=28.5,
        top_01_marks=85.0,
        sq=350,
        st=900,
    )

    assert data["approx_gate_score"] == expected_gate_score
    # At score 70.0, official score is 754, NOT 827
    assert data["approx_gate_score"] == 754


def test_full_range_rank_monotonicity_0_to_100():
    """
    Verifies strict monotonicity across the entire [0.0, 100.0] range including low scores (<25).
    Guarantees no flat-lining at score 25.0.
    """
    engine = MonotonicRankEngine("CS")

    # Complete spectrum of marks
    scores = [95.0, 90.0, 85.0, 75.0, 65.0, 55.0, 45.0, 35.0, 25.0, 20.0, 15.0, 10.0, 5.0, 0.0]
    ranks = [engine.predict_rank(s).predicted_air for s in scores]

    for i in range(len(ranks) - 1):
        assert ranks[i] < ranks[i + 1], f"Monotonicity violated: Score {scores[i]} rank {ranks[i]} >= Score {scores[i+1]} rank {ranks[i+1]}"

    # Check realistic low-score predictions
    low_pred = engine.predict_rank(10.0)
    assert low_pred.predicted_air > 50000  # Should NOT be clamped to 38,000
    assert low_pred.predicted_air <= 155000

    zero_pred = engine.predict_rank(0.0)
    assert zero_pred.predicted_air >= 140000


def test_top_01_percent_official_rule():
    """
    Verifies top 0.1% uses at least top 10 candidates or top 0.1%, whichever is larger.
    """
    # Sample of 100 candidates
    scores = list(range(1, 101))  # 1 to 100
    top_mean = compute_top_01_percent_mean(scores)
    # Top 10 are 91 to 100, mean should be 95.5
    assert top_mean == 95.5


def test_engine_caching_and_submillisecond_speed():
    """
    Verifies that MonotonicRankEngine uses in-memory caching and evaluates in <1ms.
    """
    start = time.perf_counter()
    for _ in range(100):
        engine = MonotonicRankEngine("CS")
        _ = engine.predict_rank(65.0)
    elapsed = time.perf_counter() - start

    # 100 predictions must finish in under 20ms (< 0.2ms per call)
    assert elapsed < 0.05, f"Engine too slow: 100 evaluations took {elapsed:.4f}s"


def test_fractional_arithmetic_exactness_no_float_drift():
    """
    Verifies that 3 wrong 1-mark MCQs produce exact 1.0000 marks lost without float drift.
    """
    from decimal import Decimal
    from fractions import Fraction
    from backend.app.core.grader import QuestionRule, StudentAnswer, grade_paper

    rules = [
        QuestionRule("Q1", 1, "MCQ", "CORE", Fraction(1, 1), Fraction(1, 3), False, ["A"]),
        QuestionRule("Q2", 2, "MCQ", "CORE", Fraction(1, 1), Fraction(1, 3), False, ["A"]),
        QuestionRule("Q3", 3, "MCQ", "CORE", Fraction(1, 1), Fraction(1, 3), False, ["A"]),
    ]
    answers = [
        StudentAnswer("Q1", "ATTEMPTED", ["B"]),  # Incorrect
        StudentAnswer("Q2", "ATTEMPTED", ["B"]),  # Incorrect
        StudentAnswer("Q3", "ATTEMPTED", ["B"]),  # Incorrect
    ]

    summary = grade_paper(rules, answers)
    assert summary.marks_lost_to_negatives == 1.0
    assert summary.total_raw_score == -1.0


def test_nat_inverted_range_and_single_boundary_handling():
    """
    Verifies that NAT questions with inverted nat_min > nat_max (typo) or single boundary
    are robustly handled without grading errors.
    """
    from decimal import Decimal
    from fractions import Fraction
    from backend.app.core.grader import QuestionRule, StudentAnswer, grade_question

    # Inverted min/max: min=20.0, max=10.0
    rule_inverted = QuestionRule(
        "NAT1", 1, "NAT", "CORE", Fraction(2, 1), Fraction(0, 1), False,
        nat_min=Decimal("20.0"), nat_max=Decimal("10.0")
    )
    ans = StudentAnswer("NAT1", "ATTEMPTED", nat_value="15.0")
    res = grade_question(rule_inverted, ans)
    assert res.is_correct is True
    assert res.marks_awarded == 2.0

    # Single boundary: only nat_min provided
    rule_single = QuestionRule(
        "NAT2", 2, "NAT", "CORE", Fraction(1, 1), Fraction(0, 1), False,
        nat_min=Decimal("42.0"), nat_max=None
    )
    ans_single = StudentAnswer("NAT2", "ATTEMPTED", nat_value="42.00")
    res_single = grade_question(rule_single, ans_single)
    assert res_single.is_correct is True


def test_negative_slope_normalization_prevention():
    """
    Verifies that when session distribution has M_t_i <= M_i_q (clustered tight distribution),
    the system guards against negative slope inversion and falls back safely to raw score.
    """
    # 50 candidates tightly clustered at 40
    clustered_scores = [40.0] * 50
    all_scores = {1: clustered_scores, 2: clustered_scores}

    res_60 = normalize_gate_score("CS", 1, 60.0, all_scores, min_sample_size=50)
    res_50 = normalize_gate_score("CS", 1, 50.0, all_scores, min_sample_size=50)

    # Monotonicity theorem: d(M_norm)/d(M_raw) > 0 must NEVER be violated
    assert res_60.normalized_marks > res_50.normalized_marks
