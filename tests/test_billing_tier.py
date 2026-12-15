from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from lokarpg.cli import build_parser
from lokarpg.cli import main as cli_main
from lokarpg.core import models as core_models
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import GameStyleProfile, JobSnapshot
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    get_provider_catalog_payload,
    is_paid_tier_config,
)
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)

    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())

    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def test_models_billing_tier_type_and_job_snapshot_default() -> None:
    assert hasattr(core_models, "BillingTier")
    snap_default = JobSnapshot(
        job_id="job-1",
        scan_id="scan-1",
        mode="ai",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        status="queued",
    )
    assert snap_default.billing_tier == "free"
    assert snap_default.model_dump()["billing_tier"] == "free"

    snap_paid = JobSnapshot(
        job_id="job-2",
        scan_id="scan-1",
        mode="ai",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="paid",  # type: ignore[call-arg]
        status="running",
    )
    assert snap_paid.billing_tier == "paid"

    with pytest.raises(ValidationError):
        JobSnapshot(
            job_id="job-bad",
            scan_id="scan-1",
            mode="ai",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            billing_tier="enterprise",  # type: ignore[arg-type,call-arg]
            status="queued",
        )


def test_is_paid_tier_config_with_billing_tier() -> None:
    assert is_paid_tier_config("gemini", "gemini-3.5-flash-lite") is False
    assert is_paid_tier_config("gemini", "gemini-3.5-flash-lite", billing_tier="free") is False
    assert is_paid_tier_config("gemini", "gemini-3.5-flash-lite", billing_tier="paid") is True

    assert is_paid_tier_config("deepseek", "deepseek-chat", billing_tier="free") is True
    assert is_paid_tier_config("mistral", "mistral-small-latest", billing_tier="free") is True
    assert is_paid_tier_config("openai_compat", "gpt-6-luna", billing_tier="free") is True
    assert is_paid_tier_config("openrouter", "qwen/qwen3-32b", billing_tier="free") is True
    assert is_paid_tier_config("openrouter", "openrouter/free", billing_tier="paid") is False
    assert (
        is_paid_tier_config("openrouter", "qwen/qwen3-235b-a22b:free", billing_tier="paid") is False
    )
    assert is_paid_tier_config("groq", "openai/gpt-oss-20b", billing_tier="paid") is False
    assert is_paid_tier_config("ollama", "gemma4:12b", billing_tier="paid") is False


def test_ai_provider_config_billing_tier_limits_and_safe_config() -> None:
    free_cfg = AIProviderConfig(provider="gemini", model_id="gemini-3.5-flash-lite")
    assert free_cfg.billing_tier == "free"
    assert free_cfg.resolved_rpm_limit() == 12
    assert free_cfg.resolved_tpm_limit() == 200_000
    assert free_cfg.resolved_concurrency() == 3
    assert free_cfg.to_safe_config()["billing_tier"] == "free"

    paid_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="paid",
    )
    assert paid_cfg.billing_tier == "paid"
    assert paid_cfg.resolved_rpm_limit() == 150
    assert paid_cfg.resolved_tpm_limit() == 2_000_000
    assert paid_cfg.resolved_concurrency() == 6
    assert paid_cfg.to_safe_config()["billing_tier"] == "paid"

    override_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="paid",
        rpm_limit=90,
        tpm_limit=1_000_000,
        concurrency=4,
    )
    assert override_cfg.resolved_rpm_limit() == 90
    assert override_cfg.resolved_tpm_limit() == 1_000_000
    assert override_cfg.resolved_concurrency() == 4

    unlimited_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        billing_tier="paid",
        rpm_limit=0,
        tpm_limit=0,
    )
    assert unlimited_cfg.resolved_rpm_limit() is None
    assert unlimited_cfg.resolved_tpm_limit() is None

    with pytest.raises(ValidationError):
        AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            billing_tier="invalid",  # type: ignore[arg-type]
        )

    catalog = get_provider_catalog_payload()
    assert catalog["providers"]["gemini"]["default_model"] == "gemini-3.5-flash-lite"


