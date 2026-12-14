"""Reproduce the Green audit sampling design from the frozen scores and blind SQL."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import random
import re
from tempfile import NamedTemporaryFile


ROOT = Path(__file__).resolve().parent
LAYERS = ('snn', 'uui', 'fk', 'ci', 'tn', 'tr', 'cd')
MODELS = ('gemini-3.8-flash', 'gpt-6-luna', 'gpt-6.2-sol', 'qwen3.8-flash', 'deepseek-flash')
COMPACT = 'green_holdout_260_scores_compact.json'
FIELDS = {'item_id', 'stratum', 's_pre_sql', 'native_d_sql', 'candidate_m_sql'}
LEAKAGE = re.compile(
    r'(?<![\w.-])(?:' + '|'.join(re.escape(model) for model in MODELS) +
    r'|MigGuard[-_]Repair|Catalog\s*\+\s*Squawk|Catalog[-_]Only|Catalog_Squawk'
    r'|Squawk(?:\s*\(K=3\)|_k3)|Zero[-_ ]DT[-_ ](?:Prompt|Protocol)|C[1-4])(?![\w.-])', re.I
)


def lf(text):
    return text.replace('\r\n', '\n').replace('\r', '\n')


def read_json(path):
    return json.loads(path.read_bytes())


def digest(data):
    return sha256(data).hexdigest()


def input_digest(path):
    return digest(lf(path.read_text(encoding='utf-8')).encode('utf-8'))


def write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(body)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return digest(body)


def pools(scores, label, arm=None):
    cells = defaultdict(list)
    for model in MODELS:
        for current, operations in sorted(scores['scores'][model].items()):
            if arm is not None and current != arm:
                continue
            for op, score in sorted(operations.items()):
                final = score['final']
                if final['class'] == label:
                    layer = scores['gates'][op]['layer']
                    stratum = layer if arm is not None else model
                    cells[stratum].append((model, current, op, layer, final))
    return dict(sorted(cells.items()))


def sample(population, size, rng):
    """Allocate proportionally, with two observations per stratum where available."""
    counts = {stratum: len(cells) for stratum, cells in population.items()}
    total = sum(counts.values())
    quotas = {stratum: min(2, count) for stratum, count in counts.items()}
    initial = sum(quotas.values())
    if not initial <= size <= total:
        raise ValueError(f'Cannot sample {size} from {total} cells across {len(counts)} populated strata')
    for _ in range(size - initial):
        available = (key for key, count in counts.items() if quotas[key] < count)
        chosen = max(available, key=lambda key: size * counts[key] - total * quotas[key])
        quotas[chosen] += 1
    selected = [(stratum, cell) for stratum, cells in population.items()
                for cell in rng.sample(cells, quotas[stratum])]
    rng.shuffle(selected)
    return selected, counts, quotas


def verify_blind(bundle):
    counts = (len(bundle.get('forward', [])), len(bundle.get('reverse', [])))
    if set(bundle) != {'forward', 'reverse'} or counts not in {(100, 50), (50, 0)}:
        raise ValueError('Unexpected blind bundle shape')
    seen = set()
    for rows in bundle.values():
        for item in rows:
            if set(item) != FIELDS or item['item_id'] in seen or item['stratum'] not in LAYERS:
                raise ValueError('Unexpected blind item fields, stratum, or duplicate ID')
            if not re.fullmatch(r'G\d{3}', item['item_id']):
                raise ValueError('Unexpected blind item ID')
            if any(not isinstance(item[field], str) or not item[field].strip() or LEAKAGE.search(item[field])
                   for field in ('s_pre_sql', 'native_d_sql', 'candidate_m_sql')):
                raise ValueError(f'Empty SQL or attribution token in {item["item_id"]}')
            seen.add(item['item_id'])


def check_selection(scores, suffix, forward_arm, forward_n, reverse_n, output=None):
    """Recreate the seeded draw and verify the released SQL rows and sampling key."""
    key = read_json(ROOT / f"green_blind_audit_{suffix}_key.json")
    path = ROOT / f"green_blind_audit_{suffix}_input.json"
    bundle = read_json(path)
    verify_blind(bundle)
    if key["input_sha256"] != input_digest(path):
        raise ValueError("Blind input differs from its selection key")
    if key["snapshot_utc"] != scores["snapshot_utc"]:
        raise ValueError("Audit and scores have different snapshot times")
    rng = random.Random(key["seed"])
    rebuilt_key = dict(key, items={}, strata={})
    rebuilt_input = {"forward": [], "reverse": []}
    for split, label, arm, size in (("forward", "C4", forward_arm, forward_n),
                                    ("reverse", "C2", None, reverse_n)):
        if not size:
            continue
        selected, counts, quotas = sample(pools(scores, label, arm), size, rng)
        frame = {k: {"N_h": n, "n_h": quotas[k]} for k, n in counts.items()}
        rebuilt_key["strata"][split] = frame
        if frame != key["strata"][split]:
            raise ValueError(f"{suffix}/{split} stratum sizes differ")
        for (stratum, (model, current, op, layer, final)), item in zip(selected, bundle[split], strict=True):
            item_id = f"G{len(rebuilt_key['items']) + 1:03}"
            original = key["items"][item_id]
            if item["item_id"] != item_id or item["stratum"] != layer:
                raise ValueError(f"Frozen SQL row differs at {suffix}/{item_id}")
            population, sample_size = counts[stratum], quotas[stratum]
            rebuilt_input[split].append(item)
            # The original SQL hash precedes blinding. Only the stripped SQL is public.
            rebuilt_key["items"][item_id] = dict(
                split=split, model=model, arm=current, op_id=op, stratum=layer, sampling_stratum=stratum,
                N_h=population, n_h=sample_size, inclusion_probability=sample_size / population,
                weight=population / sample_size, best_turn=final["best_turn"],
                sql_sha256=original["sql_sha256"], class_label=label, subclasses=final["subclasses"])
    if rebuilt_key != key or rebuilt_input != bundle:
        raise ValueError(f"Recomputed sampling key or item order differs for {suffix}")
    if output is not None:
        if output.resolve() == ROOT:
            raise ValueError("Use a separate output directory to preserve the frozen inputs")
        prefix = f"green_blind_audit_{suffix}"
        written_sha = write_json(output / f"{prefix}_input.json", rebuilt_input)
        if written_sha != rebuilt_key["input_sha256"]:
            raise ValueError("Reconstructed input serialization differs from the frozen hash")
        write_json(output / f"{prefix}_key.json", rebuilt_key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis", type=Path, default=ROOT.parents[1] / "results")
    parser.add_argument("--output", type=Path, help="Write reconstructed inputs and keys to a separate directory")
    args = parser.parse_args()
    compact = args.analysis / COMPACT
    scores = read_json(compact)
    for spec in (("150", "migguard_repair", 100, 50), ("50_catsq", "catalog_squawk", 50, 0)):
        key = read_json(ROOT / f"green_blind_audit_{spec[0]}_key.json")
        if key["source_compact_sha256"] != input_digest(compact):
            raise ValueError("Sampling key binds a different score archive")
        check_selection(scores, *spec, output=args.output)
    print("PASS Both seeded selections and all 200 frozen blind SQL items")


if __name__ == "__main__":
    main()
