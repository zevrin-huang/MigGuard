"""Generate the observation-only patch against the PostgreSQL 16.15 release."""

from pathlib import Path
import argparse
import difflib
import re


HEADER = r'''
#ifndef F2OBSERVE_H
#define F2OBSERVE_H

#include "access/xact.h"
#include "access/transam.h"
#include "access/htup_details.h"
#include "catalog/pg_type_d.h"
#include "fmgr.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "storage/lock.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/rel.h"

extern unsigned long f2_statement;
extern unsigned long f2_action;
extern unsigned long f2_record;
extern bool f2_in_statement;

static inline bool
f2_enabled(void)
{
    return IsUnderPostmaster && application_name != NULL
        && strncmp(application_name, "f2-replay-", 10) == 0;
}

#define F2_LOG(kind, fmt, ...) \
    do { \
        if (f2_enabled()) \
            ereport(LOG, (errmsg_internal( \
                "F2OBS %lu %lu %lu %u %d " kind " " fmt, \
                ++f2_record, f2_statement, f2_action, \
                GetCurrentSubTransactionId(), GetCurrentTransactionNestLevel(), \
                __VA_ARGS__), errhidestmt(true), errhidecontext(true))); \
    } while (0)

static inline bool
f2_user_table(Relation relation)
{
    return RelationGetRelid(relation) >= FirstNormalObjectId
        && relation->rd_rel->relkind == RELKIND_RELATION;
}

static inline unsigned int
f2_locks(Relation relation)
{
    LOCKTAG tag;
    unsigned int result = 0;
    int mode;

    SET_LOCKTAG_RELATION(tag, relation->rd_lockInfo.lockRelId.dbId,
                        relation->rd_lockInfo.lockRelId.relId);
    for (mode = AccessShareLock; mode <= AccessExclusiveLock; mode++)
        if (LockHeldByMe(&tag, mode))
            result |= 1U << mode;
    return result;
}

static inline char *
f2_hex(const char *bytes)
{
    const char *digits = "0123456789abcdef";
    size_t size = strlen(bytes);
    char *result = palloc(size * 2 + 2);
    size_t i;

    if (!size)
    {
        result[0] = '-';
        result[1] = '\0';
        return result;
    }
    for (i = 0; i < size; i++)
    {
        unsigned char value = bytes[i];

        result[i * 2] = digits[value >> 4];
        result[i * 2 + 1] = digits[value & 15];
    }
    result[size * 2] = '\0';
    return result;
}

static inline void
f2_tuple(const char *kind, Relation relation, ItemPointer old_tid,
         ItemPointer new_tid, TransactionId xmin, HeapTuple new_tuple)
{
    if (f2_enabled() && f2_user_table(relation))
    {
        const char *setting = GetConfigOptionByName("f2observe.seed_keys", NULL, true);
        StringInfoData encoded;
        Oid rid = RelationGetRelid(relation);
        const char *cursor;

        initStringInfo(&encoded);
        for (cursor = setting; new_tuple && cursor && *cursor;)
        {
            char *end;
            Oid target = strtoul(cursor, &end, 10);
            if (*end != ':')
                break;
            if (target == rid)
            {
                TupleDesc desc = RelationGetDescr(relation);
                cursor = end + 1;
                while (*cursor && *cursor != ';')
                {
                    int attribute = strtol(cursor, &end, 10);
                    bool is_null;
                    Datum val;
                    Form_pg_attribute attr;
                    Oid output_fn;
                    bool varlena;
                    char *rendered;
                    char *hex;

                    if (attribute < 1 || attribute > desc->natts
                        || (end == cursor) || (*end && *end != '.' && *end != ';'))
                        break;
                    attr = TupleDescAttr(desc, attribute - 1);
                    val = heap_getattr(new_tuple, attribute, desc, &is_null);
                    if (encoded.len)
                        appendStringInfoChar(&encoded, ':');
                    if (is_null || attr->attisdropped)
                        appendStringInfoChar(&encoded, '!');
                    else if (attr->atttypid != INT2OID && attr->atttypid != INT4OID
                             && attr->atttypid != INT8OID && attr->atttypid != TEXTOID
                             && attr->atttypid != VARCHAROID && attr->atttypid != BPCHAROID
                             && attr->atttypid != UUIDOID && attr->atttypid != DATEOID
                             && attr->atttypid != NAMEOID && attr->atttypid != BOOLOID)
                        appendStringInfoChar(&encoded, '?');
                    else if (attr->attlen == -1 && VARATT_IS_EXTERNAL(DatumGetPointer(val)))
                        appendStringInfoChar(&encoded, '?');
                    else
                    {
                        getTypeOutputInfo(attr->atttypid, &output_fn, &varlena);
                        rendered = OidOutputFunctionCall(output_fn, val);
                        hex = f2_hex(rendered);
                        appendStringInfoString(&encoded, hex);
                        pfree(hex);
                        pfree(rendered);
                    }
                    cursor = *end == '.' ? end + 1 : end;
                }
                break;
            }
            cursor = strchr(end, ';');
            if (cursor)
                cursor++;
        }
        F2_LOG("tuple", "%s %u %u %u %u %u %u %u %s", kind,
               RelationGetRelid(relation), relation->rd_locator.relNumber,
               old_tid ? ItemPointerGetBlockNumber(old_tid) : 0,
               old_tid ? ItemPointerGetOffsetNumber(old_tid) : 0,
               new_tid ? ItemPointerGetBlockNumber(new_tid) : 0,
               new_tid ? ItemPointerGetOffsetNumber(new_tid) : 0, xmin,
               encoded.len ? encoded.data : "-");
        pfree(encoded.data);
    }
}

#endif
'''.lstrip()


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"unexpected release source anchor {old[:90]!r}")
    return text.replace(old, new, 1)


