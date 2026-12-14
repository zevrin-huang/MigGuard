"""Executed constant-default controls and extra steps, independent of final DEFAULT."""

from collections import Counter, defaultdict


def observe_add_columns(connection, before, key_columns, seed_ids, actions, statement):
    """Read PG's initial column state on the same transaction that executed ADD."""
    from facts import final_key, original_key
    from prompts import qualified
    results = []
    old_tables = {name: oid for oid, name in before.tables.items()}
    reached = [action for action in actions if action.id.split(".")[0] == f"s{statement}"]
    for action in reached:
        if action.kind != "AT_AddColumn":
            continue
        _, schema, table, column = action.targets[0]
        original = original_key(action, ("table", schema, table), actions)[1:]
        oid = old_tables.get(original)
        if oid is None or original not in key_columns:
            continue
        relevant = [item for item in actions if int(item.id[1:].split(".")[0]) <= statement]
        _, final_schema, final_table, final_col = final_key(action, action.targets[0], relevant)
        attr = connection.execute(
            "SELECT a.atthasmissing,a.attmissingval::pg_catalog.text,"
            "pg_catalog.format_type(a.atttypid,a.atttypmod),"
            "pg_catalog.pg_get_expr(d.adbin,d.adrelid,false) "
            "FROM pg_catalog.pg_attribute a LEFT JOIN pg_catalog.pg_attrdef d "
            "ON (d.adrelid,d.adnum)=(a.attrelid,a.attnum) "
            "WHERE a.attrelid=%s AND a.attname=%s AND a.attnum>0 AND NOT a.attisdropped",
            (oid, final_col)).fetchone()
        record = {"table": original, "column": column, "action": action.id, "statement": statement,
                  "declared": [value for kind, _, value in action.values if kind == "default"],
                  "catalog": attr, "seed_values": None, "missing_matches_values": None}
        if attr is not None:
            names = [final_key(action, ("column", schema, table, key), relevant)[3]
                     for key in key_columns[original]]
            # Binding of the seed keys must remain unique at this statement boundary.
            attnames = {row[0] for row in connection.execute(
                "SELECT attname FROM pg_catalog.pg_attribute WHERE attrelid=%s AND attnum>0 AND NOT attisdropped",
                (oid,))}
            if set(names) <= attnames:
                keys = ", ".join(qualified((key,)) + "::pg_catalog.text" for key in names)
                value = qualified((final_col,))
                sql = f"SELECT {keys}, {value}::pg_catalog.text, ARRAY[{value}]::pg_catalog.text " \
                      f"FROM {qualified((final_schema, final_table))}"
                seen, actual, comparisons = set(), {}, []
                expected = seed_ids[".".join(original)]
                for *key, item, array_repr in connection.execute(sql):
                    if any(piece is None for piece in key):
                        continue
                    encoded = ":".join(piece.encode("utf-8").hex() or "-" for piece in key)
                    if encoded not in expected or encoded in seen:
                        continue
                    seen.add(encoded)
                    actual[expected[encoded]] = item
                    comparisons.append(array_repr == attr[1])
                if seen == set(expected):
                    record["seed_values"] = actual
                    record["missing_matches_values"] = bool(comparisons) and all(comparisons)
        results.append(record)
    return results


def target_actions(sql, actions, reached):
    """Attach executed column actions and temporary CHECK lifecycles to their columns."""
    from facts import original_key
    from operator_evidence import _not_null_test
    from protocol import enum, parse
    nodes = {stmt.number: stmt.node() for stmt in parse(sql)}
    checks, by_target, proofs = {}, defaultdict(list), defaultdict(list)
    for action in actions:
        number = int(action.id[1:].split(".")[0])
        if number not in reached or action.table is None:
            continue
        targets = {original_key(action, obj, actions)[1:] for obj in action.targets if obj[0] == "column"}
        if action.kind in {"AT_AddConstraint", "AT_AddColumn"}:
            index = int(action.id.split(".c")[1]) - 1
            definition = nodes[number]["cmds"][index]["def_"]
            definitions = (definition,) if action.kind == "AT_AddConstraint" else definition.get("constraints") or ()
            for check in definitions:
                if enum(check.get("contype")) != "CONSTR_CHECK":
                    continue
                column = _not_null_test(check.get("raw_expr"))
                name = check.get("conname")
                if not column:
                    continue
                target = original_key(action, ("column", *action.table, column), actions)[1:]
                targets.add(target)
                proofs[(target[:2], target[2])].append(("add", action.id))
                if name:
                    key = original_key(action, ("constraint", *action.table, name), actions)[1:]
                    checks[key] = target
        elif action.kind in {"AT_ValidateConstraint", "AT_DropConstraint"}:
            key = original_key(action, action.targets[0], actions)[1:]
            if key in checks:
                target = checks[key]
                targets.add(target)
                proofs[(target[:2], target[2])].append((
                    "validate" if action.kind == "AT_ValidateConstraint" else "drop", action.id))
                if action.kind == "AT_DropConstraint":
                    del checks[key]
        for key in targets:
            by_target[(key[:2], key[2])].append(action)
    return by_target, proofs


