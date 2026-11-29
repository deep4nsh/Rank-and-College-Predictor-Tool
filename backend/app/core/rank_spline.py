"""
Strictly Monotonic Score-to-Rank Predictor
Uses Piecewise Cubic Hermite Interpolating Polynomials (PCHIP) on log(AIR).
Guarantees d(AIR)/d(Score) < 0: A higher score NEVER receives a worse rank.
Incorporates live difficulty drift vector D = mu_live / mu_hist.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import numpy as np
from scipy.interpolate import PchipInterpolator


# Historical (Score, AIR) benchmarks for major GATE papers with complete range down to score 0.0
HISTORICAL_ANCHORS: Dict[str, List[Tuple[float, int]]] = {
    "CS": [
        (95.0, 1),
        (88.0, 10),
        (82.0, 50),
        (76.0, 120),
        (70.0, 280),
        (65.0, 600),
        (60.0, 1100),
        (55.0, 2000),
        (50.0, 3600),
        (45.0, 6200),
        (40.0, 10500),
        (35.0, 17000),
        (30.0, 26000),
        (25.0, 38000),
        (20.0, 55000),
        (15.0, 78000),
        (10.0, 105000),
        (5.0, 132000),
        (0.0, 155000),
    ],
    "ME": [
        (92.0, 1),
        (85.0, 15),
        (78.0, 65),
        (72.0, 180),
        (66.0, 420),
        (60.0, 950),
        (54.0, 1900),
        (48.0, 3500),
        (42.0, 6500),
        (36.0, 11500),
        (30.0, 19000),
        (25.0, 30000),
        (20.0, 42000),
        (15.0, 56000),
        (10.0, 70000),
        (5.0, 80000),
        (0.0, 88000),
    ],
    "CE": [
        (93.0, 1),
        (86.0, 12),
        (80.0, 55),
        (74.0, 160),
        (67.0, 400),
        (61.0, 900),
        (55.0, 1850),
        (49.0, 3400),
        (43.0, 6200),
        (37.0, 11000),
        (31.0, 18500),
        (25.0, 29000),
        (20.0, 41000),
        (15.0, 55000),
        (10.0, 69000),
        (5.0, 79000),
        (0.0, 88000),
    ],
    "EE": [
        (91.0, 1),
        (84.0, 14),
        (77.0, 60),
        (70.0, 175),
        (64.0, 450),
        (58.0, 1050),
        (52.0, 2100),
        (46.0, 3900),
        (40.0, 7000),
        (34.0, 12000),
        (28.0, 20000),
        (22.0, 30000),
        (16.0, 42000),
        (10.0, 54000),
        (5.0, 61000),
        (0.0, 68000),
    ],
    "EC": [
        (90.0, 1),
        (83.0, 12),
        (76.0, 58),
        (69.0, 165),
        (63.0, 430),
        (57.0, 1000),
        (51.0, 2050),
        (45.0, 3800),
        (39.0, 6900),
        (33.0, 11800),
        (27.0, 19500),
        (21.0, 29000),
        (15.0, 41000),
        (10.0, 53000),
        (5.0, 61000),
        (0.0, 68000),
    ],
    "DA": [
        (94.0, 1),
        (86.0, 15),
        (79.0, 60),
        (73.0, 150),
        (67.0, 360),
        (61.0, 800),
        (55.0, 1600),
        (49.0, 3000),
        (43.0, 5500),
        (37.0, 9500),
        (31.0, 16000),
        (25.0, 24000),
        (18.0, 34000),
        (12.0, 44000),
        (6.0, 50000),
        (0.0, 58000),
    ],
    "CH": [
        (91.0, 1),
        (83.0, 10),
        (76.0, 50),
        (69.0, 140),
        (62.0, 350),
        (55.0, 800),
        (48.0, 1600),
        (41.0, 3200),
        (34.0, 6000),
        (27.0, 11000),
        (20.0, 15500),
        (14.0, 19500),
        (8.0, 22500),
        (0.0, 26000),
    ],
    "IN": [
        (92.0, 1),
        (84.0, 8),
        (77.0, 40),
        (70.0, 110),
        (63.0, 280),
        (56.0, 650),
        (49.0, 1350),
        (42.0, 2700),
        (35.0, 5200),
        (28.0, 9500),
        (21.0, 13000),
        (14.0, 16000),
        (7.0, 18500),
        (0.0, 21000),
    ],
}


@dataclass
class RankPrediction:
    paper_code: str
    effective_score: float
    predicted_air: int
    air_range_min: int
    air_range_max: int
    drift_factor: float
    confidence_level: str  # "HIGH", "MODERATE", "ESTIMATED"
    target_year: int = 2026


# Multi-year calibrated benchmarks up to 2026
HISTORICAL_ANCHORS_BY_YEAR: Dict[int, Dict[str, List[Tuple[float, int]]]] = {
    2026: HISTORICAL_ANCHORS,
    2025: {
        "CS": [
            (95.0, 1), (88.0, 10), (82.0, 48), (76.0, 115), (70.0, 275), (65.0, 580),
            (60.0, 1080), (55.0, 1950), (50.0, 3500), (45.0, 6100), (40.0, 10300),
            (35.0, 16800), (30.0, 25500), (25.0, 37500), (20.0, 54000), (15.0, 76000),
            (10.0, 102000), (5.0, 128000), (0.0, 150000),
        ],
        "DA": [
            (94.0, 1), (87.0, 8), (81.0, 35), (75.0, 95), (69.0, 240), (63.0, 520),
            (57.0, 1100), (51.0, 2100), (45.0, 3900), (39.0, 7000), (33.0, 12500), (27.0, 19000),
            (21.0, 28000), (15.0, 39000), (9.0, 48000), (0.0, 56000),
        ],
        "ME": HISTORICAL_ANCHORS["ME"],
        "CE": HISTORICAL_ANCHORS["CE"],
        "EE": HISTORICAL_ANCHORS["EE"],
        "EC": HISTORICAL_ANCHORS["EC"],
        "CH": HISTORICAL_ANCHORS["CH"],
        "IN": HISTORICAL_ANCHORS["IN"],
    },
    2024: {
        "CS": [
            (95.0, 1), (88.0, 12), (82.0, 55), (76.0, 130), (70.0, 300), (65.0, 630),
            (60.0, 1150), (55.0, 2100), (50.0, 3800), (45.0, 6500), (40.0, 11000),
            (35.0, 17500), (30.0, 27000), (25.0, 39000), (20.0, 56000), (15.0, 79000),
            (10.0, 106000), (5.0, 133000), (0.0, 155000),
        ],
        "DA": [
            (94.0, 1), (86.0, 15), (79.0, 60), (73.0, 150), (67.0, 360), (61.0, 800),
            (55.0, 1600), (49.0, 3000), (43.0, 5500), (37.0, 9500), (31.0, 16000),
            (25.0, 24000), (18.0, 34000), (12.0, 44000), (6.0, 50000), (0.0, 58000),
        ],
        "ME": HISTORICAL_ANCHORS["ME"],
        "CE": HISTORICAL_ANCHORS["CE"],
        "EE": HISTORICAL_ANCHORS["EE"],
        "EC": HISTORICAL_ANCHORS["EC"],
        "CH": HISTORICAL_ANCHORS["CH"],
        "IN": HISTORICAL_ANCHORS["IN"],
    },
}

_INTERPOLATOR_CACHE: Dict[Tuple[str, int], Tuple[np.ndarray, np.ndarray, PchipInterpolator]] = {}


class MonotonicRankEngine:
    """
    Fits a PCHIP interpolator on (Score, ln(AIR)) for strict monotonicity.
    Supports multi-year benchmarks up to 2026 with high-speed in-memory caching.
    """

    def __init__(self, paper_code: str, target_year: int = 2026):
        self.paper_code = paper_code.upper().strip()
        self.target_year = target_year if target_year in HISTORICAL_ANCHORS_BY_YEAR else 2026
        cache_key = (self.paper_code, self.target_year)
        if cache_key in _INTERPOLATOR_CACHE:
            self.scores, self.log_ranks, self.interpolator = _INTERPOLATOR_CACHE[cache_key]
        else:
            year_anchors = HISTORICAL_ANCHORS_BY_YEAR.get(self.target_year, HISTORICAL_ANCHORS)
            anchors = year_anchors.get(self.paper_code, year_anchors.get("CS", HISTORICAL_ANCHORS["CS"]))
            sorted_anchors = sorted(anchors, key=lambda x: x[0])
            self.scores = np.array([x[0] for x in sorted_anchors], dtype=np.float64)
            self.log_ranks = np.log(np.array([x[1] for x in sorted_anchors], dtype=np.float64))
            self.interpolator = PchipInterpolator(self.scores, self.log_ranks)
            _INTERPOLATOR_CACHE[cache_key] = (self.scores, self.log_ranks, self.interpolator)

    def predict_rank(
        self,
        score: float,
        live_mean: Optional[float] = None,
        historical_mean: float = 30.0,
        sample_size: Optional[int] = None,
    ) -> RankPrediction:
        """
        Predicts AIR range with difficulty drift calibration.
        """
        # Calculate Difficulty Drift D with Empirical Bayes protection against early sample selection bias
        if live_mean is not None and live_mean > 5.0 and historical_mean > 5.0:
            if sample_size is not None and sample_size > 0:
                # Shrink live mean towards historical mean using Empirical Bayes prior (k = 50)
                shrinkage_weight = float(sample_size) / (float(sample_size) + 50.0)
                effective_mean = shrinkage_weight * live_mean + (1.0 - shrinkage_weight) * historical_mean
            else:
                effective_mean = live_mean

            drift = float(effective_mean / historical_mean)
            # Bound drift between 0.75 and 1.25 to prevent extreme distortion
            drift = max(0.75, min(1.25, drift))
        else:
            drift = 1.0

        # Calibrate score by shift difficulty
        # If paper is tougher (drift < 1.0), effective score is higher
        effective_score = score / drift
        clipped_score = max(float(self.scores[0]), min(float(self.scores[-1]), effective_score))

        # Evaluate PCHIP interpolator
        log_air = float(self.interpolator(clipped_score))
        predicted_air = max(1, int(round(np.exp(log_air))))

        # Compute error bands
        # At very top ranks (AIR < 100), uncertainty is smaller in absolute terms
        if predicted_air <= 50:
            margin = max(1, int(predicted_air * 0.15))
            confidence = "HIGH"
        elif predicted_air <= 500:
            margin = max(3, int(predicted_air * 0.15))
            confidence = "HIGH"
        elif predicted_air <= 2000:
            margin = max(15, int(predicted_air * 0.18))
            confidence = "MODERATE"
        else:
            margin = max(30, int(predicted_air * 0.20))
            confidence = "ESTIMATED"

        max_attendance = int(round(np.exp(float(self.log_ranks[0]))))
        air_min = max(1, predicted_air - margin)
        air_max = min(max_attendance, predicted_air + margin)

        return RankPrediction(
            paper_code=self.paper_code,
            effective_score=round(effective_score, 2),
            predicted_air=predicted_air,
            air_range_min=air_min,
            air_range_max=air_max,
            drift_factor=round(drift, 3),
            confidence_level=confidence,
            target_year=self.target_year,
        )
