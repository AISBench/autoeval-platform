"""Locate sensitive byte ranges without loading large tool outputs into memory."""

import heapq
import json
import re

from autoeval_runtime.debug_files import AUTH, BLOCK_FIELD, LIMIT, SENSITIVE_FIELD

STRING = re.compile(rb'"(?:[^"\\]++|\\.)*+"', re.DOTALL)
COLON = re.compile(rb"\s*:\s*")
NESTED = re.compile(rb'["{}\[\]]')
SCALAR = re.compile(rb"[^,\s}\]]+")
YAML = re.compile(BLOCK_FIELD.pattern.encode(), re.MULTILINE)
ASSIGNMENT = re.compile(
    AUTH.pattern.encode()
    .replace(rb'\\.|[^"\\]', rb'\\.|[^"\\]++')
    .replace(rb"\\.|[^'\\]", rb"\\.|[^'\\]++")
)
AUTH_TOKEN = re.compile(rb"\b(?:Bearer|Basic)\s+([-A-Za-z0-9._~+/=]+)", re.IGNORECASE)
INDENT = re.compile(rb"[ \t]*")
MASK = b"[REDACTED]"


def value_end(data, pos):
    if pos >= len(data):
        return pos
    if data[pos] == ord('"'):
        token = STRING.match(data, pos)
        return token.end() if token else len(data)
    if data[pos] not in b"{[":
        token = SCALAR.match(data, pos)
        return token.end() if token else len(data)
    depth = 1
    pos += 1
    while token := NESTED.search(data, pos):
        pos = token.end()
        if token[0] == b'"':
            string = STRING.match(data, token.start())
            if string is None:
                break
            pos = string.end()
        elif token[0] in (b"{", b"["):
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return pos
    return len(data)


def json_fields(data):
    pos = 0
    while token := STRING.search(data, pos):
        pos = token.end()
        separator = COLON.match(data, pos)
        if not separator:
            continue
        if pos - token.start() <= LIMIT:
            try:
                key = json.loads(token[0])
            except (UnicodeError, ValueError):
                continue
            if not SENSITIVE_FIELD.search(key):
                continue
        start = separator.end()
        pos = value_end(data, start)
        yield start, pos, b'"[REDACTED]"'


def yaml_fields(data):
    for field in YAML.finditer(data):
        if field.end(2) - field.start(2) <= LIMIT and not SENSITIVE_FIELD.search(
            field[2].decode("utf8", errors="replace")
        ):
            continue
        end = field.end()
        while end < len(data) and data[end] == 10:
            line = end + 1
            next_line = data.find(b"\n", line)
            next_line = len(data) if next_line < 0 else next_line
            first = INDENT.match(data, line).end()
            if (
                first < next_line
                and data[first] != 13
                and first - line <= field.end(1) - field.start(1)
            ):
                break
            end = next_line
        yield field.end(2), end, b': "[REDACTED]"'


def assignments(data):
    for match in ASSIGNMENT.finditer(data):
        start, end = match.end(1), match.end()
        if end - start == len(MASK) + 2 and data[start:end] == b'"[REDACTED]"':
            continue
        yield start, end, MASK


def literal_ranges(data, literal):
    start = data.find(literal)
    while start >= 0:
        end = start + len(literal)
        yield start, end, MASK
        start = data.find(literal, end)


def write_redacted(data, output, literals):
    def copy(start, end):
        while start < end:
            stop = min(start + 256 * 1024, end)
            output.write(data[start:stop])
            start = stop

    tokens = ((m.start(1), m.end(1), MASK) for m in AUTH_TOKEN.finditer(data))
    ranges = heapq.merge(
        json_fields(data),
        yaml_fields(data),
        assignments(data),
        tokens,
        *(literal_ranges(data, value) for value in literals),
        key=lambda span: span[0],
    )
    cursor = 0
    for start, end, mask in ranges:
        if start >= cursor:
            copy(cursor, start)
            output.write(mask)
        cursor = max(cursor, end)
    copy(cursor, len(data))
