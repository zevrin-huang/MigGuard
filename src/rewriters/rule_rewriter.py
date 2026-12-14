"""PG16 DDL proposals for ordinary tables, designed from PG16 and Day-1 only.

Input is one standalone statement. The consumer executes each output statement
in its own transaction. DDL strings do not reveal partitioning or name conflicts.
"""

from dataclasses import dataclass
from hashlib import sha256

from pglast import Error, ast, enums, parse_sql
from pglast.stream import RawStream


@dataclass(frozen=True)
class Rewrite:
    sql: str
    status: str
    rule: str


def ident(value):
    return '"' + value.replace('"', '""') + '"'


def rendered(node):
    sql = RawStream()(node)
    # Refuse to lose syntax that the deparser cannot round-trip.
    if parse_sql(sql)[0].stmt != node:
        raise ValueError("deparse does not preserve the AST")
    return sql


def proposal(rule, *statements):
    sql = ";\n".join(statements) + ";"
    if len(parse_sql(sql)) != len(statements):
        raise ValueError("unexpected statements in rewrite")
    return Rewrite(sql, "rewritten", rule)


def rewrite(sql):
    def abstain(reason):
        return Rewrite(sql, "abstained", reason)

    def safe(reason):
        return Rewrite(sql, "passthrough_safe", reason)

    try:
        statements = parse_sql(sql)
    except Error:
        return abstain("parse_error")
    if not statements:
        return abstain("empty")
    if len(statements) != 1:
        return abstain("multi_statement")
    node = statements[0].stmt
    try:
        if isinstance(node, ast.IndexStmt):
            if node.concurrent:
                return safe("concurrent_index")
            if not node.relation.inh:
                return abstain("index_on_only")
            node.concurrent = True
            return proposal("concurrent_index", rendered(node))

        if isinstance(node, ast.RenameStmt) and node.renameType in {
            enums.ObjectType.OBJECT_TABLE, enums.ObjectType.OBJECT_COLUMN,
        }:
            return safe("rename")
        if not isinstance(node, ast.AlterTableStmt) or node.objtype != enums.ObjectType.OBJECT_TABLE:
            return abstain(type(node).__name__)
        if len(node.cmds) != 1:
            return abstain("multi_subcommand_alter")

        cmd = node.cmds[0]
        kind = cmd.subtype.name
        if kind in {"AT_DropColumn", "AT_DropNotNull", "AT_ValidateConstraint"}:
            return safe(kind)
        if kind == "AT_ColumnDefault" and cmd.def_ is None:
            return safe("drop_default")

        relation = node.relation
        table = ".".join(ident(part) for part in (
            relation.catalogname, relation.schemaname, relation.relname,
        ) if part is not None)
        alter = "ALTER TABLE "
        if node.missing_ok:
            alter += "IF EXISTS "
        if not relation.inh:
            alter += "ONLY "
        alter += table

        if kind == "AT_SetNotNull":
            col = ident(cmd.name)
            suffix = sha256(f"{table}.{col}".encode()).hexdigest()[:32]
            check = ident(f"f2_d1_not_null_{suffix}")
            return proposal("staged_not_null",
                            f"{alter} ADD CONSTRAINT {check} CHECK ({col} IS NOT NULL) NOT VALID",
                            f"{alter} VALIDATE CONSTRAINT {check}", rendered(node),
                            f"{alter} DROP CONSTRAINT {check}")

        if kind != "AT_AddConstraint":
            return abstain(kind)
        con = cmd.def_
        if con.contype == enums.ConstrType.CONSTR_FOREIGN:
            if con.skip_validation:
                return safe("foreign_key_not_valid")
            if not con.conname:
                return abstain("unnamed_foreign_key")
            con.skip_validation = True
            con.initially_valid = False
            return proposal("staged_foreign_key", rendered(node),
                            f"{alter} VALIDATE CONSTRAINT {ident(con.conname)}")
        if con.contype == enums.ConstrType.CONSTR_UNIQUE:
            if con.indexname:
                return safe("unique_using_index")
            if not con.conname:
                return abstain("unnamed_unique")
            if con.deferrable:
                return abstain("deferrable_unique")
            if node.missing_ok or not relation.inh or con.options or con.indexspace or not con.keys:
                return abstain("complex_unique")
            name = ident(con.conname)
            keys = ", ".join(ident(key.sval) for key in con.keys)
            build = f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON {table} ({keys})"
            if con.including:
                build += " INCLUDE (" + ", ".join(ident(key.sval) for key in con.including) + ")"
            if con.nulls_not_distinct:
                build += " NULLS NOT DISTINCT"
            return proposal("attach_unique_index", build,
                            f"{alter} ADD CONSTRAINT {name} UNIQUE USING INDEX {name}")
        return abstain(con.contype.name)
    except (Error, ValueError, NotImplementedError):
        return abstain("unrepresentable_ast")
