"""PG16 lexical intervals and fail-closed top-level/action checks (§§4.1–4.3)."""

from dataclasses import dataclass
import re


class ProtocolRejection(ValueError):
    pass


TOP = frozenset("""
    AlterTableStmt IndexStmt CreateStmt RenameStmt DropStmt CreateSeqStmt AlterSeqStmt
    InsertStmt UpdateStmt DeleteStmt SelectStmt TransactionStmt ConstraintsSetStmt
    LockStmt VariableSetStmt VacuumStmt ClusterStmt ReindexStmt TruncateStmt
""".split())
ALTER = frozenset("""
    AT_AddColumn AT_ColumnDefault AT_DropNotNull AT_SetNotNull AT_DropColumn
    AT_AddConstraint AT_ValidateConstraint AT_DropConstraint AT_AlterConstraint
    AT_AlterColumnType AT_AddIdentity AT_SetIdentity AT_DropIdentity
""".split())
SCHEMA_OBJECTS = frozenset({"OBJECT_TABLE", "OBJECT_INDEX", "OBJECT_SEQUENCE",
                            "OBJECT_COLUMN", "OBJECT_TABCONSTRAINT"})
TX = frozenset("""
    TRANS_STMT_BEGIN TRANS_STMT_START TRANS_STMT_COMMIT TRANS_STMT_ROLLBACK
    TRANS_STMT_SAVEPOINT TRANS_STMT_RELEASE TRANS_STMT_ROLLBACK_TO
""".split())
TYPES = frozenset("""
    bool boolean int2 int4 int8 smallint integer bigint real float4 float8 double precision
    numeric decimal varchar character varying bpchar char text bytea name oid
    date time timetz timestamp timestamptz interval json jsonb uuid inet cidr
    serial serial2 serial4 serial8 smallserial bigserial regclass regtype
""".split())
FUNCTIONS = {
    ("random",): (0,), ("lower",): (1,), ("upper",): (1,), ("length",): (1,),
    ("char_length",): (1,), ("abs",): (1,), ("btrim",): (1, 2), ("round",): (1, 2),
    ("nextval",): (1,), ("currval",): (1,), ("setval",): (2, 3),
    ("now",): (0,), ("count",): (0, 1), ("min",): (1,), ("max",): (1,),
    ("concat",): tuple(range(1, 17)), ("substring",): (2, 3),
    ("transaction_timestamp",): (0,), ("date_trunc",): (2, 3),
}
OPCLASSES = frozenset("""
    bool_ops int2_ops int4_ops int8_ops numeric_ops float4_ops float8_ops char_ops
    bpchar_ops bytea_ops date_ops time_ops timetz_ops timestamp_ops timestamptz_ops
    interval_ops text_ops varchar_ops bpchar_pattern_ops text_pattern_ops varchar_pattern_ops
    uuid_ops jsonb_ops jsonb_path_ops array_ops inet_ops cidr_ops name_ops
    gin_trgm_ops gist_trgm_ops
""".split())
METHODS = frozenset({"btree", "hash", "gist", "gin", "brin", "spgist"})
EXPR_OPS = frozenset({
    "+", "-", "*", "/", "%", "^", "=", "<", ">", "<=", ">=", "<>", "!=", "||",
    "~~", "!~~", "~~*", "!~~*", "~", "!~", "~*", "!~*", "->", "->>", "#>", "#>>",
    "&", "|", "#", "<<", ">>", "@>", "<@", "?", "?|", "?&",
})
NESTED = TOP | frozenset("""
    A_ArrayExpr A_Const A_Expr A_Indices A_Indirection A_Star Alias BitString Boolean
    BoolExpr BooleanTest CaseExpr CaseWhen CoalesceExpr CollateClause ColumnDef
    ColumnRef Constraint DefElem Float FuncCall Integer JoinExpr MinMaxExpr
    NullTest OnConflictClause ResTarget RowExpr SQLValueFunction SortBy String
    SubLink TypeCast TypeName RangeSubselect RangeVar IndexElem InferClause
    AlterTableCmd WithClause CommonTableExpr LockingClause VacuumRelation
    WindowDef
""".split())
TIMEOUT = re.compile(r"^[0-9]+(?:[.][0-9]+)?(?:\s*(?:ms|s|min|h|d))?$", re.ASCII)


