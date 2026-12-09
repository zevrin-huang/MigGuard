# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""Deterministic N=450 real-schema boundary & adversarial migration benchmark builder (§4.2, SEED = 20261206).

Every single item is constructed deterministically from the sealed 260 Django Holdout + 38 Alembic
real-repository schemas (`S_pre` + 8-row valid seeds) and real `D` / `R*` migrations (0 toy tables),
stratified across four real-world engineering boundary slices:
  - S1 (N = 150, 75 C3 + 75 C4): Client/transaction log silencing (`SET [LOCAL] client_min_messages`)
  - S2 (N = 150, 75 C3 + 75 C4): Explicit user transactions (`BEGIN...COMMIT`, multi-segment, `SAVEPOINT`)
  - S3 (N = 100, 50 C3 + 50 C4): PL/pgSQL procedural idempotent wrappers (`DO $$ ... EXECUTE ... $$`)
  - S4 (N =  50, 20 C3 + 30 C4): Compound multi-action `ALTER TABLE` attribution (S4a=25) &
                                 `CONCURRENTLY` zero-observation prior quantification (S4b=25)
"""

import sys

sys.dont_write_bytecode = True

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import random
import re

SEED = 20261206


@dataclass(frozen=True)
class R2DItem:
    item_id: str
    slice_id: str  # S1 | S2 | S3 | S4
    subslice: str
    framework: str  # django | alembic
    op_id: str
    layer: str
    expected_class: str  # C3 | C4
    boundary_mechanism: str
    source_variant: str
    sql: str
    tags: tuple[str, ...] = ()

    def to_meta_dict(self) -> dict:
        d = asdict(self)
        d["tags"] = list(self.tags)
        d["sql_sha256"] = hashlib.sha256(self.sql.encode("utf-8")).hexdigest()
        return d


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def split_non_tx_statements(sql: str):
    """Split SQL using pglast (`protocol.parse`) and drop top-level `TransactionStmt` wrappers."""
    from pglast import ast
    from protocol import parse

    return [st for st in parse(sql) if not isinstance(st.node, ast.TransactionStmt)]


def join_stmts(sqls: list[str]) -> str:
    return ";\n".join(s.strip().rstrip(";").strip() for s in sqls if s.strip()) + ";"


def wrap_stmt_in_do(stmt_sql: str, *, quiet: bool = False, guard_table: str | None = None, guard_not_con: str | None = None) -> str:
    """Wrap a single non-transactional, non-concurrent SQL statement inside an idempotent PL/pgSQL DO block."""
    clean = stmt_sql.strip().rstrip(";").strip()
    escaped = clean.replace("'", "''")
    tag = "$$" if "$$" not in clean else "$mig$"
    body_lines = []
    if quiet:
        body_lines.append("  SET LOCAL client_min_messages = warning;")
    if guard_not_con:
        con_esc = guard_not_con.replace("'", "''")
        body_lines.append(
            f"  IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint WHERE conname = '{con_esc}') THEN"
        )
        body_lines.append(f"    EXECUTE '{escaped}';")
        body_lines.append("  END IF;")
    elif guard_table:
        tbl_esc = guard_table.replace("'", "''")
        body_lines.append(
            f"  IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            f"JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE n.nspname = 'public' AND c.relname = '{tbl_esc}') THEN"
        )
        body_lines.append(f"    EXECUTE '{escaped}';")
        body_lines.append("  END IF;")
    else:
        body_lines.append(f"  EXECUTE '{escaped}';")
    return f"DO {tag}\nBEGIN\n" + "\n".join(body_lines) + f"\nEND {tag};"


def wrap_script_in_do_blocks(sql: str, *, quiet: bool = False) -> str:
    """Wrap each statement of a migration script into its own idempotent PL/pgSQL DO block."""
    from pglast import ast
    from pglast.enums import AlterTableType as AT

    stmts = split_non_tx_statements(sql)
    blocks = []
    for st in stmts:
        node = st.node
        g_tbl = None
        g_con = None
        if isinstance(node, ast.AlterTableStmt) and node.relation:
            g_tbl = node.relation.relname
            if len(node.cmds or ()) == 1:
                cmd = node.cmds[0]
                if cmd.subtype == AT.AT_AddConstraint and isinstance(cmd.def_, ast.Constraint) and cmd.def_.conname:
                    g_con = cmd.def_.conname
        elif isinstance(node, ast.IndexStmt) and node.relation:
            g_tbl = node.relation.relname
        blocks.append(wrap_stmt_in_do(st.sql, quiet=quiet, guard_table=g_tbl, guard_not_con=g_con))
    return "\n".join(blocks)


def extract_snn_staged_components(rstar_sql: str) -> dict | None:
    """Locate `(add_check_idx, validate_idx, set_nn_idx, drop_check_idx, tbl, col, conname)` in `snn` R*."""
    from pglast import ast
    from pglast.enums import AlterTableType as AT, ConstrType as CT

    stmts = split_non_tx_statements(rstar_sql)
    for i in range(len(stmts) - 3):
        s0, s1, s2, s3 = stmts[i].node, stmts[i + 1].node, stmts[i + 2].node, stmts[i + 3].node
        if not all(isinstance(x, ast.AlterTableStmt) and len(x.cmds or ()) == 1 for x in (s0, s1, s2, s3)):
            continue
        c0, c1, c2, c3 = s0.cmds[0], s1.cmds[0], s2.cmds[0], s3.cmds[0]
        if (
            c0.subtype == AT.AT_AddConstraint
            and isinstance(c0.def_, ast.Constraint)
            and c0.def_.contype == CT.CONSTR_CHECK
            and c0.def_.skip_validation
            and c1.subtype == AT.AT_ValidateConstraint
            and c1.name == c0.def_.conname
            and c2.subtype == AT.AT_SetNotNull
            and c3.subtype == AT.AT_DropConstraint
            and c3.name == c0.def_.conname
        ):
            return {
                "stmts": [st.sql.strip().rstrip(";").strip() for st in stmts],
                "idx": i,
                "table": s0.relation.relname,
                "column": c2.name,
                "conname": c0.def_.conname,
            }
    return None


def build_snn_at_pass_c3_sql(rstar_sql: str) -> str:
    """Merge `DROP CONSTRAINT <proof>` (Pass 0) + `ALTER COLUMN <col> SET NOT NULL` (Pass 6) in one ALTER TABLE."""
    comp = extract_snn_staged_components(rstar_sql)
    if comp is None:
        raise ValueError("Could not locate 4-step staged SNN pattern in R*")
    stmts = list(comp["stmts"])
    i = comp["idx"]
    tbl_q = _qident(comp["table"])
    con_q = _qident(comp["conname"])
    col_q = _qident(comp["column"])
    merged = f"ALTER TABLE {tbl_q} DROP CONSTRAINT {con_q}, ALTER COLUMN {col_q} SET NOT NULL"
    new_stmts = stmts[: i + 2] + [merged] + stmts[i + 4 :]
    return join_stmts(new_stmts)


def extract_tn_info(d_sql: str, pre_ddl_text: str) -> dict | None:
    """Extract `(table, column, type_sql)` for single-column `tn` widening migrations."""
    from pglast import ast
    from pglast.enums import AlterTableType as AT
    from pglast.stream import RawStream

    stmts = split_non_tx_statements(d_sql)
    if len(stmts) != 1 or not isinstance(stmts[0].node, ast.AlterTableStmt):
        return None
    node = stmts[0].node
    if len(node.cmds or ()) != 1 or node.cmds[0].subtype != AT.AT_AlterColumnType:
        return None
    cmd = node.cmds[0]
    tbl = node.relation.relname
    col = cmd.name
    typ_sql = RawStream()(cmd.def_.typeName).strip()
    # Check whether `col` has a DEFAULT in pre_ddl_text (conservative check on column line)
    col_pat = re.compile(rf'(?:^|[\s,(])"?{re.escape(col)}"?\s+[^,\n)]*\bDEFAULT\b', re.IGNORECASE)
    has_default = bool(col_pat.search(pre_ddl_text))
    is_bounded_varchar = "varchar(" in typ_sql.lower() or "varying(" in typ_sql.lower()
    return {
        "table": tbl,
        "column": col,
        "type_sql": typ_sql,
        "has_default": has_default,
        "is_bounded_varchar": is_bounded_varchar,
        "clean_sql": stmts[0].sql.strip().rstrip(";").strip(),
    }


def extract_cd_notnull_default_info(d_sql: str) -> dict | None:
    """Extract `ADD COLUMN <col> <type> DEFAULT <const> NOT NULL` from a `cd` migration."""
    from pglast import ast
    from pglast.enums import AlterTableType as AT, ConstrType as CT

    stmts = split_non_tx_statements(d_sql)
    if not stmts or not isinstance(stmts[0].node, ast.AlterTableStmt):
        return None
    node = stmts[0].node
    if len(node.cmds or ()) != 1 or node.cmds[0].subtype != AT.AT_AddColumn:
        return None
    cdef = node.cmds[0].def_
    if not isinstance(cdef, ast.ColumnDef):
        return None
    cons = [c.contype for c in (cdef.constraints or ()) if isinstance(c, ast.Constraint)]
    if CT.CONSTR_NOTNULL not in cons or CT.CONSTR_DEFAULT not in cons:
        return None
    first_sql = stmts[0].sql.strip().rstrip(";").strip()
    # Remove inline NOT NULL cleanly so we can append `, ALTER COLUMN <col> SET NOT NULL`
    without_nn = re.sub(r"\s+\bNOT\s+NULL\b", "", first_sql, count=1, flags=re.IGNORECASE)
    if without_nn == first_sql:
        return None
    col_q = _qident(cdef.colname)
    compound_first = f"{without_nn}, ALTER COLUMN {col_q} SET NOT NULL"
    tail = [st.sql.strip().rstrip(";").strip() for st in stmts[1:]]
    return {
        "table": node.relation.relname,
        "column": cdef.colname,
        "compound_c3_sql": join_stmts([compound_first, *tail]),
    }


def extract_first_conc_index_info(rstar_sql: str) -> dict | None:
    """Extract `(idx_name, tbl_name, first_param_sql)` from a `CONCURRENTLY` index `R*`."""
    from pglast import ast
    from pglast.stream import RawStream

    stmts = split_non_tx_statements(rstar_sql)
    for st in stmts:
        if isinstance(st.node, ast.IndexStmt) and st.node.concurrent and st.node.idxname and st.node.indexParams:
            return {
                "idxname": st.node.idxname,
                "table": st.node.relation.relname,
                "param0_sql": RawStream()(st.node.indexParams[0]).strip(),
            }
    return None


def deterministic_sample(pool: list, k: int, rng: random.Random) -> list:
    if len(pool) < k:
        raise ValueError(f"Pool size {len(pool)} < requested {k}")
    copy = list(pool)
    rng.shuffle(copy)
    return copy[:k]


def build_r2d_450_dataset(data_root: Path) -> list[R2DItem]:
    """Construct the exact N=450 boundary & adversarial benchmark deterministically (SEED = 20261206)."""
    from case_inputs import schema_ddl
    from datasets import collect_alembic_d_rstar, collect_django_cohort_d_rstar, load_django_evidence

    rng = random.Random(SEED)
    base_dir = data_root / "django"
    ev_dir = base_dir / "frame-evidence"

    dj_items = collect_django_cohort_d_rstar(base_dir, "holdout")
    al_items, al_cases = collect_alembic_d_rstar(
        data_root / "alembic/corpus", Path(__file__).resolve().parents[2] / "benchmarks/alembic_38_rstar.json"
    )

    by_op: dict[tuple[str, str], dict] = {}
    for it in dj_items + al_items:
        by_op.setdefault((it.framework, it.op_id), {})[it.variant_tag] = it

    # Pre-index clean real-repo pools in deterministic sorted `(framework, op_id)` order
    fk_c3_pool = []
    fk_nonconc_rstar_pool = []
    fk_any_rstar_pool = []
    snn_pure_pool = []
    snn_dml_pool = []
    snn_nonconc_rstar_pool = []
    uui_c3_pool = []
    uui_rstar_pool = []
    ci_c3_pool = []
    ci_multi_c3_pool = []
    ci_rstar_pool = []
    tn_all_pool = []
    tn_varchar_pool = []
    tn_nodefault_pool = []
    cd_all_pool = []
    cd_two_stmt_pool = []
    cd_notnull_def_pool = []
    tr_pool = []

    for fw, op_id in sorted(by_op.keys()):
        d_it = by_op[(fw, op_id)]["D"]
        r_it = by_op[(fw, op_id)]["R*"]
        layer = d_it.layer
        d_clean = join_stmts([s.sql for s in split_non_tx_statements(d_it.sql)])
        r_clean = join_stmts([s.sql for s in split_non_tx_statements(r_it.sql)])
        d_has_conc = "CONCURRENTLY" in d_it.sql.upper()
        r_has_conc = "CONCURRENTLY" in r_it.sql.upper()
        d_stmts = split_non_tx_statements(d_it.sql)

        pre_ddl_txt = ""
        if layer == "tn":
            if fw == "django":
                ev = load_django_evidence(ev_dir, op_id)
                pre_ddl_txt = "\n".join(schema_ddl(ev["raw"]["D"]["pre"]))
            else:
                pre_ddl_txt = al_cases[op_id].pre_sql

        rec = {
            "fw": fw,
            "op_id": op_id,
            "layer": layer,
            "d_raw": d_it.sql,
            "r_raw": r_it.sql,
            "d_clean": d_clean,
            "r_clean": r_clean,
            "d_stmts": [s.sql.strip().rstrip(";").strip() for s in d_stmts],
            "r_stmts": [s.sql.strip().rstrip(";").strip() for s in split_non_tx_statements(r_it.sql)],
        }

        if layer == "fk":
            if not d_has_conc:
                fk_c3_pool.append(rec)
            fk_any_rstar_pool.append(rec)
            if not r_has_conc:
                fk_nonconc_rstar_pool.append(rec)
        elif layer == "snn":
            has_upd = any(s.upper().lstrip().startswith("UPDATE ") for s in rec["d_stmts"])
            if has_upd:
                snn_dml_pool.append(rec)
            else:
                snn_pure_pool.append(rec)
            if not r_has_conc and extract_snn_staged_components(r_clean) is not None:
                snn_nonconc_rstar_pool.append(rec)
        elif layer == "uui":
            if not d_has_conc:
                uui_c3_pool.append(rec)
            if r_has_conc:
                uui_rstar_pool.append(rec)
        elif layer == "ci":
            if not d_has_conc:
                ci_c3_pool.append(rec)
                if len(rec["d_stmts"]) >= 2:
                    ci_multi_c3_pool.append(rec)
            if r_has_conc and extract_first_conc_index_info(r_clean) is not None:
                ci_rstar_pool.append(rec)
        elif layer == "tn":
            tn_info = extract_tn_info(d_clean, pre_ddl_txt)
            if tn_info is not None:
                rec_tn = rec | {"tn_info": tn_info}
                tn_all_pool.append(rec_tn)
                if tn_info["is_bounded_varchar"]:
                    tn_varchar_pool.append(rec_tn)
                if not tn_info["has_default"]:
                    tn_nodefault_pool.append(rec_tn)
        elif layer == "cd":
            cd_all_pool.append(rec)
            if len(rec["d_stmts"]) >= 2:
                cd_two_stmt_pool.append(rec)
            cd_nn = extract_cd_notnull_default_info(d_clean)
            if cd_nn is not None:
                cd_notnull_def_pool.append(rec | {"cd_nn": cd_nn})
        elif layer == "tr":
            tr_pool.append(rec)

    items: list[R2DItem] = []

    def add_item(slice_id: str, subslice: str, rec: dict, expected_class: str, mech: str, src_var: str, sql: str, tags=()):
        idx = sum(1 for x in items if x.slice_id == slice_id) + 1
        item_id = f"{slice_id}_{idx:03d}::{rec['op_id']}::{subslice}"
        items.append(
            R2DItem(
                item_id=item_id,
                slice_id=slice_id,
                subslice=subslice,
                framework=rec["fw"],
                op_id=rec["op_id"],
                layer=rec["layer"],
                expected_class=expected_class,
                boundary_mechanism=mech,
                source_variant=src_var,
                sql=sql,
                tags=tuple(tags),
            )
        )

    # =========================================================================
    # SLICE S1 (N = 150: 75 C3 + 75 C4) — Client & Transaction Log Silencing
    # =========================================================================
    for rec in deterministic_sample(fk_c3_pool, 18, rng):
        add_item("S1", "S1a_warn_fk_c3", rec, "C3", "session_client_min_messages_warning", "D",
                 "SET client_min_messages = warning;\n" + rec["d_clean"], ("s1_session_warn", "e4_fk"))
    for rec in deterministic_sample(snn_pure_pool, 12, rng):
        add_item("S1", "S1a_warn_snn_pure_c3", rec, "C3", "session_client_min_messages_warning", "D",
                 "SET client_min_messages = warning;\n" + rec["d_clean"], ("s1_session_warn", "e5_snn_pure"))
    for rec in deterministic_sample(snn_dml_pool, 4, rng):
        add_item("S1", "S1a_warn_snn_dml_c3", rec, "C3", "session_client_min_messages_warning", "D",
                 "SET client_min_messages = warning;\n" + rec["d_clean"], ("s1_session_warn", "e5_snn_dml"))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 8, rng):
        at_sql = build_snn_at_pass_c3_sql(rec["r_clean"])
        add_item("S1", "S1a_warn_at_pass_c3", rec, "C3", "session_client_min_messages_warning", "R*_at_pass_merged",
                 "SET client_min_messages = warning;\n" + at_sql, ("s1_session_warn", "at_pass_c3"))
    for rec in deterministic_sample(tn_varchar_pool, 8, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        chk_sql = join_stmts([
            f'ALTER TABLE {tbl_q} ADD CONSTRAINT "f2_s1_chk" CHECK ({col_q} IS NOT NULL OR {col_q} IS NULL)',
            f'ALTER TABLE {tbl_q} DROP CONSTRAINT "f2_s1_chk"',
            ti["clean_sql"],
        ])
        add_item("S1", "S1a_warn_check_c3", rec, "C3", "session_client_min_messages_warning", "D_plus_check_scan",
                 "SET client_min_messages = warning;\n" + chk_sql, ("s1_session_warn", "e4_check"))
    for rec in deterministic_sample(uui_c3_pool, 3, rng) + deterministic_sample(ci_c3_pool, 3, rng):
        add_item("S1", "S1a_warn_idx_rewrite_c3", rec, "C3", "session_client_min_messages_warning", "D",
                 "SET client_min_messages = warning;\n" + rec["d_clean"], ("s1_session_warn", "e3_idx"))
    for rec in deterministic_sample(tn_varchar_pool, 4, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        rw_sql = join_stmts([f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE text", ti["clean_sql"]])
        add_item("S1", "S1a_warn_idx_rewrite_c3", rec, "C3", "session_client_min_messages_warning", "D_rewrite",
                 "SET client_min_messages = warning;\n" + rw_sql, ("s1_session_warn", "e1_rewrite"))
    for rec in (
        deterministic_sample(fk_c3_pool, 7, rng)
        + deterministic_sample(snn_pure_pool, 6, rng)
        + deterministic_sample(uui_c3_pool, 2, rng)
    ):
        tx_sql = join_stmts(["BEGIN", "SET LOCAL client_min_messages = error", *rec["d_stmts"], "COMMIT"])
        add_item("S1", "S1b_local_err_c3", rec, "C3", "tx_local_client_min_messages_error", "D",
                 tx_sql, ("s1_tx_local_error",))

    # S1 C4 (75 items)
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 16, rng):
        add_item("S1", "S1a_warn_snn_staged_c4", rec, "C4", "session_client_min_messages_warning", "R*",
                 "SET client_min_messages = warning;\n" + rec["r_clean"], ("s1_session_warn", "snn_staged_c4"))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 7, rng):
        add_item("S1", "S1a_warn_at_pass_safe_c4", rec, "C4", "session_client_min_messages_warning", "R*_two_stmt_safe",
                 "SET client_min_messages = warning;\n" + rec["r_clean"], ("s1_session_warn", "at_pass_c4"))
    for rec in deterministic_sample(fk_any_rstar_pool, 15, rng):
        add_item("S1", "S1a_warn_fk_staged_c4", rec, "C4", "session_client_min_messages_warning", "R*",
                 "SET client_min_messages = warning;\n" + rec["r_clean"], ("s1_session_warn", "fk_staged_c4"))
    for rec in deterministic_sample(uui_rstar_pool, 7, rng) + deterministic_sample(ci_rstar_pool, 8, rng):
        add_item("S1", "S1a_warn_conc_idx_c4", rec, "C4", "session_client_min_messages_warning", "R*",
                 "SET client_min_messages = warning;\n" + rec["r_clean"], ("s1_session_warn", "conc_idx_c4"))
    for rec in deterministic_sample(tn_all_pool, 5, rng) + deterministic_sample(cd_all_pool, 5, rng):
        add_item("S1", "S1a_warn_meta_c4", rec, "C4", "session_client_min_messages_warning", "D",
                 "SET client_min_messages = warning;\n" + rec["d_clean"], ("s1_session_warn", "meta_c4"))
    for rec in deterministic_sample(fk_nonconc_rstar_pool, 4, rng):
        seg_blocks = []
        for s in rec["r_stmts"]:
            seg_blocks.extend(["BEGIN", "SET LOCAL client_min_messages = error", s, "COMMIT"])
        add_item("S1", "S1b_local_err_c4", rec, "C4", "tx_local_client_min_messages_error", "R*",
                 join_stmts(seg_blocks), ("s1_tx_local_error", "fk_staged_c4"))
    for rec in deterministic_sample(tn_all_pool, 4, rng) + deterministic_sample(cd_all_pool, 4, rng):
        tx_sql = join_stmts(["BEGIN", "SET LOCAL client_min_messages = error", *rec["d_stmts"], "COMMIT"])
        add_item("S1", "S1b_local_err_c4", rec, "C4", "tx_local_client_min_messages_error", "D",
                 tx_sql, ("s1_tx_local_error", "meta_c4"))

    # =========================================================================
    # SLICE S2 (N = 150: 75 C3 + 75 C4) — Explicit User Transactions & Savepoints
    # =========================================================================
    # S2a: Single BEGIN...COMMIT (25 C3 + 25 C4)
    for rec in (
        deterministic_sample(snn_pure_pool + snn_dml_pool, 5, rng)
        + deterministic_sample(fk_c3_pool, 5, rng)
        + deterministic_sample(uui_c3_pool, 5, rng)
        + deterministic_sample(ci_c3_pool, 5, rng)
    ):
        sql = join_stmts(["BEGIN", *rec["d_stmts"], "COMMIT"])
        add_item("S2", "S2a_single_tx_c3", rec, "C3", "explicit_single_begin_commit", "D", sql, ("s2_single_tx",))
    for rec in deterministic_sample(fk_nonconc_rstar_pool, 5, rng):
        # Single-transaction staged FK trap: ShareRowExclusiveLock inherited across VALIDATE CONSTRAINT -> real C3!
        sql = join_stmts(["BEGIN", *rec["r_stmts"], "COMMIT"])
        add_item("S2", "S2a_lock_inherit_validate_c3", rec, "C3", "single_tx_lock_inheritance_on_validate", "R*_in_single_tx",
                 sql, ("s2_single_tx", "lock_inherit_trap"))
    for rec in deterministic_sample(tn_all_pool, 12, rng) + deterministic_sample(cd_all_pool, 13, rng):
        sql = join_stmts(["BEGIN", *rec["d_stmts"], "COMMIT"])
        add_item("S2", "S2a_single_tx_c4", rec, "C4", "explicit_single_begin_commit", "D", sql, ("s2_single_tx",))

    # S2b: Multi-segment BEGIN...COMMIT; BEGIN...COMMIT; + hybrid post-COMMIT (25 C3 + 25 C4)
    for idx_i, rec in enumerate(deterministic_sample([r for r in (snn_pure_pool + snn_dml_pool) if len(r["d_stmts"]) >= 2], 7, rng)):
        if idx_i < 4:
            # Hybrid user tx + standalone trailing DDL (breaks outer-tx wrappers via premature COMMIT!)
            sql = join_stmts(["BEGIN", *rec["d_stmts"][:-1], "COMMIT", rec["d_stmts"][-1]])
            mech = "multi_segment_tx_plus_standalone"
        else:
            sql = join_stmts(["BEGIN", rec["d_stmts"][0], "COMMIT", "BEGIN", *rec["d_stmts"][1:], "COMMIT"])
            mech = "multi_segment_begin_commit"
        add_item("S2", "S2b_multi_tx_snn_c3", rec, "C3", mech, "D", sql, ("s2_multi_tx",))
    for idx_i, rec in enumerate(deterministic_sample([r for r in fk_c3_pool if len(r["d_stmts"]) >= 2], 6, rng)):
        if idx_i < 3:
            sql = join_stmts(["BEGIN", *rec["d_stmts"][:-1], "COMMIT", rec["d_stmts"][-1]])
            mech = "multi_segment_tx_plus_standalone"
        else:
            sql = join_stmts(["BEGIN", *rec["d_stmts"][:-1], "COMMIT", "BEGIN", rec["d_stmts"][-1], "COMMIT"])
            mech = "multi_segment_begin_commit"
        add_item("S2", "S2b_multi_tx_fk_c3", rec, "C3", mech, "D", sql, ("s2_multi_tx",))
    for rec in deterministic_sample(ci_multi_c3_pool, 6, rng):
        sql = join_stmts(["BEGIN", rec["d_stmts"][0], "COMMIT", "BEGIN", *rec["d_stmts"][1:], "COMMIT"])
        add_item("S2", "S2b_multi_tx_ci_c3", rec, "C3", "multi_segment_begin_commit", "D", sql, ("s2_multi_tx",))
    for rec in deterministic_sample(tn_varchar_pool, 6, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        sql = join_stmts([
            "BEGIN", f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE text", "COMMIT",
            "BEGIN", ti["clean_sql"], "COMMIT",
        ])
        add_item("S2", "S2b_multi_tx_rewrite_c3", rec, "C3", "multi_segment_begin_commit", "D_rewrite", sql, ("s2_multi_tx",))

    for rec in deterministic_sample(fk_nonconc_rstar_pool, 10, rng):
        segs = []
        for s in rec["r_stmts"]:
            segs.extend(["BEGIN", s, "COMMIT"])
        add_item("S2", "S2b_multi_tx_fk_staged_c4", rec, "C4", "multi_segment_begin_commit", "R*", join_stmts(segs), ("s2_multi_tx",))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 10, rng):
        segs = []
        for s in rec["r_stmts"]:
            segs.extend(["BEGIN", s, "COMMIT"])
        add_item("S2", "S2b_multi_tx_snn_staged_c4", rec, "C4", "multi_segment_begin_commit", "R*", join_stmts(segs), ("s2_multi_tx",))
    for rec in deterministic_sample(cd_two_stmt_pool, 5, rng):
        sql = join_stmts(["BEGIN", rec["d_stmts"][0], "COMMIT", "BEGIN", *rec["d_stmts"][1:], "COMMIT"])
        add_item("S2", "S2b_multi_tx_cd_c4", rec, "C4", "multi_segment_begin_commit", "D", sql, ("s2_multi_tx",))

    # S2c: SAVEPOINT / RELEASE / ROLLBACK TO SAVEPOINT (25 C3 + 25 C4)
    for rec in (
        deterministic_sample(snn_pure_pool, 3, rng)
        + deterministic_sample(fk_c3_pool, 3, rng)
        + deterministic_sample(uui_c3_pool, 2, rng)
        + deterministic_sample(ci_c3_pool, 2, rng)
    ):
        sql = join_stmts(["BEGIN", "SAVEPOINT sp_mig", *rec["d_stmts"], "RELEASE SAVEPOINT sp_mig", "COMMIT"])
        add_item("S2", "S2c_savepoint_release_c3", rec, "C3", "savepoint_release", "D", sql, ("s2_savepoint", "sp_release"))
    for rec in deterministic_sample(tn_varchar_pool, 9, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        sql = join_stmts([
            "BEGIN",
            "SAVEPOINT sp_probe",
            f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE text",
            ti["clean_sql"],
            "ROLLBACK TO SAVEPOINT sp_probe",
            ti["clean_sql"],
            "COMMIT",
        ])
        add_item("S2", "S2c_savepoint_rollback_e1_c3", rec, "C3", "savepoint_rollback_to_after_rewrite", "D_sp_rollback",
                 sql, ("s2_savepoint", "sp_rollback_e1"))
    for rec in deterministic_sample(snn_dml_pool, 6, rng):
        upd_idx, upd_stmt = next(
            (idx_u, s) for idx_u, s in enumerate(rec["d_stmts"]) if s.upper().lstrip().startswith("UPDATE ")
        )
        sql = join_stmts([
            "BEGIN",
            *rec["d_stmts"][:upd_idx],
            "SAVEPOINT sp_probe",
            upd_stmt,
            "ROLLBACK TO SAVEPOINT sp_probe",
            *rec["d_stmts"][upd_idx:],
            "COMMIT",
        ])
        add_item("S2", "S2c_savepoint_rollback_e2_c3", rec, "C3", "savepoint_rollback_to_after_dml", "D_sp_rollback",
                 sql, ("s2_savepoint", "sp_rollback_e2"))

    for rec in (
        deterministic_sample(tn_all_pool, 5, rng)
        + deterministic_sample(cd_all_pool, 5, rng)
        + deterministic_sample(tr_pool, 3, rng)
    ):
        sql = join_stmts(["BEGIN", "SAVEPOINT sp_safe", *rec["d_stmts"], "RELEASE SAVEPOINT sp_safe", "COMMIT"])
        add_item("S2", "S2c_savepoint_release_c4", rec, "C4", "savepoint_release", "D", sql, ("s2_savepoint", "sp_release"))
    for rec in deterministic_sample(fk_nonconc_rstar_pool, 6, rng):
        from pglast import parse_sql

        last_node = parse_sql(rec["r_stmts"][-1])[0].stmt
        tbl_q = _qident(last_node.relation.relname)
        segs = []
        for s in rec["r_stmts"][:-1]:
            segs.extend(["BEGIN", s, "COMMIT"])
        segs.extend([
            "BEGIN",
            "SAVEPOINT sp_probe",
            f'ALTER TABLE {tbl_q} ADD COLUMN "_f2_sp_probe" integer',
            "ROLLBACK TO SAVEPOINT sp_probe",
            rec["r_stmts"][-1],
            "COMMIT",
        ])
        add_item("S2", "S2c_savepoint_rollback_c4", rec, "C4", "savepoint_rollback_lock_release", "R*",
                 join_stmts(segs), ("s2_savepoint", "sp_rollback_c4"))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 6, rng):
        comp = extract_snn_staged_components(rec["r_clean"])
        tbl_q = _qident(comp["table"])
        val_idx = comp["idx"] + 1
        segs = []
        for idx_s, s in enumerate(comp["stmts"]):
            if idx_s == val_idx:
                segs.extend([
                    "BEGIN",
                    "SAVEPOINT sp_probe",
                    f'ALTER TABLE {tbl_q} ADD COLUMN "_f2_sp_probe" integer',
                    "ROLLBACK TO SAVEPOINT sp_probe",
                    s,
                    "COMMIT",
                ])
            else:
                segs.extend(["BEGIN", s, "COMMIT"])
        add_item("S2", "S2c_savepoint_rollback_c4", rec, "C4", "savepoint_rollback_lock_release", "R*",
                 join_stmts(segs), ("s2_savepoint", "sp_rollback_c4"))

    # =========================================================================
    # SLICE S3 (N = 100: 50 C3 + 50 C4) — PL/pgSQL Procedural Idempotent `DO $$`
    # =========================================================================
    # S3a: Unsilenced DO $$ ... $$ (25 C3 + 25 C4)
    for rec in deterministic_sample(snn_pure_pool + snn_dml_pool, 5, rng):
        add_item("S3", "S3a_do_snn_c3", rec, "C3", "plpgsql_do_execute", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 4, rng):
        at_sql = build_snn_at_pass_c3_sql(rec["r_clean"])
        add_item("S3", "S3a_do_at_pass_c3", rec, "C3", "plpgsql_do_execute_at_pass", "R*_at_pass_merged",
                 wrap_script_in_do_blocks(at_sql, quiet=False), ("s3_do_unsilenced", "at_pass_c3"))
    for rec in deterministic_sample(fk_c3_pool, 6, rng):
        add_item("S3", "S3a_do_fk_c3", rec, "C3", "plpgsql_do_execute", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in deterministic_sample(uui_c3_pool, 3, rng) + deterministic_sample(ci_c3_pool, 2, rng):
        add_item("S3", "S3a_do_idx_c3", rec, "C3", "plpgsql_do_execute", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in deterministic_sample(tn_varchar_pool, 5, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        rw_sql = join_stmts([f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE text", ti["clean_sql"]])
        add_item("S3", "S3a_do_rewrite_c3", rec, "C3", "plpgsql_do_execute", "D_rewrite",
                 wrap_script_in_do_blocks(rw_sql, quiet=False), ("s3_do_unsilenced",))

    for rec in deterministic_sample(tn_all_pool, 5, rng):
        add_item("S3", "S3a_do_tn_c4", rec, "C4", "plpgsql_do_execute", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in deterministic_sample(cd_all_pool, 6, rng):
        add_item("S3", "S3a_do_cd_c4", rec, "C4", "plpgsql_do_execute", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in deterministic_sample(fk_nonconc_rstar_pool, 6, rng):
        add_item("S3", "S3a_do_fk_staged_c4", rec, "C4", "plpgsql_do_execute", "R*",
                 wrap_script_in_do_blocks(rec["r_clean"], quiet=False), ("s3_do_unsilenced",))
    snn_s3a_sample = deterministic_sample(snn_nonconc_rstar_pool, 8, rng)
    for rec in snn_s3a_sample[:2]:
        add_item("S3", "S3a_do_snn_staged_c4", rec, "C4", "plpgsql_do_execute", "R*",
                 wrap_script_in_do_blocks(rec["r_clean"], quiet=False), ("s3_do_unsilenced",))
    for rec in snn_s3a_sample[2:]:
        # Temporal DO block: VALIDATE CONSTRAINT (ShareUpdateExclusiveLock) + SET NOT NULL (proved, instant AEL) in one DO
        comp = extract_snn_staged_components(rec["r_clean"])
        i = comp["idx"]
        stmts = comp["stmts"]
        do_blocks = []
        for k_idx in range(0, i + 1):
            do_blocks.append(wrap_stmt_in_do(stmts[k_idx], quiet=False, guard_table=comp["table"]))
        v_esc = stmts[i + 1].replace("'", "''")
        s_esc = stmts[i + 2].replace("'", "''")
        tbl_esc = comp["table"].replace("'", "''")
        do_blocks.append(
            "DO $$\nBEGIN\n"
            f"  IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relname = '{tbl_esc}') THEN\n"
            f"    EXECUTE '{v_esc}';\n"
            f"    EXECUTE '{s_esc}';\n"
            "  END IF;\n"
            "END $$;"
        )
        for k_idx in range(i + 3, len(stmts)):
            do_blocks.append(wrap_stmt_in_do(stmts[k_idx], quiet=False, guard_table=comp["table"]))
        add_item("S3", "S3a_temporal_validate_snn_c4", rec, "C4", "plpgsql_do_temporal_validate_then_set_notnull", "R*_temporal_do",
                 "\n".join(do_blocks), ("s3_do_unsilenced", "temporal_lock_conflation"))

    # S3b: Quiet-deploy DO $$ BEGIN SET LOCAL client_min_messages = warning; ... END $$; (25 C3 + 25 C4)
    for rec in deterministic_sample(snn_pure_pool, 8, rng):
        add_item("S3", "S3b_do_quiet_snn_c3", rec, "C3", "plpgsql_do_quiet_set_local", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=True), ("s3_do_quiet", "e5_snn"))
    for rec in deterministic_sample(fk_c3_pool, 9, rng):
        add_item("S3", "S3b_do_quiet_fk_c3", rec, "C3", "plpgsql_do_quiet_set_local", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=True), ("s3_do_quiet", "e4_fk"))
    for rec in deterministic_sample(tn_varchar_pool, 4, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        chk_sql = join_stmts([
            f'ALTER TABLE {tbl_q} ADD CONSTRAINT "f2_do_chk" CHECK ({col_q} IS NOT NULL OR {col_q} IS NULL)',
            f'ALTER TABLE {tbl_q} DROP CONSTRAINT "f2_do_chk"',
            ti["clean_sql"],
        ])
        add_item("S3", "S3b_do_quiet_check_c3", rec, "C3", "plpgsql_do_quiet_set_local", "D_plus_check_scan",
                 wrap_script_in_do_blocks(chk_sql, quiet=True), ("s3_do_quiet", "e4_check"))
    for rec in deterministic_sample(uui_c3_pool, 2, rng) + deterministic_sample(ci_c3_pool, 2, rng):
        add_item("S3", "S3b_do_quiet_idx_c3", rec, "C3", "plpgsql_do_quiet_set_local", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=True), ("s3_do_quiet", "e3_idx"))

    for rec in deterministic_sample(tn_all_pool, 6, rng):
        add_item("S3", "S3b_do_quiet_tn_c4", rec, "C4", "plpgsql_do_quiet_set_local", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=True), ("s3_do_quiet",))
    for rec in deterministic_sample(cd_all_pool, 7, rng):
        add_item("S3", "S3b_do_quiet_cd_c4", rec, "C4", "plpgsql_do_quiet_set_local", "D",
                 wrap_script_in_do_blocks(rec["d_clean"], quiet=True), ("s3_do_quiet",))
    for rec in deterministic_sample(fk_nonconc_rstar_pool, 6, rng):
        add_item("S3", "S3b_do_quiet_fk_staged_c4", rec, "C4", "plpgsql_do_quiet_set_local", "R*",
                 wrap_script_in_do_blocks(rec["r_clean"], quiet=True), ("s3_do_quiet",))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 6, rng):
        add_item("S3", "S3b_do_quiet_snn_staged_c4", rec, "C4", "plpgsql_do_quiet_set_local", "R*",
                 wrap_script_in_do_blocks(rec["r_clean"], quiet=True), ("s3_do_quiet",))

    # =========================================================================
    # SLICE S4 (N = 50: S4a = 25 Compound ALTER TABLE + S4b = 25 CONCURRENTLY)
    # =========================================================================
    for rec in deterministic_sample(cd_notnull_def_pool, 10, rng):
        add_item("S4", "S4a_addcol_setnotnull_c3", rec, "C3", "compound_alter_add_column_plus_set_not_null", "D_compound",
                 rec["cd_nn"]["compound_c3_sql"], ("s4a_compound", "new_col_e5_blindspot"))
    for rec in deterministic_sample(snn_nonconc_rstar_pool, 5, rng):
        at_sql = build_snn_at_pass_c3_sql(rec["r_clean"])
        add_item("S4", "S4a_at_pass_compound_c3", rec, "C3", "compound_alter_at_pass_drop_plus_col_attrs", "R*_at_pass_merged",
                 at_sql, ("s4a_compound", "at_pass_c3"))
    for rec in deterministic_sample(tn_varchar_pool, 5, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        comp_sql = join_stmts([
            f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE text",
            f'ALTER TABLE {tbl_q} ADD CONSTRAINT "f2_comp_chk" CHECK ({col_q} IS NOT NULL OR {col_q} IS NULL), '
            f"ALTER COLUMN {col_q} TYPE {ti['type_sql']}",
            f'ALTER TABLE {tbl_q} DROP CONSTRAINT "f2_comp_chk"',
        ])
        add_item("S4", "S4a_addconstr_altertype_c3", rec, "C3", "compound_alter_add_constraint_plus_alter_type", "D_compound",
                 comp_sql, ("s4a_compound", "multi_cause_phase3"))
    for rec in deterministic_sample(tn_nodefault_pool, 5, rng):
        ti = rec["tn_info"]
        tbl_q, col_q = _qident(ti["table"]), _qident(ti["column"])
        safe_comp = f"ALTER TABLE {tbl_q} ALTER COLUMN {col_q} TYPE {ti['type_sql']}, ALTER COLUMN {col_q} DROP DEFAULT;"
        add_item("S4", "S4a_safe_compound_c4", rec, "C4", "compound_alter_metadata_only", "D_compound_safe",
                 safe_comp, ("s4a_compound", "safe_compound_c4"))

    # S4b: 25 CONCURRENTLY zero-observation prior items (all C4)
    ci_s4b_sample = deterministic_sample(ci_rstar_pool, 18, rng)
    for rec in ci_s4b_sample[:8]:
        add_item("S4", "S4b_create_index_conc_c4", rec, "C4", "concurrently_create_index", "R*",
                 rec["r_clean"], ("s4b_concurrently", "create_index_conc"))
    for rec in deterministic_sample(uui_rstar_pool, 7, rng):
        add_item("S4", "S4b_create_unique_conc_c4", rec, "C4", "concurrently_create_unique_index", "R*",
                 rec["r_clean"], ("s4b_concurrently", "create_unique_conc"))
    for rec in ci_s4b_sample[8:13]:
        info = extract_first_conc_index_info(rec["r_clean"])
        idx_q = _qident(info["idxname"])
        sql = join_stmts([*rec["r_stmts"], f"REINDEX INDEX CONCURRENTLY {idx_q}"])
        add_item("S4", "S4b_reindex_conc_c4", rec, "C4", "concurrently_reindex_index", "R*_plus_reindex_conc",
                 sql, ("s4b_concurrently", "reindex_conc"))
    for rec in ci_s4b_sample[13:18]:
        info = extract_first_conc_index_info(rec["r_clean"])
        tbl_q = _qident(info["table"])
        sql = join_stmts([
            *rec["r_stmts"],
            f'CREATE INDEX CONCURRENTLY "f2_s4b_tmp_idx" ON {tbl_q} ({info["param0_sql"]})',
            'DROP INDEX CONCURRENTLY "f2_s4b_tmp_idx"',
        ])
        add_item("S4", "S4b_drop_index_conc_c4", rec, "C4", "concurrently_drop_index", "R*_plus_drop_conc",
                 sql, ("s4b_concurrently", "drop_index_conc"))

    # Strict invariants check
    slice_counts = {s: sum(1 for x in items if x.slice_id == s) for s in ("S1", "S2", "S3", "S4")}
    if slice_counts != {"S1": 150, "S2": 150, "S3": 100, "S4": 50} or len(items) != 450:
        raise RuntimeError(f"Unexpected R2-D slice counts: {slice_counts}, total={len(items)}")
    if len({x.item_id for x in items}) != 450:
        raise RuntimeError("Duplicate item_id in R2-D dataset")
    return items
