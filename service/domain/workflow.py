"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, nightwatch, observations
from . import tank_matching as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    nightwatch.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


def release(db, data):
    return dispatches.release(db, data, hold=nightwatch.circuit_hold)


ACTIONS = {
    "stage-aquarium-holding-inventory": stage,
    "publish-holding-capacity": inventory.publish,
    "measure-aquarium-circuit-status": record,
    "recall-quarantine-tanks": recommend,
    "release-holding-list": release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    "register-watch-stations": nightwatch.register_stations,
    "open-night-shift": nightwatch.open_shift,
    "inspect-night-shift": nightwatch.inspect_shift,
    "raise-lamp-signal": nightwatch.raise_signal,
    "file-patrol-return": nightwatch.file_return,
    "inspect-patrol-order": nightwatch.inspect_order,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set()
