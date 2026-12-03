"""Refine a ready-only CCN batch with same-time SNF choices."""

from collections import Counter
import math
from threading import RLock

import brooklyn_turnover_online as engine


_REPLAY_LOCK = RLock()


class _SameTimeChoice:
    """Prefer a lower demand-weighted loss of reachable beds."""

    def __init__(self):
        self.revealed = set()
        self.groups = Counter()
        self.switches = []

    def refine(self, match, waiting, options, available):
        hospital_by_rank = {}
        for hospital, queue in enumerate(waiting):
            group = tuple(sorted(options[hospital]))
            for rank in queue:
                hospital_by_rank[rank] = hospital
                if rank not in self.revealed:
                    self.revealed.add(rank)
                    self.groups[group] += 1

        selected = match(waiting, options, available)
        remaining = available.copy()
        for _, planned_snf in selected:
            remaining[planned_snf] -= 1

        revised = []
        # Refining in ready order makes competition for unused seats deterministic.
        for rank, planned_snf in sorted(selected):
            remaining[planned_snf] += 1
            pressure = [0.0] * len(remaining)
            for group, seen in self.groups.items():
                reachable = sum(remaining[site] for site in group)
                if reachable:
                    loss = seen * math.log1p(1 / reachable)
                    for site in group:
                        pressure[site] += loss

            alternatives = (
                site for site in options[hospital_by_rank[rank]]
                if remaining[site] > 0 and pressure[site] + 1e-12 < pressure[planned_snf]
            )
            selected_snf = min(alternatives, key=pressure.__getitem__, default=planned_snf)
            if selected_snf != planned_snf:
                self.switches.append((rank, planned_snf, selected_snf, pressure[planned_snf],
                                      pressure[selected_snf], len(self.revealed)))
            remaining[selected_snf] -= 1
            revised.append((rank, selected_snf))
        return revised


def replay_with_choice(scenario):
    """Run the archived CCN engine with a scoped batch refiner in a serial replay."""
    selector = _SameTimeChoice()
    with _REPLAY_LOCK:
        match = engine._regional_batch

        def refine(waiting, options, available):
            return selector.refine(match, waiting, options, available)

        engine._regional_batch = refine
        try:
            result = engine.replay(scenario, "ccn")
        finally:
            engine._regional_batch = match

    patients = sorted(result["patients"], key=lambda row: (row["ready_hour"], row["patient_id"]))
    snfs = scenario["snfs"]
    switches = []
    for rank, before, after, before_score, after_score, revealed_count in selector.switches:
        row = patients[rank]
        switches.append({
            "patient_id": row["patient_id"],
            "hospital_id": row["hospital_id"],
            "ready_hour": row["ready_hour"],
            "planned_admission_hour": row["admission_hour"],
            "admission_hour": row["admission_hour"],
            "release_hour": row["release_hour"],
            "planned_snf": snfs[before]["snf_id"],
            "selected_snf": snfs[after]["snf_id"],
            "planned_pressure": before_score,
            "selected_pressure": after_score,
            "revealed_count": revealed_count,
        })
    return {**result, "switches": switches}
