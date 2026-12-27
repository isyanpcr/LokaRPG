"""Stdlib-only terminal UI helpers with Windows CMD/PowerShell and NO_COLOR safety."""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import sys
import textwrap
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, Self

StyleRole = Literal["default", "brand", "dim", "ok", "warn", "err", "bold"]
StatusKind = Literal["ok", "warn", "err", "info"]

_ANSI_CODES: dict[StyleRole, str] = {
    "default": "",
    "brand": "\x1b[1;33m",
    "dim": "\x1b[2m",
    "ok": "\x1b[32m",
    "warn": "\x1b[33m",
    "err": "\x1b[31m",
    "bold": "\x1b[1m",
}
_ANSI_RESET = "\x1b[0m"
_UNICODE_PROBE = "✓●✕→─█░·"
_LOC_BRACKET_RE = re.compile(r"^([^[]+\[)([^\]]+)(\].*)$")

QA_FLAG_LABELS: dict[str, str] = {
    "qa_stiff_dialogue_formal_words_warning": "Dialog terasa agak formal/kaku",
    "qa_adj_sekali_warning": 'Terlalu sering memakai kata "sekali"',
    "qa_hapax_consonant_anomaly": "Ada kata asing / dugaan typo",
    "qa_untranslated_exact": "Belum diterjemahkan (masih bahasa asal)",
    "qa_high_english_overlap": "Masih banyak kata berbahasa Inggris",
    "qa_still_english": "Kalimat masih berbahasa Inggris",
    "qa_length_ratio": "Panjang terjemahan tidak seimbang",
    "qa_empty_translation": "Hasil terjemahan kosong",
    "qa_lost_number": "Angka di teks asli hilang/berubah",
    "qa_punctuation_drift": "Tanda baca berubah drastis",
    "qa_glossary_mismatch": "Istilah tidak sesuai kamus",
    "qa_repetition": "Kata atau frasa berulang tidak wajar",
    "qa_forbidden_word": "Mengandung kata yang dilarang",
    "qa_forbidden_format": "Format penulisan tidak sesuai aturan",
    "qa_glued_escape_clitic": "Klitik menempel pada kode teks game",
    "qa_cjk_punct_residual": "Tanda baca CJK/Jepang masih tersisa",
    "qa_csv_formula_prefix": "Awalan formula spreadsheet di sel CSV",
    "qa_end_punctuation_mismatch": "Tanda baca akhir kalimat berbeda",
    "qa_emoji_parity": "Jumlah simbol/emoji tidak cocok",
    "qa_choice_condition_leak": "Kode syarat pilihan ikut tampil",
    "qa_glued_entity": "Kata atau nama tokoh menempel tanpa spasi",
    "qa_lowercase_pronoun_boundary": "Huruf kapital kata ganti/awal tidak tepat",
    "qa_adjacent_duplicate_word": "Kata berulang bersebelahan",
    "qa_tag_leak": "Kode game bocor ke teks",
    "qa_script_leak": "Aksara asing tersisa",
    "qa_polarity_inversion": "Makna menang/kalah terbalik",
    "qa_pronoun_mix": "Kata sapaan/ganti orang tidak konsisten",
    "qa_midword_truncation": "Ada kata yang terpotong di tengah",
    "qa_cek_kata_warning": "Kata tidak baku terdeteksi",
    "qa_narrator_slang_warning": "Narasi terlalu santai / bahasa gaul",
    "qa_voice_archetype_drift_warning": "Gaya bicara tokoh bergeser dari profil",
    "qa_hapax_typo_warning": "Kemungkinan salah ketik pada kata langka",
}

