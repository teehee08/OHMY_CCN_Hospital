"""Compare same-time SNF choices on the near-critical CCN scenarios."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from statistics import mean

from brooklyn_replay_io import file_hash, read_gzip, read_json, write_csv, write_gzip, write_json
from run_brooklyn_2024_turnover import OUTPUT as TURNOVER, SEEDS, wait_stats


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "outputs/brooklyn-2024-turnover-snf-choice"
QUEUE_METRICS = ("mean_daily_backlog", "mean_time_weighted_backlog", "mean_end_backlog")
SAVINGS_METRICS = ("mean_wait_hours", "p90_wait_hours", *QUEUE_METRICS)


def measure(scenario, result):
    start = scenario["warmup_days"] * 24
    end = start + scenario["measurement_days"] * 24
    waits = []
    waited = 0.0
    admissions = {}
    if len(result["patients"]) != len(scenario["patients"]):
        raise ValueError("Every patient must have an actual admission")
    for patient, booking in zip(scenario["patients"], result["patients"], strict=True):
        patient_id, ready = patient["patient_id"], patient["ready_hour"]
        if booking["patient_id"] != patient_id or booking["ready_hour"] != ready:
            raise ValueError("Patient IDs and ready times must match the scenario")
        admission = booking["admission_hour"]
        if admission < ready:
            raise ValueError("An actual admission preceded readiness")
        waited += max(0, min(admission, end) - max(ready, start))
        if start <= ready < end:
            waits.append(admission - ready)
            admissions[patient_id] = admission
    days = result["daily"][scenario["warmup_days"]:]
    if len(days) != scenario["measurement_days"]:
        raise ValueError("The original fixed measurement window must be retained")
    metrics = {**wait_stats(waits), "mean_daily_backlog": mean(d["waiting_end"] for d in days),
               "mean_time_weighted_backlog": waited / (end - start), "mean_end_backlog": days[-1]["waiting_end"]}
    return metrics, waits, admissions


def near_scenarios(turnover):
    manifest = read_json(turnover / "summary.json")
    if manifest["seeds"] != list(SEEDS):
        raise ValueError("The turnover results must contain the five near-critical seeds")
    paths = {seed: turnover / "scenarios" / "near" / f"seed_{seed}" / "scenario.json" for seed in SEEDS}
    return manifest, paths


def fingerprint_files(paths):
    return {name: file_hash(path) for name, path in paths.items()}


def run(output, *, turnover=TURNOVER):
    from brooklyn_turnover_snf_choice import replay_with_choice

    output = output.resolve()
    turnover = turnover.resolve()
    if output.exists() or output.is_relative_to(turnover):
        raise ValueError("Choose a new output directory outside the turnover results")
    manifest, scenarios = near_scenarios(turnover)
    reference = next(row["ccn"] for row in manifest["cases"] if row["case"] == "near")
    inputs = {"turnover/summary.json": turnover / "summary.json"}
    inputs.update({f"code/{name}": ROOT / name for name in
                   (Path(__file__).name, "brooklyn_turnover_snf_choice.py", "brooklyn_turnover_online.py")})
    for scenario in scenarios.values():
        for path in (scenario, scenario.with_name("ccn.json.gz")):
            inputs[f"turnover/{path.relative_to(turnover).as_posix()}"] = path
    protected = fingerprint_files(inputs)
    output.mkdir(parents=True, exist_ok=False)
    observations = {label: [] for label in ("baseline", "choice")}
    pooled_waits = {label: [] for label in observations}
    paired = {"earlier": 0, "later": 0, "same": 0}
    runs, artifacts = [], []
    for seed, scenario_path in scenarios.items():
        baseline_path = scenario_path.with_name("ccn.json.gz")
        scenario = read_json(scenario_path)
        if scenario["case"] != "near" or scenario["seed"] != seed:
            raise ValueError("Use the original near-critical inputs")
        baseline = read_gzip(baseline_path)
        choice = replay_with_choice(scenario)
        per_seed = {}
        booking_times = {}
        for label, result in (("baseline", baseline), ("choice", choice)):
            metrics, waits, booking_times[label] = measure(scenario, result)
            observations[label].append(metrics)
            pooled_waits[label].extend(waits)
            per_seed[label] = metrics
        switch_count = len(choice["switches"])
        moved = {"earlier": 0, "later": 0, "same": 0}
        for pid, before in booking_times["baseline"].items():
            after = booking_times["choice"][pid]
            moved["earlier" if after < before else "later" if after > before else "same"] += 1
        for label, count in moved.items():
            paired[label] += count
        folder = output / f"seed_{seed}"
        folder.mkdir()
        path = folder / "ccn_choice.json.gz"
        write_gzip(path, choice)
        scenario_name = scenario_path.relative_to(turnover).as_posix()
        baseline_name = baseline_path.relative_to(turnover).as_posix()
        artifacts.append({"seed": seed, "variant": path.relative_to(output).as_posix(),
                          "variant_sha256": file_hash(path), "scenario": scenario_name,
                          "scenario_sha256": protected[f"turnover/{scenario_name}"], "baseline": baseline_name,
                          "baseline_sha256": protected[f"turnover/{baseline_name}"]})
        runs.append({"seed": seed, **{f"{label}_{key}": value for label, stats in per_seed.items()
                                     for key, value in stats.items()}, "switches": switch_count,
                     "switches_in_measurement": sum(scenario["warmup_days"] * 24 <= row["admission_hour"]
                                                     < (scenario["warmup_days"] + scenario["measurement_days"]) * 24
                                                     for row in choice["switches"]), **moved})
        print(f"Seed {seed}: {per_seed['baseline']['mean_wait_hours']:.2f}h -> "
              f"{per_seed['choice']['mean_wait_hours']:.2f}h; {switch_count} same-time changes", flush=True)
    if fingerprint_files(inputs) != protected:
        raise ValueError("The inputs or implementation changed during the same-time comparison")
    summary = {label: {**wait_stats(pooled_waits[label]),
                       **{key: mean(r[key] for r in values) for key in QUEUE_METRICS}}
               for label, values in observations.items()}
    if not math.isclose(summary["baseline"]["mean_wait_hours"], reference["mean_wait_hours"], abs_tol=1e-9):
        raise ValueError("The baseline traces do not match the turnover summary")
    summary["saved"] = {key: summary["baseline"][key] - summary["choice"][key] for key in SAVINGS_METRICS}
    summary["saved_percent"] = {key: 100 * value / summary["baseline"][key] if summary["baseline"][key] else None
                                for key, value in summary["saved"].items()}
    summary.update(case="near", seeds=[row["seed"] for row in runs],
                   switches=sum(r["switches"] for r in runs),
                   switches_in_measurement=sum(r["switches_in_measurement"] for r in runs),
                   measured_patients_paired=paired, artifacts=artifacts, input_sha256=protected,
                   definitions={"waits": "Observation-period arrivals followed to admission, pooled across seeds.",
                                "mean_daily_backlog": "Mean day-end queue across the 180 observation days and five seeds.",
                                "mean_time_weighted_backlog": "Mean number in queue over continuous observation time, including carry-in.",
                                "mean_end_backlog": "Mean queue immediately before the end of observation across the five seeds."})
    write_csv(output / "runs.csv", runs)
    write_json(output / "summary.json", summary)
    print(json.dumps({name: summary[name] for name in ("baseline", "choice", "saved")}), flush=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--turnover-dir", type=Path, default=TURNOVER)
    args = parser.parse_args()
    run(args.output_dir, turnover=args.turnover_dir)
