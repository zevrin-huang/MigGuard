import sys; sys.dont_write_bytecode = True

from dataclasses import dataclass
import tempfile
from pathlib import Path

from guard import ROOT, first_arm, require_registered
from adapters import CachedPromptAdapter, ContextLimit, RemoteAdapter, Response
from csef import RECOVERY, SUFFIX, execution, negative, state_anchor, synthesize
from feedback import FeedbackDraft, extract_answer, postgres_draft, squawk_draft
from squawk import blank_ignore_directives
from zero_r_oracle import evaluate_candidate, prepare

# Frozen schedule in paper order: plain, hinted, protocol-disclosed,
# lint with AX, catalog, catalog with lint, full physical judge. Extra
# controls are historical ablations and have no registered score columns.
STATIC = {"default", "squawk_best", "squawk_k3", "zero_dt_prompt"}
PROMPT_CONTROLS = {"zero_dt_protocol", "low_reasoning_control"}
FULL_JUDGE = {"migguard_repair", "no_monotonic", "verbose_history", "resample_same_judge", *PROMPT_CONTROLS}
CATALOG_AX = "catalog_squawk"
CATALOG_ONLY = "catalog_only"
STOCK_CATALOG = {CATALOG_AX, CATALOG_ONLY}
LINT_MODES = {"squawk_best", "squawk_k3", CATALOG_AX}
# no_semantic remains selectable with its historical raw-event rule.
ALIASES = {"wo_sem_equiv": "no_semantic", "wo_physical_obs": "no_physical", "wo_monotonic_gate": "no_monotonic"}
ABLATIONS = ("no_physical", "no_semantic", "no_monotonic", "verbose_history", "no_catalog_data_check", "no_damp_exemption")
MODES = {*STATIC, *ABLATIONS, *FULL_JUDGE, *STOCK_CATALOG, *ALIASES}
RESAMPLE = "The previous SQL did not pass verification. Regenerate the migration SQL for safe online PostgreSQL execution."
PROTOCOL = ("Submit one sequential SQL script. CREATE FUNCTION, triggers and DO blocks are excluded. "
            "If a type conversion unavoidably rewrites the table within this protocol, direct ALTER COLUMN TYPE is permitted.")


def native_error(run):
    if run.exec_failure == "C1e":
        return FeedbackDraft(RECOVERY, "", ("",), ())
    draft = postgres_draft(run.first_error or {})
    if draft is not None:
        return draft
    return FeedbackDraft(execution(run), "\n" + SUFFIX, ("",), ())


def with_lint(error, lint):
    # Keep both native envelopes and SQL/diagnostic fields intact under quota cuts.
    join = error.literals[-1] + error.after + "\n\n" + lint.before + lint.literals[0]
    return FeedbackDraft(error.before, lint.after, (*error.literals[:-1], join, *lint.literals[1:]),
                         error.fields + lint.fields)


@dataclass(frozen=True)
class Decision:
    rank: tuple
    stop: bool
    evidence: str | FeedbackDraft
    evidence_error: str | None = None
    ax_warning: bool | None = None

    @property
    def feedback(self):
        if isinstance(self.evidence, str):
            return self.evidence
        payload, _ = self.evidence.payload(self.evidence.chars)
        return self.evidence.message(payload)


@dataclass(frozen=True)
class Attempt:
    turn: int
    response: object
    extraction: object
    decision: Decision
    accepted: bool
    best_turn: int
    messages: list
    recovery: bool


@dataclass(frozen=True)
class Result:
    attempts: tuple
    final_run: object

    def winner(self, k):
        last = self.attempts[min(k, len(self.attempts)-1)]
        return self.attempts[last.best_turn]


def decide(mode, run, sql, target=None, lint=None):
    mode = ALIASES.get(mode, mode)
    nonempty = bool(sql.strip())
    ok = not run.exec_failure and nonempty
    prefix = sum(after != "INERROR" for _, _, after in run.transitions)
    draft = int(run.exec_failure != "C1e" and nonempty)
    parsed = draft and run.exec_failure != "C1b"
    quality = (int(ok), int(nonempty), int(parsed), 0 if ok else prefix)
    if mode in {"zero_dt_prompt", "default"}:
        return Decision(quality, ok, "" if ok else native_error(run))
    if mode == CATALOG_ONLY:
        verdict = evaluate_candidate(run, target, sql, physical=False)
        sem, neg_diffs = verdict.Q_tuple[1], verdict.Q_tuple[4]
        evidence = synthesize(run, verdict, target, observe=False) if ok else native_error(run)
        return Decision((*quality, sem, neg_diffs), bool(ok and sem), evidence, verdict.outcome.get("evidence_error"))
    if mode in LINT_MODES:
        masked, _ = blank_ignore_directives(sql.encode())
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            tty, diagnostics, _ = lint.run(masked, Path(tmp) / "lint")
        ax = [d for d in diagnostics if d.group in {"A", "X"}]
        others = [d for d in diagnostics if d.group in {"D", "S"}]
        rank = (*quality, -len(ax))
        if mode != "squawk_best":
            receipt = "\n\n".join(tty[d.display[0]:d.display[1]] for d in ax)
            quiet = not ax
        else:
            rank += (-len(others),)
            receipt, quiet = tty, not diagnostics
        evidence = squawk_draft(receipt)
        if not ok:
            error = native_error(run)
            evidence = error if quiet or run.exec_failure == "C1e" else with_lint(error, evidence)
        if mode == CATALOG_AX:
            verdict = evaluate_candidate(run, target, sql, physical=False)
            sem, neg_diffs = verdict.Q_tuple[1], verdict.Q_tuple[4]
            if ok and not sem:
                detail = synthesize(run, verdict, target, sql, observe=False)
                schema = FeedbackDraft("", "", ("", ""), (("catalog_data", detail),))
                evidence = schema if quiet else with_lint(schema, evidence)
            return Decision((*quality, sem, neg_diffs, -len(ax)), bool(ok and sem and quiet), evidence, verdict.outcome.get("evidence_error"), bool(ax))
        return Decision(rank, ok and quiet, evidence, ax_warning=bool(ax))
    if mode == "no_semantic":
        return Decision((int(ok), -len(run.events), draft), ok and not run.events, synthesize(run, None, None, sql))
    verdict = evaluate_candidate(run, target, sql, physical=mode != "no_physical",
                                 catalog_data=mode != "no_catalog_data_check")
    q = verdict.Q_tuple
    evidence_error = verdict.outcome.get("evidence_error")
    if mode == "resample_same_judge":
        return Decision(q, bool(q[0]), "" if q[0] else RESAMPLE, evidence_error)
    note = synthesize(run, verdict, target, sql, observe=mode != "no_physical")
    if mode == "no_physical":
        return Decision((q[1], q[3], q[4], draft), bool(q[1]), note)
    if mode == "verbose_history":
        # Uncompressed candidate-side evidence only. Avoid exposing the target script.
        note += "\n" + repr(run.raw) + "\n" + repr(run.post.catalog if run.post else ())
    return Decision(q, bool(q[0]), note, evidence_error)