_EXTRA_FLAG_LABELS: dict[str, str] = {
    "qa_warning": "Catatan kualitas",
    "internal_tag_leak": "Tag internal game bocor ke teks",
    "unexpected_angle_tag": "Muncul tag kurung sudut tidak dikenal",
    "layer1_token_mismatch": "Kode kendali game tidak cocok",
    "choice_condition_mismatch": "Syarat kode pilihan berubah",
    "layer2_style_mismatch": "Kode gaya teks (warna/ikon) tidak cocok",
    "midword_closing_tag": "Tag penutup memotong kata di tengah",
    "dangling_color_tag": "Tag warna tidak ditutup dengan benar",
    "caret_count_mismatch": "Jumlah penanda jeda akhir (^) tidak cocok",
    "caret_not_at_end": "Penanda jeda akhir (^) tidak berada di ujung kalimat",
    "raw_newline_forbidden": "Ada baris baru mentah yang tidak diizinkan",
    "wait_pair_count_mismatch": "Jumlah penanda jeda waktu tidak cocok",
    "wait_pair_unbalanced": "Pasangan penanda jeda waktu tidak seimbang",
    "pause_shifted_to_start": "Penanda jeda berpindah ke awal kalimat",
    "pause_mid_word": "Penanda jeda memotong kata di tengah",
    "empty_translation_body": "Isi terjemahan kosong",
    "continuation_indent_mismatch": "Indentasi baris lanjutan tidak cocok",
    "malformed_continuation_line": "Format baris lanjutan rusak",
    "malformed_402_parameters": "Parameter pilihan dialog (402) rusak",
    "choice_402_label_desync": "Label cabang pilihan (402) tidak sinkron",
    "command_skeleton_mismatch": "Struktur perintah event tidak cocok",
    "fallback_per_segment": "Terjemahan cadangan per potongan kalimat",
    "fallback_free_plain": "Terjemahan cadangan mode gratis sederhana",
    "short_phrase_dict": "Diterjemahkan dari kamus frasa singkat",
    "nonverbal_onomatopoeia": "Seruan atau bunyi non-verbal",
    "expressive_vocalization": "Ekspresi vokal singkat",
}


@dataclass(frozen=True)
class TerminalCapabilities:
    """Detected terminal color, Unicode, and column-width capabilities."""

    is_tty: bool
    use_color: bool
    use_unicode: bool
    width: int
    encoding: str


@dataclass(frozen=True)
class Glyphs:
    """Status and layout symbols with automatic ASCII fallbacks."""

    ok: str
    warn: str
    err: str
    active: str
    pending: str
    arrow: str
    rule: str
    bar_fill: str
    bar_empty: str
    dot: str


@dataclass(frozen=True)
class QaFlagGroup:
    """Deduplicated QA or quarantine group aligned with Web UI summary table."""

    is_quarantine: bool
    flags: tuple[str, ...]
    count: int
    badge: str
    file_summary: str
    location_summary: str
    reason_summary: str
    preview: str


_UNICODE_GLYPHS = Glyphs(
    ok="✓",
    warn="[!]",
    err="✕",
    active="●",
    pending="○",
    arrow="→",
    rule="─",
    bar_fill="█",
    bar_empty="░",
    dot="·",
)

_ASCII_GLYPHS = Glyphs(
    ok="[OK]",
    warn="[!]",
    err="[X]",
    active="*",
    pending="-",
    arrow="->",
    rule="-",
    bar_fill="#",
    bar_empty=".",
    dot="-",
)


def get_glyphs(use_unicode: bool) -> Glyphs:
    """Return Unicode or pure-ASCII glyphs for the active terminal."""
    return _UNICODE_GLYPHS if use_unicode else _ASCII_GLYPHS


def format_clock_mmss(seconds: float) -> str:
    """Format duration seconds as compact `MM:SS` or `HH:MM:SS`."""
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _humanize_single_qa_flag(raw: str, *, is_quarantine: bool) -> str:
    if raw in QA_FLAG_LABELS:
        return QA_FLAG_LABELS[raw]
    if raw in _EXTRA_FLAG_LABELS:
        return _EXTRA_FLAG_LABELS[raw]
    lower = raw.lower()
    if is_quarantine:
        if any(tok in lower for tok in ("escape", "placeholder", "code", "tag")):
            return "Baris dikarantina: kode/tag game dilindungi"
        if "_" not in raw:
            return f"Karantina: {raw}"
        cleaned = re.sub(r"^quarantined?_?", "", raw, flags=re.IGNORECASE).replace("_", " ").strip()
        return f"Karantina: {cleaned}" if cleaned else "Baris dikarantina"
    if "placeholder" in lower or "escape" in lower:
        return "Kode atau penanda teks berubah/terlewat"
    stripped = re.sub(r"^qa_", "", raw, flags=re.IGNORECASE)
    stripped = re.sub(r"_warning$", "", stripped, flags=re.IGNORECASE)
    stripped = stripped.replace("_", " ").strip()
    if not stripped:
        return "Catatan kualitas"
    return f"Catatan: {stripped[0].upper()}{stripped[1:]}"


