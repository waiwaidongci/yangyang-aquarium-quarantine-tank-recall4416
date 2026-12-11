"""Verify invariant residual reporting, incident transitions and archived diagnosis."""
from service.domain import diagnostics
from service.errors import ServiceError
from tests.test_domain_workflow import RULE, Workbench


class DiagnosticTests(Workbench):
    def test_repeated_open_frame_does_not_duplicate_event(self):
        self.start()
        original = self.run_step(4)
        self.assertEqual(self.run_step(4), original)
        with self.app.storage.connection() as db:
            events = diagnostics.events(db, {"stream": self.stream, "rule": RULE})["events"]
        self.assertEqual([row["event"] for row in events], ["open"])

    def test_unchanged_violation_stays_open_without_new_event(self):
        self.start()
        self.run_step(4)
        carried = self.run_step(4, revision=3, observed_at=self.at + 30)
        self.assertIn(RULE, carried["counts_by_rule"])
        self.assertEqual((carried["opened"], carried["closed"], carried["updated"]), (0, 0, 0))

    def test_closure_does_not_erase_old_values(self):
        self.start()
        before = self.run_step(4)
        self.run_step(8)
        with self.app.storage.connection() as db:
            snapshot = diagnostics.get(db, self.stream, 2)
            effect = diagnostics.drift(db, {"stream": self.stream, "before": 2, "after": 3})
        self.assertEqual(snapshot, before)
        self.assertEqual(effect["residual_delta"][RULE], -before["residuals_by_rule"][RULE])

    def test_missing_report_cannot_appear_as_clean(self):
        self.start()
        with self.app.storage.connection() as db, self.assertRaises(ServiceError) as failed:
            diagnostics.get(db, self.stream, 11)
        self.assertEqual(failed.exception.code, "diagnosis_unknown")

    def test_open_stream_rollup_excludes_closed_incidents(self):
        self.start()
        self.run_step(4)
        first = self.app.dispatch("list-inventory-incidents", {})[0]
        self.run_step(8)
        second = self.app.dispatch("list-inventory-incidents", {})[0]
        self.assertGreater(first["total_open_incidents"], 0)
        self.assertEqual(second["total_open_incidents"], 0)

    def measure(self, stream, at, occupied):
        return self.app.dispatch("measure-aquarium-circuit-status", {
            "stream": stream, "inventory_version": 1, "revision": 1, "observed_at": at,
            "measurements": [
                {"event": f"counter-{stream}", "kind": "tank", "tank": "tank-west-a",
                 "occupied": occupied, "cohort": "empty" if occupied == 0 else "arrival-x"},
                {"event": f"control-{stream}", "kind": "circuit", "circuit": "line-a", "closed": False},
            ]})[0]

    def test_rollup_total_counts_every_station_despite_row_limit(self):
        self.start()
        self.measure("post-alpha", self.at + 10, 10)
        self.measure("post-beta", self.at + 20, 10)
        self.measure("post-gamma", self.at + 30, 0)
        self.measure("post-delta", self.at + 40, 0)
        narrow = self.app.dispatch("list-inventory-incidents", {"limit": 2})[0]
        self.assertEqual(narrow["total_open_incidents"], 2)
        self.assertEqual(narrow["streams_checked"], 5)
        self.assertEqual(len(narrow["streams_with_incidents"]), 2)
        single = self.app.dispatch("list-inventory-incidents", {"limit": 1})[0]
        self.assertEqual(single["total_open_incidents"], 2)
        self.assertEqual(len(single["streams_with_incidents"]), 1)
        wide = self.app.dispatch("list-inventory-incidents", {"limit": 5})[0]
        self.assertEqual(wide["total_open_incidents"], 2)
        self.assertEqual([row["stream"] for row in wide["streams_with_incidents"]],
                         ["post-beta", "post-alpha"])
