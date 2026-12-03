"""Build and replay the 2024 Brooklyn SNF turnover scenarios."""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import random
from statistics import mean
import time

from brooklyn_replay_io import file_hash, read_json, write_csv, write_gzip, write_json
from prepare_brooklyn_2024_turnover import NETWORK


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "outputs/brooklyn-2024-turnover"
SOURCES = ROOT / "nyc_data/brooklyn_2024/sources.json"
DAYS_IN_2024 = 366
PARTICIPATING_SHARE = .50
LOS_SHAPE = 4
WARMUP_DAYS = MEASUREMENT_DAYS = 180
DECISION_INTERVAL_HOURS = 6
LOADS = {"low": .65, "near": .92, "over": 1.12}
SEEDS = (2024, 2025, 2026, 2027, 2028)


def occupancy_observations(facility):
    """Use SNF component bed days when available, otherwise facility totals."""
    for prefix in ("hcris_snf_", "hcris_"):
        occupied = facility.get(f"{prefix}occupied_days_2024")
        available = facility.get(f"{prefix}available_days_2024")
        if occupied is not None and available and 0 < occupied <= available:
            return occupied, available, f"{prefix}2024_bed_day_ratio"
    return None


def build_calibration(sources, network):
    reference = {h["id"]: h["candidate_snf_ids"] for h in network["hospitals"]}
    snf_ids = {s["id"] for s in network["snfs"]}
    if (set(reference) != {h["hospital_id"] for h in sources["hospitals"]}
            or snf_ids != {s["snf_id"] for s in sources["snfs"]}
            or len(reference) != 13 or len(snf_ids) != 40
            or len(network["hospitals"]) != 13 or len(network["snfs"]) != 40
            or len(sources["hospitals"]) != 13 or len(sources["snfs"]) != 40):
        raise ValueError("Public sources and candidate geography must cover the same 13 hospitals and 40 SNFs")
    hospitals = []
    for hospital in sources["hospitals"]:
        options = reference[hospital["hospital_id"]]
        if not isinstance(options, list) or len(options) != 10 or len(set(options)) != 10 or not set(options) <= snf_ids:
            raise ValueError("Every hospital needs an ordered list of ten distinct modeled SNFs")
        hospitals.append({**hospital, "candidate_snf_ids": options,
                          "any_snf_per_day": hospital["annual_to_snf"] / DAYS_IN_2024})

    observations = [value for s in sources["snfs"] if (value := occupancy_observations(s)) is not None]
    occupancy_fallback = sum(count for count, _, _ in observations) / sum(total for _, total, _ in observations)
    snfs = []
    for s in sources["snfs"]:
        stays, days = s["pac_stays_fy2024"], s["pac_covered_days_fy2024"]
        los = days / stays
        admissions, discharges = s["hcris_admissions_2024"], s["hcris_discharges_2024"]
        if admissions is not None and discharges is not None:
            turnover, source = min(admissions, discharges), "min_hcris_calendar_2024_admissions_discharges"
        else:
            turnover, source = stays, "pac_fy2024_ffs_stays_proxy_for_missing_turnover"
        service_rate = PARTICIPATING_SHARE * turnover / DAYS_IN_2024
        capacity = min(s["certified_beds"], round(service_rate * los))
        observation = occupancy_observations(s)
        initial_ratio = observation[0] / observation[1] if observation else occupancy_fallback
        snfs.append({**s, "turnover_proxy_per_year": turnover, "turnover_source": source,
                     "participating_turnover_target_per_day": service_rate, "mean_los_days": los,
                     "capacity": capacity, "initial_occupancy_fraction": initial_ratio,
                     "initial_occupancy_source": observation[2] if observation else "weighted_2024_reference_bed_day_ratio",
                     "initial_occupied": round(capacity * initial_ratio),
                     "modeled_turnover_per_day": capacity / los})

    rate_by_id = {s["snf_id"]: s["modeled_turnover_per_day"] for s in snfs}
    if any(not any(rate_by_id[s] > 0 for s in h["candidate_snf_ids"]) for h in hospitals):
        raise ValueError("Every hospital needs at least one staffed destination")
    any_snf_demand = sum(h["any_snf_per_day"] for h in hospitals)
    critical = math.inf
    binding = None
    for membership in range(1, 1 << len(hospitals)):
        group = [h for index, h in enumerate(hospitals) if membership & (1 << index)]
        compatible = sorted({sid for h in group for sid in h["candidate_snf_ids"]})
        service = sum(rate_by_id[sid] for sid in compatible)
        demand = sum(h["any_snf_per_day"] for h in group)
        fraction = service / demand
        if fraction < critical:
            critical = fraction
            binding = {"hospital_ids": [h["hospital_id"] for h in group], "snf_ids": compatible,
                       "modeled_turnover_per_day": service, "any_snf_demand_per_day": demand}
    offered_loads = [{"case": name, "fraction_of_fluid_ceiling": multiple,
                      "assumed_share_of_13_to_any_snf": multiple * critical,
                      "expected_ready_per_day": multiple * critical * any_snf_demand}
                     for name, multiple in LOADS.items()]
    if any(not 0 < row["assumed_share_of_13_to_any_snf"] <= 1 for row in offered_loads):
        raise ValueError("The tested capture fractions must be between zero and one")
    return {"hospitals": hospitals, "snfs": snfs, "any_snf_discharges_per_day": any_snf_demand,
            "participating_beds": sum(s["capacity"] for s in snfs),
            "initial_occupied": sum(s["initial_occupied"] for s in snfs),
            "expected_daily_turnover_all_participating_snfs": sum(rate_by_id.values()),
            "fluid_ceiling_expected_ready_per_day": critical * any_snf_demand,
            "fluid_ceiling_share_of_any_snf": critical, "binding_cut": binding, "loads": offered_loads,
            "assumptions": {
                "participating_supply_share": PARTICIPATING_SHARE,
                "participating_supply_share_status": "assumed",
                "transfer_share_status": "assumed_by_load_same_share_across_hospitals",
                "unknown_13_to_40_transfer_share": None,
                "turnover": "Historical observed flow proxy using the smaller comparable admissions/discharges count; FY2024 FFS PAC stays proxy at three facilities with missing calendar-year values.",
                "facility_capacity": "Half of historical all-origin turnover allocated to this referral network. Convert to operating bed equivalents with facility Medicare covered days per stay, round to an integer, and cap at certified beds.",
                "occupancy": "Start with residual stays in participating beds using CY2024 occupied/available bed-day ratios, with weighted fallback; equilibrium initial residual using a length-biased Gamma stay.",
                "los": "Gamma multiplier, mean 1, shape 4 and scale 1/4; assigned facility Medicare covered days per recorded stay as its mean duration proxy.",
                "los_gamma_shape": LOS_SHAPE,
                "arrival_process": "Poisson stream with hospital probabilities from 2024 SNF discharge counts; modeled ready times drawn from this process.",
                "eligibility": "Distance-ranked nearest ten from archived geography; hospital-to-SNF links and clinical acceptance are unobserved.",
                "staffing": "Operating beds reflect the historical turnover proxy; date-specific remaining RN/LPN/CNA staffing and individual care are unavailable for this model.",
                "fluid_ceiling": "Minimum of eligible SNF union turnover / any-SNF demand across hospital subsets; ignores stochastic congestion and six-hour decision-grid rounding.",
            }}


