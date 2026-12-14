"""Independent literal comparison for Django migration defaults."""

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
import re
from uuid import UUID


TYPE_FAMILIES = (
    {"smallint", "int2", "integer", "int", "int4", "bigint", "int8"},
    {"numeric", "decimal"},
    {"real", "float4"},
    {"float8", "double precision"},
    {"varchar", "character varying", "text", "char", "character", "bpchar"},
    {"timestamptz", "timestamp with time zone"},
    {"timestamp", "timestamp without time zone"},
    {"time", "time without time zone"},
    {"timetz", "time with time zone"},
    {"boolean", "bool"},
)


def same_type(left, right):
    def clean(value):
        value = re.sub(r"\([^()]*\)", "", value or "")
        return " ".join(value.lower().removeprefix("pg_catalog.").split())
    left, right = clean(left), clean(right)
    return left == right or any(left in group and right in group for group in TYPE_FAMILIES)


def literal(sql):
    """Read a literal and its casts without executing arbitrary SQL expressions."""
    from pglast import ast, parse_sql
    from pglast.stream import RawStream
    from pglast.parser import ParseError
    try:
        statements = parse_sql("SELECT " + sql)
    except ParseError:
        return False, None, ()
    if len(statements) != 1:
        return False, None, ()
    statement = statements[0].stmt
    if not isinstance(statement, ast.SelectStmt) or len(statement.targetList or ()) != 1:
        return False, None, ()
    node = statement.targetList[0].val
    casts = []
    while isinstance(node, ast.TypeCast):
        casts.append(RawStream()(node.typeName))
        node = node.arg
    if isinstance(node, ast.A_Expr) and node.lexpr is None and node.name[0].sval == "-":
        sign, node = -1, node.rexpr
    else:
        sign = 1
    if not isinstance(node, ast.A_Const):
        return False, None, tuple(casts)
    if node.isnull:
        return True, None, tuple(casts)
    value = node.val
    if isinstance(value, ast.Integer):
        return True, sign * value.ival, tuple(casts)
    if isinstance(value, ast.Float):
        number = Decimal(value.fval)
        return True, number.copy_negate() if sign < 0 else number, tuple(casts)
    if sign == 1 and isinstance(value, ast.String):
        return True, value.sval, tuple(casts)
    if sign == 1 and isinstance(value, ast.Boolean):
        return True, value.boolval, tuple(casts)
    return False, None, tuple(casts)


def interval_parts(value):
    match = re.fullmatch(r"(?:(-?\d+) days? )?(-?)(\d+):(\d\d):(\d\d(?:\.\d{1,6})?)", value)
    if match is None:
        raise ValueError("interval format")
    days, sign, hours, minutes, seconds = match.groups()
    if int(minutes) >= 60 or Decimal(seconds) >= 60:
        raise ValueError("invalid interval time component")
    micros = (3600 * int(hours) + 60 * int(minutes) + Decimal(seconds)) * 1_000_000
    days, micros = int(days or 0), int(micros) * (-1 if sign else 1)
    if not -(2**31) <= days < 2**31 or not -(2**63) <= micros < 2**63:
        raise ValueError("interval exceeds PostgreSQL representation")
    return days, micros


def local_time(value):
    parsed = time.fromisoformat(value)
    return parsed.replace(tzinfo=None), parsed.utcoffset()


def matches_literal(sql, source, pg_type):
    if sql is None:
        return False
    valid, actual, casts = literal(sql)
    if not valid:
        return False
    expected = source["value"]
    kind = source.get("python")
    try:
        if casts and pg_type is None:
            return False
        if kind == "Decimal" or type(expected) in {int, float}:
            return numeric_signature(actual, casts, pg_type, expected) is not None
        # Walk from the innermost conversion to the column assignment. Only
        # conversions proven to preserve this literal's value can serve as evidence.
        for destination in [*reversed(casts), pg_type]:
            if destination is not None and not preserves_value(actual, destination, kind, expected):
                return False
        if kind == "timedelta":
            days, seconds, micros = expected
            return interval_parts(actual) == (days, seconds * 1_000_000 + micros)
        if kind == "time":
            return local_time(actual) == local_time(expected)
        temporal = {"date": date, "datetime": datetime, "time": time}
        if kind in temporal:
            decode = temporal[kind].fromisoformat
            return decode(actual) == decode(expected)
        if kind == "UUID":
            return UUID(actual) == UUID(expected)
        if kind == "bytes":
            return actual == "\\x" + expected
    except (ValueError, TypeError, AttributeError, InvalidOperation, OverflowError):
        return False
    return type(actual) is type(expected) and actual == expected


def type_parts(destination):
    type_name = " ".join(destination.lower().removeprefix("pg_catalog.").split())
    match = re.fullmatch(r"([a-z0-9 ]+?)(?:\(([0-9]+)(?:,\s*(-?[0-9]+))?\))?( with(?:out)? time zone)?", type_name)
    if not match:
        raise ValueError("unsupported PostgreSQL type")
    name, precision, scale, timezone = match.groups()
    return name + (timezone or ""), precision, scale


