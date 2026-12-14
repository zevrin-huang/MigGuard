import sys; sys.dont_write_bytecode = True

import json
from ast import literal_eval

from guard import IDS, RuntimeCase, digest, evidence_path, require_registered
from prompts import digest as prompt_digest, qualified


def restore_node(value):
    """Invert catalog.stable for the frozen PG16 parser's node and enum records."""
    if not isinstance(value, list):
        return value
    if value and all(isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) for p in value):
        return {k: restore_node(v) for k, v in value}
    return [restore_node(v) for v in value]


def schema_ddl(pre):
    """Restore the Day-1 schema-only snapshot. No mixed historical trace is opened."""
    ids = {literal_eval(k): v for k, v in pre["identities"].items()}
    objects = pre["catalog"]
    sequences = {}
    defaults, constraints, foreign, indexes, states, tables = [], [], [], [], [], []
    # PG's trusted contrib installers recreate the system-owned routines, types,
    # operators and opclasses. Discover them from their native library bindings.
    libs = {lib for obj in objects if obj["family"] == "routine" for lib in ("btree_gin", "pg_trgm")
            if "'$libdir/" + lib + "'" in obj["definition"][0]}
    result = ["CREATE EXTENSION " + ext for ext in sorted(libs)]
    for obj in objects:
        if obj["family"] != "sequence":
            continue
        name = qualified(obj["identity"])
        definition, owned, state, _, _ = obj["definition"]
        typ, start, inc, hi, lo, cache, cycle = definition
        options = f"START {start} INCREMENT {inc} MINVALUE {lo} MAXVALUE {hi} CACHE {cache}"
        if cycle:
            options += " CYCLE"
        if owned and owned[0][2] == "i":
            table, col, _ = owned[0]
            sequences[(*table, col)] = f"SEQUENCE NAME {name} {options}"
        else:
            result.append(f"CREATE SEQUENCE {name} AS {typ} {options}")
            if owned:
                table, col, _ = owned[0]
                defaults.append(f"ALTER SEQUENCE {name} OWNED BY {qualified((*table, col))}")
        if state != [start, False]:
            states.append(f"SELECT pg_catalog.setval('{name.replace(chr(39), chr(39)*2)}', "
                          f"{int(state[0])}, {bool(state[1])})")
    for (kind, *parts), meta in ids.items():
        if kind == "relation" and meta["kind"] == "r":
            table = qualified(parts)
            cols = []
            for num, (col, _) in sorted(pre["columns"][str(meta["oid"])].items(), key=lambda x: int(x[0])):
                while len(cols) + 1 < int(num):
                    hole = qualified((f"f2_dropped_{len(cols)+1}",))
                    cols.append(hole + " integer")
                    defaults.append(f"ALTER TABLE {table} DROP COLUMN {hole}")
                data = ids["column", *parts, col]
                clause = qualified((col,)) + " " + data["type"]
                if data["collation"]:
                    clause += " COLLATE " + qualified(data["collation"])
                if data["identity"]:
                    mode = "ALWAYS" if data["identity"] == "a" else "BY DEFAULT"
                    clause += f" GENERATED {mode} AS IDENTITY ({sequences[(*parts, col)]})"
                elif data["generated"]:
                    clause += f' GENERATED ALWAYS AS ({data["default"]}) STORED'
                elif data["default"] is not None:
                    clause += " DEFAULT " + data["default"]
                if data["not_null"]:
                    clause += " NOT NULL"
                cols.append(clause)
            tables.append(f"CREATE TABLE {table} ({', '.join(cols)})")
        elif kind == "constraint":
            command = f"ALTER TABLE {qualified(parts[:-1])} ADD CONSTRAINT {qualified(parts[-1:])} {meta['text']}"
            (foreign if meta["contype"] == "f" else constraints).append(command)
        elif kind == "index" and not meta["constraint_owned"]:
            indexes.append(meta["text"])
    from pglast import ast
    from pglast.stream import RawStream
    routines, triggers = [], []
    for obj in objects:
        if obj["family"] == "routine" and obj["definition"][1] == "f2_worker":
            routines.append(obj["definition"][0])
        if obj["family"] == "trigger":
            tree = restore_node(obj["definition"][0])
            tree["trigname"] = obj["name"]
            triggers.append(RawStream()(ast.CreateTrigStmt(tree)))
            enabled = obj["definition"][1]
            if enabled != "O":
                mode = {"A": "ENABLE ALWAYS", "D": "DISABLE", "R": "ENABLE REPLICA"}[enabled]
                triggers.append(f"ALTER TABLE {qualified(obj['identity'])} {mode} TRIGGER {qualified((obj['name'],))}")
    return tuple(result + tables + defaults + constraints + indexes + foreign + routines + triggers + states)


def load_case(op_id, prompt, *, include_default=False):
    require_registered(op_id)
    # Projection boundary. Only this input module opens the per-operation archive.
    data = json.loads(evidence_path(op_id).read_bytes())
    archived_prompt = data["prompts"]["P"][1]
    if prompt is None and op_id not in IDS:
        if prompt_digest(archived_prompt) != data["V5_rendered"]["P"][1]:
            raise ValueError("registered zero_dt_prompt prompt digest mismatch")
        prompt = archived_prompt
    if data["operation_id"] != op_id or archived_prompt != prompt:
        raise ValueError("evidence identity/prompt mismatch")
    default = None
    if include_default:
        default = data["prompts"]["P"][0]
        if prompt_digest(default) != data["V5_rendered"]["P"][0]:
            raise ValueError("registered default prompt digest mismatch")
    orm = data["V6_inputs"]["original"]
    sql = "\n;\n".join((*orm["immediate"], *orm["deferred"]))
    if digest(sql.encode()) != data["handoff"]["d_sql_sha256"]:
        raise ValueError("ORM SQL digest mismatch")
    keys = tuple(sorted((literal_eval(k), tuple(v)) for k, v in data["pre"]["stable_keys"].items()))
    tables = tuple(sorted(tuple(t) for t in data["scope"]["case_tables"]))
    try:
        pre_sql = schema_ddl(data["D"]["pre"])
    except Exception as err:
        err.case_stage = "schema_ddl"
        raise
    return RuntimeCase(op_id, op_id.split(":")[0], pre_sql, sql, prompt,
                       data["pre"]["variant"], keys, tables, data["pre"]["first"], default)
