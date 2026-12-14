"""Shared failure type for unobservable or unusable evidence."""

from contextlib import contextmanager
from errno import ENOSPC


def fault_detail(err):
    return str(err).strip() or f"{getattr(err, 'original', type(err).__name__)} raised without a message"


def stop_if_disk_full(err):
    from resources import DiskFullStop
    seen = set()
    while err is not None and id(err) not in seen:
        if isinstance(err, DiskFullStop):
            raise err
        if getattr(err, "errno", None) == ENOSPC or getattr(err, "sqlstate", None) == "53100":
            raise DiskFullStop(f"experiment volume returned ENOSPC: {fault_detail(err)}") from err
        if isinstance(getattr(err, "stderr", None), (str, bytes)):
            check_tool_space(err.stderr)
        seen.add(id(err))
        err = err.__cause__ or err.__context__


def check_tool_space(output):
    from resources import DiskFullStop
    if isinstance(output, str):
        output = output.encode("utf-8")
    if b"No space left on device" in output or b"[Errno 28]" in output:
        raise DiskFullStop("experiment volume returned ENOSPC in tool output")


class TechnicalFailure(RuntimeError):
    terminal = False

    def __init__(self, message, *, component=None, original=None):
        super().__init__(message)
        self.component = component
        self.original = original or type(self).__name__

    def receipt(self, attempt):
        return {"attempt": attempt, "component": self.component, "exception": self.original,
                "detail": fault_detail(self), "terminal": self.terminal}


class AccountingStop(TechnicalFailure):
    terminal = True


@contextmanager
def accounting_boundary(component):
    """A failed accounting write or measurement ends the stage, rather than consuming a work retry."""
    from resources import BudgetStop
    try:
        yield
    except (BudgetStop, AccountingStop):
        raise
    except Exception as err:
        stop_if_disk_full(err)
        raise AccountingStop(fault_detail(err), component=component, original=type(err).__name__) from err


def stop_details(err):
    """Carry readings and the scientific decision across cleanup exceptions."""
    from resources import DiskFullStop
    faults, costs, notes, seen = [], [], [], set()
    science = abort = None
    evidence = {}
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        fault = err if isinstance(err, TechnicalFailure) else TechnicalFailure(
            fault_detail(err), original=type(err).__name__)
        if (isinstance(err, DiskFullStop) or getattr(err, "errno", None) == ENOSPC
                or getattr(err, "sqlstate", None) == "53100"):
            fault.component = "experiment_volume_full"
        faults.append(fault.receipt(1) | {key: value for key in ("errno", "sqlstate")
                                          if (value := getattr(err, key, None)) is not None})
        cost = getattr(err, "unwritten_cost", None)
        if cost is not None and cost not in costs:
            costs.append(cost)
        notes.extend(getattr(err, "__notes__", ()))
        science = science or getattr(err, "scientific_stop", None)
        abort = abort or getattr(err, "approval", None)
        for key, value in getattr(err, "stage_evidence", {}).items():
            evidence.setdefault(key, value)
        err = err.__cause__ or err.__context__
    result = {"state": "stop" if science else "approved_abort" if abort else "not_evaluable",
              "technical_missing": True, "technical_failure": faults[0]}
    if len(faults) > 1:
        result["related_faults"] = faults[1:]
    if costs:
        result["unwritten_cost"] = costs[0]
        result["unwritten_costs"] = costs
    if notes:
        result["notes"] = notes
    if science:
        result["scientific_stop"] = science
    if abort:
        result["approval"] = abort
    if evidence:
        result["evidence"] = evidence
    return result


@contextmanager
def technical_boundary(component):
    """Normalize tool, OS, database and evidence failures at a named boundary."""
    from resources import BudgetStop
    try:
        yield
    except BudgetStop:
        raise
    except TechnicalFailure as err:
        stop_if_disk_full(err)
        if err.component is None:
            err.component = component
        raise
    except Exception as err:
        stop_if_disk_full(err)
        raise TechnicalFailure(fault_detail(err), component=component, original=type(err).__name__) from err


def stage_failure(err):
    """Report a stage fault without inventing candidate outcomes or science counts."""
    return {"state": "not_evaluable", "technical_missing": True,
            "technical_failure": err.receipt(1)}


def persist_failure(directory, label, err):
    """Keep a failed invocation independently of its successful output path."""
    from hashlib import sha256
    from pipeline import write_once
    from resources import canonical_json
    result = stage_failure(err)
    name = f"{label}-technical-{sha256(canonical_json(result)).hexdigest()}.json"
    write_once(directory / name, result)
    return result


@contextmanager
def production_receipt(output, component):
    try:
        with technical_boundary(component):
            yield
    except TechnicalFailure as err:
        persist_failure(output.parent, output.name, err)
        raise
