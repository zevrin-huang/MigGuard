"""Classify the registered cohort from the prepared D target alone."""

import argparse
from pathlib import Path

from guard import (
    add_cohort_arguments,
    cohort_options,
    gate_receipt,
    ids_digest,
    prompts,
    registered_cohort,
    server_boundary,
)
from case_inputs import load_case
from faults import fatal_fault
from provenance import source_snapshot, write_json
from sandbox_fast import clusters, template
from zero_r_oracle import prepare


def classify(ids, public):
    rows = []
    with clusters() as pair:
        for op in ids:
            try:
                case = load_case(op, public[op] if public is not None else None)
                with template(pair, case) as box:
                    target = prepare(case, box, physical=True, damp_exemption=True)
                    count = len(target.type_heaps)
                rows.append(dict(op_id=op, is_at=bool(count), type_heaps_count=count, d_prepare_error=False))
            except Exception as err:
                if fault := fatal_fault(err, pair):
                    raise SystemExit("Classification stopped: " + fault) from None
                rows.append(
                    dict(
                        op_id=op,
                        is_at=None,
                        type_heaps_count=None,
                        d_prepare_error=True,
                        error_class=type(err).__name__,
                    )
                )
    return dict(
        cases=rows,
        cohort_sha256=ids_digest(ids),
        verification=gate_receipt(),
        code_tree_sha256=source_snapshot()[0],
        at_ids=[r["op_id"] for r in rows if r["is_at"] is True],
        non_at_ids=[r["op_id"] for r in rows if r["is_at"] is False],
        unresolved_ids=[r["op_id"] for r in rows if r["is_at"] is None],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path)
    add_cohort_arguments(parser)
    args = parser.parse_args()
    with registered_cohort(args.cohort, **cohort_options(args)) as ids:
        server_boundary()
        write_json(
            args.output, classify(ids[: args.limit], prompts() if args.cohort == "day1" else None), indent=2
        )


if __name__ == "__main__":
    main()
