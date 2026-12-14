"""Frozen helpers used by the standalone replay modules."""
from technical import TechnicalFailure


class SealedStop(TechnicalFailure):
    terminal = True
