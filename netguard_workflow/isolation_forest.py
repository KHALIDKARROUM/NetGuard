"""Unsupervised anomaly detection: an Isolation Forest fitted on normal traffic only.

Fitting on mixed UNSW-NB15 traffic inverts the scores, because attacks are the
majority and repeat often, so they look ordinary. Here attack rows never enter
fitting or threshold calibration; they are used only to measure the result.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.utils.validation import check_is_fitted

from .features import RAW_INPUTS, RawTrafficFeatures


@dataclass(frozen=True)
class IsolationForestConfig:
    """Fixed design, chosen on development validation rows before benchmark use."""
    seed: int = 42
    trees: int = 500
    max_samples: int = 128
    threads: int = 4
    max_false_positive_rate: float = 0.05


def normal_validation_threshold(scores, budget):
    """Lowest threshold whose alert rate on normal validation rows fits the budget."""
    scores = np.asarray(scores, dtype=np.float64)
    if scores.ndim != 1 or not len(scores) or not np.isfinite(scores).all():
        raise ValueError("Supply finite normal-only validation anomaly scores.")
    if not np.isfinite(budget) or not 0 <= budget < 1:
        raise ValueError("The false-positive budget must be in [0, 1).")
    allowed = int(np.flatnonzero(np.arange(len(scores)+1)/len(scores) <= budget)[-1])
    boundary = np.sort(scores)[::-1][allowed]
    threshold = float(np.nextafter(boundary, np.inf))
    if (scores >= threshold).mean() > budget:
        raise AssertionError("Normal validation threshold exceeds its false-positive budget")
    return threshold


class NormalTrafficIsolationForest:
    """Score connections by how easily they separate from normal traffic.

    The ten raw measurements are used unscaled: tree splits do not need scaling,
    and compressing them (log, quantile) removed most of the useful separation
    on validation rows. Higher scores are more anomalous.
    """

    def __init__(self, config=IsolationForestConfig()):
        self.config = config

    @staticmethod
    def _measurements(frame):
        # The shared transformer rejects missing, negative and nonfinite inputs.
        return RawTrafficFeatures().transform(frame).loc[:, list(RAW_INPUTS)].to_numpy()

    def fit(self, normal):
        if "label" in normal and not normal.label.eq(0).all():
            raise ValueError("Fit on normal traffic only; attack rows invert the anomaly scores.")
        self.model_ = IsolationForest(
            n_estimators=self.config.trees, max_samples=min(self.config.max_samples, len(normal)),
            contamination="auto", random_state=self.config.seed, n_jobs=self.config.threads,
        ).fit(self._measurements(normal))
        # Sum trees in a fixed order when scoring, so rows on the threshold are repeatable.
        self.model_.set_params(n_jobs=1)
        return self

    def score(self, frame):
        check_is_fitted(self, "model_")
        return -self.model_.score_samples(self._measurements(frame))

    def calibrate(self, normal_validation):
        """Fix the alert threshold from normal rows that were not used for fitting."""
        if "label" in normal_validation and not normal_validation.label.eq(0).all():
            raise ValueError("Calibrate on normal traffic only.")
        self.threshold_ = normal_validation_threshold(
            self.score(normal_validation), self.config.max_false_positive_rate)
        return self

    def detect(self, frame):
        check_is_fitted(self, "threshold_")
        scores = self.score(frame)
        return pd.DataFrame({"anomaly_score": scores, "is_anomaly": scores >= self.threshold_},
                            index=frame.index)
