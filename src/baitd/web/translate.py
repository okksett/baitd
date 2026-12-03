"""Spanish messages written in the code (and saved in the queue) shown in English.

The `msg.*` keys of es.json are the Spanish texts, with {0}, {1}… for the values inside them; en.json holds
the same keys in English. Translating the finished text also covers job errors saved before.
"""
from __future__ import annotations

import re
from typing import Callable

_HOLE = re.compile(r"\{(\d)\}")
_ARROW = " → "


def translator(es: dict[str, str], en: dict[str, str]) -> Callable[[str], str]:
    """A function from a Spanish message to English; text that matches no `msg.*` key comes back unchanged."""
    rules = []
    for key, spanish in es.items():
        if not key.startswith("msg."):
            continue
        parts = _HOLE.split(spanish)  # literal, hole number, literal, ...
        pattern = "".join("(.*?)" if i % 2 else re.escape(p) for i, p in enumerate(parts))
        rules.append((len("".join(parts[::2])), re.compile(pattern, re.DOTALL), parts[1::2], en[key]))
    rules.sort(key=lambda r: r[0], reverse=True)  # the most literal text wins over a looser pattern

    def translate(text: str) -> str:
        if _ARROW in text:
            return _ARROW.join(translate(half) for half in text.split(_ARROW, 1))
        for _, pattern, holes, english in rules:
            found = pattern.fullmatch(text)
            if found:
                values = {n: translate(v) if v != text else v for n, v in zip(holes, found.groups())}
                return _HOLE.sub(lambda m: values[m[1]], english)
        return text

    return translate
