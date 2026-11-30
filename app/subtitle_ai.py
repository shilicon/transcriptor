from __future__ import annotations

import json
import re
import sys
import time
from typing import Any

import httpx

from .config import DEFAULT_DEEPSEEK_BASE_URL, DEFAULT_DEEPSEEK_MODEL
from .subtitles import export_subtitle_lines, split_subtitle_units


class SubtitleAIError(RuntimeError):
    pass


WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’_-]*")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
MIN_WORDS = 3
MAX_GAP_SECONDS = 2.0
SMART_UNIT_CHARS = 32


def _word_count(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def _first_row(text: str) -> str:
    return (text or "").split("\n", 1)[0].strip()


def _merge_texts(texts: list[str]) -> str:
    rows = [text.split("\n") for text in texts]
    height = max((len(row) for row in rows), default=0)
    merged: list[str] = []
    for index in range(height):
        parts = [
            row[index].strip()
            for row in rows
            if index < len(row) and row[index].strip()
        ]
        if parts:
            merged.append(" ".join(parts))
    return "\n".join(merged)


def _is_english_subtitle(lines: list[tuple[float, float, str, str]]) -> bool:
    text = "\n".join(_first_row(line[2]) for line in lines)
    words = _word_count(text)
    cjk = len(CJK_RE.findall(text))
    return words >= 3 and cjk <= max(2, words // 4)


def _gap(previous: tuple[float, float, str, str], current: tuple[float, float, str, str]) -> float:
    return max(0.0, float(current[0]) - float(previous[1]))


def _group_text(
    lines: list[tuple[float, float, str, str]],
    group: list[int],
) -> str:
    return _first_row(_merge_texts([lines[index][2] for index in group]))


def _fits_text(text: str, max_words: int, max_chars: int) -> bool:
    return len(text) <= max_chars and _word_count(text) <= max_words


def _fits_group(
    group: list[int],
    lines: list[tuple[float, float, str, str]],
    max_words: int,
    max_chars: int,
) -> bool:
    return _fits_text(_group_text(lines, group), max_words, max_chars)


def _absorb_short_groups(
    groups: list[list[int]],
    lines: list[tuple[float, float, str, str]],
    max_words: int,
    max_chars: int,
) -> list[list[int]]:
    changed = True
    while changed:
        changed = False
        if len(groups) <= 1:
            break
        for index, group in enumerate(groups):
            if _word_count(_group_text(lines, group)) >= MIN_WORDS:
                continue
            previous_ends_clause = (
                index > 0
                and _group_text(lines, groups[index - 1]).rstrip().endswith(
                    (",", "，", ";", "；", ":")
                )
            )
            current_ends_clause = _group_text(
                lines,
                group,
            ).rstrip().endswith((",", "，", ";", "；", ":"))
            neighbours = [
                neighbour
                for neighbour in (
                    (index - 1, index + 1)
                    if not previous_ends_clause
                    else (index + 1, index - 1)
                )
                if (
                    0 <= neighbour < len(groups)
                    and not (
                        (neighbour < index and previous_ends_clause)
                        or (neighbour > index and current_ends_clause)
                    )
                )
            ]
            for neighbour in neighbours:
                if neighbour < 0 or neighbour >= len(groups):
                    continue
                if neighbour < index:
                    left, right = groups[neighbour], group
                else:
                    left, right = group, groups[neighbour]
                if _gap(lines[left[-1]], lines[right[0]]) > MAX_GAP_SECONDS:
                    continue
                merged = left + right
                if not _fits_group(merged, lines, max_words, max_chars):
                    continue
                groups[neighbour] = merged if neighbour < index else left + right
                groups.pop(index)
                changed = True
                break
            if changed:
                break

            # Neither neighbour can be merged whole.  Rebalance one base cue
            # from a neighbour so the short cue does not start/end the line
            # with only one or two words.
            if index > 0 and not previous_ends_clause:
                previous = groups[index - 1]
                if len(previous) > 1:
                    candidate = [previous[-1]] + group
                    if (
                        _gap(lines[previous[-2]], lines[previous[-1]])
                        <= MAX_GAP_SECONDS
                        and _fits_group(
                            candidate,
                            lines,
                            max_words,
                            max_chars,
                        )
                    ):
                        previous.pop()
                        groups[index] = candidate
                        changed = True
                        break
            if index + 1 < len(groups) and not current_ends_clause:
                following = groups[index + 1]
                if len(following) > 1:
                    candidate = group + [following[0]]
                    if (
                        _gap(lines[group[-1]], lines[following[0]])
                        <= MAX_GAP_SECONDS
                        and _fits_group(
                            candidate,
                            lines,
                            max_words,
                            max_chars,
                        )
                    ):
                        following.pop(0)
                        groups[index] = candidate
                        changed = True
                        break
    return groups


def _fallback_groups(
    lines: list[tuple[float, float, str, str]],
    max_words: int,
    max_chars: int,
) -> list[list[int]]:
    groups: list[list[int]] = []
    current: list[int] = []
    current_text = ""
    for index, line in enumerate(lines):
        text = _first_row(line[2])
        candidate = f"{current_text} {text}".strip()
        too_far = bool(current) and _gap(lines[current[-1]], line) > MAX_GAP_SECONDS
        if current and (
            too_far or not _fits_text(candidate, max_words, max_chars)
        ):
            groups.append(current)
            current = [index]
            current_text = text
        else:
            current.append(index)
            current_text = candidate
    if current:
        groups.append(current)
    return _repair_groups(groups, lines, max_words, max_chars)


def _repair_groups(
    groups: list[list[int]],
    lines: list[tuple[float, float, str, str]],
    max_words: int,
    max_chars: int,
) -> list[list[int]]:
    repaired: list[list[int]] = []
    for group in groups:
        if not group:
            continue
        # Split across long pauses, character limits and word limits.
        current: list[int] = []
        for index in group:
            if not current:
                current = [index]
                continue
            candidate = current + [index]
            if (
                _gap(lines[current[-1]], lines[index]) > MAX_GAP_SECONDS
                or not _fits_group(
                    candidate,
                    lines,
                    max_words,
                    max_chars,
                )
            ):
                repaired.append(current)
                current = [index]
            else:
                current = candidate
        if current:
            repaired.append(current)

    return _absorb_short_groups(
        repaired,
        lines,
        max_words,
        max_chars,
    )


def _extract_json(text: str) -> Any:
    text = (text or "").lstrip("\ufeff").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            pass
    raise SubtitleAIError("AI 字幕分行返回的不是有效 JSON。")


def _request_breaks(
    lines: list[tuple[float, float, str, str]],
    max_words: int,
    max_chars: int,
    api_key: str,
    base_url: str,
    model: str,
    timeout: float,
) -> list[int]:
    units = []
    previous_end = None
    for index, (start, end, text, _speaker_id) in enumerate(lines):
        unit = {
            "i": index,
            "text": _first_row(text),
            "words": _word_count(_first_row(text)),
            "chars": len(_first_row(text)),
        }
        if previous_end is not None:
            unit["gap"] = round(max(0.0, float(start) - previous_end), 2)
        units.append(unit)
        previous_end = float(end)

    system = (
        "You are an expert subtitle editor. Group consecutive subtitle "
        "fragments into readable SRT/VTT lines. Each output line must contain "
        f"at most {max_words} English words and at most {max_chars} "
        "characters including spaces. Do not mechanically cut every "
        f"{max_words} words or {max_chars} characters: use punctuation, "
        "clauses and meaning. Prefer ending at a sentence boundary, and put "
        "the clause after a comma at the start of the next line when that "
        "creates a cleaner break. Avoid 1–3 word orphan lines and avoid "
        "starting the next line with only two words; if the following "
        "clause is too short, keep it with the preceding text. Do not "
        "merge across a gap of "
        "more than 2 seconds. Return ONLY a JSON object with the shape "
        "{\"breaks\":[id,...]}; each id is the first fragment of a new "
        "subtitle line, ids are zero-based, and 0 is omitted."
    )
    payload: dict[str, Any] = {
        "model": model or DEFAULT_DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": "Subtitle fragments:\n\n"
                + json.dumps(units, ensure_ascii=False),
            },
        ],
        "temperature": 0.1,
        "max_tokens": 2500,
        "response_format": {"type": "json_object"},
    }
    if (api_key or "").strip():
        payload["thinking"] = {"type": "disabled"}

    headers = (
        {"Authorization": f"Bearer {api_key.strip()}"}
        if (api_key or "").strip()
        else {}
    )
    url = f"{(base_url or DEFAULT_DEEPSEEK_BASE_URL).strip().rstrip('/')}/chat/completions"
    data: dict[str, Any] | None = None
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with httpx.Client(timeout=timeout) as client:
                response = client.post(url, json=payload, headers=headers or None)
                if response.status_code in {400, 422} and "thinking" in payload:
                    payload.pop("thinking", None)
                    response = client.post(url, json=payload, headers=headers or None)
                if response.status_code in {400, 422} and "response_format" in payload:
                    payload.pop("response_format", None)
                    response = client.post(url, json=payload, headers=headers or None)
                if response.status_code >= 400:
                    raise SubtitleAIError(
                        f"AI 字幕分行请求失败（HTTP {response.status_code}）。"
                    )
                data = response.json()
                break
        except SubtitleAIError:
            raise
        except Exception as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(1)
                continue
            raise SubtitleAIError(f"无法连接 AI 字幕分行接口：{exc}") from exc
    if data is None:
        raise SubtitleAIError(f"无法连接 AI 字幕分行接口：{last_error}")

    choices = data.get("choices") or [{}]
    choice = choices[0] or {}
    message = choice.get("message") or {}
    content = message.get("content") or message.get("reasoning_content") or ""
    if not content:
        raise SubtitleAIError("AI 没有返回字幕分行计划。")
    parsed = _extract_json(content)
    if isinstance(parsed, dict):
        parsed = parsed.get("breaks") or []
    if not isinstance(parsed, list):
        raise SubtitleAIError("AI 字幕分行格式不正确。")
    breaks: list[int] = []
    for value in parsed:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            candidate = value
        elif isinstance(value, str) and value.strip().isdigit():
            candidate = int(value.strip())
        else:
            continue
        if 1 <= candidate < len(lines):
            breaks.append(candidate)
    return sorted(set(breaks))


