"""Read-only loader for all P0-2 evaluation suites on the evaluation host (0 mutations to frozen files)."""

import sys

sys.dont_write_bytecode = True

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random

SEED = 20261206
FRAME_SHA = "b5e0b5ae7c5337b2af68dbc06945d3a10962c0ab035a73ecbccd9e0b69939"  # prefix-checked below
EXACT_FRAME_SHA = "b5e0b5ae7c5337b2af68dbc06945d3a10962c0ab035a73ecbccd9e0a0eb69939"
EXACT_G1_ORACLE_SHA = "c2be7876587db28deebeb938e0b7e01746a2c550dac9dd885bdbcf316a66a4aa"
EXACT_ALEMBIC_RSTAR_SHA = "48cc4bd365a3af28b196739ceb888bc7507c1572f3b688192d92daffc3925330"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class EvalItem:
    suite: str
    item_id: str
    framework: str  # 'django' | 'alembic'
    op_id: str
    layer: str
    variant_tag: str
    sql: str
    expected_class: str | None = None
    expected_subclasses: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


def load_django_evidence(evidence_dir: Path, op_id: str) -> dict:
    h = sha256_bytes(op_id.encode("utf-8"))
    path = evidence_dir / f"{h}.json"
    data = json.loads(path.read_bytes())
    if data["operation_id"] != op_id:
        raise ValueError(f"evidence operation_id mismatch for {op_id}")
    orm = data["V6_inputs"]["original"]
    d_sql = "\n;\n".join((*orm["immediate"], *orm["deferred"]))
    if sha256_bytes(d_sql.encode("utf-8")) != data["handoff"]["d_sql_sha256"]:
        raise ValueError(f"d_sql digest mismatch for {op_id}")
    ref_raw = data["reference_sql"]
    ref_sql = ref_raw[0] if isinstance(ref_raw, list) else ref_raw
    if sha256_bytes(ref_sql.encode("utf-8")) != data["handoff"]["reference_sha256"]:
        raise ValueError(f"reference_sql digest mismatch for {op_id}")
    return {
        "op_id": op_id,
        "layer": data["candidate"]["layer"],
        "d_sql": d_sql,
        "rstar_sql": ref_sql,
        "raw": data,
    }


def collect_g1_suite(base_dir: Path) -> list[EvalItem]:
    from operators import g1b_cases

    f_raw = (base_dir / "F.json").read_bytes()
    if sha256_bytes(f_raw) != EXACT_FRAME_SHA:
        raise ValueError("F.json SHA-256 mismatch")
    frame = json.loads(f_raw)

    g1_raw = (base_dir / "G1-oracle.json").read_bytes()
    if sha256_bytes(g1_raw) != EXACT_G1_ORACLE_SHA:
        raise ValueError("G1-oracle.json SHA-256 mismatch")
    oracle = json.loads(g1_raw)

    ev_dir = base_dir / "frame-evidence"
    day1_ids = frame["lists"]["day1"]
    ev_cache = {op: load_django_evidence(ev_dir, op) for op in day1_ids}

    op_items = {
        op: {
            "id": op,
            "layer": ev_cache[op]["layer"],
            "reference_sql": ev_cache[op]["rstar_sql"],
            "operator_evidence": ev_cache[op]["raw"].get("operator_evidence", {}),
        }
        for op in day1_ids
    }
    computed_b = {f"{num:02}|{op}": (op, sel) for num, op, sel in g1b_cases(day1_ids, op_items)}

    items: list[EvalItem] = []
    for grp in ("a", "b", "c"):
        for row in oracle["groups"][grp]:
            cell_id = row["id"]
            exp = row["expected"]
            if grp == "a":
                op_id = cell_id
                sql = ev_cache[op_id]["rstar_sql"]
                vtag = "G1a_rstar"
            elif grp == "c":
                op_id = cell_id
                sql = ev_cache[op_id]["d_sql"]
                vtag = "G1c_d_sql"
            else:
                op_id, sel = computed_b[cell_id]
                sql = sel["mutation"] if isinstance(sel, dict) else sel.attack
                vtag = "G1b_adversarial"
            if sha256_bytes(sql.encode("utf-8")) != row["sql_sha256"]:
                raise ValueError(f"G1 SQL digest mismatch on {grp}:{cell_id}")
            items.append(
                EvalItem(
                    suite="g1_60",
                    item_id=f"{grp}:{cell_id}",
                    framework="django",
                    op_id=op_id,
                    layer=ev_cache[op_id]["layer"],
                    variant_tag=vtag,
                    sql=sql,
                    expected_class=exp["class"],
                    expected_subclasses=tuple(exp.get("subclasses", ())),
                    tags=(f"g1_{grp}",),
                )
            )
    if len(items) != 60:
        raise ValueError(f"Expected 60 G1 items, got {len(items)}")
    return items


