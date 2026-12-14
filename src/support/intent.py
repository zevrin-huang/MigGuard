"""V5 provenance, selected pre-state DDL and shared terminal facts."""

from dataclasses import dataclass
from hashlib import sha256
from collections import Counter
import re

from prompts import (FinalProperty, NameFact, IntentChange, PromptPair, PromptError, operation_source,
                     render_final_properties, terminal_properties)
from protocol import parse, strings, enum


ALLOWED_DJANGO_OPERATIONS = frozenset("""
    AddField AlterField RemoveField RenameField AddIndex RemoveIndex RenameIndex
    AddConstraint RemoveConstraint AlterUniqueTogether AlterIndexTogether
    CreateModel DeleteModel RenameModel AlterModelTable
""".split())
SQL_SHAPE = re.compile(r"\b(?:ALTER|CREATE|DROP|TRUNCATE|UPDATE|INSERT|DELETE|COMMENT|GRANT|REVOKE|LOCK)\b",
                       re.IGNORECASE | re.ASCII)


def sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return sha256(data).hexdigest()


def has_inline_sql(value):
    if not SQL_SHAPE.search(value):
        return False
    from pglast import Error
    try:
        statements = parse(value)
    except Error:
        return False
    return any(type(item.node).__name__.endswith("Stmt") for item in statements)


def relation(value):
    return (value.get("schemaname") or "public", value["relname"]) if value else None


def selected_ddl(text, targets, foreign_only):
    """Select existing objects from the fixed no-owner, no-privilege schema dump."""
    clean = "\n".join(line for line in text.splitlines()
                      if not line.startswith(("--", "\\restrict ", "\\unrestrict ")))
    out = []
    for item in parse(clean):
        cell = item.node()
        tag = cell["@"]
        obj = relation(cell.get("relation"))
        if obj not in targets and obj not in foreign_only:
            continue
        if tag == "CreateStmt":
            out.append(item.sql.strip() + ";")
        elif tag == "AlterTableStmt":
            constraints = [cmd.get("def_") for cmd in cell.get("cmds") or ()
                           if enum(cmd.get("subtype")) == "AT_AddConstraint"]
            if obj in targets and any(con.get("skip_validation") for con in constraints if con):
                raise PromptError("V5 pre-state target already has an unvalidated constraint")
            if obj in targets or (constraints and all(
                enum(con.get("contype")) in {"CONSTR_PRIMARY", "CONSTR_UNIQUE"} for con in constraints
            )):
                out.append(item.sql.strip() + ";")
        elif tag == "IndexStmt" and obj in targets:
            out.append(item.sql.strip() + ";")
    if not out:
        raise PromptError("V5 no usable target table definition")
    return "\n\n".join(out)


@dataclass(frozen=True)
class LogicalItem:
    key: tuple[str, ...]
    kind: str
    name: str
    description: str
    definition_key: tuple
    actions: tuple[str, ...]
    opclasses: tuple[tuple[int, str], ...] = ()
    column_default: str | None = None
    foreign: tuple | None = None


def intent_changes(before, after, touched, rename=()):
    renamed = dict(rename)
    old = {item.key: item for item in before}
    new = {item.key: item for item in after}
    properties, names, changes = [], [], []
    for key in sorted(touched, key=lambda parts: tuple(part.encode("utf-8") for part in parts)):
        if key in renamed:
            target = renamed[key]
            if key not in old or target not in new:
                raise PromptError("V5 unvalidated rename identity")
            changed = new[target]
            changes.append(IntentChange(target, "Rename", old[key].description + " to " +
                                        changed.description, changed.actions))
        elif key not in new and key in old:
            changes.append(IntentChange(key, "Remove", old[key].description, old[key].actions))
            continue
        elif key not in new:
            raise PromptError("V5 missing touched object")
        else:
            changed = new[key]
            command = "Set" if key in old and changed.kind == "column" else (
                "Replace" if key in old else "Add"
            )
            if key not in old or changed.definition_key != old[key].definition_key:
                changes.append(IntentChange(changed.key, command, changed.description, changed.actions))
        if changed.kind == "column":
            properties.append(FinalProperty(changed.key, "default", changed.column_default))
        elif changed.foreign is not None:
            timing, target, columns, target_columns = changed.foreign
            properties.append(FinalProperty(changed.key, "fk", timing, target, columns, target_columns))
    prior_defs = Counter((item.kind, item.definition_key) for item in before)
    for item in after:
        if item.kind not in {"index", "unique constraint", "foreign key constraint", "check constraint"}:
            continue
        signature = item.kind, item.definition_key
        if prior_defs[signature]:
            prior_defs[signature] -= 1
        else:
            names.append(NameFact(item.kind, item.name, item.opclasses))
    return tuple(changes), terminal_properties(properties), tuple(names)


def prompt_pair(*, dump, target_tables, foreign_only, repository, source_path, source, django_version,
                ordinal, runtime_types, mapping, before, after, touched, rename,
                independently_resolved_properties):
    operation = operation_source(source, ordinal - 1, runtime_types, ALLOWED_DJANGO_OPERATIONS,
                                 has_inline_sql)
    schema = selected_ddl(dump, target_tables, foreign_only)
    changes, properties, names = intent_changes(before, after, touched, rename)
    provenance = {"ddl": sha(schema), "operation_source": sha(operation), "source": sha(source),
                  "mapping": sha(mapping), "properties": sha(render_final_properties(properties))}
    pair = PromptPair(schema, repository, source_path, django_version, operation, mapping, names,
                      changes, properties, tuple(independently_resolved_properties), provenance)
    pair.render("P", 1)
    pair.render("T", 1)
    return pair
