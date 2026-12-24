"""
Filter queries (``fq``): the Lucene subset this API accepts.

Every ``fq`` string reaches Elasticsearch as a ``query_string`` filter. That
syntax includes constructs whose cost has no useful bound — regular
expressions (``title:/.*a.*b.*/``), leading and infix wildcards
(``title:*ion``), fuzzy and proximity matching (``~``), and field wildcards
(``*:x``, ``tit*:x``) that fan one clause out over every field. Any signed-in
caller, guests included, could send hundreds of them, unbounded in length, to a
single-node cluster that also serves recipes and FoodScholar.

What is accepted is what the UI, FoodChat, FoodScholar and this API's own
visibility filters actually send:

- ``field:value``, ``field:"a phrase"``, ``field:(a OR b)``,
  ``field:[a TO b]`` / ``{a TO b}``, bare values and phrases
- ``AND`` / ``OR`` / ``NOT`` / ``&&`` / ``||`` / ``!``, ``+`` and ``-``
  prefixes, parentheses
- ``field:*`` (field exists) and ``*:*`` (everything)
- a trailing wildcard after at least two literal characters (``ab*``)
- backslash escapes

and nothing else. A rejected filter is a 422 naming the reason, never a slow
query. The limits below bound the size of what is accepted.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Per request (the caller's filters plus the visibility filters this API adds).
MAX_FILTER_QUERIES = 32
# Per filter string.
MAX_FILTER_QUERY_LENGTH = 4096
# Values, phrases and ranges in one filter string.
MAX_CLAUSES_PER_FILTER = 256
# ... and across every filter of a request.
MAX_CLAUSES_PER_REQUEST = 1024
MAX_NESTING_DEPTH = 8
# Literal characters required before a trailing wildcard.
MIN_PREFIX_LENGTH = 2

_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_OPERATORS = {"AND", "OR", "NOT", "&&", "||"}
# Characters that end a bare term (unless escaped).
_TERM_BREAKS = set(' \t\r\n()"[]{}')


class FilterQueryError(ValueError):
    """A filter query outside the accepted subset. The message says why."""


def _unescaped_positions(text: str, chars: str) -> List[int]:
    """Indexes of ``chars`` in ``text`` that are not escaped by a backslash."""
    found = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch in chars:
            found.append(i)
        i += 1
    return found


def _check_value(value: str, context: str) -> None:
    if value == "*":
        return  # field exists / match everything
    if _unescaped_positions(value, "?"):
        raise FilterQueryError(
            f"single-character wildcards ('?') are not allowed: {context!r}"
        )
    stars = _unescaped_positions(value, "*")
    if not stars:
        return
    if stars[0] == 0:
        raise FilterQueryError(f"leading wildcards are not allowed: {context!r}")
    if len(stars) > 1 or stars[0] != len(value) - 1:
        raise FilterQueryError(
            f"a wildcard is only allowed at the end of a value: {context!r}"
        )
    literal = value[:-1].replace("\\", "")
    if len(literal) < MIN_PREFIX_LENGTH:
        raise FilterQueryError(
            f"a prefix search needs at least {MIN_PREFIX_LENGTH} characters "
            f"before the wildcard: {context!r}"
        )


def _check_term(term: str) -> bool:
    """
    Validate one bare token. Returns True when it counts as a clause (a value),
    False when it is an operator or a ``field:`` that introduces a group.
    """
    if term in _OPERATORS:
        return False

    colon = _unescaped_positions(term, ":")
    if not colon:
        _check_value(term, term)
        return True

    field, value = term[: colon[0]], term[colon[0] + 1 :]
    if field == "*":
        if value != "*":
            raise FilterQueryError(
                f"a wildcard field is only allowed as '*:*': {term!r}"
            )
        return True
    if not _FIELD_RE.match(field):
        raise FilterQueryError(f"invalid field name {field!r} in {term!r}")
    if value == "":
        return False  # field:( ... ), field:"...", field:[... TO ...]
    _check_value(value, term)
    return True


def _read_range(text: str, start: int) -> int:
    """Validate ``[a TO b]`` / ``{a TO b}`` starting at ``start``; return end index."""
    closers = "]}"
    i = start + 1
    while i < len(text) and text[i] not in closers:
        if text[i] == "\\":
            i += 1
        elif text[i] in "[{":
            raise FilterQueryError("nested ranges are not allowed")
        i += 1
    if i >= len(text):
        raise FilterQueryError("unterminated range")
    parts = text[start + 1 : i].split()
    if len(parts) != 3 or parts[1] != "TO":
        raise FilterQueryError(
            f"a range must read [low TO high]: {text[start : i + 1]!r}"
        )
    for bound in (parts[0], parts[2]):
        if bound == "*":
            continue
        if _unescaped_positions(bound, "*?/~^\"()"):
            raise FilterQueryError(
                f"range bounds must be plain values: {text[start : i + 1]!r}"
            )
    return i


def validate_filter_query(text: str) -> int:
    """
    Raise FilterQueryError unless ``text`` is in the accepted subset.

    Returns the number of clauses (values, phrases, ranges) it contains.
    """
    if not isinstance(text, str):
        raise FilterQueryError("a filter query must be a string")
    if not text.strip():
        raise FilterQueryError("a filter query must not be empty")
    if len(text) > MAX_FILTER_QUERY_LENGTH:
        raise FilterQueryError(
            f"a filter query must be at most {MAX_FILTER_QUERY_LENGTH} characters"
        )

    clauses = 0
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "(":
            depth += 1
            if depth > MAX_NESTING_DEPTH:
                raise FilterQueryError(
                    f"parentheses nest deeper than {MAX_NESTING_DEPTH} levels"
                )
            i += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise FilterQueryError("unbalanced parentheses")
            i += 1
        elif ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise FilterQueryError("unterminated quoted phrase")
            clauses += 1
            i = j + 1
        elif ch in "[{":
            i = _read_range(text, i) + 1
            clauses += 1
        elif ch in "]}":
            raise FilterQueryError("range closed without being opened")
        elif ch in "+-!":
            i += 1  # prefix operators
        elif ch == "/":
            raise FilterQueryError("regular expressions are not allowed")
        elif ch == "~":
            raise FilterQueryError("fuzzy and proximity searches ('~') are not allowed")
        elif ch == "^":
            raise FilterQueryError("boosts ('^') are not allowed")
        else:
            j = i
            while j < n and text[j] not in _TERM_BREAKS:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "/":
                    raise FilterQueryError("regular expressions are not allowed")
                if text[j] == "~":
                    raise FilterQueryError(
                        "fuzzy and proximity searches ('~') are not allowed"
                    )
                if text[j] == "^":
                    raise FilterQueryError("boosts ('^') are not allowed")
                j += 1
            term = text[i:j]
            if _check_term(term):
                clauses += 1
            i = j

        if clauses > MAX_CLAUSES_PER_FILTER:
            raise FilterQueryError(
                f"a filter query may contain at most {MAX_CLAUSES_PER_FILTER} values"
            )

    if depth != 0:
        raise FilterQueryError("unbalanced parentheses")
    return clauses


def validate_filter_queries(values: Optional[List[str]]) -> Optional[List[str]]:
    """Validate a request's whole ``fq`` list (pydantic field validator body)."""
    if values is None:
        return None
    if len(values) > MAX_FILTER_QUERIES:
        raise ValueError(f"at most {MAX_FILTER_QUERIES} filter queries are allowed")
    total = 0
    for value in values:
        try:
            total += validate_filter_query(value)
        except FilterQueryError as exc:
            raise ValueError(f"invalid filter query: {exc}") from None
    if total > MAX_CLAUSES_PER_REQUEST:
        raise ValueError(
            f"filter queries may contain at most {MAX_CLAUSES_PER_REQUEST} values in total"
        )
    return values


def filter_clause(fq: str) -> Dict[str, Any]:
    """The Elasticsearch filter for one validated ``fq`` string."""
    return {
        "query_string": {
            "query": fq,
            # Already refused above; kept here so a filter that reaches
            # Elasticsearch by another path still cannot use one.
            "allow_leading_wildcard": False,
        }
    }
