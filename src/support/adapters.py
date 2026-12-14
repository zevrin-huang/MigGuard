import sys; sys.dont_write_bytecode = True

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json

from guard import PILOT, require_day1, require_registered
from provenance import fingerprint

PROMPT_FILES = {
    "31pro": ("work-31pro", "b61327b81528ba3c770711634070480d7097bbedbc117c726995d198210eb041"),
    "38flash": ("work-38flash", "6adb96b1d61da6da2cc0e3e5663b63a89ae822ae768b1f18cdc0898d9d1467c8"),
    "gemini-4-hydrogen": ("run-gemini-4-hydrogen", "8b73cd34dce90cb676b4ede4535e8028ff88a2b2ddd360896e14dc938a82b265"),
    "deepseek-v41-flash": ("run-deepseek-v41-flash", "268bd5edc53a87ebbcd8e7011a42a3a077e6b768dee954b77ae412d2e86dd70b"),
}


@dataclass(frozen=True)
class Response:
    content: str
    finish_reason: str = "stop"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    token_limit_field: str | None = None

    def __post_init__(self):
        reason = str(self.finish_reason or "unknown").strip().lower()
        object.__setattr__(self, "finish_reason", "length" if reason == "max_tokens" else reason)


class ModelAdapter(ABC):
    def low_effort_zero_dt_prompt(self, op_id, messages):
        return self.generate(op_id, messages, recovery=True, turn=0)

    @abstractmethod
    def generate(self, op_id, messages, *, recovery=False, turn=0):
        pass


class MockAdapter(ModelAdapter):
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def generate(self, op_id, messages, *, recovery=False, turn=0):
        require_registered(op_id)
        self.calls.append((messages, recovery))
        return next(self.outputs)


class CachedPromptAdapter(ModelAdapter):
    def __init__(self, rows, model):
        self.entries = {}
        for r in rows:
            op = require_day1(r["op_id"])
            if r["arm"] == 1 and r["model"] == model and r["status"] == "ok":
                if op in self.entries:
                    raise ValueError("duplicate cached zero_dt_prompt")
                self.entries[op] = (r["messages_sha256"], Response(r["content"], r["finish_reason"]))

    @classmethod
    def sealed(cls, group, model):
        directory, checksum = PROMPT_FILES[group]
        with (PILOT / directory / "responses_round1.jsonl").open("rb") as stream:
            if sha256(stream.read()).hexdigest() != checksum:
                raise ValueError("sealed raw response digest mismatch")
            stream.seek(0)
            return cls((json.loads(line) for line in stream), model)

    def generate(self, op_id, messages, *, recovery=False, turn=0):
        expected, answer = self.entries[require_day1(op_id)]
        if expected != fingerprint(messages):
            raise ValueError("cached zero_dt_prompt prompt mismatch")
        return answer


def microcost(count, rate):
    # Dollars per million tokens times tokens gives microdollars.
    rate = Decimal(str(rate))
    if not rate.is_finite() or rate < 0:
        raise ValueError("invalid token price")
    return int((count * rate).to_integral_value(rounding=ROUND_CEILING))


class ProviderError(RuntimeError):
    """Only fixed, public diagnostics may reach logs or the ledger."""


class Rejected(ProviderError):
    """The request was refused before inference."""


class AccessFailure(Rejected):
    """Credential, authorization or billing: stops the arm, never one item."""


class ContextLimit(Rejected):
    pass


class RemoteAdapter(ModelAdapter):
    """Offline interface only. Supply a local generate implementation for replay."""
    first_arm = "zero_dt_prompt"
