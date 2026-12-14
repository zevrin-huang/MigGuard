"""Compare the recorded PostgreSQL evidence under preregistration §4."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Hashable, Iterable
from technical import TechnicalFailure


class EvidenceError(TechnicalFailure):
    """An expected observation is missing or cannot be compared."""


@dataclass(frozen=True)
class Event:
    kind: str
    table: str
    action: str
    statement: int
    target: Hashable | None = None
    blocking: frozenset[str] = frozenset()
    rows: frozenset[str] = frozenset()
    reason: str | None = None

    @property
    def key(self):
        # E1 compares the total irrespective of the physical mechanism.
        return self.kind, self.table, None if self.kind == "E1" else self.target


BLOCKING = frozenset({
    "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock",
})


def blocking_tables(locks, endpoints, existing):
    return frozenset(
        table for table in set(endpoints) & set(existing)
        if BLOCKING.intersection(locks.get(table, ()))
    )


def e5_events(conversions, traversals, existing):
    """Use the actual Phase 3 attribute set independently of proof order.

    A traversal records the command, table, observation status, opened reason,
    checked attributes and statement. A conversion records a unique action and
    the real proof state, which remains in the raw observation.
    """
    def position(row):
        command = row["command"]
        # Native (statement, relation) keys are JSON arrays in archived replays.
        return (tuple(command) if isinstance(command, list) else command), row["table"]

    scans = {}
    for scan in traversals:
        key = position(scan)
        if key in scans or scan["status"] not in {"opened", "skipped"}:
            raise EvidenceError("invalid Phase 3 record")
        scans[key] = scan
    result = []
    seen = set()
    for change in conversions:
        if change["proof"] not in {"proved", "failed", "not_called"}:
            raise EvidenceError("unknown proof state")
        if not change["changed"] or change["table"] not in existing:
            continue
        key = position(change)
        scan = scans.get(key)
        if scan is None:
            raise EvidenceError("missing Phase 3 record for new NOT NULL")
        identity = (*key, change["attnum"])
        if identity in seen:
            raise EvidenceError("duplicate physical NOT NULL transition")
        seen.add(identity)
        if scan["status"] == "opened" and change["attnum"] in scan["attributes"]:
            result.append(Event("E5", change["table"], change["action"],
                                change["statement"], change["column"],
                                reason=scan["reason"]))
    return result


def event_stream(observations, existing):
    """Translate recording-path events with stable action and object identities."""
    if observations.get("complete") is not True:
        raise EvidenceError("incomplete physical evidence")
    result = e5_events(observations["not_null"], observations["phase3"], existing)
    recorded_actions = set()
    for obs in observations["physical"]:
        table = obs["table"]
        if table not in existing:
            continue
        kind = obs["kind"]
        action = obs["action"]
        statement = obs["statement"]
        target = obs.get("target")
        reason = obs.get("reason")
        blocking = frozenset()
        rows = frozenset()
        if kind == "E1":
            if not (obs["changed_locator"] or obs["cleared"] or obs["replaced"]):
                continue
        elif kind == "E2":
            if obs["changed_heap"]:
                continue
            rows = frozenset(obs["changed_seed_rows"])
            if not rows:
                continue
        elif kind == "E3":
            if not obs["started"] or obs["concurrent"]:
                continue
        elif kind == "E4":
            if not obs["started"]:
                continue
            blocking = blocking_tables(obs["granted_locks"], obs["endpoints"], existing)
            if not blocking:
                continue
        elif kind == "E6":
            if not obs["started"] or obs["covered_by"] is not None:
                continue
            blocking = blocking_tables(obs["granted_locks"], [table], existing)
            if not blocking:
                continue
            target = target, obs["scan_mechanism"]
        else:
            raise EvidenceError(f"unknown physical event {kind!r}")
        # Low-level duplicate observations of one action share its physical ID.
        key = kind, table, obs["physical_id"]
        if key in recorded_actions:
            continue
        recorded_actions.add(key)
        result.append(Event(kind, table, action, statement, target, blocking, rows, reason))
    return result


def matching_size(edges, indices):
    """Maximum bipartite cardinality between selected output and reference events."""
    claimed = {}

    def augment(output, seen):
        for reference in edges[output]:
            if reference in seen:
                continue
            seen.add(reference)
            if reference not in claimed or augment(claimed[reference], seen):
                claimed[reference] = output
                return True
        return False

    for index in indices:
        augment(index, set())
    return len(claimed)


def candidates(output, reference):
    return [
        tuple(
            index for index, other in enumerate(reference)
            if event.key == other.key
            and (event.kind == "E1" or event.target is not None)
            and (event.kind != "E4" or event.blocking <= other.blocking)
        )
        for event in output
    ]


def diagnostic_match_graph(edges, actions, hit_actions, e2_excess):
    hit = {i for i, action in enumerate(actions) if action is not None and action in hit_actions}
    if hit_actions.intersection(e2_excess):
        return "certain"
    regular = [i for i, action in enumerate(actions) if action is not None]
    if not hit:
        return "none"
    maximum = matching_size(edges, regular)
    # A matchable subset of left vertices extends to a maximum matching.
    if matching_size(edges, sorted(hit)) < len(hit):
        return "certain"
    if any(matching_size(edges, [j for j in regular if j != i]) == maximum
           for i in hit):
        return "ambiguous"
    return "none"


@dataclass(frozen=True)
class Impact:
    output: tuple[Event, ...]
    reference: tuple[Event, ...]
    edges: tuple[tuple[int, ...], ...]
    excess: dict
    excess_rows: dict[str, frozenset[str]]
    exempt_rows: dict[str, frozenset[str]]

    @property
    def low(self):
        return not self.excess and not self.excess_rows

    def diagnostic_match(self, hit_actions):
        """Whether all maximum matchings leave at least one diagnosed excess."""
        return diagnostic_match_graph(hit_actions=hit_actions, **self.diagnostic_graph())

    def diagnostic_graph(self):
        return {
            "edges": self.edges,
            "actions": [event.action if event.kind != "E2" else None for event in self.output],
            "e2_excess": sorted({event.action for event in self.output if event.kind == "E2"
                                 and event.rows & self.excess_rows.get(event.table, frozenset())}),
        }


def compare_events(output: Iterable[Event], reference: Iterable[Event], layer: str):
    output, reference = tuple(output), tuple(reference)
    edges = candidates(output, reference)
    by_key = defaultdict(list)
    rows_out, rows_ref = defaultdict(set), defaultdict(set)
    for i, event in enumerate(output):
        if event.kind == "E2":
            rows_out[event.table].update(event.rows)
        else:
            by_key[event.key].append(i)
    for event in reference:
        if event.kind == "E2":
            rows_ref[event.table].update(event.rows)
    excess = {}
    for key, ids in by_key.items():
        count = len(ids) - matching_size(edges, ids)
        if count:
            excess[key] = count
    e1_ref = {event.table for event in reference if event.kind == "E1"}
    e1_out = {event.table for event in output if event.kind == "E1"}
    excess_rows, exempt_rows = {}, {}
    for table, row_ids in rows_out.items():
        difference = row_ids - rows_ref[table]
        if difference:
            bucket = exempt_rows if layer == "tr" and table in e1_ref - e1_out else excess_rows
            bucket[table] = frozenset(difference)
    return Impact(output, reference, tuple(edges), excess, excess_rows, exempt_rows)


@dataclass(frozen=True)
class ColumnData:
    type: tuple
    values: tuple[bytes | None, ...]


@dataclass(frozen=True)
class SeedData:
    columns: dict[str, ColumnData]
    key: tuple[str, ...]


def compare_data(output, expected, other_output_counts, other_expected_counts, *, requirements=None):
    """Compare independently comparable keys, cells and nonseed counts."""
    differences, incomparable = [], []
    def record(key, status):
        if requirements is not None:
            requirements["data " + repr(key)] = status

    for table, want in expected.items():
        have = output.get(table)
        if requirements is not None:
            expected_keys = zip(*(want.columns[name].values for name in want.key), strict=True) if (
                want.key and set(want.key) <= want.columns.keys()) else ()
            for seed in expected_keys:
                record((table, "missing_key", seed), "unknown")
                for name in want.columns:
                    record((table, name, seed), "unknown")
            record((table, "duplicate key"), "unknown")
            record((table, "key_membership_known"), "unknown")
        if have is None:
            incomparable.append((table, "missing table"))
            continue
        comparable = set()
        for name, column in want.columns.items():
            candidate = have.columns.get(name)
            if candidate is not None and candidate.type == column.type:
                comparable.add(name)
            else:
                incomparable.append((table, name))
        if want.key != have.key or not set(want.key) <= comparable or not want.key:
            incomparable.append((table, "key"))
            continue
        keys_a = tuple(zip(*(have.columns[name].values for name in have.key), strict=True))
        keys_b = tuple(zip(*(want.columns[name].values for name in want.key), strict=True))
        if any(None in key for key in (*keys_a, *keys_b)):
            incomparable.append((table, "NULL key"))
            continue
        a, b = {key: i for i, key in enumerate(keys_a)}, {key: i for i, key in enumerate(keys_b)}
        if len(a) != len(keys_a) or len(b) != len(keys_b):
            differences.append((table, "duplicate key"))
            record((table, "duplicate key"), "violated")
            continue
        record((table, "duplicate key"), "satisfied")
        record((table, "key_membership_known"), "satisfied")
        if a.keys() != b.keys():
            differences.append((table, "key sets", a.keys() - b.keys(), b.keys() - a.keys()))
        for seed in b:
            record((table, "missing_key", seed), "satisfied" if seed in a else "violated")
        for seed in a.keys() - b.keys():
            record((table, "extra_key", seed), "violated")
        for key in a.keys() & b.keys():
            for name in comparable:
                changed = have.columns[name].values[a[key]] != want.columns[name].values[b[key]]
                record((table, name, key), "violated" if changed else "satisfied")
                if changed:
                    differences.append((table, name, key))
    for table, count in other_expected_counts.items():
        if table not in other_output_counts:
            incomparable.append((table, "missing nonseed table"))
            record((table, "nonseed row count"), "unknown")
        elif other_output_counts[table] != count:
            differences.append((table, "nonseed row count"))
            record((table, "nonseed row count"), "violated")
        else:
            record((table, "nonseed row count"), "satisfied")
    return ("different" if differences else "incomparable" if incomparable else "equal",
            differences, incomparable)


@dataclass(frozen=True)
class CatalogObject:
    family: str
    identity: Hashable
    definition: Hashable
    name: str
    column_order: tuple = ()
    validates: bool | None = None
    redundant_check: bool = False


def compare_catalog(output, expected):
    """Compare normalized, binding-aware catalog records, preserving multiplicity."""
    def signature(obj):
        return obj.family, obj.identity, obj.definition, obj.validates

    target_core = Counter(map(signature, expected))
    seen = Counter()
    effective = []
    for obj in sorted(output, key=lambda value: value.redundant_check):
        key = signature(obj)
        if obj.redundant_check and seen[key] >= target_core[key]:
            continue
        seen[key] += 1
        effective.append(obj)

    def strict(objects):
        return Counter((obj.family, obj.identity, obj.definition, obj.validates,
                        obj.name, obj.column_order) for obj in objects)

    def structure(objects):
        return Counter((obj.family, obj.identity) for obj in objects)

    definitions_out = {(obj.family, obj.identity, obj.definition)
                       for obj in output if obj.validates is False}
    missing_validation = any(
        obj.validates is True and (obj.family, obj.identity, obj.definition) in definitions_out
        for obj in expected
    )
    return {
        "core": seen == target_core,
        "strict": strict(output) == strict(expected),
        "missing_validation": missing_validation,
        "structure_changed": structure(effective) != structure(expected),
    }


def c1(*, timeout=False, truncated=False, has_closed_fence=False, sql=True,
       syntax_error=False, rejected=False, first_error=None, open_transaction=False):
    if timeout or truncated and not has_closed_fence:
        return "C1e"
    if not sql or syntax_error:
        return "C1b"
    if rejected:
        return "C1a"
    if first_error:
        if (first_error["sqlstate"] == "25001" and first_error["concurrent_index"]
                and first_error["in_explicit_transaction"]):
            return "C1c"
        return "C1d"
    return "C1d" if open_transaction else None


def classify(exec_failure, catalog=None, data=None, impact=None, *, structure_incomparable=False):
    if exec_failure is not None:
        return {
            "class": "C1", "subclasses": [exec_failure], "exec": False,
            "core": None, "strict": None, "data": None, "low": None,
        }
    if catalog is None or data is None or impact is None:
        raise EvidenceError("missing executed-script evidence")
    if data == "incomparable" and catalog["core"]:
        raise EvidenceError("data incomparable with equal core catalog")
    low = impact.low
    if not catalog["core"] or data != "equal":
        subclass = ("C2b" if data == "different" else
                    "C2a" if catalog["missing_validation"] else
                    "C2d" if catalog["structure_changed"] or structure_incomparable else "C2c")
        category, subclasses = "C2", [subclass]
    elif not low:
        category = "C3"
        subclasses = sorted({key[0] for key in impact.excess}
                            | ({"E2"} if impact.excess_rows else set()))
    else:
        category, subclasses = "C4", []
    return {
        "class": category, "subclasses": subclasses, "exec": True,
        "core": catalog["core"], "strict": catalog["strict"], "data": data, "low": low,
    }
