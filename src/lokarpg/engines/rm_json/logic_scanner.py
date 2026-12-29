"""Pre-pass String-as-Logic scanner for MV scripts, notes, and active plugins."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from lokarpg.core.models import (
    EncryptedOrCorruptDataError,
    LogicLiteralHit,
    LogicScanReport,
    LogicSourceKind,
    ProjectProfile,
)
from lokarpg.engines.rm_json.inspector import (
    DATABASE_TABLES,
    _can_start_js_regex,
    _check_json_nesting_depth,
    _ensure_within_base,
    _find_js_line_end,
    _is_preceded_by_cond_kw,
    _is_reparse_or_symlink,
    _skip_js_regex,
    _skip_js_string,
    find_child_ci,
    iter_json_files_ci,
    read_mv_json,
)


def _safe_row_id(raw_id: Any, fallback_idx: int) -> int | str:
    """Return a hashable row/entity ID, falling back to `fallback_idx` for list/dict/bool/None."""
    if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
        return fallback_idx
    return raw_id


def dedup_entity_key(row_id: int | str, idx: int, seen: set[int | str]) -> str:
    """Produce a collision-free unique string key while recording emitted keys in `seen`."""
    base = str(row_id)
    key = base if base not in seen else f"{base}_i{idx}"
    if key in seen:
        suffix = 2
        while f"{key}_d{suffix}" in seen:
            suffix += 1
        key = f"{key}_d{suffix}"
    seen.add(key)
    return key


MAX_PLUGIN_JS_BYTES = 10 * 1024 * 1024
_MAX_JS_TEMPLATE_DEPTH = 32
_JP_SCRIPT_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]")
_JS_QUOTE_PREFIX_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "case",
        "throw",
        "typeof",
        "void",
        "delete",
        "in",
        "of",
        "instanceof",
        "new",
        "else",
        "yield",
        "await",
    }
)


def _is_js_quote_prefix_keyword(code: str, quote_pos: int) -> bool:
    """Return True when a single quote immediately follows a standalone JS keyword."""
    end = quote_pos
    start = end - 1
    while start >= 0 and (code[start].isalnum() or code[start] in ("_", "$")):
        start -= 1
    if start >= 0 and code[start] in (".", "_", "$"):
        return False
    return code[start + 1 : end] in _JS_QUOTE_PREFIX_KEYWORDS


_MAP_FILE_RE = re.compile(r"^Map\d{3,}\.json$", re.IGNORECASE)
_NOTE_TABLES: tuple[str, ...] = (*DATABASE_TABLES, "Tilesets")
_SYNTHESIS_BLOCK_RE = re.compile(
    r"<Synthesis\s+Ingredients>(.*?)</Synthesis\s+Ingredients>",
    re.IGNORECASE | re.DOTALL,
)
_SYNTHESIS_ID_RE = re.compile(r"^(item|weapon|armor)\s+(\d+)$", re.IGNORECASE)
_SYNTHESIS_NAME_PREFIX_RE = re.compile(r"^(?:item|weapon|armor)\s*:\s*(.+)$", re.IGNORECASE)
_SYNTHESIS_NON_QTY_COLON_LABELS: frozenset[str] = frozenset(
    {
        "tier",
        "level",
        "lv",
        "lvl",
        "rank",
        "stage",
        "phase",
        "floor",
        "act",
        "chapter",
        "part",
        "room",
        "zone",
        "type",
        "class",
        "grade",
        "mark",
        "mk",
        "ver",
        "version",
    }
)


def _strip_synthesis_qty_suffix(raw_line: str) -> str:
    """Strip trailing synthesis quantity suffixes in strict O(n) time."""
    s = raw_line.strip()
    n = len(s)
    i = n
    while i > 0 and ("0" <= s[i - 1] <= "9" or "\uff10" <= s[i - 1] <= "\uff19"):
        i -= 1
    if i == n:
        return s
    while i > 0 and s[i - 1].isspace():
        i -= 1
    if i == 0:
        return s
    sep = s[i - 1]
    if sep in (":", "\uff1a", "\u00d7", "*"):
        prefix = s[: i - 1].rstrip()
        if not prefix:
            return s
        if sep in (":", "\uff1a") and prefix.casefold() in _SYNTHESIS_NON_QTY_COLON_LABELS:
            return s
        return prefix
    if sep == "x":
        j = i - 1
        while j > 0 and s[j - 1].isspace():
            j -= 1
        if j < i - 1 and j > 0:
            return s[:j]
    return s


def _scan_synthesis_ingredients(
    note: Any,
    cross_ref_row_locks: dict[str, str],
    cross_ref_name_locks: dict[str, str],
) -> None:
    if not isinstance(note, str) or "<" not in note:
        return
    for block_match in _SYNTHESIS_BLOCK_RE.finditer(note):
        for raw_line in block_match.group(1).splitlines():
            line = _strip_synthesis_qty_suffix(raw_line).strip()
            if not line:
                continue
            id_m = _SYNTHESIS_ID_RE.fullmatch(line)
            if id_m is not None:
                tbl = f"{id_m.group(1).capitalize()}s.json"
                cross_ref_row_locks.setdefault(
                    f"{tbl}:{int(id_m.group(2))}",
                    "cross_ref_lock:synthesis",
                )
                continue
            pref_m = _SYNTHESIS_NAME_PREFIX_RE.fullmatch(line)
            if pref_m is not None:
                name = pref_m.group(1).strip()
                if name:
                    cross_ref_name_locks.setdefault(name.casefold(), "cross_ref_lock:synthesis")
                continue
            cross_ref_name_locks.setdefault(line.casefold(), "cross_ref_lock:synthesis")


_TRIVIAL_LITERAL_RE = re.compile(
    r"^(?:[+-]?\d+(?:\.\d+)?|true|false|null|undefined)$",
    re.IGNORECASE,
)
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_ASSET_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|webp|gif|ogg|m4a|wav|mp3|json|js|css|ttf|otf|woff2?)$",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_THIS_INDEX_RE = re.compile(r"\bthis\._index\b")
_PLUGIN_PARAM_COMMON_UI_WORDS: frozenset[str] = frozenset(
    {
        "yes",
        "no",
        "confirm",
        "cancel",
        "ok",
        "back",
        "next",
        "prev",
        "previous",
        "close",
        "exit",
        "quit",
        "continue",
        "resume",
        "retry",
        "options",
        "settings",
        "save",
        "load",
        "delete",
        "clear",
        "reset",
        "default",
        "help",
        "none",
        "on",
        "off",
        "accept",
        "decline",
        "agree",
        "refuse",
        "buy",
        "sell",
        "equip",
        "remove",
        "optimize",
        "item",
        "items",
        "skill",
        "skills",
        "status",
        "formation",
        "attack",
        "guard",
        "escape",
        "fight",
        "run",
        "wait",
        "stop",
        "open",
        "enter",
        "leave",
        "stay",
        "use",
        "check",
        "ask",
        "talk",
        "search",
        "look",
        "listen",
        "left",
        "right",
        "up",
        "down",
        "all",
        "new game",
        "load game",
        "save game",
        "exit game",
        "close game",
        "to title",
        "normal",
        "center",
        "middle",
        "top",
        "bottom",
        "auto",
        "manual",
        "small",
        "medium",
        "large",
        "high",
        "low",
        "enabled",
        "disabled",
        "show",
        "hide",
        "fast",
        "slow",
        "はい",
        "いいえ",
        "確認",
        "キャンセル",
        "戻る",
        "次へ",
        "前へ",
        "閉じる",
        "終了",
        "続ける",
        "設定",
        "セーブ",
        "ロード",
        "削除",
        "リセット",
        "デフォルト",
        "ヘルプ",
        "なし",
        "オン",
        "オフ",
        "買う",
        "売る",
        "装備",
        "外す",
        "アイテム",
        "スキル",
        "ステータス",
        "攻撃",
        "防御",
        "逃げる",
        "戦う",
        "開く",
        "入る",
        "出る",
        "使う",
        "調べる",
        "話す",
        "見る",
        "聞く",
        "左",
        "右",
        "上",
        "下",
        "中央",
        "すべて",
        "通常",
        "標準",
        "自動",
        "手動",
        "有効",
        "無効",
        "大",
        "中",
        "小",
    }
)


def _is_english_like(text: str) -> bool:
    stripped = text.strip()
    if not stripped or _TRIVIAL_LITERAL_RE.fullmatch(stripped):
        return False
    if _HEX_COLOR_RE.fullmatch(stripped):
        return False
    if "/" in stripped or "\\" in stripped or _ASSET_EXT_RE.search(stripped):
        return False
    return bool(_WORD_RE.search(stripped))


def _is_jp_like(text: str) -> bool:
    stripped = text.strip()
    if not stripped or _TRIVIAL_LITERAL_RE.fullmatch(stripped):
        return False
    if _HEX_COLOR_RE.fullmatch(stripped):
        return False
    if "/" in stripped or "\\" in stripped or _ASSET_EXT_RE.search(stripped):
        return False
    return bool(_JP_SCRIPT_RE.search(stripped))


def _decode_js_string(raw: str) -> str:
    escape_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"', "`": "`"}
    out: list[str] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch == "\\" and idx + 1 < length:
            nxt = raw[idx + 1]
            if nxt == "\r" and idx + 2 < length and raw[idx + 2] == "\n":
                idx += 3
                continue
            if nxt in ("\n", "\r", "\u2028", "\u2029"):
                idx += 2
                continue
            if nxt in escape_map:
                out.append(escape_map[nxt])
                idx += 2
                continue
            if nxt == "u" and idx + 5 < length:
                hex_part = raw[idx + 2 : idx + 6]
                try:
                    code_pt = int(hex_part, 16)
                except ValueError:
                    pass
                else:
                    if 0xD800 <= code_pt <= 0xDBFF and raw[idx + 6 : idx + 8] == "\\u":
                        low_hex = raw[idx + 8 : idx + 12]
                        if len(low_hex) == 4:
                            try:
                                low_pt = int(low_hex, 16)
                            except ValueError:
                                low_pt = 0
                            if 0xDC00 <= low_pt <= 0xDFFF:
                                combined = 0x10000 + ((code_pt - 0xD800) << 10) + (low_pt - 0xDC00)
                                out.append(chr(combined))
                                idx += 12
                                continue
                    if not (0xD800 <= code_pt <= 0xDFFF):
                        out.append(chr(code_pt))
                        idx += 6
                        continue
            if nxt == "x" and idx + 3 < length:
                hex_part = raw[idx + 2 : idx + 4]
                try:
                    out.append(chr(int(hex_part, 16)))
                    idx += 4
                    continue
                except ValueError:
                    pass
        out.append(ch)
        idx += 1
    return "".join(out)


def extract_js_string_literals(
    code: str,
    *,
    _depth: int = 0,
    _start: int = 0,
    _end: int | None = None,
    _dead_bt_starts: set[int] | None = None,
) -> list[str]:
    """Extract string literals from JS snippets while ignoring comments and regex literals."""
    if _depth >= _MAX_JS_TEMPLATE_DEPTH:
        return []
    literals: list[str] = []
    pos = _start
    length = len(code) if _end is None else min(_end, len(code))
    dead_quote_eol: dict[str, int] = {}
    dead_bt = _dead_bt_starts if _dead_bt_starts is not None else set()
    cond_paren_stack: list[bool] = []
    last_closed_cond_paren_end = -1
    eff_prev_idx = -1
    last_regex_end_idx = -1

    while pos < length:
        if code.startswith("//", pos):
            nl = _find_js_line_end(code, pos + 2)
            if nl >= length:
                pos = length
            elif code.startswith("\r\n", nl):
                pos = min(length, nl + 2)
            else:
                pos = nl + 1
            continue
        if code.startswith("/*", pos):
            end = code.find("*/", pos + 2, length)
            pos = length if end == -1 else end + 2
            continue
        if code[pos] == "/" and _can_start_js_regex(
            code,
            pos,
            after_cond_paren=(eff_prev_idx >= 0 and eff_prev_idx == last_closed_cond_paren_end),
            eff_prev_idx=eff_prev_idx,
            prev_was_regex=(eff_prev_idx >= 0 and eff_prev_idx == last_regex_end_idx),
        ):
            end_pos = _skip_js_regex(code, pos)
            eff_prev_idx = end_pos - 1
            last_regex_end_idx = end_pos - 1
            pos = end_pos
            continue

        quote = code[pos]
        if quote not in ("'", '"', "`"):
            if quote == "(":
                cond_paren_stack.append(_is_preceded_by_cond_kw(code, pos, eff_prev_idx))
            elif quote == ")" and cond_paren_stack and cond_paren_stack.pop():
                last_closed_cond_paren_end = pos
            if not quote.isspace():
                eff_prev_idx = pos
            pos += 1
            continue

        # Treat word-internal apostrophes (e.g. Player's, can't) as prose, not JS quotes.
        if (
            quote == "'"
            and pos > _start
            and code[pos - 1].isalnum()
            and not _is_js_quote_prefix_keyword(code, pos)
        ):
            eff_prev_idx = pos
            pos += 1
            continue

        if pos < dead_quote_eol.get(quote, -1):
            eff_prev_idx = pos
            pos += 1
            continue

        pos += 1
        start = pos
        closed = False
        saw_template_expr = False
        while pos < length:
            ch = code[pos]
            if ch == "\\":
                pos += 3 if code.startswith("\r\n", pos + 1) else 2
                continue
            if ch in ("\n", "\r", "\u2028", "\u2029") and quote in ("'", '"'):
                break
            if quote == "`" and code.startswith("${", pos):
                saw_template_expr = True
                segment = _decode_js_string(code[start:pos])
                if segment:
                    literals.append(segment)
                expr_start = pos + 2
                depth = 1
                pos = expr_start
                inner_cond_stack: list[bool] = []
                inner_last_cond_end = -1
                inner_eff_prev = -1
                inner_last_rx_end = -1
                while pos < length and depth > 0:
                    if code.startswith("//", pos):
                        nl = _find_js_line_end(code, pos + 2)
                        if nl >= length:
                            pos = length
                        elif code.startswith("\r\n", nl):
                            pos = min(length, nl + 2)
                        else:
                            pos = nl + 1
                        continue
                    if code.startswith("/*", pos):
                        end = code.find("*/", pos + 2, length)
                        pos = length if end == -1 else end + 2
                        continue
                    if code[pos] == "/" and _can_start_js_regex(
                        code,
                        pos,
                        after_cond_paren=(
                            inner_eff_prev >= 0 and inner_eff_prev == inner_last_cond_end
                        ),
                        eff_prev_idx=inner_eff_prev,
                        prev_was_regex=(
                            inner_eff_prev >= 0 and inner_eff_prev == inner_last_rx_end
                        ),
                    ):
                        end_pos = _skip_js_regex(code, pos)
                        inner_eff_prev = end_pos - 1
                        inner_last_rx_end = end_pos - 1
                        pos = end_pos
                        continue
                    ich = code[pos]
                    if ich == "{":
                        depth += 1
                        inner_eff_prev = pos
                    elif ich == "}":
                        depth -= 1
                        inner_eff_prev = pos
                        if depth == 0:
                            break
                    elif ich in ("'", '"', "`"):
                        # Consume nested quotes so braces inside strings don't skew depth.
                        end_pos = min(length, _find_quote_end(code, pos, dead_bt_starts=dead_bt))
                        inner_eff_prev = end_pos - 1
                        pos = end_pos
                        continue
                    else:
                        if ich == "(":
                            inner_cond_stack.append(
                                _is_preceded_by_cond_kw(code, pos, inner_eff_prev)
                            )
                        elif ich == ")" and inner_cond_stack and inner_cond_stack.pop():
                            inner_last_cond_end = pos
                        if not ich.isspace():
                            inner_eff_prev = pos
                    pos += 1
                literals.extend(
                    extract_js_string_literals(
                        code,
                        _depth=_depth + 1,
                        _start=expr_start,
                        _end=pos,
                        _dead_bt_starts=dead_bt,
                    )
                )
                pos += 1
                start = pos
                continue
            if ch == quote:
                val = _decode_js_string(code[start:pos])
                if val:
                    literals.append(val)
                eff_prev_idx = pos
                pos += 1
                closed = True
                break
            pos += 1

        if not closed:
            # Unclosed '...' or "..." (e.g. stray apostrophe) must not swallow subsequent text.
            if quote in ("'", '"') or not saw_template_expr:
                dead_quote_eol[quote] = pos
            eff_prev_idx = start - 1
            pos = start

    return literals


def _find_quote_end(
    code: str,
    quote_pos: int,
    *,
    dead_bt_starts: set[int] | None = None,
) -> int:
    return _skip_js_string(code, quote_pos, dead_bt_starts=dead_bt_starts)


def _record_literal(
    literal: str,
    file_name: str,
    source_kind: LogicSourceKind,
    location: str,
    protected: set[str],
    hits: list[LogicLiteralHit],
    counts: dict[str, int],
) -> None:
    stripped = literal.strip()
    if not stripped or _TRIVIAL_LITERAL_RE.fullmatch(stripped):
        return

    protected.add(stripped)
    hits.append(
        LogicLiteralHit(
            file_name=file_name,
            source_kind=source_kind,
            location=location,
            literal=stripped,
        )
    )
    if _is_english_like(stripped):
        counts[source_kind] = counts.get(source_kind, 0) + 1


def _strip_js_comments(code: str) -> str:
    """Strip // and /* */ comments outside string literals for logic scanning."""
    out: list[str] = []
    pos = 0
    length = len(code)
    cond_paren_stack: list[bool] = []
    last_closed_cond_paren_end = -1
    eff_prev_idx = -1
    last_regex_end_idx = -1
    dead_bt_starts: set[int] = set()
    while pos < length:
        if code.startswith("//", pos):
            nl = _find_js_line_end(code, pos + 2)
            pos = min(length, nl)
            continue
        if code.startswith("/*", pos):
            end = code.find("*/", pos + 2)
            pos = length if end == -1 else end + 2
            continue
        if code[pos] == "/" and _can_start_js_regex(
            code,
            pos,
            after_cond_paren=(eff_prev_idx >= 0 and eff_prev_idx == last_closed_cond_paren_end),
            eff_prev_idx=eff_prev_idx,
            prev_was_regex=(eff_prev_idx >= 0 and eff_prev_idx == last_regex_end_idx),
        ):
            end_pos = _skip_js_regex(code, pos)
            out.append(code[pos:end_pos])
            eff_prev_idx = end_pos - 1
            last_regex_end_idx = end_pos - 1
            pos = end_pos
            continue
        ch = code[pos]
        if ch in ("'", '"', "`"):
            end_pos = _find_quote_end(code, pos, dead_bt_starts=dead_bt_starts)
            out.append(code[pos:end_pos])
            eff_prev_idx = end_pos - 1
            pos = end_pos
            continue
        if ch == "(":
            cond_paren_stack.append(_is_preceded_by_cond_kw(code, pos, eff_prev_idx))
        elif ch == ")" and cond_paren_stack and cond_paren_stack.pop():
            last_closed_cond_paren_end = pos
        if not ch.isspace():
            eff_prev_idx = pos
        out.append(ch)
        pos += 1
    return "".join(out)


