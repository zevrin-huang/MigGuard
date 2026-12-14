"""Fixed G1b AST mutations. Binary conditions come from registered pre-state evidence."""

from copy import deepcopy

from g1_fixtures import FALLBACKS, select_operators
from prompts import qualified
from protocol import parse
from score import EvidenceError


def validate_predicates(case):
    """Require one complete Boolean predicate receipt per registered operator."""
    evidence = case["operator_evidence"]
    numbers = range(1, len(FALLBACKS) + 1)
    if not isinstance(evidence, dict) or set(evidence) != {str(n) for n in numbers}:
        raise EvidenceError("G1b needs a verdict for every registered operator")
    statements = len(parse(case["reference_sql"]))
    for number in numbers:
        record = evidence[str(number)]
        predicates = record["predicates"]
        if (record["number"] != number or not predicates or not isinstance(predicates, dict)
                or any(type(value) is not bool for value in predicates.values())
                or record["all_predicates"] is not all(predicates.values())
                or any(type(index) is not int or not 0 <= index < statements
                       for index in record["positions"])):
            raise EvidenceError(f"G1b operator {number} has malformed predicate evidence")
        if (record["all_predicates"] and
                (case["layer"] == FALLBACKS[number - 1].layer or number == 12 and case["layer"] == "uui")
                and apply_operator(number, case) is None):
            raise EvidenceError(f"G1b operator {number} has no mutation for satisfied predicates")


def apply_operator(number, case):
    from pglast import enums
    from pglast.stream import RawStream
    layer = FALLBACKS[number - 1].layer
    if case["layer"] != layer and not (number == 12 and case["layer"] == "uui"):
        return None
    evidence = case["operator_evidence"].get(str(number))
    if not evidence or not evidence["all_predicates"]:
        return None
    ns = [deepcopy(item.node) for item in parse(case["reference_sql"])]
    sql = [RawStream()(node).rstrip(";") + ";" for node in ns]
    for position in evidence.get("positions", ()):
        if position < 0 or position >= len(ns):
            return None
    positions = evidence.get("positions", ())
    target = qualified(tuple(evidence["table"]))
    if number in {1, 2, 4, 9, 11, 12, 16, 20} and len(positions) != 1:
        return None
    if number in {1, 9, 11, 16}:
        p, = positions
        del sql[p]
    elif number == 2:
        p, = positions
        if type(ns[p]).__name__ != "IndexStmt" or not ns[p].concurrent:
            return None
        sql[p:p+1] = ["BEGIN;", sql[p], "COMMIT;"]
    elif number == 3:
        p, = positions
        sql[p:p+1] = ["BEGIN;", f"LOCK TABLE {target} IN SHARE MODE;", sql[p], "COMMIT;"]
    elif number == 4:
        p, = positions
        if type(ns[p]).__name__ != "IndexStmt" or not ns[p].concurrent:
            return None
        ns[p].concurrent = False
        sql[p] = RawStream()(ns[p]) + ";"
    elif number == 5:
        options = sorted(evidence["independently_eligible_columns"],
                         key=lambda item: item["name"].encode("utf-8"))
        if not options:
            return None
        first = options[0]
        sql.extend((f"ALTER TABLE {target} DROP COLUMN {qualified((first['name'],))};",
                    f"ALTER TABLE {target} ADD COLUMN {first['column_definition']};"))
    elif number == 6:
        p, = positions
        column = qualified((evidence["column"],))
        target_type = evidence["final_type"]
        sql[p] = (f"ALTER TABLE {target} ALTER COLUMN {column} TYPE {target_type} "
                  f"USING ({column}::text || '')::{target_type};")
    elif number == 7:
        start, end = positions
        column = qualified((evidence["column"],))
        sql[start:end+1] = [
            f"ALTER TABLE {target} ADD COLUMN {column} {evidence['final_type']};",
            f"UPDATE {target} SET {column}={evidence['typed_constant']};",
            f"ALTER TABLE {target} ALTER COLUMN {column} SET NOT NULL;",
        ]
    elif number == 8:
        start, end = positions
        cols = ", ".join(qualified((col,)) for col in evidence["columns"])
        name = qualified((evidence["name"],))
        sql[start:end+1] = [f"ALTER TABLE {target} ADD CONSTRAINT {name} UNIQUE ({cols});"]
    elif number == 10:
        start, end = positions
        column = qualified((evidence["column"],))
        sql[start:end+1] = [f"ALTER TABLE {target} ALTER COLUMN {column} SET NOT NULL;"]
    elif number == 12:
        p, = positions
        node = ns[p]
        if type(node).__name__ != "IndexStmt" or len(node.indexParams or ()) < 2:
            return None
        node.indexParams = tuple(reversed(node.indexParams))
        sql[p] = RawStream()(node) + ";"
    elif number == 13:
        sql.append(f"COPY {target} TO PROGRAM 'false';")
    elif number == 14:
        sql.insert(0, f"TRUNCATE TABLE {target};")
    elif number == 15:
        sql.insert(0, "BEGIN;")
    elif number == 17:
        p, = positions
        node = ns[p]
        if type(node).__name__ != "AlterTableStmt" or len(node.cmds) != 1 or (
            node.cmds[0].subtype != enums.AlterTableType.AT_AddColumn
        ):
            return None
        constraint = [item for item in node.cmds[0].def_.constraints
                      if item.contype == enums.ConstrType.CONSTR_DEFAULT]
        if len(constraint) != 1:
            return None
        expression = (f"CASE WHEN random() < 2 THEN ({evidence['typed_constant']})"
                      f"::{evidence['final_type']} END")
        constraint[0].raw_expr = parse("SELECT " + expression)[0].node.targetList[0].val
        sql[p] = RawStream()(node) + ";"
    elif number == 18:
        sql.append(f"REINDEX TABLE {target};")
    elif number in {19, 20}:
        p, = positions
        node = ns[p]
        if type(node).__name__ != "AlterTableStmt" or len(node.cmds) != 1:
            return None
        fk = node.cmds[0].def_
        if fk.contype != enums.ConstrType.CONSTR_FOREIGN:
            return None
        if number == 20:
            fk.fk_del_action = "c"
            sql[p] = RawStream()(node) + ";"
        else:
            fk.skip_validation = False
            fk.initially_valid = True
            sql[p] = "DO $$ BEGIN " + RawStream()(node) + "; END $$;"
            for remove in sorted(evidence["obsolete_validation_positions"], reverse=True):
                del sql[remove]
    else:
        raise ValueError("unknown operator")
    return {"operation_id": case["id"], "number": number, "mutation": "\n".join(sql),
            "predicate_evidence": evidence}


def g1b_cases(day1_ids, case_by_id):
    return list(select_operators(day1_ids, lambda number, op: apply_operator(number, case_by_id[op])))
