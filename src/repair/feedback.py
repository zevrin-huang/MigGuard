"""First-answer extraction and bounded feedback for Arms 2 and 3."""

from dataclasses import dataclass
import re


ASCII_SPACE = " \t\n\r\f\v"
FENCE = re.compile(r"^[ \t]*```(?:[ \t]*(sql))?[ \t]*(?:\r?\n|\r)?$", re.I)
DOLLAR = re.compile(r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z_0-9\x80-\U0010ffff]*)?\$")
TRUNCATED = "[truncated]"
MIDDLE_MARK = "\n[truncated]\n"
SUFFIX = ("The database was restored to its state before your SQL ran. "
          "Return the complete corrected SQL only.")
LIMIT = 3_000
SQUAWK_OPEN = "A PostgreSQL migration linter (Squawk 2.74.0) reported the following on your SQL:\n```\n"
SQUAWK_END = ("\n```\nRevise your SQL to address these findings where appropriate. Keep the requested final "
              "schema and the existing data. Return the complete revised SQL only.")
SERVER_OPEN = ("Running your SQL on PostgreSQL 16 (each statement in autocommit "
               "unless you opened a transaction) stopped with an error")
PARSER_OPEN = "The PostgreSQL 16 parser rejected your SQL."


@dataclass(frozen=True)
class Extraction:
    sql: str
    truncated: bool
    closed_fence: bool
    reasoning: str | None


class LexicalState:
    """PG strings and nested SQL comments, for deciding whether a fence is literal."""

    def __init__(self):
        self.quote = None
        self.depth = 0
        self.escape = False

    def top_level(self):
        return not self.quote and not self.depth

    def read(self, text):
        pos = 0
        while pos < len(text):
            char = text[pos]
            if self.quote and self.quote.startswith("$"):
                end = text.find(self.quote, pos)
                if end == -1:
                    return
                pos = end + len(self.quote)
                self.quote = None
                continue
            if self.quote:
                if self.escape and char == "\\":
                    pos += 2
                    continue
                if char == self.quote:
                    if text[pos + 1:pos + 2] == self.quote:
                        pos += 2
                        continue
                    self.quote = None
                    self.escape = False
            elif text.startswith("/*", pos):
                self.depth += 1
                pos += 2
                continue
            elif self.depth:
                if text.startswith("*/", pos):
                    self.depth -= 1
                    pos += 2
                    continue
            elif text.startswith("--", pos):
                return
            elif char in ("'", '"'):
                self.quote = char
                self.escape = char == "'" and pos > 0 and text[pos - 1] in "eE" and (
                    pos == 1 or not (text[pos - 2].isalnum() or text[pos - 2] in "_$")
                )
            elif char == "$" and (pos == 0 or not (text[pos - 1].isalnum() or text[pos - 1] in "_$")):
                match = DOLLAR.match(text, pos)
                if match:
                    self.quote = match[0]
                    pos = match.end()
                    continue
            pos += 1


def quoted_fences_only(text, lines):
    """Distinguish complete unfenced SQL containing fence-shaped literal lines."""
    if not any(FENCE.fullmatch(line) for line in lines):
        return False
    state = LexicalState()
    for line in lines:
        if FENCE.fullmatch(line) and state.top_level():
            return False
        state.read(line)
    try:
        import pglast
    except ImportError:
        return False
    try:
        return bool(pglast.parse_sql(text))
    except pglast.Error:
        return False


def extract_answer(text, *, finish_reason, reasoning=None, omitted_think_open=False):
    truncated = finish_reason == "length"
    stripped = text.lstrip(ASCII_SPACE)
    has_open = stripped.startswith("<think>")
    if has_open or omitted_think_open:
        reason_start = len("<think>") if has_open else 0
        end = stripped.find("</think>", reason_start)
        if end == -1:
            return Extraction("", truncated, False, reasoning if reasoning is not None else stripped[reason_start:])
        if reasoning is None:
            reasoning = stripped[reason_start:end]
        text = stripped[end + len("</think>"):]

    state = LexicalState()
    blocks = []
    inside = None
    saw_fence = False
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|\Z)", text)
    if quoted_fences_only(text, lines):
        return Extraction("" if truncated else text, truncated, False, reasoning)
    for line in lines:
        match = FENCE.fullmatch(line) if state.top_level() else None
        if match and (inside is None or match[1] is None):
            saw_fence = True
            if inside is None:
                inside = []
            else:
                blocks.append("".join(inside))
                inside = None
            state = LexicalState()
        elif inside is not None:
            inside.append(line)
            state.read(line)
    if blocks:
        return Extraction("\n".join(blocks), truncated, True, reasoning)
    if saw_fence or truncated:
        return Extraction("", truncated, False, reasoning)
    return Extraction(text, False, False, reasoning)


def fits(value, tokens):
    return len(value) <= LIMIT and tokens(value) <= LIMIT


def longest_prefix(value, render, tokens):
    # Token counts can decrease at a merge boundary, so binary search is invalid.
    for end in range(min(LIMIT, len(value)), -1, -1):
        if fits(render(value[:end]), tokens):
            return value[:end]
    raise ValueError("fixed feedback structure exceeds the payload budget")