def _scan_command_list(
    cmd_list: list[Any],
    file_name: str,
    prefix_loc: str,
    scene_key: str,
    protected: set[str],
    hits: list[LogicLiteralHit],
    counts: dict[str, int],
    index_sensitive: set[str],
    mz_plugin_counts: list[int] | None = None,
    cross_ref_row_locks: dict[str, str] | None = None,
    cross_ref_name_locks: dict[str, str] | None = None,
) -> None:
    idx = 0
    length = len(cmd_list)
    while idx < length:
        cmd = cmd_list[idx]
        if not isinstance(cmd, dict):
            idx += 1
            continue

        code = cmd.get("code")
        params = cmd.get("parameters")
        if not isinstance(params, list):
            idx += 1
            continue

        if code == 111 and params:
            cond_type = params[0]
            if cond_type == 12 and len(params) >= 2 and isinstance(params[1], str):
                if _THIS_INDEX_RE.search(_strip_js_comments(params[1])):
                    index_sensitive.add(scene_key)
                for lit in extract_js_string_literals(params[1]):
                    _record_literal(
                        lit,
                        file_name,
                        "conditional_branch",
                        f"{prefix_loc}.list[{idx}]",
                        protected,
                        hits,
                        counts,
                    )
                    if cross_ref_name_locks is not None and lit.strip():
                        cross_ref_name_locks.setdefault(
                            lit.strip().casefold(), "cross_ref_lock:111"
                        )
            elif (
                cond_type == 4
                and len(params) >= 4
                and type(params[2]) is int
                and params[2] == 1
                and isinstance(params[3], str)
            ):
                _record_literal(
                    params[3],
                    file_name,
                    "conditional_branch",
                    f"{prefix_loc}.list[{idx}]",
                    protected,
                    hits,
                    counts,
                )
                if cross_ref_row_locks is not None and type(params[1]) is int:
                    cross_ref_row_locks.setdefault(f"Actors.json:{params[1]}", "cross_ref_lock:111")
                if cross_ref_name_locks is not None and params[3].strip():
                    cross_ref_name_locks.setdefault(
                        params[3].strip().casefold(), "cross_ref_lock:111"
                    )
            idx += 1
            continue

        if code == 320 and params and type(params[0]) is int:
            if cross_ref_row_locks is not None:
                cross_ref_row_locks.setdefault(f"Actors.json:{params[0]}", "cross_ref_lock:320")
            idx += 1
            continue

        if code == 303 and params and type(params[0]) is int:
            if cross_ref_row_locks is not None:
                cross_ref_row_locks.setdefault(f"Actors.json:{params[0]}", "cross_ref_lock:303")
            idx += 1
            continue

        if code == 355:
            lines: list[str] = [params[0]] if params and isinstance(params[0], str) else []
            end = idx + 1
            while end < length:
                nxt = cmd_list[end]
                if not isinstance(nxt, dict) or nxt.get("code") != 655:
                    break
                nxt_params = nxt.get("parameters")
                if isinstance(nxt_params, list) and nxt_params and isinstance(nxt_params[0], str):
                    lines.append(nxt_params[0])
                end += 1

            script_text = "\n".join(lines)
            if _THIS_INDEX_RE.search(_strip_js_comments(script_text)):
                index_sensitive.add(scene_key)
            for lit in extract_js_string_literals(script_text):
                _record_literal(
                    lit,
                    file_name,
                    "script_call",
                    f"{prefix_loc}.list[{idx}]",
                    protected,
                    hits,
                    counts,
                )
            idx = end
            continue

        if code == 122:
            if (
                len(params) >= 5
                and type(params[3]) is int
                and params[3] == 4
                and isinstance(params[4], str)
            ):
                script_text = params[4]
                if _THIS_INDEX_RE.search(_strip_js_comments(script_text)):
                    index_sensitive.add(scene_key)
                for lit in extract_js_string_literals(script_text):
                    _record_literal(
                        lit,
                        file_name,
                        "script_call",
                        f"{prefix_loc}.list[{idx}]",
                        protected,
                        hits,
                        counts,
                    )
            idx += 1
            continue

        if code == 205:
            if len(params) >= 2 and isinstance(params[1], dict):
                move_list = params[1].get("list")
                if isinstance(move_list, list):
                    for move_cmd in move_list:
                        if not isinstance(move_cmd, dict) or move_cmd.get("code") != 45:
                            continue
                        move_params = move_cmd.get("parameters")
                        if (
                            isinstance(move_params, list)
                            and move_params
                            and isinstance(move_params[0], str)
                        ):
                            script_str = move_params[0]
                            if _THIS_INDEX_RE.search(_strip_js_comments(script_str)):
                                index_sensitive.add(scene_key)
                            for lit in extract_js_string_literals(script_str):
                                _record_literal(
                                    lit,
                                    file_name,
                                    "script_call",
                                    f"{prefix_loc}.list[{idx}]",
                                    protected,
                                    hits,
                                    counts,
                                )
            idx += 1
            continue

        if code == 356:
            cmd_str = params[0] if params and isinstance(params[0], str) else ""
            quoted_args = extract_js_string_literals(cmd_str)
            if quoted_args:
                for lit in quoted_args:
                    _record_literal(
                        lit,
                        file_name,
                        "plugin_command",
                        f"{prefix_loc}.list[{idx}]",
                        protected,
                        hits,
                        counts,
                    )
            elif _is_english_like(cmd_str):
                counts["plugin_command"] = counts.get("plugin_command", 0) + 1
            idx += 1
            continue

        elif code == 357:
            if mz_plugin_counts is not None:
                mz_plugin_counts[0] += 1
            plugin_name = params[0] if params and isinstance(params[0], str) else ""
            args_val = params[3] if len(params) >= 4 else None
            if args_val is not None:
                _scan_plugin_value(
                    args_val,
                    plugin_name or "mz_plugin",
                    f"{prefix_loc}.list[{idx}].args",
                    protected,
                    hits,
                    counts,
                    source_kind="plugin_command",
                    file_name=file_name,
                    max_depth=16,
                )
            idx += 1
            continue

        if code == 108:
            c_lines = [params[0]] if params and isinstance(params[0], str) else []
            end = idx + 1
            while end < length:
                nxt = cmd_list[end]
                if not isinstance(nxt, dict) or nxt.get("code") != 408:
                    break
                nxt_params = nxt.get("parameters")
                if isinstance(nxt_params, list) and nxt_params and isinstance(nxt_params[0], str):
                    c_lines.append(nxt_params[0])
                end += 1
            comment_text = "\n".join(c_lines).strip()
            if _is_english_like(comment_text):
                counts["comment"] = counts.get("comment", 0) + 1
            idx = end
            continue

        idx += 1


