"""Compare numeric facts and model IDs across English/Chinese translations.

This is a conservative omission check, not a replacement for semantic review.
Numbers are complete tokens with multiplicity; percentages and models retain
their identity. Ambiguous English number words are required only with units.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation

from .terminology import model_spans, normalize_model_names

_DIGITS = dict(zip("零〇○一二两兩三四五六七八九", (0, 0, 0, 1, 2, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "萬": 10000,
          "亿": 100000000, "億": 100000000, "兆": 1000000000000}
_CN_INTEGER = r"[零〇○一二两兩三四五六七八九十百千万萬亿億兆]+"
_ARABIC = r"(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:\.\d+)?"
_NUMERIC = re.compile(
    rf"(?<![A-Za-z0-9])(?P<presign>[+−\-负負正]?)(?P<percent>百分之)?(?P<sign>[+−\-负負正]?)"
    rf"(?P<value>{_ARABIC}(?:[万萬亿億兆])?|{_CN_INTEGER}(?:[点點]\d+|[点點][零〇○一二三四五六七八九]+)?)"
    rf"\s*(?P<suffix>%|percent\b)?", re.I,
)
_ENGLISH = {word: value for value, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_ENGLISH.update(dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10))))
_ENGLISH.update(hundred=100, thousand=1000, million=1000000, billion=1000000000)
_EN_NUMBER = re.compile(r"\b(?:" + "|".join(_ENGLISH) + r")(?:[ -]+(?:and[ -]+)?(?:" + "|".join(_ENGLISH) + r"))*\b", re.I)
_QUANTITY_UNIT = re.compile(
    r"\s*(?:[A-Za-z]+[ -]?\d+\s+)?(?:GPUs?|CPUs?|chips?|cores?|cards?|processors?|"
    r"accelerators?|hours?|minutes?|seconds?|days?|years?|percent|dollars?)\b", re.I,
)


def _cn_integer(text: str) -> int:
    if all(char in _DIGITS for char in text):
        return int("".join(str(_DIGITS[char]) for char in text))
    # Split at the largest unit first: 一亿零三万 = 1e8 + 3e4.
    for unit in ("兆", "亿", "億", "万", "萬"):
        if unit in text:
            left, right = text.split(unit, 1)
            return _cn_integer(left or "一") * _UNITS[unit] + (_cn_integer(right) if right else 0)
    total, digit = 0, 0
    for char in text:
        if char in _DIGITS:
            digit = _DIGITS[char]
        else:
            total += (digit or 1) * _UNITS[char]
            digit = 0
    return total + digit


def _value(text: str) -> Decimal:
    if text[0].isdigit():
        multiplier = _UNITS.get(text[-1], 1)
        return Decimal((text[:-1] if multiplier != 1 else text).replace(",", "")) * multiplier
    parts = re.split("[点點]", text)
    whole = str(_cn_integer(parts[0]))
    fraction = "".join(str(_DIGITS[c]) if c in _DIGITS else c for c in parts[1]) if len(parts) > 1 else ""
    return Decimal(whole + ("." + fraction if fraction else ""))


def _en_value(text: str) -> int:
    total = current = 0
    for word in re.split(r"[ -]+", text.lower()):
        if word == "and":
            continue
        value = _ENGLISH[word]
        if value == 100:
            current = (current or 1) * value
        elif value >= 1000:
            total += (current or 1) * value
            current = 0
        else:
            current += value
    return total + current


def facts(text: str, *, source: bool = False) -> Counter[str]:
    text = normalize_model_names(unicodedata.normalize("NFKC", text))
    result: Counter[str] = Counter()
    models = model_spans(text)
    for match in models:
        result["型号 " + match[0].upper()] += 1
    # Blank model spans so their digits cannot count as quantities.
    numeric_text = list(text)
    for match in models:
        numeric_text[match.start():match.end()] = " " * len(match[0])
    numeric_text = "".join(numeric_text)
    for match in _NUMERIC.finditer(numeric_text):
        if (source and match["value"] in _DIGITS and not match["percent"]
                and not re.match(r"\s*(?:个|個|块|塊|台|年|月|天|小时|小時|分钟|分鐘|秒|次|倍|颗|顆|核|%|GPU|CPU)", numeric_text[match.end():], re.I)):
            # 一切、一般、一起、两者 are not explicit numeric claims.
            continue
        try:
            value = _value(match["value"])
        except (ValueError, InvalidOperation):
            continue
        if (match["sign"] or match["presign"]) in ("-", "−", "负", "負"):
            value = -value
        key = format(value, "f").rstrip("0").rstrip(".") if "." in format(value, "f") else str(value)
        if match["percent"] or match["suffix"]:
            key += "%"
        result[key] += 1
    for match in _EN_NUMBER.finditer(text):
        after = text[match.end():]
        if source and not _QUANTITY_UNIT.match(after):
            continue
        key = str(_en_value(match[0]))
        if re.match(r"\s*percent\b", after, re.I):
            key += "%"
        result[key] += 1
    return result


def missing_facts(original: str, translation: str) -> list[str]:
    return list((facts(original, source=True) - facts(translation)).elements())