def same_literal_bytes(first, second, source, pg_type):
    if not all(matches_literal(sql, source, pg_type) for sql in (first, second)):
        return False
    expected = source["value"]
    if source.get("python") == "Decimal" or type(expected) in {int, float}:
        return numeric_signature(*literal(first)[1:], pg_type, expected) == numeric_signature(
            *literal(second)[1:], pg_type, expected)
    if source.get("python") == "timedelta":
        return interval_parts(literal(first)[1]) == interval_parts(literal(second)[1])
    return True


def numeric_signature(value, casts, pg_type, expected):
    from struct import pack, unpack
    if type(value) not in {str, int, Decimal}:
        return None
    if type(value) is str and not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?",
                                             value.strip()):
        return None
    number = Decimal(value)
    if not number.is_finite():
        return None
    # Unquoted SQL decimals are already PostgreSQL numeric constants. Integer
    # and numeric representations cannot carry the sign of zero.
    exact_input = False
    if type(value) is not str and not number:
        number = number.copy_abs()
    binary = False
    display_scale = max(0, -number.as_tuple().exponent)
    sizes = {"smallint": 16, "int2": 16, "integer": 32, "int": 32, "int4": 32,
             "bigint": 64, "int8": 64}
    for destination in [*reversed(casts), pg_type]:
        if destination is None:
            continue
        name, precision, scale = type_parts(destination)
        if name in sizes:
            limit = 2**(sizes[name] - 1)
            if precision is not None or number != number.to_integral_value() or not -limit <= number < limit:
                return None
            binary = False
            exact_input = True
            if not number:
                number = number.copy_abs()
            display_scale = 0
        elif name in {"numeric", "decimal"}:
            # PostgreSQL's float-to-numeric conversion rounds to decimal significant digits.
            if binary:
                return None
            exact_input = True
            if not number:
                number = number.copy_abs()
            if precision is not None:
                if not fits_numeric(number, int(precision), int(scale or 0)):
                    return None
                display_scale = max(0, int(scale or 0))
        elif name in {"float8", "double precision", "float4", "real"} and precision is None:
            converted = float(number)
            if name in {"float4", "real"}:
                converted = unpack("!f", pack("!f", converted))[0]
                # Avoid claiming equivalence through a decimal-to-float4 double rounding.
                if not binary and Decimal.from_float(converted) != number:
                    return None
            actual = Decimal.from_float(converted)
            if (not actual.is_finite() or (not actual and number)
                    or (exact_input and actual != number)):
                return None
            number, binary = actual, True
            display_scale = 0
        else:
            return None
    expected_value = Decimal.from_float(expected) if type(expected) is float else Decimal(expected)
    if number != expected_value or (binary and number == 0 and
                                    number.is_signed() != expected_value.is_signed()):
        return None
    return number, display_scale


def fits_numeric(number, precision, scale):
    if not 1 <= precision <= 1000 or not -1000 <= scale <= 1000:
        return False
    if not number:
        return True
    _, digits, exponent = number.as_tuple()
    trailing = len(digits) - len("".join(map(str, digits)).rstrip("0"))
    return exponent + trailing >= -scale and number.adjusted() < precision - scale


def preserves_value(value, destination, kind, expected):
    name, precision, scale = type_parts(destination)
    if value is None:
        return expected is None and any(name in family for family in TYPE_FAMILIES + (
            {"date", "uuid", "bytea", "interval"},))
    if kind in {"date", "datetime", "time", "UUID", "bytes", "timedelta"}:
        allowed = {"date": {"date"}, "datetime": {"timestamptz", "timestamp with time zone",
                   "timestamp", "timestamp without time zone"}, "time": {"time", "time without time zone",
                   "timetz", "time with time zone"}, "UUID": {"uuid"}, "bytes": {"bytea"},
                   "timedelta": {"interval"}}
        if name not in allowed[kind]:
            return False
        if kind in {"datetime", "time"}:
            # Python truncates a seventh fractional-second digit. PG rounds it.
            if not re.fullmatch(
                (r"\d{4}-\d\d-\d\d[ T]" if kind == "datetime" else "")
                + r"\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d(?::\d\d)?)?", value
            ):
                return False
            parsed = (datetime if kind == "datetime" else time).fromisoformat(value)
            aware = name in {"timestamptz", "timetz", "timestamp with time zone", "time with time zone"}
            if (parsed.utcoffset() is not None) != aware:
                return False
            return precision is None or int(precision) <= 6 and parsed.microsecond % 10**(6-int(precision)) == 0
        return precision is None
    if type(expected) is str and kind is None:
        if not isinstance(value, str):
            return False
        if name in {"text", "varchar", "character varying"}:
            return precision is None or len(value) <= int(precision)
        if name in {"char", "character", "bpchar"}:
            return precision is not None and len(value) == int(precision) and not value.endswith(" ")
        return False
    if type(expected) is bool:
        return name in {"bool", "boolean"} and type(value) is bool and precision is None
    return False
