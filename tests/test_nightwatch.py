"""Night-shift alarm lamps: wiring plans, lamp-signal orders, returns and circuit holds."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


class NightShiftBench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "night.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)

    def call(self, action, **data):
        return self.app.dispatch(action, data)[0]

    def register(self, **stations):
        return self.call("register-watch-stations",
                         stations=[{"station": station, "circuit": circuit}
                                   for station, circuit in stations.items()])

    def open_shift(self, **overrides):
        spec = {
            "shift": "night-1",
            "lamps": ["lamp-1", "lamp-2"],
            "links": [{"station": station, "lamp": lamp}
                      for station in ("alpha", "beta", "gamma", "delta")
                      for lamp in ("lamp-1", "lamp-2")],
            "wires": 2,
            "spare": 1,
            "scenarios": [[], ["alpha"], ["beta"], ["alpha", "beta"]],
        }
        return self.call("open-night-shift", **(spec | overrides))

    def register_four(self):
        self.register(alpha="line-a", beta="line-b", gamma="line-c", delta="line-d")


class StationRegistryTests(NightShiftBench):
    def test_registration_is_replayable(self):
        first = self.register(alpha="line-a")
        self.assertEqual(first, {"stations": {"alpha": "line-a"}})
        self.assertEqual(self.register(alpha="line-a"), first)

    def test_station_cannot_move_to_another_circuit(self):
        self.register(alpha="line-a")
        with self.assertRaises(ServiceError) as failed:
            self.register(alpha="line-b")
        self.assertEqual(failed.exception.code, "station_conflict")

    def test_one_station_two_circuits_in_one_batch_is_invalid(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("register-watch-stations",
                      stations=[{"station": "alpha", "circuit": "line-a"},
                                {"station": "alpha", "circuit": "line-b"}])
        self.assertEqual(failed.exception.status, 422)


class WiringPlanTests(NightShiftBench):
    def test_service_prefers_exact_plan_over_saving_a_wire(self):
        self.register_four()
        plan = self.open_shift()
        self.assertEqual(plan["spare_worst"], 0)
        self.assertEqual(plan["wires"], 2)
        self.assertEqual(plan["plan"], [{"station": "alpha", "lamp": "lamp-1"},
                                        {"station": "beta", "lamp": "lamp-2"}])
        self.assertEqual(plan["patterns"], 4)

    def test_tighter_wire_stock_forces_an_uncertain_trip(self):
        self.register_four()
        plan = self.open_shift(wires=1)
        self.assertEqual(plan["spare_worst"], 1)
        self.assertEqual(plan["wires"], 1)
        self.assertEqual(len(plan["plan"]), 1)

    def test_margins_that_allow_no_plan_are_refused(self):
        self.register_four()
        for overrides in ({"wires": 0, "spare": 1}, {"wires": 1, "spare": 0}):
            with self.subTest(overrides=overrides), self.assertRaises(ServiceError) as failed:
                self.open_shift(**overrides)
            self.assertEqual(failed.exception.code, "plan_infeasible")

    def test_station_may_stay_unwired(self):
        self.register(alpha="line-a")
        plan = self.open_shift(links=[], wires=0, spare=1, scenarios=[[], ["alpha"]])
        self.assertEqual(plan["plan"], [])
        self.assertEqual(plan["wires"], 0)
        self.assertEqual(plan["spare_worst"], 1)

    def test_shift_plan_is_replayable_and_immutable(self):
        self.register_four()
        first = self.open_shift()
        self.assertEqual(self.open_shift(), first)
        self.assertEqual(self.call("inspect-night-shift", shift="night-1"), first)
        with self.assertRaises(ServiceError) as failed:
            self.open_shift(wires=1)
        self.assertEqual(failed.exception.code, "shift_conflict")

    def test_shift_requires_registered_stations(self):
        with self.assertRaises(ServiceError) as failed:
            self.open_shift()
        self.assertEqual(failed.exception.code, "station_unregistered")

    def test_inspect_unknown_shift(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("inspect-night-shift", shift="night-9")
        self.assertEqual(failed.exception.code, "shift_unknown")


class LampSignalTests(NightShiftBench):
    def setUp(self):
        super().setUp()
        self.register_four()
        self.open_shift()

    def test_signal_opens_one_order_per_shift(self):
        order = self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=["lamp-1"])
        self.assertEqual(order["stations"], ["alpha"])
        self.assertEqual(order["circuits"], ["line-a"])
        self.assertEqual(self.call("raise-lamp-signal", order="patrol-1", shift="night-1",
                                   lamps=["lamp-1"]), order)
        with self.assertRaises(ServiceError) as failed:
            self.call("raise-lamp-signal", order="patrol-2", shift="night-1", lamps=["lamp-2"])
        self.assertEqual(failed.exception.code, "signal_handled")
        with self.assertRaises(ServiceError) as failed:
            self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=["lamp-2"])
        self.assertEqual(failed.exception.code, "order_conflict")

    def test_quiet_shift_dispatches_nobody(self):
        order = self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=[])
        self.assertEqual(order["stations"], [])
        self.assertEqual(order["circuits"], [])
        view = self.call("inspect-patrol-order", order="patrol-1")
        self.assertTrue(view["resolved"])

    def test_signal_matching_no_scenario_is_rejected(self):
        self.call("open-night-shift", shift="night-2", lamps=["lamp-1", "lamp-2"],
                  links=[{"station": "alpha", "lamp": "lamp-1"}], wires=1, spare=0,
                  scenarios=[[], ["alpha"]])
        with self.assertRaises(ServiceError) as failed:
            self.call("raise-lamp-signal", order="patrol-2", shift="night-2", lamps=["lamp-2"])
        self.assertEqual(failed.exception.code, "lamp_signal_unknown")

    def test_signal_with_undeclared_lamp_is_invalid(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=["lamp-9"])
        self.assertEqual(failed.exception.status, 422)

    def test_signal_for_unknown_shift_or_order_lookup(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("raise-lamp-signal", order="patrol-1", shift="night-9", lamps=[])
        self.assertEqual(failed.exception.code, "shift_unknown")
        with self.assertRaises(ServiceError) as failed:
            self.call("inspect-patrol-order", order="patrol-9")
        self.assertEqual(failed.exception.code, "order_unknown")

    def test_signal_lookup_p95_stays_under_150ms(self):
        self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=["lamp-1"])
        samples = []
        for _ in range(100):
            begin = time.perf_counter()
            self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=["lamp-1"])
            samples.append(time.perf_counter() - begin)
        samples.sort()
        self.assertLess(samples[94], 0.150)


class PatrolReturnTests(NightShiftBench):
    def setUp(self):
        super().setUp()
        self.register(alpha="line-a", beta="line-b", gamma="line-c")
        self.call("open-night-shift", shift="night-1", lamps=["lamp-1"],
                  links=[{"station": station, "lamp": "lamp-1"}
                         for station in ("alpha", "beta", "gamma")],
                  wires=0, spare=2, scenarios=[["alpha", "beta"], ["gamma"]])
        self.order = self.call("raise-lamp-signal", order="patrol-1", shift="night-1", lamps=[])

    def test_signal_lists_every_station_the_lamps_cannot_rule_out(self):
        self.assertEqual(self.order["stations"], ["alpha", "beta", "gamma"])
        self.assertEqual(self.order["circuits"], ["line-a", "line-b", "line-c"])

    def test_return_records_narrow_the_remaining_dispatch(self):
        step = self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=False)
        self.assertEqual(step["pending"], ["gamma"])
        self.assertFalse(step["resolved"])
        view = self.call("inspect-patrol-order", order="patrol-1")
        self.assertEqual(view["stations"], ["alpha", "beta", "gamma"])
        self.assertEqual(view["pending"], ["gamma"])
        self.assertEqual(view["verified"], {"alpha": "quiet"})
        self.assertEqual(view["circuits"], ["line-c"])
        done = self.call("file-patrol-return", order="patrol-1", station="gamma", alarming=True)
        self.assertEqual(done["pending"], [])
        self.assertTrue(done["resolved"])
        view = self.call("inspect-patrol-order", order="patrol-1")
        self.assertEqual(view["verified"], {"alpha": "quiet", "gamma": "alarming"})
        self.assertEqual(view["circuits"], [])

    def test_replayed_return_does_not_dispatch_again(self):
        step = self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=False)
        self.call("file-patrol-return", order="patrol-1", station="gamma", alarming=True)
        self.assertEqual(self.call("file-patrol-return", order="patrol-1",
                                   station="alpha", alarming=False), step)

    def test_return_must_match_the_lamp_signal(self):
        self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=False)
        with self.assertRaises(ServiceError) as failed:
            self.call("file-patrol-return", order="patrol-1", station="gamma", alarming=False)
        self.assertEqual(failed.exception.code, "return_inconsistent")

    def test_station_off_the_dispatch_cannot_report(self):
        self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=False)
        with self.assertRaises(ServiceError) as failed:
            self.call("file-patrol-return", order="patrol-1", station="beta", alarming=True)
        self.assertEqual(failed.exception.code, "station_not_dispatched")

    def test_station_cannot_change_its_report(self):
        self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=False)
        with self.assertRaises(ServiceError) as failed:
            self.call("file-patrol-return", order="patrol-1", station="alpha", alarming=True)
        self.assertEqual(failed.exception.code, "return_conflict")


class CircuitHoldTests(Workbench):
    def open_signal(self, station, circuit):
        self.app.dispatch("register-watch-stations",
                          {"stations": [{"station": station, "circuit": circuit}]})
        self.app.dispatch("open-night-shift", {
            "shift": "night-1", "lamps": ["lamp-1"],
            "links": [{"station": station, "lamp": "lamp-1"}],
            "wires": 1, "spare": 0, "scenarios": [[], [station]]})
        return self.app.dispatch("raise-lamp-signal",
                                 {"order": "patrol-1", "shift": "night-1", "lamps": ["lamp-1"]})[0]

    def test_release_waits_while_circuit_has_pending_stations(self):
        self.start()
        self.assertEqual(self.run_step(3)["status"], "ready")
        order = self.open_signal("post-east", "line-b")
        self.assertEqual(order["circuits"], ["line-b"])
        with self.assertRaises(ServiceError) as failed:
            self.run_step(6)
        self.assertEqual(failed.exception.code, "circuit_on_hold")
        self.app.dispatch("file-patrol-return",
                          {"order": "patrol-1", "station": "post-east", "alarming": True})
        self.assertEqual(self.run_step(6)["status"], "released")

    def test_hold_only_covers_circuits_of_pending_stations(self):
        self.start()
        self.run_step(3)
        order = self.open_signal("post-south", "line-c")
        self.assertEqual(order["circuits"], ["line-c"])
        self.assertEqual(self.run_step(6)["status"], "released")