def test_ai_client_gemini_paid_burst_and_adaptive_429_throttle() -> None:
    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    seen_429 = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal seen_429
        seen_429 += 1
        if seen_429 == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, text="Too Many Requests")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Oke."}]}}]},
        )

    async def exercise() -> tuple[list[float], float | None, float]:
        free_cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFreeBurstTestKey12345"),
            billing_tier="free",
        )
        async with AIClient(
            free_cfg,
            transport=httpx.MockTransport(handler_429),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as free_client:
            assert free_client.rate_limiter._semaphore._value == 3
            assert free_client.pacer.rpm == pytest.approx(12.0)
            assert free_client.pacer.tpm == pytest.approx(200_000.0)
            assert free_client.pacer._rpm_capacity == pytest.approx(1.0)

        paid_cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaPaidBurstTestKey12345"),
            billing_tier="paid",
        )
        async with AIClient(
            paid_cfg,
            transport=httpx.MockTransport(handler_429),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            assert client.rate_limiter._semaphore._value == 6
            assert client.pacer.rpm == pytest.approx(150.0)
            assert client.pacer.tpm == pytest.approx(2_000_000.0)
            assert client.pacer._rpm_capacity == pytest.approx(6.0)

            for _ in range(6):
                await client.pacer.acquire(100)
            assert sleeps == []
            await client.pacer.acquire(100)
            burst_sleeps = list(sleeps)
            assert len(burst_sleeps) == 1
            assert burst_sleeps[0] == pytest.approx(60.0 / 150.0, abs=0.01)

            result = await client.complete(
                system_prompt="s",
                user_prompt="u",
                stage="translator",
            )
            assert result.text == "Oke."
            return burst_sleeps, client.pacer.rpm, client.pacer._rpm_capacity

    burst_sleeps, post_rpm, post_cap = asyncio.run(exercise())
    assert len(burst_sleeps) == 1
    assert post_rpm == pytest.approx(75.0)
    assert post_cap == pytest.approx(1.0)


def test_cli_billing_tier_flag_execution_and_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = build_parser()
    parsed_default = parser.parse_args(["translate", "game", "--mode", "ai"])
    assert parsed_default.billing_tier is None

    parsed_paid = parser.parse_args(["translate", "game", "--mode", "ai", "--billing-tier", "paid"])
    assert parsed_paid.billing_tier == "paid"

    parsed_free = parser.parse_args(
        ["translate", "game", "--mode", "hybrid", "--billing-tier", "free"]
    )
    assert parsed_free.billing_tier == "free"

    with pytest.raises(SystemExit):
        parser.parse_args(["translate", "game", "--mode", "ai", "--billing-tier", "ultra"])

    game_root = _copy_fixture_game(tmp_path / "cli_billing_game")
    db_path = tmp_path / "billing.db"
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaCliBillingKey12345")

    seen_configs: list[AIProviderConfig] = []
    from lokarpg.translators.ai_translator import AITranslator

    orig_init = AITranslator.__init__

    def spy_init(self: AITranslator, config: AIProviderConfig, *args: Any, **kwargs: Any) -> None:
        seen_configs.append(config)
        orig_init(self, config, *args, **kwargs)

    monkeypatch.setattr(AITranslator, "__init__", spy_init)

    phase = {"fail_402": True}

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        if phase["fail_402"]:
            return httpx.Response(402, json={"error": {"message": "Payment required"}})
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    rc_pause = cli_main(
        [
            "translate",
            str(game_root),
            "--mode",
            "ai",
            "--provider",
            "gemini",
            "--billing-tier",
            "paid",
            "--db",
            str(db_path),
        ],
        transport=httpx.MockTransport(gemini_handler),
    )
    assert rc_pause == 1
    assert seen_configs[-1].billing_tier == "paid"

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_root)
        assert job is not None
        assert job.status == "paused"
        assert json.loads(job.config_json)["billing_tier"] == "paid"
        job_id = job.job_id

    # Resuming without --billing-tier must inherit "paid" from saved job config_json.
    phase["fail_402"] = False
    rc_resume = cli_main(
        [
            "translate",
            str(game_root),
            "--resume",
            job_id,
            "--db",
            str(db_path),
        ],
        transport=httpx.MockTransport(gemini_handler),
    )
    assert rc_resume == 0
    assert seen_configs[-1].billing_tier == "paid"

    with TranslationCache(db_path) as cache:
        done_job = cache.get_job(job_id)
        assert done_job is not None
        assert done_job.status == "completed"
        assert json.loads(done_job.config_json)["billing_tier"] == "paid"

    # Explicit --billing-tier free on resume overrides previously stored paid tier.
    db_override = tmp_path / "billing_override.db"
    phase["fail_402"] = True
    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "ai",
                "--provider",
                "gemini",
                "--billing-tier",
                "paid",
                "--db",
                str(db_override),
            ],
            transport=httpx.MockTransport(gemini_handler),
        )
        == 1
    )
    with TranslationCache(db_override) as cache:
        ovr_job = cache.get_latest_job_for_project(game_root)
        assert ovr_job is not None
        ovr_job_id = ovr_job.job_id

    phase["fail_402"] = False
    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--resume",
                ovr_job_id,
                "--billing-tier",
                "free",
                "--db",
                str(db_override),
            ],
            transport=httpx.MockTransport(gemini_handler),
        )
        == 0
    )
    assert seen_configs[-1].billing_tier == "free"
    with TranslationCache(db_override) as cache:
        ovr_done = cache.get_job(ovr_job_id)
        assert ovr_done is not None
        assert json.loads(ovr_done.config_json)["billing_tier"] == "free"


