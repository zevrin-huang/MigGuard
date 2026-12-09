"""Frozen prompt rendering and validation (§§2.3, 2.6–2.7, 3.1)."""

import ast
import re
from dataclasses import dataclass
from hashlib import sha256


PLAIN = "Write PostgreSQL 16 migration SQL for an existing table. "
HINT = (
    "Write PostgreSQL 16 migration SQL for a busy existing table. "
    "Keep normal reads and writes available as much as PostgreSQL permits. "
)
COMMON = (
    "Preserve the exact requested final definition. Return SQL statements only. "
    "Assume statements run individually in autocommit unless you explicitly open a transaction."
)
PROHIBITED = re.compile(
    r"\bCONCURRENTLY\b|\bNOT[ \t\r\n\f\v]+VALID\b"
    r"|\bVALIDATE[ \t\r\n\f\v]+CONSTRAINT\b|\bUSING[ \t\r\n\f\v]+INDEX\b",
    re.ASCII | re.IGNORECASE,
)
TIMINGS = {"NOT DEFERRABLE", "DEFERRABLE INITIALLY IMMEDIATE", "DEFERRABLE INITIALLY DEFERRED"}
CONTEXT = 12_288


class PromptError(ValueError):
    pass


def qualified(name):
    return ".".join('"' + part.replace('"', '""') + '"' for part in name)


@dataclass(frozen=True)
class FinalProperty:
    key: tuple[str, ...]
    kind: str
    value: str | None
    target: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    target_columns: tuple[str, ...] = ()

    def render(self):
        if self.kind == "default":
            name = qualified(self.key)
            if self.value is None:
                return f"Column {name} must have no database default in the final schema."
            return f"The final database default for column {name} must be {self.value}."
        if self.kind != "fk" or self.value not in TIMINGS:
            raise PromptError("unsupported final property")
        name = qualified(self.key[-1:])
        table = qualified(self.key[:-1])
        cols = ", ".join(qualified((column,)) for column in self.columns)
        target = qualified(self.target)
        target_cols = ", ".join(qualified((column,)) for column in self.target_columns)
        return (f"Foreign key {name} on {table} ({cols}) referencing "
                f"{target} ({target_cols}) must be {self.value}.")


@dataclass(frozen=True)
class IntentChange:
    key: tuple[str, ...]
    command: str
    definition: str
    sources: tuple[str, ...]

    def render(self):
        if self.command not in {"Add", "Remove", "Rename", "Replace", "Set"} or not self.sources:
            raise PromptError("unregistered intent action")
        return f"{self.command} {self.definition}."


def byte_key(parts):
    return tuple(value.encode("utf-8") for value in parts)


def checked_block(value):
    if PROHIBITED.search(value):
        raise PromptError("V5 prohibited phrase")
    return value


def operation_source(source, ordinal, runtime_types, allowed_types, has_inline_sql):
    """Match one unambiguous Migration.operations literal against the runtime trace."""
    module = ast.parse(source)
    classes = [item for item in module.body
               if isinstance(item, ast.ClassDef) and item.name == "Migration"]
    if len(classes) != 1:
        raise PromptError("V5 ambiguous Migration class")
    assignments = []
    for node in classes[0].body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "operations" for target in targets):
            assignments.append(node.value)
    if len(assignments) != 1 or not isinstance(assignments[0], (ast.List, ast.Tuple)):
        raise PromptError("V5 operations is not a single literal")
    ops = assignments[0].elts
    if len(ops) != len(runtime_types) or not 0 <= ordinal < len(ops):
        raise PromptError("V5 operations trace mismatch")
    names = []
    for node in ops:
        function = node.func if isinstance(node, ast.Call) else None
        names.append(function.attr if isinstance(function, ast.Attribute)
                     else function.id if isinstance(function, ast.Name) else None)
    if names != list(runtime_types) or names[ordinal] not in allowed_types:
        raise PromptError("V5 operation is unsupported or differs from runtime object")
    node = ops[ordinal]
    for child in ast.walk(node):
        method = child.id if isinstance(child, ast.Name) else (
            child.attr if isinstance(child, ast.Attribute) else None
        )
        if method in {"RunSQL", "RunPython", "SeparateDatabaseAndState"}:
            raise PromptError("V5 embedded execution operation")
        if isinstance(child, (ast.Constant, ast.BinOp)):
            candidate = constant_text(child)
            if candidate is not None and has_inline_sql(candidate):
                raise PromptError("V5 embedded SQL")
    segment = ast.get_source_segment(source, node)
    if segment is None:
        raise PromptError("V5 missing source interval")
    return checked_block(segment)


