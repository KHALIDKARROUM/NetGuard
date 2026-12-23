"""Unsupervised anomaly detectors fitted on normal traffic only.

Fitting on mixed UNSW-NB15 traffic inverts the scores, because attacks are the
majority and repeat often, so they look ordinary. Here attack rows never enter
fitting or threshold calibration; they are used only to measure the result.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.spatial.distance import cdist
from sklearn.ensemble import IsolationForest
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler
from sklearn.svm import OneClassSVM
from sklearn.utils.validation import check_is_fitted

from .features import RAW_INPUTS


@dataclass(frozen=True)
class IsolationForestConfig:
    """The defaults were chosen on UNSW-NB15 validation rows; other data needs its own design."""
    seed: int = 42
    trees: int = 500
    max_samples: int = 128
    log_scale: bool = False
    threads: int = 4
    max_false_positive_rate: float = 0.05
    measurements: tuple[str, ...] = RAW_INPUTS


@dataclass(frozen=True)
class OneClassSVMConfig:
    """The defaults were chosen on UNSW-NB15 validation rows; other data needs its own design."""
    seed: int = 42
    fit_rows: int = 5000
    samples: int = 1
    gamma: float = 1e-4
    # Below 0.5, validation ROC AUC falls from about 0.92 to 0.80, so keep a margin.
    nu: float = 0.6
    log_scale: bool = False
    threads: int = 4
    max_false_positive_rate: float = 0.05
    measurements: tuple[str, ...] = RAW_INPUTS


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


class NormalTrafficDetector:
    """Learn normal traffic, then alert above a threshold set on held-out normal rows.

    Whether a log scale helps depends on the data. In UNSW-NB15 validation traffic
    it removed most of the useful separation; in CIC-IDS2017 every tested design
    without it caught under 0.1% of validation attacks at 5% false alarms. Higher
    scores are more anomalous.
    """

    def __init__(self, config):
        self.config = config

    def _fit_model(self, rows):
        raise NotImplementedError

    def _score_rows(self, rows):
        return self.model_.score_samples(rows)

    def _measurements(self, frame):
        missing = sorted(set(self.config.measurements) - set(frame.columns))
        if missing:
            raise ValueError(f"Missing required raw measurements: {missing}")
        rows = frame.loc[:, list(self.config.measurements)].to_numpy(dtype=np.float64)
        if not np.isfinite(rows).all() or (rows < 0).any():
            raise ValueError("Raw measurements must be finite and nonnegative.")
        return np.log1p(rows) if self.config.log_scale else rows

    def fit(self, normal):
        if "label" in normal and not normal.label.eq(0).all():
            raise ValueError("Fit on normal traffic only; attack rows invert the anomaly scores.")
        self.model_ = self._fit_model(self._measurements(normal))
        return self

    def score(self, frame):
        check_is_fitted(self, "model_")
        # Repeated connections are common and always score the same, so score each once.
        distinct, position = np.unique(self._measurements(frame), axis=0, return_inverse=True)
        blocks = np.array_split(distinct, len(distinct)//5_000 + 1)
        with ThreadPoolExecutor(self.config.threads) as pool:
            scores = np.concatenate(list(pool.map(self._score_rows, blocks)))
        return -scores[position]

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


class NormalTrafficIsolationForest(NormalTrafficDetector):
    """Score connections by how easily random splits separate them from normal traffic."""

    def __init__(self, config=IsolationForestConfig()):
        super().__init__(config)

    def _fit_model(self, rows):
        model = IsolationForest(
            n_estimators=self.config.trees, max_samples=min(self.config.max_samples, len(rows)),
            contamination="auto", random_state=self.config.seed, n_jobs=self.config.threads,
        ).fit(rows)
        # Sum trees in a fixed order when scoring, so rows on the threshold are repeatable.
        return model.set_params(n_jobs=1)


class NormalTrafficOneClassSVM(NormalTrafficDetector):
    """Score connections by how little they resemble a sample of normal traffic.

    The kernel compares distances, so each measurement is first divided by its
    normal interquartile range. In UNSW-NB15 that range is zero for dttl, which
    therefore stays in raw units and counts for more; shrinking it to its full
    range cut validation ROC AUC to 0.78. Fitting and scoring slow down with every
    added row, and samples above 5,000 rows did not improve validation.

    Rare normal traffic may be missing from one sample. On CIC-IDS2017, detectors
    fitted on two different samples shared 68% of their alerts on normal validation
    traffic; averaging ten samples raised that to 89%.
    """

    def __init__(self, config=OneClassSVMConfig()):
        super().__init__(config)

    def _fit_model(self, rows):
        rng = np.random.default_rng(self.config.seed)
        size = min(self.config.fit_rows, len(rows))
        return [make_pipeline(
            RobustScaler(), OneClassSVM(kernel="rbf", gamma=self.config.gamma, nu=self.config.nu),
        ).fit(rows[rng.choice(len(rows), size, replace=False)]) for _ in range(self.config.samples)]

    def _score_rows(self, rows):
        return np.mean([self._similarity(model, rows) for model in self.model_], axis=0)

    @staticmethod
    def _similarity(model, rows):
        """Equal to model.score_samples(rows), but several times faster."""
        scaler, svm = model[0], model[-1]
        distances = cdist(scaler.transform(rows), svm.support_vectors_, "sqeuclidean")
        return np.einsum("ij,j->i", np.exp(-svm.gamma*distances), svm.dual_coef_[0])