def insert_before(text, anchor, body):
    return once(text, anchor, body + anchor)


def insert_after(text, anchor, body):
    return once(text, anchor, anchor + body)


def functions(text, name, transform):
    match = re.search(r"(?m)^" + name + r"\(", text)
    if match is None:
        raise ValueError(f"missing function {name}")
    end = text.index("\n}\n", match.start()) + 2
    return text[:match.start()] + transform(text[match.start():end]) + text[end:]


def postgres(text):
    text = insert_before(text, "\nint\t\t\tlog_statement = LOGSTMT_NONE;", """
unsigned long f2_statement = 0;
unsigned long f2_action = 0;
unsigned long f2_record = 0;
bool f2_in_statement = false;
""")
    text = functions(text, "exec_simple_query", lambda body: insert_after(
        body, "\tchar\t\tmsec_str[32];\n",
        """
    if (f2_enabled())
    {
        f2_statement++;
        f2_action = 0;
        f2_in_statement = true;
        F2_LOG("statement", "%d", 1);
    }
""",
    ))
    text = functions(text, "exec_simple_query", lambda body: body[:-1] + """
    if (f2_in_statement)
    {
        F2_LOG("statement_done", "%d", 1);
        f2_in_statement = false;
    }
}""")
    return functions(text, "PostgresMain", lambda body: insert_before(
        body, "\t\tEmitErrorReport();\n", """
        if (f2_in_statement)
        {
            F2_LOG("statement_error", "%d", 1);
            f2_in_statement = false;
        }
""",
    ))


def xact(text):
    for function, kind in (
        ("StartTransaction", "start"), ("CommitTransaction", "commit"),
        ("AbortTransaction", "abort"), ("StartSubTransaction", "sub_start"),
        ("CommitSubTransaction", "sub_commit"), ("AbortSubTransaction", "sub_abort"),
    ):
        text = functions(text, function, lambda body: re.sub(
            r"\n\n(?=\t/\*|\t[A-Za-z_]+\()",  # after declarations, before implementation
            f'\n\n    F2_LOG("transaction", "%s", "{kind}");\n\n', body, count=1,
        ))
    return text


