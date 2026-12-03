"""Behavior of the ready-only closed-bed scheduling policies."""

import unittest

from brooklyn_turnover_online import replay


def _scenario(patients, *, initial=(), measurements=1):
    return {
        "warmup_days": 0,
        "measurement_days": measurements,
        "decision_interval_hours": 6,
        "decision_seed": 0,
        "hospitals": [{"hospital_id": "flex", "candidate_snf_ids": ["A", "B"]},
                      {"hospital_id": "limited", "candidate_snf_ids": ["A"]}],
        "snfs": [{"snf_id": snf, "capacity": 1, "mean_los_days": 0.25} for snf in ("A", "B")],
        "patients": [{"patient_id": pid, "hospital_id": hospital, "ready_hour": ready, "los_multiplier": 1}
                     for pid, hospital, ready in patients],
        "initial_occupancies": [{"snf_id": site, "release_hour": release} for site, release in initial],
    }


class TurnoverOnlineTests(unittest.TestCase):
    def test_ccn_moves_tentative_patient_to_admit_both(self):
        scenario = _scenario([("X1", "flex", 0), ("X2", "limited", 0)])
        local, ccn = (replay(scenario, policy)["patients"] for policy in ("local", "ccn"))
        self.assertEqual([(p["snf_id"], p["admission_hour"]) for p in local], [("A", 0), ("A", 6)])
        self.assertEqual([(p["snf_id"], p["admission_hour"]) for p in ccn], [("B", 0), ("A", 0)])

    def test_future_reveals_do_not_change_prior_admissions(self):
        patients = [("X1", "flex", 0), ("X2", "limited", 0)]
        for policy in ("local", "ccn"):
            with self.subTest(policy=policy):
                prefix = _scenario(patients)
                extended = _scenario([("Z", "limited", 13), *patients])
                early = replay(prefix, policy)["patients"]
                later = replay(extended, policy)["patients"]
                self.assertEqual(early, later[1:])
                self.assertEqual(later[0]["admission_hour"], 18)

    def test_window_boundary_reports_queue_and_drain(self):
        scenario = _scenario([("X1", "limited", 23.25)], initial=[("A", 24)])
        for policy in ("local", "ccn"):
            with self.subTest(policy=policy):
                result = replay(scenario, policy)
                self.assertEqual(result["daily"], [{"day": 0, "ready": 1, "admitted": 0, "released": 0,
                                                    "waiting_end": 1, "occupied_end": 1}])
                self.assertEqual(result["patients"][0]["admission_hour"], 24)
                self.assertEqual(result["patients"][0]["release_hour"], 30)