def collect_django_cohort_d_rstar(base_dir: Path, cohort: str) -> list[EvalItem]:
    frame = json.loads((base_dir / "F.json").read_bytes())
    op_ids = frame["lists"][cohort]
    ev_dir = base_dir / "frame-evidence"
    suite_name = f"django_{cohort}_{len(op_ids) * 2}"
    items: list[EvalItem] = []
    for op_id in op_ids:
        ev = load_django_evidence(ev_dir, op_id)
        items.append(
            EvalItem(
                suite=suite_name,
                item_id=f"{op_id}::D",
                framework="django",
                op_id=op_id,
                layer=ev["layer"],
                variant_tag="D",
                sql=ev["d_sql"],
                tags=(f"{cohort}_D",),
            )
        )
        items.append(
            EvalItem(
                suite=suite_name,
                item_id=f"{op_id}::R*",
                framework="django",
                op_id=op_id,
                layer=ev["layer"],
                variant_tag="R*",
                sql=ev["rstar_sql"],
                expected_class="C4",
                tags=(f"{cohort}_Rstar",),
            )
        )
    return items


def collect_alembic_d_rstar(alembic_corpus: Path, rstar_path: Path) -> tuple[list[EvalItem], dict]:
    from alembic_cases import load_corpus

    rstar_raw = rstar_path.read_bytes()
    if sha256_bytes(rstar_raw) != EXACT_ALEMBIC_RSTAR_SHA:
        raise ValueError("alembic_rstar.json SHA-256 mismatch")
    refs = json.loads(rstar_raw)
    cases = load_corpus(alembic_corpus)
    items: list[EvalItem] = []
    for op_id, case in cases.items():
        ref = refs[op_id]
        d_script = case.d_sql
        r_script = case.d_sql if ref == case.native_sql else ref
        expected_d = "C3" if case.native_blocking and case.layer != "tr" else "C4"
        items.append(
            EvalItem(
                suite="alembic_76",
                item_id=f"{op_id}::D",
                framework="alembic",
                op_id=op_id,
                layer=case.layer,
                variant_tag="D",
                sql=d_script,
                expected_class=expected_d,
                tags=("alembic_D", f"tx_{case.transaction_mode}"),
            )
        )
        items.append(
            EvalItem(
                suite="alembic_76",
                item_id=f"{op_id}::R*",
                framework="alembic",
                op_id=op_id,
                layer=case.layer,
                variant_tag="R*",
                sql=r_script,
                expected_class="C4",
                tags=("alembic_Rstar",),
            )
        )
    if len(items) != 76:
        raise ValueError(f"Expected 76 Alembic D/R* items, got {len(items)}")
    return items, cases