def tablecmds(text):
    text = functions(text, "ATExecCmd", lambda body: insert_before(
        body, "\tswitch (cmd->subtype)\n", """
    if (f2_enabled())
    {
        char *name = f2_hex(cmd->name ? cmd->name : "");
        f2_action++;
        F2_LOG("alter_action", "%u %d %d %s", tab->relid, cur_pass,
               (int) cmd->subtype, name);
        pfree(name);
    }

""",
    ))
    text = functions(text, "ATExecSetNotNull", not_null)
    text = functions(text, "ATRewriteTables", lambda body: insert_after(
        body, "\t\t\t\tATRewriteTable(tab, InvalidOid, lockmode);\n", """
            else
                F2_LOG("phase3_skipped", "%u", tab->relid);
""",
    ))
    text = functions(text, "ATRewriteTable", phase3)
    text = functions(text, "validateForeignKeyConstraint", lambda body: insert_before(
        body, "\tereport(DEBUG1,\n", """
    if (f2_enabled())
    {
        char *name = f2_hex(conname);
        char *definition = f2_hex(pg_get_constraintdef_command(constraintOid));

        F2_LOG("fk_history", "%u %u %u %u %u %s %s",
               RelationGetRelid(rel), RelationGetRelid(pkrel), constraintOid,
               f2_locks(rel), f2_locks(pkrel), name, definition);
        pfree(name);
        pfree(definition);
    }

""",
    ))
    return insert_after(text, '#include "utils/rel.h"\n', '#include "utils/ruleutils.h"\n') \
        if '#include "utils/ruleutils.h"' not in text else text


def not_null(body):
    body = insert_after(body, "\tObjectAddress address;\n", "\tint f2_proof = -1;\n")
    body = once(body, "!NotNullImpliedByRelConstraints(rel, (Form_pg_attribute) GETSTRUCT(tuple)))",
                "!(f2_proof = NotNullImpliedByRelConstraints(rel, (Form_pg_attribute) GETSTRUCT(tuple))))")
    body = insert_before(body, "\t\tObjectAddressSubSet(address, RelationRelationId,\n", """
        F2_LOG("not_null", "%u %d 1 %d %d",
               RelationGetRelid(rel), attnum, f2_proof, tab->verify_new_notnull);

""")
    return once(body, "\telse\n\t\taddress = InvalidObjectAddress;",
                """\telse
    {
        F2_LOG("not_null", "%u %d 0 -1 %d", RelationGetRelid(rel),
               attnum, tab->verify_new_notnull);
        address = InvalidObjectAddress;
    }""")


def phase3(body):
    body = insert_before(body, "\tif (newrel || needscan)\n", """
    if (f2_enabled() && !newrel && !needscan)
        F2_LOG("phase3_skipped", "%u", tab->relid);

""")
    body = insert_after(body, "\t\tscan = table_beginscan(oldrel, snapshot, 0, NULL);\n", """
        if (f2_enabled())
        {
            f2_action++;
            F2_LOG("phase3_open", "%u %u %d %d %u", tab->relid,
                   OIDNewHeap, tab->rewrite, tab->verify_new_notnull, f2_locks(oldrel));
            foreach(l, notnull_attrs)
                F2_LOG("phase3_attribute", "%u %d", tab->relid, lfirst_int(l) + 1);
            foreach(l, tab->constraints)
            {
                NewConstraint *con = lfirst(l);

                if (con->contype == CONSTR_CHECK)
                {
                    char *name = f2_hex(con->name);
                    char *expr = f2_hex(nodeToString(con->qual));

                    F2_LOG("check_history", "%u %u %s %s",
                          tab->relid, f2_locks(oldrel), name, expr);
                    pfree(name);
                    pfree(expr);
                }
            }
        }
""")
    return once(body, """\t\t\tif (newrel)
\t\t\t\ttable_tuple_insert(newrel, insertslot, mycid,
\t\t\t\t\t\t\t\t   ti_options, bistate);""", """\t\t\tif (newrel)
            {
                table_tuple_insert(newrel, insertslot, mycid, ti_options, bistate);
                if (f2_enabled())
                    F2_LOG("rewrite_row", "%u %u %u %u %u %u", tab->relid, OIDNewHeap,
                           ItemPointerGetBlockNumber(&oldslot->tts_tid),
                           ItemPointerGetOffsetNumber(&oldslot->tts_tid),
                           ItemPointerGetBlockNumber(&insertslot->tts_tid),
                           ItemPointerGetOffsetNumber(&insertslot->tts_tid));
            }""")


