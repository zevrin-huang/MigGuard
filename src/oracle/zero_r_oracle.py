import sys; sys.dont_write_bytecode = True

from collections import Counter
from dataclasses import dataclass, replace
from math import inf

from guard import require_registered
from clearance import semantics
from feedback import Extraction
from prompts import qualified
from score import EvidenceError, Event, classify, compare_catalog, compare_data, compare_events, matching_size

INCOMPARABLE_EVIDENCE = "data incomparable with equal core catalog"


def sql_input(sql):
    return Extraction(sql, False, True, None)


def key_positions(data):
    return {key: i for i, key in enumerate(zip(*(data.columns[col].values for col in data.key), strict=True))}


def changed_rows(pre_data, d):
    result = []
    for oid, old_name in d.pre.tables.items():
        new_name = d.post.tables.get(oid)
        before, after = pre_data.get(old_name), d.data.get(new_name)
        if before is None or after is None:
            continue
        # Frozen native row identities use the bytewise order of the pre-state stable key.
        old, new = key_positions(before), key_positions(after)
        old_cols = d.pre.columns[oid]
        new_cols = d.post.columns[oid]
        retained = [(old_cols[n][0], new_cols[n][0]) for n in old_cols.keys() & new_cols.keys()]
        varying = [new_cols[n][0] for n in new_cols.keys() - old_cols.keys()
                   if len(set(after.columns[new_cols[n][0]].values)) > 1]
        name = ".".join(old_name)
        rows = {f"{name}:{rank}" for rank, key in enumerate(sorted(old), 1)
                if key not in new or varying or any(before.columns[a].values[old[key]] !=
                                                     after.columns[b].values[new[key]] for a, b in retained)}
        if rows:
            result.append(Event("E2", name, "", 0, rows=frozenset(rows)))
    return result


def catalog_allowances(d, before_data):
    def required_indexes(snap):
        keys = []
        for obj in snap.catalog:
            if obj.family != "index":
                continue
            definition, props, owner = obj.definition[:3]
            if owner and (owner[0][1] == "x" or owner[0][1] == "u" and props[6]):
                keys.append((".".join(obj.identity), definition))
        return Counter(keys)
    new = required_indexes(d.post) - required_indexes(d.pre)
    initial_oids = {tuple(name): oid for oid, name in d.pre.tables.items()}
    present = set(d.post.tables.values())
    cleared = {(r["statement"], r["table"]) for r in d.physical["physical"]
               if r["kind"] == "E1" and r.get("cleared")}
    for e in d.events:
        if e.kind == "E3" and new[e.table, e.target]:
            new[e.table, e.target] -= 1
            yield e
        if e.kind == "E1":
            table = tuple(e.table.split("."))
            post_name = d.post.tables.get(initial_oids.get(table))
            emptied = (table in before_data and post_name in d.data and key_positions(before_data[table])
                       and not key_positions(d.data[post_name]))
            if (post_name is None and table not in present) or ((e.statement, e.table) in cleared and emptied):
                yield e


TYPE_EVENTS = {"E1", "E3", "E4", "E6"}


def column_values(run, table, name):
    data = (run.data or {}).get(table)
    if data is None or name not in data.columns:
        raise ValueError("type probe lacks comparable seed column")
    col = data.columns[name]
    return col.type, {key: col.values[pos] for key, pos in key_positions(data).items()}


def damp(box, d):
    from facts import final_key, original_key, parse_actions
    from pglast import Error as ParseError
    from pglast.stream import RawStream
    audit, events = [], []
    actions = None
    for index, stmt in enumerate(d.statements):
        node = stmt.node
        if type(node).__name__ != "AlterTableStmt":
            continue
        cmds = [c for c in node.cmds if c.subtype.name == "AT_AlterColumnType"]
        table = node.relation.schemaname or "public", node.relation.relname
        original = [e for e in d.events if e.statement == stmt.number and e.kind in TYPE_EVENTS]
        if not cmds or not original:
            continue
        columns = []
        try:
            if actions is None:
                actions = parse_actions("\n;\n".join(s.sql for s in d.statements))
            typed = {a.targets[0][-1]: a for a in actions if a.id.startswith(f"s{stmt.number}.")
                     and a.kind == "AT_AlterColumnType" and a.targets}
            for cmd in cmds:
                action = typed[cmd.name]
                columns.append((original_key(action, action.targets[0], actions),
                                final_key(action, action.targets[0], actions)))
            if columns[0][0][1:-1] not in d.pre.tables.values():
                continue
            if len(node.cmds) != 1:
                raise ValueError("compound type command")
            cmd = cmds[0]
            prefix = [s.sql for s in d.statements[:index]]
            suffix = ["COMMIT"] if d.transitions[index][2] == "INTRANS" else []
            def probe(sql):
                return box.run(sql_input("\n;\n".join([*prefix, sql, *suffix])))
            minimal = (f"ALTER TABLE {qualified(table)} ALTER COLUMN {qualified((cmd.name,))} "
                       f"TYPE {RawStream()(cmd.def_.typeName)}")
            tested = probe(minimal)
            mode = "implicit"
            _, schema, relation, final_col = columns[0][1]
            wanted = column_values(d, (schema, relation), final_col)
            if tested.exec_failure or column_values(tested, table, cmd.name) != wanted:
                tested = probe(stmt.sql)
                mode = "original_using"
                if tested.exec_failure or column_values(tested, table, cmd.name) != wanted:
                    raise ValueError("type conversion cannot verify target cells")
            events.extend(e for e in tested.events if e.statement == stmt.number and e.kind in TYPE_EVENTS)
            audit.append((stmt.number, mode))
        except (KeyError, ValueError, TypeError, AttributeError, IndexError, NotImplementedError, ParseError) as error:
            # Only an attested heap change of this type's table can survive uncertainty.
            if not columns and len(d.statements) == 1:
                columns = [(("column", *table, c.name), ("column", *table, c.name)) for c in cmds]
            for old, new in columns:
                before, after = d.pre.identities.get(old), d.post.identities.get(new)
                if not before or not after or (before["table_oid"], before["attnum"]) != (after["table_oid"], after["attnum"]):
                    continue
                def typ(snap, key):
                    meta = snap.identities[key]
                    return snap.columns[meta["table_oid"]][meta["attnum"]][1]
                if box.nonbinary(typ(d.pre, old), typ(d.post, new)):
                    name = ".".join(old[1:-1])
                    events.extend(e for e in original if e.kind == "E1" and e.table == name)
                    break
            audit.append((stmt.number, "fallback:" + type(error).__name__))
    return events, audit


