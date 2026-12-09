"""Deterministic synthetic seeds for V1, with explicit stable-key eligibility."""

from collections import defaultdict, deque
from datetime import date, datetime, time, timezone, timedelta
from hashlib import sha256
from itertools import product
from uuid import UUID

from catalog import fetch
from prompts import qualified
from score import EvidenceError


class SeedRejection(RuntimeError):
    """An evidenced contradiction or ineligible seed domain under V1."""

    def __init__(self, message, code="V1_SEED_BINDING_OR_CONSTRAINT", *, sqlstate=None, variants=()):
        super().__init__(message)
        self.code = code
        self.sqlstate = sqlstate
        self.variants = variants

    def finding(self):
        return {"code": self.code, "detail": str(self), "sqlstate": self.sqlstate,
                "variants": list(self.variants)}
from seed_constraints import predicate_columns, predicate_result


def leaf_value(type_name, i, seed, column, typmod):
    scoped = sha256(seed + i.to_bytes(2, "big") + column.encode("utf-8")).digest()
    if type_name in {"int2", "int4", "int8", "oid"}:
        return i + 1
    if type_name in {"float4", "float8", "numeric"}:
        return i + 1
    if type_name == "bool":
        return bool(i % 2)
    if type_name in {"text", "varchar", "bpchar", "name"}:
        value = format(i + 1, "x") + scoped.hex()
        limit = typmod - 4 if typmod >= 5 and type_name in {"varchar", "bpchar"} else 20
        return value[:limit]
    if type_name == "bytea":
        return scoped[:8]
    if type_name == "uuid":
        return UUID(bytes=scoped[:16], version=4)
    if type_name == "date":
        return date(2001, 1, 1) + timedelta(days=i)
    if type_name in ("timestamp", "timestamptz"):
        return datetime(2001, 1, 1, 0, 0, i, tzinfo=timezone.utc if type_name == "timestamptz" else None)
    if type_name == "time":
        return time(0, 0, i)
    if type_name == "interval":
        return timedelta(seconds=i + 1)
    if type_name in {"json", "jsonb"}:
        return "{}"
    if type_name in {"inet", "cidr"}:
        return f"198.51.100.{i + 1}/32"
    raise SeedRejection(f"unsupported seed type {type_name}")


def assign_references(count, involved, unique_keys, rows, *, conditions=(), switches=(),
                      force_null=frozenset(), edits=None):
    """RULINGS-r2 item 14: distinct referenced parent rows under an existing unique key.

    `involved` lists (fk_id, child attnums, parent row count, nullable) for every
    foreign key with a column in one of `unique_keys` (attnum tuples); `rows` holds
    the generated non-key values. The default reference of row i is parent row
    i mod n (NULL in row 0 when the key is nullable), as for every other foreign key.
    Rows keep the default whenever it is admissible; otherwise the first admissible
    choice in a fixed order is taken: parent rows starting at i mod n, then NULL
    when the key is nullable. A key tuple containing NULL is not constrained. If
    no choice satisfies every unique key the plan fails as before.
    """
    owner = {}
    for fk_id, columns, _, _ in involved:
        for column in columns:
            owner.setdefault(column, fk_id)
    requirements = [(key, (), False) for key in unique_keys] + list(conditions)
    used = [set() for _ in requirements]
    decisions = []
    examined = 0

    def assign(i):
        nonlocal examined
        if i == count:
            return True
        options, default = [], []
        for _, columns, parents, nullable in involved:
            filling = bool(set(columns) & force_null)
            if (nullable and i == 0) or (i < 2 and filling):
                options.append([None])
                default.append(None)
            else:
                start = i % parents
                options.append([(start + step) % parents for step in range(parents)]
                               + ([None] if nullable and not filling else []))
                default.append(start)
        initial = [rows[i][col] for col in switches]
        for combo in product(*options, *([value, not value] for value in initial)):
            examined += 1
            if examined > 250_000:
                from freeze import SealedStop
                raise SealedStop("TECH_MISSING seed constraint search exhausted its bound")
            fk, switch = combo[:len(involved)], combo[len(involved):]
            chosen = {fk_id: pick for (fk_id, *_), pick in zip(involved, fk)}
            adjusted = dict(zip(switches, switch))
            row = rows[i] | adjusted | {
                column: None if chosen[binding] is None else ("fk", binding, chosen[binding])
                for column, binding in owner.items()
            }
            tuples = []
            for key, predicate, nulls_equal in requirements:
                value = tuple(row.get(column) for column in key)
                applies = predicate_result(predicate, row) is True and (nulls_equal or None not in value)
                tuples.append(value if applies else None)
            if any(item is not None and item in seen for item, seen in zip(tuples, used)):
                continue
            for item, seen in zip(tuples, used):
                if item is not None:
                    seen.add(item)
            decisions.append((chosen, adjusted, tuple(default), tuple(initial)))
            if assign(i + 1):
                return True
            decisions.pop()
            for item, seen in zip(tuples, used):
                if item is not None:
                    seen.remove(item)
        return False

    if not assign(0):
        raise SeedRejection("V1 unique foreign-key references cannot be distinct", "V1_REFERENCE_CAPACITY")
    picks = {fk_id: [decision[0][fk_id] for decision in decisions] for fk_id, *_ in involved}
    changed = nulls = 0
    for index, (chosen, adjusted, defaults, initial) in enumerate(decisions):
        changed += tuple(chosen.values()) != defaults or tuple(adjusted.values()) != initial
        nulls += sum(pick is None and base is not None for pick, base in zip(chosen.values(), defaults))
        if edits is not None:
            edits[index].update(adjusted)
    return picks, {"changed_rows": changed, "added_null_rows": nulls}


