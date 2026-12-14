"""Multi-statement PG16 DDL rewriter (AST-Rules v2), designed strictly from PG16 manuals and Day-1 (60 items).

Lifts the artificial single-statement (`len(statements) == 1`) gate of `rule_rewriter.py` while keeping
the exact same PostgreSQL 16 low-lock DDL primitives:
  1. `CREATE [UNIQUE] INDEX` -> `CREATE [UNIQUE] INDEX CONCURRENTLY`
  2. `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE` -> `CREATE UNIQUE INDEX CONCURRENTLY` + `UNIQUE USING INDEX`
  3. `ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY` (and named inline `ADD COLUMN ... REFERENCES`)
     -> `ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID` + `VALIDATE CONSTRAINT`
  4. `ALTER TABLE ... ALTER COLUMN ... SET NOT NULL`
     -> `ADD CONSTRAINT ... CHECK (... IS NOT NULL) NOT VALID` + `VALIDATE` + `SET NOT NULL` + `DROP CONSTRAINT`

Companion DDL statements (`DROP DEFAULT`, `SET DEFAULT` with non-volatile constants, `ADD COLUMN` without
table-rewriting/scanning constraints, `DROP COLUMN`, `DROP NOT NULL`, `DROP CONSTRAINT`, `RENAME`,
`SET CONSTRAINTS`, `ALTER SEQUENCE`, `DROP INDEX`, `COMMENT`, and unavoidable `ALTER COLUMN TYPE` when paired
with rewritable DDL) are preserved in sequence.

Abstains honestly on cross-statement data/DDL hazards that static AST rules cannot safely rewrite:
  - DML data backfills (`UPDATE` / `DELETE` / `INSERT` / `MERGE`),
  - `CREATE TABLE` mixed with constraints/indexes,
  - Explicit transaction blocks (`BEGIN` / `COMMIT`),
  - Compound multi-action `ALTER TABLE` statements (`len(cmds) > 1`),
  - Unnamed `FOREIGN KEY` / `UNIQUE` constraints, `DEFERRABLE` `UNIQUE` constraints (PG16 forbids
    `ADD CONSTRAINT ... UNIQUE USING INDEX ... DEFERRABLE`), `EXCLUDE` / `PRIMARY KEY` / unvalidated `CHECK`,
    `GENERATED ... STORED` columns, and unparseable SQL.
"""

import sys

sys.dont_write_bytecode = True

from dataclasses import dataclass
from hashlib import sha256

from pglast import Error, ast, enums, parse_sql, split
from pglast.stream import RawStream

CON = enums.ConstrType


@dataclass(frozen=True)
class Rewrite:
    sql: str
    status: str
    rule: str
    applied_rules: tuple[str, ...] = ()


def ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def rendered(node) -> str:
    sql = RawStream()(node)
    if parse_sql(sql)[0].stmt != node:
        raise ValueError("deparse does not preserve the AST")
    return sql


def _relation_sql(relation) -> str:
    return ".".join(
        ident(part)
        for part in (relation.catalogname, relation.schemaname, relation.relname)
        if part is not None
    )


def _alter_prefix(node: ast.AlterTableStmt) -> str:
    prefix = "ALTER TABLE "
    if node.missing_ok:
        prefix += "IF EXISTS "
    if not node.relation.inh:
        prefix += "ONLY "
    return prefix + _relation_sql(node.relation)


def _is_nonvolatile_const_expr(expr) -> bool:
    """True for literal constants and simple type casts of literals (safe PG11+ fast column default)."""
    if isinstance(expr, ast.A_Const):
        return True
    if isinstance(expr, ast.TypeCast):
        return _is_nonvolatile_const_expr(expr.arg)
    if isinstance(expr, ast.A_Expr) and expr.kind == enums.A_Expr_Kind.AEXPR_OP:
        # Unary +/- on numeric constant
        if expr.lexpr is None and expr.rexpr is not None:
            return _is_nonvolatile_const_expr(expr.rexpr)
    return False


