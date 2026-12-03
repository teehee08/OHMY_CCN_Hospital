import unittest
from collections import Counter, deque
from unittest.mock import patch

from brooklyn_rolling_planner import RollingSelector, _forecast_batches, _mean_forecast_batches


class RollingPlannerTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "hour": 6,
            "selected": [(0, 0)],
            "waiting": [deque(), deque()],
            "available": [1, 1],
            "releases": (),
            "patients": ({"patient_id": "P00001", "hospital_id": "0", "ready_hour": 1, "los_multiplier": 1},),
            "homes": {"0": 0, "1": 1},
            "options": ((0, 1), (0,)),
            "mean_stay": (100, 100),
        }
        self.forecast = [[], [1], [], [], [], [], [], []]

    def test_projection_can_leave_a_slot_for_forecast_demand(self):
        short = RollingSelector(6, 123)
        rolling = RollingSelector(48, 123)
        with patch("brooklyn_rolling_planner.confirmation_for", return_value=(True, 0)), \
             patch("brooklyn_rolling_planner._forecast_batches", return_value=self.forecast):
            self.assertEqual(short(**self.state), [(0, 0)])
            self.assertEqual(rolling(**self.state), [(0, 1)])
        move, = rolling.switches
        self.assertEqual(move["admission_hour"], move["planned_admission_hour"])
        self.assertLess(move["projected_queue_cost_after"], move["projected_queue_cost_before"])
        self.assertEqual(self.state["selected"], [(0, 0)])
        self.assertEqual(self.state["available"], [1, 1])

    def test_late_confirmation_and_unwillingness_block_switch(self):
        for gate in ((True, 6), (False, 0)):
            planner = RollingSelector(48, 123)
            with self.subTest(gate=gate), \
                 patch("brooklyn_rolling_planner.confirmation_for", return_value=gate), \
                 patch("brooklyn_rolling_planner._forecast_batches", return_value=self.forecast):
                self.assertEqual(planner(**self.state), [(0, 0)])
                self.assertEqual(planner.switches, [])

    def test_forecast_stops_when_the_arrival_stream_closes(self):
        self.assertTrue(any(_forecast_batches({"1": 1000}, 123, 6, 48, {"1": 0}, 0, None)))
        self.assertFalse(any(_forecast_batches({"1": 1000}, 123, 6, 48, {"1": 0}, 0, 6)))

    def test_mean_forecast_uses_one_path_with_the_same_gate_and_projection(self):
        planner = RollingSelector(48, 123, forecast_rates_per_day={"1": 4}, forecast_mode="mean")
        with patch("brooklyn_rolling_planner.confirmation_for", return_value=(True, 0)), \
             patch("brooklyn_rolling_planner._forecast_batches", side_effect=AssertionError):
            self.assertEqual(planner(**self.state), [(0, 1)])
        move, = planner.switches
        self.assertEqual(move["forecast_samples"], 1)
        self.assertEqual(move["admission_hour"], move["planned_admission_hour"])

    def test_mean_forecast_keeps_overlapping_arrivals_and_long_run_rates(self):
        rates = {"regular": 4, "sparse": 0.5, "zero": 0}
        homes = {"regular": 0, "sparse": 1, "zero": 2}
        first = _mean_forecast_batches(rates, 0, 48, homes, None)
        second = _mean_forecast_batches(rates, 6, 48, homes, None)
        self.assertEqual(first[2:], second[1:-1])
        counts = Counter(home for hour in range(0, 144, 6)
                         for home in _mean_forecast_batches(rates, hour, 48, homes, None)[1])
        self.assertEqual(counts, {0: 24, 1: 3})

    def test_mean_forecast_stops_when_the_arrival_stream_closes(self):
        rates, homes = {"1": 4}, {"1": 0}
        self.assertEqual(_mean_forecast_batches(rates, 0, 48, homes, 3), [[] for _ in range(8)])
        self.assertEqual(_mean_forecast_batches(rates, 0, 48, homes, 4)[1], [0])


if __name__ == "__main__":
    unittest.main()