def humanize_qa_flag(raw_flag: str, *, is_quarantine: bool = False) -> str:
    """Convert raw QA flag code into gamer-friendly Indonesian."""
    raw = str(raw_flag or "").strip()
    if not raw:
        return "Baris dikarantina: kode game dilindungi" if is_quarantine else "Catatan kualitas"
    if raw in QA_FLAG_LABELS:
        return QA_FLAG_LABELS[raw]
    if raw in _EXTRA_FLAG_LABELS:
        return _EXTRA_FLAG_LABELS[raw]
    if ";" in raw or "," in raw:
        parts = [p.strip() for p in re.split(r"[;,]", raw) if p.strip()]
        if len(parts) > 1:
            return "; ".join(
                _humanize_single_qa_flag(p, is_quarantine=is_quarantine) for p in parts
            )
    return _humanize_single_qa_flag(raw, is_quarantine=is_quarantine)


def compact_qa_locations(locations: Sequence[str]) -> str:
    """Compress repeated indexed event paths like `Map001:ev7:p0.list[6, 20, 34, 48]`."""
    unique_locs: list[str] = []
    seen: set[str] = set()
    for loc in locations:
        val = str(loc or "").strip() or "-"
        if val not in seen:
            seen.add(val)
            unique_locs.append(val)
    if not unique_locs:
        return "-"

    matches = [_LOC_BRACKET_RE.match(loc) for loc in unique_locs]
    if (
        len(unique_locs) > 1
        and all(m is not None for m in matches)
        and all(
            m is not None
            and m.group(1) == matches[0].group(1)
            and m.group(3) == matches[0].group(3)  # type: ignore[union-attr]
            for m in matches
        )
    ):
        first = matches[0]
        assert first is not None
        prefix, suffix = first.group(1), first.group(3)
        indices = [m.group(2).strip() for m in matches if m is not None]
        if len(indices) <= 4:
            return f"{prefix}{', '.join(indices)}{suffix}"
        head = ", ".join(indices[:3])
        return f"{prefix}{head}{suffix} (+{len(indices) - 3} lainnya)"

    if len(unique_locs) > 3:
        return f"{', '.join(unique_locs[:3])} (+{len(unique_locs) - 3} lainnya)"
    return ", ".join(unique_locs)


