"""Frozen Squawk adapter, diagnostic coordinates and visibility (§3.3)."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from feedback import DOLLAR


SHA256 = "62e2df12169cfdc77bb5f151261cdce419db9b72c49816d6fbcc421314bf1083"
CATEGORIES = {
    "A": frozenset("""
        adding-field-with-default adding-foreign-key-constraint adding-not-nullable-field
        adding-required-field adding-serial-primary-key-field ban-alter-domain-with-add-constraint
        ban-create-domain-with-constraint changing-column-type constraint-missing-not-valid
        disallowed-unique-constraint prefer-repack require-concurrent-index-creation
        require-concurrent-index-deletion require-concurrent-partition-detach require-concurrent-reindex
    """.split()),
    "X": frozenset("""
        ban-concurrent-index-creation-in-transaction ban-uncommitted-transaction transaction-nesting
    """.split()),
    "D": frozenset("ban-drop-column ban-drop-table ban-drop-schema ban-drop-database ban-truncate-cascade".split()),
    "P": frozenset("syntax-error semantic-error".split()),
}
STYLES = frozenset("""
    renaming-column renaming-table prefer-bigint-over-int prefer-bigint-over-smallint prefer-identity
    prefer-robust-stmts prefer-text-field prefer-timestamp-tz prefer-timestamptz ban-char-field
    ban-drop-not-null unused-ignore require-timeout-settings require-enum-value-ordering
    require-table-schema identifier-too-long require-lock-timeout require-statement-timeout
    ban-duplicate-column-assignments ban-drop-view ban-drop-function ban-drop-type ban-drop-default
    ban-drop-trigger ban-drop-sequence ban-drop-domain ban-drop-constraint renaming-object
    ban-set-schema ban-alter-identity ban-drop-extension ban-alter-generated-expression
    ban-drop-index ban-set-default ban-disable-trigger ban-replica-identity ban-drop-policy
    ban-revoke ban-replace-view-function ban-alter-policy-condition ban-alter-policy-roles
    ban-create-policy ban-alter-function-options ban-alter-view-options ban-alter-role-options
    ban-alter-database-options ban-alter-row-level-security ban-new-write-restriction ban-add-enum-value
    ban-add-composite-attribute ban-add-column ban-detach-inheritance ban-alter-sequence-values
    ban-alter-system-options ban-alter-extension
