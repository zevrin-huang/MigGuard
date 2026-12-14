"""Runners and structured JSON parsers for competing PostgreSQL migration checkers."""

import sys

sys.dont_write_bytecode = True

import json
from pathlib import Path
import subprocess
from time import perf_counter
from urllib.parse import quote

EUGENE_LOCK_CORE_IDS = frozenset(
    {"E1", "E2", "E4", "E5", "E6", "E7", "E8", "E10", "E11", "W14"}
)
EUGENE_SCAN_ONLY_IDS = frozenset(
    {"E1", "E2", "E5", "E6", "E7", "E8", "E10", "E11", "W14"}
)
PGFENCE_BLOCKING_RISKS = frozenset({"MEDIUM", "HIGH", "CRITICAL"})
MS_BLOCKING_LOCKS = frozenset(
    {"SHARE", "SHARE ROW EXCLUSIVE", "EXCLUSIVE", "ACCESS EXCLUSIVE", 5, 6, 7, 8}
)


def export_pgfence_snapshot(conn) -> dict:
    """Build exact SchemaSnapshot JSON expected by @flvmnt/pgfence@0.9.0 --snapshot."""
    cols = conn.execute(
        """
        SELECT table_schema, table_name, column_name, data_type, udt_name,
               character_maximum_length, numeric_precision, numeric_scale,
               is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
        ORDER BY table_schema, table_name, ordinal_position
        """
    ).fetchall()
    cons = conn.execute(
        """
        SELECT tc.table_schema, tc.table_name, tc.constraint_name, tc.constraint_type,
               array_agg(kcu.column_name::text ORDER BY kcu.ordinal_position)
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
        WHERE tc.table_schema NOT IN ('pg_catalog', 'information_schema')
        GROUP BY tc.table_schema, tc.table_name, tc.constraint_name, tc.constraint_type
        """
    ).fetchall()
    idxs = conn.execute(
        """
        SELECT schemaname, tablename, indexname, indexdef
        FROM pg_indexes
        WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
        """
    ).fetchall()
    doms = conn.execute(
        """
        SELECT n.nspname, t.typname,
               EXISTS (SELECT 1 FROM pg_constraint c WHERE c.contypid = t.oid)
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE t.typtype = 'd'
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY n.nspname, t.typname
        """
    ).fetchall()
    parts = {
        f"{nsp}.{rel}"
        for nsp, rel in conn.execute(
            """
            SELECT n.nspname, c.relname
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'p'
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
            """
        ).fetchall()
    }
    table_map: dict[str, dict] = {}
    for sch, tbl, col, dt, udt, char_len, num_p, num_s, is_null, col_def in cols:
        key = f"{sch}.{tbl}"
        if key not in table_map:
            table_map[key] = {
                "schemaName": sch,
                "tableName": tbl,
                "columns": [],
                "constraints": [],
                "indexes": [],
                "isPartitioned": key in parts,
            }
        table_map[key]["columns"].append(
            {
                "columnName": col,
                "dataType": dt,
                "udtName": udt,
                "characterMaximumLength": int(char_len) if char_len is not None else None,
                "numericPrecision": int(num_p) if num_p is not None else None,
                "numericScale": int(num_s) if num_s is not None else None,
                "isNullable": is_null == "YES",
                "columnDefault": col_def,
            }
        )
    for sch, tbl, cname, ctype, ccols in cons:
        key = f"{sch}.{tbl}"
        if key in table_map:
            table_map[key]["constraints"].append(
                {
                    "constraintName": cname,
                    "constraintType": ctype,
                    "columns": list(ccols or []),
                }
            )
    for sch, tbl, iname, idef in idxs:
        key = f"{sch}.{tbl}"
        if key in table_map:
            table_map[key]["indexes"].append(
                {
                    "indexName": iname,
                    "indexDef": idef or "",
                    "isUnique": "UNIQUE" in (idef or ""),
                }
            )
    return {
        "version": 1,
        "generatedAt": "2026-12-06T00:00:00Z",
        "tables": list(table_map.values()),
        "domains": [
            {"schemaName": s, "domainName": d, "hasConstraint": bool(hc)} for s, d, hc in doms
        ],
    }


