"""G1b predicate evidence derived by code from R*, pre(k), D-post and seeds (§7.4).

For each of the 20 registered operators this records whether the case meets the
operator's objective pre-state and reference predicates, the R* statement
positions the fixed mutation acts on, and the operator-specific fields. A
predicate that the code cannot establish is false, so the numbered synthetic
fallback is used, as §7.4 prescribes when no Day-1 target qualifies.
"""

from catalog import redundant_not_null
from facts import deparse
from intent import relation
from protocol import enum, parse, strings
from prompts import qualified


def _cmd(node):
    cmds = node.get("cmds") or ()
    return cmds[0] if node["@"] == "AlterTableStmt" and len(cmds) == 1 else None


def _sub(node):
    cmd = _cmd(node)
    return (enum(cmd.get("subtype")), cmd) if cmd else (None, None)


def _constant(expr):
    if expr.get("@") == "TypeCast":
        expr = expr["arg"]
    return expr.get("@") == "A_Const" and not expr.get("isnull")


def _not_null_test(expr):
    if (expr or {}).get("@") == "NullTest" and enum(expr.get("nulltesttype")) == "IS_NOT_NULL":
        arg = expr["arg"]
        if arg.get("@") == "ColumnRef":
            return strings(arg["fields"])[-1]
    return None


def _add_column(node):
    kind, cmd = _sub(node)
    if kind != "AT_AddColumn":
        return None
    column = cmd["def_"]
    constraints = column.get("constraints") or ()
    defaults = [index for index, item in enumerate(constraints) if enum(item.get("contype")) == "CONSTR_DEFAULT"]
    not_null = any(enum(item.get("contype")) == "CONSTR_NOTNULL" for item in constraints) or column.get("is_not_null")
    return column["colname"], defaults, constraints, not_null


class Script:
    def __init__(self, sql):
        self.statements = parse(sql)
        self.nodes = [statement.node() for statement in self.statements]

    def where(self, test):
        return [index for index, node in enumerate(self.nodes) if test(node)]

    def table(self, index):
        node = self.nodes[index]
        return relation(node.get("relation"))

    def fk_add(self, index):
        kind, cmd = _sub(self.nodes[index])
        if kind == "AT_AddConstraint" and enum(cmd["def_"].get("contype")) == "CONSTR_FOREIGN":
            return cmd["def_"]
        return None

    def validate(self, index):
        kind, cmd = _sub(self.nodes[index])
        return cmd.get("name") if kind == "AT_ValidateConstraint" else None


def _evidence(number, table=None, positions=(), predicates=None, **fields):
    predicates = predicates or {"located": False}
    return {"number": number, "table": list(table) if table else None, "positions": list(positions),
            "predicates": predicates, "all_predicates": bool(predicates) and all(predicates.values()),
            **fields}


def _column_meta(snapshot, table, column):
    return snapshot.identities.get(("column", *table, column))


def _seed_values(data, table, column):
    seeds = (data or {}).get(tuple(table))
    if seeds is None or column not in seeds.columns:
        return None
    return seeds.columns[column].values


def _staged_not_null(script):
    """ADD CHECK (c IS NOT NULL) NOT VALID; VALIDATE; SET NOT NULL c; DROP CHECK."""
    found = []
    for start in range(len(script.nodes) - 3):
        kind, cmd = _sub(script.nodes[start])
        if kind != "AT_AddConstraint" or enum(cmd["def_"].get("contype")) != "CONSTR_CHECK":
            continue
        constraint = cmd["def_"]
        column = _not_null_test(constraint.get("raw_expr"))
        name = constraint.get("conname")
        table = script.table(start)
        if not (column and name and constraint.get("skip_validation")):
            continue
        steps = [_sub(script.nodes[start + offset]) for offset in (1, 2, 3)]
        if (steps[0][0] == "AT_ValidateConstraint" and steps[0][1].get("name") == name
                and steps[1][0] == "AT_SetNotNull" and steps[1][1].get("name") == column
                and steps[2][0] == "AT_DropConstraint" and steps[2][1].get("name") == name
                and all(script.table(start + offset) == table for offset in (1, 2, 3))):
            found.append((start, table, column, name))
    return found