def _extract_attr_or_key(item: Any, key: str, default: Any = "") -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def group_qa_flagged_rows(
    quarantined_items: Sequence[Any],
    qa_flagged_items: Sequence[Any],
) -> list[QaFlagGroup]:
    """Deduplicate identical QA/quarantine rows matching Web UI `groupQaFlaggedRows`."""
    buckets: dict[tuple[bool, tuple[str, ...], str], dict[str, Any]] = {}

    def _add(
        is_quarantine: bool,
        file_name: str,
        location: str,
        flags_list: Sequence[str],
        raw_text: str,
    ) -> None:
        clean_flags = tuple(
            sorted({str(f or "").strip() for f in flags_list if str(f or "").strip()})
        )
        norm_text = re.sub(r"\r\n", "\n", str(raw_text or "")).strip()
        key = (is_quarantine, clean_flags, norm_text)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "is_quarantine": is_quarantine,
                "flags": clean_flags,
                "raw_text": raw_text or "-",
                "files": [],
                "locations": [],
                "count": 0,
            }
            buckets[key] = bucket
        bucket["count"] += 1
        bucket["files"].append(file_name or "-")
        bucket["locations"].append(location or "-")

    for q in quarantined_items or ():
        reason = str(_extract_attr_or_key(q, "reason", "quarantine") or "quarantine")
        _add(
            True,
            str(_extract_attr_or_key(q, "file_name", "-")),
            str(_extract_attr_or_key(q, "location", "-")),
            [reason],
            "-",
        )

    for f in qa_flagged_items or ():
        raw_flags = _extract_attr_or_key(f, "flags", ()) or ("qa_warning",)
        flags_seq = [str(fl) for fl in raw_flags] if not isinstance(raw_flags, str) else [raw_flags]
        _add(
            False,
            str(_extract_attr_or_key(f, "file_name", "-")),
            str(_extract_attr_or_key(f, "location", "-")),
            flags_seq,
            str(_extract_attr_or_key(f, "translation_id", "-")),
        )

    grouped: list[QaFlagGroup] = []
    for entry in buckets.values():
        unique_files = list(dict.fromkeys(fn for fn in entry["files"] if fn))
        if len(unique_files) <= 1:
            file_summary = unique_files[0] if unique_files else "-"
        else:
            file_summary = f"{unique_files[0]} (+{len(unique_files) - 1} file)"

        reasons = list(
            dict.fromkeys(
                humanize_qa_flag(fl, is_quarantine=entry["is_quarantine"]) for fl in entry["flags"]
            )
        )
        reason_summary = " / ".join(reasons) or "-"
        count = int(entry["count"])
        badge = f"x{count}" if count > 1 else "1"
        loc_summary = compact_qa_locations(entry["locations"])
        preview = re.sub(r"\s+", " ", str(entry["raw_text"])).strip() or "-"
        grouped.append(
            QaFlagGroup(
                is_quarantine=entry["is_quarantine"],
                flags=entry["flags"],
                count=count,
                badge=badge,
                file_summary=file_summary,
                location_summary=loc_summary,
                reason_summary=reason_summary,
                preview=preview,
            )
        )
    from lokarpg.core.qa import classify_qa_flags_severity

    _sev_rank = {"high": 3, "medium": 2, "low": 1}
    grouped.sort(
        key=lambda g: (
            not g.is_quarantine,
            -_sev_rank.get(classify_qa_flags_severity(g.flags), 3),
            -g.count,
        )
    )
    return grouped


def _is_stream_tty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001
        return False


def _resolve_encoding(stream: Any) -> str:
    enc = getattr(stream, "encoding", None)
    if isinstance(enc, str) and enc.strip():
        return enc.strip()
    if isinstance(stream, io.StringIO):
        return "utf-8"
    return sys.getdefaultencoding() or "utf-8"


def _can_encode(text: str, encoding: str) -> bool:
    try:
        text.encode(encoding, errors="strict")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _enable_windows_vt_mode(stream: Any, env: Mapping[str, str]) -> bool:
    """Enable VT ANSI processing on Windows consoles while keeping Git Bash/WT colored."""
    if sys.platform != "win32":
        return True
    has_vt_env = bool(
        env.get("WT_SESSION") or env.get("ANSICON") or "xterm" in env.get("TERM", "").lower()
    )
    try:
        fd = stream.fileno()
    except Exception:  # noqa: BLE001
        # Virtual test TTYs (e.g. io.StringIO subclasses) lack a Win32 handle.
        return True

    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        std_handle_id = -12 if fd == 2 else -11
        handle = kernel32.GetStdHandle(std_handle_id)
        if not handle or handle == -1:
            return has_vt_env
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return has_vt_env
        enable_vt = 0x0004
        if mode.value & enable_vt:
            return True
        if kernel32.SetConsoleMode(handle, mode.value | enable_vt):
            return True
        return has_vt_env
    except Exception:  # noqa: BLE001
        return has_vt_env


def _detect_columns(env: Mapping[str, str]) -> int:
    raw_env_cols = env.get("COLUMNS", "").strip()
    if raw_env_cols.isdigit() and int(raw_env_cols) > 0:
        return int(raw_env_cols)
    return shutil.get_terminal_size(fallback=(80, 24)).columns


