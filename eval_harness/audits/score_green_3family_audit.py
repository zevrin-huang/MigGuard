"""Score three LF-SHA-256-bound family ratings for either Green blind audit.

Each ratings JSON uses input_sha256 plus forward and reverse objects keyed by
item_id. A value is a verdict string or an object with a verdict field.
"""

import argparse
import json
from collections import Counter, defaultdict
from math import sqrt
from pathlib import Path
import random


from build_green_audits import input_digest, read_json, verify_blind, write_json


FAMILIES = ('Claude', 'Codex', 'Gemini')
FORWARD = ('equivalent', 'equivalent_transient_note', 'borderline_concurrency', 'divergent_failure_domain')
REVERSE = ('true_semantic_break', 'true_catalog_divergence', 'debatable_strictness', 'false_rejection')
TIE = 'no_majority_3way_tie'
DRAWS = 20_000


def agreement(votes, labels):
    n = len(votes)
    counts = Counter(label for row in votes for label in row)
    per_item = [Counter(row) for row in votes]
    observed = sum(sum(k * (k - 1) for k in row.values()) / 6 for row in per_item) / n
    proportions = [counts[label] / (3 * n) for label in labels]
    fleiss_expected = sum(p * p for p in proportions)
    gwet_expected = sum(p * (1 - p) for p in proportions) / (len(labels) - 1)
    return {
        'n': n,
        'observed_pair_agreement': observed,
        'all_three_agree': sum(len(count) == 1 for count in per_item),
        'three_way_ties': sum(len(count) == 3 for count in per_item),
        'fleiss_kappa': (observed - fleiss_expected) / (1 - fleiss_expected) if fleiss_expected < 1 else None,
        'gwet_ac1': (observed - gwet_expected) / (1 - gwet_expected),
        'per_family_counts': {family: dict(Counter(row[i] for row in votes))
                              for i, family in enumerate(FAMILIES)},
    }


def majority(votes):
    label, count = Counter(votes).most_common(1)[0]
    return label if count >= 2 else TIE


def interval(values):
    values = sorted(values)
    return [values[int(.025 * len(values))], values[int(.975 * len(values)) - 1]]


def weighted(indicators, design, rng):
    """HT rate and stratified percentile bootstrap with the SRS finite-population correction."""
    grouped = defaultdict(list)
    for unit, value in zip(design, indicators, strict=True):
        grouped[unit['sampling_stratum']].append((unit, value))
    strata = {}
    for stratum, group in sorted(grouped.items()):
        values = [int(value) for _, value in group]
        N_h, n_h = group[0][0]['N_h'], len(values)
        if N_h < n_h or any((unit['N_h'], unit['n_h']) != (N_h, n_h) for unit, _ in group):
            raise ValueError('Inconsistent N_h or n_h in the private key')
        strata[stratum] = (N_h, n_h, sum(values))
    population = sum(N_h for N_h, _, _ in strata.values())
    estimate = sum(N_h * k / n_h for N_h, n_h, k in strata.values())
    # Rescale SRS-with-replacement bootstrap deviations to the without-replacement variance.
    pieces = [(N_h * sqrt((1 - n_h / N_h) * n_h / (n_h - 1)), n_h, k / n_h)
              for N_h, n_h, k in strata.values() if 1 < n_h < N_h and 0 < k < n_h]
    boots = []
    for _ in range(DRAWS):
        total = estimate
        for scale, n_h, p in pieces:
            replicate = sum(rng.random() < p for _ in range(n_h)) / n_h
            total += scale * (replicate - p)
        boots.append(min(1.0, max(0.0, total / population)))
    return {
        'population_N': population,
        'sample_n': len(indicators),
        'sample_positive': sum(indicators),
        'ht_count': estimate,
        'ht_rate': estimate / population,
        'bootstrap_95_ci': interval(boots),
        'unreplicated_non_census_strata': sum(n_h == 1 < N_h for N_h, n_h, _ in strata.values()),
        'strata': {name: {'N_h': N_h, 'n_h': n_h, 'positive': k} for name, (N_h, n_h, k) in strata.items()},
    }, boots