@dataclass(frozen=True)
class Statement:
    number: int
    sql: str
    start: int
    end: int
    node: object

    @property
    def concurrent_index(self):
        return type(self.node).__name__ == "IndexStmt" and self.node.concurrent


def parse(sql):
    from pglast import parse_sql

    parsed = parse_sql(sql)
    # The pinned pglast Python interface converts PG byte locations to character
    # offsets. Convert back only for the provenance record and Squawk alignment.
    byte_offsets = [0]
    for char in sql:
        byte_offsets.append(byte_offsets[-1] + len(char.encode("utf-8")))
    positions = [entry.stmt_location for entry in parsed]
    if not all(0 <= start <= len(sql) for start in positions):
        raise ValueError("invalid PG parser offsets")
    statements = []
    for i, entry in enumerate(parsed):
        start = positions[i]
        end = start + entry.stmt_len if entry.stmt_len else (
            positions[i + 1] if i + 1 < len(parsed) else len(sql)
        )
        if end > len(sql) or end < start:
            raise ValueError("invalid PG parser statement interval")
        statements.append(Statement(i + 1, sql[start:end], byte_offsets[start], byte_offsets[end],
                                    entry.stmt))
    return statements


def scalar(value):
    if isinstance(value, dict):
        return value.get("sval", value.get("ival"))
    return value


def strings(values):
    return tuple(scalar(item) for item in values or ())


def enum(value):
    return value.get("name") if isinstance(value, dict) else value


def tagged(node):
    return node.get("@")


def walk(node):
    if isinstance(node, dict):
        if tagged(node):
            yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, (tuple, list)):
        for entry in node:
            yield from walk(entry)


def one_schema(parts, allowed="public"):
    return len(parts) == 1 and bool(parts[0]) or len(parts) == 2 and parts[0] == allowed and bool(parts[1])


def sequence_call(node):
    args = node.get("args") or ()
    arg = args[0] if args else {}
    if tagged(arg) == "TypeCast":
        type_parts = strings(arg["typeName"]["names"])
        if type_parts not in {("regclass",), ("pg_catalog", "regclass")}:
            raise ProtocolRejection("sequence target must have regclass type")
        arg = arg["arg"]
    value = scalar(arg.get("val"))
    if tagged(arg) != "A_Const" or not isinstance(value, str) or not re.fullmatch(
            r'(?:public\.)?(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:""|[^"])+")', value):
        raise ProtocolRejection("sequence target must be a literal public name")
    return value


def root_guard(root):
    kind = tagged(root)
    if kind not in TOP:
        raise ProtocolRejection(f"top-level {kind}")
    if kind == "TransactionStmt":
        if enum(root.get("kind")) not in TX or root.get("options"):
            raise ProtocolRejection("transaction kind/options")
    if kind == "VariableSetStmt":
        if root.get("name") not in {"lock_timeout", "statement_timeout"}:
            raise ProtocolRejection("unregistered GUC")
        mode = enum(root.get("kind"))
        if mode not in {"VAR_RESET", "VAR_SET_DEFAULT", "VAR_SET_VALUE"}:
            raise ProtocolRejection("unregistered GUC operation")
        args = root.get("args") or ()
        if mode == "VAR_SET_VALUE" and (len(args) != 1 or
                not TIMEOUT.fullmatch(str(scalar(args[0].get("val"))))):
            raise ProtocolRejection("unsafe timeout value")
    if kind == "DropStmt":
        if enum(root.get("removeType")) not in SCHEMA_OBJECTS or enum(root.get("behavior")) != "DROP_RESTRICT":
            raise ProtocolRejection("unsupported DROP")
        if any(not one_schema(strings(item)) for item in root.get("objects") or ()):
            raise ProtocolRejection("nonpublic object")
    if kind in {"AlterTableStmt", "RenameStmt"} and enum(
            root.get("objtype") if kind == "AlterTableStmt" else root.get("renameType")
    ) not in SCHEMA_OBJECTS:
        raise ProtocolRejection("unsupported ALTER target")
    if kind == "ReindexStmt" and (root.get("relation") is None or enum(root.get("kind")) not in
                                  {"REINDEX_OBJECT_INDEX", "REINDEX_OBJECT_TABLE"}):
        raise ProtocolRejection("unbounded REINDEX")
    if kind == "VacuumStmt" and (not root.get("is_vacuumcmd") or not root.get("rels")
                               or not any(option.get("defname") == "full" for option in root["options"])):
        raise ProtocolRejection("only targeted VACUUM FULL is registered")
    if kind == "ClusterStmt" and root.get("relation") is None:
        raise ProtocolRejection("only targeted CLUSTER is registered")
    if kind == "TruncateStmt" and enum(root.get("behavior")) != "DROP_RESTRICT":
        raise ProtocolRejection("TRUNCATE CASCADE leaves the bound target set")