def detect_terminal_capabilities(
    stream: Any = None,
    *,
    no_color: bool = False,
    force_ascii: bool = False,
    environ: Mapping[str, str] | None = None,
) -> TerminalCapabilities:
    """Detect TTY, ANSI color support, Unicode safety, and clamped terminal width."""
    env = os.environ if environ is None else environ
    target = sys.stdout if stream is None else stream
    is_tty = _is_stream_tty(target)
    encoding = _resolve_encoding(target)

    ascii_env = env.get("LOKARPG_ASCII", "").strip().lower() in ("1", "true", "yes")
    use_unicode = not force_ascii and not ascii_env and _can_encode(_UNICODE_PROBE, encoding)

    term = env.get("TERM", "").strip().lower()
    no_color_env = env.get("NO_COLOR", "") != ""
    force_color_val = env.get("FORCE_COLOR", "").strip().lower()
    force_color_env = force_color_val not in ("", "0", "false", "no")

    if no_color or no_color_env or term == "dumb":
        use_color = False
    elif force_color_env:
        use_color = True
    elif not is_tty:
        use_color = False
    else:
        use_color = _enable_windows_vt_mode(target, env)

    width = max(40, min(_detect_columns(env), 96))
    return TerminalCapabilities(
        is_tty=is_tty,
        use_color=use_color,
        use_unicode=use_unicode,
        width=width,
        encoding=encoding,
    )


def safe_configure_stdio(streams: Sequence[Any] | None = None) -> None:
    """Set UTF-8 and errors='replace' on real TextIOWrapper stdio streams."""
    targets = (sys.stdout, sys.stderr) if streams is None else streams
    for stream in targets:
        if not isinstance(stream, io.TextIOWrapper):
            continue
        reconf = getattr(stream, "reconfigure", None)
        if not callable(reconf):
            continue
        try:
            reconf(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError, io.UnsupportedOperation):
            continue


class LokaHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """80-column-safe argparse help formatter keeping examples intact."""

    def __init__(self, prog: str, indent_increment: int = 2, max_help_position: int = 26) -> None:
        cols = _detect_columns(os.environ)
        safe_width = max(40, min(cols - 2, 78))
        super().__init__(
            prog,
            indent_increment=indent_increment,
            max_help_position=min(max_help_position, safe_width // 2),
            width=safe_width,
        )


class CliConsole:
    """Centralized, Light/Dark-safe terminal output helper using Python stdlib only."""

    def __init__(
        self,
        *,
        stdout: Any = None,
        stderr: Any = None,
        no_color: bool = False,
        quiet: bool = False,
        verbose: bool = False,
        no_progress: bool = False,
        force_ascii: bool = False,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.stdout = sys.stdout if stdout is None else stdout
        self.stderr = sys.stderr if stderr is None else stderr
        self.quiet = quiet
        self.verbose = verbose
        self.no_progress = no_progress
        self.out_caps = detect_terminal_capabilities(
            self.stdout,
            no_color=no_color,
            force_ascii=force_ascii,
            environ=environ,
        )
        self.err_caps = detect_terminal_capabilities(
            self.stderr,
            no_color=no_color,
            force_ascii=force_ascii,
            environ=environ,
        )
        self.glyphs_out = get_glyphs(self.out_caps.use_unicode)
        self.glyphs_err = get_glyphs(self.err_caps.use_unicode)

    def _select(self, *, to_stderr: bool) -> tuple[Any, TerminalCapabilities, Glyphs]:
        if to_stderr:
            return self.stderr, self.err_caps, self.glyphs_err
        return self.stdout, self.out_caps, self.glyphs_out

    def _write_raw(self, raw_text: str, *, to_stderr: bool = False) -> None:
        stream, caps, _ = self._select(to_stderr=to_stderr)
        out = raw_text
        if not _can_encode(out, caps.encoding):
            out = out.encode(caps.encoding, errors="replace").decode(
                caps.encoding, errors="replace"
            )
        stream.write(out)
        flush = getattr(stream, "flush", None)
        if callable(flush):
            with suppress(Exception):
                flush()

    def _write_line(self, text: str = "", *, to_stderr: bool = False) -> None:
        self._write_raw(f"{text}\n", to_stderr=to_stderr)

    def style(self, text: str, role: StyleRole = "default", *, to_stderr: bool = False) -> str:
        """Apply portable ANSI SGR styling when enabled for the target stream."""
        _, caps, _ = self._select(to_stderr=to_stderr)
        prefix = _ANSI_CODES.get(role, "")
        if not caps.use_color or not prefix:
            return text
        return f"{prefix}{text}{_ANSI_RESET}"

    def print(self, text: str = "", *, to_stderr: bool = False) -> None:
        """Write an encoding-safe line to stdout or stderr."""
        self._write_line(text, to_stderr=to_stderr)

    def header(
        self,
        version: str,
        subtitle: str = "Penerjemah Game RPG Maker MV & MZ (EN/JP -> ID)",
        *,
        to_stderr: bool = False,
    ) -> None:
        """Render a crisp single-line LokaRPG header without multi-line ASCII art."""
        if self.quiet:
            return
        _, _, g = self._select(to_stderr=to_stderr)
        brand = self.style(f"LokaRPG v{version}", "brand", to_stderr=to_stderr)
        sub = self.style(subtitle, "dim", to_stderr=to_stderr)
        self._write_line(f"{brand} {g.dot} {sub}", to_stderr=to_stderr)

    def rule(self, title: str = "", *, to_stderr: bool = False) -> None:
        """Draw a thin horizontal divider safe for 80-column Windows CMD."""
        _, caps, g = self._select(to_stderr=to_stderr)
        max_w = min(caps.width - 1, 76)
        if not title:
            self._write_line(
                self.style(g.rule * max_w, "dim", to_stderr=to_stderr), to_stderr=to_stderr
            )
            return
        lead = f"{g.rule * 2} "
        rest_len = max(4, max_w - len(lead) - len(title) - 1)
        line = (
            self.style(lead, "dim", to_stderr=to_stderr)
            + self.style(title, "brand", to_stderr=to_stderr)
            + " "
            + self.style(g.rule * rest_len, "dim", to_stderr=to_stderr)
        )
        self._write_line(line, to_stderr=to_stderr)

    def kv_grid(
        self,
        rows: Sequence[tuple[str, str]],
        *,
        indent: int = 2,
        to_stderr: bool = False,
    ) -> None:
        """Render borderless key-value rows wrapped cleanly to terminal width."""
        if not rows:
            return
        _, caps, _ = self._select(to_stderr=to_stderr)
        label_w = min(18, max(len(k) for k, _ in rows))
        val_w = max(24, caps.width - indent - label_w - 4)
        pad = " " * indent
        cont_pad = " " * (indent + label_w + 3)
        for key, val in rows:
            wrapped = textwrap.wrap(str(val), width=val_w) or [""]
            key_txt = self.style(f"{key:<{label_w}}", "dim", to_stderr=to_stderr)
            self._write_line(f"{pad}{key_txt} : {wrapped[0]}", to_stderr=to_stderr)
            for extra in wrapped[1:]:
                self._write_line(f"{cont_pad}{extra}", to_stderr=to_stderr)

    def simple_table(
        self,
        headers: Sequence[str],
        rows: Sequence[Sequence[str]],
        *,
        to_stderr: bool = False,
    ) -> None:
        """Render a borderless table with a single thin underline under headers."""
        if not headers:
            return
        _, caps, g = self._select(to_stderr=to_stderr)
        col_count = len(headers)
        widths = [len(h) for h in headers]
        for row in rows:
            for idx in range(min(col_count, len(row))):
                widths[idx] = max(widths[idx], len(str(row[idx])))

        max_total = max(40, caps.width - 2)
        gap = 2
        total_used = sum(widths) + gap * max(0, col_count - 1)
        if total_used > max_total:
            excess = total_used - max_total
            while excess > 0:
                widest = max(range(col_count), key=lambda i: widths[i])
                if widths[widest] <= 8:
                    break
                widths[widest] -= 1
                excess -= 1

        def _fmt_row(cells: Sequence[str], *, header_style: bool = False) -> str:
            parts: list[str] = []
            for idx in range(col_count):
                raw = str(cells[idx]) if idx < len(cells) else ""
                w = widths[idx]
                txt = raw if len(raw) <= w else (raw[: max(1, w - 1)] + "~")
                padded = f"{txt:<{w}}"
                parts.append(
                    self.style(padded, "bold", to_stderr=to_stderr) if header_style else padded
                )
            return (" " * gap).join(parts)

        self._write_line(_fmt_row(headers, header_style=True), to_stderr=to_stderr)
        underline = (" " * gap).join(g.rule * w for w in widths)
        self._write_line(self.style(underline, "dim", to_stderr=to_stderr), to_stderr=to_stderr)
        for row in rows:
            self._write_line(_fmt_row(row), to_stderr=to_stderr)

    def status(self, kind: StatusKind, message: str, *, to_stderr: bool = False) -> None:
        """Print a single status line with semantic symbol and color."""
        _, _, g = self._select(to_stderr=to_stderr)
        role_map: dict[StatusKind, tuple[str, StyleRole]] = {
            "ok": (g.ok, "ok"),
            "warn": (g.warn, "warn"),
            "err": (g.err, "err"),
            "info": (g.active, "brand"),
        }
        glyph, role = role_map[kind]
        badge = self.style(glyph, role, to_stderr=to_stderr)
        self._write_line(f"{badge} {message}", to_stderr=to_stderr)

    def error_box(
        self,
        title: str,
        cause: str,
        solution: str,
        *,
        detail: str | None = None,
    ) -> None:
        """Render a two-part gamer-friendly error block (Penyebab + Solusi) to stderr."""
        _, caps, g = self._select(to_stderr=True)
        head = self.style(f"{g.err} {title}", "err", to_stderr=True)
        self._write_line(head, to_stderr=True)
        wrap_w = max(32, min(caps.width - 14, 72))

        for label, body in (("Penyebab", cause), ("Solusi", solution)):
            lines = textwrap.wrap(body.strip() or "-", width=wrap_w) or ["-"]
            lbl = self.style(f"  {label:<8}:", "bold", to_stderr=True)
            self._write_line(f"{lbl} {lines[0]}", to_stderr=True)
            for cont in lines[1:]:
                self._write_line(f"            {cont}", to_stderr=True)

        if detail:
            self._write_line(self.style("  Rincian :", "dim", to_stderr=True), to_stderr=True)
            for line in detail.rstrip().splitlines():
                self._write_line(f"    {line}", to_stderr=True)

    def quickstart(self, version: str, *, prog: str = "lokarpg") -> None:
        """Show beginner-friendly Quick-Start guide when invoked interactively without args."""
        self.header(version)
        self.rule("Mulai Cepat")
        g = self.glyphs_out
        rec_cmd = self.style(f"{prog} web", "brand")
        self._write_line(f"  {g.active} Paling mudah untuk pemula: ketik {rec_cmd}")
        self._write_line(
            self.style(
                "    Buka tampilan klik di browser, paling mudah tanpa hafal perintah.",
                "dim",
            )
        )
        self._write_line("")
        self._write_line(f"  {g.active} Atau lewat terminal (3 langkah):")
        self.kv_grid(
            [
                ("1. Cek game", f'{prog} scan "D:\\Games\\NamaGame"'),
                ("2. Terjemah", f'{prog} translate "D:\\Games\\NamaGame" --mode free'),
                ("3. Buat patch", f'{prog} export "D:\\Games\\NamaGame"'),
            ],
            indent=4,
        )
        self._write_line("")
        self._write_line(self.style(f"  Lihat semua perintah: {prog} --help", "dim"))

    def non_tty_usage(self, *, prog: str = "lokarpg") -> None:
        """Print concise non-interactive usage to stderr and never block for input."""
        self._write_line(
            f"Penggunaan: {prog} <perintah> [opsi]",
            to_stderr=True,
        )
        self._write_line(
            f"Rekomendasi pemula: {prog} web  |  Bantuan lengkap: {prog} --help",
            to_stderr=True,
        )


class CliProgress:
    """Single-line stderr progress indicator safe for 80-column Windows CMD (zero cursor-up)."""

    def __init__(
        self,
        console: CliConsole,
        *,
        total: int = 0,
        min_interval: float = 0.25,
    ) -> None:
        self.console = console
        self.total = max(0, int(total))
        self.min_interval = max(0.0, min_interval)
        self.completed = 0
        self.cache_hits = 0
        self.current_file = ""
        self.stage_num = 1
        self.stage_label = "Pindai Game"
        self._start_time = time.monotonic()
        self._last_draw = 0.0
        self._last_len = 0
        self._bar_visible = False

    @property
    def is_live(self) -> bool:
        return (
            self.console.err_caps.is_tty and not self.console.no_progress and not self.console.quiet
        )

    def __enter__(self) -> Self:
        self._start_time = time.monotonic()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.clear_bar()

    def set_total(self, total: int, *, completed: int = 0, cache_hits: int = 0) -> None:
        self.total = max(0, int(total))
        self.completed = max(0, int(completed))
        self.cache_hits = max(0, int(cache_hits))

    def start_stage(self, stage_num: int, stage_label: str, *, detail: str = "") -> None:
        """Print permanent milestone header for a stage when moving phases."""
        self.stage_num = stage_num
        self.stage_label = stage_label
        if self.console.quiet:
            return
        self.clear_bar()
        suffix = f" ({detail})" if detail else ""
        self.console.print(f"[{stage_num}/5] {stage_label}{suffix}", to_stderr=True)

    def _clear_line_raw(self) -> None:
        if not self._bar_visible:
            return
        pad = " " * self._last_len
        self.console._write_raw(f"\r{pad}\r", to_stderr=True)
        self._bar_visible = False
        self._last_len = 0

    def clear_bar(self) -> None:
        """Erase the active single-line progress bar cleanly without moving cursor up."""
        if self.is_live:
            self._clear_line_raw()

    def _format_bar_line(self) -> str:
        max_len = min(self.console.err_caps.width - 1, 79)
        total = max(1, self.total)
        done = min(self.completed, total)
        pct = min(100, int((done * 100) / total))
        elapsed = max(0.0, time.monotonic() - self._start_time)
        elapsed_str = format_clock_mmss(elapsed)
        eta_str = "--:--"
        if done > 0 and elapsed >= 0.5:
            remaining = max(0.0, (elapsed / done) * max(0, total - done))
            eta_str = format_clock_mmss(remaining)

        core = (
            f"[{self.stage_num}/5] {self.stage_label} {pct}% ({done}/{total}) "
            f"| {elapsed_str} ETA {eta_str}"
        )
        mem_seg = f" | Memori {self.cache_hits}"
        fname = self.current_file.strip()
        if fname:
            # Keep basename only when path includes folders so 80-col stays clean.
            fname = fname.replace("\\", "/").rsplit("/", 1)[-1]
        file_seg = f" | {fname}" if fname else ""

        full = f"{core}{mem_seg}{file_seg}"
        if len(full) <= max_len:
            return full

        if fname:
            avail = max_len - len(core) - len(mem_seg) - 3
            if avail >= 8:
                short_name = "..." + fname[-(avail - 3) :]
                return f"{core}{mem_seg} | {short_name}"
            avail_no_mem = max_len - len(core) - 3
            if avail_no_mem >= 8:
                short_name = "..." + fname[-(avail_no_mem - 3) :]
                return f"{core} | {short_name}"

        without_file = f"{core}{mem_seg}"
        if len(without_file) <= max_len:
            return without_file
        if len(core) <= max_len:
            return core
        return core[:max_len]

    def _redraw(self, *, force: bool = False) -> None:
        if not self.is_live or self.total <= 0:
            return
        now = time.monotonic()
        if not force and (now - self._last_draw) < self.min_interval:
            return
        line = self._format_bar_line()
        extra_pad = " " * max(0, self._last_len - len(line))
        self.console._write_raw(f"\r{line}{extra_pad}", to_stderr=True)
        self._last_draw = now
        self._last_len = len(line)
        self._bar_visible = True

    def update(
        self,
        *,
        completed: int | None = None,
        delta: int = 0,
        cache_hits: int | None = None,
        current_file: str | None = None,
        force: bool = False,
    ) -> None:
        """Advance progress state and refresh single-line bar on TTY."""
        if completed is not None:
            self.completed = max(0, int(completed))
        elif delta:
            self.completed = max(0, self.completed + int(delta))
        if cache_hits is not None:
            self.cache_hits = max(0, int(cache_hits))
        if current_file is not None:
            self.current_file = current_file
        self._redraw(force=force)

    def notify(self, message: str, *, kind: StatusKind = "warn") -> None:
        """Print a permanent event line above the active bar without terminal scroll spam."""
        if self.console.quiet:
            return
        was_visible = self._bar_visible
        self.clear_bar()
        self.console.status(kind, message, to_stderr=True)
        if was_visible:
            self._redraw(force=True)
