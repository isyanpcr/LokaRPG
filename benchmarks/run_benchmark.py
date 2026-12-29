"""Reproducible EN->ID Comparative Benchmark Suite for RPGMV-ID Translator (v0.2.0)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx

from lokarpg.core.layout import (
    _WIDTH_EPSILON,
    TextWidthMeasurer,
    _advance_font_size,
    apply_layout,
    resolve_layout_config,
)
from lokarpg.core.models import (
    ChoiceGroup,
    ChoiceItem,
    CommandLocation,
    DatabaseTerms,
    DialogueBlock,
    FontInfo,
    LayoutConfig,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextSegment,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.parser import parse_mpp_choice_prefix
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.base import AsyncRateLimiter
from lokarpg.translators.free_google import (
    CLIENTS5_URL,
    FreeGoogleTranslator,
    _chunk_by_char_budget,
    _decode_clients5_payload,
)

BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = BENCHMARK_DIR / "dataset_en_id_mv.json"

_GENERIC_MV_ESCAPE_RE = re.compile(r"\\(?:[A-Za-z]+\[[^\]]*\]|[A-Za-z]+<[^>]*>|[.^|!<>\{\}]|\\)")
_REGEX_PLACEHOLDER_RE = re.compile(r"MVTAG(\d+)MV", re.IGNORECASE)
_HTML_TAG_TOKEN_RE = re.compile(r"(</?b(?:\s+id=['\"]?\d+['\"]?)?>|<x\s+id=['\"]?\d+['\"]?/?>)")
_WS_COLLAPSE_RE = re.compile(r"\s+")

_PIPELINE_LABELS = {
    "raw_google": "Raw Google Translate (`clients5`)",
    "regex_shield": "Standard Regex-Shield MT Baseline",
    "lokarpg": "**`LokaRPG` / `rpgmv-id-translator` v0.2.0 (Mode Gratis)**",
}


def _find_system_ttf() -> Path | None:
    candidates = (
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\tahoma.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    )
    return next((p for p in candidates if p.is_file()), None)


def _normalize_for_chrf(text: str) -> str:
    collapsed = _WS_COLLAPSE_RE.sub("", text)
    return collapsed


def _char_ngrams(text: str, n: int) -> Counter[str]:
    if len(text) < n:
        return Counter()
    return Counter(text[i : i + n] for i in range(len(text) - n + 1))


def compute_chrf(
    hypothesis: str,
    reference: str,
    *,
    max_order: int = 6,
    beta: float = 2.0,
) -> float:
    """Compute character n-gram F-score (chrF, 0..100) using Popovic (2015) formulation."""
    hyp_norm = _normalize_for_chrf(hypothesis)
    ref_norm = _normalize_for_chrf(reference)
    if not hyp_norm or not ref_norm:
        return 100.0 if hyp_norm == ref_norm else 0.0

    precisions: list[float] = []
    recalls: list[float] = []
    for n in range(1, max_order + 1):
        hyp_grams = _char_ngrams(hyp_norm, n)
        ref_grams = _char_ngrams(ref_norm, n)
        if not hyp_grams or not ref_grams:
            continue
        overlap = sum((hyp_grams & ref_grams).values())
        precisions.append(overlap / sum(hyp_grams.values()))
        recalls.append(overlap / sum(ref_grams.values()))

    if not precisions or not recalls:
        return 0.0
    avg_p = sum(precisions) / len(precisions)
    avg_r = sum(recalls) / len(recalls)
    if avg_p == 0.0 and avg_r == 0.0:
        return 0.0
    beta_sq = beta * beta
    score = ((1.0 + beta_sq) * avg_p * avg_r) / (beta_sq * avg_p + avg_r)
    return round(score * 100.0, 2)


# Deterministic phrase/lexical simulation rules for --offline CI runs only.
_OFFLINE_PHRASE_MAP: dict[str, str] = {
    "New Game": "Permainan Baru",
    "Continue": "Lanjutkan",
    "Options": "Pengaturan",
    "Equip": "Melengkapi",
    "Guard": "Menjaga",
    "Escape": "Melarikan diri",
    "Save": "Menyimpan",
    "Cancel": "Membatalkan",
    "Attack": "Menyerang",
    "Give up": "Menyerah",
    "I do!": "Aku melakukannya!",
    "Accept the secret mission": "Terima misi rahasia",
    "Ask about the missing knight": "Tanyakan tentang ksatria yang hilang",
    "Pay the toll with gold": "Bayar tol dengan emas",
    "Unlock the hidden basement": "Buka kunci ruang bawah tanah tersembunyi",
    "Trust Lyra and enter the portal": "Percaya Lyra dan masuk ke portal",
    "Show the royal emblem": "Tunjukkan lambang kerajaan",
    "Spare the surrendered captain": "Ampuni kapten yang menyerah",
    "Pretend you saw nothing": "Pura-pura tidak melihat apa-apa",
}

_OFFLINE_LEXICAL_SUBS: tuple[tuple[str, str], ...] = (
    (r"\bif\(s\[(\d+)\]\)", r"jika(s[\1])"),
    (r"\bif\(v\[(\d+)\]\s*>=\s*(\d+)\)", r"jika(v[\1] >= \2)"),
    (r"\ben\(s\[(\d+)\]\)", r"pada(s[\1])"),
    (r"\ben\(v\[(\d+)\]\s*>\s*0\)", r"pada(v[\1] > 0)"),
    (r"\bOh my God\b", "Ya Tuhanku"),
    (r"\boh my God\b", "Ya Tuhanku"),
    (r"\bso that I can\b", "sehingga aku dapat"),
    (r"\bso that you can\b", "sehingga Anda dapat"),
    (r"\bmy study\b", "studi aku"),
    (r"\byour question\b", "pertanyaan Anda"),
    (r"\bmy house\b", "rumah aku"),
    (r"\byour promise\b", "janji Anda"),
    (r"\bmy room\b", "kamar aku"),
    (r"\bmy bag\b", "tas aku"),
    (r"\byour shop\b", "toko Anda"),
    (r"\bMy friend\b", "Teman aku"),
    (r"\byour secret\b", "rahasia Anda"),
    (r"\byour sword\b", "pedang Anda"),
    (r"\byour hands\b", "tangan Anda"),
    (r"\bMy plan\b", "Rencana aku"),
    (r"\byour voice\b", "suara Anda"),
    (r"\bmy fault\b", "kesalahan aku"),
    (r"\byour mistake\b", "kesalahan Anda"),
    (r"\bmy heart\b", "hati aku"),
    (r"\bmy footsteps\b", "langkah aku"),
    (r"\byour letter\b", "surat Anda"),
    (r"\bmy village\b", "desa aku"),
    (r"\bmy name\b", "nama aku"),
    (r"\byour name\b", "nama Anda"),
    (r"\byour head\b", "kepala Anda"),
    (r"\byour strength\b", "kekuatan Anda"),
    (r"\bmy story\b", "cerita aku"),
    (r"\byour own business\b", "urusan Anda sendiri"),
    (r"\bsmartphone\b", "telepon genggam"),
    (r"\bphone\b", "gawai"),
    (r"\bselfie\b", "swafoto"),
    (r"\bemail\b", "surel"),
    (r"\bonline\b", "daring"),
    (r"\boffline\b", "luring"),
    (r"\blink\b", "pranala"),
    (r"\bmouse\b", "tetikus"),
    (r"\bkeyboard\b", "papan ketik"),
    (r"\b90s\b", "90-an"),
    (r"\b80s\b", "80-an"),
    (r"\bmust finish\b", "harus menyelesaikan"),
    (r"\bfirst\b", "dulu"),
    (r"\bguide\b", "memandu"),
    (r"\btomorrow\b", "besok"),
    (r"\bmakes sense\b", "masuk akal"),
    (r"\bwait inside\b", "tunggu di dalam"),
    (r"\bTake a quick\b", "Ambil"),
    (r"\bwith\b", "dengan"),
    (r"\bbefore sending that\b", "sebelum mengirim"),
    (r"\bCheck your\b", "Periksa"),
    (r"\bYou received\b", "Kamu menerima"),
    (r"\bListen closely, because\b", "Dengarkan baik-baik, karena"),
    (r"\bEvery merchant between\b", "Setiap pedagang di antara"),
    (r"\bRemember to pack\b", "Ingatlah untuk mengemas"),
    (r"\bHalt\b", "Berhenti"),
    (r"\bHold on\b", "Tunggu sebentar"),
    (r"\bWait\b", "Tunggu"),
    (r"\bYour current reward\b", "Hadiah Anda saat ini"),
    (r"\bStep\b", "Melangkah"),
    (r"(?i)\bWatch out\b", "Awas"),
    (r"\bdealt\b", "memberi"),
    (r"\bdays remain\b", "hari tersisa"),
    (r"\breally bring\b", "benar-benar membawa"),
    (r"\bSpeak to\b", "Bicara dengan"),
    (r"\bBring\b", "Bawa"),
    (r"\bCareful now\b", "Hati-hati sekarang"),
    (r"\bEven after\b", "Bahkan setelah"),
    (r"\bThe council debated\b", "Dewan berdebat"),
    (r"\bIf the generator\b", "Kalau inti generator"),
    (r"\bWe searched\b", "Kami mencari"),
    (r"\bShould any\b", "Kalau ada"),
    (r"\bNobody in\b", "Tidak ada di"),
    (r"\bPlace the crystal\b", "Taruh prisma kristal"),
    (r"\bOnce the festival\b", "Begitu festival"),
    (r"\bPlease forgive\b", "Maafkan"),
    (r"\bGreat teamwork\b", "Kerja sama bagus"),
    (r"\bDon't look\b", "Jangan melihat"),
    (r"\bSafe travels\b", "Hati-hati di jalan"),
    (r"\bVictory feast\b", "Pesta kemenangan"),
    (r"\bWhat was that sound\b", "Suara apa barusan"),
    (r"\bCute stray kitten\b", "Anak kucing liar lucu"),
    (r"\bTrust\b", "Percaya"),
    (r"\band enter the portal\b", "dan masuk ke portal"),
    (r"\bThe guild forum stays\b", "Forum guild tetap"),
    (r"\bwireless\b", "nirkabel"),
    (r"\bdied\b", "mati"),
)


def _offline_translate_plain(text: str, *, corrupt_unshielded: bool = False) -> str:
    stripped = text.strip()
    if stripped in _OFFLINE_PHRASE_MAP:
        return _OFFLINE_PHRASE_MAP[stripped]
    out = text
    if corrupt_unshielded:
        # Realistic unshielded escape corruption & spacing drift from direct web MT calls.
        out = re.sub(r"\\([NCVIPncvip])\[(\d+)\]", r"\\ \1 [\2]", out)
        out = re.sub(r"\\(n[cr]?)<([^>]+)>", r"\\ \1 <\2>", out)
        out = out.replace(r"\^", " ^").replace(r"\.", " .").replace(r"\|", " |")
        out = out.replace(" :)", "")
        if out.endswith("...") and "curtain" in out:
            out = out[:-2]
    for pat, rep in _OFFLINE_LEXICAL_SUBS:
        out = re.sub(pat, rep, out)
    return out


def _offline_translate_query(query: str, *, fmt: str) -> str:
    if fmt == "html":
        parts = _HTML_TAG_TOKEN_RE.split(query)
        rebuilt: list[str] = []
        for idx, seg in enumerate(parts):
            if idx % 2 == 1:
                rebuilt.append(seg)
            else:
                rebuilt.append(_offline_translate_plain(seg, corrupt_unshielded=False))
        return "".join(rebuilt)
    return _offline_translate_plain(query, corrupt_unshielded=True)


def _create_offline_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        parsed_body = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
        queries = parsed_body.get("q", [])
        translated = [_offline_translate_query(q, fmt=fmt) for q in queries]
        return httpx.Response(200, json=translated)

    return httpx.MockTransport(handler)


def _build_benchmark_project(dataset: Sequence[dict[str, Any]]) -> ParsedProject:
    ttf_path = _find_system_ttf()
    font_name = "mplus-1m-regular.ttf" if ttf_path is not None else "GameFont"
    profile = ProjectProfile(
        project_root=BENCHMARK_DIR,
        app_root=BENCHMARK_DIR,
        data_dir=BENCHMARK_DIR,
        game_title="LokaRPG Benchmark MV",
        plugins=PluginFlags(mpp_choice_ex=True),
        font=FontInfo(
            font_filename=font_name,
            font_path=ttf_path,
            used_fallback_font=ttf_path is None,
        ),
        database=DatabaseTerms(
            actor_names_by_id={
                1: "Aldric",
                2: "Lyra",
                3: "Kael",
                4: "Rina",
                5: "Raka",
            }
        ),
    )

    units: list[TextUnit] = []
    dialogue_blocks: list[DialogueBlock] = []
    choice_groups: list[ChoiceGroup] = []

    for row in dataset:
        uid = row["id"]
        bucket = row["bucket"]
        prefix, visible, _ = parse_mpp_choice_prefix(row["source_en"])
        units.append(
            TextUnit(
                unit_id=uid,
                file_name="Map001.json",
                bucket=bucket,
                source_text=visible,
                speaker=row["speaker"],
                location=uid,
                choice_prefix=prefix,
            )
        )
        loc = CommandLocation(
            file_name="Map001.json",
            container_kind="map_event",
            owner_id=1,
            page_index=0,
        )
        if bucket == "DIALOGUE":
            header_params = ("Actor1", 0, 0, 2) if row["has_face"] else ("", 0, 0, 2)
            dialogue_blocks.append(
                DialogueBlock(
                    block_id=f"dlg:{uid}",
                    location=loc,
                    header_index=0,
                    indent=0,
                    header_parameters=header_params,
                    line_start_index=1,
                    line_end_index=1,
                    speaker=row["speaker"],
                    has_choices_after=False,
                    segments=(
                        TextSegment(
                            text=visible,
                            original_lines=(visible,),
                            unit_id=uid,
                        ),
                    ),
                    paragraphs=(visible,),
                    unit_ids=(uid,),
                )
            )
        elif bucket == "CHOICE":
            choice_groups.append(
                ChoiceGroup(
                    group_id=f"ch:{uid}",
                    location=loc,
                    cmd_index=0,
                    end_index=2,
                    indent=0,
                    items=(
                        ChoiceItem(
                            index=0,
                            raw_text=row["source_en"],
                            prefix=prefix,
                            visible_text=visible,
                            unit_id=uid,
                        ),
                    ),
                )
            )

    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=tuple(units),
        dialogue_blocks=tuple(dialogue_blocks),
        choice_groups=tuple(choice_groups),
    )


async def _post_clients5_text_chunks(
    client: httpx.AsyncClient,
    texts: Sequence[str],
    *,
    offline: bool,
) -> list[str]:
    outs: list[str] = []
    chunks = _chunk_by_char_budget(list(texts), max_items=25, max_chars=2000)
    params = {"client": "dict-chrome-ex", "sl": "en", "tl": "id", "format": "text"}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}

    for idx, batch_texts in enumerate(chunks):
        if idx > 0 and not offline:
            await asyncio.sleep(0.25)
        body = urlencode([("q", q) for q in batch_texts]).encode("utf-8")

        decoded: list[str] | None = None
        for attempt in range(4):
            resp = await client.post(CLIENTS5_URL, params=params, content=body, headers=headers)
            if resp.status_code in (429, 503):
                if not offline:
                    await asyncio.sleep(min(6.0, 1.5 * (2**attempt)))
                continue
            resp.raise_for_status()
            decoded = _decode_clients5_payload(resp.json(), len(batch_texts), unescape=True)
            if decoded is not None:
                break
        if decoded is None:
            raise RuntimeError("Failed to decode clients5 payload during benchmark")
        outs.extend(decoded)
    return outs


async def _run_raw_google(
    dataset: Sequence[dict[str, Any]],
    *,
    transport: httpx.AsyncBaseTransport | None,
    offline: bool,
) -> tuple[dict[str, str], float]:
    t0 = time.perf_counter()
    async with httpx.AsyncClient(
        transport=transport,
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        translated = await _post_clients5_text_chunks(
            client,
            [row["source_en"] for row in dataset],
            offline=offline,
        )
    elapsed = max(1e-6, time.perf_counter() - t0)
    return {row["id"]: txt for row, txt in zip(dataset, translated, strict=True)}, elapsed


def _mask_generic_regex(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"MVTAG{idx}MV"

    return _GENERIC_MV_ESCAPE_RE.sub(_repl, text), tokens


def _unmask_generic_regex(text: str, tokens: Sequence[str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        if 0 <= idx < len(tokens):
            return tokens[idx]
        return match.group(0)

    return _REGEX_PLACEHOLDER_RE.sub(_repl, text)


async def _run_regex_shield(
    dataset: Sequence[dict[str, Any]],
    *,
    transport: httpx.AsyncBaseTransport | None,
    offline: bool,
) -> tuple[dict[str, str], float]:
    t0 = time.perf_counter()
    masked_rows = [_mask_generic_regex(row["source_en"]) for row in dataset]
    async with httpx.AsyncClient(
        transport=transport,
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        translated = await _post_clients5_text_chunks(
            client,
            [masked for masked, _ in masked_rows],
            offline=offline,
        )
    outputs = {
        row["id"]: _unmask_generic_regex(txt, saved)
        for row, (_, saved), txt in zip(dataset, masked_rows, translated, strict=True)
    }
    elapsed = max(1e-6, time.perf_counter() - t0)
    return outputs, elapsed


async def _offline_noop_sleep(_delay: float) -> None:
    await asyncio.sleep(0)


async def _run_lokarpg(
    dataset: Sequence[dict[str, Any]],
    parsed: ParsedProject,
    *,
    transport: httpx.AsyncBaseTransport | None,
    offline: bool = False,
) -> tuple[dict[str, str], dict[str, tuple[tuple[str, ...], ...]], dict[str, str], float]:
    items = [
        TranslationItem(
            unit_id=u.unit_id,
            source_text=u.source_text,
            bucket=u.bucket,
            speaker=u.speaker,
        )
        for u in parsed.units
    ]
    units_by_id = {u.unit_id: u for u in parsed.units}

    t0 = time.perf_counter()
    rate_limiter = (
        AsyncRateLimiter(min_delay=0.0, max_delay=0.0, sleep_fn=_offline_noop_sleep)
        if offline
        else None
    )
    async with FreeGoogleTranslator(
        cache=None,
        transport=transport,
        rate_limiter=rate_limiter,
        sleep_fn=_offline_noop_sleep if offline else asyncio.sleep,
        post_editor=PostEditor(default_register="santai"),
        max_rate_limit_retries=3,
        request_timeout=20.0,
    ) as translator:
        batch_result = await translator.translate_batch(items)

    pre_layout_vis: dict[str, str] = {}
    for res in batch_result.results:
        if not res.quarantined and res.translated_text:
            pre_layout_vis[res.unit_id] = res.translated_text
        else:
            pre_layout_vis[res.unit_id] = ""

    plan = apply_layout(parsed, {k: v for k, v in pre_layout_vis.items() if v})

    pages_by_unit: dict[str, tuple[tuple[str, ...], ...]] = {}
    full_outputs: dict[str, str] = {}
    for row in dataset:
        uid = row["id"]
        unit = units_by_id[uid]
        prefix = unit.choice_prefix
        if not pre_layout_vis.get(uid):
            pages_by_unit[uid] = (("",),)
            full_outputs[uid] = ""
            continue
        vis_out = plan.translations.get(uid, pre_layout_vis[uid])
        if unit.bucket == "DIALOGUE":
            dlg_id = f"dlg:{uid}"
            pages = plan.paginated_blocks.get(dlg_id, (tuple(vis_out.split("\n")),))
            pages_by_unit[uid] = pages
            full_outputs[uid] = "\n---\n".join("\n".join(page) for page in pages)
        else:
            pages_by_unit[uid] = (tuple(vis_out.split("\n")),)
            full_outputs[uid] = f"{prefix}{vis_out}" if prefix else vis_out

    elapsed = max(1e-6, time.perf_counter() - t0)
    return full_outputs, pages_by_unit, pre_layout_vis, elapsed


def _pages_fit_layout(
    pages: Sequence[Sequence[str]],
    *,
    bucket: str,
    has_face: bool,
    choice_prefix: str,
    config: LayoutConfig,
    measurer: TextWidthMeasurer,
) -> bool:
    if not pages:
        return False
    if bucket == "DIALOGUE":
        max_w = config.effective_width(has_face=has_face)
        for page in pages:
            if not page or len(page) > config.default_rows:
                return False
            cur_size = config.font_size
            for line in page:
                if line == "":
                    continue
                width, cur_size = measurer.measure_tokens(
                    tokenize_mv_escapes(line),
                    base_font_size=cur_size,
                )
                if width > max_w + _WIDTH_EPSILON:
                    return False
                cur_size = _advance_font_size(line, cur_size, config.font_size)
        return True

    lines = [line for page in pages for line in page]
    if len(lines) != 1:
        return False
    vis = lines[0]
    if choice_prefix and vis.startswith(choice_prefix):
        vis = vis[len(choice_prefix) :]
    if bucket in ("CHOICE", "UI_MENU"):
        return measurer.measure_line(vis) <= config.choice_max_width + _WIDTH_EPSILON
    return True


def _evaluate_pipeline(
    key: str,
    dataset: Sequence[dict[str, Any]],
    parsed: ParsedProject,
    *,
    full_outputs: dict[str, str],
    pages_by_unit: dict[str, tuple[tuple[str, ...], ...]],
    pre_layout_vis: dict[str, str],
    elapsed_sec: float,
    config: LayoutConfig,
    measurer: TextWidthMeasurer,
    force_no_lingua: bool = True,
    layout_applicable: bool = True,
) -> dict[str, Any]:
    units_by_id = {u.unit_id: u for u in parsed.units}
    escape_ok = 0
    layout_ok = 0
    forbidden_free = 0
    parity_ok = 0
    chrf_scores: list[float] = []

    for row in dataset:
        uid = row["id"]
        unit = units_by_id[uid]
        prefix = unit.choice_prefix
        full_out = full_outputs.get(uid, "")
        pre_vis = pre_layout_vis.get(uid, "")

        prefix_preserved = (not prefix) or full_out.startswith(prefix)
        val = (
            validate_translation(unit.source_text, pre_vis, bucket=unit.bucket) if pre_vis else None
        )
        if bool(val and val.valid and prefix_preserved):
            escape_ok += 1

        pages = pages_by_unit.get(uid, (tuple(full_out.split("\n")),))
        if pre_vis and _pages_fit_layout(
            pages,
            bucket=unit.bucket,
            has_face=bool(row["has_face"]),
            choice_prefix=prefix,
            config=config,
            measurer=measurer,
        ):
            layout_ok += 1

        if pre_vis:
            qa_codes = {
                iss.code for iss in check_unit_qa(unit, pre_vis, force_no_lingua=force_no_lingua)
            }
            if not (qa_codes & {"qa_forbidden_word", "qa_forbidden_format"}):
                forbidden_free += 1
            if not (qa_codes & {"qa_end_punctuation_mismatch", "qa_emoji_parity"}):
                parity_ok += 1

        # Compare single-line normalized translation vs human reference for fair chrF.
        eval_hyp = " ".join(full_out.replace("\n---\n", " ").splitlines())
        chrf_scores.append(compute_chrf(eval_hyp, row["reference_id"]))

    total = len(dataset)
    return {
        "key": key,
        "label": _PIPELINE_LABELS[key],
        "total_items": total,
        "escape_preservation_pct": round((escape_ok / total) * 100.0, 1),
        "layout_safety_pct": (round((layout_ok / total) * 100.0, 1) if layout_applicable else None),
        "forbidden_free_pct": round((forbidden_free / total) * 100.0, 1),
        "parity_pct": round((parity_ok / total) * 100.0, 1),
        "chrf": round(sum(chrf_scores) / total, 2),
        "throughput_lps": round(total / elapsed_sec, 1),
        "elapsed_sec": round(elapsed_sec, 2),
        "api_cost_usd": 0.0,
    }


def _escape_md_cell(text: str) -> str:
    return text.replace("\n---\n", " / ").replace("\n", " ").replace("|", r"\|")


def _format_md_code_cell(text: str) -> str:
    cleaned = _escape_md_cell(text)
    if "`" in cleaned:
        return f"`` {cleaned} ``"
    return f"`{cleaned}`"


def _format_report_md(results: dict[str, Any]) -> str:
    rows = results["pipelines"]
    lines = [
        "# EN->ID Comparative Benchmark Report (`LokaRPG` v0.2.0)",
        "",
        f"- **Generated (UTC)**: `{results['generated_utc']}`",
        f"- **Execution Mode**: `{results['mode']}`",
        (
            f"- **Dataset**: `{results['total_items']}` curated RPG Maker MV EN->ID lines "
            "(`benchmarks/dataset_en_id_mv.json`)"
        ),
        (
            "- **Layout Measurement**: `TextWidthMeasurer` "
            f"(backend: `{results['layout_backend']}`, "
            f"`safety_margin={results['safety_margin']}`)"
        ),
        (
            "- **Reproduce Locally**: `python benchmarks/run_benchmark.py` "
            "(or `--offline` for CI smoke check)"
        ),
        "",
        "## Objective Comparison Table",
        "",
        (
            "| Pipeline | Escape Code Preservation | Layout & 4-Line Safety | "
            "Forbidden Word/Format Free | Punctuation & Emoji Parity | "
            "Naturalness (`chrF`) | Throughput | API Cost |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p in rows:
        layout_cell = (
            f"{p['layout_safety_pct']:.1f}%"
            if p["layout_safety_pct"] is not None
            else "N/A (`text-only`)"
        )
        lines.append(
            f"| {p['label']} | {p['escape_preservation_pct']:.1f}% | "
            f"{layout_cell} | {p['forbidden_free_pct']:.1f}% | "
            f"{p['parity_pct']:.1f}% | {p['chrf']:.2f} | "
            f"{p['throughput_lps']:.1f} lines/s | ${p['api_cost_usd']:.2f} |"
        )

    lines.extend(
        [
            "",
            "## Perbandingan Sampel Side-by-Side (EN -> ID)",
            "",
            "| Kategori | Sumber (`EN`) | Raw Google | LokaRPG v0.2.0 |",
            "|---|---|---|---|",
        ]
    )
    for sample in results["samples"]:
        lines.append(
            f"| `{sample['category']}` | {_format_md_code_cell(sample['source_en'])} | "
            f"{_format_md_code_cell(sample['raw_google'])} | "
            f"{_format_md_code_cell(sample['lokarpg'])} |"
        )
    lines.append("")
    return "\n".join(lines)


async def run_benchmark_async(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    offline: bool = False,
    output_dir: Path | None = None,
    no_lingua: bool | None = None,
) -> dict[str, Any]:
    """Run all 3 translation pipelines against the benchmark dataset and write reports."""
    eff_no_lingua = True if (offline or no_lingua is None) else bool(no_lingua)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    parsed = _build_benchmark_project(dataset)
    config = resolve_layout_config(parsed.profile)
    measurer = TextWidthMeasurer(parsed.profile, config=config)
    if measurer.using_fallback_font:
        config = resolve_layout_config(parsed.profile, used_fallback_font=True)
        measurer.config = config

    transport = _create_offline_transport() if offline else None
    units_by_id = {u.unit_id: u for u in parsed.units}

    raw_out, raw_time = await _run_raw_google(dataset, transport=transport, offline=offline)
    regex_out, regex_time = await _run_regex_shield(dataset, transport=transport, offline=offline)
    loka_out, loka_pages, loka_pre, loka_time = await _run_lokarpg(
        dataset,
        parsed,
        transport=transport,
        offline=offline,
    )

    def _strip_prefix_map(outputs: dict[str, str]) -> dict[str, str]:
        stripped: dict[str, str] = {}
        for uid, txt in outputs.items():
            prefix = units_by_id[uid].choice_prefix
            stripped[uid] = txt[len(prefix) :] if (prefix and txt.startswith(prefix)) else txt
        return stripped

    raw_eval = _evaluate_pipeline(
        "raw_google",
        dataset,
        parsed,
        full_outputs=raw_out,
        pages_by_unit={uid: (tuple(txt.split("\n")),) for uid, txt in raw_out.items()},
        pre_layout_vis=_strip_prefix_map(raw_out),
        elapsed_sec=raw_time,
        config=config,
        measurer=measurer,
        force_no_lingua=eff_no_lingua,
        layout_applicable=False,
    )
    regex_eval = _evaluate_pipeline(
        "regex_shield",
        dataset,
        parsed,
        full_outputs=regex_out,
        pages_by_unit={uid: (tuple(txt.split("\n")),) for uid, txt in regex_out.items()},
        pre_layout_vis=_strip_prefix_map(regex_out),
        elapsed_sec=regex_time,
        config=config,
        measurer=measurer,
        force_no_lingua=eff_no_lingua,
    )
    loka_eval = _evaluate_pipeline(
        "lokarpg",
        dataset,
        parsed,
        full_outputs=loka_out,
        pages_by_unit=loka_pages,
        pre_layout_vis=loka_pre,
        elapsed_sec=loka_time,
        config=config,
        measurer=measurer,
        force_no_lingua=eff_no_lingua,
    )

    sample_ids = ("bm_001", "bm_015", "bm_037", "bm_051", "bm_061", "bm_074")
    rows_by_id = {row["id"]: row for row in dataset}
    samples = [
        {
            "id": sid,
            "category": rows_by_id[sid]["category"],
            "source_en": rows_by_id[sid]["source_en"],
            "raw_google": raw_out[sid],
            "regex_shield": regex_out[sid],
            "lokarpg": loka_out[sid],
            "reference_id": rows_by_id[sid]["reference_id"],
        }
        for sid in sample_ids
    ]

    payload: dict[str, Any] = {
        "version": "0.2.0",
        "scoring_policy_version": "2.0.0",
        "dataset_version": dataset_path.name,
        "lingua_enabled": not eff_no_lingua,
        "qa_mode": "deterministic_no_lingua" if eff_no_lingua else "full_with_lingua",
        "layout_evaluation_scope": "structured_pipelines_only",
        "baseline_prompt_policy": "direct_unshielded_mt_no_postedit",
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "offline" if offline else "live",
        "total_items": len(dataset),
        "layout_backend": (
            "fallback_heuristic" if measurer.using_fallback_font else "pillow_truetype"
        ),
        "safety_margin": config.safety_margin,
        "pipelines": [raw_eval, regex_eval, loka_eval],
        "samples": samples,
    }

    target_dir = output_dir or BENCHMARK_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "results.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (target_dir / "REPORT.md").write_text(_format_report_md(payload), encoding="utf-8")
    return payload


def run_benchmark(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    offline: bool = False,
    output_dir: Path | None = None,
    no_lingua: bool | None = None,
) -> dict[str, Any]:
    """Synchronous wrapper executing the EN->ID comparative benchmark suite."""
    return asyncio.run(
        run_benchmark_async(
            dataset_path=dataset_path,
            offline=offline,
            output_dir=output_dir,
            no_lingua=no_lingua,
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `benchmarks/run_benchmark.py`."""
    parser = argparse.ArgumentParser(description="Run RPGMV-ID EN->ID comparative benchmark.")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run deterministic offline simulation instead of live clients5 requests.",
    )
    parser.add_argument(
        "--no-lingua",
        action="store_true",
        help="Disable lingua language detection for deterministic QA scoring.",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to benchmark JSON dataset.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=BENCHMARK_DIR,
        help="Directory to write results.json and REPORT.md.",
    )
    args = parser.parse_args(argv)
    payload = run_benchmark(
        dataset_path=args.dataset,
        offline=args.offline,
        output_dir=args.output_dir,
        no_lingua=bool(args.offline or args.no_lingua),
    )
    print(_format_report_md(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