""".split())
CATEGORY = {rule: group for group, subset in (CATEGORIES | {"S": STYLES}).items() for rule in subset}
ESCAPE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)")
HEADER = re.compile(r"(?m)^(warning|error)\[([a-z0-9-]+)\]: (.*)$")
SUMMARY = re.compile(r"(?m)^Find detailed examples and solutions for each rule at ")
EOL = re.compile(rb"\r\n|\r|\n")


class ToolFailure(RuntimeError):
    pass


def remove_ansi(raw):
    stripped = ESCAPE.sub(b"", raw)
    if b"\x1b" in stripped:
        raise ToolFailure("unexpected or incomplete terminal escape sequence")
    return stripped.decode("utf-8", errors="strict")


def utf8_span(raw_sql, item):
    preamble = 3 if raw_sql.startswith(b"\xef\xbb\xbf") else 0
    view = raw_sql[preamble:]
    line_offsets = [0] + [match.end() for match in EOL.finditer(view)]
    positions = []
    for lkey, ckey in (("line", "column"), ("line_end", "column_end")):
        line, col = item[lkey], item[ckey]
        if type(line) is not int or type(col) is not int or not 0 <= line < len(line_offsets) or col < 0:
            return None
        offset = line_offsets[line] + col
        limit = line_offsets[line + 1] if line + 1 < len(line_offsets) else len(view) + 1
        if offset >= limit or (offset < len(view) and (view[offset] & 0xc0) == 0x80):
            return None
        positions.append(offset + preamble)
    return tuple(positions) if positions[0] <= positions[1] else None


@dataclass(frozen=True)
class Diagnostic:
    group: str
    item: dict
    span: tuple[int, int] | None
    display: tuple[int, int]

    @property
    def key(self):
        return self.item["rule_name"], self.span, self.item["message"]

    def visible(self, prefix_chars):
        return self.display[1] <= prefix_chars


def bind_reports(raw_sql, tty, structured, tty_rc, json_rc):
    clean = remove_ansi(tty)
    try:
        items = json.loads(structured)
    except (UnicodeDecodeError, ValueError) as err:
        raise ToolFailure("invalid Squawk JSON") from err
    if not isinstance(items, list) or tty_rc != int(bool(items)) or tty_rc != json_rc:
        raise ToolFailure("inconsistent Squawk exit and result")
    headers = list(HEADER.finditer(clean))
    if len(headers) != len(items):
        raise ToolFailure("Squawk tty and JSON diagnostic count differ")
    summary = SUMMARY.search(clean)
    result = []
    for i, (header, item) in enumerate(zip(headers, items)):
        if (item.get("file") != "submission.sql" or header[2] != item.get("rule_name")
                or header[1] != item.get("level", "").lower() or header[3] != item.get("message")):
            raise ToolFailure("Squawk tty and JSON disagree on diagnostic identity")
        if header[2] not in CATEGORY:
            raise ToolFailure(f"unregistered Squawk rule {header[2]}")
        stop = headers[i + 1].start() if i + 1 < len(headers) else (
            summary.start() if summary else len(clean)
        )
        stop = header.start() + len(clean[header.start():stop].rstrip("\r\n"))
        result.append(Diagnostic(CATEGORY[header[2]], item, utf8_span(raw_sql, item),
                                 (header.start(), stop)))
    return clean, result


def comment_bodies(sql):
    """Yield top-level SQL comment body character ranges, respecting quoted text."""
    i = 0
    while i < len(sql):
        char = sql[i]
        if sql.startswith("--", i):
            end = i + 2
            while end < len(sql) and sql[end] not in "\r\n":
                end += 1
            yield i + 2, end
            i = end
            continue
        if sql.startswith("/*", i):
            start = i + 2
            i = start
            depth = 1
            while i < len(sql) and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if not depth:
                yield start, i - 2
            continue
        if char in {"'", '"'}:
            escape = char == "'" and i > 0 and sql[i - 1] in "eE" and (
                i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$")
            )
            i += 1
            while i < len(sql):
                if escape and sql[i] == "\\":
                    i += 2
                elif sql[i] != char:
                    i += 1
                elif sql[i + 1:i + 2] == char:
                    i += 2
                else:
                    i += 1
                    break
            continue
        if char == "$" and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] in "_$")):
            match = DOLLAR.match(sql, i)
            if match:
                end = sql.find(match[0], match.end())
                i = len(sql) if end < 0 else end + len(match[0])
                continue
        i += 1


def blank_ignore_directives(raw_sql):
    sql = raw_sql.decode("utf-8")
    masked = bytearray(raw_sql)
    directives = []
    for start, end in comment_bodies(sql):
        body = sql[start:end]
        text = body.strip().split("--", 1)[0].rstrip()
        key = next((key for key in ("squawk-ignore-file", "squawk-ignore")
                    if text == key or text.startswith(key + " ") or text.startswith(key + "\t")), None)
        if key is None:
            continue
        offset = len(sql[:start].encode("utf-8"))
        raw = body.encode("utf-8")
        masked[offset:offset + len(raw)] = bytes(ch if ch in (10, 13) else 32 for ch in raw)
        directives.append({"span": (offset, offset + len(raw)), "scope": key,
                           "rules": [item.strip() for item in text[len(key):].split(",")],
                           "text": text})
    return bytes(masked), directives


def reopened_diagnostics(raw, masked):
    """Compare the same parser/lexer applying the real directives and the no-directive copy."""
    old = Counter(item.key for item in raw)
    found = []
    for diag in masked:
        if old[diag.key]:
            old[diag.key] -= 1
        elif diag.group != "P":
            found.append(diag)
    if any(item.group == "P" for item in masked) and not any(item.group == "P" for item in raw):
        raise ToolFailure("ignore masking changed SQL parsing")
    return found


class Squawk:
    def __init__(self, binary):
        self.binary = Path(binary).resolve()
        if sha256(self.binary.read_bytes()).hexdigest() != SHA256:
            raise ToolFailure("Squawk binary identity mismatch")

    def _run(self, sql, directory):
        directory = Path(directory)
        directory.mkdir(mode=0o700)
        (directory / "submission.sql").write_bytes(sql)
        (directory / "empty.squawk.toml").write_bytes(b"")
        prefix = [str(self.binary), "--config", "empty.squawk.toml", "--pg-version=16.0",
                  "--no-assume-in-transaction"]
        reports = []
        for reporter in ("tty", "json"):
            args = [*prefix, f"--reporter={reporter}", "submission.sql"]
            completed = subprocess.run(args, cwd=directory, timeout=30, capture_output=True,
                                       env={"RAYON_NUM_THREADS": "1", "LC_ALL": "C.UTF-8"})
            from technical import check_tool_space
            check_tool_space(completed.stderr)
            (directory / f"{reporter}.stdout").write_bytes(completed.stdout)
            (directory / f"{reporter}.stderr").write_bytes(completed.stderr)
            (directory / f"{reporter}.code").write_text(str(completed.returncode), encoding="ascii")
            if completed.stderr:
                raise ToolFailure("unexpected Squawk standard error")
            reports.append(completed)
        tty, js = reports
        clean, diagnosed = bind_reports(sql, tty.stdout, js.stdout, tty.returncode, js.returncode)
        (directory / "tty.clean").write_text(clean, encoding="utf-8", newline="")
        return clean, diagnosed

    def run(self, sql, directory):
        clean, original, reopened, _ = self.run_with_provenance(sql, directory, tolerate_mask_failure=False)
        return clean, original, reopened

    def run_with_provenance(self, sql, directory, *, tolerate_mask_failure=True):
        directory = Path(directory)
        directory.mkdir(mode=0o700)
        clean, original = self._run(sql, directory / "original")
        copy, directives = blank_ignore_directives(sql)
        if not directives:
            return clean, original, [], True
        (directory / "directives.json").write_text(json.dumps(directives, ensure_ascii=False),
                                                 encoding="utf-8")
        try:
            _, masked = self._run(copy, directory / "masked")
            return clean, original, reopened_diagnostics(original, masked), True
        except (ToolFailure, OSError) as err:
            from technical import stop_if_disk_full
            stop_if_disk_full(err)
            if not tolerate_mask_failure:
                raise
            return clean, original, [], False
