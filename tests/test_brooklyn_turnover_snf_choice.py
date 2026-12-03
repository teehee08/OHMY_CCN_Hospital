"""Check that preserving reachable seats keeps the current CCN batch intact."""

from copy import deepcopy
import unittest

import brooklyn_turnover_online as engine
from brooklyn_turnover_snf_choice import replay_with_choice


def _scenario():
    return {
        "warmup_days": 0,
        "measurement_days": 1,
        "decision_interval_hours": 6,
        "decision_seed": 0,
        "hospitals": [
            {"hospital_id": "flex", "candidate_snf_ids": ["A", "B"]},
            {"hospital_id": "limited", "candidate_snf_ids": ["A"]},
            {"hospital_id": "other", "candidate_snf_ids": ["C"]},
        ],
        "snfs": [
            {"snf_id": "A", "capacity": 1, "mean_los_days": .25},
            {"snf_id": "B", "capacity": 1, "mean_los_days": .5},
            {"snf_id": "C", "capacity": 1, "mean_los_days": .25},
        ],
        "patients": [
            {"patient_id": pid, "hospital_id": home, "ready_hour": hour, "los_multiplier": 1}
            for pid, home, hour in (("X1", "limited", 0), ("X2", "flex", 6), ("X3", "other", 6))
        ],
        "initial_occupancies": [],
    }


class SameTimeChoiceTests(unittest.TestCase):
    def test_move_leaves_current_batch_intact(self):
        scenario = _scenario()
        archived = deepcopy(scenario)
        original_match = engine._regional_batch
        ordinary = engine.replay(scenario, "ccn")
        refined = replay_with_choice(scenario)
        self.assertIs(engine._regional_batch, original_match)
        self.assertEqual(scenario, archived)
        self.assertEqual([row["admission_hour"] for row in ordinary["patients"]],
                         [row["admission_hour"] for row in refined["patients"]])
        self.assertEqual([row["snf_id"] for row in ordinary["patients"]], ["A", "A", "C"])
        self.assertEqual([row["snf_id"] for row in refined["patients"]], ["A", "B", "C"])
        switch, = refined["switches"]
        self.assertEqual((switch["patient_id"], switch["planned_admission_hour"], switch["release_hour"]),
                         ("X2", 6, 18))
        self.assertEqual(switch["revealed_count"], 3)
        self.assertLess(switch["selected_pressure"], switch["planned_pressure"])

    def test_unrevealed_patients_do_not_change_prior_choices(self):
        prefix = _scenario()
        full = deepcopy(prefix)
        full["patients"].insert(0, {"patient_id": "Z", "hospital_id": "limited",
                                    "ready_hour": 7, "los_multiplier": 1})
        before = replay_with_choice(prefix)
        after = replay_with_choice(full)
        self.assertEqual(before["patients"], after["patients"][1:])
        self.assertEqual(before["switches"], after["switches"])
        self.assertEqual(after["patients"][0]["admission_hour"], 12)
        self.assertEqual(engine.replay(full, "ccn")["patients"][0]["admission_hour"], 12)
