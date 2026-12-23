"""The anomaly detector learns from normal traffic and keeps a fixed threshold."""
import unittest

import numpy as np
import pandas as pd

from netguard_workflow.isolation_forest import IsolationForestConfig, NormalTrafficIsolationForest


def connections(rows, seed, scale=1, label=0):
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "sbytes": rng.integers(200, 900, rows) * scale, "dbytes": rng.integers(200, 900, rows) * scale,
        "spkts": rng.integers(4, 12, rows) * scale, "dpkts": rng.integers(4, 12, rows) * scale,
        "dur": rng.uniform(.5, 2, rows) * scale, "rate": rng.uniform(5, 30, rows) * scale,
        "sload": rng.uniform(1e3, 9e3, rows) * scale, "dload": rng.uniform(1e3, 9e3, rows) * scale,
        "sttl": 62, "dttl": 62, "label": label,
    })


class IsolationForestChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = IsolationForestConfig(trees=60, threads=1)
        cls.normal, cls.held_normal = connections(600, 1), connections(400, 2)
        cls.unusual = connections(50, 3, scale=40, label=1)
        cls.detector = NormalTrafficIsolationForest(cls.config).fit(cls.normal).calibrate(cls.held_normal)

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
            NormalTrafficIsolationForest(self.config).fit(mixed)
        with self.assertRaisesRegex(ValueError, "normal traffic only"):
            NormalTrafficIsolationForest(self.config).fit(self.normal).calibrate(mixed)

    def test_labels_are_not_needed_or_used_when_detecting(self):
        expected = self.detector.detect(self.unusual)
        pd.testing.assert_frame_equal(self.detector.detect(self.unusual.drop(columns="label")), expected)
        pd.testing.assert_frame_equal(self.detector.detect(self.unusual.assign(label=0)), expected)

    def test_a_connection_gets_the_same_result_alone_or_in_a_batch(self):
        batch = pd.concat([self.held_normal.iloc[:10], self.unusual.iloc[:10]], ignore_index=True)
        singles = pd.concat([self.detector.detect(batch.iloc[[i]]) for i in range(len(batch))])
        pd.testing.assert_frame_equal(singles, self.detector.detect(batch), rtol=0, atol=1e-12)

    def test_repeated_fits_match(self):
        again = NormalTrafficIsolationForest(self.config).fit(self.normal).calibrate(self.held_normal)
        self.assertEqual(again.threshold_, self.detector.threshold_)
        np.testing.assert_array_equal(again.score(self.unusual), self.detector.score(self.unusual))


if __name__ == "__main__":
    unittest.main()