def _scan_note_text(
    note: Any,
    file_name: str,
    location: str,
    protected: set[str],
    hits: list[LogicLiteralHit],
    counts: dict[str, int],
) -> None:
    if not isinstance(note, str) or not note:
        return
    for lit in extract_js_string_literals(note):
        _record_literal(lit, file_name, "note", location, protected, hits, counts)


def _scan_plugin_value(
    value: Any,
    plugin_name: str,
    param_path: str,
    protected: set[str],
    hits: list[LogicLiteralHit],
    counts: dict[str, int],
    *,
    source_kind: LogicSourceKind = "plugin_param",
    file_name: str = "plugins.js",
    max_depth: int = 16,
) -> None:
    if max_depth <= 0:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _scan_plugin_value(
                v,
                plugin_name,
                f"{param_path}.{k}",
                protected,
                hits,
                counts,
                source_kind=source_kind,
                file_name=file_name,
                max_depth=max_depth - 1,
            )
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_plugin_value(
                item,
                plugin_name,
                f"{param_path}[{idx}]",
                protected,
                hits,
                counts,
                source_kind=source_kind,
                file_name=file_name,
                max_depth=max_depth - 1,
            )
        return
    if not isinstance(value, str):
        return

    stripped = value.strip()
    if not stripped:
        return

    if stripped.startswith(("{", "[")):
        try:
            _check_json_nesting_depth(stripped, path=param_path)
            decoded = json.loads(stripped)
        except (json.JSONDecodeError, ValueError, RecursionError, EncryptedOrCorruptDataError):
            decoded = None
        if isinstance(decoded, (dict, list)):
            _scan_plugin_value(
                decoded,
                plugin_name,
                param_path,
                protected,
                hits,
                counts,
                source_kind=source_kind,
                file_name=file_name,
                max_depth=max_depth - 1,
            )
            return

    quoted = extract_js_string_literals(stripped)
    if quoted:
        for lit in quoted:
            if (
                source_kind in ("plugin_param", "plugin_command")
                and lit.strip().casefold() in _PLUGIN_PARAM_COMMON_UI_WORDS
            ):
                continue
            _record_literal(lit, file_name, source_kind, param_path, protected, hits, counts)
    elif _is_english_like(stripped) or _is_jp_like(stripped):
        if (
            source_kind in ("plugin_param", "plugin_command")
            and stripped.casefold() in _PLUGIN_PARAM_COMMON_UI_WORDS
        ):
            return
        _record_literal(stripped, file_name, source_kind, param_path, protected, hits, counts)


