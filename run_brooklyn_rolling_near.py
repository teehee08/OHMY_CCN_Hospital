"""Compare 48-hour rolling SNF choices on the near-critical cohort."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
from statistics import mean

from brooklyn_replay_io import file_hash, read_gzip, read_json, write_csv, write_gzip, write_json
from run_brooklyn_2024_turnover import OUTPUT as TURNOVER, wait_stats
from run_brooklyn_near_snf_choice import OUTPUT as BASELINE, QUEUE_METRICS, fingerprint_files, measure, near_scenarios


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "outputs/brooklyn-2024-turnover-rolling"
HORIZONS = {"h6": 6, "h48": 48}
COMPARISONS = ("mean_wait_hours", "p90_wait_hours", *QUEUE_METRICS)


def near_forecast(turnover):
    calibration = read_json(turnover / "calibration.json")
    load = next(row for row in calibration["loads"] if row["case"] == "near")
    rates = {hospital["hospital_id"]: hospital["any_snf_per_day"] * load["assumed_share_of_13_to_any_snf"]
             for hospital in calibration["hospitals"]}
    return load, rates


def paired_counts(before, after):
    if before.keys() != after.keys():
        raise ValueError("The policies must admit the same observations")
    offsets = [after[pid] - start for pid, start in before.items()]
    return {"earlier": sum(delta < 0 for delta in offsets), "later": sum(delta > 0 for delta in offsets),
            "same": sum(delta == 0 for delta in offsets)}


def run(output, *, turnover=TURNOVER, choice=BASELINE):
    from brooklyn_rolling_online import replay
    from brooklyn_rolling_planner import (CONFIRMATION_DELAY_DISTRIBUTION, DECISION_HOURS,
                                          FORECAST_SAMPLES, WILLINGNESS_PROBABILITY, RollingSelector)

    output = output.resolve()
    turnover, choice = turnover.resolve(), choice.resolve()
    if output.exists() or output.is_relative_to(choice) or output.is_relative_to(turnover):
        raise ValueError("Use a new output directory outside the input directories")
    _, scenarios = near_scenarios(turnover)
    source = read_json(choice / "summary.json")
    baselines = {seed: choice / f"seed_{seed}" / "ccn_choice.json.gz" for seed in scenarios}
    if source["seeds"] != list(scenarios) or [row["seed"] for row in source["artifacts"]] != list(scenarios):
        raise ValueError("The same-time comparison must use the same near-critical seeds")
    inputs = {"turnover/calibration.json": turnover / "calibration.json", "turnover/summary.json": turnover / "summary.json",
              "choice/summary.json": choice / "summary.json"}
    inputs.update({f"code/{name}": ROOT / name for name in
                   (Path(__file__).name, "brooklyn_rolling_online.py", "brooklyn_rolling_planner.py",
                    "brooklyn_turnover_online.py")})
    inputs.update({f"turnover/{path.relative_to(turnover).as_posix()}": path for path in scenarios.values()})
    inputs.update({f"choice/{path.relative_to(choice).as_posix()}": path for path in baselines.values()})
    protected = fingerprint_files(inputs)
    near_load, forecast_rates = near_forecast(turnover)
    labels = ("baseline", *HORIZONS)
    pooled = {name: [] for name in labels}
    count_deltas = {"baseline": Counter(), "h6": Counter()}
    runs, artifacts = [], []
    output.mkdir(parents=True)
    for artifact in source["artifacts"]:
        seed = artifact["seed"]
        case, original = scenarios[seed], baselines[seed]
        scenario_name, baseline_name = case.relative_to(turnover).as_posix(), original.relative_to(choice).as_posix()
        scenario_sha256 = protected[f"turnover/{scenario_name}"]
        baseline_sha256 = protected[f"choice/{baseline_name}"]
        if (artifact["scenario"] != scenario_name or artifact["variant"] != baseline_name
                or artifact["scenario_sha256"] != scenario_sha256 or artifact["variant_sha256"] != baseline_sha256):
            raise ValueError(f"The same-time output does not match its manifest for seed {seed}")
        scenario = read_json(case)
        if (scenario["case"] != "near" or scenario["seed"] != seed or scenario["decision_interval_hours"] != DECISION_HOURS
                or scenario["load"] != near_load):
            raise ValueError("The experiment requires the original six-hour near-critical case")
        folder = output / f"seed_{seed}"
        folder.mkdir()
        decisions = {}
        row = {"seed": seed}
        result_files = {"seed": seed, "scenario": scenario_name, "scenario_sha256": scenario_sha256,
                        "baseline": baseline_name, "baseline_sha256": baseline_sha256}
        baseline = read_gzip(original)
        for policy in labels:
            if policy == "baseline":
                result = baseline
            else:
                selector = RollingSelector(
                    horizon_hours=HORIZONS[policy], confirmation_seed=seed + 400_000,
                    forecast_rates_per_day=forecast_rates,
                    arrival_until_hour=24 * (scenario["warmup_days"] + scenario["measurement_days"]),
                )
                result = replay(scenario, selector)
                result["switches"] = selector.switches
                result["diagnostics"] = selector.diagnostics
                if any(not switch["willing"] or switch["confirmation_hour"] > switch["admission_hour"]
                       or switch["planned_admission_hour"] != switch["admission_hour"]
                       for switch in result["switches"]):
                    raise ValueError("A changed destination must be willing, confirmed and same-time")
                path = folder / f"{policy}.json.gz"
                write_gzip(path, result)
                result_files[f"{policy}_path"] = path.relative_to(output).as_posix()
                result_files[f"{policy}_sha256"] = file_hash(path)
            metrics, waits, decisions[policy] = measure(scenario, result)
            pooled[policy].extend(waits)
            row.update({f"{policy}_{key}": value for key, value in metrics.items()})
            row[f"{policy}_switches"] = len(result["switches"])
        for policy in count_deltas:
            counts = paired_counts(decisions[policy], decisions["h48"])
            count_deltas[policy].update(counts)
            row.update({f"h48_vs_{policy}_{key}": value for key, value in counts.items()})
        runs.append(row)
        artifacts.append(result_files)
        print(f"Seed {seed}: same-time {row['baseline_mean_wait_hours']:.2f}h, "
              f"gated 6h {row['h6_mean_wait_hours']:.2f}h, rolling 48h {row['h48_mean_wait_hours']:.2f}h", flush=True)
    if fingerprint_files(inputs) != protected:
        raise ValueError("The inputs or implementation changed during the rolling comparison")
    summary = {policy: {**wait_stats(pooled[policy]),
                       **{key: mean(row[f"{policy}_{key}"] for row in runs) for key in QUEUE_METRICS},
                       "switches": sum(row[f"{policy}_switches"] for row in runs)} for policy in labels}
    for key in COMPARISONS:
        if not math.isclose(summary["baseline"][key], source["choice"][key], rel_tol=1e-12, abs_tol=1e-9):
            raise ValueError("The baseline traces do not match the same-time summary")
    for policy in count_deltas:
        summary[f"saving_h48_vs_{policy}"] = {key: summary[policy][key] - summary["h48"][key]
                                                for key in COMPARISONS}
    summary.update(
        case="near", seeds=list(scenarios), decision_interval_hours=DECISION_HOURS,
        horizon_hours=HORIZONS, measured_patients_paired=count_deltas, artifacts=artifacts, input_sha256=protected,
        assumptions={
            "status": "modeled_not_observed",
            "alternate_willing_probability": WILLINGNESS_PROBABILITY,
            "alternate_confirmation_delay_hours_and_probability": CONFIRMATION_DELAY_DISTRIBUTION,
            "alternative_gate": "Patient-site draws shared between H6 and H48. Requests start when ready. Successful willingness and confirmation by current tick plus an open bed are required. The original ordinary CCN proposal is presumed executable as in the source model.",
            "authorization_and_transport": "Receiving, insurance and transport readiness are represented by one synthetic delay; no site-level verified decision times or preferences are available.",
            "known_information": "Use actual ready patients and the simulated release calendar for patients already occupying beds. Model LOS of a ready patient is available for forecasting. Future actual patients are never read.",
            "forecast_rates_per_day": forecast_rates,
            "forecast": "H48 samples Poisson continuations per tick from the original near-critical generation rates by hospital, shared across compared destinations. Forecast arrivals use the receiving site's mean stay. Requests cease at the known simulated arrival cutoff.",
            "forecast_samples": FORECAST_SAMPLES,
            "commitment": "Preserve the original admitted patients in the same current batch. Forecast future tentative ordinary CCN matching within the planning window; only current destinations are committed.",
            "objective": "Prefer lower projected queue-hours plus one 6-hour terminal queue charge, then retain harder-to-replace beds when ties remain. H6 applies the same gate with same-time scarcity ranking.",
            "resources": "Frozen turnover-based operating bed capacities and stay formula. Role-specific clinical staffing and urgency remain outside this wait-only comparison.",
        },
    )
    write_csv(output / "runs.csv", runs)
    write_json(output / "summary.json", summary)
    print(json.dumps({key: summary[key] for key in (*labels, "saving_h48_vs_baseline", "saving_h48_vs_h6")}),
          flush=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--turnover-dir", type=Path, default=TURNOVER)
    parser.add_argument("--choice-dir", type=Path, default=BASELINE)
    args = parser.parse_args()
    run(args.output_dir, turnover=args.turnover_dir, choice=args.choice_dir)