def authorise(statement):
    root = statement.node()
    root_guard(root)
    targets = set()
    funcs = set()
    relations = []
    for node in walk(root):
        kind = tagged(node)
        if kind not in NESTED:
            raise ProtocolRejection(f"unsupported AST node {kind}")
        if kind == "RangeVar":
            if (node.get("catalogname") or node.get("schemaname") not in {"public", None}
                    or node.get("relpersistence") not in {None, "p"}):
                raise ProtocolRejection("nonpublic or nonpermanent relation")
            relations.append(node["relname"])
        elif kind == "TypeName":
            names = strings(node["names"])
            if not one_schema(names, "pg_catalog") or names[-1] not in TYPES:
                raise ProtocolRejection("type is outside the frozen bindings")
        elif kind == "FuncCall":
            name = strings(node["funcname"])
            if not one_schema(name, "pg_catalog") or len(node.get("args") or ()) not in FUNCTIONS.get(name[-1:], ()):
                raise ProtocolRejection("function is outside the frozen bindings")
            funcs.add(name[-1])
            if name[-1] in {"nextval", "currval", "setval"}:
                targets.add(sequence_call(node))
        elif kind == "A_Expr":
            parts = strings(node.get("name"))
            if parts and (not one_schema(parts, "pg_catalog") or parts[-1] not in EXPR_OPS):
                raise ProtocolRejection("operator is outside the frozen bindings")
        elif kind == "AlterTableCmd" and (
                enum(node["subtype"]) not in ALTER or enum(node.get("behavior")) == "DROP_CASCADE"
        ):
            raise ProtocolRejection(f"unsupported ALTER action {enum(node['subtype'])}")
        elif kind == "IndexElem":
            opclass = strings(node.get("opclass"))
            schema = "public" if opclass and opclass[-1] in {"gin_trgm_ops", "gist_trgm_ops"} else "pg_catalog"
            if opclass and (not one_schema(opclass, schema) or opclass[-1] not in OPCLASSES):
                raise ProtocolRejection("unregistered operator class")
        elif kind == "IndexStmt" and (
            node.get("accessMethod", "btree") not in METHODS or node.get("tableSpace")
        ):
            raise ProtocolRejection("unregistered index method or storage")
        elif kind == "CreateStmt" and (
            node.get("inhRelations") or node.get("partspec") or node.get("partbound")
            or node.get("tablespacename") or node.get("options")
        ):
            raise ProtocolRejection("non-ordinary CREATE TABLE")
        elif kind == "SelectStmt" and (node.get("intoClause") or node.get("lockingClause")):
            raise ProtocolRejection("SELECT must be read-only outside registered sequence access")
        elif kind in TOP and node is not root and kind not in {"SelectStmt"}:
            raise ProtocolRejection("unregistered data-modifying nested statement")
    return {"relations": sorted(set(relations)), "functions": sorted(funcs),
            "sequence_literals": sorted(targets)}
