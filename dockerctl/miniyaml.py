"""Tiny stdlib YAML-subset parser for compose files (task 07).

Only used where `docker compose config` is unavailable: the local model path
(an Api without an executor, i.e. unit tests) and the contract fake engine.
In production the daemon validates the model resolved by
`docker compose config --format json` instead.

Supported: block mappings and sequences (including "- key: value" items),
flow sequences/mappings ([a, b], {k: v}) with nesting, single/double-quoted
and plain scalars, booleans true/false, null/~, ints, floats, comments.

Fail-closed (MiniYamlError) on everything else: anchors (&), aliases (*),
tags (!), block scalars (| >), directives (%), multiple documents (---),
tabs in indentation, duplicate keys, and inconsistent indentation.
"""

import json
import re

_INT_RE = re.compile(r"^[-+]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$")


class MiniYamlError(ValueError):
    pass


def _strip_comment(line):
    """Remove a trailing comment ('#' at line start or after whitespace),
    honouring quotes."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _lines(text):
    out = []
    for lineno, raw in enumerate(str(text).splitlines(), 1):
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        stripped = line.lstrip(" ")
        if stripped.startswith("\t") or "\t" in line[: len(line) - len(stripped)]:
            raise MiniYamlError("line %d: tab indentation is not supported" % lineno)
        if stripped.startswith(("---", "...")) or stripped.startswith("%"):
            raise MiniYamlError("line %d: documents/directives are not supported" % lineno)
        out.append([len(line) - len(stripped), stripped, lineno])
    return out


def _split_key(content):
    """('key', 'rest') when content is 'key: rest' / 'key:'; else None."""
    quote = None
    depth = 0
    for i, ch in enumerate(content):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0 and (i + 1 == len(content) or content[i + 1] == " "):
            key = content[:i].strip()
            if not key:
                return None
            return (_scalar_key(key), content[i + 1:].strip())
    return None


def _scalar_key(key):
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        return _parse_scalar(key)
    if key[0] in "[{&*!|>":
        raise MiniYamlError("unsupported key %r" % key)
    return key


def _parse_scalar(text):
    text = text.strip()
    if not text:
        return None
    if text[0] in "&*!|>%@`":
        raise MiniYamlError("unsupported YAML construct %r (anchor/alias/tag/block scalar)" % text)
    if text[0] == '"':
        if len(text) < 2 or text[-1] != '"':
            raise MiniYamlError("unterminated string %r" % text)
        try:
            return json.loads(text)
        except ValueError:
            raise MiniYamlError("bad double-quoted string %r" % text)
    if text[0] == "'":
        if len(text) < 2 or text[-1] != "'":
            raise MiniYamlError("unterminated string %r" % text)
        return text[1:-1].replace("''", "'")
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if text in ("null", "Null", "NULL", "~"):
        return None
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _parse_value(text):
    text = text.strip()
    if text.startswith(("[", "{")):
        value, rest = _parse_flow(text, 0)
        if text[rest:].strip():
            raise MiniYamlError("trailing content after flow collection: %r" % text)
        return value
    return _parse_scalar(text)


def _parse_flow(text, i):
    """Parse a flow collection starting at text[i] in '[{'; returns (value, end)."""
    opener = text[i]
    closer = "]" if opener == "[" else "}"
    items = [] if opener == "[" else {}
    i += 1
    while True:
        while i < len(text) and text[i] == " ":
            i += 1
        if i >= len(text):
            raise MiniYamlError("unterminated flow collection %r" % text)
        if text[i] == closer:
            return items, i + 1
        if text[i] in "[{":
            element, i = _parse_flow(text, i)
            token = None
        else:
            start = i
            quote = None
            while i < len(text):
                ch = text[i]
                if quote:
                    if ch == quote:
                        quote = None
                elif ch in ("'", '"'):
                    quote = ch
                elif ch in ",]}":
                    break
                i += 1
            token = text[start:i].strip()
            element = None
        if opener == "[":
            items.append(element if token is None else _parse_scalar(token))
        else:
            if token is None:
                raise MiniYamlError("flow mapping key must be a scalar: %r" % text)
            pair = _split_key(token) if ":" in token else None
            if pair is None:
                raise MiniYamlError("flow mapping entry needs 'key: value': %r" % token)
            key, rest = pair
            if key in items:
                raise MiniYamlError("duplicate key %r" % key)
            items[key] = _parse_value(rest) if rest else None
        while i < len(text) and text[i] == " ":
            i += 1
        if i < len(text) and text[i] == ",":
            i += 1
            continue
        if i < len(text) and text[i] == closer:
            return items, i + 1
        raise MiniYamlError("malformed flow collection %r" % text)


def _parse_block(lines, i, indent):
    content = lines[i][1]
    if content == "-" or content.startswith("- "):
        return _parse_seq(lines, i, indent)
    return _parse_map(lines, i, indent)


def _parse_child(lines, i, parent_indent):
    """Value for a 'key:' with an empty rest: a nested block, a same-indent
    sequence (YAML allows 'key:\\n- a'), or null."""
    if i < len(lines):
        ind, content, _ = lines[i]
        if ind > parent_indent:
            return _parse_block(lines, i, ind)
        if ind == parent_indent and (content == "-" or content.startswith("- ")):
            return _parse_seq(lines, i, ind)
    return None, i


def _parse_map(lines, i, indent):
    result = {}
    while i < len(lines):
        ind, content, lineno = lines[i]
        if ind < indent:
            break
        if ind > indent:
            raise MiniYamlError("line %d: unexpected indentation" % lineno)
        if content == "-" or content.startswith("- "):
            break
        pair = _split_key(content)
        if pair is None:
            raise MiniYamlError("line %d: expected 'key: value'" % lineno)
        key, rest = pair
        if key in result:
            raise MiniYamlError("line %d: duplicate key %r" % (lineno, key))
        i += 1
        if rest:
            result[key] = _parse_value(rest)
        else:
            result[key], i = _parse_child(lines, i, indent)
    return result, i


def _parse_seq(lines, i, indent):
    result = []
    while i < len(lines):
        ind, content, lineno = lines[i]
        if ind != indent or not (content == "-" or content.startswith("- ")):
            if ind > indent:
                raise MiniYamlError("line %d: unexpected indentation" % lineno)
            break
        item = content[1:].strip()
        if not item:
            i += 1
            value, i = _parse_child(lines, i, indent)
            result.append(value)
            continue
        offset = indent + (len(content) - len(content[1:].lstrip()))
        if not item.startswith(("[", "{", '"', "'")) and _split_key(item) is not None:
            # "- key: value" starts an inline mapping at the item column
            lines[i] = [offset, item, lineno]
            value, i = _parse_map(lines, i, offset)
            result.append(value)
            continue
        result.append(_parse_value(item))
        i += 1
    return result, i


def parse(text):
    """Parse a YAML-subset document into dict/list/scalars (fail-closed)."""
    lines = _lines(text)
    if not lines:
        return None
    value, i = _parse_block(lines, 0, lines[0][0])
    if i != len(lines):
        raise MiniYamlError("line %d: unexpected content" % lines[i][2])
    return value
