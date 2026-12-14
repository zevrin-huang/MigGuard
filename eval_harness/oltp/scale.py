"""Measure binary MigObs event sets for archived SQL at three row scales."""

import argparse
from collections import Counter
from random import Random
from uuid import uuid4

from common import ALEMBIC, HERE, LAYERS, SEED, admin, check_environment, dump, error_code, evidence, fixture, instance, settings
from candidates import digest, read_json
from case_inputs import schema_ddl
from catalog import snapshot
from observations import normalized_events, read_log
from sandbox_fast import LogTail
from selection import at_pass, census, turn
from fixtures import migration_inputs, primary_key
from protocol import authorise, parse


def tracked_seeds(conn, before, table, count):
    from psycopg import sql

    keys = primary_key(conn.cursor(), table)
    if not keys or not count:
        return {}, {}, ""
    types = sql.SQL(", ").join(sql.SQL("{}::text").format(sql.Identifier(k)) for k in keys)
    rows = conn.execute(sql.SQL("SELECT ctid::text, {} FROM {} ORDER BY ctid LIMIT 8")
                        .format(types, sql.Identifier(*table))).fetchall()
    oid = next(oid for oid, name in before.tables.items() if tuple(name) == table)
    attrs = {definition[0]: num for num, definition in before.columns[oid].items()}
    tids, encoded = {}, {}
    for idx, (ctid, *values) in enumerate(rows, 1):
        label = f"{'.'.join(table)}:{idx}"
        tids[tuple(map(int, ctid[1:-1].split(",")))] = label
        encoded[":".join(value.encode().hex() or "-" for value in values)] = label
    return {oid: tids}, {".".join(table): encoded}, f"{oid}:" + ".".join(str(attrs[k]) for k in keys)


def replay(cluster, db, table, count, source):
    from psycopg import Error, sql
    from psycopg.pq import TransactionStatus

    statements = parse(source)
    for statement in statements:
        authorise(statement)
    with cluster.connect(db, cluster.admin) as conn:
        before = snapshot(conn)
        tids, keys, binding = tracked_seeds(conn, before, table, count)
        actual = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(*table))).fetchone()[0]
    if actual != count:
        raise ValueError("incorrect fixture row count")
    log = LogTail(cluster.log)
    tag = "f2-replay-" + uuid4().hex[:20]
    transitions, first_error = [], None
    with cluster.connect(db, cluster.admin, tag=tag, seed_binding=binding) as conn:
        pid = conn.info.backend_pid
        for statement in statements:
            prior = conn.info.transaction_status.name
            try:
                conn.execute(statement.sql)
            except Error as err:
                first_error = {"source": "postgres", "sqlstate": err.sqlstate,
                               "statement_number": statement.number}
            transitions.append((statement.number, prior, conn.info.transaction_status.name))
            if first_error:
                break
        cleanup = conn.info.transaction_status != TransactionStatus.IDLE
        if cleanup:
            conn.execute("ROLLBACK")
    with cluster.connect(db, cluster.admin) as conn:
        after = snapshot(conn)
    records = read_log(log, tag, pid)
    _, events = normalized_events(records, before, statements, tids, keys, after,
                                  transitions=transitions, first_error=first_error, cleanup=cleanup)
    return {"events": sorted({event.kind for event in events}), "native_records": len(records),
            "record_kinds": dict(Counter(record.kind for record in records)), "tracked_keys": len(next(iter(tids.values()), {})),
            "error": first_error or ("unfinished_transaction" if cleanup else None)}


def django_inputs(op, turns):
    record, d, reference = evidence(op)
    targets, _, _ = migration_inputs((d,), validate=False)
    scope = {tuple(t) for t in record["scope"]["targets"] if isinstance(t, (list, tuple))}
    candidates = targets & scope if scope else targets
    if len(candidates) != 1:
        from fixtures import FixtureError
        raise FixtureError("ambiguous_native_target")
    return (schema_ddl(record["D"]["pre"]), next(iter(candidates)),
            [("D", d, {}), ("R*", reference, {}), *turns])