def _scan_map_file(
    map_path: Path,
    protected: set[str],
    hits: list[LogicLiteralHit],
    counts: dict[str, int],
    index_sensitive: set[str],
    mz_plugin_counts: list[int] | None = None,
    *,
    map_data: Any | None = None,
    cross_ref_row_locks: dict[str, str] | None = None,
    cross_ref_name_locks: dict[str, str] | None = None,
) -> None:
    if map_data is None:
        map_data = read_mv_json(map_path)
    if not isinstance(map_data, dict):
        return

    _scan_note_text(map_data.get("note"), map_path.name, "note", protected, hits, counts)
    events = map_data.get("events")
    if not isinstance(events, list):
        return

    map_stem = map_path.stem
    seen_ev_ids: set[int | str] = set()
    for ev_idx, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        ev_id = _safe_row_id(event.get("id"), ev_idx)
        ev_key = dedup_entity_key(ev_id, ev_idx, seen_ev_ids)
        _scan_note_text(
            event.get("note"), map_path.name, f"events[{ev_key}].note", protected, hits, counts
        )
        pages = event.get("pages")
        if not isinstance(pages, list):
            continue
        for page_idx, page in enumerate(pages):
            if isinstance(page, dict) and isinstance(page.get("list"), list):
                _scan_command_list(
                    page["list"],
                    map_path.name,
                    f"events[{ev_key}].pages[{page_idx}]",
                    f"{map_stem}:ev{ev_key}:p{page_idx}",
                    protected,
                    hits,
                    counts,
                    index_sensitive,
                    mz_plugin_counts=mz_plugin_counts,
                    cross_ref_row_locks=cross_ref_row_locks,
                    cross_ref_name_locks=cross_ref_name_locks,
                )


