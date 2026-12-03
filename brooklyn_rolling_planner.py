"""Gated same-time CCN choices with an optional rolling queue projection."""

from collections import Counter, deque
import hashlib
import heapq
import math
import random

from brooklyn_turnover_online import _regional_batch


DECISION_HOURS = 6
WILLINGNESS_PROBABILITY = 0.65
CONFIRMATION_DELAY_DISTRIBUTION = ((0, 0.50), (6, 0.30), (12, 0.20))
FORECAST_SAMPLES = 3


def confirmation_for(seed, patient_id, site):
    """Draw test assumptions shared across policies for a patient and alternative."""
    digest = hashlib.sha256(f"{seed}|{patient_id}|{site}".encode("utf-8")).digest()
    willingness = int.from_bytes(digest[:8], "big") / 2**64
    confirmation = int.from_bytes(digest[8:16], "big") / 2**64
    delay = 0 if confirmation < 0.50 else 6 if confirmation < 0.80 else 12
    return willingness < WILLINGNESS_PROBABILITY, delay


def _forecast_batches(rates, seed, hour, horizon_hours, homes, sample, arrival_until_hour):
    """Draw one independent Poisson forecast, with new cases at the next tick."""
    salt = hashlib.sha256(f"forecast|{seed}|{hour}|{sample}".encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(salt, "big"))
    events = []
    cutoff = horizon_hours - DECISION_HOURS
    for hospital_id, home in homes.items():
        rate = rates.get(hospital_id, 0) / 24
        if rate <= 0:
            continue
        offset = rng.expovariate(rate)
        while offset <= cutoff and (arrival_until_hour is None or hour + offset < arrival_until_hour):
            events.append((offset, home))
            offset += rng.expovariate(rate)
    batches = [[] for _ in range(horizon_hours // DECISION_HOURS)]
    for offset, home in sorted(events):
        step = max(1, math.ceil(offset / DECISION_HOURS))
        batches[step].append(home)
    return batches


def _mean_forecast_batches(rates, hour, horizon_hours, homes, arrival_until_hour):
    """Space arrivals at each hospital's mean rate on a fixed clock."""
    batches = [[] for _ in range(horizon_hours // DECISION_HOURS)]
    end_hour = hour + horizon_hours - DECISION_HOURS
    events = []
    for index, (hospital_id, home) in enumerate(sorted(homes.items())):
        rate = rates.get(hospital_id, 0) / 24
        if rate <= 0:
            continue
        # Stagger origins with equal rates and preserve steps shared by overlapping windows.
        phase = (index + 0.5) / len(homes)
        position = math.floor(hour * rate - phase) + 1
        arrival = (position + phase) / rate
        while arrival <= end_hour and (arrival_until_hour is None or arrival < arrival_until_hour):
            if arrival > hour:
                events.append((arrival, home))
            position += 1
            arrival = (position + phase) / rate
    for arrival, home in sorted(events):
        step = math.ceil((arrival - hour) / DECISION_HOURS)
        batches[step].append(home)
    return batches


def _queue_cost(hour, horizon_hours, assignments, waiting, available, releases, patients,
                options, mean_stay, forecast):
    """Integrate future queue-hours plus one extra tick of terminal backlog."""
    free = available.copy()
    queue = [deque(row) for row in waiting]
    projected_releases = list(releases)
    heapq.heapify(projected_releases)
    for rank, site in assignments:
        free[site] -= 1
        release = hour + mean_stay[site] * patients[rank]["los_multiplier"]
        heapq.heappush(projected_releases, (release, site))

    waiting_count = sum(map(len, queue))
    cost = waiting_count * DECISION_HOURS
    next_forecast_rank = len(patients)
    for step in range(1, horizon_hours // DECISION_HOURS):
        tick = hour + step * DECISION_HOURS
        while projected_releases and projected_releases[0][0] <= tick:
            _, site = heapq.heappop(projected_releases)
            free[site] += 1
        for home in forecast[step]:
            queue[home].append(next_forecast_rank)
            next_forecast_rank += 1
            waiting_count += 1
        projected = _regional_batch(queue, options, free) if waiting_count and any(free) else []
        for rank, site in projected:
            free[site] -= 1
            multiplier = patients[rank]["los_multiplier"] if rank < len(patients) else 1.0
            heapq.heappush(projected_releases, (tick + mean_stay[site] * multiplier, site))
        waiting_count -= len(projected)
        cost += waiting_count * DECISION_HOURS
    return cost + waiting_count * DECISION_HOURS


class RollingSelector:
    """Keep each ready-only admission batch fixed and compare its destinations."""

    def __init__(self, horizon_hours, confirmation_seed, *, forecast_rates_per_day=None,
                 arrival_until_hour=None, forecast_mode="sampled"):
        if type(horizon_hours) is not int or horizon_hours < DECISION_HOURS or horizon_hours % DECISION_HOURS:
            raise ValueError("The lookahead must span at least one six-hour decision window")
        if forecast_mode not in ("sampled", "mean"):
            raise ValueError("Forecast mode must be 'sampled' or 'mean'")
        self.horizon_hours = horizon_hours
        self.confirmation_seed = confirmation_seed
        self.forecast_rates_per_day = dict(forecast_rates_per_day or {})
        self.arrival_until_hour = arrival_until_hour
        self.forecast_mode = forecast_mode
        if any(not math.isfinite(rate) or rate < 0 for rate in self.forecast_rates_per_day.values()):
            raise ValueError("Forecast rates must be finite nonnegative arrivals per day")
        self._visible = 0
        self._groups = Counter()
        self.switches = []
        self.diagnostics = {
            "windows": 0,
            "windows_with_confirmed_alternative": 0,
            "windows_with_projection": 0,
            "forecast_patients": 0,
            "locations_evaluated_with_projection": 0,
            "switches_improving_projected_wait": 0,
            "projected_queue_hours_saved_summed_over_forecasts": 0,
        }

    def _observe(self, patients, homes, options):
        for rank in range(self._visible, len(patients)):
            group = tuple(sorted(options[homes[patients[rank]["hospital_id"]]]))
            self._groups[group] += 1
        self._visible = len(patients)

    def _pressure(self, remaining):
        pressure = [0.0] * len(remaining)
        for group, observed in self._groups.items():
            reachable = sum(remaining[site] for site in group)
            if reachable:
                loss = observed * math.log1p(1 / reachable)
                for site in group:
                    pressure[site] += loss
        return pressure

    def _forecasts(self, hour, homes):
        if self.forecast_mode == "mean":
            return [_mean_forecast_batches(self.forecast_rates_per_day, hour, self.horizon_hours,
                                           homes, self.arrival_until_hour)]
        return [
            _forecast_batches(self.forecast_rates_per_day, self.confirmation_seed, hour,
                              self.horizon_hours, homes, sample, self.arrival_until_hour)
            for sample in range(FORECAST_SAMPLES)
        ]

    def __call__(self, *, hour, selected, waiting, available, releases, patients, homes, options, mean_stay):
        self.diagnostics["windows"] += 1
        self._observe(patients, homes, options)
        destinations = sorted(selected)
        remaining = available.copy()
        for _, site in destinations:
            remaining[site] -= 1

        forecasts = None
        cost = sum(map(len, waiting)) * (self.horizon_hours + DECISION_HOURS)
        active_releases = ()
        has_alternative = False
        for index, (rank, planned) in enumerate(destinations):
            patient = patients[rank]
            remaining[planned] += 1
            alternatives = {}
            for site in options[homes[patient["hospital_id"]]]:
                if site == planned or remaining[site] <= 0:
                    continue
                willing, delay = confirmation_for(self.confirmation_seed, patient["patient_id"], site)
                if willing and patient["ready_hour"] + delay <= hour:
                    alternatives[site] = delay
            if not alternatives:
                remaining[planned] -= 1
                continue

            has_alternative = True
            pressure = self._pressure(remaining)
            if forecasts is None and self.horizon_hours > DECISION_HOURS:
                forecasts = self._forecasts(hour, homes)
                active_releases = tuple((release, site) for release, site in releases
                                        if release < hour + self.horizon_hours)
                cost = sum(_queue_cost(hour, self.horizon_hours, destinations, waiting, available,
                                       active_releases, patients, options, mean_stay, forecast)
                           for forecast in forecasts)
                self.diagnostics["windows_with_projection"] += 1
                self.diagnostics["forecast_patients"] += sum(len(batch) for forecast in forecasts for batch in forecast)
            best_site, best_cost = planned, cost
            for site in alternatives:
                trial_cost = cost
                if forecasts is not None:
                    destinations[index] = rank, site
                    trial_cost = sum(_queue_cost(hour, self.horizon_hours, destinations, waiting, available,
                                                 active_releases, patients, options, mean_stay, forecast)
                                     for forecast in forecasts)
                    self.diagnostics["locations_evaluated_with_projection"] += 1
                if (trial_cost < best_cost or
                        (trial_cost == best_cost and pressure[site] + 1e-12 < pressure[best_site])):
                    best_site, best_cost = site, trial_cost
            destinations[index] = rank, best_site
            remaining[best_site] -= 1
            if best_site != planned:
                delay = alternatives[best_site]
                sample_count = len(forecasts) if forecasts is not None else 1
                self.switches.append({
                    "rank": rank, "patient_id": patient["patient_id"], "hospital_id": patient["hospital_id"],
                    "ready_hour": patient["ready_hour"], "hour": hour,
                    "admission_hour": hour, "planned_admission_hour": hour,
                    "planned_site": planned, "selected_site": best_site,
                    "willing": True, "confirmation_delay_hours": delay,
                    "confirmation_hour": patient["ready_hour"] + delay,
                    "projected_queue_cost_before": cost / sample_count,
                    "projected_queue_cost_after": best_cost / sample_count,
                    "forecast_samples": sample_count if forecasts is not None else 0,
                    "planned_pressure": pressure[planned], "selected_pressure": pressure[best_site],
                    "revealed_count": self._visible,
                })
                if best_cost < cost:
                    self.diagnostics["switches_improving_projected_wait"] += 1
                    self.diagnostics["projected_queue_hours_saved_summed_over_forecasts"] += cost - best_cost
            cost = best_cost
        self.diagnostics["windows_with_confirmed_alternative"] += int(has_alternative)
        return destinations
