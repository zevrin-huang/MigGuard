"""Decode PG16.15 observation records into reproducible physical observations."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from copy import deepcopy
import re

from catalog import constraint_expr, index_definition, stable
from score import EvidenceError, event_stream


LINE = re.compile(
    r"^(f2-replay-[A-Za-z0-9_-]+)\|([0-9]+)\|LOG:\s+F2OBS "
    r"([0-9]+) ([0-9]+) ([0-9]+) ([0-9]+) ([0-9]+) ([a-z0-9_]+)(?: (.*))?$"
)
LOCKS = ("", "AccessShareLock", "RowShareLock", "RowExclusiveLock",
         "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock",
         "ExclusiveLock", "AccessExclusiveLock")
PROOF = {-1: "not_called", 0: "failed", 1: "proved"}

# PG16.15 observe.patch's F2_LOG payloads, including records that never score.
PAYLOAD = {
    "statement": "1", "statement_done": "1", "statement_error": "1",
    "transaction": "t", "alter_action": "uiih", "phase3_skipped": "u",
    "phase3_open": "uuibu", "phase3_attribute": "ui", "check_history": "uuhh",
    "rewrite_row": "uuuuuu", "not_null": "uibpb", "fk_history": "uuuuuhh",
    "index_build": "uubbh", "relation_create": "uuuuuh", "relation_drop": "uuuuuh",
    "new_locator": "uuuuuuu", "index_locator": "uuuuuuu", "truncate_storage": "uuuuu",
    "heap_swap": "uuuuuuu", "sequence_next_cached": "ubi", "sequence_next": "ubii",
    "sequence_set": "ubi", "tuple": "kuuuuuuux",
}
TOKEN = {
    "1": r"1", "u": r"[0-9]+", "i": r"-?[0-9]+", "b": r"[01]", "p": r"-1|0|1",
    "h": r"-|(?:[0-9a-f]{2})+", "x": r"(?:[-!?]|(?:[0-9a-f]{2})+)(?::(?:[-!?]|(?:[0-9a-f]{2})+))*",
    "k": r"insert|update|delete", "t": r"start|commit|abort|sub_start|sub_commit|sub_abort",
}


@dataclass(frozen=True)
class Record:
    serial: int
    statement: int
    action: int
    subtransaction: int
    depth: int
    kind: str
    args: tuple[str, ...]


def validate_payload(record):
    fields = PAYLOAD.get(record.kind)
    if (fields is None or len(fields) != len(record.args)
            or any(not isinstance(value, str) or not re.fullmatch(TOKEN[field], value)
                   for field, value in zip(fields, record.args))):
        raise EvidenceError(f"invalid PG16.15 payload for {record.kind} at record {record.serial}")


def read_log(path, tag, pid):
    records = []
    with path.open(encoding="utf-8") as source:
        for line in source:
            match = LINE.match(line.rstrip("\n"))
            if not match:
                if re.match(rf"^{re.escape(tag)}\|{pid}\|LOG:\s+F2OBS\b", line):
                    raise EvidenceError("malformed PG16.15 observer record")
                continue
            if match[1] != tag or int(match[2]) != pid:
                continue
            if not line.endswith("\n"):
                raise EvidenceError("observer record is truncated at end of file")
            records.append(Record(*map(int, match.groups()[2:7]), match[8],
                                  tuple((match[9] or "").split())))
            validate_payload(records[-1])
    if not records or [rec.serial for rec in records] != list(range(1, len(records) + 1)):
        raise EvidenceError("observer record stream is missing or contains a gap")
    return records


def verify_boundaries(records, transitions, first_error=None, *, cleanup=False):
    """Match native statement records to every query actually sent by the driver."""
    positions = [position for position, _, _ in transitions]
    if positions != list(range(1, len(positions) + 1)):
        raise EvidenceError("driver statement positions are not a consecutive prefix")
    error = first_error or {}
    failed = error.get("statement_number") if error.get("source") == "postgres" else None
    if error.get("source") == "postgres" and (failed is None or positions[-1:] != [failed]):
        raise EvidenceError("driver error does not identify the final executed statement")
    if type(cleanup) is not bool:
        raise EvidenceError("missing driver cleanup verdict")
    if cleanup:
        positions.append(len(positions) + 1)
    expected = [(position, kind) for position in positions for kind in (
        "statement", "statement_error" if position == failed else "statement_done"
    )]
    boundary = {"statement", "statement_done", "statement_error"}
    actual = [(record.statement, record.kind) for record in records if record.kind in boundary]
    if actual != expected or [record.serial for record in records] != list(range(1, len(records) + 1)):
        raise EvidenceError("observer boundaries disagree with executed driver statements")
    active = None
    last = 0
    transaction_depth = 0
    states = {position: (before, after) for position, before, after in transitions}
    for record in records:
        validate_payload(record)
        if record.kind == "statement":
            active = record.statement
            last = active
            if active in states and (states[active][0] == "INTRANS") != bool(transaction_depth):
                raise EvidenceError("native statement starts in a different driver transaction state")
        # PostgreSQL can abort the transaction after emitting statement_error.
        if record.statement != active and not (
            active is None and record.kind == "transaction" and record.statement == last
        ):
            raise EvidenceError("observer event is outside its statement boundaries")
        if record.kind in {"statement_done", "statement_error"}:
            if (record.kind == "statement_done" and active in states
                    and (states[active][1] == "INTRANS") != bool(transaction_depth)):
                raise EvidenceError("native statement ends in a different driver transaction state")
            active = None
        if record.kind == "transaction":
            transaction, = record.args
            if (record.serial, record.statement, record.action, record.depth, transaction) == (1, 0, 0, 1, "commit"):
                # application_name starts recording during PostgreSQL's startup transaction.
                continue
            if transaction == "start" and transaction_depth == 0:
                transaction_depth = 1
            elif transaction == "sub_start" and transaction_depth >= 1:
                transaction_depth += 1
            elif transaction in {"sub_commit", "sub_abort"} and transaction_depth >= 2:
                transaction_depth -= 1
            elif transaction in {"commit", "abort"} and transaction_depth == 1:
                transaction_depth = 0
            else:
                raise EvidenceError("observer transaction records are out of order")
        elif record.kind not in boundary and not transaction_depth:
            raise EvidenceError("physical observer record is outside a transaction")
    if transaction_depth:
        raise EvidenceError("observer leaves an unclosed transaction")


def verify_event_sources(records, observations, events):
    kinds = {"E1": {"relation_drop", "new_locator", "heap_swap", "truncate_storage"},
             "E2": {"tuple"}, "E3": {"index_build"}, "E4": {"fk_history", "check_history"},
             "E5": {"not_null"}, "E6": {"phase3_open"}}
    sources = {f"s{rec.statement}:a{rec.action}:r{rec.serial}": rec for rec in records}
    tables = observations.get("record_tables", {})
    for event in events:
        record = sources.get(event.action)
        if (record is None or record.kind not in kinds.get(event.kind, ()) or event.statement != record.statement
                or event.table != tables.get(str(record.serial), tables.get(record.serial))):
            raise EvidenceError("normalized event lacks its native physical record")


def verify_event_stream(observations, events):
    from pipeline import encode
    from resources import canonical_json

    def counts(stream):
        return Counter(canonical_json(encode(event)) for event in stream)

    try:
        expected = event_stream(observations, set(observations["existing"]))
        matches = counts(events) == counts(expected)
    except (KeyError, TypeError, ValueError) as err:
        raise EvidenceError("invalid physical event inventory") from err
    if not matches:
        raise EvidenceError("normalized events disagree with the complete physical event inventory")


def text(value):
    return "" if value == "-" else bytes.fromhex(value).decode("utf-8")


def granted(value):
    return tuple(mode for i, mode in enumerate(LOCKS) if i and int(value) & (1 << i))


def fk_definition(sql):
    from pglast import parse_sql
    node = parse_sql(sql)[0].stmt
    return constraint_expr(sql[sql.index("ADD CONSTRAINT") + len("ADD "):]) if (
        len(node.cmds) == 1 and "ADD CONSTRAINT" in sql
    ) else None


def check_definition(value, names):
    value = re.sub(r":location\s+-?\d+", "", value)
    value = re.sub(r":varattnosyn\s+-?\d+", "", value)
    return re.sub(r":varattno\s+(\d+)",
                  lambda m: ":varattno " + repr(names.get(int(m[1]))), value)


def from_records(records, before, statements, seed_tids, *, seeds_by_key=None, after=None):
    """Carry physical row versions within a clone and follow original table OIDs.

    CHECK targets name columns by pre(k) name; a column added by the same script
    (absent from pre(k)) takes its name from the post-replay snapshot `after` of the
    same table OID (§4.6(3)). After a rolled-back script it stays None.
    """
    live = {oid: ".".join(name) for oid, name in before.tables.items()}
    existing = set(live.values())
    columns = {oid: {number: details[0] for number, details in spec.items()}
               for oid, spec in before.columns.items()}
    check_names = {oid: {number: details[0] for number, details in spec.items()}
                   for oid, spec in (after.columns.items() if after is not None else ())}
    for oid, names in columns.items():
        check_names[oid] = check_names.get(oid, {}) | names
    by_id = {stmt.number: stmt for stmt in statements}
    seeds_by_key = deepcopy(seeds_by_key or {})
    rows = defaultdict(dict, deepcopy(seed_tids))
    tx_stack = []
    record_table = {}
    dropped = defaultdict(list)
    rewrites = defaultdict(dict)
    conversions, traversal, phases = [], {}, {}
    physical = []
    statements_started, statements_finished = set(), set()
    active_type = defaultdict(list)
    active_alter = {}
    for rec in records:
        validate_payload(rec)
        values = rec.args
        what = rec.kind
        if what == "statement":
            statements_started.add(rec.statement)
        elif what in {"statement_done", "statement_error"}:
            statements_finished.add(rec.statement)
        if what == "transaction":
            action, = values
            if action == "start":
                tx_stack = [(deepcopy(rows), live.copy(), deepcopy(dropped), deepcopy(seeds_by_key))]
            elif action == "sub_start":
                tx_stack.append((deepcopy(rows), live.copy(), deepcopy(dropped), deepcopy(seeds_by_key)))
            elif action in {"abort", "sub_abort"} and tx_stack:
                rows, live, dropped, seeds_by_key = deepcopy(tx_stack[-1 if action == "sub_abort" else 0])
                if action == "sub_abort":
                    tx_stack.pop()
                else:
                    tx_stack.clear()
            elif action == "sub_commit" and len(tx_stack) > 1:
                tx_stack.pop()
            elif action == "commit":
                tx_stack.clear()
            continue
        if what in {"statement", "statement_done", "statement_error"}:
            continue
        oid = int(values[1] if what == "tuple" else values[0])
        table = live.get(oid)
        record_table[rec.serial] = table
        common = {"statement": rec.statement, "action": f"s{rec.statement}:a{rec.action}:r{rec.serial}",
                  "table": table, "physical_id": rec.serial}
        if what == "relation_drop":
            ns, name = values[1], text(values[5])
            if table in existing:
                dropped[ns, name].append((oid, table, common))
        if what == "relation_create":
            ns, name = values[1], text(values[5])
            if dropped[ns, name]:
                _, table, prior = dropped[ns, name].pop()
                live[oid] = table
                physical.append(prior | {"kind": "E1", "changed_locator": True, "cleared": False,
                                         "replaced": True, "reason": "replacement"})
            continue
        if table not in existing:
            continue

        position = rec.statement, oid
        if what == "alter_action":
            # PostgreSQL and pglast are both fixed to the PG16 enum layout.
            from pglast.enums import AlterTableType
            if int(values[2]) == AlterTableType.AT_AlterColumnType:
                active_type[position].append(text(values[3]))
            active_alter[rec.statement, oid, rec.action] = text(values[3])
        elif what in {"new_locator", "heap_swap", "truncate_storage"}:
            statement = by_id[rec.statement]
            cause = type(statement.node).__name__
            physical.append(common | {
                "kind": "E1", "changed_locator": what != "truncate_storage",
                "cleared": cause == "TruncateStmt" or what == "truncate_storage",
                "replaced": False, "reason": cause,
            })
            if what == "heap_swap":
                rows[oid] = rewrites.pop((oid, int(values[1])), {})
            else:
                rows[oid].clear()
        elif what == "tuple":
            op, _, _locator, old_blk, old_off, new_blk, new_off, _xmin, *remaining = values
            old = int(old_blk), int(old_off)
            new = int(new_blk), int(new_off)
            row = rows[oid].pop(old, None) if op != "insert" else None
            if remaining and op != "delete":
                key = remaining[0]
                if "?" in key and table in seeds_by_key:
                    raise EvidenceError("native tuple key outside registered value encoding")
                known = seeds_by_key.get(table, {})
                if op == "insert":
                    if key != "-":
                        row = known.get(key)
                elif row is not None and key != "-" and "!" not in key:
                    if key in known and known[key] != row:
                        raise EvidenceError("ambiguous observed stable-key reassignment")
                    known[key] = row
            if row is not None:
                physical.append(common | {"kind": "E2", "changed_heap": False,
                                          "changed_seed_rows": [row], "reason": op})
                if op != "delete":
                    rows[oid][new] = row
        elif what == "rewrite_row":
            destination, *coordinates = map(int, values[1:])
            old, new = tuple(coordinates[:2]), tuple(coordinates[2:])
            if old in rows[oid]:
                rewrites[oid, destination][new] = rows[oid][old]
        elif what == "index_build":
            target = index_definition(text(values[4]))
            physical.append(common | {"kind": "E3", "target": target, "reason": "build",
                                      "started": True, "concurrent": bool(int(values[2]))})
        elif what == "fk_history":
            parent = live.get(int(values[1]), f"new:{values[1]}")
            physical.append(common | {"kind": "E4", "target": fk_definition(text(values[6])),
                                      "started": True, "endpoints": (table, parent),
                                      "granted_locks": {table: granted(values[3]),
                                                        parent: granted(values[4])},
                                      "reason": "foreign key"})
        elif what == "check_history":
            target = check_definition(text(values[3]), check_names.get(oid, {}))
            physical.append(common | {"kind": "E4", "target": target, "reason": "check",
                                      "started": True, "endpoints": (table,),
                                      "granted_locks": {table: granted(values[1])}})
            phases[position]["check"] = True
        elif what == "not_null":
            attnum, changed, proof, flag = map(int, values[1:])
            if attnum not in columns.get(oid, {}):
                # New columns are not inferred from their output position.
                name = active_alter.get((rec.statement, oid, rec.action)) or None
            else:
                name = columns[oid][attnum]
            conversions.append(common | {"command": position, "column": name, "attnum": attnum,
                                         "changed": bool(changed), "proof": PROOF[proof], "flag": flag})
        elif what in {"phase3_open", "phase3_skipped"}:
            opened = what == "phase3_open"
            scan = {"command": position, "table": table, "statement": rec.statement,
                    "status": "opened" if opened else "skipped", "attributes": [],
                    "reason": "rewrite" if opened and int(values[1]) else "verify"}
            traversal[position] = scan
            if opened:
                phases[position] = {
                    "rebuild": int(values[1]), "check": False,
                    "granted_locks": {table: granted(values[4])}, "common": common,
                }
        elif what == "phase3_attribute":
            traversal[position]["attributes"].append(int(values[1]))

    if statements_started != statements_finished:
        raise EvidenceError("observer has incomplete statement boundaries")
    for scan_id, phase in phases.items():
        type_targets = active_type.get(scan_id, [])
        if not type_targets or phase["rebuild"] or phase["check"] or any(
            change["changed"] and change["command"] == scan_id
            and change["attnum"] in traversal[scan_id]["attributes"] for change in conversions
        ):
            continue
        if len(type_targets) != 1:
            raise EvidenceError("TYPE scan has no unique attribution")
        physical.append(phase["common"] | {"kind": "E6", "target": type_targets[0],
                        "scan_mechanism": "alter_phase3", "started": True, "covered_by": None,
                        "granted_locks": phase["granted_locks"]})
    return {"complete": True, "not_null": conversions, "phase3": list(traversal.values()),
            "physical": physical, "existing": sorted(existing), "record_tables": record_table}


def normalized_events(records, before, statements, seed_tids, seeds_by_key=None, after=None,
                      *, transitions, first_error=None, cleanup=False):
    verify_boundaries(records, transitions, first_error, cleanup=cleanup)
    observations = from_records(records, before, statements, seed_tids, seeds_by_key=seeds_by_key, after=after)
    observations["driver_cleanup"] = cleanup
    events = event_stream(observations, set(observations["existing"]))
    verify_event_sources(records, observations, events)
    return observations, events