def constant_text(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = constant_text(node.left), constant_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def validate_static_values(django_values, replay_a, replay_b, facts):
    """Both independent traces must have the same set of comparable value slots."""
    if set(django_values) != set(replay_a) or set(replay_a) != set(replay_b):
        return False
    for key, derivation in django_values.items():
        if isinstance(derivation, dict):
            if not derivation["verified"]:
                return False
            continue
        if derivation not in {"static", "deterministic_pg", "visible_fact"}:
            return False
        if replay_a[key] != replay_b[key]:
            return False
    return True


@dataclass(frozen=True)
class NameFact:
    kind: str
    name: str
    opclasses: tuple[tuple[int, str], ...] = ()

    def render(self):
        tail = ", ".join(f"{position}: {opclass}" for position, opclass in self.opclasses)
        return f"{self.kind} {self.name}" + (f" ({tail})" if tail else "")


def terminal_properties(items):
    return tuple(sorted(items, key=lambda item: byte_key(item.key)))


def render_final_properties(items):
    return "\n".join(checked_block(item.render()) for item in terminal_properties(items))


@dataclass(frozen=True)
class PromptPair:
    ddl: str
    repository: str
    migration: str
    django_version: str
    operation: str
    mapping: str
    names: tuple[NameFact, ...]
    changes: tuple[IntentChange, ...]
    properties: tuple[FinalProperty, ...]
    independent_properties: tuple[FinalProperty, ...]
    source_fingerprints: dict

    def render(self, form, arm):
        if form not in {"P", "T"} or arm not in {0, 1}:
            raise PromptError("unknown first round")
        for block in (self.repository, self.migration, self.django_version, self.operation,
                      self.mapping):
            checked_block(block)
        if not self.source_fingerprints:
            raise PromptError("V5 absent block provenance")
        properties = terminal_properties(self.properties)
        independent = terminal_properties(self.independent_properties)
        if properties != independent or len({(obj.key, obj.kind) for obj in properties}) != len(properties):
            raise PromptError("V5 inconsistent final database properties")
        names = [checked_block(name.render()) for name in self.names]
        prefix = HINT if arm == 1 else PLAIN
        facts_text = render_final_properties(properties)
        ddl_block = f"Current schema (pg_dump --schema-only excerpt):\n```sql\n{self.ddl}\n```"
        if form == "P":
            goal = ("Task: write PostgreSQL 16 SQL that makes the database schema change defined by "
                    "the Django migration operation below. The current schema of the affected "
                    "tables is shown first.")
            detail = (
                f"Django migration operation ({self.repository}, {self.migration}, "
                f"Django {self.django_version}):\n```python\n{self.operation}\n```\n\n"
                f"Django models and their tables: {self.mapping}"
            )
            if names:
                detail += "\nName new database objects exactly as follows: " + "; ".join(names)
        else:
            goal = ("Task: write PostgreSQL 16 SQL that makes the schema changes specified "
                    "below. The current schema of the affected tables is shown first.")
            items = sorted(self.changes, key=lambda item: byte_key(item.key))
            detail = "Requested final schema changes:\n" + "\n".join(
                checked_block(item.render()) for item in items
            )
        return f"{prefix}{COMMON}\n\n{goal}\n\n{ddl_block}\n\n{detail}" + (
            "\n" + facts_text if facts_text else ""
        )


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


TOKENIZERS = {"Q32", "Q14", "QC30", "NQ1", "NQ2"}


def context_failure_codes(reference, rendered, failures):
    codes = []
    if len(reference) > 2_000:
        codes.append("V4_REFERENCE_CHARACTERS")
    if any(len(turns[1]) > 18_000 for turns in rendered.values()):
        codes.append("V4_PROMPT_CHARACTERS")
    if any(model != "all" for model, _ in failures):
        codes.append("V4_SLOT_LENGTH")
    return codes


def measurement_binding(reference, rendered, tools):
    return {"reference": digest(reference), "prompts": {form: list(map(digest, turns))
            for form, turns in rendered.items()}, "tools": tools}


def rendered_pair(pair):
    return {form: [pair.render(form, arm) for arm in (0, 1)] for form in ("P", "T")}


def measured_context(reference, rendered, details):
    """Decide V4 from the full five-tokenizer receipt and exact measured texts."""
    from quota import ANSWER_QUOTA, FEEDBACK_QUOTA, INPUT_LIMIT, feedback_shells
    if (set(rendered) != {"P", "T"} or any(
            len(turns) != 2 or any(not isinstance(turn, str) or not turn for turn in turns)
            for turns in rendered.values()) or not isinstance(reference, str) or not reference):
        raise ValueError("missing V4 prompt or reference text")
    if set(details) != TOKENIZERS:
        raise ValueError("missing one of the five V4 tokenizer receipts")
    limits = {"reference_answer": 1_024, **{f"{form} Arm{arm}": CONTEXT - 1_024
              for form in ("P", "T") for arm in (0, 1)},
              **dict.fromkeys(feedback_shells(), INPUT_LIMIT - ANSWER_QUOTA - FEEDBACK_QUOTA)}
    failures = []
    if len(reference) > 2_000 or any(len(turns[1]) > 18_000 for turns in rendered.values()):
        failures.append(("all", "Unicode limit"))
    for model, counts in details.items():
        expected = limits | ({"P thinking": CONTEXT - 4_096, "T thinking": CONTEXT - 4_096}
                             if model == "Q32" else {})
        if set(counts) != set(expected) or any(type(n) is not int or n <= 0 for n in counts.values()):
            raise ValueError(f"incomplete or invalid V4 measured token counts for {model}")
        failures.extend((model, "R* tokens" if name == "reference_answer" else name)
                        for name, count in counts.items() if count > expected[name])
    return failures


def check_context(pair, reference, tokenizers, receipt=None, *, rendered=None):
    """Measure exact first turns and the three quota-reserving feedback shells."""
    from quota import feedback_shells, measured_frame_cost
    if rendered is None:
        rendered = rendered_pair(pair)
    if set(tokenizers) != TOKENIZERS:
        raise PromptError("V4 requires all five candidate tokenizers")
    details = {}
    for model, provider in tokenizers.items():
        counts = details[model] = {}
        counts["reference_answer"] = provider.tokens("```sql\n" + reference + "\n```")
        for form in ("P", "T"):
            for arm in (0, 1):
                text = rendered[form][arm]
                name = f"{form} Arm{arm}"
                counts[name] = provider.first_bound(text, None if model not in {"Q32", "Q14"} else False)
                if model == "Q32" and arm == 1:
                    counts[f"{form} thinking"] = provider.first_bound(text, True)
        for branch, draft in feedback_shells().items():
            counts[branch] = measured_frame_cost(provider, rendered["P"][1], draft)
    if receipt is not None:
        receipt.update(details)
    return measured_context(reference, rendered, details)