@pytest.mark.anyio
async def test_server_billing_tier_schema_and_wiring() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeManager:
        def __init__(self) -> None:
            self.credential_store = CredentialStore(environ={})
            self.is_shutting_down = False

        def request_shutdown(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

        async def run_profiler(self, **kwargs: Any) -> GameStyleProfile:
            calls.append(("run_profiler", kwargs))
            return GameStyleProfile(genre_and_tone="Fantasi")

        async def start_job(self, **kwargs: Any) -> JobSnapshot:
            calls.append(("start_job", kwargs))
            return JobSnapshot(
                job_id="job-fake-1",
                scan_id=kwargs["scan_id"],
                mode=kwargs["mode"],
                provider=kwargs["provider"],
                model_id=kwargs.get("model_id") or "gemini-3.5-flash-lite",
                billing_tier=kwargs.get("billing_tier", "free"),
                status="queued",
            )

        def resume_job(self, job_id: str, **kwargs: Any) -> JobSnapshot:
            calls.append(("resume_job", {"job_id": job_id, **kwargs}))
            return JobSnapshot(
                job_id=job_id,
                scan_id="scan-1",
                mode=kwargs.get("mode") or "ai",
                provider=kwargs.get("provider") or "gemini",
                model_id=kwargs.get("model_id") or "gemini-3.5-flash-lite",
                billing_tier=kwargs.get("billing_tier") or "free",
                status="running",
            )

    app = create_app(
        port=18470,
        session_token="bill-tok",
        credential_store=CredentialStore(environ={}),
        job_manager=_FakeManager(),  # type: ignore[arg-type]
    )
    headers = {"X-Local-Token": "bill-tok", "Origin": "http://127.0.0.1:18470"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        prof_paid = await client.post(
            "/api/profile",
            headers=headers,
            json={"scan_id": "scan-1", "provider": "gemini", "billing_tier": "paid"},
        )
        assert prof_paid.status_code == 200
        assert calls[-1] == (
            "run_profiler",
            {
                "scan_id": "scan-1",
                "provider": "gemini",
                "model_id": None,
                "base_url": None,
                "billing_tier": "paid",
            },
        )

        prof_default = await client.post(
            "/api/profile",
            headers=headers,
            json={"scan_id": "scan-1", "provider": "gemini"},
        )
        assert prof_default.status_code == 200
        assert calls[-1][1]["billing_tier"] == "free"

        job_paid = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": "scan-1",
                "mode": "ai",
                "provider": "gemini",
                "billing_tier": "paid",
            },
        )
        assert job_paid.status_code == 200
        assert job_paid.json()["billing_tier"] == "paid"
        assert calls[-1][0] == "start_job"
        assert calls[-1][1]["billing_tier"] == "paid"

        job_bad = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": "scan-1",
                "mode": "ai",
                "provider": "gemini",
                "billing_tier": "ultra",
            },
        )
        assert job_bad.status_code == 422

        res_paid = await client.post(
            "/api/jobs/job-fake-1/resume",
            headers=headers,
            json={"mode": "hybrid", "provider": "gemini", "billing_tier": "paid"},
        )
        assert res_paid.status_code == 200
        assert res_paid.json()["billing_tier"] == "paid"
        assert calls[-1] == (
            "resume_job",
            {
                "job_id": "job-fake-1",
                "mode": "hybrid",
                "provider": "gemini",
                "model_id": None,
                "base_url": None,
                "billing_tier": "paid",
                "register": None,
            },
        )

        res_omit = await client.post(
            "/api/jobs/job-fake-1/resume",
            headers=headers,
            json={"mode": "ai"},
        )
        assert res_omit.status_code == 200
        assert calls[-1][1]["billing_tier"] is None

        res_empty = await client.post("/api/jobs/job-fake-1/resume", headers=headers)
        assert res_empty.status_code == 200
        assert calls[-1] == ("resume_job", {"job_id": "job-fake-1"})