def make_scenario(calibration, load, seed):
    hospitals = [{"hospital_id": h["hospital_id"], "candidate_snf_ids": h["candidate_snf_ids"]}
                 for h in calibration["hospitals"]]
    snfs = [{key: s[key] for key in ("snf_id", "capacity", "mean_los_days")}
            for s in calibration["snfs"]]
    arrivals = random.Random(seed)
    case_mix = random.Random(seed + 100_000)
    incumbents = random.Random(seed + 200_000)
    weights = [h["annual_to_snf"] for h in calibration["hospitals"]]
    hospital_ids = [h["hospital_id"] for h in hospitals]
    window_end = (WARMUP_DAYS + MEASUREMENT_DAYS) * 24
    initial = []
    for s in calibration["snfs"]:
        for _ in range(s["initial_occupied"]):
            length_biased = incumbents.gammavariate(LOS_SHAPE + 1, 1 / LOS_SHAPE)
            residual = (1 - incumbents.random()) * length_biased * s["mean_los_days"] * 24
            initial.append({"snf_id": s["snf_id"], "release_hour": residual})
    hour = 0
    patients = []
    while True:
        hour += arrivals.expovariate(load["expected_ready_per_day"] / 24)
        if hour >= window_end:
            break
        patients.append({"patient_id": f"P{len(patients) + 1:05d}",
                         "hospital_id": case_mix.choices(hospital_ids, weights, k=1)[0],
                         "ready_hour": hour,
                         "los_multiplier": case_mix.gammavariate(LOS_SHAPE, 1 / LOS_SHAPE)})
    return {"case": load["case"], "seed": seed, "load": load, "warmup_days": WARMUP_DAYS,
            "measurement_days": MEASUREMENT_DAYS, "decision_interval_hours": DECISION_INTERVAL_HOURS,
            "decision_seed": seed + 300_000, "hospitals": hospitals, "snfs": snfs,
            "initial_occupancies": initial, "patients": patients}


