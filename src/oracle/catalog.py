"""Post-replay logical catalogs, bound CHECK recognition and seed comparisons."""

from collections import defaultdict
from dataclasses import dataclass, field
import re

from prompts import qualified
from score import CatalogObject, ColumnData, EvidenceError, SeedData


USER_SCHEMA = "n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'"


def stable(value):
    if isinstance(value, dict):
        return tuple((str(key), stable(item)) for key, item in sorted(value.items())
                     if key not in {"location", "stmt_location", "stmt_len"})
    if isinstance(value, (tuple, list)):
        return tuple(map(stable, value))
    return value


def pg_ast(sql, *, drop_fields=()):
    from pglast import parse_sql
    parts = parse_sql(sql)
    if len(parts) != 1:
        raise EvidenceError("catalog deparse did not produce one statement")
    tree = parts[0].stmt()
    for field in drop_fields:
        tree.pop(field, None)
    return stable(tree)


def expression(value):
    if value is None:
        return None
    return pg_ast("SELECT " + value)


def index_definition(sql):
    return pg_ast(sql, drop_fields=("idxname", "concurrent", "if_not_exists"))


def constraint_expr(sql):
    from pglast import parse_sql
    nodes = parse_sql("ALTER TABLE f2_catalog_target ADD " + sql)
    if len(nodes) != 1 or len(nodes[0].stmt.cmds) != 1:
        raise EvidenceError("constraint deparse did not produce one clause")
    node = nodes[0].stmt.cmds[0].def_
    if node is None:
        raise EvidenceError("constraint clause is missing")
    raw = node()
    for field in ("conname", "skip_validation", "initially_valid"):
        raw.pop(field, None)
    return stable(raw)


def redundant_not_null(binary_expr, validated, nonnull_attnums):
    if not validated or not binary_expr:
        return False
    detail = re.fullmatch(
        r"\{NULLTEST\s+:arg\s+\{VAR\s+([^{}]+)\}\s+"
        r":nulltesttype\s+1\s+:argisrow\s+false\s+:location\s+-?\d+\}",
        binary_expr.strip(),
    )
    if not detail:
        return False
    attrs = dict(re.findall(r":(\w+)\s+([^:\s}]+)", detail[1]))
    return (
        attrs.get("varno") == "1" and attrs.get("varlevelsup") == "0"
        and int(attrs.get("varattno", "0")) in nonnull_attnums
    )


@dataclass(frozen=True)
class Snapshot:
    catalog: tuple[CatalogObject, ...]
    tables: dict
    columns: dict
    sequence_states: dict
    relation_locators: dict
    # Identity side table for the F-stage intent list (§2.6–§2.7): OIDs, attnums,
    # format_type text, raw default and definition text. Scoring never reads it.
    identities: dict = field(default_factory=dict)


def fetch(conn, sql, params=None):
    return conn.execute(sql, params).fetchall()