def seed_plan(connection, target_tables, op_id, variant, require_nonnull=None, backfill_columns=None,
              new_foreign=(), adjustments=None, *, seed_parents=(), new_unique=(), inline_constants=()):
    """`new_foreign` lists foreign keys D-SQL adds between existing tables (§2.3(3)).

    They join the closure and assign child values exactly like existing keys, so
    the reference can execute; they impose no insertion order because PostgreSQL
    has not created them yet.
    """
    if variant not in (0, 1, 2) or not target_tables:
        raise SeedRejection("V1 has no admissible seed plan")
    required = set(require_nonnull or ())
    backfill = set(backfill_columns or ())
    scopes = {}
    by_name = {}
    for oid, schema, name in fetch(connection, """
        SELECT c.oid,n.nspname,c.relname FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind='r' AND NOT c.relispartition
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits i
                          WHERE c.oid IN (i.inhrelid, i.inhparent))
    """):
        scopes[oid] = schema, name
        by_name[schema, name] = oid
    if not set(target_tables) <= by_name.keys():
        raise SeedRejection("reference affects an unsupported seed table")
    targets = {by_name[name] for name in target_tables}
    foreign = defaultdict(list)
    for table, parent, columns, remote, initially_deferrable in fetch(connection, """
        SELECT conrelid,confrelid,conkey,confkey,condeferrable
        FROM pg_catalog.pg_constraint WHERE contype='f' AND convalidated
        ORDER BY conrelid,conname COLLATE "C"
    """):
        foreign[table].append((parent, tuple(columns), tuple(remote), initially_deferrable))
    if new_foreign:
        numbers = {(oid, name): number for oid, name, number in fetch(connection, """
            SELECT attrelid, attname, attnum FROM pg_catalog.pg_attribute
            WHERE attrelid=ANY(%s) AND attnum>0 AND NOT attisdropped
        """, (list(by_name.values()),))}
        for child, columns, parent, remote in new_foreign:
            if child not in by_name or parent not in by_name:
                raise SeedRejection("reference adds a foreign key to an unsupported seed table")
            child_oid, parent_oid = by_name[child], by_name[parent]
            try:
                pair = (tuple(numbers[child_oid, name] for name in columns),
                        tuple(numbers[parent_oid, name] for name in remote))
            except KeyError as err:
                raise SeedRejection("reference foreign key names an absent column") from err
            if not any(existing[:3] == (parent_oid, *pair) for existing in foreign[child_oid]):
                foreign[child_oid].append((parent_oid, *pair, True))
    if not set(seed_parents) <= by_name.keys():
        raise SeedRejection("V1 unsupported directly referenced seed parent")
    closure = targets | {by_name[name] for name in seed_parents}
    pending = deque(closure)
    while pending:
        for parent, *_ in foreign[pending.popleft()]:
            if parent not in scopes:
                raise SeedRejection("foreign key references unsupported seed parent")
            if parent not in closure:
                pending.append(parent)
                closure.add(parent)
    fields = defaultdict(dict)
    for table, num, name, typ, typmod, nn, generated, has_default in fetch(connection, """
        SELECT a.attrelid,a.attnum,a.attname,t.typname,a.atttypmod,a.attnotnull,a.attgenerated,
               a.atthasdef
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
        WHERE a.attrelid=ANY(%s) AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY a.attrelid,a.attnum
    """, (list(closure),)):
        fields[table][num] = name, typ, typmod, nn, bool(generated), has_default
    key_candidates = defaultdict(list)
    for table, is_primary, keys in fetch(connection, """
        SELECT index_info.indrelid,index_info.indisprimary,index_info.indkey::smallint[]
        FROM pg_catalog.pg_index index_info
        WHERE index_info.indrelid=ANY(%s) AND index_info.indisunique AND index_info.indisvalid
          AND index_info.indimmediate AND index_info.indpred IS NULL AND index_info.indexprs IS NULL
          AND index_info.indnatts=index_info.indnkeyatts
    """, (list(closure),)):
        if all(col in fields[table] and fields[table][col][3] for col in keys):
            key_candidates[table].append((not is_primary, tuple(fields[table][i][0] for i in keys)))
    if set(key_candidates) != closure:
        raise SeedRejection("seed table lacks a non-null stable unique key")
    keys = {scopes[table]: min(key_candidates[table])[1] for table in closure}
    seed = sha256(f"{op_id}|seed|{variant}".encode()).digest()
    generated = {}
    for table in sorted(closure, key=lambda oid: scopes[oid]):
        generated[table] = []
        for i in range(8 if table in targets else 3):
            values = {}
            for number, (name, typ, mod, nn, generated_col, _) in fields[table].items():
                if generated_col:
                    continue
                if not nn and (scopes[table], name) in backfill and i in (0, 1):
                    values[number] = None
                else:
                    values[number] = leaf_value(typ, i, seed, ".".join((*scopes[table], name)), mod)
            generated[table].append(values)
    pinned = defaultdict(set)
    for table, name, sql in inline_constants:
        from default_values import literal, matches_literal
        oid = by_name[table]
        number, typ = next((num, item[1]) for num, item in fields[oid].items() if item[0] == name)
        def expected(value):
            if isinstance(value, UUID):
                return {"value": str(value), "python": "UUID"}
            return {"value": value}
        matches = [index for index, row in enumerate(generated[oid])
                   if matches_literal(sql, expected(row[number]), typ)]
        if matches:
            pinned[oid, number].add(matches[0])
            continue
        valid, value, _ = literal(sql)
        if valid and value is not None and typ == "uuid" and type(value) is str:
            value = UUID(value)
        if (not valid or value is None or
                type(value) is not type(generated[oid][0][number]) or
                not matches_literal(sql, expected(value), typ)):
            raise SeedRejection("V1 inline FK constant cannot be bound to the parent key type")
        available = next((i for i in range(len(generated[oid])) if i not in pinned[oid, number]), None)
        if available is None:
            raise SeedRejection("V1 inline foreign keys require more than the registered parent rows")
        generated[oid][available][number] = value
        pinned[oid, number].add(available)
    unique = defaultdict(list)
    for table, numbers in fetch(connection, """
        SELECT indrelid, indkey::smallint[] FROM pg_catalog.pg_index
        WHERE indrelid=ANY(%s) AND indisunique AND indexprs IS NULL AND indpred IS NULL
        ORDER BY indrelid, indexrelid
    """, (list(closure),)):
        if all(number > 0 for number in numbers):
            unique[table].append(tuple(numbers))
    choices = {}
    extra = defaultdict(list)
    for table, columns, predicate, nulls_equal in new_unique:
        oid = by_name[table]
        numbers = {details[0]: number for number, details in fields[oid].items()}
        names = set(columns) | predicate_columns(predicate)
        if names <= numbers.keys():
            def bind(term):
                if not term:
                    return ()
                kind, *args = term
                return ((kind, numbers[args[0]]) if kind in {"true", "is_null", "not_null"}
                        else (kind, *map(bind, args)))
            extra[oid].append((tuple(map(numbers.get, columns)), bind(predicate), nulls_equal))
    for table in sorted(closure, key=lambda oid: scopes[oid]):
        relevant = set().union(*(set(key) | predicate_columns(predicate)
                                 for key, predicate, _ in extra[table]))
        keys_here = [key for key in unique[table]
                     if (set(key) & relevant or
                         any(set(key) & set(children) for _, children, _, _ in foreign[table]))]
        relevant.update(number for key in keys_here for number in key)
        involved = [(index, children, len(generated[parent]), all(
            not fields[table][column][3] and (scopes[table], fields[table][column][0]) not in required
            for column in children))
            for index, (parent, children, _, _) in enumerate(foreign[table])
            if relevant & set(children)]
        if not involved and not extra[table]:
            continue
        switchable = set().union(*(predicate_columns(predicate) for _, predicate, _ in extra[table]))
        switches = sorted(number for number in switchable if fields[table][number][1] == "bool"
                          and all(type(row.get(number)) is bool for row in generated[table]))
        forced = {number for number, details in fields[table].items()
                  if (scopes[table], details[0]) in backfill}
        choices[table], record = assign_references(
            len(generated[table]), involved, keys_here, generated[table], conditions=extra[table],
            switches=switches, force_null=forced, edits=generated[table])
        if record["changed_rows"] and adjustments is not None:
            adjustments.append({"table": list(scopes[table]),
                                "unique_keys": [[fields[table][number][0] for number in key] for key in keys_here],
                                **record})
    for _ in closure:
        for table in sorted(closure, key=lambda oid: scopes[oid]):
            for index, (parent, children, parent_keys, _) in enumerate(foreign[table]):
                picks = choices.get(table, {}).get(index)
                for i, row in enumerate(generated[table]):
                    if picks is not None:
                        pick = picks[i]
                        for fk_column, pk_column in zip(children, parent_keys, strict=True):
                            row[fk_column] = None if pick is None else generated[parent][pick][pk_column]
                        continue
                    parent_row = generated[parent][i % len(generated[parent])]
                    for fk_column, pk_column in zip(children, parent_keys, strict=True):
                        details = fields[table][fk_column]
                        nullable = not details[3] and (scopes[table], details[0]) not in required
                        refill = (scopes[table], details[0]) in backfill
                        row[fk_column] = None if (refill and i < 2) or (nullable and not refill and i == 0) else parent_row[pk_column]

    order, seen = [], set()
    while len(order) < len(closure):
        ready = {table for table in closure - seen
                 if all(deferrable or parent in seen or parent == table
                        for parent, _, _, deferrable in foreign[table])}
        if not ready:
            raise SeedRejection("nondeferrable cycle in seed closure")
        order.extend(sorted(ready, key=lambda oid: scopes[oid]))
        seen.update(ready)
    return [(scopes[oid], [dict((fields[oid][num][0], value) for num, value in row.items())
                           for row in generated[oid]]) for oid in order], keys


def load_seeds(connection, plan):
    with connection.transaction():
        connection.execute("SET CONSTRAINTS ALL DEFERRED")
        for table, rows in plan:
            if not rows:
                raise SeedRejection("empty seed row set")
            fields = tuple(rows[0])
            cols = ", ".join(qualified((name,)) for name in fields)
            marks = ", ".join(["%s"] * len(fields))
            for row in rows:
                connection.execute(f"INSERT INTO {qualified(table)} ({cols}) "
                                   f"OVERRIDING SYSTEM VALUE VALUES ({marks})",
                                   [row[name] for name in fields])