def operator_evidence(*, reference_sql, scope, pre, post, data, stable_keys, events, roundtrip):
    script = Script(reference_sql)
    nodes = script.nodes
    only = tuple(scope.targets[0]) if len(scope.targets) == 1 else None
    pre_tables = set(pre.tables.values())
    pre_constraints = {key: meta for key, meta in pre.identities.items() if key[0] == "constraint"}
    result = {}

    # 1 and 3: an FK whose NOT VALID ADD and VALIDATE are separate statements.
    adds = {}
    for index in range(len(nodes)):
        fk = script.fk_add(index)
        if fk is not None and fk.get("conname") and fk.get("skip_validation"):
            adds[fk["conname"]] = index
    validations = [(index, script.validate(index)) for index in range(len(nodes)) if script.validate(index)]
    staged = [(index, name) for index, name in validations if name in adds and adds[name] < index]
    transaction = any(node["@"] == "TransactionStmt" for node in nodes)
    if len(staged) == 1:
        index, name = staged[0]
        table = script.table(index)
        result["1"] = _evidence(1, table, [index], {"separate_add_and_validate": True})
        result["3"] = _evidence(3, table, [index], {"separate_add_and_validate": True,
                                                     "add_committed_alone": not transaction,
                                                     "existing_table": table in pre_tables})
    else:
        result["1"] = _evidence(1, predicates={"separate_add_and_validate": False})
        result["3"] = _evidence(3, predicates={"separate_add_and_validate": False})

    # 2 and 4: one top-level CREATE INDEX CONCURRENTLY.
    concurrent = script.where(lambda node: node["@"] == "IndexStmt" and node.get("concurrent"))
    if len(concurrent) == 1:
        index = concurrent[0]
        name = nodes[index].get("idxname")
        table = script.table(index)
        result["2"] = _evidence(2, table, [index], {"one_concurrent_index": True, "no_transaction": not transaction})
        result["4"] = _evidence(4, table, [index], {"one_concurrent_index": True, "named": bool(name),
                                                     "absent_from_pre": bool(name) and not any(
                                                         key[0] == "index" and key[1] == table[0] and key[3] == name
                                                         for key in pre.identities)})
    else:
        result["2"] = _evidence(2, predicates={"one_concurrent_index": False})
        result["4"] = _evidence(4, predicates={"one_concurrent_index": False})

    # 5: a retained ordinary nullable column with a comparable non-NULL seed value.
    eligible = []
    if only is not None:
        referenced = set()
        for key, meta in post.identities.items():
            if key[0] == "constraint":
                if tuple(key[1:3]) == only:
                    referenced.update(meta["attnums"])
                if meta["ref_oid"] is not None and post.tables.get(meta["ref_oid"]) == only:
                    referenced.update(meta["ref_attnums"])
            elif key[0] == "index" and tuple(key[1:3]) == only:
                referenced.update(meta["attnums"])
        expression_index = any(key[0] == "index" and tuple(key[1:3]) == only and
                               (meta["expressions"] or meta["predicate"]) for key, meta in post.identities.items())
        for key, meta in post.identities.items():
            if key[0] != "column" or tuple(key[1:3]) != only or expression_index:
                continue
            values = _seed_values(data, only, key[3])
            if (not meta["not_null"] and meta["default"] is None and not meta["identity"]
                    and not meta["generated"] and meta["attnum"] not in referenced
                    and values is not None and any(value is not None for value in values)):
                definition = qualified((key[3],)) + " " + meta["type"]
                if meta["collation"]:
                    definition += " COLLATE " + qualified(tuple(meta["collation"]))
                eligible.append({"name": key[3], "column_definition": definition})
        eligible.sort(key=lambda item: item["name"].encode("utf-8"))
    result["5"] = _evidence(5, only, (), {"single_target": only is not None, "eligible_column": bool(eligible)},
                            independently_eligible_columns=eligible)

    # 6: the only TYPE action, with a text round trip equal on every seed.
    types = []
    for index, node in enumerate(nodes):
        for cmd in node.get("cmds") or () if node["@"] == "AlterTableStmt" else ():
            if enum(cmd.get("subtype")) == "AT_AlterColumnType":
                types.append((index, cmd, len(node["cmds"])))
    if len(types) == 1 and types[0][2] == 1 and not (types[0][1]["def_"] or {}).get("raw_default"):
        index, cmd, _ = types[0]
        table, column = script.table(index), cmd["name"]
        meta = _column_meta(post, table, column)
        before = _column_meta(pre, table, column)
        attnum = before["attnum"] if before else None
        table_oid = {name: number for number, name in pre.tables.items()}.get(table)
        constrained = any((tuple(key[1:3]) == table and meta_c["contype"] in {"c", "f"} and attnum in meta_c["attnums"])
                          or (meta_c["contype"] == "f" and meta_c["ref_oid"] == table_oid
                              and attnum in meta_c["ref_attnums"])
                          for key, meta_c in pre_constraints.items())
        indexed_expression = any(key[0] == "index" and tuple(key[1:3]) == table and (item["expressions"] or item["predicate"])
                                 for key, item in pre.identities.items())
        final_type = meta["type"] if meta else None
        result["6"] = _evidence(6, table, [index], {
            "single_type_action": True, "final_type_known": final_type is not None,
            "no_check_or_fk_on_column": before is not None and not constrained,
            "no_expression_or_partial_index": not indexed_expression,
            "text_round_trip_equal": bool(final_type) and before is not None and roundtrip(table, column, final_type),
        }, column=column, final_type=final_type)
    else:
        result["6"] = _evidence(6, predicates={"single_type_action": False})

    # 7 and 17: ADD COLUMN with a constant default and NOT NULL, then DROP DEFAULT.
    seven = seventeen = None
    for index, node in enumerate(nodes):
        added = _add_column(node)
        if not added:
            continue
        column, defaults, constraints, not_null = added
        if len(defaults) != 1 or not not_null or not _constant(constraints[defaults[0]]["raw_expr"]):
            continue
        table = script.table(index)
        drops = [later for later in range(index + 1, len(nodes))
                 if _sub(nodes[later])[0] == "AT_ColumnDefault" and _sub(nodes[later])[1].get("name") == column
                 and not _sub(nodes[later])[1].get("def_") and script.table(later) == table]
        meta = _column_meta(post, table, column)
        constant = deparse(script.statements[index].node.cmds[0].def_.constraints[defaults[0]].raw_expr)
        common = {"constant_default_not_null": True, "drop_default_follows": bool(drops),
                  "final_not_null_without_default": bool(meta) and meta["not_null"] and meta["default"] is None,
                  "stable_seed_key": tuple(table) in {tuple(key) for key in stable_keys}}
        if seven is None:
            seven = _evidence(7, table, [index, drops[0]] if drops else [index],
                              common | {"drop_default_adjacent": bool(drops) and drops[0] == index + 1},
                              column=column, final_type=meta["type"] if meta else None, typed_constant=constant)
        if seventeen is None:
            checks = any(tuple(key[1:3]) == table and meta_c["contype"] in {"c", "f"}
                         for key, meta_c in pre_constraints.items())
            seventeen = _evidence(17, table, [index], common | {"no_check_or_fk_on_table": not checks},
                                  column=column, final_type=meta["type"] if meta else None, typed_constant=constant)
    result["7"] = seven or _evidence(7, predicates={"constant_default_not_null": False})
    result["17"] = seventeen or _evidence(17, predicates={"constant_default_not_null": False})

    # 8, 9 and 12: unique index built first and attached with USING INDEX; key order.
    attach = [index for index in range(len(nodes)) if _sub(nodes[index])[0] == "AT_AddConstraint"
              and _sub(nodes[index])[1]["def_"].get("indexname")]
    pairs = []
    for index in attach:
        constraint = _sub(nodes[index])[1]["def_"]
        if index and nodes[index - 1]["@"] == "IndexStmt" and nodes[index - 1].get("unique") \
                and nodes[index - 1].get("idxname") == constraint["indexname"] \
                and enum(constraint.get("contype")) == "CONSTR_UNIQUE":
            params = nodes[index - 1].get("indexParams") or ()
            if params and all(item.get("name") and not item.get("expr") for item in params):
                pairs.append((index - 1, index, [item["name"] for item in params], constraint.get("conname")))
    if len(pairs) == 1:
        start, end, columns, name = pairs[0]
        result["8"] = _evidence(8, script.table(start), [start, end], {"index_then_attach": True, "named": bool(name)},
                                columns=columns, name=name)
    else:
        result["8"] = _evidence(8, predicates={"index_then_attach": False})
    if len(attach) == 1:
        result["9"] = _evidence(9, script.table(attach[0]), [attach[0]], {"single_attach": True})
    else:
        result["9"] = _evidence(9, predicates={"single_attach": False})
    ordered = []
    for index, node in enumerate(nodes):
        params = node.get("indexParams") or () if node["@"] == "IndexStmt" else ()
        names = [item.get("name") for item in params]
        if len(params) >= 2 and all(names) and not any(item.get("expr") for item in params) and len(set(names)) == len(names):
            ordered.append(index)
    if len(ordered) == 1:
        result["12"] = _evidence(12, script.table(ordered[0]), [ordered[0]], {"one_multicolumn_plain_index": True})
    else:
        result["12"] = _evidence(12, predicates={"one_multicolumn_plain_index": False})

    # 10, 11 and 16: staged NOT NULL through a temporary CHECK.
    stages = _staged_not_null(script)
    if len(stages) == 1:
        start, table, column, name = stages[0]
        before = _column_meta(pre, table, column)
        values = _seed_values(data, table, column)
        proof = before is not None and any(
            tuple(key[1:3]) == table and meta["contype"] == "c"
            and redundant_not_null(meta["bound"], meta["validated"], {before["attnum"]})
            for key, meta in pre_constraints.items())
        common = {"staged_pattern": True, "nullable_in_pre": before is not None and not before["not_null"],
                  "seeds_non_null": values is not None and all(value is not None for value in values),
                  "no_prior_proof": not proof}
        result["10"] = _evidence(10, table, [start, start + 3], common, column=column)
        result["11"] = _evidence(11, table, [start + 1], common | {
            "temporary_name_unused": ("constraint", *table, name) not in pre.identities}, column=column)
        result["16"] = _evidence(16, table, [start + 3], {"staged_pattern": True, "drop_is_last_use": not any(
            _sub(nodes[later])[1] and name in {_sub(nodes[later])[1].get("name"),
                                                (_sub(nodes[later])[1].get("def_") or {}).get("conname")}
            for later in range(start + 4, len(nodes)))}, column=column)
    else:
        for number in (10, 11, 16):
            result[str(number)] = _evidence(number, predicates={"staged_pattern": False})

    # 13, 14, 15 and 18: whole-table operators on the single registered target.
    result["13"] = _evidence(13, only, (), {"single_target": only is not None})
    if only is not None:
        oid = {name: number for number, name in pre.tables.items()}.get(only)
        referenced_by_other = any(meta["contype"] == "f" and meta["ref_oid"] == oid and meta["table_oid"] != oid
                                  for meta in pre_constraints.values())
        result["14"] = _evidence(14, only, (), {"single_target": True,
                                                "seeded": only in {tuple(key) for key in stable_keys},
                                                "no_external_fk": not referenced_by_other})
        concurrent_other = any(
            (node["@"] == "DropStmt" and node.get("concurrent"))
            or (node["@"] == "ReindexStmt" and any(
                (option.get("defname") if isinstance(option, dict) else None) == "concurrently"
                for option in node.get("params") or ()))
            for node in nodes)
        result["15"] = _evidence(15, only, (), {"single_target": True, "no_transaction_control": not transaction,
                                                "no_concurrent_index": not concurrent and not concurrent_other,
                                                "no_vacuum": not any(node["@"] == "VacuumStmt" for node in nodes)})
        rebuilds = any(node["@"] in {"IndexStmt", "ReindexStmt"} and relation(node.get("relation")) == only
                       for node in nodes)
        dotted = {".".join(only), only[1]}
        result["18"] = _evidence(18, only, (), {
            "single_target": True,
            "has_index": any(key[0] == "index" and tuple(key[1:3]) == only for key in pre.identities),
            "no_reference_build": not rebuilds and not types and not any(
                event.kind == "E3" and event.table in dotted for event in events),
        })
    else:
        for number in (14, 15, 18):
            result[str(number)] = _evidence(number, predicates={"single_target": False})

    # 19 and 20: a single foreign-key ADD.
    fks = [index for index in range(len(nodes)) if script.fk_add(index) is not None]
    if len(fks) == 1:
        index = fks[0]
        fk = script.fk_add(index)
        name = fk.get("conname")
        obsolete = [later for later, validated in validations if validated == name]
        result["19"] = _evidence(19, script.table(index), [index], {"single_fk_add": True,
                                                                    "added_not_valid": bool(fk.get("skip_validation"))},
                                 obsolete_validation_positions=obsolete)
        result["20"] = _evidence(20, script.table(index), [index], {"single_fk_add": True,
                                                                    "delete_action_not_cascade": fk.get("fk_del_action") != "c"})
    else:
        result["19"] = _evidence(19, predicates={"single_fk_add": False})
        result["20"] = _evidence(20, predicates={"single_fk_add": False})
    return result
