"""Frozen helpers used by the standalone replay modules."""
from hashlib import sha256
SALTED = "F2-main-v1|"


def stable_order(label, operation_id):
    key = operation_id.encode("utf-8")
    return sha256((SALTED + label + "|").encode("utf-8") + key).digest(), key
