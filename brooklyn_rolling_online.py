"""Replay CCN with a ready-only lookahead hook for current SNF assignments."""

from collections import Counter, deque
import heapq
import math
from types import MappingProxyType

from brooklyn_turnover_online import _indexed_scenario, _regional_batch


def _check_batch(original, proposed, patients, homes, options, available):
    if len(proposed) != len(original) or {rank for rank, _ in proposed} != {rank for rank, _ in original}:
        raise ValueError("The planner must retain the current batch's admitted patients")
    occupied = Counter(site for _, site in proposed)
    for rank, site in proposed:
        if site not in options[homes[patients[rank]["hospital_id"]]]:
            raise ValueError("A planned destination must be eligible for its patient")
        if occupied[site] > available[site]:
            raise ValueError("A planned batch exceeds the currently available beds")


def replay(scenario, select_batch):
    """Expose the current CCN batch and visible state, then commit its destinations.

    The selector can reassign the current admissions while preserving their
    time and patient set. Upcoming releases refer to existing modeled stays.
    The selector receives only rows that are already ready, with no access to
    the unrevealed suffix. Daily snapshots exclude events at their right edge.
    """
    sites, homes, available, mean_stay, options = _indexed_scenario(scenario)
    homes = MappingProxyType(homes)
    options = tuple(tuple(choices) for choices in options)
    mean_stay = tuple(mean_stay)
    warmup = scenario["warmup_days"]
    measurement = scenario["measurement_days"]
    step = scenario["decision_interval_hours"]
    if type(warmup) is not int or type(measurement) is not int or warmup < 0 or measurement <= 0:
        raise ValueError("Specify a nonnegative warmup and positive observation period in days")
    if type(step) is not int or step <= 0 or 24 % step:
        raise ValueError("The decision interval must evenly divide a 24-hour day")
    days = warmup + measurement
    end_hour = days * 24
    daily = [{"day": day, "ready": 0, "admitted": 0, "released": 0,
              "waiting_end": 0, "occupied_end": 0} for day in range(days)]
    patients = tuple(MappingProxyType(row) for row in sorted(
        scenario["patients"], key=lambda row: (row["ready_hour"], row["patient_id"])))
    by_id = {row["patient_id"]: i for i, row in enumerate(patients)}
    if len(by_id) != len(patients):
        raise ValueError("Patient identifiers must be unique")
    for row in patients:
        ready, multiplier = row["ready_hour"], row["los_multiplier"]
        if not (0 <= ready < end_hour and math.isfinite(multiplier) and multiplier > 0):
            raise ValueError("Readiness must fall inside the window and stays must be positive")
        if not options[homes[row["hospital_id"]]]:
            raise ValueError("Each arriving patient must have a candidate with staffed beds")
        daily[int(ready // 24)]["ready"] += 1

    release_heap = []
    for row in scenario["initial_occupancies"]:
        site, release = sites[row["snf_id"]], row["release_hour"]
        if not (0 < release < math.inf) or not available[site]:
            raise ValueError("Initial residents must have beds and positive finite releases")
        available[site] -= 1
        heapq.heappush(release_heap, (release, site))
        if release < end_hour:
            daily[int(release // 24)]["released"] += 1

    initial_occupied = len(release_heap)
    waiting = [deque() for _ in homes]
    bookings = [None] * len(patients)
    next_patient = waiting_count = hour = 0
    while next_patient < len(patients) or waiting_count:
        while release_heap and release_heap[0][0] <= hour:
            _, site = heapq.heappop(release_heap)
            available[site] += 1
        while next_patient < len(patients) and patients[next_patient]["ready_hour"] <= hour:
            waiting[homes[patients[next_patient]["hospital_id"]]].append(next_patient)
            waiting_count += 1
            next_patient += 1
        if waiting_count:
            selected = _regional_batch(waiting, options, available) if any(available) else []
            proposed = list(select_batch(hour=hour, selected=selected.copy(), waiting=[q.copy() for q in waiting],
                                         available=available.copy(), releases=tuple(release_heap),
                                         patients=patients[:next_patient], homes=homes, options=options,
                                         mean_stay=mean_stay))
            _check_batch(selected, proposed, patients, homes, options, available)
            waiting_count -= len(proposed)
            for rank, site in proposed:
                row = patients[rank]
                release = hour + mean_stay[site] * row["los_multiplier"]
                if not hour < release < math.inf:
                    raise ValueError("A booked stay must have a positive finite duration")
                available[site] -= 1
                heapq.heappush(release_heap, (release, site))
                bookings[rank] = {"patient_id": row["patient_id"], "hospital_id": row["hospital_id"],
                                  "ready_hour": row["ready_hour"], "admission_hour": hour,
                                  "release_hour": release, "snf_id": scenario["snfs"][site]["snf_id"]}
                if hour < end_hour:
                    daily[hour // 24]["admitted"] += 1
                if release < end_hour:
                    daily[int(release // 24)]["released"] += 1
        hour += step

    queue, occupied = 0, initial_occupied
    for row in daily:
        queue += row["ready"] - row["admitted"]
        occupied += row["admitted"] - row["released"]
        row["waiting_end"], row["occupied_end"] = queue, occupied
    return {"policy": "ccn", "patients": [bookings[by_id[row["patient_id"]]] for row in scenario["patients"]],
            "daily": daily}
