"""Wave 7 v0.4.8 TDD tests: SQLite v3 migration, FTS5 trigram, RapidFuzz 4.0.1, chunking."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import rapidfuzz

from lokarpg.core.cache import SCHEMA_USER_VERSION, TranslationCache, hash_source_text
from lokarpg.core.models import CacheEntry


def _make_entry(
    key: str,
    src: str,
    dst: str,
    *,
    origin: str = "ai_cerdas",
    source_lang: str = "en",
    bucket: str = "DIALOGUE",
) -> CacheEntry:
    return CacheEntry(
        cache_key=key,
        source_hash=hash_source_text(src),
        context_bucket=bucket,  # type: ignore[arg-type]
        speaker_id="Hero",
        mode="ai",
        provider="openai_compat",
        model_id="gpt-6-luna",
        source_text=src,
        translated_text=dst,
        origin=origin,  # type: ignore[arg-type]
        source_lang=source_lang,
    )


def test_w7_rapidfuzz_version_and_sqlite_v2_to_v3_migration(tmp_path: Path) -> None:
    major, minor, *_ = (int(p) for p in rapidfuzz.__version__.split(".")[:3])
    assert (major, minor) >= (4, 0)
    assert SCHEMA_USER_VERSION == 3

    db_path = tmp_path / "legacy_v2.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE translations (
                cache_key TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                context_bucket TEXT NOT NULL,
                speaker_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                source_text TEXT NOT NULL,
                translated_text TEXT NOT NULL,
                origin TEXT NOT NULL CHECK(origin IN ('draft_mt', 'ai_cerdas', 'human_edit')),
                qa_flags TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL,
                source_lang TEXT NOT NULL DEFAULT 'en'
            );
            CREATE INDEX idx_translations_tm
                ON translations (source_hash, context_bucket, origin, source_lang);
            CREATE INDEX idx_translations_human_edits
                ON translations (origin, updated_at)
                WHERE origin = 'human_edit';
            CREATE INDEX idx_translations_non_human
                ON translations (origin, source_hash, context_bucket, translated_text, source_lang)
                WHERE origin != 'human_edit';
            INSERT INTO translations VALUES (
                'k1', 'h1', 'DIALOGUE', 'Hero', 'ai', 'gemini', 'gemini-3.5-flash-lite',
                'Welcome to the dragon castle.', 'Selamat datang di kastil naga.',
                'human_edit', '[]', '2026-12-01T00:00:00Z', 'en'
            );
            PRAGMA user_version = 2;
            """
        )
        conn.commit()
    finally:
        conn.close()

    with TranslationCache(db_path) as cache:
        assert cache.get_pragmas()["user_version"] == 3
        indexes = {
            row[0]
            for row in cache._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            ).fetchall()
        }
        assert "idx_translations_non_human" not in indexes
        assert "idx_translations_human_edits" in indexes

        # Verify FTS5 trigram table rebuilt legacy rows automatically.
        fts_hits = cache.search_tm_fuzzy(
            "dragon castle", source_lang="en", limit=5, score_cutoff=50
        )
        assert len(fts_hits) == 1
        assert fts_hits[0][0].cache_key == "k1"

        # Triggers stay synced on INSERT, UPDATE, and DELETE.
        cache.upsert_translations(
            [_make_entry("k2", "Crystal sword shines bright.", "Pedang kristal bersinar terang.")]
        )
        assert [e.cache_key for e, _ in cache.search_tm_fuzzy("crystal sword")] == ["k2"]

        cache.upsert_translations(
            [_make_entry("k2", "Obsidian shield blocks fire.", "Perisai obsidian menahan api.")]
        )
        assert cache.search_tm_fuzzy("crystal sword") == []
        assert [e.cache_key for e, _ in cache.search_tm_fuzzy("obsidian shield")] == ["k2"]

        cache.delete_translations(["k2"])
        assert cache.search_tm_fuzzy("obsidian shield") == []

    # Fast-open path skips BEGIN IMMEDIATE and DDL when already on v3.
    traced_sql: list[str] = []
    orig_connect = sqlite3.connect

    def _traced_connect(*args, **kwargs):
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(traced_sql.append)
        return c

    with (
        patch("lokarpg.core.cache.sqlite3.connect", side_effect=_traced_connect),
        TranslationCache(db_path) as cache2,
    ):
        assert cache2.get_pragmas()["user_version"] == 3
    joined = "\n".join(traced_sql).upper()
    assert "BEGIN IMMEDIATE" not in joined
    assert "CREATE TABLE" not in joined
    assert "CREATE VIRTUAL TABLE" not in joined
    assert "CREATE INDEX" not in joined


def test_w7_search_tm_fuzzy_short_fallback_fts5_escaping_and_chunking(tmp_path: Path) -> None:
    db_path = tmp_path / "fts_search.db"
    with TranslationCache(db_path) as cache:
        entries = [
            _make_entry("s1", "HP", "HP", bucket="UI_MENU"),
            _make_entry("s2", "Go", "Pergi", bucket="CHOICE"),
            _make_entry("s3", 'He said "Run away!" now.', 'Dia bilang "Lari!" sekarang.'),
            _make_entry("s4", "Ancient emerald amulet", "Jimat zamrud kuno"),
            _make_entry("s5", "Ancient sapphire ring", "Cincin safir kuno"),
        ]
        cache.upsert_translations(entries)

        # < 3 char fallback uses parameterized LIKE (safe against %, _, quotes, SQL injection).
        short_hits = cache.search_tm_fuzzy("HP", limit=5, score_cutoff=50)
        assert any(e.cache_key == "s1" for e, _ in short_hits)
        assert cache.search_tm_fuzzy("'; DROP TABLE translations;--", limit=5) == []
        assert cache.search_tm_fuzzy("%_", limit=5) == []

        # >= 3 char FTS5 trigram handles quotes safely & ranks with RapidFuzz int args.
        q_hits = cache.search_tm_fuzzy('"Run away!"', limit=5, score_cutoff=50)
        assert any(e.cache_key == "s3" for e, _ in q_hits)

        fuzzy_hits = cache.search_tm_fuzzy("emerald amulet", limit=2, score_cutoff=60)
        assert fuzzy_hits
        assert fuzzy_hits[0][0].cache_key == "s4"
        assert fuzzy_hits[0][1] >= 60.0

        # Batch chunking <= 500 params: 1200+ keys never raise OperationalError.
        bulk_entries = [
            _make_entry(f"bk_{i}", f"Bulk line {i}", f"Baris massal {i}") for i in range(1205)
        ]
        cache.upsert_translations(bulk_entries)
        fetched = cache.get_translations_batch([f"bk_{i}" for i in range(1205)])
        assert len(fetched) == 1205
        deleted = cache.delete_translations([f"bk_{i}" for i in range(1205)])
        assert deleted == 1205
