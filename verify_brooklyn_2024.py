"""Verify the portable Brooklyn study against its archived metrics and patient traces."""

import argparse
from collections import Counter, defaultdict
import csv
import gzip
import hashlib
import json
import math
from pathlib import Path
from statistics import mean


ROOT = Path(__file__).resolve().parent
REFERENCE = ROOT / "nyc_data" / "brooklyn_2024" / "expected_results.json"
ARRIVAL_POLICIES = {"ccn": 0, "rolling_mean": 1, "rolling_sampled": 3}
WAIT_METRICS = ("measured_patients", "mean_wait_hours", "p90_wait_hours", "wait_over_24h_share")


def read(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig") as stream:
        return json.load(stream)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def compare(actual, expected, label):
    for key, value in expected.items():
        require(math.isclose(float(actual[key]), float(value), rel_tol=1e-10, abs_tol=1e-7),
                f"{label} {key}: expected {value}, found {actual[key]}")


def rows(path, keys):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        entries = list(csv.DictReader(stream))
    indexed = {tuple(row[key] for key in keys): row for row in entries}
    require(len(entries) == len(indexed), f"Duplicate run records in {path.name}")
    return indexed


def wait_stats(waits):
    ordered = sorted(waits)
    return {"measured_patients": len(ordered), "mean_wait_hours": mean(ordered),
            "p90_wait_hours": ordered[math.ceil(len(ordered) * .9) - 1],
            "wait_over_24h_share": sum(value > 24 for value in ordered) / len(ordered)}


def check_switches(trace, placements, hospitals, sites, seed, samples):
    logs = trace.get("switches", [])
    require(len({row["patient_id"] for row in logs}) == len(logs), "Duplicate destination switch")
    for change in logs:
        pid = change["patient_id"]
        placed = placements[pid]
        if samples is None:
            planned, selected = change["planned_snf"], change["selected_snf"]
        else:
            planned, selected = sites[change["planned_site"]], sites[change["selected_site"]]
        require(planned in hospitals[placed["hospital_id"]] and planned != selected and selected == placed["snf_id"],
                f"Incompatible or mismatched switch for {pid}")
        require(change["admission_hour"] == change["planned_admission_hour"] == placed["admission_hour"],
                f"Switch moved the admission time for {pid}")
        if samples is not None:
            index = change["selected_site"]
            hashed = hashlib.sha256(f"{seed + 400000}|{pid}|{index}".encode()).digest()
            willing = int.from_bytes(hashed[:8], "big") / 2**64 < .65
            mark = int.from_bytes(hashed[8:16], "big") / 2**64
            delay = 0 if mark < .50 else (6 if mark < .80 else 12)
            confirmed = placed["ready_hour"] + delay
            require(willing and change["willing"] and confirmed <= placed["admission_hour"]
                    and change["confirmation_delay_hours"] == delay and change["confirmation_hour"] == confirmed
                    and change["forecast_samples"] == samples, f"Invalid readiness or confirmation gate for {pid}")


def inspect_replay(scenario, trace, policy, samples=None):
    """Reconstruct occupancy, queue counts, and patient waits from commitments."""
    patients = {row["patient_id"]: row for row in scenario["patients"]}
    placements = {row["patient_id"]: row for row in trace["patients"]}
    require(trace["policy"] == policy and patients.keys() == placements.keys()
            and len(patients) == len(scenario["patients"]) == len(trace["patients"]), "Replay cohort mismatch")

    hospitals = {row["hospital_id"]: row["candidate_snf_ids"] for row in scenario["hospitals"]}
    snfs = {row["snf_id"]: row for row in scenario["snfs"]}
    interval = scenario["decision_interval_hours"]
    warmup = scenario["warmup_days"]
    days = warmup + scenario["measurement_days"]
    start, stop = 24 * warmup, 24 * days
    census = Counter()
    ready_counts, admit_counts, release_counts = Counter(), Counter(), Counter()
    changes = defaultdict(list)
    for row in scenario["initial_occupancies"]:
        site, release = row["snf_id"], row["release_hour"]
        require(site in snfs and math.isfinite(release) and release > 0, "Invalid initial occupancy")
        census[site] += 1
        changes[site].append((release, -1))
        release_counts[int(release // 24)] += 1

    waits, queue_hours = [], []
    for pid, patient in patients.items():
        placed = placements[pid]
        hid, ready = patient["hospital_id"], patient["ready_hour"]
        site, admitted, released = placed["snf_id"], placed["admission_hour"], placed["release_hour"]
        require(hid == placed["hospital_id"] and ready == placed["ready_hour"] and 0 <= ready < stop
                and ready <= admitted < released and math.isfinite(released) and admitted % interval == 0
                and site in hospitals[hid], f"Invalid placement for {pid}")
        los_hours = snfs[site]["mean_los_days"] * 24 * patient["los_multiplier"]
        require(math.isclose(released - admitted, los_hours, rel_tol=1e-10), f"Incorrect stay length for {pid}")
        ready_counts[int(ready // 24)] += 1
        admit_counts[int(admitted // 24)] += 1
        release_counts[int(released // 24)] += 1
        changes[site].extend(((admitted, 1), (released, -1)))
        if ready >= start:
            waits.append(admitted - ready)
        queue_hours.append(max(0.0, min(admitted, stop) - max(ready, start)))

    for site, snf in snfs.items():
        occupied, capacity = census[site], snf["capacity"]
        require(0 <= occupied <= capacity, f"Invalid initial census at {site}")
        for _, delta in sorted(changes[site]):  # A release can free a bed at its admission tick.
            occupied += delta
            require(0 <= occupied <= capacity, f"Bed limit exceeded at {site}")

    daily = trace["daily"]
    require(len(daily) == days, "Daily ledger does not cover the scenario")
    waiting_end, occupied_end = 0, sum(census.values())
    for day, row in enumerate(daily):
        ready, admitted, released = ready_counts[day], admit_counts[day], release_counts[day]
        waiting_end += ready - admitted
        occupied_end += admitted - released
        require(row == {"day": day, "ready": ready, "admitted": admitted, "released": released,
                        "waiting_end": waiting_end, "occupied_end": occupied_end},
                f"Incorrect daily ledger on day {day}")
    check_switches(trace, placements, hospitals, list(snfs), scenario["seed"], samples)
    return waits, {**wait_stats(waits), "mean_end_backlog": waiting_end,
                   "mean_daily_backlog": mean(row["waiting_end"] for row in daily[warmup:]),
                   "mean_time_weighted_backlog": math.fsum(queue_hours) / (stop - start),
                   "switches": len(trace.get("switches", []))}


def verify_panel(panels, published, reference, label):
    """Compare pooled waits and means of per-seed queue statistics."""
    for policy, records in panels.items():
        pooled = wait_stats([wait for waits, _ in records for wait in waits])
        pooled.update({key: mean(metrics[key] for _, metrics in records)
                       for key in ("mean_daily_backlog", "mean_time_weighted_backlog", "mean_end_backlog")})
        if "mean_backlog_end" in reference[policy]:
            pooled["mean_backlog_end"] = pooled["mean_end_backlog"]
        expected = {key: pooled[key] for key in reference[policy]}
        compare(published[policy], expected, (label, policy, "summary"))
        compare(pooled, reference[policy], (label, policy, "archived"))


def verify_turnover(directory, reference, seeds, calibration):
    summary = read(directory / "summary.json")
    require(summary["seeds"] == seeds, "Turnover seeds differ")
    cases = {row["case"]: row for row in summary["cases"]}
    require(cases.keys() == reference.keys(), "Turnover cases differ")
    records = rows(directory / "runs.csv", ("case", "seed", "policy"))
    require(len(records) == len(seeds) * len(cases) * 2, "Wrong number of turnover runs")
    near, first_occupancies = {}, {}
    sites = [{key: row[key] for key in ("snf_id", "capacity", "mean_los_days")} for row in calibration["snfs"]]
    hospitals = [{key: row[key] for key in ("hospital_id", "candidate_snf_ids")}
                 for row in calibration["hospitals"]]
    for case, expected in reference.items():
        load = {key: value for key, value in expected.items() if key not in ("local", "ccn")}
        compare(cases[case], load, case)
        panel = defaultdict(list)
        for seed in seeds:
            folder = directory / "scenarios" / case / f"seed_{seed}"
            scenario = read(folder / "scenario.json")
            require((scenario["case"], scenario["seed"], scenario["warmup_days"], scenario["measurement_days"],
                     scenario["decision_interval_hours"]) == (case, seed, 180, 180, 6), "Scenario parameters differ")
            compare(scenario["load"], load, (case, seed, "scenario load"))
            require(scenario["snfs"] == sites and scenario["hospitals"] == hospitals, "Scenario input map differs")
            occupied = scenario["initial_occupancies"]
            require(len(occupied) == calibration["initial_occupied"]
                    and occupied == first_occupancies.setdefault(seed, occupied), "Initial occupancy differs by load")
            for policy in ("local", "ccn"):
                trace = read(folder / f"{policy}.json.gz")
                info = inspect_replay(scenario, trace, policy)
                metrics = info[1]
                compare(records[(case, str(seed), policy)],
                        {**{key: metrics[key] for key in WAIT_METRICS}, "backlog_end": metrics["mean_end_backlog"]},
                        (case, seed, policy, "runs.csv"))
                panel[policy].append(info)
                if case == "near" and policy == "ccn":
                    near[seed] = (scenario, info)
        verify_panel(panel, cases[case], expected, case)
    return near


def verify_near(directory, reference, seeds, near, inputs, forecasts):
    summary = read(directory / "summary.json")
    require(summary["seeds"] == seeds, f"{directory.name} seeds differ")
    records = rows(directory / "runs.csv", ("seed",))
    require(len(records) == len(seeds), f"Wrong number of {directory.name} runs")
    panel = defaultdict(list)
    for seed in seeds:
        scenario = near[seed][0]
        infos = {"baseline": inputs[seed]}
        for policy, (filename, samples) in forecasts.items():
            trace = read(directory / f"seed_{seed}" / filename)
            infos[policy] = inspect_replay(scenario, trace, "ccn", samples)
        for policy, info in infos.items():
            expected = {f"{policy}_{key}": info[1][key] for key in reference[policy]}
            compare(records[(str(seed),)], expected, (directory.name, seed, policy, "runs.csv"))
            panel[policy].append(info)
    verify_panel(panel, summary, reference, directory.name)
    return dict(zip(seeds, panel["choice"], strict=True)) if "choice" in panel else None


def check_afternoon(original, shifted):
    require({key: val for key, val in shifted.items() if key != "patients"}
            == {key: val for key, val in original.items() if key != "patients"}, "Afternoon inputs differ")
    for before, after in zip(original["patients"], shifted["patients"], strict=True):
        ready = before["ready_hour"]
        midnight = 24 * math.floor(ready / 24)
        changed = after["ready_hour"]
        require(midnight + 12 <= changed < midnight + 18
                and math.isclose((changed - midnight - 12) * 4, ready - midnight, abs_tol=1e-10)
                and before == {**after, "ready_hour": ready},
                f"Afternoon replay changed the cohort or day for {before['patient_id']}")


def verify_arrivals(directory, reference, seeds, near, rolling):
    summary = read(directory / "summary.json")
    require(summary["seeds"] == seeds, "Arrival study seeds differ")
    records = rows(directory / "runs.csv", ("seed", "arrival_pattern", "policy"))
    require(len(records) == len(seeds) * len(reference) * len(ARRIVAL_POLICIES), "Wrong number of arrival runs")
    for pattern, expected in reference.items():
        panel = defaultdict(list)
        for seed in seeds:
            folder = directory / f"seed_{seed}" / pattern
            scenario = near[seed][0]
            if pattern == "afternoon":
                shifted = read(folder / "scenario.json")
                check_afternoon(scenario, shifted)
                scenario = shifted
            for policy, samples in ARRIVAL_POLICIES.items():
                trace = read(folder / f"{policy}.json.gz")
                if pattern == "original" and policy != "rolling_mean":
                    prior = "h6" if policy == "ccn" else "h48"
                    require(trace == read(rolling / f"seed_{seed}" / f"{prior}.json.gz"),
                            f"Original arrival replay did not match isolated {prior} for {seed}")
                info = inspect_replay(scenario, trace, "ccn", samples)
                compare(records[(str(seed), pattern, policy)], {key: info[1][key] for key in expected[policy]},
                        (pattern, seed, policy, "runs.csv"))
                panel[policy].append(info)
        verify_panel(panel, summary["arrivals"][pattern], expected, pattern)


def verify(root):
    root = Path(root)
    expected = read(REFERENCE)
    seeds = expected["seeds"]
    calibration = read(root / "turnover" / "calibration.json")
    compare(calibration, expected["calibration"], "calibration")
    near = verify_turnover(root / "turnover", expected["turnover"], seeds, calibration)
    choice = verify_near(root / "snf_choice", expected["snf_choice"], seeds, near,
                         {seed: near[seed][1] for seed in seeds}, {"choice": ("ccn_choice.json.gz", None)})
    verify_near(root / "rolling", expected["rolling"], seeds, near, choice,
                 {"h6": ("h6.json.gz", 0), "h48": ("h48.json.gz", 3)})
    verify_arrivals(root / "rolling_arrivals", expected["rolling_arrivals"], seeds, near, root / "rolling")
    return {"status": "PASS", "verified_replays": len(seeds) * (len(expected["turnover"]) * 2 + 3
                                                              + len(expected["rolling_arrivals"]) * len(ARRIVAL_POLICIES)),
            "checks": ["archived calibration and pooled results", "expected patient cohort and per-run metrics",
                       "readiness, stays, beds, and daily ledgers", "destination switches and confirmation gates",
                       "paired afternoon arrivals and original rolling replays"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.output_dir), indent=2))
