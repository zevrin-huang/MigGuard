"""Supported predicates for unique-index seed constraints."""


def simple_predicate(node, resolve):
    if node is None:
        return ()
    tag = node.get("@")
    if tag == "ColumnRef" and node["fields"][-1].get("@") == "String":
        return "true", resolve(node["fields"][-1]["sval"])
    if tag == "NullTest":
        child = simple_predicate(node["arg"], resolve)
        if child and child[0] == "true":
            name = node["nulltesttype"]
            if isinstance(name, dict):
                name = name["name"]
            return ("is_null" if name == "IS_NULL" else "not_null"), child[1]
    if tag == "BoolExpr":
        name = node["boolop"]
        if isinstance(name, dict):
            name = name["name"]
        children = tuple(simple_predicate(item, resolve) for item in node["args"])
        if all(children) and name in {"AND_EXPR", "OR_EXPR", "NOT_EXPR"}:
            return name, *children
    return None


def predicate_columns(predicate):
    if not predicate:
        return set()
    if predicate[0] in {"true", "is_null", "not_null"}:
        return {predicate[1]}
    return set().union(*(predicate_columns(child) for child in predicate[1:]))


def predicate_result(predicate, row):
    if not predicate:
        return True
    kind, *args = predicate
    if kind == "true":
        return row.get(args[0])
    if kind == "is_null":
        return row.get(args[0]) is None
    if kind == "not_null":
        return row.get(args[0]) is not None
    values = [predicate_result(child, row) for child in args]
    if kind == "NOT_EXPR":
        return None if values[0] is None else not values[0]
    definitive = kind == "OR_EXPR"
    return definitive if definitive in values else None if None in values else not definitive