def index(text):
    if '#include "utils/ruleutils.h"' not in text:
        text = insert_after(text, '#include "utils/rel.h"\n', '#include "utils/ruleutils.h"\n')
    return functions(text, "index_build", lambda body: insert_before(
        body, "\tstats = indexRelation->rd_indam->ambuild(", """
    if (f2_enabled() && f2_user_table(heapRelation))
    {
        char *definition = f2_hex(pg_get_indexdef_string(RelationGetRelid(indexRelation)));

        F2_LOG("index_build", "%u %u %d %d %s",
               RelationGetRelid(heapRelation), RelationGetRelid(indexRelation),
               indexInfo->ii_Concurrent, isreindex, definition);
        pfree(definition);
    }

""",
    ))


def heapam(text):
    for fn, anchor, payload in (
        ("heap_insert", "\tpgstat_count_heap_insert(relation, 1);",
         '\tf2_tuple("insert", relation, NULL, &heaptup->t_self, xid, heaptup);\n'),
        ("heap_update", "\tpgstat_count_heap_update(relation, use_hot_update, newbuf != buffer);",
         '\tf2_tuple("update", relation, otid, &heaptup->t_self, xid, heaptup);\n'),
        ("heap_delete", "\tpgstat_count_heap_delete(relation);",
         '\tf2_tuple("delete", relation, tid, NULL, xid, NULL);\n'),
    ):
        text = functions(text, fn, lambda body: insert_after(body, anchor + "\n", payload))
    return text


def heap(text):
    text = functions(text, "heap_create_with_catalog", lambda body: insert_before(
        body, "\ttable_close(new_rel_desc, NoLock);", """
    if (f2_enabled() && f2_user_table(new_rel_desc))
    {
        char *name = f2_hex(RelationGetRelationName(new_rel_desc));
        F2_LOG("relation_create", "%u %u %u %u %u %s", relid,
               RelationGetNamespace(new_rel_desc), new_rel_desc->rd_locator.dbOid,
               new_rel_desc->rd_locator.spcOid, new_rel_desc->rd_locator.relNumber, name);
        pfree(name);
    }

""",
    ))
    return functions(text, "heap_drop_with_catalog", lambda body: insert_after(
        body, '\tCheckTableNotInUse(rel, "DROP TABLE");\n', """
    if (f2_enabled() && f2_user_table(rel))
    {
        char *name = f2_hex(RelationGetRelationName(rel));
        F2_LOG("relation_drop", "%u %u %u %u %u %s", relid,
               RelationGetNamespace(rel), rel->rd_locator.dbOid,
               rel->rd_locator.spcOid, rel->rd_locator.relNumber, name);
        pfree(name);
    }
""",
    ))


def relcache(text):
    return functions(text, "RelationSetNewRelfilenumber", lambda body: insert_before(
        body, "\tUnlockTuple(pg_class, &otid, InplaceUpdateTupleLock);", """
    if (f2_enabled() && f2_user_table(relation))
        F2_LOG("new_locator", "%u %u %u %u %u %u %u", RelationGetRelid(relation),
               relation->rd_locator.dbOid, relation->rd_locator.spcOid,
               relation->rd_locator.relNumber,
               newrlocator.dbOid, newrlocator.spcOid, newrlocator.relNumber);
    else if (f2_enabled() && RelationGetRelid(relation) >= FirstNormalObjectId
             && relation->rd_rel->relkind == RELKIND_INDEX)
        F2_LOG("index_locator", "%u %u %u %u %u %u %u", RelationGetRelid(relation),
               relation->rd_locator.dbOid, relation->rd_locator.spcOid,
               relation->rd_locator.relNumber,
               newrlocator.dbOid, newrlocator.spcOid, newrlocator.relNumber);

""",
    ))


def storage(text):
    return functions(text, "RelationTruncate", lambda body: insert_before(
        body, "\t/* Prepare for truncation of the FSM if it exists */", """
    if (f2_enabled() && f2_user_table(rel) && nblocks == 0)
        F2_LOG("truncate_storage", "%u %u %u %u %u",
               RelationGetRelid(rel), rel->rd_locator.dbOid,
               rel->rd_locator.spcOid, rel->rd_locator.relNumber, old_blocks[0]);

""",
    ))