def test_gemma4_tpm_limit_recommended_batch_sizing_and_rpd_limit() -> None:
    from lokarpg.translators.ai_client import recommended_batch_sizing, resolved_rpd_limit

    gemma_cfg = AIProviderConfig(provider="gemini", model_id="gemma-4-31b-it")
    assert gemma_cfg.resolved_tpm_limit() == 16_000
    gemma_paid_cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemma-4-26b-a4b-it",
        billing_tier="paid",
    )
    assert gemma_paid_cfg.resolved_tpm_limit() == 16_000
    assert (
        AIProviderConfig(
            provider="gemini",
            model_id="gemma-4-31b-it",
            tpm_limit=32_000,
        ).resolved_tpm_limit()
        == 32_000
    )

    flash_free = recommended_batch_sizing(
        AIProviderConfig(provider="gemini", model_id="gemini-3.5-flash-lite", billing_tier="free")
    )
    assert (
        flash_free.max_batch_items,
        flash_free.max_batch_tokens,
        flash_free.micro_scene_max_items,
        flash_free.ai_chunk_items,
    ) == (35, 4000, 35, 175)

    flash_paid = recommended_batch_sizing(
        AIProviderConfig(provider="gemini", model_id="gemini-3.5-flash-lite", billing_tier="paid")
    )
    assert (
        flash_paid.max_batch_items,
        flash_paid.max_batch_tokens,
        flash_paid.micro_scene_max_items,
        flash_paid.ai_chunk_items,
    ) == (35, 4000, 35, 175)

    for conservative_cfg in (
        gemma_cfg,
        AIProviderConfig(provider="openrouter", model_id="google/gemma-4-31b-it:free"),
        AIProviderConfig(provider="groq", model_id="openai/gpt-oss-20b"),
        AIProviderConfig(provider="ollama", model_id="gemma4:12b"),
    ):
        prof = recommended_batch_sizing(conservative_cfg)
        assert (
            prof.max_batch_items,
            prof.max_batch_tokens,
            prof.micro_scene_max_items,
            prof.ai_chunk_items,
        ) == (20, 2000, 15, 160)

    for cloud_cfg in (
        AIProviderConfig(provider="deepseek", model_id="deepseek-chat"),
        AIProviderConfig(provider="openrouter", model_id="openrouter/free"),
        AIProviderConfig(provider="openai_compat", model_id="gpt-6-luna"),
        AIProviderConfig(provider="mistral", model_id="mistral-small-latest"),
    ):
        prof = recommended_batch_sizing(cloud_cfg)
        assert (
            prof.max_batch_items,
            prof.max_batch_tokens,
            prof.micro_scene_max_items,
            prof.ai_chunk_items,
        ) == (30, 3500, 30, 160)

    assert (
        resolved_rpd_limit(
            AIProviderConfig(
                provider="gemini", model_id="gemini-3.5-flash-lite", billing_tier="free"
            )
        )
        == 500
    )
    assert (
        resolved_rpd_limit(
            AIProviderConfig(
                provider="gemini", model_id="gemini-3.1-flash-lite", billing_tier="free"
            )
        )
        == 500
    )
    assert (
        resolved_rpd_limit(
            AIProviderConfig(provider="gemini", model_id="gemini-3.6-flash", billing_tier="free")
        )
        == 20
    )
    assert (
        resolved_rpd_limit(
            AIProviderConfig(provider="gemini", model_id="gemini-3.8-flash", billing_tier="free")
        )
        == 20
    )
    assert resolved_rpd_limit(gemma_cfg) == 14400
    assert (
        resolved_rpd_limit(
            AIProviderConfig(provider="groq", model_id="openai/gpt-oss-20b", billing_tier="free")
        )
        == 1000
    )
    assert (
        resolved_rpd_limit(
            AIProviderConfig(
                provider="gemini", model_id="gemini-3.5-flash-lite", billing_tier="paid"
            )
        )
        is None
    )
    assert (
        resolved_rpd_limit(
            AIProviderConfig(provider="ollama", model_id="gemma4:12b", billing_tier="free")
        )
        is None
    )