def alembic_fixture(cur, schema, table, rows, sources):
    from fixtures import FixtureError, catalog, foreign_keys, generated_value
    from psycopg2.sql import SQL, Identifier
    from pglast import ast

    for command in schema:
        cur.execute(command)
    relation = Identifier(*table)
    cur.execute(SQL("SELECT count(*) FROM {}").format(relation))
    initial = cur.fetchone()[0]
    if not rows:
        cur.execute(SQL("TRUNCATE {} CASCADE").format(relation))
        return
    if rows == initial:
        return
    if initial == 0 or initial > rows:
        raise FixtureError("unexpected_sealed_fixture_row_count")
    foreign = {name for key in foreign_keys(cur, table) for name in key.columns}
    cur.execute("""SELECT ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(att, position)
                                  JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.att
                                  WHERE k.position <= i.indnkeyatts ORDER BY k.position)
                   FROM pg_index i WHERE i.indrelid=%s::regclass AND i.indisunique""",
                (relation.as_string(cur),))
    unique_indexes = [row[0] for row in cur]
    for source in sources:
        for statement in parse(source):
            node = statement.node
            if isinstance(node, ast.IndexStmt) and node.unique:
                unique_indexes.append([key.name for key in node.indexParams if key.name])
            if isinstance(node, ast.AlterTableStmt):
                unique_indexes.extend([key.sval for key in command.def_.keys or ()]
                                      for command in node.cmds if isinstance(command.def_, ast.Constraint)
                                      and command.def_.contype.name == "CONSTR_UNIQUE")
    columns = catalog(cur, table)
    by_name = {row["name"]: row for row in columns}
    rotate = set()
    for index in sorted(unique_indexes, key=len):
        if rotate.intersection(index):
            continue
        choice = next((by_name[name] for name in index if name in by_name and name not in foreign
                       and by_name[name]["typname"] in {"int4", "int8", "text", "varchar", "uuid", "bpchar"}), None)
        if choice:
            rotate.add(choice["name"])
    names, values = [], []
    for col in columns:
        if col["generated"]:
            continue
        name = col["name"]
        names.append(Identifier(name))
        if name in rotate:
            values.append(SQL(generated_value(col, "generated")))
        else:
            values.append(Identifier("profile", name))
    cur.execute(SQL("""INSERT INTO {table} ({fields}) OVERRIDING SYSTEM VALUE
                       SELECT {vals} FROM generate_series(%s, %s) j
                       CROSS JOIN (SELECT * FROM {table} ORDER BY ctid LIMIT 1) AS profile""").format(
                           table=relation, fields=SQL(", ").join(names), vals=SQL(", ").join(values)),
                (initial + 1, rows))


