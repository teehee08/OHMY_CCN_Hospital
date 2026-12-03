"""The rolling hook preserves admissions and sees only the ready prefix."""

import unittest

from brooklyn_rolling_online import replay


def _scenario(patients):
    return {
        "warmup_days": 0,
        "measurement_days": 1,
        "decision_interval_hours": 6,
        "hospitals": [{"hospital_id": "flex", "candidate_snf_ids": ["A", "B"]},
                      {"hospital_id": "limited", "candidate_snf_ids": ["A"]}],
        "snfs": [{"snf_id": snf, "capacity": 1, "mean_los_days": 0.5} for snf in ("A", "B")],
        "patients": [{"patient_id": pid, "hospital_id": hospital, "ready_hour": ready, "los_multiplier": 1}
                     for pid, hospital, ready in patients],
        "initial_occupancies": [],
    }


class RollingOnlineTests(unittest.TestCase):
    def test_preserved_first_batch_can_change_later_availability(self):
        scenario = _scenario([("later", "limited", 1), ("now", "flex", 0)])
        seen = []

        def choose(**state):
            seen.append((state["hour"], tuple(p["patient_id"] for p in state["patients"]), state["releases"]))
            if state["hour"] == 0:
                self.assertEqual(state["selected"], [(0, 0)])
                return [(0, 1)]
            self.assertEqual(state["available"], [1, 0])
            return state["selected"]

        result = replay(scenario, choose)
        self.assertEqual(seen, [(0, ("now",), ()), (6, ("now", "later"), ((12, 1),))])
        self.assertEqual([(p["patient_id"], p["snf_id"], p["admission_hour"]) for p in result["patients"]],
                         [("later", "A", 6), ("now", "B", 0)])

    def test_selector_cannot_change_current_admitted_set(self):
        scenario = _scenario([("now", "limited", 0)])
        with self.assertRaisesRegex(ValueError, "retain the current batch"):
            replay(scenario, lambda **state: [])

    def test_selector_cannot_widen_eligibility_or_capacity(self):
        with self.assertRaisesRegex(ValueError, "eligible"):
            replay(_scenario([("now", "limited", 0)]), lambda **state: [(0, 1)])

        def overbook(**state):
            state["available"][0] = 100  # The planner has a copy, not the live stock.
            return [(rank, 0) for rank, _ in state["selected"]]

        with self.assertRaisesRegex(ValueError, "available beds"):
            replay(_scenario([("now", "flex", 0), ("next", "flex", 0)]), overbook)
