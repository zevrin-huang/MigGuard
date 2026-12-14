"""Rebuild frozen Django schemas and seed PostgreSQL-constrained fixtures."""

from dataclasses import dataclass

from candidates import digest, read_json
from ddl import frozen_statements
from trial import Workload


class FixtureError(ValueError):
    """A deterministic fixture construction failure, eligible for audit and replacement."""


@dataclass(frozen=True)
class ForeignKey:
    columns: tuple
    parent: tuple
    referenced: tuple


def ast_name(relation):
    return relation.schemaname or "public", relation.relname


def migration_inputs(sources, *, validate=True):
    """Identify affected tables and FK preconditions using the frozen parser."""
    targets = set()
    fk_by_table = {}
    protected_columns = {}
    from protocol import parse

    for source in sources:
        for statement in (frozen_statements(source) if validate else parse(source)):
            node = statement.node
            if type(node).__name__ not in ("AlterTableStmt", "IndexStmt", "UpdateStmt"):
                continue
            table = ast_name(node.relation)
            targets.add(table)
            columns = protected_columns.setdefault(table, set())
            if type(node).__name__ == "IndexStmt" and node.unique:
                columns.update(key.name for key in node.indexParams if key.name)
            for command in getattr(node, "cmds", ()) or ():
                if command.subtype.name == "AT_DropColumn":
                    columns.add(command.name)
                constraint = command.def_
                if getattr(constraint, "pktable", None):
                    parent = ast_name(constraint.pktable)
                    foreign = ForeignKey(tuple(x.sval for x in constraint.fk_attrs),
                                         parent, tuple(x.sval for x in constraint.pk_attrs or ()))
                    fk_by_table.setdefault(table, set()).add(foreign)
                    columns.update(foreign.columns)
                kind = getattr(constraint, "contype", None)
                if kind is not None and kind.name in ("CONSTR_UNIQUE", "CONSTR_PRIMARY", "CONSTR_EXCLUSION"):
                    columns.update(key.sval for key in constraint.keys or ())
    return targets, fk_by_table, protected_columns


def primary_key(cur, table):
    cur.execute("""
        SELECT ARRAY(
            SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(col, ord)
            JOIN pg_attribute a ON a.attrelid = r.oid AND a.attnum = k.col ORDER BY k.ord)
        FROM pg_index i JOIN pg_class r ON r.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        WHERE n.nspname = %s AND r.relname = %s AND i.indisprimary
    """, table)
    value = cur.fetchone()
    return tuple(value[0]) if value else ()


def catalog(cur, table):
    cur.execute("""
        SELECT a.attname, format_type(a.atttypid, a.atttypmod), t.typname, a.atttypmod,
               a.attnotnull, a.attidentity, a.attgenerated,
               pg_get_expr(d.adbin, d.adrelid),
               EXISTS (
                   SELECT FROM pg_index i WHERE i.indrelid = r.oid AND
                   (a.attnum = ANY(i.indkey) OR EXISTS (
                       SELECT FROM pg_depend dep
                       WHERE dep.classid = 'pg_class'::regclass AND dep.objid = i.indexrelid
                         AND dep.refobjid = r.oid AND dep.refobjsubid = a.attnum
                   ))
               ) AS indexed,
               EXISTS (
                   SELECT FROM pg_constraint c
                   WHERE (c.conrelid = r.oid AND a.attnum = ANY(c.conkey))
                      OR (c.confrelid = r.oid AND a.attnum = ANY(c.confkey))
               ) AS constrained
        FROM pg_attribute a JOIN pg_class r ON r.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_attrdef d ON d.adrelid = r.oid AND d.adnum = a.attnum
        WHERE n.nspname = %s AND r.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attnum
    """, table)
    fields = ("name", "type", "typname", "modifier", "notnull", "identity", "generated",
              "default", "indexed", "constrained")
    columns = [dict(zip(fields, row)) for row in cur]
    if not columns:
        raise FixtureError("target_columns_missing")
    return columns


def foreign_keys(cur, table):
    cur.execute("""
        SELECT ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(num, ord)
                     JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num
                     ORDER BY k.ord),
               pn.nspname, p.relname,
               ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(num, ord)
                     JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num
                     ORDER BY k.ord)
        FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        JOIN pg_class p ON p.oid = c.confrelid
        JOIN pg_namespace pn ON pn.oid = p.relnamespace
        WHERE n.nspname = %s AND r.relname = %s AND c.contype = 'f'
    """, table)
    return {ForeignKey(tuple(cols), (schema, parent), tuple(refs))
            for cols, schema, parent, refs in cur}


