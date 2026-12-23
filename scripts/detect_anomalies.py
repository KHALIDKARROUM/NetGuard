"""Detect anomalous connections with an Isolation Forest and a One-Class SVM.

Both learn from the same normal traffic and get the same false-alarm budget, then
flag connections in the benchmark. Labels there only measure which does better.

The default data is the corrected CIC-IDS2017, which must be downloaded first (see
netguard_workflow/cicids2017.py). --dataset unsw_nb15 uses the CSV files in data/.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import joblib
import numpy as np
import pandas as pd

from netguard_workflow.anomaly_detectors import (
    IsolationForestConfig, NormalTrafficIsolationForest, NormalTrafficOneClassSVM,
    OneClassSVMConfig, normal_validation_threshold,
)
from netguard_workflow.cicids2017 import ARCHIVE, MEASUREMENTS, load_cicids2017
from netguard_workflow.features import RAW_INPUTS
from netguard_workflow.inference import runtime_versions
from netguard_workflow.workflow import (
    WorkflowConfig, file_sha256, input_signatures, load_raw_data, score_metrics, split_development,
)

COMPARED_BUDGETS = (0.01, 0.05, 0.10)
EQUAL_FALSE_ALARM_RATES = (0.01, 0.05, 0.10, 0.20)


@dataclass(frozen=True)
class Traffic:
    """One dataset, divided into the parts to learn from, calibrate on and test on."""
    normal_fit: pd.DataFrame
    validation: pd.DataFrame
    benchmark: pd.DataFrame
    measurements: tuple[str, ...]
    groups: np.ndarray  # benchmark rows sharing a group are not independent evidence
    files: tuple[Path, ...]
    limitations: str
    isolation_forest: dict  # designs that differ from the UNSW-NB15 defaults
    one_class_svm: dict


def cicids2017():
    """Learn on Monday, calibrate on Tuesday, test on Wednesday to Friday."""
    traffic = load_cicids2017(ROOT/ARCHIVE)
    monday, tuesday = (traffic.loc[traffic.day == day] for day in ("monday", "tuesday"))
    benchmark = traffic.loc[~traffic.day.isin(["monday", "tuesday"])].reset_index(drop=True)
    return Traffic(
        monday, tuesday, benchmark, MEASUREMENTS, benchmark.time.dt.floor("5min").to_numpy(), (ROOT/ARCHIVE,),
        "Normal traffic is simulated, not recorded from real users. Both designs were chosen on Tuesday's two "
        "password-guessing attacks. Two changes followed a first benchmark run: merged packets are split, and the "
        "One-Class SVM averages ten samples, because results from one sample varied widely. Each attack type comes "
        "from one capture, so the intervals do not cover other attacks. An anomaly is unusual traffic, not proof of "
        "an attack.",
        isolation_forest={"log_scale": True, "max_samples": 262_144, "trees": 100},
        # Tuesday's result is the same for gamma 3 to 30 and nu 0.01 to 0.1, but collapses below gamma 1.
        one_class_svm={"log_scale": True, "gamma": 3.0, "nu": 0.05, "samples": 10})


def unsw_nb15():
    """Use the same grouped split as the supervised models, then the separate benchmark file."""
    development, benchmark = load_raw_data(ROOT)
    fit_idx, val_idx, _ = split_development(development, WorkflowConfig())
    normal_fit = development.iloc[fit_idx].loc[lambda frame: frame.label == 0]
    return Traffic(
        normal_fit, development.iloc[val_idx], benchmark, RAW_INPUTS, input_signatures(benchmark),
        tuple(ROOT/"data"/name for name in ("UNSW_NB15_training-set.csv", "UNSW_NB15_testing-set.csv")),
        "Both designs were chosen on the validation attacks, so validation scores are optimistic. "
        "The benchmark was previously inspected. An anomaly is unusual traffic, not proof of an attack.",
        isolation_forest={}, one_class_svm={})


DATASETS = {"cicids2017": cicids2017, "unsw_nb15": unsw_nb15}


def evaluate(detector, traffic):
    """Fit, calibrate and detect; return the detections and how good they are."""
    validation, benchmark = traffic.validation, traffic.benchmark
    started = time.perf_counter()
    detector.fit(traffic.normal_fit)
    fit_seconds = time.perf_counter()-started
    normal = validation.label.to_numpy() == 0
    detector.calibrate(validation.loc[normal])
    validation_scores = detector.score(validation)
    started = time.perf_counter()
    detected = detector.detect(benchmark)
    scoring_seconds = time.perf_counter()-started

    budget = detector.config.max_false_positive_rate
    operating_points = []
    for allowed in sorted({*COMPARED_BUDGETS, budget}):
        threshold = normal_validation_threshold(validation_scores[normal], allowed)
        operating_points.append({
            "false_positive_budget": allowed, "used": allowed == budget,
            "validation": score_metrics(validation.label, validation_scores, threshold),
            "benchmark": score_metrics(benchmark.label, detected.anomaly_score, threshold),
        })
    distinct = ~benchmark.duplicated([*traffic.measurements, "label"])
    attacks = benchmark.label == 1
    return detected, {
        "configuration": asdict(detector.config), "threshold": detector.threshold_,
        "fit_seconds": fit_seconds, "scoring_ms_per_1000": 1e6*scoring_seconds/len(benchmark),
        "benchmark_anomalies": int(detected.is_anomaly.sum()), "operating_points": operating_points,
        "benchmark_repeats_counted_once": score_metrics(
            benchmark.label[distinct], detected.anomaly_score[distinct], detector.threshold_),
        "benchmark_family_recall": detected.is_anomaly[attacks].groupby(benchmark.attack_cat[attacks]).mean().to_dict(),
    }


def paired_differences(labels, first, second, groups, *, repeats=400, seed=42):
    """Alert rates of the second detector minus the first, with 95% intervals.

    Resamples whole groups, because rows within one are not independent evidence.
    """
    attack = np.asarray(labels) == 1
    change = np.asarray(second, dtype=np.float64) - np.asarray(first, dtype=np.float64)
    _, group = np.unique(groups, return_inverse=True)
    totals = np.column_stack([np.bincount(group, weights=values) for values in (
        attack, ~attack, change*attack, change*~attack)])
    rng = np.random.default_rng(seed)
    share = np.full(len(totals), 1/len(totals))
    draws = np.array([rng.multinomial(len(totals), share) @ totals for _ in range(repeats)])
    result = {}
    for name, rows, changed in (("recall", 0, 2), ("false_positive_rate", 1, 3)):
        low, high = np.percentile(draws[:, changed]/draws[:, rows], [2.5, 97.5])
        result[name] = {"difference": float(totals[:, changed].sum()/totals[:, rows].sum()),
                        "ci_low": float(low), "ci_high": float(high)}
    return result


def compare_at_equal_false_alarms(labels, scores, groups, types):
    """Compare two detectors' recall when both raise the same share of false alarms.

    A shared validation budget does not ensure this: each threshold lets through
    a different share of new normal traffic. This only describes the scores; the
    detectors never use these thresholds. Averaging over attack types stops the
    few types with the most connections from deciding the result.
    """
    attack = np.asarray(labels) == 1
    types = np.asarray(types)[attack]
    rows = []
    for rate in EQUAL_FALSE_ALARM_RATES:
        alerts = {name: values >= normal_validation_threshold(values[~attack], rate)
                  for name, values in scores.items()}
        rows.append({"false_positive_rate": rate,
                     "recall": {name: float(values[attack].mean()) for name, values in alerts.items()},
                     "recall_averaged_over_types": {
                         name: float(pd.Series(values[attack]).groupby(types).mean().mean())
                         for name, values in alerts.items()},
                     "recall_difference": paired_differences(labels, *alerts.values(), groups)["recall"]})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=DATASETS, default="cicids2017")
    parser.add_argument("--max-false-positive-rate", type=float,
                        default=IsolationForestConfig.max_false_positive_rate,
                        help="share of normal validation connections allowed to raise an alert")
    parser.add_argument("--seed", type=int, default=IsolationForestConfig.seed,
                        help="random choices of both models; compare several to see how much luck matters")
    parser.add_argument("--output-dir", type=Path, default=ROOT/"artifacts",
                        help="parent of the <model>/<dataset> result folders")
    parser.add_argument("--report", type=Path, help="default: data/reports/anomaly_detectors_<dataset>.json")
    args = parser.parse_args()
    report_path = args.report or ROOT/f"data/reports/anomaly_detectors_{args.dataset}.json"
    budget = args.max_false_positive_rate

    print(f"Loading {args.dataset}...", flush=True)
    traffic = DATASETS[args.dataset]()
    benchmark = traffic.benchmark
    shared = {"seed": args.seed, "max_false_positive_rate": budget, "measurements": traffic.measurements}
    detectors = {
        "isolation_forest": NormalTrafficIsolationForest(
            IsolationForestConfig(**shared, **traffic.isolation_forest)),
        "one_class_svm": NormalTrafficOneClassSVM(OneClassSVMConfig(**shared, **traffic.one_class_svm)),
    }
    identity = [column for column in ("day", "time", "id") if column in benchmark]

    detections, results = {}, {}
    for name, detector in detectors.items():
        print(f"Fitting and scoring {name}...", flush=True)
        detections[name], results[name] = evaluate(detector, traffic)
        folder = args.output_dir/name/args.dataset
        folder.mkdir(parents=True, exist_ok=True)
        joblib.dump(detector, folder/"model.joblib")
        flagged = detections[name].loc[detections[name].is_anomaly, ["anomaly_score"]]
        (flagged.join(benchmark[[*identity, *traffic.measurements, "attack_cat", "label"]])
         .sort_values("anomaly_score", ascending=False).to_csv(folder/"anomalies.csv", index=False))
    comparison = {
        "at_validation_budget": paired_differences(
            benchmark.label, *(detected.is_anomaly for detected in detections.values()), traffic.groups),
        "at_equal_benchmark_false_alarms": compare_at_equal_false_alarms(
            benchmark.label, {name: detected.anomaly_score.to_numpy() for name, detected in detections.items()},
            traffic.groups, benchmark.attack_cat),
    }
    report = {
        "created_utc": datetime.now(timezone.utc).isoformat(), "runtime": runtime_versions(),
        "dataset": args.dataset, "raw_inputs": list(traffic.measurements),
        "input_sha256": {path.name: file_sha256(path) for path in traffic.files},
        "normal_fit_rows": len(traffic.normal_fit),
        "normal_validation_rows": int((traffic.validation.label == 0).sum()),
        "models": results,
        "benchmark_one_class_svm_minus_isolation_forest": comparison,
        "limitations": traffic.limitations,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False)+"\n", encoding="utf-8", newline="\n")

    metrics = ["recall", "false_positive_rate", "precision", "f1", "roc_auc"]
    rows = [{"data": split, "model": name, "budget": point["false_positive_budget"],
             **{metric: point[split][metric] for metric in metrics}}
            for split in ("validation", "benchmark")
            for name, result in results.items() for point in result["operating_points"]]
    print("\n"+pd.DataFrame(rows).round(4).to_string(index=False))
    summary = {}
    for name, result in results.items():
        once = result["benchmark_repeats_counted_once"]
        summary[name] = {
            "flagged connections": result["benchmark_anomalies"],
            "recall, repeats counted once": once["recall"],
            "false alarms, repeats counted once": once["false_positive_rate"],
            "ROC AUC, repeats counted once": once["roc_auc"],
            "fit seconds": result["fit_seconds"], "ms per 1,000 connections": result["scoring_ms_per_1000"],
            **{f"{family} caught": share for family, share in result["benchmark_family_recall"].items()},
        }
    print(f"\nAt the {budget:.0%} budget on the benchmark:")
    print(pd.DataFrame(summary).round(3).to_string())
    print("\nOne-Class SVM minus Isolation Forest, with 95% intervals:")
    for name, value in comparison["at_validation_budget"].items():
        print(f"  {name}: {value['difference']:+.1%} [{value['ci_low']:+.1%}, {value['ci_high']:+.1%}]")
    print("\nShare of attacks caught when both raise the same share of false alarms:")
    print(pd.DataFrame([{"false_alarms": row["false_positive_rate"], **row["recall"], **row["recall_difference"],
                         **{f"{name}, average over types": share
                            for name, share in row["recall_averaged_over_types"].items()}}
                        for row in comparison["at_equal_benchmark_false_alarms"]]).round(3).to_string(index=False))
    print(f"\nFlagged connections: {args.output_dir}/<model>/{args.dataset}/anomalies.csv\nReport: {report_path}")


if __name__ == "__main__":
    main()
