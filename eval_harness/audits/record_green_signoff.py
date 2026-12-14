"""Record first-author adjudication against the frozen Green audit ballots."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "green_3family_author_signoff.json"
FROZEN = {
    "main": ("green_blind_audit_150", {"forward": 100, "reverse": 50}, {
        "input": "c3081875c97b83e25b9c11a1392d8d1e11e0519cc6baa1021de1bc792be27570",
        "opus": "c24248835744cbc3b27460d8f51de309d6d8e47138b997a1e2a2cf935daf4a37",
        "astra": "b27500b19eed91f93b03320b6913866913fd88efff496c4e938a5b5799c68743",
        "carbon": "cb4c5a32c9d641758c58584e7129176610141e11311f39a13d6aca09c97964b1",
    }),
    "catsq": ("green_blind_audit_50_catsq", {"forward": 50, "reverse": 0}, {
        "input": "42bdfa4b98447db0a3543b2c0945c3e7b348e7dfaaedf295520fe519534df3fc",
        "opus": "4ab990fad9d4b2b2e3d661ddf13db30fd9209835fdec71c19468a9f24998d6d5",
        "astra": "0ee1d86abae2f105c3c42fd039837424ca1d83e560c6ca386a2e64762b82ba06",
        "carbon": "00ba14df1d6227d587a431d066bc592a4027c26531dee019c029ee0942af1719",
    }),
}
FAMILIES = {"opus": "Claude", "astra": "Codex", "carbon": "Gemini"}
VERDICTS = {
    "forward": (
        "equivalent", "equivalent_transient_note", "borderline_concurrency",
        "divergent_failure_domain",
    ),
    "reverse": (
        "true_semantic_break", "true_catalog_divergence", "debatable_strictness",
        "false_rejection",
    ),
}


def load_audits(root=ROOT):
    """Validate file identity and ballot coverage, then return the bound votes."""
    hashes, items = {}, {}
    for scope, (prefix, sizes, frozen_hashes) in FROZEN.items():
        files = {}
        for role, expected in frozen_hashes.items():
            name = f"{prefix}_{role}.json"
            data = (root / name).read_bytes().replace(b"\r\n", b"\n")
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected:
                raise ValueError(f"Frozen LF SHA-256 mismatch: {name}: {actual}")
            hashes[name] = actual
            files[role] = json.loads(data)
        for role, family in FAMILIES.items():
            ballot = files[role]
            if ballot["auditor"] != family or ballot["input_sha256"] != frozen_hashes["input"]:
                raise ValueError(f"Mismatched ballot identity: {prefix}_{role}.json")
        for split, size in sizes.items():
            rows = files["input"][split]
            ids = {row["item_id"] for row in rows}
            if len(rows) != size or len(ids) != size:
                raise ValueError(f"Invalid input coverage: {scope}/{split}")
            if any(files[role][split].keys() != ids for role in FAMILIES):
                raise ValueError(f"Ballots do not cover exactly the input IDs: {scope}/{split}")
            for row in rows:
                item = row["item_id"]
                key = f"{scope}:{item}"
                if key in items:
                    raise ValueError(f"Duplicate item: {key}")
                votes = {
                    family: files[role][split][item]["verdict"]
                    for role, family in FAMILIES.items()
                }
                if set(votes.values()).difference(VERDICTS[split]):
                    raise ValueError(f"Invalid ballot verdict: {key}")
                majority, count = Counter(votes.values()).most_common(1)[0]
                items[key] = {
                    "scope": scope, "split": split, "item_id": item,
                    "votes": votes, "majority_verdict": majority if count >= 2 else None,
                }
    return hashes, items


def adjudicate(items, override_args):
    overrides = {}
    for arg in override_args:
        item, sep, verdict = arg.partition("=")
        if not sep or not item or not verdict:
            raise ValueError("Use --override ITEM=VERDICT")
        if ":" not in item:
            matches = [key for key, row in items.items() if row["item_id"] == item]
            if len(matches) != 1:
                raise ValueError(f"Use a qualified ID (main:Gxxx or catsq:Gxxx): {item}")
            item = matches[0]
        if item not in items or item in overrides:
            raise ValueError(f"Unknown or repeated override ID: {item}")
        if verdict not in VERDICTS[items[item]["split"]]:
            raise ValueError(f"Invalid verdict for {item}: {verdict}")
        overrides[item] = verdict

    decisions = {}
    counts = {
        "main_forward": dict.fromkeys(VERDICTS["forward"], 0),
        "main_reverse": dict.fromkeys(VERDICTS["reverse"], 0),
        "catsq_forward": dict.fromkeys(VERDICTS["forward"], 0),
    }
    for key, row in items.items():
        final = overrides.get(key, row["majority_verdict"])
        if final is None:
            raise ValueError(f"No majority for {key}. An override is required.")
        decisions[key] = row | {"final_verdict": final}
        counts[f"{row['scope']}_{row['split']}"][final] += 1
    return overrides, decisions, counts


def publish(path, record):
    """Publish a complete UTF-8/LF record atomically without replacing a sign-off."""
    with NamedTemporaryFile(dir=path.parent, prefix=path.stem + ".", delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write((json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            handle.close()
            os.link(pending, path)
        finally:
            handle.close()
            pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Validate and print counts without writing")
    parser.add_argument("--author", help="Name of the first author who explicitly approved the decisions")
    parser.add_argument("--override", metavar="ITEM=VERDICT", action="append", default=[])
    args = parser.parse_args()
    if not args.dry_run and not (args.author and args.author.strip()):
        parser.error("--author is required when recording a confirmed sign-off")
    try:
        hashes, items = load_audits()
        overrides, decisions, counts = adjudicate(items, args.override)
        if args.dry_run:
            frozen = json.loads(OUTPUT.read_bytes())
            if not args.override and (frozen["lf_sha256"], frozen["items"], frozen["final_counts"],
                                      frozen["overrides"]) != (hashes, decisions, counts, overrides):
                raise ValueError("Recomputed decisions differ from the frozen sign-off")
            print(json.dumps({"dry_run": True, "bound_files": len(hashes),
                              "items": len(decisions), "overrides": overrides,
                              "final_counts": counts}, indent=2))
            return
        publish(OUTPUT, {
            "schema_version": 1,
            "author": args.author.strip(),
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "decision_rule": "two_of_three_majority_with_explicit_overrides",
            "lf_sha256": hashes,
            "overrides": overrides,
            "final_counts": counts,
            "items": decisions,
        })
        print(f"Recorded {OUTPUT}")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Sign-off failed: {error}\n")


if __name__ == "__main__":
    main()