def cluster(text):
    return functions(text, "swap_relation_files", lambda body: insert_after(
        body, "\t\tCatalogCloseIndexes(indstate);\n", """
        if (f2_enabled() && relform1->relkind == RELKIND_RELATION
            && r1 >= FirstNormalObjectId && r2 >= FirstNormalObjectId)
            F2_LOG("heap_swap", "%u %u %u %u %u %u %u", r1, r2, MyDatabaseId,
                   relform2->reltablespace ? relform2->reltablespace : MyDatabaseTableSpace,
                   relfilenumber1,
                   relform1->reltablespace ? relform1->reltablespace : MyDatabaseTableSpace,
                   relfilenumber2);
""",
    ))


def rewriteheap(text):
    return functions(text, "rewrite_heap_tuple", lambda body: insert_after(
        body, "\t\tlogical_rewrite_heap_tuple(state, old_tid, new_tuple);\n", """
        if (f2_enabled() && f2_user_table(state->rs_old_rel))
            F2_LOG("rewrite_row", "%u %u %u %u %u %u",
                   RelationGetRelid(state->rs_old_rel), RelationGetRelid(state->rs_new_rel),
                   ItemPointerGetBlockNumber(&old_tid), ItemPointerGetOffsetNumber(&old_tid),
                   ItemPointerGetBlockNumber(&new_tuple->t_self),
                   ItemPointerGetOffsetNumber(&new_tuple->t_self));
""",
    ))


def sequence(text):
    text = functions(text, "nextval_internal", lambda body: insert_before(
        body, "\treturn result;", """
    F2_LOG("sequence_next", "%u %d " INT64_FORMAT " " INT64_FORMAT,
           relid, check_permissions, result, last);

""",
    ))
    text = functions(text, "nextval_internal", lambda body: insert_before(
        body, "\t\treturn elm->last;", """
        F2_LOG("sequence_next_cached", "%u %d " INT64_FORMAT, relid,
               check_permissions, elm->last);
""",
    ))
    return functions(text, "do_setval", lambda body: insert_after(
        body, "\trelation_close(seqrel, NoLock);\n",
        '\tF2_LOG("sequence_set", "%u %d " INT64_FORMAT, relid, iscalled, next);\n',
    ))


def program(source, relative):
    backend = source / "src" / "backend"
    edits = {}
    transforms = {
        "tcop/postgres.c": postgres, "access/transam/xact.c": xact,
        "commands/tablecmds.c": tablecmds, "catalog/index.c": index,
        "access/heap/heapam.c": heapam, "catalog/heap.c": heap,
        "utils/cache/relcache.c": relcache, "catalog/storage.c": storage,
        "commands/cluster.c": cluster, "access/heap/rewriteheap.c": rewriteheap,
        "commands/sequence.c": sequence,
    }
    for name, transform in transforms.items():
        path = backend / name
        before = path.read_text(encoding="utf-8")
        after = transform(insert_after(before, '#include "postgres.h"\n', '#include "utils/f2observe.h"\n'))
        edits[path] = before, after
    header = source / "src" / "include" / "utils" / "f2observe.h"
    edits[header] = "", HEADER
    changes = []
    for path, (before, after) in edits.items():
        rel = path.relative_to(source).as_posix()
        changes.extend(difflib.unified_diff(before.splitlines(keepends=True),
                                            after.splitlines(keepends=True),
                                            fromfile=f"a/{rel}" if before else "/dev/null",
                                            tofile=f"b/{rel}"))
    if relative is not None:
        Path(relative).write_text("".join(changes), encoding="utf-8", newline="\n")
    return edits


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--diff", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (args.source / "src/include/utils/f2observe.h").exists():
        parser.error("select pristine upstream source")
    if not re.search(r"AC_INIT\(\[PostgreSQL\], \[16\.15\]", (
        args.source / "configure.ac").read_text(encoding="utf-8")
    ):
        parser.error("requires PostgreSQL 16.15 release source")
    edits = program(args.source, args.diff)
    if args.apply:
        for path, (_, after) in edits.items():
            path.write_text(after, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