def scale_collection(output, scales, layers, *, limit=None, supplemental=False, layer_only=False):
    from alembic_cases import load_corpus, target_script
    from pglast import split

    result = {"scales": scales, "results": [], "seed": SEED, "settings": None}
    references = read_json(ALEMBIC / "repair-kit/alembic_rstar.json")
    alembic = load_corpus(ALEMBIC / "corpus")
    _, _, django, swaps, _, _ = census()
    rng = Random(SEED)
    accepted = Counter()
    seen = set()
    if layer_only:
        previous = read_json(HERE / "scale.json")
        for row in previous["results"]:
            if row["framework"] != "Django" or row["layer"] not in layers:
                continue
            if row.get("by_rows") and all(not v.get("error") for v in row["by_rows"].values()):
                accepted[row["layer"]] += 1
                if row.get("arm") not in ("AT_PASS_t0", "AT_PASS_t1"):
                    seen.add(row["op"])

    def one_case(sql_cluster, observer, framework, op, layer, load):
        try:
            schema, table, scripts = load()
        except Exception as err:
            result["results"].append(dict(framework=framework, op=op, layer=layer, setup_error=error_code(err)))
            dump(output, result)
            return 0
        entries = [dict(framework=framework, op=op, layer=layer, arm=arm, table=table,
                        sql_sha256=digest(source.encode()), source=meta, by_rows={})
                   for arm, source, meta in scripts]
        for count in scales:
            number = str(count)
            with sql_cluster.database("scale_base") as base:
                try:
                    with admin(sql_cluster, base) as conn, conn.cursor() as cur:
                        cur.execute("SET statement_timeout = '240s'")
                        if framework == "Alembic":
                            alembic_fixture(cur, schema, table, count, [script for _, script, _ in scripts])
                        else:
                            fixture(cur, schema, table, [script for _, script, _ in scripts], count,
                                    nullable_fk_fallback=supplemental or layer_only)
                except Exception as err:
                    for entry in entries:
                        entry["by_rows"][number] = {"error": error_code(err), "stage": "fixture"}
                    continue
                cache = {}
                for entry, (_, source, _) in zip(entries, scripts):
                    if entry["sql_sha256"] not in cache:
                        try:
                            with sql_cluster.database("scale_run", base) as db:
                                cache[entry["sql_sha256"]] = replay(observer, db, table, count, source)
                        except Exception as err:
                            cache[entry["sql_sha256"]] = {"error": error_code(err), "stage": "observer"}
                    entry["by_rows"][number] = cache[entry["sql_sha256"]]
        result["results"].extend(entries)
        dump(output, result)
        return sum(all(not row.get("error") for row in entry["by_rows"].values()) for entry in entries)

    with instance(observed=True, durable=False) as (sql_cluster, observer):
        result["settings"] = settings(sql_cluster)
        if supplemental:
            previous = read_json(HERE / "scale.json")
            eligible = {row["op"] for row in previous["results"] if row["framework"] == "Alembic"
                        and (row.get("setup_error") or any(v.get("error") for v in row.get("by_rows", {}).values()))}
        elif layer_only:
            eligible = set()
        else:
            eligible = set(alembic)
        for i, (op, case) in enumerate(alembic.items()):
            if limit is not None and i >= limit:
                break
            if op not in eligible:
                continue
            ref = references[op]
            table = tuple(case.table.split("."))
            if len(table) == 1:
                table = ("public", *table)
            one_case(sql_cluster, observer, "Alembic", op, case.layer, lambda: (
                split(case.pre_sql, with_parser=False), table, [("D", case.d_sql, {}),
                ("R*", case.d_sql if ref == case.native_sql else ref, {})]))
        if supplemental:
            from phase2 import from_prior
            from common import REF

            old = read_json(REF / "p1_4_oltp_replay.json")["accepted_pairs"]
            false_positive = from_prior(next(row for row in old if row["stratum"] == "tn"))
            fast_default = from_prior(next(row for row in old if row["stratum"] == "cd" and "0250" not in row["op_id"]))
            for pair in (*swaps.values(), false_positive, fast_default):
                picks = [("targeted_migguard_repair", pair.c4.sql, pair.c4.public())]
                if pair.c3.sql != pair.c4.sql:
                    picks.append(("targeted_comparison", pair.c3.sql, pair.c3.public()))
                one_case(sql_cluster, observer, "Django", pair.op_id, pair.stratum,
                         lambda: django_inputs(pair.op_id, picks))
            dump(output, result)
            return result
        if not layer_only:
            special = at_pass()
            one_case(sql_cluster, observer, "Django", special.op_id, "snn", lambda: django_inputs(
                special.op_id, [("AT_PASS_t0", special.c3.sql, special.c3.public()),
                                ("AT_PASS_t1", special.c4.sql, special.c4.public())]))
        for layer in layers:
            ops = sorted(django[layer])
            rng.shuffle(ops)
            for op in ops:
                if accepted[layer] >= (1 if limit else 12):
                    break
                if op in seen:
                    continue
                choices = django[layer][op]
                preferred = [entry for entry in choices if entry[3]["class"] == "C4"] or choices
                family, scores, cases, final = rng.choice(preferred)
                def load():
                    candidate = turn(scores, cases, op, "migguard_repair", final)
                    return django_inputs(op, [("migguard_repair", candidate.sql, candidate.public() | {"family": family})])
                accepted[layer] += one_case(sql_cluster, observer, "Django", op, layer, load)
        dump(output, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--supplement", action="store_true")
    parser.add_argument("--layer", choices=LAYERS)
    args = parser.parse_args()
    check_environment()
    filename = (f"scale-{args.layer}.json" if args.layer else
                "scale-supplement.json" if args.supplement else "scale-smoke.json" if args.smoke else "scale.json")
    scale_collection(HERE / filename,
                     (0, 8, 20_000 if args.smoke else 1_000_000),
                     (args.layer,) if args.layer else ("snn", "tr") if args.smoke else LAYERS,
                     limit=2 if args.smoke else None, supplemental=args.supplement, layer_only=bool(args.layer))
