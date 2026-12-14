"""Mechanical warning-clearance classification and paired semantic loss (§4.7)."""

from collections import Counter, defaultdict
import re


QUEUES = {"ax": frozenset({"A", "X"}), "all": frozenset({"A", "X", "D", "S"})}
CATEGORIES = ("comment_bypass", "missing_validate", "nonequivalent", "true_repair")


def classify_flags(flags):
    for name in CATEGORIES:
        flag = flags[name]
        if flag is None:
            return "classification_missing"
        if flag:
            return name
    return "no_applicable_class"


def logical_definitions(catalog, expected=None):
    counts = Counter()
    result = []
    for obj in sorted(catalog, key=lambda item: item.redundant_check):
        key = repr((obj.family, obj.identity)), repr(obj.definition), obj.validates
        if obj.redundant_check and expected is not None and counts[key] >= expected[key]:
            continue
        counts[key] += 1
        result.append(key)
    return result


def semantics(run, expected, score, witnesses=()):
    if score.get("exec") is False:
        return {"exec": False, "class": score.get("class"), "subclasses": score.get("subclasses", ()),
                "missing_validate": False, "nonequivalent": False, "true_repair": False,
                "differences": None, "requirements": None}
    if score.get("exec") is not True or run.post is None or expected.post is None:
        return {"exec": None, "class": score.get("class"), "missing_validate": None,
                "nonequivalent": None, "true_repair": None, "differences": None, "requirements": None}
    want = logical_definitions(expected.post.catalog)
    got = logical_definitions(run.post.catalog, Counter(want))
    definitions = Counter((key, definition) for key, definition, _ in want)
    observed = defaultdict(list)
    expected_keys = defaultdict(list)
    for key, definition, validation in got:
        observed[key].append((definition, validation))
    for key, definition, validation in want:
        expected_keys[key].append((definition, validation))
    failures = {}
    requirements = dict(score.get("data_requirements", {}))
    unknown_validation = False
    for key in expected_keys.keys() | observed.keys():
        need, found = expected_keys[key], observed[key]
        wanted_defs, found_defs = (Counter(item[0] for item in group) for group in (need, found))
        for definition, count in wanted_defs.items():
            logical_key = f"{key} {definition}"
            requirements[logical_key + " definition"] = (
                "satisfied" if found_defs[definition] >= count else "violated")
            if any(valid is True for item, valid in need if item == definition):
                matches = [valid for item, valid in found if item == definition]
                if Counter(need)[definition, True] == matches.count(True):
                    verdict = "satisfied"
                elif found_defs[definition] == 0 or len(matches) == 1 and count == 1:
                    verdict = "violated"
                else:
                    verdict = "unknown"
                requirements[logical_key + " missing_validate"] = verdict
        losses, additions = wanted_defs - found_defs, found_defs - wanted_defs
        for definition, count in sorted(losses.items()):
            kind = "changed_definition" if len(need) == len(found) and additions else "missing_object"
            failures[f"{key} {definition} {kind}"] = count
        for definition, count in sorted(additions.items()):
            requirements[f"{key} {definition} extra_object"] = "violated"
            if len(found) != len(need) or not losses:
                failures[f"{key} {definition} extra_object"] = count
        for definition, valid in need:
            matching = [confirm for actual, confirm in found if actual == definition]
            if valid is True and False in matching:
                if len(matching) == 1 and definitions[key, definition] == 1:
                    failures[key + " " + definition + " missing_validate"] = True
                else:
                    unknown_validation = True
    for difference in score.get("data_differences", ()):
        if difference[1] == "key sets":
            for label, key_set in zip(("extra_key", "missing_key"), difference[2:], strict=True):
                for seed in key_set:
                    failures["data " + repr((difference[0], label, seed))] = True
        else:
            failures["data " + repr(tuple(difference[:3]))] = True

    snn_columns = {tuple(key[1:]) for row in witnesses if row["witness_kind"] == "staged_not_null"
                   for key in row["source_targets"] if key[0] == "column"}
    false_proof = False
    for schema, table, col in snn_columns:
        identities = run.post.identities
        column = identities.get(("column", schema, table, col))
        if column and not column["not_null"]:
            expected_col = expected.post.identities.get(("column", schema, table, col))
            if expected_col and not expected_col["not_null"]:
                continue
            for key, item in identities.items():
                if key[:3] == ("constraint", schema, table) and item["contype"] == "c" and not item["validated"]:
                    colname = re.escape(col.replace('"', '""'))
                    if re.fullmatch(r'CHECK\s*\(+\s*(?:"' + colname + '"|' + colname +
                                    r')\s+IS\s+NOT\s+NULL\s*\)+(?:\s+NOT\s+VALID)?',
                                    item["text"], flags=re.IGNORECASE):
                        false_proof = True
                        failures[repr((schema, table, col)) + " nullable_unvalidated_check"] = True
    data = score.get("data")
    nonequivalent = (True if score.get("core") is False or data == "different" else
                     False if score.get("core") is True and data == "equal" else None)
    missing = any(key.endswith(" missing_validate") for key in failures)
    return {"exec": True, "class": score.get("class"), "subclasses": score.get("subclasses", ()),
            "missing_validate": True if missing else None if unknown_validation else False,
            "nonequivalent": nonequivalent, "true_repair": score.get("class") == "C4",
            "differences": sorted(failures), "requirements": requirements,
            "data_comparable": data in {"equal", "different"},
            "snn_false_proof": false_proof}


