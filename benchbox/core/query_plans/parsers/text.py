from __future__ import annotations

_OPENING = "([{"
_CLOSING = ")]}"


def split_top_level(text: str, separator: str = ",", quotes: str = "'\"`") -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    current: list[str] = []
    for index, char in enumerate(text):
        if quote:
            if char == quote and text[index - 1] != "\\":
                quote = ""
        elif char in quotes:
            quote = char
        elif char in _OPENING:
            depth += 1
        elif char in _CLOSING:
            depth -= 1
        elif char == separator and depth <= 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    parts.append("".join(current).strip())
    return [part for part in parts if part]


def bracketed(text: str) -> str:
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1]
    return text


def sort_key(text: str) -> dict[str, str]:
    expr, direction, suffix = text.strip(), "ASC", ""
    words = expr.split(" ")
    for index in range(len(words) - 1, 0, -1):
        if words[index] in ("ASC", "DESC"):
            expr, direction, suffix = " ".join(words[:index]), words[index], " ".join(words[index + 1 :])
            break
    return {"expr": f"{expr} {suffix}".strip(), "direction": direction}