def test_pacer_aimd_recovery_restores_initial_rpm_and_burst() -> None:
    from lokarpg.translators.base import TokenBucketPacer

    pacer = TokenBucketPacer(rpm=12, tpm=8000, rpm_burst=6)
    assert pacer.rpm == pytest.approx(12.0)
    assert pacer._rpm_capacity == pytest.approx(6.0)

    pacer.throttle_on_rate_limit()
    assert pacer.rpm == pytest.approx(6.0)
    assert pacer._rpm_capacity == pytest.approx(1.0)

    for _ in range(4):
        assert pacer.record_success() == pytest.approx(6.0)
    assert pacer.record_success() == pytest.approx(7.0)
    assert pacer._rpm_capacity == pytest.approx(1.0)

    for _ in range(25):
        pacer.record_success()
    assert pacer.rpm == pytest.approx(12.0)
    assert pacer._rpm_capacity == pytest.approx(6.0)
    assert pacer.record_success() == pytest.approx(12.0)

    # Another 429 resets any partial success streak.
    pacer.throttle_on_rate_limit()
    assert pacer.rpm == pytest.approx(6.0)
    for _ in range(4):
        pacer.record_success()
    pacer.throttle_on_rate_limit()
    assert pacer.rpm == pytest.approx(3.0)
    assert pacer.record_success() == pytest.approx(3.0)


def test_pacer_reconcile_tokens_clamps_and_refunds() -> None:
    from lokarpg.translators.base import TokenBucketPacer

    async def exercise() -> None:
        pacer = TokenBucketPacer(rpm=60, tpm=8000)
        await pacer.acquire(3000)
        assert pacer._tpm_tokens == pytest.approx(5000.0)

        pacer.reconcile_tokens(-1200)
        assert pacer._tpm_tokens == pytest.approx(6200.0)

        pacer.reconcile_tokens(1500)
        assert pacer._tpm_tokens == pytest.approx(4700.0)

        pacer.reconcile_tokens(-10_000)
        assert pacer._tpm_tokens == pytest.approx(8000.0)

        pacer.reconcile_tokens(20_000)
        assert pacer._tpm_tokens == pytest.approx(0.0)

    asyncio.run(exercise())


