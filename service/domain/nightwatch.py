"""Night-shift alarm lamps: shared wiring plans, lamp-signal patrol orders and circuit holds."""
from itertools import combinations
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs

MAX_SEARCH_SPACE = 2_000_000


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS watch_stations (
            station TEXT PRIMARY KEY, circuit TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS night_shifts (
            shift TEXT PRIMARY KEY, digest TEXT NOT NULL, spec TEXT NOT NULL,
            plan TEXT NOT NULL, wires INTEGER NOT NULL, spare_worst INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS shift_dispatches (
            shift TEXT NOT NULL REFERENCES night_shifts(shift),
            pattern TEXT NOT NULL, stations TEXT NOT NULL,
            PRIMARY KEY(shift, pattern)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS patrol_orders (
            ref TEXT PRIMARY KEY, shift TEXT NOT NULL REFERENCES night_shifts(shift),
            pattern TEXT NOT NULL, stations TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS patrol_returns (
            ref TEXT NOT NULL REFERENCES patrol_orders(ref),
            station TEXT NOT NULL, alarming INTEGER NOT NULL,
            pending TEXT NOT NULL, resolved INTEGER NOT NULL,
            PRIMARY KEY(ref, station)
        )
    """)


def parse_lamps(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 6:
        raise ValueError("lamps must be an array of 1–6 lamp identifiers")
    lamps = [inputs.token(item, "lamps") for item in value]
    if len(set(lamps)) != len(lamps):
        raise ValueError("Lamp identifiers must be distinct")
    return sorted(lamps)


def parse_links(value, lamps):
    if not isinstance(value, list) or len(value) > 60:
        raise ValueError("links must be an array of at most 60 station-lamp pairs")
    known = set(lamps)
    pairs = set()
    for row in value:
        inputs.fields(row, ("station", "lamp"))
        station = inputs.token(row["station"], "station")
        lamp = inputs.token(row["lamp"], "lamp")
        if lamp not in known:
            raise ValueError(f"Link names undeclared lamp {lamp}")
        pairs.add((station, lamp))
    return sorted(pairs)


def parse_scenarios(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise ValueError("scenarios must list 1–100 possible alarm combinations")
    scenarios = []
    for row in value:
        if not isinstance(row, list) or len(row) > 10:
            raise ValueError("Each scenario lists up to 10 stations")
        stations = [inputs.token(item, "scenarios") for item in row]
        if len(set(stations)) != len(stations):
            raise ValueError("A scenario repeats a station")
        scenarios.append(frozenset(stations))
    if len(set(scenarios)) != len(scenarios):
        raise ValueError("Scenarios must each be listed once")
    return scenarios


def optimize(stations, lamps, links, scenarios, wire_budget, spare_cap):
    """Choose lamp connections minimizing (worst spare trip, wires used).

    Every scenario in ``scenarios`` lights the union of its members' lamps. The
    patrol order for a lamp pattern is the union of all scenarios sharing that
    pattern, so a scenario's spare trips are the union size minus its own size.
    Returns (edges, worst_spare) or None when the margins allow no plan.
    """
    lamp_index = {lamp: offset for offset, lamp in enumerate(lamps)}
    active = sorted({station for scenario in scenarios for station in scenario})
    allowed = {station: set() for station in active}
    for station, lamp in links:
        if station in allowed:
            allowed[station].add(lamp_index[lamp])
    options = []
    for station in active:
        bits = sorted(allowed[station])
        masks = {0}
        for size in range(1, len(bits) + 1):
            for combo in combinations(bits, size):
                mask = 0
                for bit in combo:
                    mask |= 1 << bit
                masks.add(mask)
        options.append(sorted(masks))
    space = 1
    for choice in options:
        space *= len(choice)
    if space > MAX_SEARCH_SPACE:
        raise ValueError("Wiring search space exceeds the per-shift limit")
    index = {station: offset for offset, station in enumerate(active)}
    scenario_masks = []
    for scenario in scenarios:
        mask = 0
        for station in scenario:
            mask |= 1 << index[station]
        scenario_masks.append(mask)
    coverage = [sum(mask >> offset & 1 for mask in scenario_masks) for offset in range(len(active))]
    sequence = sorted(range(len(active)), key=lambda offset: (-coverage[offset], active[offset]))
    best = None
    assignment = [0] * len(active)

    def evaluate():
        groups = {}
        for mask in scenario_masks:
            pattern = 0
            offset, rest = 0, mask
            while rest:
                if rest & 1:
                    pattern |= assignment[offset]
                offset += 1
                rest >>= 1
            union, smallest = groups.get(pattern, (0, len(active) + 1))
            groups[pattern] = (union | mask, min(smallest, mask.bit_count()))
        spare = 0
        for union, smallest in groups.values():
            spare = max(spare, union.bit_count() - smallest)
        wires = sum(mask.bit_count() for mask in assignment)
        return spare, wires

    def search(position, wires):
        nonlocal best
        if wires > wire_budget or (best and best[0][0] == 0 and wires >= best[0][1]):
            return
        if position == len(sequence):
            key = (*evaluate(), tuple(assignment))
            if best is None or key < best[0]:
                best = (key, tuple(assignment))
            return
        offset = sequence[position]
        for mask in options[offset]:
            assignment[offset] = mask
            search(position + 1, wires + mask.bit_count())

    search(0, 0)
    if best is None or best[0][0] > spare_cap:
        return None
    edges = []
    for offset, station in enumerate(active):
        for lamp, bit in lamp_index.items():
            if best[1][offset] >> bit & 1:
                edges.append((station, lamp))
    return sorted(edges), best[0][0]


def dispatch_rows(plan, scenarios):
    """Map every reachable lamp pattern to the stations it cannot rule out."""
    connected = {}
    for edge in plan:
        connected.setdefault(edge["station"], set()).add(edge["lamp"])
    rows = {}
    for scenario in scenarios:
        lit = set()
        for station in scenario:
            lit |= connected.get(station, set())
        key = tuple(sorted(lit))
        rows.setdefault(key, set()).update(scenario)
    return {key: sorted(value) for key, value in rows.items()}


def register_stations(db, data):
    inputs.fields(data, ("stations",))
    raw = data["stations"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 40:
        raise ValueError("stations must be an array of 1–40 records")
    mapping = {}
    for row in raw:
        inputs.fields(row, ("station", "circuit"))
        station = inputs.token(row["station"], "station")
        circuit = inputs.token(row["circuit"], "circuit")
        if station in mapping and mapping[station] != circuit:
            raise ValueError(f"Station {station} lists two circuits")
        mapping[station] = circuit
    for station, circuit in sorted(mapping.items()):
        row = db.execute("SELECT circuit FROM watch_stations WHERE station=?", (station,)).fetchone()
        if row is None:
            db.execute("INSERT INTO watch_stations VALUES (?, ?)", (station, circuit))
        elif row["circuit"] != circuit:
            raise ServiceError(409, "station_conflict", f"Station {station} already manages {row['circuit']}")
    return {"stations": {station: mapping[station] for station in sorted(mapping)}}


def station_known(db, station):
    return db.execute("SELECT 1 FROM watch_stations WHERE station=?", (station,)).fetchone() is not None


def circuits_of(db, stations):
    found = set()
    for station in stations:
        row = db.execute("SELECT circuit FROM watch_stations WHERE station=?", (station,)).fetchone()
        if row is not None:
            found.add(row["circuit"])
    return found


def shift_view(spec, plan, wires, spare_worst, patterns):
    return {"shift": spec["shift"], "stations": spec["stations"], "lamps": spec["lamps"],
            "links": spec["links"], "wire_budget": spec["wires"], "spare": spec["spare"],
            "scenarios": spec["scenarios"], "plan": plan, "wires": wires,
            "spare_worst": spare_worst, "patterns": patterns}


def patterns_count(db, shift):
    return db.execute("SELECT count(*) FROM shift_dispatches WHERE shift=?", (shift,)).fetchone()[0]


def open_shift(db, data):
    inputs.fields(data, ("shift", "lamps", "links", "wires", "scenarios", "spare"))
    shift = inputs.token(data["shift"], "shift")
    lamps = parse_lamps(data["lamps"])
    links = parse_links(data["links"], lamps)
    wires = inputs.number(data["wires"], "wires", 0, 64)
    spare = inputs.number(data["spare"], "spare", 0, 64)
    scenarios = parse_scenarios(data["scenarios"])
    stations = sorted({station for scenario in scenarios for station in scenario}
                      | {station for station, _ in links})
    if not 1 <= len(stations) <= 10:
        raise ValueError("A shift covers 1–10 stations")
    missing = [station for station in stations if not station_known(db, station)]
    if missing:
        raise ServiceError(409, "station_unregistered",
                           "Register circuits for stations first: " + ", ".join(missing))
    spec = {"shift": shift, "lamps": lamps,
            "links": [{"station": station, "lamp": lamp} for station, lamp in links],
            "wires": wires, "spare": spare,
            "scenarios": sorted(sorted(scenario) for scenario in scenarios),
            "stations": stations}
    digest = payload_hash(spec)
    row = db.execute("SELECT * FROM night_shifts WHERE shift=?", (shift,)).fetchone()
    if row is not None:
        if row["digest"] != digest:
            raise ServiceError(409, "shift_conflict", "Shift identifier already names a different plan")
        return shift_view(json.loads(row["spec"]), json.loads(row["plan"]),
                          row["wires"], row["spare_worst"], patterns_count(db, shift))
    found = optimize(stations, lamps, links, scenarios, wires, spare)
    if found is None:
        raise ServiceError(409, "plan_infeasible", "No wiring fits both the wire stock and the spare-trip limit")
    edges, spare_worst = found
    plan = [{"station": station, "lamp": lamp} for station, lamp in edges]
    dispatches = dispatch_rows(plan, spec["scenarios"])
    db.execute("INSERT INTO night_shifts VALUES (?, ?, ?, ?, ?, ?)",
               (shift, digest, encode(spec), encode(plan), len(plan), spare_worst))
    db.executemany("INSERT INTO shift_dispatches VALUES (?, ?, ?)",
                   [(shift, encode(list(pattern)), encode(stations))
                    for pattern, stations in sorted(dispatches.items())])
    return shift_view(spec, plan, len(plan), spare_worst, len(dispatches))


def inspect_shift(db, data):
    inputs.fields(data, ("shift",))
    shift = inputs.token(data["shift"], "shift")
    row = db.execute("SELECT * FROM night_shifts WHERE shift=?", (shift,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_unknown", "No night shift with this identifier")
    return shift_view(json.loads(row["spec"]), json.loads(row["plan"]),
                      row["wires"], row["spare_worst"], patterns_count(db, shift))


def load_shift(db, shift):
    row = db.execute("SELECT * FROM night_shifts WHERE shift=?", (shift,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_unknown", "No night shift with this identifier")
    return json.loads(row["spec"]), json.loads(row["plan"])


def order_view(db, row):
    stations = json.loads(row["stations"])
    return {"order": row["ref"], "shift": row["shift"], "lamps": json.loads(row["pattern"]),
            "stations": stations, "circuits": sorted(circuits_of(db, stations))}


def raise_signal(db, data):
    inputs.fields(data, ("order", "shift", "lamps"))
    ref = inputs.token(data["order"], "order")
    shift = inputs.token(data["shift"], "shift")
    spec, _ = load_shift(db, shift)
    if not isinstance(data["lamps"], list):
        raise ValueError("lamps must list the lit lamp identifiers")
    lit = sorted({inputs.token(item, "lamps") for item in data["lamps"]})
    unknown = [lamp for lamp in lit if lamp not in spec["lamps"]]
    if unknown:
        raise ValueError(f"Signal names undeclared lamps: {', '.join(unknown)}")
    pattern = encode(lit)
    row = db.execute("SELECT * FROM patrol_orders WHERE ref=?", (ref,)).fetchone()
    if row is not None:
        if row["shift"] == shift and row["pattern"] == pattern:
            return order_view(db, row)
        raise ServiceError(409, "order_conflict", "Patrol order identifier was used for another signal")
    if db.execute("SELECT 1 FROM patrol_orders WHERE shift=?", (shift,)).fetchone():
        raise ServiceError(409, "signal_handled", "This shift already opened its patrol order")
    found = db.execute("SELECT stations FROM shift_dispatches WHERE shift=? AND pattern=?",
                       (shift, pattern)).fetchone()
    if found is None:
        raise ServiceError(409, "lamp_signal_unknown", "Lamp signal matches no scenario of this shift")
    db.execute("INSERT INTO patrol_orders VALUES (?, ?, ?, ?)", (ref, shift, pattern, found["stations"]))
    row = db.execute("SELECT * FROM patrol_orders WHERE ref=?", (ref,)).fetchone()
    return order_view(db, row)


def returns_of(db, ref):
    rows = db.execute("SELECT station, alarming FROM patrol_returns WHERE ref=?", (ref,)).fetchall()
    return {row["station"]: bool(row["alarming"]) for row in rows}


def consistent_scenarios(spec, plan, pattern, returns):
    connected = {}
    for edge in plan:
        connected.setdefault(edge["station"], set()).add(edge["lamp"])
    want = set(pattern)
    consistent = []
    for scenario in spec["scenarios"]:
        lit = set()
        for station in scenario:
            lit |= connected.get(station, set())
        if lit != want:
            continue
        if all((station in scenario) == alarming for station, alarming in returns.items()):
            consistent.append(set(scenario))
    return consistent


def pending_of(spec, plan, pattern, returns):
    consistent = consistent_scenarios(spec, plan, pattern, returns)
    pool = set().union(*consistent) if consistent else set()
    return sorted(pool - set(returns)), consistent


def file_return(db, data):
    inputs.fields(data, ("order", "station", "alarming"))
    ref = inputs.token(data["order"], "order")
    station = inputs.token(data["station"], "station")
    alarming = inputs.boolean(data["alarming"], "alarming")
    row = db.execute("SELECT * FROM patrol_orders WHERE ref=?", (ref,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_unknown", "No patrol order with this identifier")
    prior = db.execute("SELECT * FROM patrol_returns WHERE ref=? AND station=?", (ref, station)).fetchone()
    if prior is not None:
        if bool(prior["alarming"]) == alarming:
            return {"order": ref, "station": station, "alarming": alarming,
                    "pending": json.loads(prior["pending"]), "resolved": bool(prior["resolved"])}
        raise ServiceError(409, "return_conflict", "Station already reported a different result")
    spec, plan = load_shift(db, row["shift"])
    returns = returns_of(db, ref)
    pattern = json.loads(row["pattern"])
    pending, consistent = pending_of(spec, plan, pattern, returns)
    if station not in pending:
        raise ServiceError(409, "station_not_dispatched", "Station is not on the current dispatch")
    remaining = [scenario for scenario in consistent if (station in scenario) == alarming]
    if not remaining:
        raise ServiceError(409, "return_inconsistent", "Return record contradicts the lamp signal")
    returns[station] = alarming
    pending = sorted(set().union(*remaining) - set(returns))
    resolved = not pending
    db.execute("INSERT INTO patrol_returns VALUES (?, ?, ?, ?, ?)",
               (ref, station, int(alarming), encode(pending), int(resolved)))
    return {"order": ref, "station": station, "alarming": alarming,
            "pending": pending, "resolved": resolved}


def inspect_order(db, data):
    inputs.fields(data, ("order",))
    ref = inputs.token(data["order"], "order")
    row = db.execute("SELECT * FROM patrol_orders WHERE ref=?", (ref,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_unknown", "No patrol order with this identifier")
    spec, plan = load_shift(db, row["shift"])
    returns = returns_of(db, ref)
    pending, _ = pending_of(spec, plan, json.loads(row["pattern"]), returns)
    verified = {station: ("alarming" if alarming else "quiet")
                for station, alarming in sorted(returns.items())}
    return order_view(db, row) | {"pending": pending, "verified": verified,
                                  "resolved": not pending,
                                  "circuits": sorted(circuits_of(db, pending))}


def held_circuits(db):
    held = set()
    for row in db.execute("SELECT * FROM patrol_orders").fetchall():
        spec, plan = load_shift(db, row["shift"])
        returns = returns_of(db, row["ref"])
        pending, _ = pending_of(spec, plan, json.loads(row["pattern"]), returns)
        held |= circuits_of(db, pending)
    return held


def circuit_hold(db, circuits):
    blocked = sorted(set(circuits) & held_circuits(db))
    if blocked:
        raise ServiceError(409, "circuit_on_hold",
                           "Water circuit suspended by an open patrol order: " + ", ".join(blocked))
