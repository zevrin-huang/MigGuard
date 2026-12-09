import sys; sys.dont_write_bytecode = True

from dataclasses import replace
from itertools import groupby
from operator import itemgetter

from guard import CODE
from feedback import FeedbackDraft
from protocol import ProtocolRejection, authorise
from quota import prepare_feedback
from squawk import blank_ignore_directives
from zero_r_oracle import column_generation_changes, excess_events

SUFFIX = "Return the complete corrected SQL in one SQL fence."
RECOVERY = "Output only the complete declarative PostgreSQL migration in one SQL fence. Omit commentary and wrappers."


class ConservativeCharMeter:
    @staticmethod
    def context_count(text, full=False):
        return (len(text) + 2) // 3

    @staticmethod
    def render_messages(messages):
        return "\n".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>" for m in messages)


def execution(run, type_heaps=()):
    err = run.first_error or {}
    if run.exec_failure == "C1e":
        return RECOVERY
    if run.exec_failure == "C1a":
        detail = err.get("message", "protocol rejection")
        at = err.get("statement_number")
        if at is None:
            for stmt in run.statements:
                try:
                    authorise(stmt)
                except ProtocolRejection:
                    at = stmt.number
                    detail = f"{type(stmt.node).__name__}: {detail}"
                    break
        tip = "Direct ALTER COLUMN TYPE is permitted for the measured unavoidable conversion." if type_heaps else ""
        return (f"[PROTOCOL] Statement #{at or '?'}: {detail[:100]}. "
                f"Use declarative SQL. Functions, triggers and DO blocks are excluded. {tip}").rstrip()
    if not err:
        if run.exec_failure == "C1d":
            return "[EXEC] The script ended with an open transaction. Close the transaction explicitly."
        return "[EXEC] No executable SQL was found."
    return (f"[EXEC] Statement #{err.get('statement_number', '?')} {err.get('sqlstate', '')}: "
            f"{str(err.get('message') or 'PostgreSQL could not execute this statement.')[:160]}")


def schema_diff(run, target):
    expected, actual = target.d.post.identities, run.post.identities
    labels = {"identity": {"": "none", "a": "ALWAYS", "d": "BY DEFAULT"},
              "generated": {"": "none", "s": "STORED"}}
    changes = column_generation_changes(run.post, target.d.post)
    for key, column in groupby(changes, key=itemgetter(0)):
        text = [f"{field.upper()}: observed {labels[field][got]}, expected {labels[field][want]}"
                for _, field, got, want in column]
        yield f"[SCHEMA_DIFF] Column {'.'.join(key[1:])} " + ". ".join(text) + "."
    actions = {"a": "NO ACTION", "c": "CASCADE", "r": "RESTRICT", "n": "SET NULL", "d": "SET DEFAULT"}
    for k, want in expected.items():
        got = actual.get(k)
        where = ".".join(k[1:])
        if k[0] == "column" and got:
            if got["default"] != want["default"]:
                if want.get("generated"):
                    yield f"[SCHEMA_DIFF] Column {where} expected GENERATED expression {want['default']}."
                elif want.get("identity"):
                    yield f"[SCHEMA_DIFF] Column {where} must retain IDENTITY with no separate DEFAULT."
                else:
                    yield f"[SCHEMA_DIFF] Column {where} has a different DEFAULT. Expected {want['default'] or 'no database default'}."
            if got["not_null"] != want["not_null"]:
                yield f"[SCHEMA_DIFF] Column {where} expected attnotnull={str(want['not_null']).lower()}."
        if k[0] != "constraint":
            continue
        def signature(ids, key, meta):
            by_oid = {v["oid"]: n[1:] for n, v in ids.items() if n[0] == "relation"}
            by_att = {(v["table_oid"], v["attnum"]): n[-1] for n, v in ids.items() if n[0] == "column"}
            return (key[1:-1], meta["contype"],
                    tuple(by_att.get((meta["table_oid"], a)) for a in meta["attnums"]),
                    by_oid.get(meta["ref_oid"]), tuple(by_att.get((meta["ref_oid"], a)) for a in meta["ref_attnums"]))
        if got is None:
            matches = [v for n, v in actual.items() if n[:3] == k[:3] and
                       signature(actual, n, v) == signature(expected, k, want)]
            got = matches[0] if len(matches) == 1 else None
        if not got:
            continue
        if got["delete"] != want["delete"]:
            yield (f"[SCHEMA_DIFF] Foreign key {where}: observed ON DELETE {actions[got['delete']]}, "
                   f"expected {actions[want['delete']]}. Preserve the target referential action.")
        if want["contype"] == "f":
            for field, label in (("update", "confupdtype"), ("deferrable", "condeferrable"),
                                 ("deferred", "condeferred")):
                if got.get(field) != want.get(field):
                    yield f"[SCHEMA_DIFF] Foreign key {where}: {label}={got[field]}, expected {want[field]}."
        if got["validated"] != want["validated"]:
            yield (f"[SCHEMA_DIFF] {where}: convalidated={str(got['validated']).lower()}, "
                   f"expected {str(want['validated']).lower()}.")


