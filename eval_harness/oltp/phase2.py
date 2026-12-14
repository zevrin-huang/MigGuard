"""Frozen helpers used by the standalone replay modules."""
from candidates import Pair, load_turn
from selection import RUNS


def from_prior(row):
    def archive(source):
        return load_turn(RUNS, source["configuration"], row["op_id"], source["arm"], {
            "class": source["class"], "turn": source["turn"], "subclasses": source["events"]})
    return Pair(row["stratum"], row["op_id"], row["family"], archive(row["c4"]), archive(row["c3"]))