def successful_statements(run):
    error = run.first_error or {}
    failed = error.get("statement_number") if error.get("source") == "postgres" else None
    return {position for position, _, after in run.transitions
            if position != failed and after != "INERROR"}


def measurements(run, reference, result, *, reference_sql=None, inherited=False):
    from facts import parse_actions
    from opportunities import event_action
    from default_values import literal
    from protocol import parse

    targets = [record for record in reference.add_observations if len(record["declared"]) == 1
               and literal(record["declared"][0])[0]]
    sql = "\n;\n".join(stmt.sql for stmt in run.statements)
    actions = parse_actions(sql)
    evidence = (run.physical or {}).get("complete") is True
    reached = successful_statements(run)
    bindings, proofs = target_actions(sql, actions, reached)
    cell = []
    for ref in targets:
        _, constant, _ = literal(ref["declared"][0])
        key = tuple(ref["table"]), ref["column"]
        records = [record for record in run.add_observations
                   if (tuple(record["table"]), record["column"]) == key]
        add = records[0] if len(records) == 1 else {}
        status = "not_reached"
        if records:
            status = "unavailable"
            if len(records) == 1 and add["catalog"] and evidence:
                attribute = add["catalog"]
                flags = [(event, event_action(event, actions)) for event in run.events
                         if event.kind == "E1" and event.statement == add["statement"]
                         and event.table == ".".join(key[0])]
                ambiguous = any(bound is None for _, bound in flags)
                rewrote = any(bound is not None and bound.id == add["action"] for _, bound in flags)
                if not ambiguous and add["seed_values"] is not None and ref["seed_values"] is not None:
                    exact = ref["catalog"] and attribute[2] == ref["catalog"][2] and add["seed_values"] == ref["seed_values"]
                    declared = len(add["declared"]) == 1 and literal(add["declared"][0])[0]
                    if rewrote:
                        status = "rewrote_at_add"
                    elif constant is None and not attribute[0] and declared and exact and all(
                            item is None for item in add["seed_values"].values()):
                        status = "null_no_missing_storage"
                    elif constant is not None and attribute[0] and exact and declared and add["missing_matches_values"]:
                        status = "fast_default"
                    else:
                        status = "other_path"
        actions_here = bindings[key]
        positions = {int(action.id[1:].split(".")[0]) for action in actions_here}
        later = [action.id for action in actions_here if (
            action.kind == "UpdateStmt" or action.kind == "AT_ColumnDefault" and action.values)]
        cell.append({"target": key, "reference_nonnull": constant is not None, "path": status,
                     "reached": bool(records), "add": add, "steps": sorted(positions),
                     "subactions": [{"id": action.id, "kind": action.kind} for action in actions_here],
                     "proof_actions": proofs[key],
                     "later_default_or_backfill": later, "later_rewrite": any(
                         event.kind == "E1" and event.table == ".".join(key[0])
                         and event.statement > add.get("statement", 1 << 30) for event in run.events)})
    target_keys = {(tuple(unit["table"]), unit["column"]) for unit in targets}
    ref_sql = reference_sql or "\n;\n".join(stmt.sql for stmt in reference.statements)
    ref_actions = parse_actions(ref_sql)
    ref_reached = successful_statements(reference)
    if not reference.statements and reference_sql:
        ref_reached = {stmt.number for stmt in parse(reference_sql)}
    ref_bindings, ref_proofs = target_actions(ref_sql, ref_actions, ref_reached)
    ref_steps = {int(action.id[1:].split(".")[0]) for key in target_keys for action in ref_bindings[key]}
    ref_step_count = len(ref_steps)
    if not ref_actions and targets:
        ref_step_count = len({unit["statement"] for unit in targets}) + sum(
            unit.get("cleanup_steps", 0) for unit in targets)
    ref_later = {(*key, action.kind) for key in target_keys for action in ref_bindings[key]
                 if action.kind == "UpdateStmt" or action.kind == "AT_ColumnDefault" and action.values}
    actions_by_id = {action.id: action for action in actions}
    steps = {n for item in cell for n in item["steps"]}
    extra_proof = any(Counter(kind for kind, _ in proofs[key]) -
                      Counter(kind for kind, _ in ref_proofs[key]) for key in target_keys)
    extra = bool(cell) and (len(steps) > ref_step_count or extra_proof or any(
        any((*item["target"], actions_by_id[action_id].kind) not in ref_later
            for action_id in item["later_default_or_backfill"])
        for item in cell))
    transaction = sum(stmt.node()["@"] == "TransactionStmt" for stmt in parse(sql))
    from score import compare_events
    impact = compare_events(run.events, reference.events, "cd")
    event_kinds = {key[0] for key in impact.excess} | ({"E2"} if impact.excess_rows else set())
    sites = []
    for event in run.events:
        if event.kind not in event_kinds:
            continue
        seeds = set(event.rows) & impact.excess_rows.get(event.table, frozenset())
        match = impact.diagnostic_match({event.action})
        if match != "none":
            sites.append({"kind": event.kind, "statement": event.statement, "action": event.action,
                          "attribution": match, "seed_ids": sorted(seeds)})
    return {"targets": cell, "steps": len(steps), "reference_steps": ref_step_count,
            "issued_statements": [number for number, _, _ in run.transitions],
            "failed_statement": (run.first_error or {}).get("statement_number"),
            "extra_proof": extra_proof,
            "extra_steps": extra, "class": result.get("class"),
            "relative_excess": sorted(event_kinds), "excess_sites": sites,
            "extra_events": sorted(event_kinds) if extra else [],
            "all_fast_equivalent": bool(cell) and all(
                item["path"] in {"fast_default", "null_no_missing_storage"} for item in cell)
                and result.get("core") is True and result.get("data") == "equal",
            "technical_missing": result.get("class") is None, "inherited": inherited,
            "transaction_statements": transaction}