def snapshot(conn):
    rels = fetch(conn, f"""
        SELECT c.oid, n.nspname, c.relname, c.relkind, c.relpersistence,
               pg_catalog.pg_get_userbyid(c.relowner), c.relacl::text, c.reloptions,
               c.relrowsecurity, c.relforcerowsecurity, c.relreplident, c.relam,
               c.relfilenode, c.reltablespace,
               CASE WHEN c.relkind IN ('v','m') THEN pg_catalog.pg_get_viewdef(c.oid, false) END,
               CASE WHEN c.relkind IN ('i','I') THEN pg_catalog.pg_get_indexdef(c.oid, 0, false) END
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE {USER_SCHEMA} ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C", c.oid
    """)
    names = {row[0]: (row[1], row[2]) for row in rels}
    tables = {row[0]: names[row[0]] for row in rels if row[3] == "r"}
    columns = defaultdict(dict)
    objects = []
    identities = {}
    not_null = defaultdict(set)
    for oid, num, name, tn, typ, tm, cn, coll, nn, default, identity, gen, acl, formatted in fetch(conn, f"""
        SELECT a.attrelid, a.attnum, a.attname, nt.nspname, t.typname, a.atttypmod,
               nc.nspname, co.collname, a.attnotnull,
               pg_catalog.pg_get_expr(d.adbin, d.adrelid, false),
               a.attidentity, a.attgenerated, a.attacl::text,
               pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
        JOIN pg_catalog.pg_namespace nt ON nt.oid=t.typnamespace
        LEFT JOIN pg_catalog.pg_collation co ON co.oid=a.attcollation
        LEFT JOIN pg_catalog.pg_namespace nc ON nc.oid=co.collnamespace
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
        WHERE {USER_SCHEMA} AND a.attnum>0 AND NOT a.attisdropped AND c.relkind IN ('r','v','m','c')
        ORDER BY a.attrelid,a.attnum
    """):
        column_type = (tn, typ, tm)
        columns[oid][num] = name, column_type
        if nn:
            not_null[oid].add(num)
        objects.append(CatalogObject("column", (*names[oid], name),
                                     (column_type, (cn, coll), nn, expression(default), identity, gen, acl), name))
        identities[("column", *names[oid], name)] = {
            "table_oid": oid, "attnum": num, "type": formatted, "default": default,
            "collation": None if coll in (None, "default") else (cn, coll), "not_null": nn,
            "identity": identity, "generated": gen,
        }
    idx_owners = {}
    for (oid, table, raw_name, kind, cols, referenced, refcols, definition, bound_expr,
         validated, deferrable, deferred, update, delete, match, index, local,
         inhcount, noinherit) in fetch(conn, f"""
        SELECT co.oid, co.conrelid, co.conname, co.contype, co.conkey, co.confrelid, co.confkey,
               pg_catalog.pg_get_constraintdef(co.oid, false), co.conbin::text, co.convalidated,
               co.condeferrable, co.condeferred, co.confupdtype, co.confdeltype, co.confmatchtype,
               co.conindid, co.conislocal,co.coninhcount,co.connoinherit
        FROM pg_catalog.pg_constraint co
        JOIN pg_catalog.pg_class c ON c.oid=co.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE {USER_SCHEMA}
    """):
        identity = names[table], kind
        label_cols = tuple(columns[table].get(c, (None,))[0] for c in (cols or ()))
        label_ref = tuple(columns[referenced].get(c, (None,))[0] for c in (refcols or ()))
        rule = (constraint_expr(definition), label_cols, names.get(referenced), label_ref,
                deferrable, deferred, update, delete, match, local, inhcount, noinherit)
        if kind in ("p", "u", "x"):
            idx_owners[index] = identity, rule
        objects.append(CatalogObject("constraint", identity, rule, raw_name,
                                     validates=validated if kind in ("f", "c") else None,
                                     redundant_check=kind == "c" and
                                     redundant_not_null(bound_expr, validated, not_null[table])))
        identities[("constraint", *names[table], raw_name)] = {
            "oid": oid, "table_oid": table, "contype": kind, "attnums": list(cols or ()),
            "ref_oid": referenced or None, "ref_attnums": list(refcols or ()), "text": definition,
            "bound": bound_expr, "validated": validated, "deferrable": deferrable, "deferred": deferred,
            "update": update, "delete": delete, "match": match, "index_oid": index or None,
        }

    indexes = {}
    index_meta = {}
    for (oid, table, valid, ready, live, unique, primary, exclusion, nulls_not_distinct, repl,
         keys, options, predicate, has_expressions, key_count, method) in fetch(conn, f"""
        SELECT i.indexrelid,i.indrelid,i.indisvalid,i.indisready,i.indislive,i.indisunique,
               i.indisprimary,i.indisexclusion,i.indnullsnotdistinct,i.indisreplident,
               i.indkey::smallint[], i.indoption::smallint[],
               pg_catalog.pg_get_expr(i.indpred, i.indrelid, false), i.indexprs IS NOT NULL,
               i.indnkeyatts, am.amname
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid
        JOIN pg_catalog.pg_am am ON am.oid=c.relam
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE {USER_SCHEMA}
    """):
        indexes[oid] = (table, valid, ready, live, unique, primary, exclusion,
                        nulls_not_distinct, repl)
        index_meta[oid] = {"table_oid": table, "attnums": list(keys), "options": list(options),
                           "predicate": predicate, "expressions": has_expressions,
                           "key_count": key_count, "method": method, "unique": unique,
                           "primary": primary, "opclasses": []}
    for oid, position, opclass, default_class in fetch(conn, f"""
        SELECT i.indexrelid, k.ord, opc.opcname, opc.opcdefault
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL unnest(i.indclass::oid[]) WITH ORDINALITY AS k(opc_oid, ord)
        JOIN pg_catalog.pg_opclass opc ON opc.oid=k.opc_oid
        WHERE {USER_SCHEMA} ORDER BY i.indexrelid, k.ord
    """):
        index_meta[oid]["opclasses"].append([position, opclass, default_class])
    locators = {}
    states = {}
    for oid, schema, name, kind, persistence, owner, acl, options, rls, force, replica, am, file, space, view, idx in rels:
        locators[oid] = (space, file)
        if kind in ("i", "I"):
            table, *properties = indexes[oid]
            objects.append(CatalogObject(
                "index", names[table], (index_definition(idx), tuple(properties), idx_owners.get(oid),
                                        owner, acl, stable(options), space), name,
            ))
            identities[("index", *names[table], name)] = index_meta[oid] | {
                "oid": oid, "text": idx, "constraint_owned": oid in idx_owners}
        elif kind == "S":
            seq = fetch(conn, """
                SELECT pg_catalog.format_type(seqtypid,NULL), seqstart, seqincrement,
                       seqmax,seqmin,seqcache,seqcycle
                FROM pg_catalog.pg_sequence WHERE seqrelid=%s
            """, (oid,))
            if len(seq) != 1:
                raise EvidenceError("sequence configuration absent")
            bindings = fetch(conn, """
                SELECT refobjid,refobjsubid,deptype FROM pg_catalog.pg_depend
                WHERE classid='pg_catalog.pg_class'::pg_catalog.regclass AND objid=%s
                 AND refclassid='pg_catalog.pg_class'::pg_catalog.regclass AND deptype IN ('i','a')
            """, (oid,))
            owned = tuple(sorted((names[rel], columns[rel][attnum][0], dependency)
                                 for rel, attnum, dependency in bindings))
            states[oid] = conn.execute(f"SELECT last_value, is_called FROM {qualified((schema, name))}").fetchone()
            objects.append(CatalogObject(
                "sequence", (schema, name), (seq[0], owned, states[oid], owner, acl), name,
            ))
            identities[("sequence", schema, name)] = {"oid": oid, "type": seq[0][0],
                                                      "owned": [list(item) for item in owned]}
        else:
            if kind not in {"r", "v", "m", "c", "p"}:
                raise EvidenceError(f"unsupported durable relation kind {kind}")
            objects.append(CatalogObject(
                "relation", (schema, name), (kind, persistence, owner, acl, stable(options),
                                              rls, force, replica, am, space, pg_ast(view) if view else None),
                name, tuple(value[0] for value in columns[oid].values()),
            ))
            identities[("relation", schema, name)] = {"oid": oid, "kind": kind}

    for oid, name, enabled, definition, rel, function, schema, signature in fetch(conn, f"""
        SELECT tg.oid,tg.tgname,tg.tgenabled,pg_catalog.pg_get_triggerdef(tg.oid,false),
               tg.tgrelid,p.proname,np.nspname,pg_catalog.pg_get_function_identity_arguments(p.oid)
        FROM pg_catalog.pg_trigger tg JOIN pg_catalog.pg_class c ON c.oid=tg.tgrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_proc p ON p.oid=tg.tgfoid
        JOIN pg_catalog.pg_namespace np ON np.oid=p.pronamespace
        WHERE {USER_SCHEMA} AND NOT tg.tgisinternal
    """):
        objects.append(CatalogObject("trigger", names[rel],
                                     (pg_ast(definition, drop_fields=("trigname",)),
                                      enabled, schema, function, signature), name))
    for name, command, permissive, role_list, using, check, rel in fetch(conn, f"""
        SELECT pol.polname,pol.polcmd,pol.polpermissive,
               ARRAY(SELECT CASE WHEN r=0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(r) END
                     FROM unnest(pol.polroles) r ORDER BY r),
               pg_catalog.pg_get_expr(pol.polqual,pol.polrelid,false),
               pg_catalog.pg_get_expr(pol.polwithcheck,pol.polrelid,false),pol.polrelid
        FROM pg_catalog.pg_policy pol JOIN pg_catalog.pg_class c ON c.oid=pol.polrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE {USER_SCHEMA}
    """):
        objects.append(CatalogObject("policy", names[rel],
                                     (command, permissive, tuple(sorted(role_list)),
                                      expression(using), expression(check)), name))
    for schema, name, signature, kind, owner, acl, definition in fetch(conn, f"""
        SELECT n.nspname,p.proname,pg_catalog.pg_get_function_identity_arguments(p.oid),
               p.prokind,pg_catalog.pg_get_userbyid(p.proowner),p.proacl::text,
               CASE WHEN p.prokind <> 'a' THEN pg_catalog.pg_get_functiondef(p.oid) END
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE {USER_SCHEMA}
    """):
        objects.append(CatalogObject("routine", (schema, name, signature, kind),
                                     (definition, owner, acl), name))
    for schema, name, kind, owner, acl, base, typmod, nn, default, labels, checks in fetch(conn, f"""
        SELECT n.nspname,t.typname,t.typtype,pg_catalog.pg_get_userbyid(t.typowner),t.typacl::text,
               pg_catalog.format_type(t.typbasetype,t.typtypmod),t.typtypmod,t.typnotnull,t.typdefault,
               ARRAY(SELECT e.enumlabel::text FROM pg_catalog.pg_enum e WHERE e.enumtypid=t.oid
                     ORDER BY e.enumsortorder),
               ARRAY(SELECT c.conname||'='||pg_catalog.pg_get_constraintdef(c.oid,false)
                     FROM pg_catalog.pg_constraint c WHERE c.contypid=t.oid ORDER BY c.conname)
        FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n ON n.oid=t.typnamespace
        WHERE {USER_SCHEMA} AND t.typrelid=0 AND t.typelem=0
    """):
        objects.append(CatalogObject("type", (schema, name, kind),
                                     (owner, acl, base, typmod, nn, default,
                                      tuple(labels), tuple(checks)), name))
    return Snapshot(tuple(objects), tables, dict(columns), states, locators, identities)


def table_rows(conn, structure, stable_keys):
    data, other = {}, {}
    for oid, table in structure.tables.items():
        qtable = qualified(table)
        if table not in stable_keys:
            other[table] = conn.execute(f"SELECT COUNT(*) FROM {qtable}").fetchone()[0]
            continue
        named = list(structure.columns[oid].values())
        if not named:
            continue
        outputs = ", ".join(f"{qualified((name,))}::pg_catalog.text" for name, _ in named)
        rows = fetch(conn, f"SELECT {outputs} FROM {qtable}")
        data[table] = SeedData(
            {name: ColumnData(typ, tuple(row[i].encode("utf-8") if row[i] is not None else None
                                        for row in rows))
             for i, (name, typ) in enumerate(named)},
            tuple(stable_keys[table]),
        )
    return data, other
