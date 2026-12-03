"""Compare current-round CCN and two 48-hour forecasts on paired arrival patterns."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import math
from pathlib import Path
from statistics import mean

from brooklyn_rolling_online import replay
from brooklyn_rolling_planner import (CONFIRMATION_DELAY_DISTRIBUTION, DECISION_HOURS, FORECAST_SAMPLES,
                                      WILLINGNESS_PROBABILITY, RollingSelector)
from brooklyn_replay_io import file_hash, read_gzip, read_json, write_csv, write_gzip, write_json
from run_brooklyn_2024_turnover import OUTPUT as TURNOVER, wait_stats
from run_brooklyn_near_snf_choice import QUEUE_METRICS, fingerprint_files, measure, near_scenarios
from run_brooklyn_rolling_near import OUTPUT as ROLLING, near_forecast


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "outputs/brooklyn-2024-turnover-rolling-arrivals"
ARRIVALS = ("original", "afternoon")
POLICIES = {
    "ccn": (6, "sampled"),
    "rolling_mean": (48, "mean"),
    "rolling_sampled": (48, "sampled"),
}
COMPARISONS = {
    "mean_vs_ccn": ("ccn", "rolling_mean"),
    "sampled_vs_mean": ("rolling_mean", "rolling_sampled"),
    "sampled_vs_ccn": ("ccn", "rolling_sampled"),
}
PRIOR_POLICIES = {"ccn": "h6", "rolling_sampled": "h48"}


def afternoon_arrivals(scenario):
    """Compress each original calendar day into [12:00, 18:00), preserving order."""
    patients = []
    for row in scenario["patients"]:
        day_start = 24 * (row["ready_hour"] // 24)
        ready = day_start + 12 + (row["ready_hour"] - day_start) / 4
        patients.append({**row, "ready_hour": min(ready, math.nextafter(day_start + 18, day_start))})
    return {**scenario, "patients": patients}


def run_case(output, seed, pattern, turnover, rolling, source, forecast_rates, near_load):
    scenario = read_json(source)
    if (scenario["case"] != "near" or scenario["seed"] != seed or scenario["load"] != near_load
            or scenario["decision_interval_hours"] != DECISION_HOURS):
        raise ValueError("Use the original six-hour near-critical cohort")
    folder = output / f"seed_{seed}" / pattern
    folder.mkdir(parents=True)
    artifact = {"seed": seed, "arrival_pattern": pattern, "source_scenario": source.relative_to(turnover).as_posix(),
                "source_scenario_sha256": file_hash(source), "results": {}}
    if pattern == "afternoon":
        scenario = afternoon_arrivals(scenario)
        scenario_path = folder / "scenario.json"
        write_json(scenario_path, scenario)
        artifact.update(scenario_path=scenario_path.relative_to(output).as_posix(),
                        scenario_sha256=file_hash(scenario_path))
    else:
        artifact.update(scenario_path=artifact["source_scenario"], scenario_sha256=artifact["source_scenario_sha256"])

    start = scenario["warmup_days"] * 24
    end = start + scenario["measurement_days"] * 24
    rows, waits = [], {}
    for policy, (horizon, mode) in POLICIES.items():
        selector = RollingSelector(horizon, seed + 400_000, forecast_rates_per_day=forecast_rates,
                                   arrival_until_hour=end, forecast_mode=mode)
        result = replay(scenario, selector)
        result.update(switches=selector.switches, diagnostics=selector.diagnostics)
        if pattern == "original" and policy in PRIOR_POLICIES:
            reference = rolling / f"seed_{seed}" / f"{PRIOR_POLICIES[policy]}.json.gz"
            if result != read_gzip(reference):
                raise ValueError(f"{seed} {policy} differs from the original-arrival rolling result")
        metrics, waits[policy], _ = measure(scenario, result)
        rows.append({"seed": seed, "arrival_pattern": pattern, "policy": policy, **metrics,
                     "switches": len(selector.switches)})
        path = folder / f"{policy}.json.gz"
        write_gzip(path, result)
        artifact["results"][policy] = {"path": path.relative_to(output).as_posix(), "sha256": file_hash(path)}
    floors = [math.ceil(ready / DECISION_HOURS) * DECISION_HOURS - ready
              for row in scenario["patients"] if start <= (ready := row["ready_hour"]) < end]
    return {"rows": rows, "waits": waits, "artifact": artifact, "cadence_floors": floors}


def summarize(runs):
    totals, comparisons, seed_outcomes, cadence_floors = {}, {}, {}, {}
    for pattern in ARRIVALS:
        cases = [case for case in runs if case["artifact"]["arrival_pattern"] == pattern]
        cadence_floors[pattern] = mean(floor for case in cases for floor in case["cadence_floors"])
        totals[pattern] = {
            policy: {**wait_stats([wait for case in cases for wait in case["waits"][policy]]),
                     **{metric: mean(row[metric] for case in cases for row in case["rows"] if row["policy"] == policy)
                        for metric in QUEUE_METRICS},
                     "switches": sum(row["switches"] for case in cases for row in case["rows"] if row["policy"] == policy)}
            for policy in POLICIES
        }
        comparisons[pattern], seed_outcomes[pattern] = {}, {}
        seed_means = [{row["policy"]: row["mean_wait_hours"] for row in case["rows"]} for case in cases]
        for label, (before, after) in COMPARISONS.items():
            comparisons[pattern][label] = {metric: totals[pattern][before][metric] - totals[pattern][after][metric]
                                           for metric in ("mean_wait_hours", "p90_wait_hours", *QUEUE_METRICS)}
            differences = [values[before] - values[after] for values in seed_means]
            seed_outcomes[pattern][label] = {"improved": sum(delta > 0 for delta in differences),
                                             "tied": sum(delta == 0 for delta in differences),
                                             "worsened": sum(delta < 0 for delta in differences)}
    return {"arrivals": totals, "comparisons": comparisons, "paired_mean_wait_seed_counts": seed_outcomes,
            "mean_cadence_floor_hours": cadence_floors}


def run(output, workers, *, turnover=TURNOVER, rolling=ROLLING):
    output = output.resolve()
    turnover, rolling = turnover.resolve(), rolling.resolve()
    if output.exists() or any(output.is_relative_to(path) for path in (turnover, rolling)):
        raise ValueError("Use a fresh output directory outside the input directories")
    if workers < 1:
        raise ValueError("The worker count must be positive")
    _, scenarios = near_scenarios(turnover)
    reference = read_json(rolling / "summary.json")
    if reference["seeds"] != list(scenarios) or [row["seed"] for row in reference["artifacts"]] != list(scenarios):
        raise ValueError("The rolling results must contain the same near-critical seeds")
    inputs = {"turnover/calibration.json": turnover / "calibration.json", "turnover/summary.json": turnover / "summary.json",
              "rolling/summary.json": rolling / "summary.json"}
    inputs.update({f"code/{name}": ROOT / name for name in
                   (Path(__file__).name, "brooklyn_rolling_online.py", "brooklyn_rolling_planner.py",
                    "brooklyn_turnover_online.py")})
    for seed, scenario in scenarios.items():
        inputs[f"turnover/{scenario.relative_to(turnover).as_posix()}"] = scenario
        for policy in PRIOR_POLICIES.values():
            name = f"seed_{seed}/{policy}.json.gz"
            inputs[f"rolling/{name}"] = rolling / name
    protected = fingerprint_files(inputs)
    for artifact in reference["artifacts"]:
        seed = artifact["seed"]
        scenario_name = scenarios[seed].relative_to(turnover).as_posix()
        if artifact["scenario"] != scenario_name or artifact["scenario_sha256"] != protected[f"turnover/{scenario_name}"]:
            raise ValueError(f"The original rolling and arrival-comparison scenarios differ for seed {seed}")
        for policy in PRIOR_POLICIES.values():
            name = f"seed_{seed}/{policy}.json.gz"
            if artifact[f"{policy}_path"] != name or artifact[f"{policy}_sha256"] != protected[f"rolling/{name}"]:
                raise ValueError(f"The original rolling output does not match its manifest for seed {seed} {policy}")
    near_load, forecast_rates = near_forecast(turnover)
    output.mkdir(parents=True)
    jobs = [(seed, pattern) for seed in scenarios for pattern in ARRIVALS]
    completed = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        tasks = {pool.submit(run_case, output, seed, pattern, turnover, rolling, scenarios[seed],
                             forecast_rates, near_load): (seed, pattern) for seed, pattern in jobs}
        for task in as_completed(tasks):
            seed, pattern = tasks[task]
            case = completed[seed, pattern] = task.result()
            means = ", ".join(f"{row['policy']} {row['mean_wait_hours']:.3f}h" for row in case["rows"])
            print(f"{seed} {pattern}: {means}", flush=True)
    if fingerprint_files(inputs) != protected:
        raise ValueError("The inputs or implementation changed during the arrival comparison")

    runs = [completed[job] for job in jobs]
    summary = summarize(runs)
    summary.update(
        case="near", seeds=list(scenarios), decision_interval_hours=DECISION_HOURS,
        policies={key: {"horizon_hours": hours, "forecast": mode if hours > DECISION_HOURS else None}
                  for key, (hours, mode) in POLICIES.items()},
        assumptions={
            "arrival_patterns": {
                "original": "Original synthetic near-critical ready timestamps.",
                "afternoon": "Map each day's ready times linearly from 00:00–24:00 into 12:00–18:00. "
                             "Retain each identified patient, per-hospital daily counts and intraday ordering.",
            },
            "forecast_rates_per_day": forecast_rates,
            "arrival_rate_expected_per_day": sum(forecast_rates.values()),
            "forecast_mean": "One deterministic trajectory with evenly spaced arrivals per hospital at the fixed mean "
                             "rate, using fixed hospital phases on an absolute simulation clock.",
            "forecast_sampled": f"{FORECAST_SAMPLES} independently sampled Poisson trajectories per decision.",
            "forecast_information": "Both modes keep the original near-critical rates and timing assumptions in both "
                                    "arrival patterns. Previously admitted patients use modeled release times.",
            "commitment": "Replan every six hours, retain the ordinary current-tick CCN admission set and commit only "
                          "the current destinations. All policies share willingness and confirmation draws.",
            "alternate_willing_probability": WILLINGNESS_PROBABILITY,
            "alternate_confirmation_delay_hours_and_probability": CONFIRMATION_DELAY_DISTRIBUTION,
            "waits": "Pool observation arrivals across seeds and follow them until admitted.",
            "backlog": "Average the five runs over the same 180-day observation windows; report time-weighted "
                       "average, mean daily close and final close.",
            "savings": "Before minus after, so positive values indicate reductions.",
        },
        artifacts=[case["artifact"] for case in runs], input_sha256=protected,
    )
    write_csv(output / "runs.csv", (row for case in runs for row in case["rows"]))
    write_json(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--turnover-dir", type=Path, default=TURNOVER)
    parser.add_argument("--rolling-dir", type=Path, default=ROLLING)
    parser.add_argument("--workers", type=int, default=5)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    run(args.output_dir, args.workers, turnover=args.turnover_dir, rolling=args.rolling_dir)
