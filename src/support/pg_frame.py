"""Frozen helpers used by the standalone replay modules."""
from pipeline import encode
from resources import canonical_json


def prestate_fingerprint(snap):
    from hashlib import sha256
    return sha256(canonical_json(sorted((encode(obj) for obj in snap.catalog), key=repr))).hexdigest()