def _read_cached_json(
    path: Path,
    json_cache: dict[str, Any] | None,
    read_fn: Any,
    *,
    store: bool = True,
) -> Any:
    if json_cache is not None and path.name in json_cache:
        return json_cache[path.name]
    data = read_fn(path)
    if store and json_cache is not None:
        json_cache[path.name] = data
    return data


def scan_project_logic(
    profile: ProjectProfile,
    *,
    json_cache: dict[str, Any] | None = None,
    _read_json: Any = None,
) -> LogicScanReport:
    """Collect string literals from 111, 355/655, 357, notes, and active js/plugins.js."""
    read_fn = _read_json if _read_json is not None else read_mv_json
    protected: set[str] = set()
    hits: list[LogicLiteralHit] = []
    counts: dict[str, int] = {}
    index_sensitive: set[str] = set()
    mz_plugin_counts = [0]
    cross_ref_row_locks: dict[str, str] = {}
    cross_ref_name_locks: dict[str, str] = {}
    data_dir = profile.data_dir
    resolved_data_dir = data_dir.resolve()

    for path in iter_json_files_ci(data_dir):
        if _is_reparse_or_symlink(path) or path.exists():
            _ensure_within_base(path, resolved_data_dir, path.name)
        if not path.is_file():
            continue
        if _MAP_FILE_RE.fullmatch(path.name):
            map_data = _read_cached_json(path, json_cache, read_fn)
            _scan_map_file(
                path,
                protected,
                hits,
                counts,
                index_sensitive,
                mz_plugin_counts=mz_plugin_counts,
                map_data=map_data,
                cross_ref_row_locks=cross_ref_row_locks,
                cross_ref_name_locks=cross_ref_name_locks,
            )

    common_path = find_child_ci(data_dir, "CommonEvents.json", want_dir=False)
    if common_path is not None:
        if _is_reparse_or_symlink(common_path) or common_path.exists():
            _ensure_within_base(common_path, resolved_data_dir, common_path.name)
        if common_path.is_file():
            common_events = _read_cached_json(common_path, json_cache, read_fn)
            if isinstance(common_events, list):
                seen_ce_ids: set[int | str] = set()
                for idx, entry in enumerate(common_events):
                    if isinstance(entry, dict) and isinstance(entry.get("list"), list):
                        ce_id = _safe_row_id(entry.get("id"), idx)
                        ce_key = dedup_entity_key(ce_id, idx, seen_ce_ids)
                        _scan_command_list(
                            entry["list"],
                            "CommonEvents.json",
                            f"commonEvents[{ce_key}]",
                            f"CommonEvents:ce{ce_key}",
                            protected,
                            hits,
                            counts,
                            index_sensitive,
                            mz_plugin_counts=mz_plugin_counts,
                            cross_ref_row_locks=cross_ref_row_locks,
                            cross_ref_name_locks=cross_ref_name_locks,
                        )

    troops_path = find_child_ci(data_dir, "Troops.json", want_dir=False)
    if troops_path is not None:
        if _is_reparse_or_symlink(troops_path) or troops_path.exists():
            _ensure_within_base(troops_path, resolved_data_dir, troops_path.name)
        if troops_path.is_file():
            troops = _read_cached_json(troops_path, json_cache, read_fn)
            if isinstance(troops, list):
                seen_tr_ids: set[int | str] = set()
                for idx, troop in enumerate(troops):
                    if not isinstance(troop, dict) or not isinstance(troop.get("pages"), list):
                        continue
                    troop_id = _safe_row_id(troop.get("id"), idx)
                    troop_key = dedup_entity_key(troop_id, idx, seen_tr_ids)
                    for page_idx, page in enumerate(troop["pages"]):
                        if isinstance(page, dict) and isinstance(page.get("list"), list):
                            _scan_command_list(
                                page["list"],
                                "Troops.json",
                                f"troops[{troop_key}].pages[{page_idx}]",
                                f"Troops:tr{troop_key}:p{page_idx}",
                                protected,
                                hits,
                                counts,
                                index_sensitive,
                                mz_plugin_counts=mz_plugin_counts,
                                cross_ref_row_locks=cross_ref_row_locks,
                                cross_ref_name_locks=cross_ref_name_locks,
                            )

    for table in _NOTE_TABLES:
        table_path = find_child_ci(data_dir, f"{table}.json", want_dir=False)
        if table_path is None:
            continue
        if _is_reparse_or_symlink(table_path) or table_path.exists():
            _ensure_within_base(table_path, resolved_data_dir, table_path.name)
        if not table_path.is_file():
            continue
        rows = _read_cached_json(
            table_path,
            json_cache,
            read_fn,
            store=table in ("Skills", "States"),
        )
        if not isinstance(rows, list):
            continue
        for idx, row in enumerate(rows):
            if isinstance(row, dict):
                row_id = _safe_row_id(row.get("id"), idx)
                _scan_note_text(
                    row.get("note"),
                    table_path.name,
                    f"{table}[{row_id}].note",
                    protected,
                    hits,
                    counts,
                )
                _scan_synthesis_ingredients(
                    row.get("note"),
                    cross_ref_row_locks,
                    cross_ref_name_locks,
                )

    for plugin_name, params in profile.plugins.plugin_params.items():
        for key, val in params.items():
            _scan_plugin_value(
                val,
                plugin_name,
                f"{plugin_name}.{key}",
                protected,
                hits,
                counts,
            )

    js_dir = find_child_ci(profile.app_root, "js", want_dir=True)
    plugins_dir = find_child_ci(js_dir, "plugins", want_dir=True) if js_dir is not None else None
    if plugins_dir is not None and plugins_dir.is_dir():
        resolved_plugins_dir = plugins_dir.resolve()
        for plugin_name in profile.plugins.active_plugins:
            candidate_js = find_child_ci(plugins_dir, f"{plugin_name}.js", want_dir=False)
            if candidate_js is None:
                continue
            plugin_js = candidate_js.resolve()
            if not plugin_js.is_relative_to(resolved_plugins_dir) or not plugin_js.is_file():
                continue
            if plugin_js.stat().st_size > MAX_PLUGIN_JS_BYTES:
                continue
            try:
                js_text = plugin_js.read_bytes().decode("utf-8-sig", errors="strict")
            except UnicodeDecodeError:
                continue
            for lit in extract_js_string_literals(js_text):
                if _is_english_like(lit):
                    counts["plugin_script"] = counts.get("plugin_script", 0) + 1

    return LogicScanReport(
        protected_literals=frozenset(protected),
        occurrences=tuple(hits),
        untouched_english_like_counts=counts,
        untouched_english_like_total=sum(counts.values()),
        index_sensitive_locations=frozenset(index_sensitive),
        mz_plugin_command_count=mz_plugin_counts[0],
        cross_ref_row_locks=cross_ref_row_locks,
        cross_ref_name_locks=cross_ref_name_locks,
    )
