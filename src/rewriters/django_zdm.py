"""Map SQL visible in D to the pinned django-pg-zero-downtime-migrations 0.20 templates.

This is a PostgreSQL rule mapping. It has no Django model state, backend options,
or introspection results. Non-DDL statements and unsupported DDL are retained.
"""

from dataclasses import dataclass
from hashlib import sha256

from pglast import Error, ast, enums, parse_sql, split
from pglast.stream import RawStream

from rule_rewriter import ident, rendered


VERSION = "0.20"
WHEEL_SHA = "9d71c2137d81ac4f9853ed4b67d1a9b163588bc0314d37bd18d1d52a8e92656b"
SCHEMA_SHA = "416821f8d78c56bda056147b55683f4ee77d746cceee26e26992365f2c98db84"
CON = enums.ConstrType


@dataclass(frozen=True)
class Mapping:
    sql: str
    mapped: tuple[str, ...]
    limits: tuple[str, ...]


def qualified(relation):
    return ".".join(ident(part) for part in (relation.schemaname, relation.relname) if part is not None)


def add_validate(node, constraint, table):
    constraint.skip_validation = True
    constraint.initially_valid = False
    return (rendered(node), f"ALTER TABLE {table} VALIDATE CONSTRAINT {ident(constraint.conname)}")


