"""Both anomaly detectors learn from normal traffic and keep a fixed threshold."""
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from detect_anomalies import compare_at_equal_false_alarms, paired_differences
from netguard_workflow.anomaly_detectors import (
    IsolationForestConfig, NormalTrafficIsolationForest, NormalTrafficOneClassSVM, OneClassSVMConfig,
)


def connections(rows, seed, scale=1, label=0):
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "sbytes": rng.integers(200, 900, rows) * scale, "dbytes": rng.integers(200, 900, rows) * scale,
        "spkts": rng.integers(4, 12, rows) * scale, "dpkts": rng.integers(4, 12, rows) * scale,
        "dur": rng.uniform(.5, 2, rows) * scale, "rate": rng.uniform(5, 30, rows) * scale,
        "sload": rng.uniform(1e3, 9e3, rows) * scale, "dload": rng.uniform(1e3, 9e3, rows) * scale,
        "sttl": 62, "dttl": 62, "label": label,
    })


class DetectorChecks:
    """Checks that every detector must pass; the test cases below choose the model."""

    @classmethod
    def setUpClass(cls):
        cls.normal, cls.held_normal = connections(600, 1), connections(400, 2)
        cls.unusual = connections(50, 3, scale=40, label=1)
        cls.detector = cls.model(cls.config).fit(cls.normal).calibrate(cls.held_normal)

    def test_unusual_connections_score_higher_and_are_flagged(self):
        self.assertGreater(self.detector.score(self.unusual).min(), self.detector.score(self.held_normal).max())
        self.assertTrue(self.detector.detect(self.unusual).is_anomaly.all())

    def test_normal_validation_alerts_stay_within_the_budget(self):
        rate = self.detector.detect(self.held_normal).is_anomaly.mean()
        self.assertLessEqual(rate, self.config.max_false_positive_rate)
        self.assertGreater(rate, 0)

    def test_attack_rows_cannot_enter_fitting_or_calibration(self):
        mixed = pd.concat([self.normal, self.unusual])
        with self.assertRaisesRegex(ValueError, "normal traffic only"):
            self.model(self.config).fit(mixed)
        with self.assertRaisesRegex(ValueError, "normal traffic only"):
            self.model(self.config).fit(self.normal).calibrate(mixed)

    def test_labels_are_not_needed_or_used_when_detecting(self):
        expected = self.detector.detect(self.unusual)
        pd.testing.assert_frame_equal(self.detector.detect(self.unusual.drop(columns="label")), expected)
        pd.testing.assert_frame_equal(self.detector.detect(self.unusual.assign(label=0)), expected)

    def test_a_connection_gets_the_same_result_alone_or_in_a_batch(self):
        repeated = self.unusual.iloc[:3]
        batch = pd.concat([self.held_normal.iloc[:10], self.unusual.iloc[:10], repeated], ignore_index=True)
        singles = pd.concat([self.detector.detect(batch.iloc[[i]]) for i in range(len(batch))])
        pd.testing.assert_frame_equal(singles, self.detector.detect(batch), rtol=0, atol=1e-12)

    def test_repeated_fits_match(self):
        again = self.model(self.config).fit(self.normal).calibrate(self.held_normal)
        self.assertEqual(again.threshold_, self.detector.threshold_)
        np.testing.assert_array_equal(again.score(self.unusual), self.detector.score(self.unusual))


class IsolationForestChecks(DetectorChecks, unittest.TestCase):
    model, config = NormalTrafficIsolationForest, IsolationForestConfig(trees=60, threads=1)


class OneClassSVMChecks(DetectorChecks, unittest.TestCase):
    model, config = NormalTrafficOneClassSVM, OneClassSVMConfig(fit_rows=300, samples=2)

    def test_fitting_uses_different_samples_of_the_configured_size(self):
        first, second = (model[-1] for model in self.detector.model_)
        self.assertEqual([first.shape_fit_, second.shape_fit_], [(300, 10), (300, 10)])
        self.assertFalse(np.array_equal(first.support_vectors_, second.support_vectors_))

    def test_scores_average_what_scikit_learn_computes_for_each_sample(self):
        rows = self.held_normal[list(self.config.measurements)].to_numpy(dtype=float)
        expected = -np.mean([model.score_samples(rows) for model in self.detector.model_], axis=0)
        np.testing.assert_allclose(self.detector.score(self.held_normal), expected, rtol=1e-9)


class PairedDifferenceChecks(unittest.TestCase):
    labels = np.repeat([1, 0], [40, 60])
    first = np.arange(100) < 10                                        # 10 of 40 attacks, no false alarm
    second = (np.arange(100) < 30) | (np.arange(100) >= 94)            # 30 of 40 attacks, 6 of 60 false alarms

    def test_differences_match_the_two_alert_rates(self):
        result = paired_differences(self.labels, self.first, self.second, np.arange(100))
        for name, expected in (("recall", 20/40), ("false_positive_rate", 6/60)):
            self.assertAlmostEqual(result[name]["difference"], expected)
            self.assertLess(result[name]["ci_low"], expected)
            self.assertGreater(result[name]["ci_high"], expected)

    def test_repeated_connections_count_as_weaker_evidence(self):
        def width(signatures):
            recall = paired_differences(self.labels, self.first, self.second, signatures)["recall"]
            return recall["ci_high"] - recall["ci_low"]
        repeated = np.where(self.labels == 1, np.arange(100)//5, np.arange(100))
        self.assertGreater(width(repeated), 1.5*width(np.arange(100)))

    def test_equal_false_alarm_comparison_ignores_score_units(self):
        scores = np.random.default_rng(4).normal(size=100) + self.labels
        rows = compare_at_equal_false_alarms(
            self.labels, {"original": scores, "rescaled": 100*scores - 7}, np.arange(100), np.repeat("scan", 100))
        for row in rows:
            allowed = int(60*row["false_positive_rate"])
            alerts = scores > np.sort(scores[self.labels == 0])[::-1][allowed]
            self.assertAlmostEqual(row["recall"]["original"], alerts[self.labels == 1].mean())
            self.assertEqual(row["recall"]["original"], row["recall"]["rescaled"])
            self.assertEqual(row["recall_difference"]["difference"], 0)

    def test_average_over_types_gives_a_rare_attack_the_same_weight(self):
        types = np.repeat(["flood", "rare", "Normal"], [38, 2, 60])
        flood_only = np.where(types == "flood", 1.0, 0.0)
        for row in compare_at_equal_false_alarms(
                self.labels, {"flood": flood_only, "both": self.labels.astype(float)}, np.arange(100), types):
            self.assertEqual(row["recall"], {"flood": 38/40, "both": 1.0})
            self.assertEqual(row["recall_averaged_over_types"], {"flood": .5, "both": 1.0})


if __name__ == "__main__":
    unittest.main()