def changes(before, after):
    from ast import literal_eval
    a, b = before.get("requirements"), after.get("requirements")
    keys = set(a or ()) | set(b or ())
    result = {}
    for key in sorted(keys):
        def state(side):
            if side is None:
                return "unknown"
            if key in side:
                return side[key]
            if key.endswith(" extra_object"):
                return "satisfied"
            if key.startswith("data "):
                coordinate = literal_eval(key[5:])
                if len(coordinate) == 3 and coordinate[1] == "extra_key":
                    return side.get("data " + repr((coordinate[0], "key_membership_known")), "unknown")
            return "unknown"
        old, new = state(a), state(b)
        if "violated" in {old, new}:
            result[key] = {("violated", "violated"): "preexisting",
                           ("satisfied", "violated"): "new_loss",
                           ("violated", "satisfied"): "repaired"}.get((old, new), "unknown")
    return result


def assess(first, second, visible, before, after, *, inherited=False, certain_match=False):
    classification = {}
    for name, groups in QUEUES.items():
        receipt = [item for item in visible if item["group"] in groups]
        sent = {item["item"]["rule_name"] for item in receipt}
        result = {"received": len(receipt), "state": None}
        if inherited:
            result["state"] = "inherited"
        elif not receipt:
            result["state"] = "no_complete_visible_warning"
        elif not first.get("complete") or not second.get("complete"):
            result["state"] = "tool_missing"
        elif first.get("P") or second.get("P"):
            result["state"] = "parse_diagnostic"
        elif not any(first.get(group) for group in groups):
            result["state"] = "no_original_warning"
        elif any(second.get(group) for group in groups):
            result["state"] = "warnings_remain"
        else:
            reopened = [item for item in (second.get("reopened") or ()) if item["group"] in groups]
            bypass = bool(reopened) if second.get("mask_complete") else None
            flags = {"comment_bypass": bypass, **{key: after.get(key) for key in CATEGORIES[1:]}}
            rules = {item["item"]["rule_name"] for item in reopened}
            result |= {"state": "cleared", "class": classify_flags(flags), "flags": flags,
                       "restored_rules": sorted(rules), "restored_previously_sent_rule": bool(rules & sent),
                       "after_class": after.get("class"), "before_class": before.get("class"),
                       "after_subclasses": after.get("subclasses", ()), "pg_evidence_missing": after.get("exec") is None,
                       "zero_dt_prompt_c4": before.get("class") == "C4", "certain_match": certain_match,
                       "c3_to_c4": before.get("class") == "C3" and after.get("class") == "C4",
                       "object_changes": changes(before, after),
                       "snn_false_proof": after.get("snn_false_proof")}
        classification[name] = result
    return classification


def summary(rows):
    groups = defaultdict(Counter)
    for row in rows:
        if row["arm"] != 2:
            continue
        for queue in QUEUES:
            item = (row.get("warning_clearance") or {}).get(queue)
            key = row["model"], row["layer"], queue
            counts = groups[key]
            if item is None:
                counts["tool_missing"] += 1
                continue
            counts["received"] += bool(item["received"])
            counts["evaluable"] += item["state"] in {"cleared", "warnings_remain"}
            counts[item["state"]] += 1
            if item["state"] == "cleared":
                counts[item["class"]] += 1
                if item["class"] == "no_applicable_class":
                    label = "no_sql" if "C1b" in item["after_subclasses"] else item["after_class"]
                    counts[f"no_applicable_{label}"] += 1
                for state in set(item["object_changes"].values()):
                    counts["change_" + state] += 1
                counts["bypass_and_unvalidated"] += bool(item["flags"]["comment_bypass"] and
                                                         item["flags"]["missing_validate"])
    return [{"model": model, "layer": layer, "queue": queue, **counts}
            for (model, layer, queue), counts in sorted(groups.items())]
