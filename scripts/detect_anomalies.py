"""Detect anomalous UNSW-NB15 connections with a normal-only Isolation Forest.

Fits and calibrates on the development CSV, then flags connections in the
benchmark CSV. Labels there only measure the result.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import joblib
import pandas as pd

from netguard_workflow.features import RAW_INPUTS
from netguard_workflow.inference import runtime_versions
from netguard_workflow.isolation_forest import (
    IsolationForestConfig, NormalTrafficIsolationForest, normal_validation_threshold,
)
from netguard_workflow.workflow import (
    WorkflowConfig, file_sha256, load_raw_data, score_metrics, split_development,
)

COMPARED_BUDGETS = (0.01, 0.05, 0.10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-false-positive-rate", type=float,
                        default=IsolationForestConfig.max_false_positive_rate,
                        help="share of normal validation connections allowed to raise an alert")
    parser.add_argument("--output-dir", type=Path, default=ROOT/"artifacts/isolation_forest")
    parser.add_argument("--report", type=Path, default=ROOT/"data/reports/isolation_forest_detection.json")
    args = parser.parse_args()
    config = IsolationForestConfig(max_false_positive_rate=args.max_false_positive_rate)

    development, benchmark = load_raw_data(ROOT)
    print("Splitting development traffic (same grouped split as the supervised models)...", flush=True)
    fit_idx, val_idx, _ = split_development(development, WorkflowConfig(seed=config.seed))
    normal_fit = development.iloc[fit_idx].loc[lambda frame: frame.label == 0]
    validation = development.iloc[val_idx]
    normal_validation = validation.loc[validation.label == 0]

    print(f"Fitting on {len(normal_fit):,} normal connections...", flush=True)
    detector = NormalTrafficIsolationForest(config).fit(normal_fit).calibrate(normal_validation)
    validation_scores = detector.score(validation)
    normal_scores = validation_scores[validation.label.to_numpy() == 0]
    detected = detector.detect(benchmark)

    operating_points = []
    for budget in sorted({*COMPARED_BUDGETS, config.max_false_positive_rate}):
        threshold = normal_validation_threshold(normal_scores, budget)
        operating_points.append({
            "false_positive_budget": budget, "used": budget == config.max_false_positive_rate,
            "validation": score_metrics(validation.label, validation_scores, threshold),
            "benchmark": score_metrics(benchmark.label, detected.anomaly_score, threshold),
        })
    attacks = benchmark.label == 1
    families = (detected.is_anomaly[attacks].groupby(benchmark.attack_cat[attacks])
                .agg(attack_rows="size", recall="mean").sort_values("recall", ascending=False))

    args.output_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(detector, args.output_dir/"model.joblib")
    columns = ["id", *RAW_INPUTS, "attack_cat", "label"]
    anomalies = (detected.loc[detected.is_anomaly, ["anomaly_score"]].join(benchmark[columns])
                 .sort_values("anomaly_score", ascending=False))
    anomalies.to_csv(args.output_dir/"anomalies.csv", index=False)
    report = {
        "created_utc": datetime.now(timezone.utc).isoformat(), "runtime": runtime_versions(),
        "configuration": asdict(config), "raw_inputs": list(RAW_INPUTS),
        "input_sha256": {name: file_sha256(ROOT/"data"/name) for name in (
            "UNSW_NB15_training-set.csv", "UNSW_NB15_testing-set.csv")},
        "normal_fit_rows": len(normal_fit), "normal_validation_rows": len(normal_validation),
        "threshold": detector.threshold_, "benchmark_anomalies": len(anomalies),
        "operating_points": operating_points,
        "benchmark_attack_families": families.reset_index().to_dict(orient="records"),
        "limitations": "The design was chosen on the validation attacks, so validation scores are optimistic. "
                       "The benchmark was previously inspected. An anomaly is unusual traffic, not proof of an attack.",
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, allow_nan=False)+"\n", encoding="utf-8", newline="\n")

    print(f"\n{len(anomalies):,} of {len(benchmark):,} benchmark connections flagged as anomalies\n")
    names = ["recall", "false_positive_rate", "precision", "f1", "roc_auc"]
    print(pd.DataFrame([{"budget": point["false_positive_budget"], "data": split,
                         **{name: point[split][name] for name in names}}
                        for point in operating_points for split in ("validation", "benchmark")])
          .round(4).to_string(index=False))
    print(f"\nAttack families caught at the {config.max_false_positive_rate:.0%} budget:")
    print(families.round(4).to_string())
    print(f"\nAnomalies: {args.output_dir/'anomalies.csv'}\nReport: {args.report}")


if __name__ == "__main__":
    main()
