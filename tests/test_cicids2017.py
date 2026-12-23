"""The CIC-IDS2017 loader maps names, units and labels correctly (checked on a tiny made-up archive)."""
import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

from netguard_workflow.anomaly_detectors import (
    IsolationForestConfig, NormalTrafficIsolationForest, NormalTrafficOneClassSVM, OneClassSVMConfig,
)
from netguard_workflow.cicids2017 import DAYS, MEASUREMENTS, NOT_A_CONNECTION, SOURCE, load_cicids2017


def day_csv(day, flows):
    """Columns as in the published files, plus one the loader must ignore."""
    return pd.DataFrame([{
        "id": number, "Flow ID": flow, "Timestamp": f"2017-07-0{3+DAYS.index(day)} 12:00:0{number}.250000",
        "Flow Duration": microseconds, "Total Fwd Packet": 4, "Total Bwd packets": 2,
        "Total Length of Fwd Packet": 1000, "Total Length of Bwd Packet": 4000 if flow == "b" else 500,
        "Fwd Header Length": -1, "Label": label, "Attempted Category": attempted,
    } for number, (flow, microseconds, label, attempted) in enumerate(flows, 1)]).to_csv(index=False)


class LoaderChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.archive = Path(cls.folder.name)/"flows.zip"
        with zipfile.ZipFile(cls.archive, "w") as files:
            for day in DAYS:
                flows = [("a", 2_000_000, "BENIGN", -1), (NOT_A_CONNECTION, 5, "BENIGN", -1)]
                if day == "friday":
                    flows += [("b", 0, "DDoS", -1), ("c", 9, "Botnet - Attempted", 4)]
                files.writestr(f"{day}.csv", day_csv(day, flows))
        cls.traffic = load_cicids2017(cls.archive)

    def test_units_follow_the_project_names(self):
        row = self.traffic.iloc[0]
        self.assertEqual((row.sbytes, row.dbytes, row.spkts, row.dpkts), (1000, 500, 4, 2))
        self.assertEqual((row.dur, row.rate), (2.0, 3.0))
        self.assertEqual((row.sload, row.dload), (4000.0, 2000.0))

    def test_connections_without_a_duration_have_no_speed(self):
        instant = self.traffic.loc[self.traffic.dur == 0]
        self.assertEqual(instant[["rate", "sload", "dload"]].to_numpy().tolist(), [[0.0, 0.0, 0.0]])

    def test_merged_packets_are_split_again(self):
        self.assertEqual(self.traffic.loc[self.traffic.dbytes == 4000, "dpkts"].tolist(), [3])

    def test_only_completed_attacks_are_labelled_as_attacks(self):
        friday = self.traffic.loc[self.traffic.day == "friday"]
        self.assertEqual(friday.attack_cat.tolist(), ["Normal", "DDoS", "Normal"])
        self.assertEqual(friday.label.tolist(), [0, 1, 0])
        self.assertEqual(friday.attempted.tolist(), [False, False, True])

    def test_packets_that_are_not_connections_are_left_out(self):
        self.assertEqual(self.traffic.groupby("day").size().to_dict(), {**dict.fromkeys(DAYS, 1), "friday": 3})

    def test_a_missing_archive_says_where_to_get_it(self):
        with self.assertRaisesRegex(FileNotFoundError, SOURCE):
            load_cicids2017(Path(self.folder.name)/"absent.zip")


class EightMeasurementChecks(unittest.TestCase):
    """This dataset has no time-to-live values, so the detectors must work without them."""

    def test_detectors_use_exactly_the_configured_measurements(self):
        rng = np.random.default_rng(0)
        normal = pd.DataFrame(rng.uniform(1, 2, (400, 8)), columns=list(MEASUREMENTS))
        for detector in (
            NormalTrafficIsolationForest(IsolationForestConfig(trees=40, threads=1, measurements=MEASUREMENTS)),
            NormalTrafficOneClassSVM(OneClassSVMConfig(fit_rows=200, measurements=MEASUREMENTS)),
            NormalTrafficOneClassSVM(OneClassSVMConfig(
                fit_rows=200, gamma=3.0, nu=.05, log_scale=True, measurements=MEASUREMENTS)),
        ):
            with self.subTest(detector.config):
                detector.fit(normal).calibrate(normal)
                self.assertTrue(detector.detect(normal*100).is_anomaly.all())
                np.testing.assert_array_equal(detector.score(normal.assign(sttl=9)), detector.score(normal))
                with self.assertRaisesRegex(ValueError, "Missing required raw measurements"):
                    detector.score(normal.drop(columns="dload"))
                with self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                    detector.score(normal.assign(dur=np.inf))


if __name__ == "__main__":
    unittest.main()