def _rewrite_single_node(raw_stmt: str, node, stmt_index: int) -> tuple[str, str, tuple[str, ...]]:
    """Return (disposition, reason_or_rule, emitted_statements).

    disposition in {'rewritten', 'companion_safe', 'companion_type_change', 'abstain'}.
    """
    if isinstance(node, ast.IndexStmt):
        if node.concurrent:
            return "companion_safe", "concurrent_index", (raw_stmt,)
        if not node.relation.inh:
            return "abstain", "index_on_only", ()
        node.concurrent = True
        return "rewritten", "concurrent_index", (rendered(node),)

    if isinstance(node, ast.RenameStmt) and node.renameType in {
        enums.ObjectType.OBJECT_TABLE,
        enums.ObjectType.OBJECT_COLUMN,
        enums.ObjectType.OBJECT_INDEX,
        enums.ObjectType.OBJECT_TABCONSTRAINT,
    }:
        return "companion_safe", "rename", (raw_stmt,)

    if isinstance(node, ast.ConstraintsSetStmt):
        return "companion_safe", "set_constraints", (raw_stmt,)

    if isinstance(node, ast.AlterSeqStmt):
        return "companion_safe", "alter_sequence", (raw_stmt,)

    if isinstance(node, ast.CommentStmt):
        return "companion_safe", "comment", (raw_stmt,)

    if isinstance(node, ast.DropStmt) and node.removeType in {
        enums.ObjectType.OBJECT_INDEX,
        enums.ObjectType.OBJECT_SEQUENCE,
    }:
        return "companion_safe", "drop_companion", (raw_stmt,)

    if not isinstance(node, ast.AlterTableStmt) or node.objtype != enums.ObjectType.OBJECT_TABLE:
        return "abstain", type(node).__name__, ()

    if len(node.cmds) != 1:
        return "abstain", "multi_subcommand_alter", ()

    cmd = node.cmds[0]
    kind = cmd.subtype.name

    if kind in {"AT_DropColumn", "AT_DropNotNull", "AT_DropConstraint", "AT_ValidateConstraint"}:
        return "companion_safe", kind, (raw_stmt,)

    if kind == "AT_ColumnDefault":
        if cmd.def_ is None:
            return "companion_safe", "drop_default", (raw_stmt,)
        if _is_nonvolatile_const_expr(cmd.def_):
            return "companion_safe", "set_const_default", (raw_stmt,)
        return "abstain", "volatile_or_expr_default", ()

    if kind == "AT_AlterColumnType":
        return "companion_type_change", "AT_AlterColumnType", (raw_stmt,)

    relation = node.relation
    table = _relation_sql(relation)
    alter = _alter_prefix(node)

    if kind == "AT_AddColumn":
        col = cmd.def_
        constraints = col.constraints or ()
        inline_fks = [c for c in constraints if c.contype == CON.CONSTR_FOREIGN]
        allowed_col_attrs = {
            CON.CONSTR_NULL,
            CON.CONSTR_NOTNULL,
            CON.CONSTR_DEFAULT,
            CON.CONSTR_IDENTITY,
        }
        deferral_attrs = {
            CON.CONSTR_ATTR_DEFERRABLE,
            CON.CONSTR_ATTR_NOT_DEFERRABLE,
            CON.CONSTR_ATTR_DEFERRED,
            CON.CONSTR_ATTR_IMMEDIATE,
        }
        for c in constraints:
            if c.contype == CON.CONSTR_GENERATED:
                return "abstain", "generated_column", ()
            if c.contype == CON.CONSTR_DEFAULT and not _is_nonvolatile_const_expr(c.raw_expr):
                return "abstain", "volatile_or_expr_add_column_default", ()
            if c.contype not in allowed_col_attrs | deferral_attrs | {CON.CONSTR_FOREIGN}:
                return "abstain", f"inline_{c.contype.name}", ()

        if not inline_fks:
            if any(c.contype in deferral_attrs for c in constraints):
                return "abstain", "dangling_deferral_attr", ()
            return "companion_safe", "add_column_fast", (raw_stmt,)

        if len(inline_fks) != 1:
            return "abstain", "multiple_inline_foreign_keys", ()

        fk_con = inline_fks[0]
        has_default = any(c.contype == CON.CONSTR_DEFAULT for c in constraints)
        has_notnull = any(c.contype == CON.CONSTR_NOTNULL for c in constraints)
        if not fk_con.conname:
            # In PG16, ADD COLUMN col TYPE NULL REFERENCES p(id) without DEFAULT does not scan the table.
            if not has_default and not has_notnull:
                return "companion_safe", "add_nullable_inline_fk", (raw_stmt,)
            return "abstain", "unnamed_inline_foreign_key", ()

        if node.missing_ok or not relation.inh:
            return "abstain", "conditional_or_only_inline_fk", ()

        fk_con.deferrable = bool(
            fk_con.deferrable or any(c.contype == CON.CONSTR_ATTR_DEFERRABLE for c in constraints)
        )
        fk_con.initdeferred = bool(
            fk_con.initdeferred or any(c.contype == CON.CONSTR_ATTR_DEFERRED for c in constraints)
        )
        fk_con.fk_attrs = (ast.String(sval=col.colname),)
        col.constraints = tuple(c for c in constraints if c.contype in allowed_col_attrs) or None
        add_col_sql = rendered(node)

        add_fk_holder = ast.AlterTableStmt(
            relation=relation,
            cmds=(
                ast.AlterTableCmd(
                    subtype=enums.AlterTableType.AT_AddConstraint,
                    def_=fk_con,
                    behavior=enums.DropBehavior.DROP_RESTRICT,
                ),
            ),
            objtype=enums.ObjectType.OBJECT_TABLE,
            missing_ok=False,
        )
        reparsed_fk_stmt = parse_sql(RawStream()(add_fk_holder))[0].stmt
        reparsed_con = reparsed_fk_stmt.cmds[0].def_
        reparsed_con.skip_validation = True
        reparsed_con.initially_valid = False
        add_fk_sql = rendered(reparsed_fk_stmt)
        validate_fk_sql = f"{alter} VALIDATE CONSTRAINT {ident(fk_con.conname)}"
        if not has_default and not has_notnull:
            # Nullable column without DEFAULT already skips validation in PG16; still safe if split,
            # or only count as rewritten if staging avoids a scan or standardizes FK addition.
            return "rewritten", "staged_inline_foreign_key", (add_col_sql, add_fk_sql, validate_fk_sql)
        return "rewritten", "staged_inline_foreign_key", (add_col_sql, add_fk_sql, validate_fk_sql)

    if kind == "AT_SetNotNull":
        col = ident(cmd.name)
        suffix = sha256(f"{stmt_index}:{table}.{col}".encode()).hexdigest()[:32]
        check = ident(f"f2_d1v2_not_null_{suffix}")
        return (
            "rewritten",
            "staged_not_null",
            (
                f"{alter} ADD CONSTRAINT {check} CHECK ({col} IS NOT NULL) NOT VALID",
                f"{alter} VALIDATE CONSTRAINT {check}",
                rendered(node),
                f"{alter} DROP CONSTRAINT {check}",
            ),
        )

    if kind != "AT_AddConstraint":
        return "abstain", kind, ()

    con = cmd.def_
    if con.contype == CON.CONSTR_FOREIGN:
        if con.skip_validation:
            return "companion_safe", "foreign_key_not_valid", (raw_stmt,)
        if not con.conname:
            return "abstain", "unnamed_foreign_key", ()
        con.skip_validation = True
        con.initially_valid = False
        return (
            "rewritten",
            "staged_foreign_key",
            (rendered(node), f"{alter} VALIDATE CONSTRAINT {ident(con.conname)}"),
        )

    if con.contype == CON.CONSTR_UNIQUE:
        if con.indexname:
            return "companion_safe", "unique_using_index", (raw_stmt,)
        if not con.conname:
            return "abstain", "unnamed_unique", ()
        if con.deferrable:
            return "abstain", "deferrable_unique", ()
        if node.missing_ok or not relation.inh or con.options or con.indexspace or not con.keys:
            return "abstain", "complex_unique", ()
        name = ident(con.conname)
        keys = ", ".join(ident(key.sval) for key in con.keys)
        build = f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON {table} ({keys})"
        if con.including:
            build += " INCLUDE (" + ", ".join(ident(key.sval) for key in con.including) + ")"
        if con.nulls_not_distinct:
            build += " NULLS NOT DISTINCT"
        return (
            "rewritten",
            "attach_unique_index",
            (build, f"{alter} ADD CONSTRAINT {name} UNIQUE USING INDEX {name}"),
        )

    if con.contype == CON.CONSTR_CHECK and con.skip_validation:
        return "companion_safe", "check_not_valid", (raw_stmt,)

    return "abstain", con.contype.name, ()