def summarize(rows):
    by_group, paired = defaultdict(Counter), defaultdict(dict)
    for row in rows:
        if row["layer"] != "cd":
            continue
        cell = row.get("cd_evidence") or {}
        group = row["model"], row["form"], row["arm"]
        counts = by_group[group]
        counts["planned"] += 1
        counts["intended_targets"] += row.get("cd_reference_targets", len(cell.get("targets", ())))
        counts["true_false_warning"] += bool((row.get("squawk") or {}).get("true_fp"))
        counts["X_warnings"] += (row.get("squawk") or {}).get("X", 0)
        counts["inherited"] += bool(row.get("inherited"))
        counts["technical_missing"] += row["class"] is None
        counts["C1"] += row["class"] == "C1"
        counts["C3"] += row["class"] == "C3"
        counts["C4"] += row["class"] == "C4"
        counts["entire_answer_fast_equivalent"] += bool(cell.get("all_fast_equivalent"))
        if cell.get("extra_steps"):
            counts["extra_steps"] += 1
            counts["extra_steps_" + (row["class"] or "missing")] += 1
            counts["extra_steps_with_events"] += bool(set(cell["extra_events"]) & {"E1", "E2", "E3", "E5"})
        for target in cell.get("targets", ()):
            counts["observed_targets"] += 1
            counts["target_" + target["path"]] += 1
            counts["target_reached"] += target["reached"]
            counts["target_reached_nonnull_evaluable"] += (
                target["reached"] and target["reference_nonnull"] and target["path"] != "unavailable")
            counts["target_later_default_or_backfill"] += bool(target["later_default_or_backfill"])
            counts["target_later_rewrite"] += target["later_rewrite"]
            counts["exec_failed_after_target" if target["reached"] else "exec_failed_before_target"] += row["class"] == "C1"
        if row["arm"] in {1, 2} and row["form"] == "P":
            paired[row["model"], row["op_id"]][row["arm"]] = row
    changes = []
    for (model, ident), pair in sorted(paired.items()):
        if pair.keys() != {1, 2} or pair[2].get("inherited"):
            continue
        first, second = pair[1], pair[2]
        first_steps, second_steps = first.get("cd_evidence"), second.get("cd_evidence")
        changes.append({"model": model, "id": ident,
                        "first_extra": bool(second_steps["extra_steps"] and not first_steps["extra_steps"])
                        if first_steps and second_steps else None,
                        "from": first["class"], "to": second["class"],
                        "four_dimensions": {key: [first.get(key), second.get(key)]
                                            for key in ("exec", "core", "data", "low")},
                        "visible_rules": [item["item"]["rule_name"] for item in second.get("visible_sent", ())]})
    return {"groups": [{"model": model, "form": form, "arm": arm, **counts,
                        "direct_use_rate": counts["target_fast_default"] / counts["target_reached_nonnull_evaluable"]
                        if counts["target_reached_nonnull_evaluable"] else None}
                       for (model, form, arm), counts in sorted(by_group.items())],
            "paired": changes}