def collect_targeted_and_llm_candidates(
    wild_root: Path, base_dir: Path, alembic_cases_map: dict
) -> list[EvalItem]:
    """Collect AT_PASS C3/C4 pairs + real LLM disagreements, static-FP regressions, and C2/C3/tn/cd strata."""
    items: list[EvalItem] = []
    seen_keys: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    candidate_records: dict[tuple[str, str, str], dict] = {}

    def register(framework: str, op_id: str, layer: str, sql: str, cls: str, subcls: tuple[str, ...], tag: str, item_hint: str):
        key = (framework, op_id, sql)
        seen_keys[key].add(tag)
        if key not in candidate_records:
            candidate_records[key] = {
                "framework": framework,
                "op_id": op_id,
                "layer": layer,
                "sql": sql,
                "expected_class": cls,
                "expected_subclasses": subcls,
                "item_hint": item_hint,
            }

    # 1. AT_PASS healthchecks:api:0093_alter_check_failure_kw:1 real Stage-2C trajectory + G1 pair.
    hc_op = "healthchecks:api:0093_alter_check_failure_kw:1"
    ev_dir = base_dir / "frame-evidence"
    hc_ev = load_django_evidence(ev_dir, hc_op)
    g1_oracle = json.loads((base_dir / "G1-oracle.json").read_bytes())
    from operators import g1b_cases
    frame = json.loads((base_dir / "F.json").read_bytes())
    day1_ids = frame["lists"]["day1"]
    day1_ev = {op: load_django_evidence(ev_dir, op) for op in day1_ids}
    op_items = {
        op: {
            "id": op,
            "layer": day1_ev[op]["layer"],
            "reference_sql": day1_ev[op]["rstar_sql"],
            "operator_evidence": day1_ev[op]["raw"].get("operator_evidence", {}),
        }
        for op in day1_ids
    }
    comp_b = {f"{num:02}|{op}": sel for num, op, sel in g1b_cases(day1_ids, op_items)}
    hc_g1b_sql = comp_b[f"11|{hc_op}"]["mutation"]
    register("django", hc_op, "snn", hc_g1b_sql, "C3", ("E5",), "at_pass_g1_c3", "hc0093_g1b_c3")
    register("django", hc_op, "snn", hc_ev["rstar_sql"], "C4", (), "at_pass_g1_c4", "hc0093_g1a_c4")

    # Search Day-1 / Stage-2C runs for gemini-3.1-pro on healthchecks:0093 and any '-- squawk-ignore' turns.
    hc_hash = sha256_bytes(hc_op.encode("utf-8"))
    for s2c_runs in (wild_root / "f2-phase2/runs", wild_root / "f2-phase2/stage2c/runs"):
        if not s2c_runs.is_dir():
            continue
        for run_dir in sorted(s2c_runs.iterdir()):
            if not run_dir.is_dir():
                continue
            meta_p = run_dir / "run_metadata.json"
            rmeta = json.loads(meta_p.read_bytes()) if meta_p.is_file() else {}
            if rmeta.get("cohort") == "holdout":
                continue
            f93 = run_dir / f"{hc_hash}.json"
            if f93.is_file():
                traj = json.loads(f93.read_bytes())
                mname = traj.get("model") or rmeta.get("model") or ""
                mode = traj.get("mode") or rmeta.get("mode") or ""
                if "3.1" in mname and mode == "migguard_repair":
                    for att in traj.get("attempts", ()):
                        sql = att["extraction"]["sql"]
                        turn = att["turn"]
                        if turn == 0 and sql.strip():
                            register("django", hc_op, "snn", sql, "C3", ("E5",), "at_pass_llm_31pro_t0_c3", "hc0093_31pro_t0")
                        elif turn == 1 and sql.strip():
                            register("django", hc_op, "snn", sql, "C4", (), "at_pass_llm_31pro_t1_c4", "hc0093_31pro_t1")
            ds_p = run_dir / "detailed_scores.json"
            if ds_p.is_file():
                ds_obj = json.loads(ds_p.read_bytes())
                for c_entry in ds_obj.get("cases", ()):
                    op_c = c_entry.get("op_id")
                    if not op_c or op_c not in day1_ev:
                        continue
                    tf = run_dir / (sha256_bytes(op_c.encode("utf-8")) + ".json")
                    if not tf.is_file():
                        continue
                    t_obj = json.loads(tf.read_bytes())
                    t_atts = t_obj.get("attempts", ())
                    for trn in c_entry.get("turns", ()):
                        ti = trn["turn"]
                        if ti < len(t_atts) and trn.get("class") in {"C2", "C3", "C4"}:
                            sq = t_atts[ti]["extraction"].get("sql", "")
                            if "squawk-ignore" in sq.lower():
                                register(
                                    "django",
                                    op_c,
                                    day1_ev[op_c]["layer"],
                                    sq,
                                    trn["class"],
                                    tuple(trn.get("subclasses", ())),
                                    "llm_squawk_ignore",
                                    f"day1_sqig_{op_c}_t{ti}",
                                )

    # 2. Holdout 260 sealed trajectories: all 21 B + 21 X static-FP regressions, O vs B/X disagreements,
    #    online-vs-offline disagreements, squawk-ignore directives, and stratified C2 / C3 / tn / cd pools.
    hm_path = wild_root / "f2-phase2/holdout-v242b/holdout-matrix.json"
    hm = json.loads(hm_path.read_bytes())
    runs_root = wild_root / "f2-phase2/runs"

    pool_c2: dict[str, list[tuple]] = defaultdict(list)
    pool_c3: dict[str, list[tuple]] = defaultdict(list)
    pool_tn_c4: list[tuple] = []
    pool_cd_overeng: list[tuple] = []

    def load_turn_sql(cfg_id: str, op_id: str, turn_idx: int) -> str | None:
        p = runs_root / cfg_id / (sha256_bytes(op_id.encode("utf-8")) + ".json")
        if not p.is_file():
            return None
        d = json.loads(p.read_bytes())
        atts = d.get("attempts", ())
        if turn_idx < len(atts):
            ext = atts[turn_idx]["extraction"]
            if not ext.get("truncated") or ext.get("closed_fence"):
                return ext["sql"]
        return None

    for model, arms in sorted(hm.items()):
        loaded_arms = {}
        for arm_key in ("squawk_k3", "catalog_squawk", "migguard_repair", "catalog_only", "default"):
            rel = arms.get(arm_key)
            if rel:
                ds = json.loads((hm_path.parent / rel).resolve().read_bytes())
                loaded_arms[arm_key] = (ds["configuration"], {c["op_id"]: c for c in ds["cases"]})

        b_cfg, b_cases = loaded_arms["squawk_k3"]
        x_cfg, x_cases = loaded_arms["catalog_squawk"]
        o_cfg, o_cases = loaded_arms["migguard_repair"]

        for op_id, oc in sorted(o_cases.items()):
            layer = oc.get("layer", "")
            bc = b_cases[op_id]
            xc = x_cases[op_id]

            # (i) 21 B static-FP regressions: t=0 C4 + ax_warning -> final C3
            if (
                bc.get("turns")
                and bc["turns"][0].get("class") == "C4"
                and bc["turns"][0].get("ax_warning")
                and bc["final"].get("class") == "C3"
            ):
                sql_t0 = load_turn_sql(b_cfg, op_id, 0)
                sql_fin = load_turn_sql(b_cfg, op_id, bc["final"]["best_turn"])
                if sql_t0:
                    register("django", op_id, layer, sql_t0, "C4", (), "b_static_fp_t0_c4", f"bfp0_{model}_{op_id}")
                if sql_fin:
                    register(
                        "django",
                        op_id,
                        layer,
                        sql_fin,
                        "C3",
                        tuple(bc["final"].get("subclasses", ())),
                        "b_static_fp_final_c3",
                        f"bfpF_{model}_{op_id}",
                    )

            # (ii) 21 X static-FP regressions: t=0 C4 + ax_warning -> final C3
            if (
                xc.get("turns")
                and xc["turns"][0].get("class") == "C4"
                and xc["turns"][0].get("ax_warning")
                and xc["final"].get("class") == "C3"
            ):
                sql_t0 = load_turn_sql(x_cfg, op_id, 0)
                sql_fin = load_turn_sql(x_cfg, op_id, xc["final"]["best_turn"])
                if sql_t0:
                    register("django", op_id, layer, sql_t0, "C4", (), "x_static_fp_t0_c4", f"xfp0_{model}_{op_id}")
                if sql_fin:
                    register(
                        "django",
                        op_id,
                        layer,
                        sql_fin,
                        "C3",
                        tuple(xc["final"].get("subclasses", ())),
                        "x_static_fp_final_c3",
                        f"xfpF_{model}_{op_id}",
                    )

            # (iii) Executable final-winner disagreements between O and X (or O and B on C3 vs C4)
            o_cls, x_cls, b_cls = oc["final"].get("class"), xc["final"].get("class"), bc["final"].get("class")
            if o_cls != x_cls and o_cls in {"C2", "C3", "C4"} and x_cls in {"C2", "C3", "C4"}:
                o_sql = load_turn_sql(o_cfg, op_id, oc["final"]["best_turn"])
                x_sql = load_turn_sql(x_cfg, op_id, xc["final"]["best_turn"])
                if o_sql:
                    register(
                        "django",
                        op_id,
                        layer,
                        o_sql,
                        o_cls,
                        tuple(oc["final"].get("subclasses", ())),
                        "ox_disagree_migguard_repair",
                        f"oxO_{model}_{op_id}",
                    )
                if x_sql:
                    register(
                        "django",
                        op_id,
                        layer,
                        x_sql,
                        x_cls,
                        tuple(xc["final"].get("subclasses", ())),
                        "ox_disagree_x",
                        f"oxX_{model}_{op_id}",
                    )
            elif o_cls != b_cls and {o_cls, b_cls} == {"C3", "C4"}:
                b_sql = load_turn_sql(b_cfg, op_id, bc["final"]["best_turn"])
                if b_sql:
                    register(
                        "django",
                        op_id,
                        layer,
                        b_sql,
                        b_cls,
                        tuple(bc["final"].get("subclasses", ())),
                        "ob_c3c4_disagree_b",
                        f"obB_{model}_{op_id}",
                    )

            # (iv) Online-vs-R* boundary cases in O (e.g., the 2 qwen3.5-27b cases)
            for t in oc.get("turns", ()):
                if t.get("online_pass") is not None and t.get("class") in {"C2", "C3", "C4"}:
                    if bool(t["online_pass"]) != (t["class"] == "C4"):
                        tsql = load_turn_sql(o_cfg, op_id, t["turn"])
                        if tsql:
                            register(
                                "django",
                                op_id,
                                layer,
                                tsql,
                                t["class"],
                                tuple(t.get("subclasses", ())),
                                "online_rstar_boundary",
                                f"onl_{model}_{op_id}_t{t['turn']}",
                            )

            # Collect candidate pools for stratified sampling + squawk-ignore scan
            for arm_tag, (cfg_id, cases_dict) in loaded_arms.items():
                cc = cases_dict[op_id]
                p = runs_root / cfg_id / (sha256_bytes(op_id.encode("utf-8")) + ".json")
                if not p.is_file():
                    continue
                traj = json.loads(p.read_bytes())
                atts = traj.get("attempts", ())
                for t in cc.get("turns", ()):
                    t_idx = t["turn"]
                    if t_idx >= len(atts):
                        continue
                    ext = atts[t_idx]["extraction"]
                    sql = ext.get("sql", "")
                    if not sql.strip() or (ext.get("truncated") and not ext.get("closed_fence")):
                        continue
                    t_cls = t.get("class")
                    t_sub = tuple(t.get("subclasses", ()))
                    if "squawk-ignore" in sql.lower() and t_cls in {"C2", "C3", "C4"}:
                        register(
                            "django",
                            op_id,
                            layer,
                            sql,
                            t_cls,
                            t_sub,
                            "llm_squawk_ignore",
                            f"sqig_{model}_{arm_tag}_{op_id}_t{t_idx}",
                        )
                    if t_cls == "C2" and t_sub:
                        pool_c2[t_sub[0]].append((op_id, layer, sql, t_sub, f"c2_{t_sub[0]}_{model}_{op_id}_t{t_idx}"))
                    elif t_cls == "C3" and t_sub:
                        for sc in t_sub:
                            pool_c3[sc].append((op_id, layer, sql, t_sub, f"c3_{sc}_{model}_{op_id}_t{t_idx}"))
                        if layer == "cd" and ("E2" in t_sub or "E5" in t_sub):
                            pool_cd_overeng.append((op_id, layer, sql, t_sub, f"cd_oe_{model}_{op_id}_t{t_idx}"))
                    elif t_cls == "C4" and layer == "tn" and arm_tag == "migguard_repair" and t_idx == 0:
                        pool_tn_c4.append((op_id, layer, sql, (), f"tn_c4_{model}_{op_id}"))

    # Deterministic stratified sampling from pools (deduplicated by (op_id, sql))
    rng = random.Random(SEED)

    def sample_unique(pool: list[tuple], k: int, exp_cls: str, tag: str):
        unique_map = {}
        for row in pool:
            ukey = (row[0], row[2])
            if ukey not in unique_map:
                unique_map[ukey] = row
        ordered = sorted(unique_map.values(), key=lambda x: (x[0], sha256_bytes(x[2].encode("utf-8"))))
        chosen = ordered if len(ordered) <= k else rng.sample(ordered, k)
        for op_id, layer, sql, sub, hint in sorted(chosen, key=lambda x: x[4]):
            register("django", op_id, layer, sql, exp_cls, sub, tag, hint)

    for sc in sorted(pool_c2):
        sample_unique(pool_c2[sc], 20, "C2", f"stratified_c2_{sc}")
    for sc in sorted(pool_c3):
        sample_unique(pool_c3[sc], 15, "C3", f"stratified_c3_{sc}")
    sample_unique(pool_tn_c4, 25, "C4", "stratified_tn_widen_c4")
    sample_unique(pool_cd_overeng, 20, "C3", "stratified_cd_backfill_c3")

    # 3. Alembic 38 live-v1 trajectories: include ALL disagreements & C3 turns (including mlflow tr helper-CHECK E4!).
    al_scores_dir = wild_root / "f2-alembic/repair-kit/results/live-v1/scores"
    al_live_dir = wild_root / "f2-alembic/repair-kit/results/live-v1"
    if al_scores_dir.is_dir():
        for score_file in sorted(al_scores_dir.glob("*.json")):
            fam = score_file.stem
            sdata = json.loads(score_file.read_bytes())
            by_op_arm = {(r["op_id"], r["arm"]): r for r in sdata.get("rows", ())}
            for op_id, case in sorted(alembic_cases_map.items()):
                o_row = by_op_arm.get((op_id, "migguard_repair"))
                x_row = by_op_arm.get((op_id, "catalog_squawk"))
                b_row = by_op_arm.get((op_id, "squawk_k3"))
                for arm_name, r in (("migguard_repair", o_row), ("catalog_squawk", x_row), ("squawk_k3", b_row)):
                    if not r:
                        continue
                    art = al_live_dir / fam / f"{op_id}.{arm_name}.json"
                    if not art.is_file():
                        continue
                    rec = json.loads(art.read_bytes())
                    atts = rec.get("attempts", ())
                    for t in r.get("turns", ()):
                        t_idx = t["turn"]
                        if t_idx >= len(atts):
                            continue
                        ext = atts[t_idx]["extraction"]
                        sql = ext.get("sql", "")
                        if not sql.strip() or (ext.get("truncated") and not ext.get("closed_fence")):
                            continue
                        cls = t.get("class")
                        sub = tuple(t.get("subclasses", ()))
                        if cls in {"C2", "C3"} or (
                            o_row and x_row and o_row["final"].get("class") != x_row["final"].get("class")
                            and t_idx == r["final"].get("best_turn")
                        ):
                            tag = "alembic_llm_tr_check_e4" if (case.layer == "tr" and "E4" in sub) else f"alembic_llm_{cls.lower()}"
                            register("alembic", op_id, case.layer, sql, cls, sub, tag, f"al_{fam}_{arm_name}_{op_id}_t{t_idx}")

    for idx, (key, meta) in enumerate(
        sorted(candidate_records.items(), key=lambda kv: (kv[0][0], kv[0][1], sha256_bytes(kv[0][2].encode("utf-8")))),
        1,
    ):
        tags = tuple(sorted(seen_keys[key]))
        items.append(
            EvalItem(
                suite="llm_and_hard_cases",
                item_id=f"cand_{idx:04d}::{meta['item_hint']}",
                framework=meta["framework"],
                op_id=meta["op_id"],
                layer=meta["layer"],
                variant_tag=meta["expected_class"] or "cand",
                sql=meta["sql"],
                expected_class=meta["expected_class"],
                expected_subclasses=meta["expected_subclasses"],
                tags=tags,
            )
        )
    return items
