"""Named values on grid headers.

A header is plain text, or names what varies: ``{"Steps": 500, "LoRA": "Chard"}``.
Named headers are stored twice in a ``.stimmagrid.json``: as ``row_labels`` /
``col_labels``, which viewers turn into toggles, and as text in ``row_headers`` /
``col_headers`` for anything that only reads those.
"""

from typing import Any, Optional, Sequence

Header = str | dict[str, Any]


def label_text(value: Any) -> str:
    if isinstance(value, bool):
        return "On" if value else "Off"
    return str(value).strip()


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def header_text(header: Any) -> str:
    """One line for a header. A bare number keeps its name: "Steps 500 · Chard"."""
    if not isinstance(header, dict):
        return str(header)
    parts = []
    for name, value in header.items():
        text = label_text(value)
        parts.append(f"{name} {text}" if _is_number(text) else text)
    return " · ".join(parts)


def same_header(a: Header, b: Header) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: label_text(v) for k, v in a.items()} == {k: label_text(v) for k, v in b.items()}
    return header_text(a) == header_text(b)


def split_headers(
    headers: Sequence[Header], side: str
) -> tuple[list[str], Optional[list[dict[str, str]]]]:
    """Headers as (texts, labels). Labels is None when they are all plain text."""
    named = [h for h in headers if isinstance(h, dict)]
    if not named:
        return [str(h) for h in headers], None
    if len(named) != len(headers):
        raise ValueError(
            f"{side}: some headers name their values and some are plain text. "
            "Name the values on every one, or on none."
        )
    names = [str(n) for n in named[0]]
    labels = []
    for header in named:
        values = {str(name): label_text(value) for name, value in header.items()}
        if not names or set(values) != set(names) or not all(values.values()):
            raise ValueError(
                f"{side}: every header needs a value for the same names ({', '.join(names)}). "
                f"Got {header}."
            )
        labels.append({name: values[name] for name in names})
    return [header_text(entry) for entry in labels], labels


def join_headers(texts: Any, labels: Any) -> list[Header]:
    """The headers as they were written, from the two stored lists."""
    texts = list(texts or [])
    if isinstance(labels, list) and len(labels) == len(texts) and all(isinstance(e, dict) for e in labels):
        return [dict(entry) for entry in labels]
    return texts


def nested_order(headers: Sequence[Header]) -> list[int]:
    """Indices that put equal outer values next to each other, in the order each
    value first appears. Plain-text headers keep their order."""
    if not all(isinstance(h, dict) and set(h) == set(headers[0]) for h in headers):
        return list(range(len(headers)))
    names = list(headers[0]) if headers else []
    values = [[label_text(h[name]) for name in names] for h in headers]
    seen = [list(dict.fromkeys(column)) for column in zip(*values)]
    return sorted(
        range(len(headers)),
        key=lambda i: [order.index(value) for order, value in zip(seen, values[i])],
    )
