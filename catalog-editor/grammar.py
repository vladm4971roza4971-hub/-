# -*- coding: utf-8 -*-
"""Проверка русского текста через бесплатный API LanguageTool.

Тексты объединяются в пачки и отправляются на
https://api.languagetool.org/v2/check (нужен интернет; сервис бесплатный
для личного использования, ключ не требуется).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

LT_URL = "https://api.languagetool.org/v2/check"
CHUNK_CHARS = 8000       # максимум символов на один запрос
REQUEST_PAUSE = 2.0       # пауза между запросами, сек
TIMEOUT = 30             # таймаут одного запроса, сек


class GrammarError(RuntimeError):
    """Ошибка обращения к сервису проверки."""


def _post(text: str) -> list[dict]:
    """Один запрос к LanguageTool. Возвращает «matches» из ответа."""
    data = urllib.parse.urlencode(
        {"language": "ru-RU", "text": text}
    ).encode("utf-8")
    last_err: Exception | None = None
    for _attempt in range(3):
        req = urllib.request.Request(
            LT_URL,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                "User-Agent": "KolbasyCatalogEditor/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            matches = payload.get("matches")
            return matches if isinstance(matches, list) else []
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 429:            # слишком часто — ждём и повторяем
                time.sleep(20)
                continue
            raise GrammarError(
                f"Сервер проверки ответил ошибкой {exc.code}."
            ) from exc
        except urllib.error.URLError as exc:
            raise GrammarError(
                "Нет доступа к api.languagetool.org — "
                "проверьте интернет-соединение."
            ) from exc
        except (ValueError, TypeError) as exc:
            raise GrammarError(
                "Сервер проверки вернул неожиданный ответ."
            ) from exc
    raise GrammarError(
        "Сервер проверки перегружен — попробуйте через минуту."
    ) from last_err


def _map_matches(matches: list[dict], indices: list[int],
                 parts: list[str], starts: list[int]) -> list[list[dict]]:
    """Переносит ошибки из общей страницы обратно в отдельные тексты.

    Возвращает список, выровненный по позиции в indices (не по глобальному
    номеру текста) — чанк обрабатывается изолированно.
    """
    out: list[list[dict]] = [[] for _ in indices]
    for m in matches:
        try:
            off = int(m.get("offset"))
            length = int(m.get("length"))
        except (TypeError, ValueError):
            continue
        if length <= 0:
            continue
        for j, _gi in enumerate(indices):
            seg_start = starts[j]
            seg_end = seg_start + len(parts[j])
            if seg_start <= off < seg_end:
                end = min(off + length, seg_end)
                reps: list[str] = []
                for r in (m.get("replacements") or []):
                    if isinstance(r, dict) and "value" in r:
                        reps.append(str(r["value"]))
                rule = m.get("rule") or {}
                out[j].append({
                    "offset": off - seg_start,
                    "length": end - off,
                    "message": str(m.get("message") or ""),
                    "replacements": reps,
                    "rule": str(rule.get("description") or ""),
                })
                break
    return out


def check_texts(texts: list[str], progress=None) -> list[list[dict]]:
    """Проверяет список текстов.

    Возвращает список ошибок для каждого текста; каждая ошибка —
    {"offset", "length", "message", "replacements", "rule"}.
    progress(done, total) вызывается по мере обработки.
    """
    total = len(texts)
    results: list[list[dict]] = [[] for _ in range(total)]
    order = [i for i, t in enumerate(texts) if t and t.strip()]
    done = 0
    idx_buf: list[int] = []
    parts: list[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal idx_buf, parts, buf_len, done
        if not idx_buf:
            return
        combined = "\n\n".join(parts)
        starts: list[int] = []
        pos = 0
        for p in parts:
            starts.append(pos)
            pos += len(p) + 2
        matches = _post(combined)
        mapped = _map_matches(matches, idx_buf, parts, starts)
        for gi, lst in zip(idx_buf, mapped):
            results[gi] = lst
        done += len(idx_buf)
        if progress:
            progress(done, len(order))
        idx_buf, parts, buf_len = [], [], 0

    for i in order:
        t = texts[i]
        if idx_buf and buf_len + len(t) + 2 > CHUNK_CHARS:
            flush()
            time.sleep(REQUEST_PAUSE)
        idx_buf.append(i)
        parts.append(t)
        buf_len += len(t) + 2
    flush()
    if progress:
        progress(len(order), len(order))
    return results


def apply_fixes(text: str, fixes: list[dict]) -> str:
    """Применяет исправления к тексту.

    fixes: [{"offset", "length", "value"}] — координаты относительно
    исходного text. Применяется слева направо с поправкой на сдвиг;
    пересекающиеся исправления пропускаются — приоритет у левого
    (раннего) исправления.
    """
    shift = 0
    last_end = -1                      # правый край применённых, original-коорд.
    for f in sorted(fixes, key=lambda x: int(x["offset"])):
        off = int(f["offset"])
        length = int(f["length"])
        if off < last_end:             # пересечение с уже применённым
            continue
        value = str(f.get("value", ""))
        pos = off + shift
        text = text[:pos] + value + text[pos + length:]
        shift += len(value) - length
        last_end = off + length
    return text
