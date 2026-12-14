"""Read sealed labels and extraction bytes, without inspecting timing results."""

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import random


SEED = 20261206
QUOTAS = dict(tn=4, cd=4, snn=3, uui=3, fk=3, ci=2, at_pass_31pro=1)
ARMS = {"catalog_squawk": "catalog_squawk", "squawk_k3": "squawk_k3", "default": "default"}
EVENT = dict(snn="E5", uui="E3", fk="E4", ci="E3")
AT_PASS_OP = "healthchecks:api:0093_alter_check_failure_kw:1"
AT_PASS_MODEL = "gemini-3.1-pro-preview"


def read_json(path):
    return json.loads(path.read_bytes())


def digest(raw):
    return sha256(raw).hexdigest()


def trajectory(run, op_id):
    return read_json(run / (digest(op_id.encode("utf-8")) + ".json"))


@dataclass(frozen=True)
class Turn:
    arm: str
    number: int
    label: str
    events: tuple
    configuration: str
    archive_sha256: str
    sql_sha256: str
    sql: str = field(repr=False)

    def public(self):
        return {
            "arm": self.arm, "turn": self.number, "class": self.label,
            "events": self.events, "configuration": self.configuration,
            "archive_sha256": self.archive_sha256, "sql_sha256": self.sql_sha256,
        }


@dataclass(frozen=True)
class Pair:
    stratum: str
    op_id: str
    family: str
    c4: Turn
    c3: Turn

    def public(self):
        return {
            "stratum": self.stratum, "op_id": self.op_id, "family": self.family,
            "c4": self.c4.public(), "c3": self.c3.public(),
        }


def load_turn(runs, configuration, op_id, arm, score):
    number = score["turn"]
    archive = (runs / configuration / (digest(op_id.encode()) + ".json")).read_bytes()
    record = json.loads(archive)
    if record.get("op_id") != op_id:
        raise ValueError("trajectory operation does not match score")
    attempts = {attempt["turn"]: attempt["extraction"] for attempt in record["attempts"]}
    extraction = attempts[number]
    source = extraction["sql"]
    if not source.strip() or (extraction["truncated"] and not extraction["closed_fence"]):
        raise ValueError("scored extraction is incomplete")
    sql_hash = digest(source.encode("utf-8"))
    if extraction.get("sql_sha256", sql_hash) != sql_hash:
        raise ValueError("retained SQL digest differs from extraction digest")
    return Turn(arm, number, score["class"], tuple(score["subclasses"]), configuration,
                digest(archive), sql_hash, source)


def final_score(case):
    final = case["final"]
    return {"turn": final["best_turn"], "class": final["class"], "subclasses": final["subclasses"]}


def eligible(migguard_repair, other, arm):
    if migguard_repair["final"].get("class") != "C4" or other["final"].get("class") != "C3":
        return False
    c4, c3 = final_score(migguard_repair), final_score(other)
    layer = migguard_repair["layer"]
    if layer == "tn":
        return (
            arm in ("catalog_squawk", "squawk_k3") and c4["turn"] == 0 and c3["turn"] > 0
            and bool({"E1", "E2"}.intersection(c3["subclasses"]))
            and other["turns"][0]["class"] == "C4"
            and bool(other["turns"][0]["ax_warning"])
        )
    if layer == "cd":
        return set(c3["subclasses"]) in ({"E2"}, {"E2", "E5"})
    return layer in EVENT and EVENT[layer] in c3["subclasses"]


def holdout_pairs(matrix, runs):
    pairs = []
    for family, paths in sorted(read_json(matrix).items()):
        scores = {arm: read_json(matrix.parent / paths[mode])
                  for arm, mode in {"migguard_repair": "migguard_repair", **ARMS}.items()}
        cases = {arm: {row["op_id"]: row for row in score["cases"]}
                 for arm, score in scores.items()}
        for op_id, migguard_repair in sorted(cases["migguard_repair"].items()):
            for arm in ARMS:
                other = cases[arm][op_id]
                if eligible(migguard_repair, other, arm):
                    pairs.append(Pair(
                        migguard_repair["layer"], op_id, family,
                        load_turn(runs, scores["migguard_repair"]["configuration"], op_id, "migguard_repair", final_score(migguard_repair)),
                        load_turn(runs, scores[arm]["configuration"], op_id, arm, final_score(other)),
                    ))
    return pairs


def at_pass_pair(run_roots, score_paths):
    """The Stage-2C report refers to the original Day-1 O trajectory."""
    filename = digest(AT_PASS_OP.encode()) + ".json"
    matches = {}
    for root in run_roots:
        for path in sorted(root.glob("*/" + filename)):
            record = read_json(path)
            if (record.get("model"), record.get("mode")) == (AT_PASS_MODEL, "migguard_repair"):
                matches[path.parent.name] = path.parent.parent
    if len(matches) != 1:
        raise ValueError("expected exactly one archived Gemini 3.1-Pro O trajectory")
    configuration, root = next(iter(matches.items()))
    for path in score_paths:
        data = read_json(path)
        group = next((g for g in data.get("configurations", [data])
                      if g.get("configuration") == configuration), None)
        if group is not None:
            case = next(row for row in group["cases"] if row["op_id"] == AT_PASS_OP)
            turns = {turn["turn"]: turn for turn in case["turns"]}
            if turns[0]["class"] != "C3" or turns[1]["class"] != "C4":
                raise ValueError("sealed AT_PASS labels differ")
            # The older detailed score export retained only classes. The E5
            # subtype is documented in the frozen Stage-2C audit for this case.
            turns[0] = {"subclasses": ("E5",), **turns[0]}
            turns[1] = {"subclasses": (), **turns[1]}
            if "E5" not in turns[0]["subclasses"]:
                raise ValueError("sealed AT_PASS subtype differs")
            break
    else:
        raise ValueError("sealed AT_PASS score file unavailable")
    return Pair("at_pass_31pro", AT_PASS_OP, AT_PASS_MODEL,
                load_turn(root, configuration, AT_PASS_OP, "migguard_repair", turns[1]),
                load_turn(root, configuration, AT_PASS_OP, "migguard_repair", turns[0]))


def ordered_pools(pairs):
    """Shuffle stable source coordinates within each arm-priority tier."""
    pairs = tuple(pairs)
    pools = {name: [] for name in QUOTAS}
    for stratum, pool in pools.items():
        rng = random.Random(SEED)
        for arm in (*ARMS, "migguard_repair"):
            bucket = sorted(
                (p for p in pairs if p.stratum == stratum and p.c3.arm == arm),
                key=lambda p: (p.op_id, p.family, p.c4.sql_sha256, p.c3.sql_sha256),
            )
            rng.shuffle(bucket)
            pool.extend(bucket)
    return pools


def pool_summary(pools):
    return {
        stratum: {"quota": QUOTAS[stratum], "unique_tasks": len({pair.op_id for pair in pool}),
                  "candidate_pairs_by_arm": dict(Counter(pair.c3.arm for pair in pool))}
        for stratum, pool in pools.items()
    }