def score(input_path, key_path, ratings_paths):
    blind, key = read_json(input_path), read_json(key_path)
    verify_blind(blind)
    sha = input_digest(input_path)
    family_ratings = [read_json(path) for path in ratings_paths]
    if any(item.get('input_sha256') != sha for item in [key, *family_ratings]):
        raise ValueError('A private key or ratings file binds to a different blind input SHA-256')
    items = key['items']
    if set(items) != {item['item_id'] for rows in blind.values() for item in rows}:
        raise ValueError('Private key item IDs differ from the blind input')
    result = {'input_sha256': sha, 'source_compact_sha256': key['source_compact_sha256'],
              'families': FAMILIES, 'bootstrap_draws': DRAWS, 'splits': {}}
    rng = random.Random(int(sha[:16], 16))
    forward_boots = None
    for split, labels in [('forward', FORWARD), ('reverse', REVERSE)]:
        ids = [item['item_id'] for item in blind[split]]
        ratings = [family.get(split, {}) for family in family_ratings]
        if any(set(family) != set(ids) for family in ratings):
            raise ValueError(f'Family rating IDs differ from the blind {split} IDs')
        if not ids:
            continue
        design = [items[item_id] for item_id in ids]
        for blind_item, unit in zip(blind[split], design, strict=True):
            if unit['stratum'] != blind_item['stratum'] or unit['split'] != split:
                raise ValueError('Private key stratum or split differs from the blind input')
        observed = Counter(unit['sampling_stratum'] for unit in design)
        if observed != Counter({name: values['n_h'] for name, values in key['strata'][split].items()}):
            raise ValueError('Private key sampling frame differs from the sampled strata')
        for unit in design:
            frame = key['strata'][split][unit['sampling_stratum']]
            if any(unit[field] != frame[field] for field in ('N_h', 'n_h')):
                raise ValueError('Sampling row and frame sizes disagree')
        votes = []
        for item_id in ids:
            row = tuple(family[item_id] for family in ratings)
            row = tuple(value['verdict'] if isinstance(value, dict) else value for value in row)
            if any(value not in labels for value in row):
                raise ValueError(f'Unknown {split} verdict for {item_id}')
            votes.append(row)
        consensus = [majority(row) for row in votes]
        agreement_results = {'four_class': agreement(votes, labels)}
        rates = {label: weighted([vote == label for vote in consensus], design, rng)[0]
                 for label in (*labels, TIE)}
        choices = {'semantic_bug': set(FORWARD[2:])} if split == 'forward' else {
            'false_rejection': {'false_rejection'}, 'hard_break': set(REVERSE[:2])}
        binary = {}
        for name, positives in choices.items():
            binary_votes = [tuple(vote in positives for vote in row) for row in votes]
            agreement_results[name] = agreement(binary_votes, (False, True))
            binary[name], boots = weighted([sum(row) >= 2 for row in binary_votes], design, rng)
            if split == 'forward':
                forward_boots = boots
        result['splits'][split] = {'agreement': agreement_results, 'majority_class_rates': rates,
                                   'binary_majority_rates': binary}
    result['forward_arm'] = next(unit['arm'] for unit in items.values() if unit['split'] == 'forward')
    return result, forward_boots


def combined_score(input_path, key_path, ratings, other=None):
    result, boots = score(input_path, key_path, ratings)
    if other:
        comparison, other_boots = score(other[0], other[1], other[2:])
        if (result['source_compact_sha256'] != comparison['source_compact_sha256']
                or {result['forward_arm'], comparison['forward_arm']} != {'migguard_repair', 'catalog_squawk'}):
            raise ValueError('Cross-arm comparison requires both Green bundles from the same snapshot')
        def forward_rate(report):
            return report['splits']['forward']['binary_majority_rates']['semantic_bug']['ht_rate']

        result['comparison'] = comparison
        result['forward_semantic_bug_rate_difference'] = {
            'left_arm': result['forward_arm'], 'right_arm': comparison['forward_arm'],
            'ht_left_minus_right': forward_rate(result) - forward_rate(comparison),
            'independent_stratified_bootstrap_95_ci': interval(a - b for a, b in zip(boots, other_boots, strict=True)),
        }
    return result


def frozen_summary(directory):
    def bundle(prefix):
        return [directory / f"green_blind_audit_{prefix}_{role}.json"
                for role in ("input", "key", "opus", "astra", "carbon")]

    primary = bundle("150")
    return combined_score(primary[0], primary[1], primary[2:], bundle("50_catsq"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, nargs='?')
    parser.add_argument('key', type=Path, nargs='?')
    parser.add_argument('ratings', type=Path, nargs='*', metavar='RATING', help='Claude, Codex, Gemini in order')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--comparison', type=Path, nargs=5, metavar='FILE',
                        help='Other bundle input, private key, and Claude, Codex, Gemini ratings')
    args = parser.parse_args()
    if args.input:
        if not args.key or len(args.ratings) != 3 or not args.output:
            parser.error("A custom input requires a key, three ratings, and --output")
        result = combined_score(args.input, args.key, args.ratings, args.comparison)
    else:
        if args.key or args.ratings or args.comparison:
            parser.error("Provide the primary bundle before supplying custom ratings")
        directory = Path(__file__).resolve().parent
        result = frozen_summary(directory)
        # JSON normalizes boolean keys in the binary-agreement tables.
        if json.loads(json.dumps(result)) != read_json(directory / "green_3family_audit_summary.json"):
            raise ValueError("Recomputed scores differ from the frozen audit summary")
        print("PASS Exact frozen 200-item summary, including both 20,000-draw bootstrap samples")
    if args.output:
        write_json(args.output, result)


if __name__ == "__main__":
    main()
