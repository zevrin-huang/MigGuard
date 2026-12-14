# Reference source from the paper's evaluation harness (see README.md §Scope of This Release).
"""Shared real-world SQL boundary admission gate for the §4.2 boundary suite (0 frozen disk modifications).

In the closed-loop LLM repair benchmark (§5), `protocol.py` enforces an untrusted-LLM
sandbox allowlist that rejects `SET client_min_messages = ...` and `DO $$ ... $$` as `C1a`.
When evaluating `MigObs` (309-LOC kernel probe) vs `Stock-PG Fallback v2` as a general-purpose
PostgreSQL CI/PR migration observer on real-world `pg_dump`, Flyway/Alembic, and idempotent
PL/pgSQL migrations, both engines share the identical admission gate permitting:
  1. `SET [LOCAL] client_min_messages = <level>` / `RESET client_min_messages` (Slice S1)
  2. `DO [LANGUAGE plpgsql] $$ ... $$` anonymous procedural blocks (Slice S3)
while keeping `src/observers/stock_pg_observer_v2.py` 100% verbatim and unmodified.
"""

import sys

sys.dont_write_bytecode = True

from contextlib import contextmanager

ALLOWED_CLIENT_MIN_MESSAGES = frozenset(
    {
        "debug5",
        "debug4",
        "debug3",
        "debug2",
        "debug1",
        "log",
        "notice",
        "warning",
        "error",
    }
)


def make_boundary_authorise(orig_authorise, protocol_mod):
    ProtocolRejection = protocol_mod.ProtocolRejection
    enum = protocol_mod.enum
    scalar = protocol_mod.scalar
    tagged = protocol_mod.tagged

    def boundary_authorise(statement):
        root = statement.node()
        kind = tagged(root)
        if kind == "VariableSetStmt" and (root.get("name") or "").lower() == "client_min_messages":
            mode = enum(root.get("kind"))
            if mode not in {"VAR_RESET", "VAR_SET_DEFAULT", "VAR_SET_VALUE"}:
                raise ProtocolRejection("unsupported client_min_messages operation")
            if mode == "VAR_SET_VALUE":
                args = root.get("args") or ()
                if len(args) != 1:
                    raise ProtocolRejection("invalid client_min_messages value arity")
                val = str(scalar(args[0].get("val")) or "").lower()
                if val not in ALLOWED_CLIENT_MIN_MESSAGES:
                    raise ProtocolRejection(f"unsupported client_min_messages level {val!r}")
            return {"relations": [], "functions": [], "sequence_literals": []}

        if kind == "DoStmt":
            for arg in root.get("args") or ():
                defname = arg.get("defname")
                if defname == "language":
                    lang = str(scalar(arg.get("arg")) or "").lower()
                    if lang != "plpgsql":
                        raise ProtocolRejection(f"unsupported DO language {lang!r}")
                elif defname != "as":
                    raise ProtocolRejection(f"unsupported DO option {defname!r}")
            return {"relations": [], "functions": [], "sequence_literals": []}

        return orig_authorise(statement)

    return boundary_authorise


def check_strict_llm_protocol(sql: str, orig_authorise, parse_fn, rejection_cls) -> dict:
    """Check whether frozen `protocol.py` (LLM sandbox gate) would reject this SQL as `C1a`."""
    stmts = parse_fn(sql)
    for st in stmts:
        try:
            orig_authorise(st)
        except rejection_cls as err:
            return {"accepted": False, "rejected_statement": st.number, "reason": str(err)}
    return {"accepted": True, "rejected_statement": None, "reason": None}


@contextmanager
def boundary_protocol_installed():
    import protocol
    import replay

    orig_proto_auth = protocol.authorise
    orig_replay_auth = replay.authorise
    wrapped = make_boundary_authorise(orig_proto_auth, protocol)
    protocol.authorise = wrapped
    replay.authorise = wrapped
    try:
        yield orig_proto_auth
    finally:
        protocol.authorise = orig_proto_auth
        replay.authorise = orig_replay_auth