@dataclass(frozen=True)
class SemanticState:
    post: object
    data: dict
    other_counts: dict


@dataclass(frozen=True)
class Target:
    d: object
    allowance: tuple
    type_heaps: frozenset
    probes: tuple


def prepare(case, box, *, physical=True, damp_exemption=True):
    require_registered(case.op_id)
    d = box.run(sql_input(case.d_sql), stock=not physical)
    if d.exec_failure or d.seed_problems:
        raise ValueError(f"invalid ORM target replay ({d.exec_failure})")
    state = SemanticState(d.post, d.data, d.other_counts)
    if not physical:
        return Target(state, (), frozenset(), ())
    probes, audit = damp(box, d) if damp_exemption else ([], [])
    allowance = [*changed_rows(box.pre_data, d), *catalog_allowances(d, box.pre_data), *probes]
    return Target(state, tuple(allowance), frozenset(e.table for e in probes if e.kind == "E1"), tuple(audit))


@dataclass(frozen=True)
class CandidateVerdict:
    Q_tuple: tuple
    outcome: dict
    impact: object = None
    differences: tuple = ()
    data_diff: tuple = ()

    @property
    def v_zero_avoid(self):
        return self.Q_tuple[0]


def compare_impact(events, target):
    impact = compare_events(events, target.allowance, "")
    replaced = {e.table for e in events if e.kind == "E1"}
    exempt = target.type_heaps - replaced
    return replace(impact, excess_rows={t: r for t, r in impact.excess_rows.items() if t not in exempt},
                   exempt_rows={t: r for t, r in impact.excess_rows.items() if t in exempt})


def excess_events(impact):
    # Maximum matching in execution order gives one reproducible representative per excess.
    prior = {}
    for i, event in enumerate(impact.output):
        if event.kind == "E2":
            if event.rows & impact.excess_rows.get(event.table, frozenset()):
                yield event
        elif event.key in impact.excess:
            indices = prior.setdefault(event.key, [])
            if matching_size(impact.edges, indices + [i]) == len(indices):
                yield event
            else:
                indices.append(i)


def column_generation_changes(actual, expected):
    """Frozen PG16 snapshots project attidentity and attgenerated under these names."""
    for key, wanted in expected.identities.items():
        if key[0] != "column" or key not in actual.identities:
            continue
        found = actual.identities[key]
        for field in ("identity", "generated"):
            if field in wanted and field in found and wanted[field] != found[field]:
                yield key, field, found[field], wanted[field]


def evaluate_candidate(run, target, sql=None, *, catalog_data=True, physical=True):
    prefix = sum(after != "INERROR" for _, _, after in run.transitions)
    nonempty = bool(sql.strip()) if sql is not None else bool(run.statements or run.first_error)
    draft = int(run.exec_failure != "C1e" and nonempty)
    if run.exec_failure:
        return CandidateVerdict((0, 0, -inf, 0, -inf, 0, prefix, draft), classify(run.exec_failure))
    impact = compare_impact(run.events, target) if physical else None
    n = sum(impact.excess.values()) + sum(map(len, impact.excess_rows.values())) if physical else 0
    if not catalog_data:
        # Neutral semantic coordinates preserve all physical ordering and D allowances.
        return CandidateVerdict((int(n == 0), 1, -n, 1, 0, 0, prefix, draft), {}, impact)
    catalog = compare_catalog(run.post.catalog, target.d.post.catalog)
    requirements = {}
    data, diff, missing = compare_data(run.data, target.d.data, run.other_counts, target.d.other_counts,
                                       requirements=requirements)
    info = {"exec": True, "core": catalog["core"], "strict": catalog["strict"], "data": data}
    if physical:
        try:
            info = classify(None, catalog, data, impact, structure_incomparable=any(
                row[1] in {"key", "missing table"} for row in missing))
        except EvidenceError as err:
            if str(err) != INCOMPARABLE_EVIDENCE or not catalog["core"] or data != "incomparable":
                raise
            info["evidence_error"] = str(err)
    elif catalog["core"] and data == "incomparable":
        info["evidence_error"] = INCOMPARABLE_EVIDENCE
    sem = catalog["core"] and data == "equal"
    differences = semantics(run, target.d, info | {"data_differences": diff,
                                                   "data_requirements": requirements})["differences"]
    return CandidateVerdict((int(sem and not n), int(sem), -n, 1, -len(differences),
                             int(sem and catalog["strict"]), prefix, draft),
                            info, impact, tuple(differences), tuple(diff + missing))
