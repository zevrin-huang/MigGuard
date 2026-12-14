"""Faults that stop a whole arm. Anything else stays isolated to its item."""
import sys; sys.dont_write_bytecode = True

from pathlib import Path
import sqlite3

import guard
from adapters import AccessFailure


class ClusterFailure(RuntimeError):
    """The PostgreSQL test bed could not start or is no longer usable."""


def chain(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def missing_case_file(error):
    """One absent archived frame is an item failure; a lost archive is not."""
    return (isinstance(error, FileNotFoundError) and error.filename is not None
            and Path(error.filename).parent == guard.EVIDENCE and guard.EVIDENCE.is_dir())


def postgres_fault(error):
    try:
        from psycopg import Error, OperationalError
    except ImportError:
        return False
    if not isinstance(error, Error):
        return False
    state = error.sqlstate
    if state is None:
        return isinstance(error, OperationalError)  # connection refused or lost
    return state[:2] in {"08", "58"} or state in {"57P01", "57P02", "57P03"}


def fatal_fault(error, pair=None):
    """Fixed public category, or None when the failure belongs to one item."""
    from resources import DiskFullStop
    for e in chain(error):
        if isinstance(e, AccessFailure):
            return "provider access or billing failure"
        if isinstance(e, sqlite3.Error):
            return "ledger failure"
        if isinstance(e, ClusterFailure) or postgres_fault(e):
            return "PostgreSQL cluster failure"
        if (isinstance(e, DiskFullStop) or getattr(e, "sqlstate", None) == "53100"
                or isinstance(e, OSError) and not missing_case_file(e)):
            return "storage failure"
    for cluster in pair or ():
        try:
            with cluster.connect("postgres", cluster.admin) as conn:
                conn.execute("SELECT 1")
        except Exception:
            return "PostgreSQL cluster failure"
    return None