def wait_stats(waits):
    waits = sorted(waits)
    if not waits:
        raise ValueError("The measurement window must have positive arrivals")
    return {"measured_patients": len(waits), "mean_wait_hours": mean(waits),
            "p90_wait_hours": waits[math.ceil(.9 * len(waits)) - 1],
            "wait_over_24h_share": sum(wait > 24 for wait in waits) / len(waits)}


def run_suite(source, output, *, network=NETWORK):
    from brooklyn_turnover_online import replay

    output = output.resolve()
    if (output / "scenarios").exists() or (output / "summary.json").exists():
        raise ValueError("Use a fresh simulation output directory")
    inputs = {"sources": source, "network": network, "runner": Path(__file__),
              "engine": ROOT / "brooklyn_turnover_online.py"}
    fingerprints = {label: file_hash(path) for label, path in inputs.items()}
    calibration = build_calibration(read_json(source), read_json(network))
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "calibration.json", calibration)
    print(f"Calibrated 13 hospitals and 40 SNFs; model ceiling {calibration['fluid_ceiling_expected_ready_per_day']:.2f} per day", flush=True)
    runs, cases = [], []
    measured_start = WARMUP_DAYS * 24
    for load in calibration["loads"]:
        pooled = {policy: [] for policy in ("local", "ccn")}
        for seed in SEEDS:
            scenario = make_scenario(calibration, load, seed)
            folder = output / "scenarios" / load["case"] / f"seed_{seed}"
            folder.mkdir(parents=True)
            write_json(folder / "scenario.json", scenario)
            for policy in ("local", "ccn"):
                started = time.perf_counter()
                result = replay(scenario, policy)
                runtime = time.perf_counter() - started
                wait = [p["admission_hour"] - p["ready_hour"] for p in result["patients"]
                        if p["ready_hour"] >= measured_start]
                if len(result["patients"]) != len(scenario["patients"]):
                    raise ValueError("Every arrival must be followed to admission")
                pooled[policy].extend(wait)
                start = result["daily"][WARMUP_DAYS - 1]["waiting_end"]
                end = result["daily"][-1]["waiting_end"]
                measured_days = result["daily"][WARMUP_DAYS:]
                row = {"case": load["case"], "seed": seed, "policy": policy, **wait_stats(wait),
                       "realized_ready_per_day": len(wait) / MEASUREMENT_DAYS,
                       "total_arrivals_with_warmup": len(scenario["patients"]),
                       "backlog_start": start, "backlog_end": end,
                       "backlog_change_per_day": (end - start) / MEASUREMENT_DAYS,
                       "admissions_in_measurement": sum(day["admitted"] for day in measured_days),
                       "releases_in_measurement": sum(day["released"] for day in measured_days),
                       "runtime_seconds": runtime}
                write_gzip(folder / f"{policy}.json.gz", result)
                runs.append(row)
                print(f"{load['case']} seed {seed} {policy}: mean {row['mean_wait_hours']:.2f}h, end queue {end}", flush=True)
        case_runs = [row for row in runs if row["case"] == load["case"]]
        rows = {p: [r for r in case_runs if r["policy"] == p] for p in pooled}
        aggregate_fields = ("backlog_start", "backlog_end", "backlog_change_per_day",
                            "realized_ready_per_day", "admissions_in_measurement", "releases_in_measurement")
        summary = {p: {**wait_stats(pooled[p]),
                       **{f"mean_{key}": mean(r[key] for r in rows[p]) for key in aggregate_fields}}
                   for p in pooled}
        paired = [a["mean_wait_hours"] - b["mean_wait_hours"] for a, b in zip(rows["local"], rows["ccn"], strict=True)]
        cases.append({**load, **summary,
                      "mean_hours_saved": summary["local"]["mean_wait_hours"] - summary["ccn"]["mean_wait_hours"],
                      "p90_hours_saved": summary["local"]["p90_wait_hours"] - summary["ccn"]["p90_wait_hours"],
                      "mean_seed_savings_range_hours": [min(paired), max(paired)]})
    if any(file_hash(path) != fingerprints[label] for label, path in inputs.items()):
        raise ValueError("Sources or implementation changed during the experiment")
    write_csv(output / "runs.csv", runs)
    write_json(output / "summary.json", {"cases": cases, "seeds": SEEDS, "warmup_days": WARMUP_DAYS,
               "measurement_days": MEASUREMENT_DAYS, "decision_interval_hours": DECISION_INTERVAL_HOURS,
               "source_and_model_sha256": fingerprints,
               "population": "Arrivals during measurement; waits tracked through complete drainage. Means and P90 pooled within policy and load."})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=SOURCES)
    parser.add_argument("--network", type=Path, default=NETWORK)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    run_suite(args.sources, args.output_dir, network=args.network)