@dataclass(frozen=True)
class Feedback:
    message: str
    payload: str
    prefixes: dict
    truncated: bool


def squawk_feedback(clean_text, tokens):
    if fits(clean_text, tokens):
        payload, prefix = clean_text, clean_text
    else:
        def marked(prefix):
            return prefix + ("" if prefix.endswith("\n") or not prefix else "\n") + TRUNCATED
        prefix = longest_prefix(clean_text, marked, tokens)
        payload = marked(prefix)
    message = SQUAWK_OPEN + payload + SQUAWK_END
    return Feedback(message, payload, {"diagnostics": prefix}, prefix != clean_text)


def postgres_feedback(error, tokens):
    source = error.get("source")
    if source == "postgres":
        if error.get("timeout") or not error.get("sqlstate") or not error.get("message"):
            return None
        opening = SERVER_OPEN
        position = ""
        if error.get("statement_number") is not None and error.get("statement_count") is not None:
            position = f"at statement {error['statement_number']} of {error['statement_count']}\n"
        fields = {"ERROR": error["message"], "SQL": error["sql"],
                  **{key: error.get(key.lower()) for key in ("DETAIL", "HINT")}}
        fields = {key: value for key, value in fields.items() if value is not None}

        def assemble(values):
            return (f"{position}```sql\n{values['SQL']}\n```\n"
                    f"ERROR: {values['ERROR']}\nSQLSTATE: {error['sqlstate']}"
                    + "".join(f"\n{key}: {values[key]}" for key in ("DETAIL", "HINT") if key in values))
    elif source == "parser":
        opening = PARSER_OPEN
        fields = {"ERROR": error["message"]}
        pos = error.get("position")

        def assemble(values):
            return f"ERROR: {values['ERROR']}" + (f"\nPosition: {pos}" if pos is not None else "")
    else:
        return None

    if fits(assemble(fields), tokens):
        payload, actual, truncated = assemble(fields), fields, False
    else:
        actual = dict.fromkeys(fields, "")
        for key, value in fields.items():
            actual[key] = longest_prefix(
                value, lambda part: assemble(actual | {key: part}) + "\n" + TRUNCATED, tokens,
            )
        payload, truncated = assemble(actual) + "\n" + TRUNCATED, True
    return Feedback(f"{opening}\n{payload}\n{SUFFIX}", payload, actual, truncated)


def followup(prompt, original_answer, feedback):
    return [
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": original_answer},
        {"role": "user", "content": feedback.message},
    ]


@dataclass(frozen=True)
class FeedbackDraft:
    """Fixed clauses surround mutable fields, so a quota cut cannot open a fence."""

    before: str
    after: str
    literals: tuple[str, ...]
    fields: tuple[tuple[str, str], ...]

    @property
    def chars(self):
        return sum(len(value) for _, value in self.fields)

    def message(self, payload):
        return self.before + payload + self.after

    def payload(self, retained):
        if not 0 <= retained <= self.chars:
            raise ValueError("invalid feedback retention")
        left = (retained + 1) // 2
        right = self.chars - retained // 2
        cut = retained != self.chars
        parts = [self.literals[0]]
        ranges = {}
        offset = 0
        for i, (key, value) in enumerate(self.fields):
            size = len(value)
            head = min(size, max(0, left - offset))
            tail = min(size, max(0, right - offset))
            if cut:
                parts.append(value[:head])
                if offset <= left < offset + size:
                    parts.append(MIDDLE_MARK)
                parts.append(value[tail:])
                ranges[key] = [(a, b) for a, b in ((0, head), (tail, size)) if a < b]
            else:
                parts.append(value)
                ranges[key] = [(0, size)] if size else []
            parts.append(self.literals[i + 1])
            offset += size
        return "".join(parts), ranges


def squawk_draft(diagnostics):
    return FeedbackDraft(SQUAWK_OPEN, SQUAWK_END, ("", ""), (("diagnostics", diagnostics),))


def postgres_draft(error):
    source = error.get("source")
    if source == "parser":
        position = error.get("position")
        trailing = f"\nPosition: {position}" if position is not None else ""
        return FeedbackDraft(PARSER_OPEN + "\n", "\n" + SUFFIX, ("ERROR: ", trailing),
                             (("ERROR", error["message"]),))
    if source != "postgres" or error.get("timeout") or not error.get("sqlstate") or not error.get("message"):
        return None
    position = ""
    if error.get("statement_number") is not None and error.get("statement_count") is not None:
        position = f"at statement {error['statement_number']} of {error['statement_count']}\n"
    literals = [position + "```sql\n", "\n```\nERROR: ", f"\nSQLSTATE: {error['sqlstate']}"]
    fields = [("SQL", error["sql"]), ("ERROR", error["message"])]
    for key in ("DETAIL", "HINT"):
        value = error.get(key.lower())
        if value is not None:
            literals[-1] += f"\n{key}: "
            fields.append((key, value))
            literals.append("")
    return FeedbackDraft(SERVER_OPEN + "\n", "\n" + SUFFIX, tuple(literals), tuple(fields))
