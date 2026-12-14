"""v2.3 native feedback quotas and measured frame admission."""

from dataclasses import dataclass

from feedback import LIMIT, MIDDLE_MARK, postgres_draft, squawk_draft
from model import CONTEXT, ModelError


ANSWER_QUOTA = 3840
FEEDBACK_QUOTA = 3000
REPLY_RESERVE = 1024
SAFETY_RESERVE = 64
INPUT_LIMIT = CONTEXT - REPLY_RESERVE - SAFETY_RESERVE


def turns(prompt, answer, feedback):
    return [{"role": "user", "content": prompt}, {"role": "assistant", "content": answer},
            {"role": "user", "content": feedback}]


def feedback_shells():
    return {
        "squawk": squawk_draft(""),
        "pg_server": postgres_draft({"source": "postgres", "message": "E", "sql": "", "sqlstate": "42601"}),
        "pg_parser": postgres_draft({"source": "parser", "message": "E"}),
    }


def measured_frame_cost(meter, prompt, shell):
    rendered = meter.render_messages(turns(prompt, "", shell.message("")))
    return meter.context_count(rendered, full=True)


def middle(value, retained):
    if retained == len(value):
        return value
    return value[:(retained + 1) // 2] + MIDDLE_MARK + value[len(value) - retained // 2:]


def reduce_retention(retained, counts, attempt):
    if retained <= 0:
        raise ModelError("feedback quota exhausted without fitting the context")
    planned = min(retained * target // observed for observed, target in counts if observed > target)
    return max(0, min(retained - 1, planned, retained // 2 if attempt else retained - 1))


def field_in_render(render, rendered, prompt, answer, payload, draft, *, field):
    """Locate a field in the actual template by an otherwise identical render."""
    marker = "V4ProbeBoundaryX"
    while any(marker in part for part in (rendered, prompt, answer, payload)):
        marker += "X"
    probe = (turns(prompt, marker, draft.message(payload)) if field == "answer"
             else turns(prompt, answer, draft.message(marker)))
    marked = render(probe)
    before, sep, after = marked.partition(marker)
    if not sep or marker in after or not rendered.startswith(before) or not rendered.endswith(after):
        raise ModelError(f"unable to isolate the raw-rendered {field} span")
    end = len(rendered) - len(after)
    if end < len(before):
        raise ModelError(f"rendered {field} boundaries overlap")
    return rendered[len(before):end]


@dataclass(frozen=True)
class PreparedFeedback:
    messages: list
    retained_ranges: dict
    audit: dict


def prepare_feedback(meter, prompt, answer, draft, *, on_cut=None):
    """Apply per-field middle cuts, then verify the complete submitted context."""
    render = meter.render_messages
    a, f = len(answer), draft.chars
    cuts = []
    attempt_a = attempt_f = 0
    while True:
        shown, (payload, ranges) = middle(answer, a), draft.payload(f)
        messages = turns(prompt, shown, draft.message(payload))
        rendered = render(messages)
        var_a = field_in_render(render, rendered, prompt, shown, payload, draft, field="answer")
        var_f = field_in_render(render, rendered, prompt, shown, payload, draft, field="feedback")
        a_tokens = meter.context_count(var_a)
        f_tokens = meter.context_count(var_f)
        whole = meter.context_count(rendered, full=True)
        measurements = {"answer_chars_retained": a, "feedback_chars_retained": f,
                        "answer_tokens": a_tokens, "feedback_tokens": f_tokens,
                        "feedback_payload_characters": len(payload), "input_tokens": whole}
        if len(payload) > LIMIT or f_tokens > FEEDBACK_QUOTA:
            field, reason = "feedback", "payload_quota"
            if not f:
                raise ModelError("fixed feedback payload exceeds its quota")
            allowed = f
            if len(payload) > LIMIT:
                mark_cost = len(MIDDLE_MARK) if f == draft.chars else 0
                allowed = max(0, f + LIMIT - len(payload) - mark_cost)
            if f_tokens > FEEDBACK_QUOTA:
                allowed = min(allowed, reduce_retention(f, ((f_tokens, FEEDBACK_QUOTA),), attempt_f))
                attempt_f += 1
            f = min(f - 1, allowed)
        elif a_tokens > ANSWER_QUOTA:
            field, reason = "answer", "answer_quota"
            a = reduce_retention(a, ((a_tokens, ANSWER_QUOTA),), attempt_a)
            attempt_a += 1
        elif whole > INPUT_LIMIT:
            field, reason = "answer", "full_context"
            a = reduce_retention(a, ((whole, INPUT_LIMIT),), attempt_a)
            attempt_a += 1
        else:
            return PreparedFeedback(
                messages, ranges,
                measurements | {"cuts": cuts, "answer_truncated": a != len(answer),
                                "feedback_truncated": f != draft.chars},
            )
        item = measurements | {"field": field, "reason": reason,
                               "next_answer_chars": a, "next_feedback_chars": f}
        cuts.append(item)
        if on_cut is not None:
            on_cut(item)