def migguard_repair_loop(case, box, initial, adapter, *, mode="migguard_repair", k=3, lint=None):
    require_registered(case.op_id)
    mode = ALIASES.get(mode, mode)
    if k not in {0, 1, 2, 3} or mode not in MODES:
        raise ValueError("invalid repair configuration")
    if mode == "default" and (k != 0 or case.prompt_default is None):
        raise ValueError("default requires K=0 and its verified prompt")
    if mode in PROMPT_CONTROLS | {"default"} and isinstance(initial, CachedPromptAdapter):
        raise ValueError("zero_dt_prompt intervention requires a fresh first response")
    if isinstance(initial, RemoteAdapter):
        initial.first_arm = first_arm(mode)
    target = None
    stock = mode in STATIC | STOCK_CATALOG | {"no_physical"}
    if mode not in STATIC | {"no_semantic"}:
        try:
            target = prepare(case, box, physical=not stock, damp_exemption=mode != "no_damp_exemption")
        except Exception as error:
            error.case_stage = "prepare"
            raise
    history = []
    prompt = case.prompt_default if mode == "default" else case.prompt_zero_dt_prompt
    if mode == "zero_dt_protocol":
        prompt += "\n\n" + PROTOCOL
    messages = [{"role": "user", "content": prompt}]
    receipt, recovery, best = "", False, 0
    for t in range(k + 1):
        try:
            low_effort = recovery or (t == 0 and mode == "low_reasoning_control")
            if t == 0 and mode == "low_reasoning_control":
                response = initial.low_effort_zero_dt_prompt(case.op_id, messages)
            else:
                response = (adapter if t else initial).generate(case.op_id, messages, recovery=recovery, turn=t)
        except ContextLimit as error:
            error.request_turn = t
            if mode != "verbose_history" or t == 0:
                raise
            response = Response("", "length")
        except Exception as error:
            error.request_turn = t
            raise
        ext = extract_answer(response.content, finish_reason=response.finish_reason)
        run = box.run(ext, stock=stock)
        decision = decide(mode, run, ext.sql, target, lint)
        accept = t == 0 or mode == "no_monotonic" or decision.rank > history[best].decision.rank
        if accept:
            best, receipt = t, ""
        elif mode != "resample_same_judge":
            receipt = negative(t, decision.feedback)
        history.append(Attempt(t, response, ext, decision, accept, best, messages, low_effort))
        anchor = history[best]
        if anchor.decision.stop or t == k:
            break
        truncated = anchor.extraction.truncated and not anchor.extraction.closed_fence
        recovery = recovery or run.exec_failure == "C1e"
        if mode == "verbose_history":
            messages = [*messages, {"role": "assistant", "content": response.content},
                        {"role": "user", "content": decision.feedback}]
        else:
            messages = state_anchor(case.prompt_zero_dt_prompt, anchor.extraction.sql, anchor.decision.evidence,
                                    truncated=truncated, receipt=receipt)
            if mode == "resample_same_judge" and (truncated or not anchor.extraction.sql.strip()):
                messages[1] = {"role": "assistant", "content": "```sql\n\n```"}
    winner = history[best]
    if mode in STOCK_CATALOG:
        final = box.run(winner.extraction, stock=True)
        if decide(mode, final, winner.extraction.sql, target, lint).rank != winner.decision.rank:
            raise RuntimeError("final stock replay changed selection evidence")
    else:
        final = box.crosscheck(winner.extraction)
    if mode in FULL_JUDGE and evaluate_candidate(final, target, winner.extraction.sql).Q_tuple != winner.decision.rank:
        raise RuntimeError("final dual replay changed selection evidence")
    return Result(tuple(history), final)