def export_pre_schema_sql(pg_dump_bin: Path, cluster, dbname: str) -> str:
    env = {
        "LC_ALL": "C",
        "PGHOST": str(cluster.socket),
        "PGPORT": str(cluster.port),
        "PGDATABASE": dbname,
        "PGUSER": cluster.admin,
        "PGCLIENTENCODING": "UTF8",
    }
    raw = subprocess.run(
        [str(pg_dump_bin), "--schema-only", "--no-owner", "--no-privileges", "--no-comments"],
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout.decode("utf-8")
    lines = [
        ln
        for ln in raw.splitlines()
        if not ln.startswith(("--", "\\restrict ", "\\unrestrict ", "SET ", "SELECT pg_catalog.set_config("))
    ]
    return "\n".join(lines).strip() + "\n"


def _run_squawk_json(squawk_bin: Path, sql_bytes: bytes, extra_flags: tuple[str, ...], tmp_dir: Path) -> tuple[list[dict] | None, float, str | None]:
    sub = tmp_dir / "submission.sql"
    cfg = tmp_dir / "empty.squawk.toml"
    sub.write_bytes(sql_bytes)
    cfg.write_bytes(b"")
    args = [str(squawk_bin), "--config", str(cfg), *extra_flags, "--reporter=json", str(sub)]
    t0 = perf_counter()
    proc = subprocess.run(
        args,
        capture_output=True,
        timeout=30,
        env={"RAYON_NUM_THREADS": "1", "LC_ALL": "C.UTF-8"},
    )
    elapsed_ms = (perf_counter() - t0) * 1000.0
    if proc.stderr:
        return None, elapsed_ms, proc.stderr.decode("utf-8", errors="replace")[:200]
    try:
        items = json.loads(proc.stdout)
    except Exception as exc:
        return None, elapsed_ms, str(exc)
    if not isinstance(items, list):
        return None, elapsed_ms, "non-list JSON"
    return items, elapsed_ms, None


def run_squawk_variants(squawk_bin: Path, sql_text: str, tmp_dir: Path) -> dict[str, dict]:
    from squawk import CATEGORIES, blank_ignore_directives

    ax_rules = CATEGORIES["A"] | CATEGORIES["X"]
    parse_rules = CATEGORIES["P"]
    sql_bytes = sql_text.encode("utf-8")
    out: dict[str, dict] = {}

    for key, flags in (
        ("squawk_default_unfiltered", ()),
        ("squawk_pg16_unfiltered", ("--pg-version=16.0",)),
        ("squawk_pg16_notx_unfiltered", ("--pg-version=16.0", "--no-assume-in-transaction")),
    ):
        items, ms, err = _run_squawk_json(squawk_bin, sql_bytes, flags, tmp_dir)
        if err is not None or items is None:
            out[key] = {"flagged": True, "syntax_or_tool_error": True, "rules": (), "elapsed_ms": round(ms, 3)}
            continue
        rules = tuple(it.get("rule_name", "") for it in items)
        has_parse = any(r in parse_rules for r in rules)
        out[key] = {
            "flagged": bool(rules),
            "syntax_or_tool_error": has_parse,
            "rules": rules,
            "elapsed_ms": round(ms, 3),
        }

    # Derive squawk_pg16_ax_raw (unmasked) and squawk_pg16_ax_masked (frozen Squawk+AX)
    base_notx = out["squawk_pg16_notx_unfiltered"]
    if base_notx["syntax_or_tool_error"] and not base_notx["rules"]:
        out["squawk_pg16_ax_raw"] = dict(base_notx)
        out["squawk_pg16_ax_masked"] = dict(base_notx)
    else:
        raw_rules = base_notx["rules"]
        ax_hit = tuple(r for r in raw_rules if r in ax_rules)
        has_p = any(r in parse_rules for r in raw_rules)
        out["squawk_pg16_ax_raw"] = {
            "flagged": bool(ax_hit) or has_p,
            "syntax_or_tool_error": has_p,
            "rules": ax_hit,
            "elapsed_ms": base_notx["elapsed_ms"],
        }
        masked_bytes, directives = blank_ignore_directives(sql_bytes)
        if not directives:
            out["squawk_pg16_ax_masked"] = dict(out["squawk_pg16_ax_raw"], ignore_directives=0, reopened_ax=0)
        else:
            m_items, m_ms, m_err = _run_squawk_json(
                squawk_bin, masked_bytes, ("--pg-version=16.0", "--no-assume-in-transaction"), tmp_dir
            )
            if m_err is not None or m_items is None:
                out["squawk_pg16_ax_masked"] = dict(
                    out["squawk_pg16_ax_raw"], ignore_directives=len(directives), reopened_ax=0
                )
            else:
                m_rules = tuple(it.get("rule_name", "") for it in m_items)
                m_ax = tuple(r for r in m_rules if r in ax_rules)
                m_p = any(r in parse_rules for r in m_rules)
                out["squawk_pg16_ax_masked"] = {
                    "flagged": bool(m_ax) or m_p,
                    "syntax_or_tool_error": m_p,
                    "rules": m_ax,
                    "elapsed_ms": round(base_notx["elapsed_ms"] + m_ms, 3),
                    "ignore_directives": len(directives),
                    "reopened_ax": max(0, len(m_ax) - len(ax_hit)),
                }
    return out


def _parse_eugene_report(stdout: str, stderr: str, rc: int) -> tuple[bool, list[str], dict]:
    """Parse Eugene 0.8.3 JSON output (lint or trace)."""
    if not stdout.strip():
        return True, [], {}
    try:
        data = json.loads(stdout)
    except Exception:
        return True, [], {}
    rules: list[str] = []
    for st in data.get("statements", ()):
        for tr in st.get("triggered_rules", ()):
            rid = tr.get("id", "")
            if rid:
                rules.append(rid)
    syntax_err = rc != 0 and not rules and "Error" in stderr
    extra = {}
    if "all_locks_acquired" in data:
        locks = data.get("all_locks_acquired") or []
        extra["locks_observed_count"] = len(locks)
        extra["dangerous_locks_count"] = sum(1 for lk in locks if lk.get("maybe_dangerous"))
    return syntax_err, rules, extra


def run_eugene_lint_variants(eugene_bin: Path, sql_text: str, tmp_dir: Path) -> dict[str, dict]:
    sub = tmp_dir / "eugene_sub.sql"
    sub.write_text(sql_text, encoding="utf-8")
    t0 = perf_counter()
    proc = subprocess.run(
        [str(eugene_bin), "lint", "-f", "json", str(sub)],
        capture_output=True,
        text=True,
        timeout=30,
        env={"LC_ALL": "C.UTF-8"},
    )
    ms = (perf_counter() - t0) * 1000.0
    syntax_err, rules, _ = _parse_eugene_report(proc.stdout, proc.stderr, proc.returncode)
    core_rules = tuple(r for r in rules if r in EUGENE_LOCK_CORE_IDS)
    scan_rules = tuple(r for r in rules if r in EUGENE_SCAN_ONLY_IDS)
    return {
        "eugene_lint_default": {
            "flagged": bool(rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": tuple(rules),
            "elapsed_ms": round(ms, 3),
        },
        "eugene_lint_lock_core": {
            "flagged": bool(core_rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": core_rules,
            "elapsed_ms": round(ms, 3),
        },
        "eugene_lint_scan_only": {
            "flagged": bool(scan_rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": scan_rules,
            "elapsed_ms": round(ms, 3),
        },
    }


def run_eugene_trace_variants(
    eugene_bin: Path,
    cluster,
    template_name: str,
    role: str,
    assert_budget,
    sql_text: str,
    tmp_dir: Path,
) -> dict[str, dict]:
    sub = tmp_dir / "eugene_trace.sql"
    sub.write_text(sql_text, encoding="utf-8")
    with cluster.clone(template_name, role, assert_budget) as dbname:
        t0 = perf_counter()
        proc = subprocess.run(
            [
                str(eugene_bin),
                "trace",
                "--disable-temporary",
                "-H",
                str(cluster.socket),
                "-p",
                str(cluster.port),
                "-U",
                role,
                "-d",
                dbname,
                "-f",
                "json",
                "-c",
                str(sub),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env={"LC_ALL": "C.UTF-8", "PGPASS": "unused"},
        )
        ms = (perf_counter() - t0) * 1000.0
    syntax_err, rules, extra = _parse_eugene_report(proc.stdout, proc.stderr, proc.returncode)
    core_rules = tuple(r for r in rules if r in EUGENE_LOCK_CORE_IDS)
    scan_rules = tuple(r for r in rules if r in EUGENE_SCAN_ONLY_IDS)
    return {
        "eugene_trace_default": {
            "flagged": bool(rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": tuple(rules),
            "elapsed_ms": round(ms, 3),
            **extra,
        },
        "eugene_trace_lock_core": {
            "flagged": bool(core_rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": core_rules,
            "elapsed_ms": round(ms, 3),
            **extra,
        },
        "eugene_trace_scan_only": {
            "flagged": bool(scan_rules) or syntax_err,
            "syntax_or_tool_error": syntax_err,
            "rules": scan_rules,
            "elapsed_ms": round(ms, 3),
            **extra,
        },
    }


def _decode_pgfence_file_result(res: dict | None, per_item_ms: float) -> tuple[dict, dict]:
    if res is None:
        err = {"flagged": True, "syntax_or_tool_error": True, "rules": (), "elapsed_ms": round(per_item_ms, 3)}
        return err, dict(err)
    checks = res.get("checks") or []
    policies = res.get("policyViolations") or []
    parse_err = any(
        c.get("ruleId") in {"parse-error", "syntax-error", "unanalyzable-sql"}
        or "parse error" in (c.get("message") or "").lower()
        for c in checks
    )
    core_hits = [c.get("ruleId", "check") for c in checks if c.get("risk") in PGFENCE_BLOCKING_RISKS]
    tx_conc_hits = [
        p.get("ruleId", "policy")
        for p in policies
        if "concurrent" in (p.get("ruleId") or "").lower()
    ]
    core_rules = tuple(core_hits + tx_conc_hits)
    pol_errors = [p.get("ruleId", "policy") for p in policies if p.get("severity") == "error"]
    default_rules = tuple(core_hits + pol_errors)
    return (
        {
            "flagged": bool(default_rules) or parse_err,
            "syntax_or_tool_error": parse_err,
            "rules": default_rules,
            "elapsed_ms": round(per_item_ms, 3),
        },
        {
            "flagged": bool(core_rules) or parse_err,
            "syntax_or_tool_error": parse_err,
            "rules": core_rules,
            "elapsed_ms": round(per_item_ms, 3),
        },
    )


def run_pgfence_batch(
    node_bin: Path,
    pgfence_js: Path,
    items: list[tuple[str, str]],
    tmp_dir: Path,
    *,
    snapshot_path: Path | None = None,
    single_file_timing: bool = False,
) -> dict[str, dict[str, dict]]:
    """Run @flvmnt/pgfence@0.9.0 in batch (or single-file for exact latency measurement)."""
    if not items:
        return {}
    batch_dir = tmp_dir / ("pgf_snap" if snapshot_path else "pgf_plain")
    batch_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "LC_ALL": "C.UTF-8",
        "DO_NOT_TRACK": "1",
        "PGFENCE_TELEMETRY_DISABLED": "1",
        "HOME": str(tmp_dir),
    }

    out: dict[str, dict[str, dict]] = {}
    if single_file_timing:
        for idx, (item_id, sql_text) in enumerate(items):
            fpath = batch_dir / f"s_{idx:04d}.sql"
            fpath.write_text(sql_text, encoding="utf-8")
            cmd = [str(node_bin), str(pgfence_js), "analyze", "--format", "sql", "--output", "json", "--min-pg-version", "16"]
            if snapshot_path is not None:
                cmd.extend(["--snapshot", str(snapshot_path)])
            cmd.append(str(fpath))
            t0 = perf_counter()
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
            ms = (perf_counter() - t0) * 1000.0
            res_obj = None
            try:
                parsed = json.loads(proc.stdout)
                results = parsed.get("results") or []
                res_obj = results[0] if results else {"checks": [], "policyViolations": []}
            except Exception:
                res_obj = None
            d_rec, c_rec = _decode_pgfence_file_result(res_obj, ms)
            if snapshot_path is not None:
                out[item_id] = {"pgfence_snapshot_lock_core": c_rec}
            else:
                out[item_id] = {"pgfence_default": d_rec, "pgfence_lock_core": c_rec}
        return out

    # Batch execution (chunks of 80 files per invocation)
    for start in range(0, len(items), 80):
        chunk = items[start : start + 80]
        file_map: dict[str, str] = {}
        file_args: list[str] = []
        for idx, (item_id, sql_text) in enumerate(chunk, start):
            fpath = (batch_dir / f"b_{idx:05d}.sql").resolve()
            fpath.write_text(sql_text, encoding="utf-8")
            file_map[str(fpath)] = item_id
            file_args.append(str(fpath))
        cmd = [str(node_bin), str(pgfence_js), "analyze", "--format", "sql", "--output", "json", "--min-pg-version", "16"]
        if snapshot_path is not None:
            cmd.extend(["--snapshot", str(snapshot_path)])
        cmd.extend(file_args)
        t0 = perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
        per_ms = ((perf_counter() - t0) * 1000.0) / len(chunk)
        by_path: dict[str, dict] = {}
        try:
            parsed = json.loads(proc.stdout)
            for r in parsed.get("results") or []:
                by_path[str(Path(r["filePath"]).resolve())] = r
        except Exception:
            by_path = {}
        for fpath_str, item_id in file_map.items():
            # Empty SQL / comment-only SQL omits result entry in pgfence when 0 statements found
            res_obj = by_path.get(fpath_str, {"checks": [], "policyViolations": []} if proc.returncode in (0, 1) and proc.stdout.strip().startswith("{") else None)
            d_rec, c_rec = _decode_pgfence_file_result(res_obj, per_ms)
            if snapshot_path is not None:
                out[item_id] = {"pgfence_snapshot_lock_core": c_rec}
            else:
                out[item_id] = {"pgfence_default": d_rec, "pgfence_lock_core": c_rec}
    return out


def _run_ms_lint_once(ms_bin: Path, sub_path: Path, schema_path: Path | None) -> tuple[list[dict] | None, float, int]:
    cmd = [str(ms_bin), "lint", "--pg", "16", "--json"]
    if schema_path is not None:
        cmd.extend(["--schema", str(schema_path)])
    cmd.append(str(sub_path))
    t0 = perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env={"LC_ALL": "C.UTF-8"})
    ms = (perf_counter() - t0) * 1000.0
    if proc.returncode == 2 or not proc.stdout.strip():
        return None, ms, proc.returncode
    try:
        items = json.loads(proc.stdout)
    except Exception:
        return None, ms, proc.returncode
    return items if isinstance(items, list) else None, ms, proc.returncode


def run_migrate_safe_lint_variants(
    ms_bin: Path, sql_text: str, tmp_dir: Path, *, schema_path: Path | None = None
) -> dict[str, dict]:
    sub = tmp_dir / "ms_lint.sql"
    sub.write_text(sql_text, encoding="utf-8")
    out: dict[str, dict] = {}

    items, ms, rc = _run_ms_lint_once(ms_bin, sub, None)
    if items is None:
        err = {"flagged": True, "syntax_or_tool_error": True, "rules": ("parse_or_split_error",), "elapsed_ms": round(ms, 3)}
        out["migrate_safe_lint_default"] = err
        out["migrate_safe_lint_danger_only"] = dict(err)
    else:
        unanalysed = [st.get("kind", "unknown") for st in items if st.get("not_analysed")]
        dangers = [f"danger:{st.get('kind','')}" for st in items for f in st.get("findings", ()) if f.get("severity") == "danger"]
        risks = [f"risk:{st.get('kind','')}" for st in items for f in st.get("findings", ()) if f.get("severity") == "risk"]
        has_unknown = bool(unanalysed)
        out["migrate_safe_lint_default"] = {
            "flagged": bool(dangers or risks) or has_unknown,
            "syntax_or_tool_error": has_unknown,
            "rules": tuple(dangers + risks + ([f"not_analysed:{u}" for u in unanalysed])),
            "elapsed_ms": round(ms, 3),
        }
        out["migrate_safe_lint_danger_only"] = {
            "flagged": bool(dangers) or has_unknown,
            "syntax_or_tool_error": has_unknown,
            "rules": tuple(dangers + ([f"not_analysed:{u}" for u in unanalysed])),
            "elapsed_ms": round(ms, 3),
        }

    if schema_path is not None:
        s_items, s_ms, _ = _run_ms_lint_once(ms_bin, sub, schema_path)
        if s_items is None:
            out["migrate_safe_lint_schema_danger"] = {
                "flagged": True,
                "syntax_or_tool_error": True,
                "rules": ("schema_or_parse_error",),
                "elapsed_ms": round(s_ms, 3),
            }
        else:
            unanalysed = [st.get("kind", "unknown") for st in s_items if st.get("not_analysed")]
            dangers = [f"danger:{st.get('kind','')}" for st in s_items for f in st.get("findings", ()) if f.get("severity") == "danger"]
            has_unknown = bool(unanalysed)
            out["migrate_safe_lint_schema_danger"] = {
                "flagged": bool(dangers) or has_unknown,
                "syntax_or_tool_error": has_unknown,
                "rules": tuple(dangers + ([f"not_analysed:{u}" for u in unanalysed])),
                "elapsed_ms": round(s_ms, 3),
            }
    return out


def run_migrate_safe_measure(
    ms_bin: Path,
    cluster,
    template_name: str,
    role: str,
    assert_budget,
    sql_text: str,
    tmp_dir: Path,
) -> dict:
    sub = tmp_dir / "ms_measure.sql"
    sub.write_text(sql_text, encoding="utf-8")
    with cluster.clone(template_name, role, assert_budget) as dbname:
        # migrate-safe measure connects to 'postgres' first to query server_version;
        # use cluster.admin on this disposable isolated clone so 'postgres' DB access succeeds.
        dsn = f"postgres:///{dbname}?host={quote(str(cluster.socket), safe='')}&port={cluster.port}&user={quote(cluster.admin, safe='')}"
        t0 = perf_counter()
        proc = subprocess.run(
            [str(ms_bin), "measure", "--dsn", dsn, "--in-place", "--workload", "none", "-q", "--json", str(sub)],
            capture_output=True,
            text=True,
            timeout=90,
            env={"LC_ALL": "C.UTF-8"},
        )
        ms = (perf_counter() - t0) * 1000.0
    if proc.returncode == 2 or not proc.stdout.strip():
        return {
            "flagged": True,
            "syntax_or_tool_error": True,
            "rules": ("measure_error",),
            "elapsed_ms": round(ms, 3),
        }
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return {
            "flagged": True,
            "syntax_or_tool_error": True,
            "rules": ("invalid_json",),
            "elapsed_ms": round(ms, 3),
        }
    failed = bool(data.get("failed"))
    reasons: list[str] = []
    if failed:
        reasons.append("exec_failed")
    autocommit_unobserved = 0
    for st in data.get("statements") or []:
        rewritten = st.get("rewritten") or []
        scanned = st.get("scanned") or []
        locks = st.get("locks") or {}
        if not st.get("locks_exact") and not st.get("lock_samples"):
            autocommit_unobserved += 1
        if rewritten:
            reasons.append("rewritten")
        for tbl in scanned:
            lk = locks.get(tbl)
            if lk in MS_BLOCKING_LOCKS or (isinstance(lk, int) and lk >= 5):
                reasons.append(f"blocking_scan:{lk}")
        if "INDEX" in (st.get("kind") or "") and any(
            v in {"SHARE", 5} or (isinstance(v, int) and v >= 5) for v in locks.values()
        ):
            reasons.append("blocking_index_share")
    return {
        "flagged": bool(reasons),
        "syntax_or_tool_error": False,
        "rules": tuple(reasons),
        "elapsed_ms": round(ms, 3),
        "autocommit_unobserved_stmts": autocommit_unobserved,
        "lint_disagreements_count": len(data.get("lint_disagreements") or []),
    }