def test_ai_client_tpm_output_aware_estimate_and_token_reconciliation() -> None:
    from lokarpg.translators.ai_client import count_tokens_estimate

    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "Halo pahlawan!"}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 200},
            },
        )

    system_prompt = "Translate RPG dialogue to natural Indonesian."
    user_prompt = "Hello hero, welcome to the village square! " * 40
    in_toks, _ = count_tokens_estimate(f"{system_prompt}\n{user_prompt}", "openai/gpt-oss-20b")
    user_toks, _ = count_tokens_estimate(user_prompt, "openai/gpt-oss-20b")
    expected_est = in_toks + int(user_toks * 1.25)

    acquired: list[int] = []

    async def exercise() -> tuple[float, int]:
        cfg = AIProviderConfig(
            provider="groq",
            model_id="openai/gpt-oss-20b",
            api_key=SecretStr("gsk_test_tpm_reconcile_12345"),
            rpm_limit=60,
            tpm_limit=8000,
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=1,
        ) as client:
            orig_acquire = client.pacer.acquire

            async def wrapped_acquire(estimated_tokens: int = 0) -> float:
                acquired.append(estimated_tokens)
                return await orig_acquire(estimated_tokens)

            client.pacer.acquire = wrapped_acquire  # type: ignore[method-assign]
            res = await client.complete(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                stage="translator",
            )
            assert res.input_tokens == 300
            assert res.output_tokens == 200
            return client.pacer._tpm_tokens, acquired[0]

    remaining_tpm, first_est = asyncio.run(exercise())
    assert first_est == expected_est
    assert first_est > in_toks
    assert remaining_tpm == pytest.approx(8000.0 - 500.0)


def test_ai_client_429_no_double_wait_no_double_debit_and_aimd_recovery() -> None:
    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    async def sleep_fn(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, text="Rate limited")
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Oke."}]}}],
                "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 200},
            },
        )

    async def exercise() -> tuple[list[float], float, float, float, float | None, float | None]:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaNoDoubleWaitTestKey12345"),
            rpm_limit=12,
            tpm_limit=8000,
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            max_retries=2,
        ) as client:
            res = await client.complete(
                system_prompt="sys",
                user_prompt="Hello hero! " * 30,
                stage="translator",
            )
            assert res.text == "Oke."
            first_sleeps = list(sleeps)
            first_pacer_wait = client.telemetry.pacer_wait_seconds
            first_backoff = client.telemetry.retry_backoff_seconds
            post_retry_tpm = client.pacer._tpm_tokens
            assert client.pacer.rpm == pytest.approx(6.0)
            assert client.telemetry.current_rpm == pytest.approx(6.0)

            for _ in range(29):
                await client.complete(
                    system_prompt="sys",
                    user_prompt="Hi",
                    stage="translator",
                )
            return (
                first_sleeps,
                first_pacer_wait,
                first_backoff,
                post_retry_tpm,
                client.pacer.rpm,
                client.telemetry.current_rpm,
            )

    (
        first_sleeps,
        first_pacer_wait,
        first_backoff,
        post_retry_tpm,
        recovered_rpm,
        telemetry_rpm,
    ) = asyncio.run(exercise())
    assert calls == 31
    assert len(first_sleeps) == 1
    assert first_sleeps[0] == pytest.approx(1.0)
    assert first_pacer_wait == pytest.approx(0.0)
    assert first_backoff == pytest.approx(1.0)
    assert post_retry_tpm == pytest.approx(8000.0 - 600.0)
    assert recovered_rpm == pytest.approx(12.0)
    assert telemetry_rpm == pytest.approx(12.0)


def test_resolved_rpm_limit_per_model_caps_and_monkeypatch_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    assert (
        AIProviderConfig(
            provider="gemini", model_id="gemini-3.6-flash", billing_tier="free"
        ).resolved_rpm_limit()
        == 4
    )
    assert (
        AIProviderConfig(
            provider="gemini", model_id="gemini-3.8-flash", billing_tier="free"
        ).resolved_rpm_limit()
        == 4
    )
    assert (
        AIProviderConfig(
            provider="gemini", model_id="gemma-4-31b-it", billing_tier="paid"
        ).resolved_rpm_limit()
        == 25
    )

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    for model_id, tier in (
        ("gemini-3.6-flash", "free"),
        ("gemini-3.8-flash", "free"),
        ("gemma-4-31b-it", "paid"),
    ):
        assert (
            AIProviderConfig(
                provider="gemini",
                model_id=model_id,
                billing_tier=tier,  # type: ignore[arg-type]
            ).resolved_rpm_limit()
            == 60000
        )