def _groups_from_breaks(
    breaks: list[int],
    total: int,
) -> list[list[int]]:
    starts = [0] + sorted(breaks)
    ends = starts[1:] + [total]
    return [list(range(start, end)) for start, end in zip(starts, ends) if end > start]


def _to_lines(
    groups: list[list[int]],
    source: list[tuple[float, float, str, str]],
) -> list[tuple[float, float, str, str]]:
    result = []
    for group in groups:
        start = float(source[group[0]][0])
        end = float(source[group[-1]][1])
        text = _merge_texts([source[index][2] for index in group])
        result.append((start, end, text, source[group[0]][3]))
    return result


def smart_subtitle_lines(
    job: dict[str, Any],
    max_words: int = 10,
    max_chars: int = 70,
    api_key: str = "",
    base_url: str = DEFAULT_DEEPSEEK_BASE_URL,
    model: str = DEFAULT_DEEPSEEK_MODEL,
    timeout: float = 120.0,
) -> list[tuple[float, float, str, str]]:
    source = export_subtitle_lines(job)
    if not source or max_words < 1 or max_chars < 1:
        return source
    if not _is_english_subtitle(source):
        return source
    source = split_subtitle_units(source, max_chars=SMART_UNIT_CHARS)
    if len(source) <= 1:
        return source

    try:
        if not (api_key or "").strip():
            raise SubtitleAIError("未配置 AI API Key。")
        breaks = _request_breaks(
            source,
            max_words,
            max_chars,
            api_key,
            base_url,
            model,
            timeout,
        )
        groups = _groups_from_breaks(breaks, len(source))
        groups = _repair_groups(
            groups,
            source,
            max_words,
            max_chars,
        )
        if not groups:
            raise SubtitleAIError("AI 没有返回可用的字幕分组。")
    except SubtitleAIError as exc:
        print(f"[transcriptor] AI 字幕分行回退：{exc}", file=sys.stderr)
        groups = _fallback_groups(source, max_words, max_chars)
    return _to_lines(groups, source)