def fixture_order(target, parents):
    """Stable DFS with explicit cycle detection, parents first."""
    ordered = []
    active = set()

    def visit(table):
        if table in active:
            raise FixtureError("cyclic_foreign_keys")
        if table in ordered:
            return
        active.add(table)
        for parent in sorted(parents(table)):
            visit(parent)
        active.remove(table)
        ordered.append(table)

    visit(target)
    return ordered


def generated_value(column, pattern):
    """Choose deterministic typed values. PostgreSQL checks all actual constraints."""
    kind = column["typname"]
    fmt = column["type"]
    special = {
        "bool": "(j % 2 = 0)",
        "int2": "(j % 32767)",
        "int4": "j",
        "int8": "j",
        "numeric": "j",
        "float4": "j",
        "float8": "j",
        "date": "date '2000-01-01' + (j % 36525)::int",
        "timestamp": "timestamp '2000-01-01' + j * interval '1 second'",
        "timestamptz": "timestamptz '2000-01-01 UTC' + j * interval '1 second'",
        "time": "time '00:00:00' + j * interval '1 second'",
        "timetz": "timetz '00:00:00 UTC' + j * interval '1 second'",
        "interval": "j * interval '1 second'",
        "uuid": "md5(j::text)",
        "json": "json_build_object('seed', j)",
        "jsonb": "jsonb_build_object('seed', j)",
        "bytea": "decode(md5(j::text), 'hex')",
        "inet": "concat(chr(58), chr(58), to_hex(j))",
    }
    if column["generated"]:
        return None
    if pattern == "defaults" and column["default"] and not column["indexed"]:
        return None
    if pattern == "defaults" and not column["notnull"] and not column["indexed"]:
        return None
    if kind in ("text", "varchar", "bpchar", "citext", "name"):
        width = column["modifier"] - 4
        value = "j::text" if width < 1 else f"right(j::text, {width})"
    elif kind in special:
        value = special[kind]
    elif column["default"] or not column["notnull"]:
        return None
    else:
        raise FixtureError("unsupported_required_column_type")
    return f"CAST(({value}) AS {fmt})"


def seed_table(cur, table, rows, foreign, sizes, pattern):
    from psycopg2.sql import Identifier, SQL

    columns = catalog(cur, table)
    names, expressions, joins, bindings = [], [], [], {}
    for idx, fk in enumerate(sorted(foreign, key=lambda x: (x.columns, x.parent, x.referenced))):
        refs = fk.referenced or primary_key(cur, fk.parent)
        if len(refs) != len(fk.columns) or not refs:
            raise FixtureError("foreign_key_referenced_columns_unresolved")
        if set(bindings).intersection(fk.columns):
            raise FixtureError("overlapping_foreign_keys")
        alias = f"p{idx}"
        fields = SQL(", ").join(map(Identifier, refs))
        joins.append(SQL("""
            JOIN (SELECT {fields}, row_number() OVER (ORDER BY {fields}) AS p14_slot FROM {parent})
            AS {alias} ON {slot} = 1 + (j - 1) % {rows}
        """).format(fields=fields, parent=Identifier(*fk.parent), alias=Identifier(alias),
                    slot=Identifier(alias, "p14_slot"), rows=SQL(str(sizes[fk.parent]))))
        bindings.update({col: Identifier(alias, ref) for col, ref in zip(fk.columns, refs)})
    for col in columns:
        name = col["name"]
        expression = bindings.get(name)
        if expression is None:
            value = generated_value(col, pattern)
            if value is None:
                continue
            expression = SQL(value)
        names.append(Identifier(name))
        expressions.append(expression)
    if not names:
        raise FixtureError("no_insertable_columns")
    query = SQL("""
        INSERT INTO {table} ({cols}) OVERRIDING SYSTEM VALUE
        SELECT {expr} FROM generate_series(1, {rows}) AS series(j) {joins}
    """).format(table=Identifier(*table), cols=SQL(", ").join(names),
                expr=SQL(", ").join(expressions), rows=SQL(str(rows)),
                joins=SQL(" ").join(joins))
    cur.execute(query)
    if cur.rowcount != rows:
        raise FixtureError("fixture_insert_count_mismatch")


