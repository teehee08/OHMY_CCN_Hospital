"""Replay hospital-local and regional placement on a stock of staffed SNF beds."""

from collections import deque
import heapq
import math
import random


def _local_batch(waiting, options, available, rng):
    remaining = available.copy()
    order = list(range(len(waiting)))
    rng.shuffle(order)
    accepted = []
    for hospital in order:
        queue = waiting[hospital]
        for snf in options[hospital]:
            count = min(remaining[snf], len(queue))
            if count:
                accepted.extend((queue.popleft(), snf) for _ in range(count))
                remaining[snf] -= count
            if not queue:
                break
    return accepted


def _augment(patient, hospital, options, available, matched, counts):
    """Find a free site, possibly moving prior selections within this batch."""
    candidates = deque([(hospital, None, patient)])
    seen_hospitals = {hospital}
    entry = {}
    while candidates:
        home, current, moving = candidates.popleft()
        for site in options[home]:
            if site in entry:
                continue
            entry[site] = (home, current, moving)
            if counts[site] < available[site]:
                while site is not None:
                    home, current, moving = entry[site]
                    matched[site].setdefault(home, []).append(moving)
                    counts[site] += 1
                    if current is not None:
                        matched[current][home].pop()
                        counts[current] -= 1
                    site = current
                return True
            for neighbor, already_selected in matched[site].items():
                if already_selected and neighbor not in seen_hospitals:
                    seen_hospitals.add(neighbor)
                    candidates.append((neighbor, site, already_selected[-1]))
    return False


def _regional_batch(waiting, options, available):
    # Patients have chronological ranks and the same options within each
    # hospital. A hospital that cannot extend the selected set now cannot do
    # so after more patients have been selected from other hospitals.
    matched = [{} for _ in available]
    counts = [0] * len(available)
    heads = [(queue[0], hospital) for hospital, queue in enumerate(waiting) if queue]
    heapq.heapify(heads)
    free_count = sum(available)
    while heads and free_count:
        patient, hospital = heapq.heappop(heads)
        if _augment(patient, hospital, options, available, matched, counts):
            queue = waiting[hospital]
            queue.popleft()
            free_count -= 1
            if queue:
                heapq.heappush(heads, (queue[0], hospital))
    return [(patient, snf) for snf, matches in enumerate(matched)
            for patients in matches.values() for patient in patients]


def _indexed_scenario(scenario):
    snfs = scenario["snfs"]
    hospitals = scenario["hospitals"]
    sites = {row["snf_id"]: i for i, row in enumerate(snfs)}
    homes = {row["hospital_id"]: i for i, row in enumerate(hospitals)}
    if len(sites) != len(snfs) or len(homes) != len(hospitals):
        raise ValueError("Facility identifiers must be unique")
    capacity = [row["capacity"] for row in snfs]
    mean_stay = [row["mean_los_days"] * 24 for row in snfs]
    if any(type(n) is not int or n < 0 for n in capacity):
        raise ValueError("Bed capacity must be a nonnegative integer")
    if any(not math.isfinite(stay) or stay <= 0 for stay in mean_stay):
        raise ValueError("Mean stays must be positive and finite")
    options = []
    for row in hospitals:
        choices = [sites[site] for site in row["candidate_snf_ids"]]
        if len(choices) != len(set(choices)):
            raise ValueError("A hospital's candidate sites must be unique")
        options.append([site for site in choices if capacity[site]])
    return sites, homes, capacity, mean_stay, options


def replay(scenario, policy):
    """Run a ready-only replay and drain the queue after the observation window.

    The clock processes releases, newly ready patients, then admissions at each
    decision. Daily rows cover half-open calendar days inside the observation
    window and report stocks immediately before midnight.
    """
    if policy not in ("local", "ccn"):
        raise ValueError("Choose policy 'local' or 'ccn'")
    sites, homes, available, mean_stay, options = _indexed_scenario(scenario)
    warmup = scenario["warmup_days"]
    measurement = scenario["measurement_days"]
    step = scenario["decision_interval_hours"]
    if type(warmup) is not int or type(measurement) is not int or warmup < 0 or measurement <= 0:
        raise ValueError("Specify a nonnegative warmup and positive observation period in days")
    if type(step) is not int or step <= 0 or 24 % step:
        raise ValueError("The decision interval must evenly divide a 24-hour day")
    days = warmup + measurement
    daily = [{"day": day, "ready": 0, "admitted": 0, "released": 0,
              "waiting_end": 0, "occupied_end": 0} for day in range(days)]
    patients = sorted(scenario["patients"], key=lambda row: (row["ready_hour"], row["patient_id"]))
    by_id = {row["patient_id"]: i for i, row in enumerate(patients)}
    if len(by_id) != len(patients):
        raise ValueError("Patient identifiers must be unique")
    for row in patients:
        ready, multiplier = row["ready_hour"], row["los_multiplier"]
        if not (0 <= ready < days * 24 and math.isfinite(multiplier) and multiplier > 0):
            raise ValueError("Readiness must fall inside the window and stays must be positive")
        if not options[homes[row["hospital_id"]]]:
            raise ValueError("Each arriving patient must have a candidate with staffed beds")
        daily[int(ready // 24)]["ready"] += 1

    release_heap = []
    initial_occupied = 0
    for row in scenario["initial_occupancies"]:
        site, release = sites[row["snf_id"]], row["release_hour"]
        if not (0 < release < math.inf) or not available[site]:
            raise ValueError("Initial residents must have beds and positive finite releases")
        available[site] -= 1
        initial_occupied += 1
        heapq.heappush(release_heap, (release, site))
        if release < days * 24:
            daily[int(release // 24)]["released"] += 1

    rng = random.Random(scenario["decision_seed"])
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
        if policy == "local":
            accepted = _local_batch(waiting, options, available, rng)
        elif waiting_count and any(available):
            accepted = _regional_batch(waiting, options, available)
        else:
            accepted = []
        waiting_count -= len(accepted)
        for patient, site in accepted:
            row = patients[patient]
            release = hour + mean_stay[site] * row["los_multiplier"]
            if not hour < release < math.inf:
                raise ValueError("A booked stay must have a positive finite duration")
            available[site] -= 1
            heapq.heappush(release_heap, (release, site))
            bookings[patient] = {"patient_id": row["patient_id"], "hospital_id": row["hospital_id"],
                                 "ready_hour": row["ready_hour"], "admission_hour": hour,
                                 "release_hour": release, "snf_id": scenario["snfs"][site]["snf_id"]}
            if hour < days * 24:
                daily[hour // 24]["admitted"] += 1
            if release < days * 24:
                daily[int(release // 24)]["released"] += 1
        hour += step

    queue, occupied = 0, initial_occupied
    for row in daily:
        queue += row["ready"] - row["admitted"]
        occupied += row["admitted"] - row["released"]
        row["waiting_end"], row["occupied_end"] = queue, occupied
    return {"policy": policy, "patients": [bookings[by_id[row["patient_id"]]] for row in scenario["patients"]],
            "daily": daily}