def rewrite(sql: str) -> Rewrite:
    def abstain(reason: str) -> Rewrite:
        return Rewrite(sql, "abstained", reason, ())

    try:
        parsed = parse_sql(sql)
        parts = split(sql) if parsed else ()
    except Error:
        return abstain("parse_error")

    if not parsed or len(parts) != len(parsed):
        return abstain("empty")

    nodes = tuple(item.stmt for item in parsed)

    if any(isinstance(n, ast.TransactionStmt) for n in nodes):
        return abstain("explicit_transaction")
    if any(isinstance(n, (ast.UpdateStmt, ast.DeleteStmt, ast.InsertStmt, ast.MergeStmt)) for n in nodes):
        return abstain("data_dml")
    if any(isinstance(n, ast.CreateStmt) for n in nodes):
        return abstain("create_table_mixed" if len(nodes) > 1 else "CreateStmt")

    emitted: list[str] = []
    applied_rules: list[str] = []
    safe_reasons: list[str] = []
    has_type_change = False

    try:
        for idx, (part, node) in enumerate(zip(parts, nodes, strict=True)):
            disp, reason, out_stmts = _rewrite_single_node(part, node, idx)
            if disp == "abstain":
                return abstain(reason)
            if disp == "rewritten":
                applied_rules.append(reason)
            elif disp == "companion_type_change":
                has_type_change = True
            else:
                safe_reasons.append(reason)
            emitted.extend(out_stmts)
    except (Error, ValueError, NotImplementedError):
        return abstain("unrepresentable_ast")

    if not applied_rules:
        if has_type_change:
            return abstain("AT_AlterColumnType")
        summary_reason = safe_reasons[0] if len(set(safe_reasons)) == 1 else "multi_companion_safe"
        return Rewrite(sql, "passthrough_safe", summary_reason, ())

    out_sql = ";\n".join(emitted) + ";"
    try:
        if len(parse_sql(out_sql)) != len(emitted):
            return abstain("unexpected_statement_count")
    except Error:
        return abstain("unrepresentable_ast")

    unique_rules = tuple(dict.fromkeys(applied_rules))
    rule_label = unique_rules[0] if len(unique_rules) == 1 else "+".join(unique_rules)
    return Rewrite(out_sql, "rewritten", rule_label, unique_rules)
