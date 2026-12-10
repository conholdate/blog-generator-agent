"""
Per-rule activity counters for the deterministic topic rules (audit C1, step 2).

Each instrumented rule records how often it was called and how often it
actually changed its input (or, for predicates, rejected it). The counts are
collected per generate_topics call and written to RunMetrics.rule_activity,
so rules that never fire in real runs can be found and deleted, and rules
that fire constantly point at a prompt that needs fixing instead.

Collection uses a ContextVar, so concurrent runs in different threads (the
MCP server) don't mix their counts, and calls outside a collection scope
cost one lookup.
"""

from __future__ import annotations

import functools
import inspect
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterator, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

_current: ContextVar[Counter | None] = ContextVar("kra_rule_stats", default=None)


@contextmanager
def collect_rule_stats() -> Iterator[Counter]:
    counter: Counter = Counter()
    token = _current.set(counter)
    try:
        yield counter
    finally:
        _current.reset(token)


def summarize(counter: Counter) -> Dict[str, Dict[str, int]]:
    """{(rule, kind): n} -> {rule: {"calls": n, "changed"/"rejected": m}}."""
    out: Dict[str, Dict[str, int]] = {}
    for (rule, kind), n in sorted(counter.items()):
        out.setdefault(rule, {})[kind] = n
    return out


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [_norm(v) for v in value]
    return value


def _first_arg_getter(func: Callable[..., Any]) -> Callable[[tuple, dict], Any]:
    first = next(iter(inspect.signature(func).parameters))
    return lambda args, kwargs: args[0] if args else kwargs.get(first)


def tracks_changes(func: F) -> F:
    """Count calls, and calls whose result differs from the first argument
    (ignoring whitespace-only differences)."""
    name = func.__name__
    first_arg = _first_arg_getter(func)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = func(*args, **kwargs)
        counter = _current.get()
        if counter is not None:
            counter[(name, "calls")] += 1
            if _norm(result) != _norm(first_arg(args, kwargs)):
                counter[(name, "changed")] += 1
        return result

    return wrapper  # type: ignore[return-value]


def tracks_rejections(func: F) -> F:
    """Count calls, and calls where a predicate returned False."""
    name = func.__name__

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = func(*args, **kwargs)
        counter = _current.get()
        if counter is not None:
            counter[(name, "calls")] += 1
            if not result:
                counter[(name, "rejected")] += 1
        return result

    return wrapper  # type: ignore[return-value]