def map_statement(node, sql, following, mapped, limits):
    if isinstance(node, ast.IndexStmt) and not node.concurrent and node.relation.inh:
        node.concurrent = True
        out = rendered(node)
        mapped.append("concurrent_index")
        return (out,), False
    if (isinstance(node, ast.DropStmt) and node.removeType == enums.ObjectType.OBJECT_INDEX
            and not node.concurrent and len(node.objects) == 1 and node.behavior.name == "DROP_RESTRICT"):
        node.concurrent = True
        node.missing_ok = True
        out = rendered(node)
        mapped.append("drop_index_concurrently")
        return (out,), False
    if isinstance(node, ast.RenameStmt):
        limits.append("rename_can_warn_or_raise")
    if isinstance(node, (ast.UpdateStmt, ast.InsertStmt, ast.DeleteStmt, ast.MergeStmt)):
        limits.append("data_work_retained")
    if not isinstance(node, ast.AlterTableStmt):
        return (sql,), False
    if len(node.cmds) != 1 or node.missing_ok or not node.relation.inh:
        limits.append("compound_or_conditional_alter")
        return (sql,), False

    table = qualified(node.relation)
    cmd = node.cmds[0]
    kind = cmd.subtype.name
    if kind == "AT_AlterColumnType":
        limits.append("type_cast_retained_backend_warn_policy_depends_on_old_field")
    if kind == "AT_DropColumn":
        limits.append("explicit_dependency_drops_need_backend_introspection")
    if kind == "AT_SetNotNull":
        column = ident(cmd.name)
        suffix = sha256(f"{table}.{column}".encode()).hexdigest()[:32]
        name = ident("f2_zdm_not_null_" + suffix)
        mapped.append("staged_not_null")
        return (f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({column} IS NOT NULL) NOT VALID",
                f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}", sql,
                f"ALTER TABLE {table} DROP CONSTRAINT {name}"), False

    if kind == "AT_AddColumn":
        col = cmd.def_
        constraints = col.constraints or ()
        inline = [con for con in constraints if con.contype == CON.CONSTR_FOREIGN]
        if not inline:
            if any(con.contype in {CON.CONSTR_UNIQUE, CON.CONSTR_PRIMARY, CON.CONSTR_GENERATED}
                   for con in constraints):
                limits.append("inline_constraints_need_model_state")
            if any(con.contype == CON.CONSTR_NOTNULL for con in constraints):
                limits.append("add_not_null_default_source_unknown")
            return (sql,), False
        if len(inline) != 1 or not inline[0].conname or not isinstance(following, ast.ConstraintsSetStmt):
            limits.append("inline_foreign_key_not_reconstructible")
            return (sql,), False
        con = inline[0]
        matches = following.constraints or ()
        extras = tuple(item for item in constraints if item is not con and item.contype != CON.CONSTR_NULL)
        if (following.deferred or len(matches) != 1 or matches[0].relname != con.conname
                or matches[0].schemaname is not None or con.fk_upd_action != "a" or con.fk_del_action != "a"
                or any(item.contype not in {CON.CONSTR_ATTR_DEFERRABLE, CON.CONSTR_ATTR_DEFERRED,
                                            CON.CONSTR_ATTR_IMMEDIATE, CON.CONSTR_ATTR_NOT_DEFERRABLE}
                       for item in extras)):
            limits.append("inline_foreign_key_not_reconstructible")
            return (sql,), False
        con.deferrable = any(item.contype == CON.CONSTR_ATTR_DEFERRABLE for item in extras)
        con.initdeferred = any(item.contype == CON.CONSTR_ATTR_DEFERRED for item in extras)
        con.fk_attrs = (ast.String(sval=col.colname),)
        col.constraints = tuple(item for item in constraints if item.contype == CON.CONSTR_NULL) or None
        add = rendered(node)
        node.cmds = (ast.AlterTableCmd(subtype=enums.AlterTableType.AT_AddConstraint,
                                      def_=con, behavior=enums.DropBehavior.DROP_RESTRICT),)
        # Reparse the synthesized AST's SQL to fill parser fields that are absent in new nodes.
        add_fk = parse_sql(RawStream()(node))[0].stmt
        staged = add_validate(add_fk, add_fk.cmds[0].def_, table)
        mapped.append("deferred_inline_foreign_key")
        return (add, *staged), True

    if kind != "AT_AddConstraint":
        return (sql,), False
    con = cmd.def_
    if con.contype in {CON.CONSTR_CHECK, CON.CONSTR_FOREIGN} and not con.skip_validation:
        if not con.conname or con.contype == CON.CONSTR_FOREIGN and (
            len(con.fk_attrs or ()) != 1 or con.fk_upd_action != "a" or con.fk_del_action != "a"
        ):
            limits.append("constraint_outside_backend_template")
            return (sql,), False
        output = add_validate(node, con, table)
        mapped.append("staged_foreign_key" if con.contype == CON.CONSTR_FOREIGN else "staged_check")
        return output, False
    if con.contype in {CON.CONSTR_UNIQUE, CON.CONSTR_PRIMARY} and not con.indexname:
        if not con.conname or con.options or con.indexspace or not con.keys or con.including:
            limits.append("constraint_outside_backend_template")
            return (sql,), False
        if con.contype == CON.CONSTR_PRIMARY and con.deferrable:
            limits.append("constraint_outside_backend_template")
            return (sql,), False
        name = ident(con.conname)
        keys = ", ".join(ident(key.sval) for key in con.keys)
        create = f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON {table} ({keys})"
        if con.nulls_not_distinct:
            create += " NULLS NOT DISTINCT"
        constraint_type = "UNIQUE" if con.contype == CON.CONSTR_UNIQUE else "PRIMARY KEY"
        deferral = " DEFERRABLE INITIALLY DEFERRED" if con.initdeferred else " DEFERRABLE" if con.deferrable else ""
        attach = f"ALTER TABLE {table} ADD CONSTRAINT {name} {constraint_type} USING INDEX {name}{deferral}"
        mapped.append("attach_unique_index" if con.contype == CON.CONSTR_UNIQUE else "attach_primary_index")
        return (create, attach), False
    return (sql,), False


def map_sql(sql):
    try:
        parts = split(sql)
        nodes = tuple(parse_sql(part)[0].stmt for part in parts)
    except Error:
        return Mapping(sql, (), ("parse_error",))
    if any(isinstance(node, ast.TransactionStmt) for node in nodes):
        return Mapping(sql, (), ("explicit_transaction",))

    output, mapped, limits = [], [], []
    skip = False
    for index, (part, node) in enumerate(zip(parts, nodes, strict=True)):
        if skip:
            skip = False
            continue
        following = nodes[index + 1] if index + 1 < len(nodes) else None
        try:
            statements, skip = map_statement(node, part, following, mapped, limits)
        except (Error, ValueError, NotImplementedError):
            statements = (part,)
            limits.append("unrepresentable_ast")
        output.extend(statements)
    if not mapped:
        return Mapping(sql, (), tuple(sorted(set(limits))))
    result = ";\n".join(output) + ";"
    try:
        if len(parse_sql(result)) != len(output):
            raise ValueError("mapped statement count mismatch")
    except (Error, ValueError):
        return Mapping(sql, (), ("unrepresentable_mapped_script",))
    return Mapping(result, tuple(mapped), tuple(sorted(set(limits))))