def physical(run, event):
    from pglast.enums import AlterTableType as AT
    n, table = event.statement, event.table
    heading = f"[AVOIDABLE_LOCK_SCAN] Statement #{n} {table}: "
    if event.kind == "E5":
        oid = next((oid for oid, name in run.pre.tables.items() if ".".join(name) == table), None)
        passes = {(int(r.args[1]), int(r.args[2])) for r in run.raw
                  if r.kind == "alter_action" and r.statement == n and int(r.args[0]) == oid}
        failed = any(x["statement"] == n and x["table"] == table and x["column"] == event.target
                     and x["proof"] == "failed" for x in run.physical["not_null"])
        if failed and {(0, AT.AT_DropConstraint), (6, AT.AT_SetNotNull)} <= passes:
            return heading + ("AT_PASS_DROP (cur_pass=0) preceded AT_PASS_COL_ATTRS (cur_pass=6). "
                              "The proof failed and Phase 3 scanned under AccessExclusiveLock (E5). "
                              "Keep the validated proof through SET NOT NULL and drop it in a later statement.")
    if event.kind == "E4":
        stmt = run.statements[n-1].node
        validates = {cmd.name for cmd in getattr(stmt, "cmds", ()) if cmd.subtype == AT.AT_ValidateConstraint}
        held = {lock for row in run.physical["physical"] if row["kind"] == "E4" and row["statement"] == n
                and row["table"] == table for locks in row["granted_locks"].values() for lock in locks}
        strong = sorted(held & {"AccessExclusiveLock", "ShareRowExclusiveLock"})
        if validates and strong and run.transitions[n-1][1] == "INTRANS":
            staged = False
            for i in range(n - 2, -1, -1):
                prior = run.statements[i].node
                rel = getattr(prior, "relation", None)
                if rel and (rel.schemaname or "public", rel.relname) == (stmt.relation.schemaname or "public", stmt.relation.relname):
                    staged |= any(cmd.subtype == AT.AT_AddConstraint and cmd.def_.conname in validates
                                  and cmd.def_.skip_validation for cmd in getattr(prior, "cmds", ()))
                if run.transitions[i][1] == "IDLE":
                    break
            advice = ("Commit the NOT VALID addition before validation." if staged else
                      "Release prior write-blocking locks before validation.")
            return heading + ("VALIDATE CONSTRAINT inherited " + "/".join(strong)
                              + " in an open transaction (E4). " + advice)
    facts = {"E1": "Observed excess heap replacement or clearing.", "E2": "Updated additional unchanged seed rows.",
             "E3": "Index build blocked writers. Use a concurrent build in its own transaction.",
             "E4": "Constraint verification scanned while blocking writers. Stage and validate separately.",
             "E5": "SET NOT NULL required a Phase-3 scan. Establish a validated proof first.",
             "E6": "Type validation scanned under a write-blocking lock."}
    return heading + f"{event.kind}. {facts[event.kind]}"


def synthesize(run, verdict, target, sql="", receipt="", *, observe=True):
    _, directives = blank_ignore_directives(sql.encode()) if "squawk-ignore" in sql else (None, ())
    if run.exec_failure == "C1e":
        return RECOVERY
    lines = []
    if run.exec_failure:
        type_allowance = target and (target.type_heaps or (target.probes and target.allowance))
        lines.append(execution(run, type_allowance))
    else:
        if verdict and not verdict.Q_tuple[1]:
            if not verdict.outcome.get("core"):
                lines.extend(schema_diff(run, target))
                if not lines:
                    for obj in target.d.post.catalog:
                        if not any(x.family == obj.family and x.identity == obj.identity and
                                   x.definition == obj.definition for x in run.post.catalog):
                            lines.append(f"[SCHEMA_DIFF] {obj.family} {obj.name} is missing or has a different definition.")
                            break
                    if not lines:
                        lines.append("[SCHEMA_DIFF] Remove extra durable objects to match the requested catalog.")
            if verdict.outcome.get("data") == "incomparable":
                lines.append("[DATA_DIFF] Table data could not be compared. Regenerate a compatible migration "
                             "that preserves existing keys and values.")
            elif verdict.data_diff:
                table, col, *_ = verdict.data_diff[0]
                lines.append(f"[DATA_DIFF] Seed rows differ at {'.'.join(table)} ({col}). Preserve existing values.")
        if observe:
            events = excess_events(verdict.impact) if verdict else run.events
            for e in events:
                lines.append(physical(run, e))
    if directives:
        lines.append("[LINT_DIRECTIVE] squawk-ignore is present. Suppression does not affect PostgreSQL verification.")
        if verdict and verdict.v_zero_avoid:
            return lines[-1] + " The enabled checks passed."
    lines = list(dict.fromkeys(lines))
    if not lines:
        return "Verification passed."
    # Keep the first actionable finding in each category/physical mechanism before repeating any.
    selected, seen = [], set()
    for line in lines:
        group = line.split("]")[0]
        if group == "[AVOIDABLE_LOCK_SCAN":
            group += next((k for k in ("E1","E2","E3","E4","E5","E6") if k in line), "")
        if group not in seen:
            seen.add(group)
            selected.append(line[:340])
        if len(selected) == 3:
            break
    tail = "\n".join(filter(None, (receipt[:170], SUFFIX)))
    # Leave room for all three mechanisms, separators and the fixed output instruction.
    remaining = 747 - len(tail) - len(selected)
    for i, line in enumerate(selected):
        limit = remaining // (len(selected) - i)
        selected[i] = line[:limit]
        remaining -= len(selected[i])
    return "\n".join([*selected, tail])


def negative(turn, reason):
    return f"Rejected attempt #{turn}: {' '.join(reason.split())[:125]}. Keep valid parts of the anchor."


def state_anchor(prompt, sql, feedback, *, truncated=False, receipt=""):
    meter = ConservativeCharMeter()
    fence = chr(96) * 3
    anchor = "<TRUNCATED_EMPTY_SQL>" if truncated or not sql.strip() else fence + "sql\n" + sql + "\n" + fence
    draft = feedback if isinstance(feedback, FeedbackDraft) else FeedbackDraft("", "", ("", ""), (("feedback", feedback),))
    if receipt:
        draft = replace(draft, after=draft.after + "\n" + receipt)
    return prepare_feedback(meter, prompt, anchor, draft).messages