def build_real(cur, evidence_dir, pair, rows):
    from case_inputs import schema_ddl

    evidence = read_json(evidence_dir / (digest(pair.op_id.encode()) + ".json"))
    if evidence["operation_id"] != pair.op_id:
        raise ValueError("frozen evidence does not match operation ID")
    original = evidence["V6_inputs"]["original"]
    original_sql = "\n;\n".join((*original["immediate"], *original["deferred"]))
    if digest(original_sql.encode()) != evidence["handoff"]["d_sql_sha256"]:
        raise ValueError("archived original SQL digest mismatch")
    sources = (pair.c3.sql, pair.c4.sql)
    return build_from_sql(cur, schema_ddl(evidence["D"]["pre"]), original_sql,
                          evidence["scope"]["case_tables"], sources, rows)


def build_from_sql(cur, schema, original_sql, case_tables, sources, rows):
    """P1-4 fixture construction from the resolved SQL and case scope."""
    from psycopg2.sql import Identifier, SQL

    targets, future_fks, protected = migration_inputs(sources)
    native_targets, native_fks, _ = migration_inputs((original_sql,), validate=False)
    scope = {tuple(table) for table in case_tables}
    matching = targets & native_targets & scope
    if len(matching) != 1:
        raise FixtureError("ambiguous_target_table")
    target = next(iter(matching))
    for statement in schema:
        cur.execute(statement)

    def dependencies(table):
        real = foreign_keys(cur, table)
        additions = future_fks.get(table, set()) | native_fks.get(table, set())
        real_by_columns = {fk.columns: fk for fk in real}
        for fk in additions:
            if fk.columns in real_by_columns:
                existing = real_by_columns[fk.columns]
                if fk.parent != existing.parent or (fk.referenced and fk.referenced != existing.referenced):
                    raise FixtureError("mismatching_foreign_key_preconditions")
            else:
                real.add(fk)
        # Null is valid for nullable self-references on the parent fixtures.
        nullable = {col["name"] for col in catalog(cur, table) if not col["notnull"]}
        if any(fk.parent == table and not set(fk.columns) <= nullable for fk in real):
            raise FixtureError("nonnullable_self_reference")
        return {fk for fk in real if fk.parent != table}

    order = fixture_order(target, lambda name: {fk.parent for fk in dependencies(name)})
    sizes = {table: rows if table == target else 1024 for table in order}
    for table in order:
        cur.execute("BEGIN")
        errors = []
        for pattern in ("generated", "defaults"):
            cur.execute("SAVEPOINT p14_seed")
            try:
                seed_table(cur, table, sizes[table], dependencies(table), sizes, pattern)
            except Exception as exc:
                state = getattr(exc, "pgcode", None)
                if not isinstance(exc, FixtureError) and (not state or state[:2] not in ("22", "23")):
                    cur.execute("ROLLBACK")
                    raise
                errors.append(str(exc) if isinstance(exc, FixtureError) else state)
                cur.execute("ROLLBACK TO SAVEPOINT p14_seed")
            else:
                break
        else:
            cur.execute("ROLLBACK")
            raise FixtureError("fixture_values_rejected_" + "_".join(errors))
        cur.execute("COMMIT")
        cur.execute(SQL("VACUUM (ANALYZE) {}").format(Identifier(*table)))
    cur.execute("CHECKPOINT")
    pk = primary_key(cur, target)
    if not pk:
        raise FixtureError("primary_key_missing")
    candidate_columns = [
        col["name"] for col in catalog(cur, target)
        if not (col["indexed"] or col["constrained"] or col["generated"] or col["identity"])
        and col["name"] not in protected.get(target, ())
    ]
    if not candidate_columns:
        raise FixtureError("safe_write_column_missing")
    nonkey = Identifier(candidate_columns[0])
    name = Identifier(*target)
    fields = SQL(", ").join(map(Identifier, pk))
    predicate = SQL(" AND ").join(SQL("{} = %s").format(Identifier(k)) for k in pk)
    cur.execute(SQL("SELECT {fields} FROM {name} ORDER BY {fields}").format(fields=fields, name=name))
    keys = tuple(cur)
    if len(keys) != rows:
        raise FixtureError("target_count_mismatch")
    read = SQL("SELECT * FROM {} WHERE {}").format(name, predicate)
    write = SQL("UPDATE {} SET {} = {} WHERE {}").format(name, nonkey, nonkey, predicate)
    return Workload(target, keys, read, write, "update_nonkey_self_assignment", candidate_columns[0])
