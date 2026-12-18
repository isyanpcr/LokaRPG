(() => {
  "use strict";

  const THEME_STORAGE_KEY = "lokarpg_theme";

  function resolveInitialTheme() {
    try {
      const saved =
        typeof window !== "undefined" &&
        window.localStorage &&
        typeof window.localStorage.getItem === "function"
          ? window.localStorage.getItem(THEME_STORAGE_KEY)
          : null;
      if (saved === "light" || saved === "dark") {
        return saved;
      }
    } catch (_err) {
      // Ignore storage errors in restricted environments.
    }
    try {
      if (
        typeof window !== "undefined" &&
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-color-scheme: dark)").matches
      ) {
        return "dark";
      }
    } catch (_err) {
      // Ignore matchMedia errors in headless stubs.
    }
    return "light";
  }

  function syncThemeToggleButton(theme) {
    const btn =
      typeof document !== "undefined" && typeof document.getElementById === "function"
        ? document.getElementById("btn-theme-toggle")
        : null;
    if (!btn) {
      return;
    }
    const isDark = theme === "dark";
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
    btn.setAttribute("aria-label", isDark ? "Ubah ke mode terang" : "Ubah ke mode gelap");
    const labelEl = document.getElementById("btn-theme-toggle-label");
    if (labelEl) {
      labelEl.textContent = isDark ? "Tema Terang" : "Tema Gelap";
    }
  }

  function applyTheme(theme, persist = false) {
    const normalized = theme === "dark" ? "dark" : "light";
    if (
      typeof document !== "undefined" &&
      document.documentElement &&
      document.documentElement.dataset
    ) {
      document.documentElement.dataset.theme = normalized;
    }
    if (persist) {
      try {
        if (
          typeof window !== "undefined" &&
          window.localStorage &&
          typeof window.localStorage.setItem === "function"
        ) {
          window.localStorage.setItem(THEME_STORAGE_KEY, normalized);
        }
      } catch (_err) {
        // Ignore storage write failures.
      }
    }
    syncThemeToggleButton(normalized);
    return normalized;
  }

  function initTheme() {
    return applyTheme(resolveInitialTheme(), false);
  }

  initTheme();

  const TOKEN = typeof window.__LOCAL_TOKEN__ === "string" ? window.__LOCAL_TOKEN__ : "";
  const FALLBACK_PROVIDER_CATALOG = {
    gemini: {
      label: "Google Gemini",
      default_model: "gemini-3.5-flash-lite",
      hint: "Rekomendasi EN->ID cepat; Free 15 RPM / 250K TPM / 500 RPD.",
      notice: "",
      models: [
        { id: "gemini-3.5-flash-lite", label: "gemini-3.5-flash-lite (Default)", note: "Free 15 RPM / 250K TPM / 500 RPD" },
        { id: "gemini-3.1-flash-lite", label: "gemini-3.1-flash-lite", note: "Free 15 RPM / 250K TPM / 500 RPD" },
        { id: "gemini-3.6-flash", label: "gemini-3.6-flash", note: "Free 5 RPM / 20 RPD" },
        { id: "gemini-3.8-flash", label: "gemini-3.8-flash", note: "Free 5 RPM / 20 RPD" },
        { id: "gemma-4-31b-it", label: "gemma-4-31b-it", note: "Free-only 30 RPM / 16K TPM" },
        { id: "gemma-4-26b-a4b-it", label: "gemma-4-26b-a4b-it", note: "Free-only 30 RPM / 16K TPM" },
      ],
    },
    deepseek: {
      label: "DeepSeek",
      default_model: "deepseek-flash",
      hint: "Kualitas naratif EN->ID tinggi untuk dialog RPG panjang.",
      notice: "",
      models: [
        { id: "deepseek-flash", label: "deepseek-flash (Non-thinking)", note: "Cepat & ekonomis" },
        { id: "deepseek-v4-pro", label: "deepseek-v4-pro", note: "Naratif kualitas tinggi" },
        { id: "deepseek-chat", label: "deepseek-chat", note: "Standar V3 non-thinking" },
        { id: "deepseek-reasoner", label: "deepseek-reasoner", note: "Reasoning / R1" },
      ],
    },
    groq: {
      label: "Groq Cloud",
      default_model: "openai/gpt-oss-20b",
      hint: "Inferensi sangat cepat (batas Free 30 RPM / 8K TPM / 1K RPD).",
      notice: "Batas Free Groq Cloud: 30 RPM / 8K TPM / 1K RPD.",
      models: [
        { id: "openai/gpt-oss-120b", label: "openai/gpt-oss-120b", note: "Free 30 RPM / 8K TPM" },
        { id: "openai/gpt-oss-20b", label: "openai/gpt-oss-20b", note: "Free 30 RPM / 8K TPM" },
        { id: "qwen/qwen3.8-27b", label: "qwen/qwen3.8-27b", note: "Free 30 RPM / 8K TPM" },
      ],
    },
    openrouter: {
      label: "OpenRouter",
      default_model: "openrouter/free",
      hint: "Akses fleksibel ke model gratis (:free) maupun berbayar (Qwen, Mistral, Gemma, DeepSeek).",
      notice: "",
      models: [
        { id: "openrouter/free", label: "openrouter/free", note: "Router gratis otomatis" },
        { id: "qwen/qwen3-235b-a22b:free", label: "qwen/qwen3-235b-a22b:free", note: "Qwen3 235B tier gratis" },
        { id: "qwen/qwen3-32b", label: "qwen/qwen3-32b", note: "Qwen3 32B" },
        { id: "mistralai/mistral-small-3.2-24b-instruct", label: "mistralai/mistral-small-3.2-24b-instruct", note: "Mistral Small 3.2 24B" },
        { id: "google/gemma-4-26b-a4b-it:free", label: "google/gemma-4-26b-a4b-it:free", note: "Tier gratis" },
        { id: "google/gemma-4-31b-it:free", label: "google/gemma-4-31b-it:free", note: "Tier gratis" },
        { id: "tencent/hy4-flash:free", label: "tencent/hy4-flash:free", note: "Tier gratis" },
        { id: "deepseek/deepseek-v4-flash-0731", label: "deepseek/deepseek-v4-flash-0731", note: "DeepSeek v4 Flash" },
      ],
    },
    openai_compat: {
      label: "OpenAI / OpenAI-Compatible",
      default_model: "gpt-6-luna",
      hint: "OpenAI (gpt-6-luna / gpt-6.1-terra) atau endpoint /v1/chat/completions.",
      notice: "",
      base_url_presets: [],
      models: [
        { id: "gpt-6-luna", label: "gpt-6-luna", note: "Cepat, reasoning=none" },
        { id: "gpt-6.1-terra", label: "gpt-6.1-terra", note: "Kualitas tinggi" },
      ],
    },
    mistral: {
      label: "Mistral (Berbayar)",
      default_model: "mistral-small-latest",
      hint: "Model Mistral terbaru (memerlukan tier berbayar aktif).",
      notice: "Info: Mistral memerlukan tier berbayar (HTTP 402 pada akun gratis).",
      models: [
        { id: "mistral-small-latest", label: "mistral-small-latest", note: "Tier berbayar" },
        { id: "ministral-3-14b", label: "ministral-3-14b", note: "Tier berbayar" },
        { id: "ministral-3-8b", label: "ministral-3-8b", note: "Tier berbayar" },
      ],
    },
    ollama: {
      label: "Ollama (Lokal Offline)",
      default_model: "gemma4:12b",
      hint: "100% offline di komputer sendiri tanpa API key.",
      notice: "",
      models: [
        { id: "gemma4:12b", label: "gemma4:12b", note: "Lokal 12B (~8 GB, RAM >=12 GB)" },
        { id: "gemma4:e4b", label: "gemma4:e4b", note: "Lokal ringan 4B (~5 GB, RAM >=8 GB)" },
        { id: "gemma4:26b", label: "gemma4:26b", note: "Lokal MoE 26B (~17 GB, RAM >=24 GB)" },
        { id: "gemma4:31b", label: "gemma4:31b", note: "Lokal 31B (~20 GB, RAM >=24 GB)" },
        { id: "qwen3:8b", label: "qwen3:8b", note: "Lokal 8B (~5 GB, RAM >=8 GB)" },
        { id: "qwen3:14b", label: "qwen3:14b", note: "Lokal 14B (~9 GB, RAM >=16 GB)" },
        { id: "sailor2", label: "sailor2", note: "Model Asia Tenggara (~5 GB, RAM >=8 GB)" },
        {
          id: "translategemma:12b",
          label: "translategemma:12b",
          note: "Khusus Stage 2 (~8 GB, bukan Stage 1)",
        },
      ],
    },
  };

  const state = {
    currentStep: 1,
    maxStep: 1,
    scanId: null,
    jobId: null,
    jobStatus: null,
    engine: "mv",
    engineDisplayName: "RPG Maker MV",
    gameTitle: "",
    freeRegister: "santai",
    freeEngine: "google_free",
    chromeTranslator: null,
    chromeBridgeController: null,
    chromeBridgeJobId: null,
    chromeAvailability: "unknown",
    mode: "free",
    persistMode: "session",
    persistTouched: false,
    poolDrawerExpanded: false,
    geminiBillingTier: "free",
    sseController: null,
    isScanning: false,
    isHydrating: true,
    isImportingXlsx: false,
    isStartingJob: false,
    isCancellingJob: false,
    isPausingJob: false,
    isResumingJob: false,
    resumePausedJobId: null,
    scanAbortController: null,
    providerCatalog: FALLBACK_PROVIDER_CATALOG,
    credentialsCache: {},
    requestSeq: 0,
    ollamaReachable: null,
    ollamaErrorCode: null,
    ollamaModels: [],
    ollamaStatusMessage: "",
    ollamaCopyTimer: null,
    jobTickerTimer: null,
    jobElapsedBase: 0,
    jobElapsedAnchorMs: 0,
    jobEtaBase: null,
    lastJobSnap: null,
    customGlossaryYaml: null,
    customGlossaryError: false,
    customQaRulesYaml: null,
    customQaRulesError: false,
    extraParamsError: false,
    fallbackChain: [],
  };

  function formatNumber(val) {
    const num = Number(val || 0);
    return Number.isFinite(num) ? num.toLocaleString("id-ID") : "0";
  }

  function formatClockDuration(seconds) {
    const sec = Math.max(0, Math.floor(Number(seconds) || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(s).padStart(2, "0");
    return h > 0 ? `${h}j ${mm}m ${ss}d` : `${mm}m ${ss}d`;
  }

  function formatStepDuration(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num <= 0) {
      return "—";
    }
    if (num < 60) {
      return `${num.toLocaleString("id-ID", {
        minimumFractionDigits: 1,
        maximumFractionDigits: 1,
      })} dtk`;
    }
    return formatClockDuration(num);
  }

  function formatOffsetTimestamp(seconds) {
    const sec = Math.max(0, Math.floor(Number(seconds) || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `+${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function stopJobTicker() {
    if (state.jobTickerTimer !== null) {
      window.clearInterval(state.jobTickerTimer);
      state.jobTickerTimer = null;
    }
  }

  function getLiveElapsedSeconds(snap) {
    if (snap && snap.status === "running" && state.jobElapsedAnchorMs > 0) {
      const deltaSec = Math.max(0, Math.floor((Date.now() - state.jobElapsedAnchorMs) / 1000));
      return state.jobElapsedBase + deltaSec;
    }
    return Math.max(0, Number((snap && snap.elapsed_seconds) || 0));
  }

  function formatTelemetrySummary(prefix, snap, elapsedSeconds) {
    const elapsedStr = formatClockDuration(elapsedSeconds);
    if (prefix === "result") {
      return `Total waktu: ${elapsedStr} · Lihat rincian langkah`;
    }
    const steps = snap && Array.isArray(snap.phase_steps) ? snap.phase_steps : [];
    const totalSteps = steps.length || 5;
    const activeCount = steps.filter(
      (s) => s && s.status && s.status !== "pending"
    ).length;
    const activeStep =
      steps.find((s) => s && ["running", "paused", "failed"].includes(s.status)) ||
      [...steps].reverse().find((s) => s && s.status === "done") ||
      null;
    const verbMap = {
      running: "Berjalan",
      paused: "Dijeda",
      completed: "Selesai",
      failed: "Gagal",
      cancelled: "Dibatalkan",
    };
    const verb = verbMap[(snap && snap.status) || ""] || "Menunggu";
    const stepPrefix = activeStep && activeStep.label ? `${activeStep.label} · ` : "";
    return `${stepPrefix}${verb} ${elapsedStr} (${activeCount}/${totalSteps} tahap)`;
  }

  function renderTelemetryPanel(prefix, snap, elapsedOverride) {
    const summaryEl = byId(`${prefix}-telemetry-summary`);
    const timelineEl = byId(`${prefix}-timeline-list`);
    const breakdownEl = byId(`${prefix}-breakdown-list`);
    const eventsEl = byId(`${prefix}-events-list`);
    if (!summaryEl || !timelineEl || !breakdownEl || !eventsEl) {
      return;
    }

    const elapsedSec =
      typeof elapsedOverride === "number"
        ? elapsedOverride
        : Number((snap && snap.elapsed_seconds) || 0);
    summaryEl.textContent = formatTelemetrySummary(prefix, snap, elapsedSec);

    const statusIcons = {
      done: "✓",
      running: "●",
      paused: "⏸",
      failed: "✕",
      pending: "○",
      skipped: "–",
    };

    const steps = snap && Array.isArray(snap.phase_steps) ? snap.phase_steps : [];
    const tlNodes = steps.map((step) => {
      const st = (step && step.status) || "pending";
      const li = document.createElement("li");
      li.className = `telemetry-step telemetry-step-${st}`;

      const icon = document.createElement("span");
      icon.className = "step-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = statusIcons[st] || "○";

      const main = document.createElement("div");
      main.className = "step-main";

      const head = document.createElement("div");
      head.className = "step-head";

      const label = document.createElement("span");
      label.className = "step-label";
      label.textContent = (step && (step.label || step.id)) || "-";

      const dur = document.createElement("span");
      dur.className = "step-duration tabular";
      dur.textContent = formatStepDuration(step && step.elapsed_seconds);

      head.append(label, dur);
      main.appendChild(head);

      if (step && step.detail) {
        const detail = document.createElement("small");
        detail.className = "step-detail";
        detail.textContent = step.detail;
        main.appendChild(detail);
      }

      li.append(icon, main);
      return li;
    });
    timelineEl.replaceChildren(...tlNodes);

    const networkLabel =
      snap && snap.mode === "free"
        ? snap.free_engine === "chrome_builtin"
          ? "Respons Chrome Translator"
          : "Respons Terjemahan Gratis"
        : "Respons Server AI";
    const bd = (snap && snap.timing_breakdown) || {};
    const bdItems = [
      { label: "Antre Batas Kecepatan", seconds: Number(bd.pacer_wait_seconds || 0) },
      { label: networkLabel, seconds: Number(bd.api_network_seconds || 0) },
      { label: "Jeda Coba Ulang (429)", seconds: Number(bd.retry_backoff_seconds || 0) },
      { label: "Proses Lokal Komputer", seconds: Number(bd.local_cpu_db_seconds || 0) },
    ];
    const totalBd = bdItems.reduce((sum, item) => sum + Math.max(0, item.seconds), 0);
    const bdNodes = bdItems.map((item) => {
      const sec = Math.max(0, item.seconds);
      const pct = totalBd > 0 ? Math.round((sec / totalBd) * 100) : 0;

      const row = document.createElement("div");
      row.className = "breakdown-row";

      const head = document.createElement("div");
      head.className = "breakdown-head";

      const label = document.createElement("span");
      label.className = "breakdown-label";
      label.textContent = item.label;

      const val = document.createElement("span");
      val.className = "breakdown-value tabular";
      const durText = sec > 0 ? formatStepDuration(sec) : "0,0 dtk";
      val.textContent = `${durText} (${pct}%)`;

      head.append(label, val);

      const bar = document.createElement("progress");
      bar.className = "breakdown-bar";
      bar.max = 100;
      bar.value = pct;

      row.append(head, bar);
      return row;
    });
    breakdownEl.replaceChildren(...bdNodes);

    const reqAiEl = byId(`${prefix}-metric-req-ai`);
    const reqFreeEl = byId(`${prefix}-metric-req-free`);
    const rate429El = byId(`${prefix}-metric-429`);
    const rpmEl = byId(`${prefix}-metric-rpm`);
    if (reqAiEl) reqAiEl.textContent = formatNumber(bd.requests_ai || 0);
    if (reqFreeEl) reqFreeEl.textContent = formatNumber(bd.requests_free || 0);
    if (rate429El) rate429El.textContent = formatNumber(bd.rate_limit_429_count || 0);
    if (rpmEl) {
      rpmEl.textContent =
        typeof bd.effective_rpm === "number" && Number.isFinite(bd.effective_rpm)
          ? bd.effective_rpm.toLocaleString("id-ID", { maximumFractionDigits: 1 })
          : "—";
    }

    const events = snap && Array.isArray(snap.recent_events) ? snap.recent_events : [];
    if (events.length === 0) {
      const emptyLi = document.createElement("li");
      emptyLi.className = "telemetry-event telemetry-event-empty";
      emptyLi.textContent = "Belum ada aktivitas tercatat.";
      eventsEl.replaceChildren(emptyLi);
    } else {
      const evNodes = events.map((ev) => {
        const level = (ev && ev.level) || "info";
        const li = document.createElement("li");
        li.className = `telemetry-event event-level-${level}`;

        const timeCode = document.createElement("code");
        timeCode.className = "event-time tabular";
        timeCode.textContent = formatOffsetTimestamp(ev && ev.offset_seconds);

        const msg = document.createElement("span");
        msg.className = "event-msg";
        msg.textContent = (ev && ev.message) || "";

        li.append(timeCode, msg);
        return li;
      });
      eventsEl.replaceChildren(...evNodes);
    }
  }

  function updateLiveDurationDisplay() {
    const snap = state.lastJobSnap;
    const elapsedSec = getLiveElapsedSeconds(snap);
    const elapsedEl = byId("live-elapsed");
    if (elapsedEl) {
      elapsedEl.textContent = formatClockDuration(elapsedSec);
    }
    const etaEl = byId("live-eta");
    if (
      etaEl &&
      snap &&
      snap.status === "running" &&
      typeof state.jobEtaBase === "number" &&
      state.jobElapsedAnchorMs > 0
    ) {
      const deltaSec = Math.max(0, Math.floor((Date.now() - state.jobElapsedAnchorMs) / 1000));
      const rawRemaining = Math.floor(state.jobEtaBase) - deltaSec;
      etaEl.textContent =
        rawRemaining <= 0 ? "Hampir selesai…" : formatClockDuration(rawRemaining);
    }
    const summaryEl = byId("live-telemetry-summary");
    if (summaryEl) {
      summaryEl.textContent = formatTelemetrySummary("live", snap, elapsedSec);
    }
  }

  function startJobTicker() {
    stopJobTicker();
    state.jobTickerTimer = window.setInterval(updateLiveDurationDisplay, 1000);
  }

  function persistSessionState() {
    try {
      const tempEl = byId("ai-temperature");
      const extraEl = byId("ai-extra-params");
      window.sessionStorage.setItem(
        "rpgmv_id_session",
        JSON.stringify({
          scanId: state.scanId,
          jobId: state.jobId,
          temperature: tempEl ? tempEl.value : "0.2",
          extraParamsText: extraEl ? extraEl.value : "",
        })
      );
    } catch (_err) {
      // Ignore storage access failures.
    }
  }

  function loadSessionState() {
    try {
      const raw = window.sessionStorage.getItem("rpgmv_id_session");
      return raw ? JSON.parse(raw) : null;
    } catch (_err) {
      return null;
    }
  }

  function clearSessionState() {
    try {
      window.sessionStorage.removeItem("rpgmv_id_session");
    } catch (_err) {
      // Ignore storage access failures.
    }
  }

  function getAiBaseUrl(provider) {
    if (provider !== "ollama" && provider !== "openai_compat") {
      return null;
    }
    const raw = byId("ai-base-url").value.trim();
    return raw || null;
  }

  function resetJobProgressUi() {
    stopJobTicker();
    state.lastJobSnap = null;
    state.jobElapsedBase = 0;
    state.jobElapsedAnchorMs = 0;
    state.jobEtaBase = null;
    state.isCancellingJob = false;
    state.isPausingJob = false;
    state.isResumingJob = false;
    state.resumePausedJobId = null;

    byId("live-stage-title").textContent = "Sedang Menerjemahkan";
    byId("live-stage-desc").textContent =
      "Berjalan di latar belakang. Anda aman menyegarkan halaman atau membuka tab lain.";
    byId("job-progress").value = 0;
    byId("live-progress-pct").textContent = "0%";
    byId("live-status-label").textContent = "Menunggu...";
    const elapsedEl = byId("live-elapsed");
    if (elapsedEl) elapsedEl.textContent = "00m 00d";
    const speedEl = byId("live-speed");
    if (speedEl) speedEl.textContent = "— unit/mnt";
    const etaEl = byId("live-eta");
    if (etaEl) etaEl.textContent = "—";
    const liveDisc = byId("live-telemetry-disclosure");
    if (liveDisc) liveDisc.open = false;
    const resultDisc = byId("result-telemetry-disclosure");
    if (resultDisc) resultDisc.open = false;
    renderTelemetryPanel("live", null, 0);
    renderTelemetryPanel("result", null, 0);
    const phaseDetail = byId("live-phase-detail");
    if (phaseDetail) {
      phaseDetail.textContent = "";
      phaseDetail.classList.add("hidden");
    }
    byId("live-current-file").textContent = "-";
    byId("live-completed").textContent = "0 / 0";
    byId("live-translated").textContent = "0";
    byId("live-cache-hits").textContent = "0";
    byId("live-retries").textContent = "0";
    byId("live-quarantined").textContent = "0";
    byId("live-skipped").textContent = "0";
    byId("status-connection").textContent = "Berjalan Offline (Lokal)";

    const pauseBtn = byId("btn-job-pause");
    pauseBtn.classList.remove("hidden");
    pauseBtn.disabled = false;
    pauseBtn.textContent = "Jeda";

    const resumeBtn = byId("btn-job-resume");
    resumeBtn.classList.add("hidden");
    resumeBtn.disabled = false;
    resumeBtn.textContent = "Lanjutkan";

    const cancelBtn = byId("btn-job-cancel");
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
    cancelBtn.textContent = "Batalkan";

    const resumePanel = byId("resume-switch-panel");
    if (resumePanel) {
      resumePanel.classList.add("hidden");
    }

    const backSettingsBtn = byId("btn-job-back-settings");
    if (backSettingsBtn) {
      backSettingsBtn.classList.add("hidden");
    }
    const edView = byId("result-editor-view");
    if (edView) {
      edView.classList.add("hidden");
    }
    const sumView = byId("result-summary-view");
    if (sumView) {
      sumView.classList.remove("hidden");
    }
    applyUiLockState();
  }

  const bc =
    typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("rpgmv-id-sync") : null;

  const byId = (id) => document.getElementById(id);

  function extractOllamaModelName(msg, options = {}) {
    const patterns = [
      /model\s+['"]([^'"]+)['"]\s+not found/i,
      /['"]([^'"]+)['"]\s+not found/i,
      /model\s+([a-z0-9._:/-]+)\s+not found/i,
    ];
    for (const pat of patterns) {
      const m = msg.match(pat);
      if (m && m[1]) {
        return m[1].trim();
      }
    }
    const provHint = options && typeof options.provider === "string" ? options.provider : "";
    const provSel = byId("ai-provider");
    const isOllamaProvider = provHint
      ? provHint === "ollama"
      : Boolean(provSel && provSel.value === "ollama" && state.mode !== "free");
    if (isOllamaProvider) {
      const selected = getSelectedOllamaModel();
      if (selected) {
        return selected;
      }
    }
    return "";
  }

  function localizeErrorMessage(message, options = {}) {
    const msg = String(message || "");
    const trimmed = msg.trim();
    if (
      trimmed.startsWith("Ollama ") ||
      trimmed.startsWith("URL Ollama ") ||
      /^Model\s+'[^']+'\s+belum diunduh/i.test(trimmed) ||
      trimmed.startsWith("Penerjemahan gagal:")
    ) {
      return msg;
    }
    const keyMatch = msg.match(/^Missing API key credentials for provider '([^']+)'/);
    if (keyMatch) {
      return `Kunci API untuk penyedia '${keyMatch[1]}' belum diisi. Simpan kunci API terlebih dahulu di bagian Kunci API.`;
    }
    if (
      msg.includes("does not contain an RPG Maker MV") ||
      msg.includes("No RPG Maker MV/MZ data/ directory found") ||
      msg.includes("RPG Maker MV/MZ System.json not found")
    ) {
      return "Folder game tidak memiliki data RPG Maker MV/MZ yang valid (www/data atau data).";
    }
    if (msg.includes("Ambiguous RPG Maker layout") || msg.includes("both www/data and data")) {
      return "Folder memiliki www/data dan data sekaligus tanpa penanda engine yang jelas. Pilih salah satu folder proyek yang valid.";
    }
    if (msg.includes("Stage 1") && msg.toLowerCase().includes("translategemma")) {
      return "Model translategemma tidak didukung untuk Stage 1 Auto-Profiler. Gunakan Gemini, DeepSeek, Groq, qwen3, atau gemma4.";
    }

    const lower = msg.toLowerCase();
    if (
      lower === "failed to fetch" ||
      lower.includes("failed to fetch") ||
      lower.includes("networkerror when attempting to fetch") ||
      lower.includes("load failed") ||
      lower === "fetch failed" ||
      lower.includes("err_connection_refused")
    ) {
      return "Server lokal LokaRPG tidak merespons atau sudah dimatikan. Jalankan ulang LokaRPG, lalu segarkan halaman.";
    }

    const provHint = options && typeof options.provider === "string" ? options.provider : "";
    const provSel = byId("ai-provider");
    const isOllamaActive = provHint
      ? provHint === "ollama"
      : Boolean(provSel && provSel.value === "ollama" && state.mode !== "free");
    const mentionsOllama = lower.includes("ollama") || lower.includes("11434");
    const isOllamaContext = isOllamaActive || mentionsOllama;

    const is404NotFound =
      (lower.includes("http 404") || lower.includes("status 404") || /\b404\b/.test(lower)) &&
      lower.includes("not found");
    if (is404NotFound && isOllamaContext) {
      const modelName = extractOllamaModelName(msg, options);
      return modelName
        ? `Model '${modelName}' belum diunduh di Ollama lokal. Jalankan perintah: ollama pull ${modelName}`
        : "Model belum diunduh di Ollama lokal. Jalankan perintah: ollama pull <nama-model>";
    }

    const isTimeout = lower.includes("timed out") || lower.includes("timeout");
    if (isOllamaContext && isTimeout) {
      return "Ollama lokal tidak merespons (timeout). Pastikan aplikasi Ollama berjalan atau pilih model lebih ringan; jika belum terpasang, unduh di ollama.com/download.";
    }

    const isTransportConnect =
      lower.includes("ai transport error") ||
      lower.includes("connecterror") ||
      lower.includes("connection refused") ||
      lower.includes("all connection attempts failed") ||
      lower.includes("networkerror");
    if (isOllamaContext && isTransportConnect) {
      return "Ollama lokal belum terpasang atau belum berjalan. Buka aplikasi Ollama terlebih dahulu atau unduh di ollama.com/download.";
    }

    return msg;
  }

  function showAlert(message, kind = "error", options = {}) {
    const box = byId("global-alert");
    const txt = byId("global-alert-text");
    const skipLocalize = Boolean(options && options.skipLocalize);
    txt.textContent =
      kind === "error" && !skipLocalize
        ? localizeErrorMessage(message, options)
        : String(message || "");
    box.classList.remove("hidden", "alert-info");
    if (kind === "info") {
      box.classList.add("alert-info");
    }
    if (box.getBoundingClientRect().top < 0 && typeof box.scrollIntoView === "function") {
      const reduced =
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      box.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "nearest" });
    }
  }

  function hideAlert() {
    byId("global-alert").classList.add("hidden");
  }

  let activeResyncHandler = null;

  function getEffectiveLockPhase() {
    if (state.isHydrating) {
      return "hydrating";
    }
    if (state.isScanning) {
      return "scanning";
    }
    if (state.isStartingJob) {
      return "running";
    }
    const st = state.jobStatus;
    if (st === "queued" || st === "running") {
      return "running";
    }
    if (st === "paused") {
      return "paused";
    }
    if (state.isImportingXlsx) {
      return "importing";
    }
    return "idle";
  }

  function isMutationLocked(scope = "all") {
    const phase = getEffectiveLockPhase();
    if (phase === "idle") {
      return false;
    }
    if ((scope === "credentials" || scope === "resume") && phase === "paused") {
      return false;
    }
    return true;
  }

  function applyUiLockState() {
    const phase = getEffectiveLockPhase();
    const lockForms = phase !== "idle";

    const fs1 = byId("step-1-fieldset");
    if (fs1) {
      fs1.disabled = lockForms;
    }
    const fs2 = byId("step-2-fieldset");
    if (fs2) {
      fs2.disabled = lockForms;
    }

    document.querySelectorAll(".step-pill").forEach((btn) => {
      const num = Number(btn.dataset.step);
      if (phase === "scanning" || phase === "hydrating") {
        btn.disabled = true;
      } else if (phase === "running" || phase === "paused") {
        btn.disabled = num !== 3;
      } else {
        btn.disabled = num > state.maxStep;
      }
    });

    const lockBanner = byId("lock-notice-banner");
    if (lockBanner) {
      const showBanner = phase === "running" || phase === "paused";
      lockBanner.classList.toggle("hidden", !showBanner);
    }

    const importBtn = byId("btn-import-xlsx");
    const importInput = byId("input-import-xlsx");
    const openEditorBtn = byId("btn-open-editor");
    const lockImport = phase !== "idle" || state.jobStatus !== "completed";
    if (importBtn) {
      importBtn.disabled = lockImport;
    }
    if (importInput) {
      importInput.disabled = lockImport;
    }
    if (openEditorBtn) {
      openEditorBtn.disabled = lockImport;
    }
    if (phase !== "idle") {
      closeOpenCustomSelect(false);
    }
    syncAllCustomSelects();
  }

  const enhancedSelectRegistry = new Map();
  let openCustomSelectEntry = null;
  let customSelectGlobalsBound = false;

  function isNodeInDisabledFieldset(el) {
    let cur = el ? el.parentNode : null;
    while (cur) {
      if (cur.tagName === "FIELDSET" && cur.disabled) {
        return true;
      }
      cur = cur.parentNode;
    }
    return false;
  }

  function closeOpenCustomSelect(restoreFocus = false) {
    if (!openCustomSelectEntry) {
      return;
    }
    const { wrap, trigger, menu } = openCustomSelectEntry;
    menu.classList.add("hidden");
    wrap.classList.remove("open-up");
    trigger.setAttribute("aria-expanded", "false");
    trigger.removeAttribute("aria-activedescendant");
    openCustomSelectEntry = null;
    if (restoreFocus && typeof trigger.focus === "function") {
      trigger.focus();
    }
  }

  function syncCustomSelect(selectEl) {
    const entry = enhancedSelectRegistry.get(selectEl);
    if (!entry) {
      return;
    }
    const { trigger, labelSpan, menu } = entry;
    const opts = Array.from(selectEl.options || []);
    const selectedOpt =
      opts.find((o) => o.value === selectEl.value) || opts[selectEl.selectedIndex] || opts[0];
    labelSpan.textContent = selectedOpt ? selectedOpt.textContent : "";

    const isDisabled = Boolean(selectEl.disabled) || isNodeInDisabledFieldset(trigger);
    trigger.disabled = isDisabled;
    if (isDisabled && openCustomSelectEntry === entry) {
      closeOpenCustomSelect(false);
    }

    menu.replaceChildren();
    entry.optionButtons = [];
    opts.forEach((opt, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.classList.add("loka-select-option");
      btn.id = `${entry.menuId}-opt-${idx}`;
      btn.setAttribute("role", "option");
      const isSelected = selectedOpt ? opt.value === selectedOpt.value : idx === 0;
      btn.setAttribute("aria-selected", isSelected ? "true" : "false");
      if (isSelected) {
        btn.classList.add("is-active");
      }
      btn.dataset.value = opt.value;
      btn.textContent = opt.textContent;
      btn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") {
          ev.stopPropagation();
        }
        if (trigger.disabled || selectEl.disabled) {
          return;
        }
        const changed = selectEl.value !== opt.value;
        selectEl.value = opt.value;
        closeOpenCustomSelect(true);
        syncCustomSelect(selectEl);
        if (changed) {
          const changeEvt =
            typeof Event === "function"
              ? new Event("change", { bubbles: true })
              : { type: "change" };
          selectEl.dispatchEvent(changeEvt);
        }
      });
      menu.appendChild(btn);
      entry.optionButtons.push(btn);
    });
  }

  function syncAllCustomSelects() {
    enhancedSelectRegistry.forEach((_entry, selectEl) => syncCustomSelect(selectEl));
  }

  function moveCustomSelectActive(entry, delta, absoluteIndex = null) {
    const buttons = entry.optionButtons || [];
    if (buttons.length === 0) {
      return;
    }
    let curIdx = buttons.findIndex((b) => b.classList.contains("is-active"));
    if (curIdx < 0) {
      curIdx = buttons.findIndex((b) => b.getAttribute("aria-selected") === "true");
    }
    let nextIdx;
    if (absoluteIndex !== null) {
      nextIdx = Math.max(0, Math.min(buttons.length - 1, absoluteIndex));
    } else if (curIdx < 0) {
      nextIdx = delta >= 0 ? 0 : buttons.length - 1;
    } else {
      nextIdx = (curIdx + delta + buttons.length) % buttons.length;
    }
    buttons.forEach((b, i) => b.classList.toggle("is-active", i === nextIdx));
    const activeBtn = buttons[nextIdx];
    entry.trigger.setAttribute("aria-activedescendant", activeBtn.id);
    if (typeof activeBtn.scrollIntoView === "function") {
      activeBtn.scrollIntoView({ block: "nearest" });
    }
  }

  function openCustomSelectMenu(entry) {
    if (entry.trigger.disabled || entry.selectEl.disabled) {
      return;
    }
    if (openCustomSelectEntry && openCustomSelectEntry !== entry) {
      closeOpenCustomSelect(false);
    }
    syncCustomSelect(entry.selectEl);
    const rect =
      typeof entry.wrap.getBoundingClientRect === "function"
        ? entry.wrap.getBoundingClientRect()
        : null;
    const vh = typeof window !== "undefined" && window.innerHeight ? window.innerHeight : 800;
    const shouldOpenUp = rect ? vh - rect.bottom < 260 && rect.top > 260 : false;
    entry.wrap.classList.toggle("open-up", shouldOpenUp);
    entry.menu.classList.remove("hidden");
    entry.trigger.setAttribute("aria-expanded", "true");
    openCustomSelectEntry = entry;
    const selIdx = (entry.optionButtons || []).findIndex(
      (b) => b.getAttribute("aria-selected") === "true"
    );
    moveCustomSelectActive(entry, 0, selIdx >= 0 ? selIdx : 0);
  }

  function enhanceCustomSelect(selectEl) {
    if (
      !selectEl ||
      enhancedSelectRegistry.has(selectEl) ||
      !selectEl.parentNode ||
      typeof selectEl.parentNode.insertBefore !== "function"
    ) {
      return null;
    }
    const parent = selectEl.parentNode;
    const wrap = document.createElement("div");
    wrap.classList.add("loka-select-wrap");
    parent.insertBefore(wrap, selectEl);
    wrap.appendChild(selectEl);

    selectEl.classList.add("loka-select-native");
    selectEl.tabIndex = -1;
    selectEl.setAttribute("aria-hidden", "true");

    const baseId = selectEl.id || `select-${enhancedSelectRegistry.size + 1}`;
    const menuId = `${baseId}-listbox`;

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.classList.add("loka-select-trigger");
    trigger.id = `${baseId}-trigger`;
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", menuId);
    if (typeof document.querySelector === "function") {
      const labelEl = document.querySelector(`label[for="${baseId}"]`);
      if (labelEl && labelEl.textContent) {
        trigger.setAttribute("aria-label", labelEl.textContent.trim());
      }
    }

    const labelSpan = document.createElement("span");
    labelSpan.classList.add("loka-select-label");
    trigger.appendChild(labelSpan);

    const menu = document.createElement("div");
    menu.id = menuId;
    menu.classList.add("loka-select-menu", "hidden");
    menu.setAttribute("role", "listbox");
    menu.tabIndex = -1;

    wrap.append(trigger, menu);

    const entry = {
      selectEl,
      wrap,
      trigger,
      labelSpan,
      menu,
      menuId,
      optionButtons: [],
    };
    enhancedSelectRegistry.set(selectEl, entry);

    selectEl.addEventListener("focus", () => {
      if (!trigger.disabled && typeof trigger.focus === "function") {
        trigger.focus();
      }
    });
    selectEl.addEventListener("change", () => syncCustomSelect(selectEl));

    if (typeof MutationObserver === "function") {
      const observer = new MutationObserver(() => syncCustomSelect(selectEl));
      observer.observe(selectEl, {
        childList: true,
        subtree: true,
        characterData: true,
      });
    }

    trigger.addEventListener("click", (ev) => {
      if (ev && typeof ev.stopPropagation === "function") {
        ev.stopPropagation();
      }
      if (openCustomSelectEntry === entry) {
        closeOpenCustomSelect(false);
      } else {
        openCustomSelectMenu(entry);
      }
    });

    trigger.addEventListener("keydown", (ev) => {
      if (!ev) {
        return;
      }
      const isOpen = openCustomSelectEntry === entry;
      if (ev.key === "ArrowDown") {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        if (!isOpen) {
          openCustomSelectMenu(entry);
        } else {
          moveCustomSelectActive(entry, 1);
        }
      } else if (ev.key === "ArrowUp") {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        if (!isOpen) {
          openCustomSelectMenu(entry);
        } else {
          moveCustomSelectActive(entry, -1);
        }
      } else if (ev.key === "Home" && isOpen) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        moveCustomSelectActive(entry, 0, 0);
      } else if (ev.key === "End" && isOpen) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        moveCustomSelectActive(entry, 0, (entry.optionButtons || []).length - 1);
      } else if (ev.key === "Enter" || ev.key === " ") {
        if (isOpen) {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          const activeBtn = (entry.optionButtons || []).find((b) =>
            b.classList.contains("is-active")
          );
          if (activeBtn) {
            activeBtn.click();
          } else {
            closeOpenCustomSelect(true);
          }
        }
      } else if (ev.key === "Escape" && isOpen) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        closeOpenCustomSelect(true);
      } else if (ev.key === "Tab" && isOpen) {
        closeOpenCustomSelect(false);
      }
    });

    syncCustomSelect(selectEl);
    return entry;
  }

  function initCustomSelects() {
    [
      "ai-provider",
      "ai-model-preset",
      "fallback-provider-select",
      "fallback-model-preset",
      "resume-mode",
      "resume-provider",
      "resume-model-preset",
      "editor-flag-filter",
      "editor-replace-scope",
    ].forEach((id) => enhanceCustomSelect(byId(id)));

    if (!customSelectGlobalsBound) {
      customSelectGlobalsBound = true;
      document.addEventListener("click", (ev) => {
        if (!openCustomSelectEntry) {
          return;
        }
        const target = ev && ev.target;
        if (
          target &&
          typeof openCustomSelectEntry.wrap.contains === "function" &&
          openCustomSelectEntry.wrap.contains(target)
        ) {
          return;
        }
        closeOpenCustomSelect(false);
      });
      document.addEventListener("keydown", (ev) => {
        if (ev && ev.key === "Escape" && openCustomSelectEntry) {
          if (typeof ev.preventDefault === "function") {
            ev.preventDefault();
          }
          closeOpenCustomSelect(true);
        }
      });
    }
  }

  function apiHeaders(extra = {}) {
    return Object.assign({ "X-Local-Token": TOKEN }, extra);
  }

  async function apiFetch(url, options = {}) {
    const opts = Object.assign({}, options);
    opts.headers = apiHeaders(options.headers || {});
    let resp;
    try {
      resp = await fetch(url, opts);
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw err;
      }
      const connEl = byId("status-connection");
      if (connEl) {
        connEl.textContent = "Server terputus";
      }
      const rawMsg = err && err.message ? err.message : "Failed to fetch";
      throw new Error(localizeErrorMessage(rawMsg));
    }
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      let errors = null;
      try {
        const body = await resp.json();
        if (body && typeof body.detail === "string") {
          detail = body.detail;
        }
        if (body && Array.isArray(body.errors)) {
          errors = body.errors;
        }
      } catch (_err) {
        // Keep status message if response is non-JSON.
      }
      if (resp.status === 409 && typeof activeResyncHandler === "function") {
        await activeResyncHandler();
      }
      const err = new Error(detail);
      err.status = resp.status;
      if (errors) {
        err.errors = errors;
      }
      throw err;
    }
    return resp;
  }

  function formatActiveModeLabel(snap) {
    const mode = (snap && snap.mode) || state.mode || "free";
    const freeEngine = (snap && snap.free_engine) || state.freeEngine || "google_free";
    if (mode === "free") {
      return freeEngine === "chrome_builtin"
        ? "Gratis On-Device · Chrome Translator"
        : "Gratis Otomatis";
    }
    const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
    const provSel = byId("ai-provider");
    const provId = (snap && snap.provider) || (provSel ? provSel.value : "gemini");
    const provMeta = catalog[provId] || {};
    const provLabel = provMeta.label || provId;
    const modelId = (snap && (snap.model_id || snap.model)) || "";
    const prefix = mode === "hybrid" ? "Campuran Pintar" : "AI Penuh";
    const baseLabel = modelId ? `${prefix} · ${provLabel} (${modelId})` : `${prefix} · ${provLabel}`;
    if (mode === "hybrid" && freeEngine === "chrome_builtin") {
      return `${baseLabel} + Chrome Translator`;
    }
    return baseLabel;
  }

  function updateActiveConfigBar(stepNum, snap) {
    const bar = byId("active-config-bar");
    if (!bar) {
      return;
    }
    const visible = stepNum === 3 || stepNum === 4;
    bar.classList.toggle("hidden", !visible);
    if (!visible) {
      return;
    }
    const gameEl = byId("active-config-game");
    if (gameEl) {
      const scanTitleEl = byId("scan-game-title");
      const title =
        state.gameTitle || (scanTitleEl && scanTitleEl.textContent) || "Proyek RPG Maker";
      const eng =
        state.engineDisplayName || (state.engine === "mz" ? "RPG Maker MZ" : "RPG Maker MV");
      gameEl.textContent = `${title} (${eng})`;
    }
    const targetEl = byId("active-config-target");
    if (targetEl) {
      targetEl.textContent = "EN → ID";
    }
    const modeEl = byId("active-config-mode");
    if (modeEl) {
      modeEl.textContent = formatActiveModeLabel(snap);
    }
  }

  function goToStep(stepNum) {
    state.currentStep = stepNum;
    if (stepNum > state.maxStep) {
      state.maxStep = stepNum;
    }
    for (let i = 1; i <= 4; i += 1) {
      const sec = byId(`step-${i}`);
      if (sec) {
        sec.classList.toggle("hidden", i !== stepNum);
      }
    }
    document.querySelectorAll(".step-pill").forEach((btn) => {
      const num = Number(btn.dataset.step);
      btn.setAttribute("aria-pressed", num === stepNum ? "true" : "false");
    });
    if (stepNum !== 4) {
      const edView = byId("result-editor-view");
      if (edView) edView.classList.add("hidden");
      const sumView = byId("result-summary-view");
      if (sumView) sumView.classList.remove("hidden");
    }
    applyUiLockState();
    updateActiveConfigBar(stepNum, state.lastJobSnap);
    if (stepNum === 2 && (state.mode === "ai" || state.mode === "hybrid")) {
      refreshEstimate();
      const provSel = byId("ai-provider");
      if (provSel && provSel.value === "ollama") {
        checkOllamaStatus();
      }
    }
  }

  function setBusy(btn, busy) {
    if (btn) {
      btn.disabled = busy;
    }
  }

  function updateInstallGuide(engine, externalFile = null) {
    const guide = byId("install-guide-box");
    if (!guide) {
      return;
    }
    if (externalFile) {
      const label = engine === "mz" ? "RPG Maker MZ" : "RPG Maker MV";
      guide.textContent = `Panduan pasang (${label} - Hendrix Localization): cadangkan file ${externalFile} asli, lalu ekstrak patch-id.zip ke folder utama game (sejajar .exe) untuk menimpanya tanpa mengubah folder data/.`;
    } else if (engine === "mz") {
      guide.textContent =
        "Panduan pasang (RPG Maker MZ): cadangkan folder data/ asli, lalu ekstrak patch-id.zip ke folder utama game (sejajar .exe) dan timpa folder data/.";
    } else {
      guide.textContent =
        "Panduan pasang (RPG Maker MV): cadangkan folder www/data/ asli, lalu ekstrak patch-id.zip ke folder utama game dan timpa folder www/data/ (atau data/ untuk proyek datar).";
    }
  }

  function renderScanSummary(summary, options = {}) {
    const opts = options || {};
    if (!opts.preserveJob) {
      if (state.sseController) {
        state.sseController.abort();
        state.sseController = null;
      }
      state.jobId = null;
      state.jobStatus = null;
      state.maxStep = 2;
      resetJobProgressUi();
    }
    state.scanId = summary.scan_id;
    state.engine = summary.engine || "mv";
    state.externalLocalizationFile = summary.external_localization_file || null;
    state.gameTitle = summary.game_title || "Proyek RPG Maker MV/MZ";
    state.engineDisplayName =
      summary.engine_display_name || (state.engine === "mz" ? "RPG Maker MZ" : "RPG Maker MV");
    byId("scan-game-title").textContent = state.gameTitle;
    const engineBadge = byId("scan-engine-badge");
    if (engineBadge) {
      engineBadge.textContent = state.engineDisplayName;
    }
    byId("scan-layout-kind").textContent = summary.layout_kind || "data";
    byId("scan-data-dir").textContent = summary.data_dir || "-";
    byId("stat-total-units").textContent = formatNumber(summary.translatable_units);
    byId("stat-dialogues").textContent = formatNumber(summary.dialogue_blocks);
    byId("stat-choices").textContent = formatNumber(summary.choice_groups);
    byId("stat-scrolls").textContent = formatNumber(summary.scroll_blocks);
    byId("stat-displaynames").textContent = formatNumber(summary.display_names_count);
    byId("stat-protected").textContent = formatNumber(summary.protected_logic_count);

    const plugins = Array.isArray(summary.active_plugins) ? summary.active_plugins : [];
    const mapCount =
      typeof summary.map_files_count === "number"
        ? summary.map_files_count
        : summary.display_names_count || 0;
    const compactTotal = byId("scan-compact-total");
    if (compactTotal) {
      compactTotal.textContent = `${formatNumber(summary.translatable_units)} teks`;
    }
    const compactBreakdown = byId("scan-compact-breakdown");
    if (compactBreakdown) {
      compactBreakdown.textContent = `(${formatNumber(summary.dialogue_blocks)} dialog · ${formatNumber(summary.choice_groups)} pilihan · ${formatNumber(mapCount)} map · ${formatNumber(plugins.length)} plugin)`;
    }
    const detailsSummary = byId("scan-details-summary");
    if (detailsSummary) {
      detailsSummary.textContent = `Lihat rincian teks game & ${formatNumber(plugins.length)} plugin terdeteksi`;
    }
    const detailsDisclosure = byId("scan-details-disclosure");
    if (detailsDisclosure && !opts.preserveJob) {
      detailsDisclosure.open = false;
    }

    const engineNotes = byId("scan-engine-notes");
    if (engineNotes) {
      const noteParts = [];
      const speakerUnits = summary.speaker_name_units || 0;
      const mzSkipped = summary.mz_plugin_commands_skipped || 0;
      const encAssets = summary.encrypted_asset_count || 0;
      if (encAssets > 0) {
        const extLabel = state.engine === "mz" ? ".png_" : ".rpgmvp";
        noteParts.push(`${formatNumber(encAssets)} aset gambar terkunci (${extLabel}) aman tidak diubah`);
      }
      if (state.engine === "mz" || speakerUnits > 0) {
        noteParts.push(`Nama pembicara: ${formatNumber(speakerUnits)} teks`);
      }
      if (state.engine === "mz" || mzSkipped > 0) {
        noteParts.push(`Perintah plugin aman dilewati: ${formatNumber(mzSkipped)}`);
      }
      if (noteParts.length > 0) {
        engineNotes.textContent = `Catatan ${state.engine.toUpperCase()}: ${noteParts.join(" · ")}.`;
        engineNotes.classList.remove("hidden");
      } else {
        engineNotes.textContent = "";
        engineNotes.classList.add("hidden");
      }
    }

    const plugWrap = byId("scan-plugins-list");
    plugWrap.replaceChildren();
    const maxPluginChips = 50;
    if (plugins.length === 0) {
      const empty = document.createElement("span");
      empty.className = "hint";
      empty.textContent = "Tidak ada plugin aktif terdeteksi.";
      plugWrap.appendChild(empty);
    } else {
      plugins.slice(0, maxPluginChips).forEach((name) => {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = name;
        plugWrap.appendChild(chip);
      });
      if (plugins.length > maxPluginChips) {
        const moreChip = document.createElement("span");
        moreChip.className = "chip";
        moreChip.textContent = `+${plugins.length - maxPluginChips} lainnya`;
        plugWrap.appendChild(moreChip);
      }
    }

    updateInstallGuide(state.engine, state.externalLocalizationFile);

    byId("profile-yaml").value = summary.style_profile_yaml || "";
    const profDisclosure = byId("profiler-disclosure");
    if (profDisclosure) {
      profDisclosure.open = Boolean(summary.style_profile_yaml);
    }
    renderCost(summary.estimated_cost);
    persistSessionState();
    if (!opts.skipStepChange) {
      goToStep(2);
    }
    if (!opts.silent && bc) {
      bc.postMessage({ type: "scan", scanId: state.scanId });
    }
  }

  function renderCost(est) {
    if (!est) {
      return;
    }
    const minStr = Number(est.min_usd || 0).toFixed(4);
    const maxStr = Number(est.max_usd || 0).toFixed(4);
    byId("ai-cost-range").textContent = `$${minStr} - $${maxStr}`;
    byId("ai-cost-tokens").textContent = `${formatNumber(est.input_tokens || 0)} token perkiraan`;
    const aiUnits = Number(est.ai_units || 0);
    const freeUnits = Number(est.free_units || 0);
    const hasHybridBreakdown = est.mode === "hybrid" || (freeUnits > 0 && aiUnits > 0);
    const baseNote =
      est.provider === "ollama"
        ? "Lokal 100% gratis (tanpa biaya API)"
        : "Perkiraan awal biaya AI";
    byId("ai-cost-note").textContent = hasHybridBreakdown
      ? `${formatNumber(aiUnits)} teks AI · ${formatNumber(freeUnits)} teks gratis $0 · ${baseNote}`
      : baseNote;

    const rpdEl = byId("ai-cost-rpd");
    if (rpdEl) {
      const reqs = est.estimated_requests;
      const limit = est.rpd_limit;
      if (reqs !== null && reqs !== undefined && Number(reqs) > 0) {
        const reqNum = Number(reqs);
        const hasLimit = limit !== null && limit !== undefined && Number(limit) > 0;
        const overLimit = hasLimit && reqNum > Number(limit);
        if (overLimit) {
          rpdEl.textContent = `~${formatNumber(reqNum)} dari ${formatNumber(limit)} batas harian — Melebihi kuota harian; pilih Campuran Pintar atau lanjutkan bertahap.`;
        } else if (hasLimit) {
          rpdEl.textContent = `~${formatNumber(reqNum)} dari ${formatNumber(limit)} batas harian`;
        } else {
          rpdEl.textContent = `~${formatNumber(reqNum)} permintaan AI`;
        }
        rpdEl.classList.toggle("is-warn", overLimit);
        rpdEl.classList.remove("hidden");
      } else {
        rpdEl.textContent = "";
        rpdEl.classList.remove("is-warn");
        rpdEl.classList.add("hidden");
      }
    }
  }

  async function refreshEstimate() {
    if (!state.scanId) {
      return;
    }
    const provider = byId("ai-provider").value;
    const model = byId("ai-model").value.trim() || null;
    const mode = state.mode === "hybrid" ? "hybrid" : "ai";
    const billing_tier = provider === "gemini" ? state.geminiBillingTier : "free";
    try {
      const resp = await apiFetch("/api/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scan_id: state.scanId, provider, model, mode, billing_tier }),
      });
      renderCost(await resp.json());
    } catch (err) {
      showAlert(err.message);
    }
  }

  async function fetchCredentialStatuses() {
    const resp = await apiFetch("/api/credentials");
    const all = await resp.json();
    state.credentialsCache = all || {};
    return state.credentialsCache;
  }

  function setCredTestBadge(text, variant = "muted") {
    const badge = byId("cred-test-badge");
    if (!badge) {
      return;
    }
    badge.textContent = text || "";
    badge.classList.toggle("hidden", !text);
    badge.classList.toggle("status-tag-muted", variant === "muted");
    badge.classList.toggle("status-tag-warn", variant === "warn");
    badge.classList.toggle("status-tag-danger", variant === "danger");
  }

  function renderCredentialPool(provider, st) {
    const listEl = byId("cred-keys-list");
    if (!listEl) {
      return;
    }
    const keys = st && Array.isArray(st.masked_keys) ? st.masked_keys : [];
    listEl.replaceChildren();
    if (keys.length === 0) {
      listEl.classList.add("hidden");
      return;
    }
    listEl.classList.remove("hidden");
    keys.forEach((item) => {
      const row = document.createElement("div");
      row.className = "cred-key-row";

      const meta = document.createElement("div");
      meta.className = "cred-key-meta";
      const code = document.createElement("code");
      code.textContent = item.masked_preview || "****";
      const info = document.createElement("small");
      info.textContent = item.label ? `${item.label} · ${item.source}` : item.source || "";
      meta.append(code, info);

      const actions = document.createElement("div");
      actions.className = "cred-key-actions";

      const testBtn = document.createElement("button");
      testBtn.type = "button";
      testBtn.className = "btn btn-soft btn-compact";
      testBtn.textContent = "Tes";
      testBtn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        testCredentialForProvider(provider, { keyId: item.id, triggerBtn: testBtn });
      });
      actions.appendChild(testBtn);

      if (item.source !== "env") {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-text-danger btn-compact";
        delBtn.textContent = "Hapus";
        delBtn.addEventListener("click", async () => {
          if (isMutationLocked()) {
            return;
          }
          hideAlert();
          try {
            await apiFetch(
              `/api/credentials/${encodeURIComponent(provider)}/keys/${encodeURIComponent(item.id)}`,
              { method: "DELETE" }
            );
            await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
          } catch (err) {
            showAlert(err.message);
          }
        });
        actions.appendChild(delBtn);
      }

      row.append(meta, actions);
      listEl.appendChild(row);
    });
  }

  async function testCredentialForProvider(provider, opts = {}) {
    hideAlert();
    const { keyInputEl = null, keyId = null, triggerBtn = null } = opts;
    const payload = { provider, base_url: getAiBaseUrl(provider) };
    if (keyId) {
      payload.key_id = keyId;
    } else if (keyInputEl && keyInputEl.value.trim()) {
      payload.api_key = keyInputEl.value.trim();
    }
    setBusy(triggerBtn, true);
    setCredTestBadge("Menguji...", "muted");
    try {
      const resp = await apiFetch("/api/credentials/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const res = await resp.json();
      if (res.status === "valid") {
        const lat = typeof res.latency_ms === "number" ? ` (${res.latency_ms}ms)` : "";
        setCredTestBadge(`Valid${lat}`, "ok");
      } else if (res.status === "rate_limited") {
        setCredTestBadge("Limit 429", "warn");
      } else if (res.status === "invalid") {
        setCredTestBadge("Tidak Valid", "danger");
        if (res.detail) {
          showAlert(res.detail);
        }
      } else {
        setCredTestBadge("Tidak Terjangkau", "warn");
        if (res.detail) {
          showAlert(res.detail);
        }
      }
    } catch (err) {
      setCredTestBadge("Gagal Tes", "danger");
      showAlert(err.message);
    } finally {
      setBusy(triggerBtn, false);
    }
  }

  async function addPoolKeyForProvider(provider, keyInputEl) {
    hideAlert();
    const key = keyInputEl ? keyInputEl.value.trim() : "";
    if (!key) {
      showAlert("API key tidak boleh kosong.");
      return;
    }
    try {
      await apiFetch(`/api/credentials/${encodeURIComponent(provider)}/keys`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: key, persist: state.persistMode }),
      });
      if (keyInputEl) {
        keyInputEl.value = "";
      }
      await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
      showAlert("Key cadangan ditambahkan ke pool.", "info");
    } catch (err) {
      showAlert(err.message);
    }
  }

  function syncPersistPills(mode) {
    state.persistMode = mode === "keyring" ? "keyring" : "session";
    document.querySelectorAll(".persist-pill").forEach((p) => {
      p.setAttribute("aria-pressed", p.dataset.persist === state.persistMode ? "true" : "false");
    });
  }

  function syncCredPoolDrawer(keyCount) {
    const drawer = byId("cred-pool-drawer");
    const toggleBtn = byId("btn-toggle-pool-keys");
    const hasPool = Number(keyCount || 0) > 1;
    const open = hasPool || state.poolDrawerExpanded;
    if (drawer) {
      drawer.classList.toggle("hidden", !open);
    }
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
      toggleBtn.textContent = hasPool
        ? `Kunci cadangan aktif (${Number(keyCount)} kunci)`
        : open
          ? "Sembunyikan kunci cadangan"
          : "+ Tambah kunci cadangan (maks 10)";
    }
  }

  async function refreshCredentials() {
    const provider = byId("ai-provider").value;
    const isOllama = provider === "ollama";
    byId("credential-panel").classList.toggle("hidden", isOllama);
    byId("base-url-group").classList.toggle(
      "hidden",
      provider !== "ollama" && provider !== "openai_compat"
    );
    if (isOllama) {
      return;
    }
    try {
      const all = await fetchCredentialStatuses();
      const st = all[provider];
      if (!state.persistTouched && st && typeof st.keyring_available === "boolean") {
        syncPersistPills(st.keyring_available ? "keyring" : "session");
      }
      const badge = byId("cred-status-badge");
      const delBtn = byId("btn-delete-cred");
      const count = Number((st && st.key_count) || 0);
      if (st && st.configured) {
        const srcLabel =
          st.source === "keyring"
            ? "tersimpan di komputer"
            : st.source === "env"
              ? "variabel sistem"
              : "sesi ini";
        badge.textContent =
          count > 1 ? `${count} kunci (${srcLabel})` : `Siap (${srcLabel})`;
        badge.classList.remove("badge-muted", "status-tag-muted");
      } else {
        badge.textContent = "Belum diatur";
        badge.classList.add("badge-muted", "status-tag-muted");
      }
      if (delBtn) {
        delBtn.classList.toggle("hidden", count === 0);
      }
      syncCredPoolDrawer(count);
      renderCredentialPool(provider, st);
      renderFallbackChain();
    } catch (_err) {
      // Ignore transient startup checks before interaction.
    }
  }

  async function refreshResumeCredentials() {
    const provSel = byId("resume-provider");
    const baseGroup = byId("resume-base-url-group");
    const credGroup = byId("resume-cred-group");
    if (!provSel) {
      return;
    }
    const provider = provSel.value;
    if (baseGroup) {
      baseGroup.classList.toggle("hidden", provider !== "ollama" && provider !== "openai_compat");
    }
    if (!credGroup) {
      return;
    }
    if (provider === "ollama") {
      credGroup.classList.add("hidden");
      return;
    }
    try {
      const all = await fetchCredentialStatuses();
      const st = all[provider];
      credGroup.classList.toggle("hidden", Boolean(st && st.configured));
    } catch (_err) {
      const cached = state.credentialsCache[provider];
      credGroup.classList.toggle("hidden", Boolean(cached && cached.configured));
    }
  }

  async function saveCredentialForProvider(provider, keyInputEl) {
    hideAlert();
    const key = keyInputEl ? keyInputEl.value.trim() : "";
    if (!key) {
      showAlert("API key tidak boleh kosong.");
      return;
    }
    try {
      await apiFetch("/api/credentials", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider, api_key: key, persist: state.persistMode }),
      });
      if (keyInputEl) {
        keyInputEl.value = "";
      }
      await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
      showAlert("API key tersimpan aman.", "info");
    } catch (err) {
      showAlert(err.message);
    }
  }

  function getAiStartIdleLabel(mode) {
    return mode === "hybrid" ? "Mulai Campuran Pintar" : "Mulai dengan AI Penuh";
  }

  function setMode(mode) {
    const normalized = mode === "hybrid" || mode === "ai" ? mode : "free";
    state.mode = normalized;
    const isFree = normalized === "free";
    const isHybrid = normalized === "hybrid";
    const isAi = normalized === "ai";

    const tabs = [
      { id: "tab-mode-free", active: isFree },
      { id: "tab-mode-hybrid", active: isHybrid },
      { id: "tab-mode-ai", active: isAi },
    ];
    tabs.forEach(({ id, active }) => {
      const el = byId(id);
      if (el) {
        el.setAttribute("aria-pressed", active ? "true" : "false");
        el.setAttribute("aria-selected", active ? "true" : "false");
      }
    });

    byId("panel-mode-free").classList.toggle("hidden", !isFree);
    byId("panel-mode-ai").classList.toggle("hidden", isFree);

    const hybridNote = byId("hybrid-routing-note");
    if (hybridNote) {
      hybridNote.classList.toggle("hidden", !isHybrid);
    }
    const hybridFreeGroup = byId("hybrid-free-engine-group");
    if (hybridFreeGroup) {
      hybridFreeGroup.classList.toggle("hidden", !isHybrid);
    }
    const aiBtnLabel = byId("btn-start-ai-label");
    if (aiBtnLabel && !state.isStartingJob) {
      aiBtnLabel.textContent = getAiStartIdleLabel(normalized);
    }
  }

  function supportsChromeTranslator() {
    return (
      typeof self !== "undefined" &&
      "Translator" in self &&
      Boolean(self.Translator) &&
      typeof self.Translator.create === "function"
    );
  }

  function setChromeDownloadStatus(text) {
    ["chrome-download-status", "hybrid-chrome-download-status"].forEach((id) => {
      const el = byId(id);
      if (el) {
        el.textContent = text || "";
        el.classList.toggle("hidden", !text);
      }
    });
  }

  function setChromeNotice(text) {
    ["chrome-translator-notice", "hybrid-chrome-translator-notice"].forEach((id) => {
      const el = byId(id);
      if (el) {
        el.textContent = text || "";
        el.classList.toggle("hidden", !text);
      }
    });
  }

  function setFreeEngine(engine) {
    const normalized = engine === "chrome_builtin" ? "chrome_builtin" : "google_free";
    if (normalized === "chrome_builtin" && !supportsChromeTranslator()) {
      state.freeEngine = "google_free";
    } else {
      state.freeEngine = normalized;
    }
    document.querySelectorAll(".free-engine-pill").forEach((btn) => {
      const pillEngine = btn.dataset.freeEngine || "google_free";
      btn.setAttribute("aria-pressed", pillEngine === state.freeEngine ? "true" : "false");
    });
  }

  async function initChromeTranslatorSupport() {
    const pills = Array.from(document.querySelectorAll(".free-engine-pill"));
    const chromePills = pills.filter((btn) => btn.dataset.freeEngine === "chrome_builtin");
    if (!supportsChromeTranslator()) {
      state.chromeAvailability = "unsupported";
      chromePills.forEach((btn) => {
        btn.setAttribute("aria-disabled", "true");
        btn.disabled = true;
      });
      setChromeNotice("Tersedia di Google Chrome 138+ / Microsoft Edge 148+ desktop.");
      setFreeEngine("google_free");
      return;
    }

    chromePills.forEach((btn) => {
      btn.removeAttribute("aria-disabled");
      btn.disabled = false;
    });
    if (typeof self.Translator.availability === "function") {
      try {
        const avail = await self.Translator.availability({
          sourceLanguage: "en",
          targetLanguage: "id",
        });
        state.chromeAvailability = avail || "available";
        if (avail === "unavailable") {
          chromePills.forEach((btn) => {
            btn.setAttribute("aria-disabled", "true");
            btn.disabled = true;
          });
          setChromeNotice("Pasangan bahasa EN ke ID belum tersedia pada perangkat ini.");
          setFreeEngine("google_free");
        } else if (avail === "downloadable") {
          setChromeNotice("Paket bahasa EN ke ID akan diunduh otomatis saat tombol Mulai diklik.");
        } else {
          setChromeNotice("");
        }
      } catch (_err) {
        state.chromeAvailability = "unknown";
      }
    }
  }

  function destroyChromeTranslator() {
    if (state.chromeBridgeController) {
      state.chromeBridgeController.abort();
      state.chromeBridgeController = null;
    }
    state.chromeBridgeJobId = null;
    if (state.chromeTranslator) {
      try {
        if (typeof state.chromeTranslator.destroy === "function") {
          state.chromeTranslator.destroy();
        }
      } catch (_err) {
        // Ignore cleanup errors on already-closed translator instances.
      }
      state.chromeTranslator = null;
    }
    setChromeDownloadStatus("");
  }

  async function prepareChromeTranslatorForGesture(mode) {
    if (!supportsChromeTranslator()) {
      throw new Error(
        "Chrome Built-in Translator tidak didukung di browser ini. Tersedia di Google Chrome 138+ / Microsoft Edge 148+ desktop."
      );
    }
    destroyChromeTranslator();
    const labelId = mode === "free" ? "btn-start-free-label" : "btn-start-ai-label";
    const labelEl = byId(labelId);
    const updateProgress = (pctText) => {
      const msg = pctText
        ? `Mengunduh paket bahasa Chrome (${pctText})...`
        : "Menyiapkan Chrome Built-in Translator...";
      setChromeDownloadStatus(msg);
      if (labelEl) {
        labelEl.textContent = msg;
      }
    };
    updateProgress("");
    const translator = await self.Translator.create({
      sourceLanguage: "en",
      targetLanguage: "id",
      monitor(m) {
        if (m && typeof m.addEventListener === "function") {
          m.addEventListener("downloadprogress", (evt) => {
            const loaded = Number(evt && evt.loaded ? evt.loaded : 0);
            const total = Number(evt && evt.total ? evt.total : 0);
            const pct =
              total > 0
                ? Math.min(100, Math.round((loaded / total) * 100))
                : Math.min(100, Math.round(loaded * 100));
            updateProgress(`${pct}%`);
          });
        }
      },
    });
    state.chromeTranslator = translator;
    setChromeDownloadStatus("");
    return translator;
  }

  async function runChromeBridgeLoop(jobId) {
    const translator = state.chromeTranslator;
    if (!translator) {
      return;
    }
    if (state.chromeBridgeController) {
      state.chromeBridgeController.abort();
    }
    const ctrl = new AbortController();
    state.chromeBridgeController = ctrl;
    state.chromeBridgeJobId = jobId;

    try {
      while (state.jobId === jobId && state.chromeTranslator === translator && !ctrl.signal.aborted) {
        const pollResp = await apiFetch(
          `/api/jobs/${encodeURIComponent(jobId)}/client-batch`,
          { signal: ctrl.signal }
        );
        const batch = await pollResp.json();
        if (!batch || batch.status === "done") {
          break;
        }
        if (batch.status === "idle") {
          if (state.jobStatus === "paused" || ["completed", "cancelled", "failed"].includes(state.jobStatus)) {
            break;
          }
          await new Promise((resolve) => setTimeout(resolve, 150));
          continue;
        }
        if (batch.status !== "batch" || !Array.isArray(batch.texts)) {
          continue;
        }

        const translations = [];
        const failedIndices = [];
        let fatalError = null;

        for (let i = 0; i < batch.texts.length; i += 1) {
          if (ctrl.signal.aborted || state.chromeTranslator !== translator) {
            fatalError = "Sesi Chrome Translator dihentikan.";
            break;
          }
          const text = String(batch.texts[i] ?? "");
          try {
            if (
              typeof translator.measureInputUsage === "function" &&
              typeof translator.inputQuota === "number" &&
              Number.isFinite(translator.inputQuota)
            ) {
              const usage = await translator.measureInputUsage(text);
              if (Number.isFinite(usage) && usage > translator.inputQuota) {
                failedIndices.push(i);
                translations.push("");
                continue;
              }
            }
            const translated = await translator.translate(text);
            translations.push(String(translated ?? ""));
          } catch (itemErr) {
            const errName = itemErr && itemErr.name ? itemErr.name : "";
            const errMsg = itemErr && itemErr.message ? itemErr.message : String(itemErr || "");
            if (errName === "QuotaExceededError" || /quota/i.test(errMsg)) {
              failedIndices.push(i);
              translations.push("");
              continue;
            }
            if (errName === "InvalidStateError" || errName === "NotSupportedError" || errName === "NotReadableError") {
              fatalError = errMsg || errName;
              break;
            }
            failedIndices.push(i);
            translations.push("");
          }
        }

        if (ctrl.signal.aborted) {
          break;
        }

        const submitPayload = {
          batch_id: batch.batch_id,
          translations,
          failed_indices: failedIndices,
        };
        if (fatalError) {
          submitPayload.error = fatalError;
        }
        await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/client-batch`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(submitPayload),
          signal: ctrl.signal,
        });
        if (fatalError) {
          break;
        }
      }
    } catch (err) {
      if (!err || err.name !== "AbortError") {
        // Bridge pause/error state is surfaced through JobSnapshot SSE.
      }
    } finally {
      if (state.chromeTranslator === translator) {
        destroyChromeTranslator();
      }
    }
  }

  function formatPauseSummary(snap) {
    const done = snap.completed_units || 0;
    const total = snap.total_units || 0;
    const rawErr = typeof snap.error === "string" ? snap.error.trim() : "";
    const lowerErr = rawErr.toLowerCase();
    const pauseReason = snap.pause_reason || "";
    let reason = "Terjemahan dijeda secara manual.";
    if (pauseReason === "payment_required") {
      reason = "Kredit atau saldo provider habis.";
    } else if (pauseReason === "quota_rpd") {
      if (snap.free_engine === "chrome_builtin" && rawErr) {
        reason = localizeErrorMessage(rawErr, { provider: snap.provider });
      } else {
        reason = "Kuota harian (RPD) atau batas laju provider tercapai.";
      }
    } else if (pauseReason === "auth_error") {
      reason = "API key tidak valid atau ditolak provider (HTTP 401).";
    } else if (rawErr) {
      if (lowerErr.includes("402") || lowerErr.includes("credit") || lowerErr.includes("saldo")) {
        reason = "Kredit atau saldo provider habis (HTTP 402).";
      } else if (
        lowerErr.includes("429") ||
        lowerErr.includes("rpd") ||
        lowerErr.includes("quota") ||
        lowerErr.includes("kuota") ||
        lowerErr.includes("rate limit")
      ) {
        reason = "Kuota harian (RPD) atau batas laju provider tercapai.";
      } else {
        reason = localizeErrorMessage(rawErr, { provider: snap.provider });
      }
    }
    return `${reason} ${formatNumber(done)} / ${formatNumber(total)} unit aman tersimpan di cache.`;
  }

  function syncResumePanelForPause(snap) {
    const summaryEl = byId("resume-summary-text");
    if (summaryEl) {
      summaryEl.textContent = formatPauseSummary(snap);
    }
    if (state.resumePausedJobId === snap.job_id) {
      return;
    }
    state.resumePausedJobId = snap.job_id;
    if (snap.billing_tier === "paid" || snap.billing_tier === "free") {
      setGeminiBillingTier(snap.billing_tier);
    }
    const modeSel = byId("resume-mode");
    if (modeSel) {
      modeSel.value = snap.mode === "hybrid" ? "hybrid" : "ai";
    }
    const provSel = byId("resume-provider");
    if (provSel) {
      const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
      const preferred = snap.provider && catalog[snap.provider] ? snap.provider : provSel.value;
      populateProviderSelect(provSel, catalog, preferred, true);
      applyResumeProviderPresets(provSel.value);
    }
    syncCustomSelect(modeSel);
    const disclosure = byId("resume-switch-disclosure");
    if (disclosure) {
      disclosure.open = Boolean(snap.error);
    }
    refreshResumeCredentials();
  }

  function setResumeBusy(busy) {
    state.isResumingJob = busy;
    ["btn-resume-same", "btn-resume-free", "btn-resume-switch", "btn-job-resume"].forEach((id) => {
      const btn = byId(id);
      if (btn) {
        btn.disabled = busy;
      }
    });
  }

  function applyJobSnapshot(snap) {
    state.jobStatus = snap.status;
    const total = snap.total_units || 0;
    const done = snap.completed_units || 0;
    let pct = 0;
    if (snap.status === "completed") {
      pct = 100;
    } else if (typeof snap.progress_percent === "number") {
      pct = Math.max(0, Math.min(99, Math.round(snap.progress_percent)));
    } else if (total > 0) {
      pct = done >= total ? 95 : Math.min(94, Math.floor((done / total) * 95));
    }

    const isPaused = snap.status === "paused";
    const isTerminal = ["completed", "cancelled", "failed"].includes(snap.status);
    if (isPaused || isTerminal) {
      state.isPausingJob = false;
      destroyChromeTranslator();
    }
    if (isTerminal) {
      state.isCancellingJob = false;
    }

    const buildPhases = ["finalizing", "layout", "qa", "packaging", "exporting"];
    const isBuildPhase = snap.status === "running" && buildPhases.includes(snap.phase || "");
    const phaseText = typeof snap.phase_detail === "string" ? snap.phase_detail.trim() : "";

    byId("job-progress").value = pct;
    byId("live-progress-pct").textContent = `${pct}%`;
    if (state.isCancellingJob && !isTerminal) {
      byId("live-status-label").textContent = "Membatalkan...";
    } else {
      byId("live-status-label").textContent =
        isBuildPhase && phaseText ? phaseText : `Status: ${snap.status.toUpperCase()}`;
    }
    const phaseDetailEl = byId("live-phase-detail");
    if (phaseDetailEl) {
      if (state.isCancellingJob && !isTerminal) {
        phaseDetailEl.textContent = "Menghentikan proses & menyimpan progres cache…";
        phaseDetailEl.classList.remove("hidden");
      } else if (state.isPausingJob && !isPaused && !isTerminal) {
        phaseDetailEl.textContent = "Menunggu unit aktif selesai untuk jeda aman…";
        phaseDetailEl.classList.remove("hidden");
      } else {
        const showPhaseDetail =
          Boolean(phaseText) &&
          !isBuildPhase &&
          (snap.status === "running" || snap.status === "queued");
        phaseDetailEl.textContent = showPhaseDetail ? phaseText : "";
        phaseDetailEl.classList.toggle("hidden", !showPhaseDetail);
      }
    }
    byId("live-current-file").textContent = snap.current_file || "-";
    byId("live-completed").textContent = `${formatNumber(done)} / ${formatNumber(total)}`;
    byId("live-translated").textContent = formatNumber(snap.translated_units || 0);
    byId("live-cache-hits").textContent = formatNumber(snap.cache_hits || 0);
    byId("live-retries").textContent = formatNumber(snap.retries || 0);
    byId("live-quarantined").textContent = formatNumber(snap.quarantined_units || 0);
    byId("live-skipped").textContent = formatNumber(snap.skipped_units || 0);

    const prevSnap = state.lastJobSnap;
    const sameJob = Boolean(prevSnap && prevSnap.job_id === snap.job_id);
    const wasRunning = Boolean(prevSnap && prevSnap.status === "running");
    const localRunningElapsed = sameJob && wasRunning ? getLiveElapsedSeconds(prevSnap) : 0;

    state.lastJobSnap = snap;
    const serverElapsed = Math.max(0, Number(snap.elapsed_seconds || 0));
    if (snap.status === "running") {
      const nowMs = Date.now();
      let targetElapsed = serverElapsed;
      if (
        typeof snap.active_started_at_ms === "number" &&
        Number.isFinite(snap.active_started_at_ms) &&
        snap.active_started_at_ms > 0
      ) {
        const anchoredSec = Math.max(0, (nowMs - snap.active_started_at_ms) / 1000);
        targetElapsed = Math.max(serverElapsed, anchoredSec);
      }
      if (sameJob && wasRunning && localRunningElapsed > targetElapsed) {
        targetElapsed = localRunningElapsed;
      }
      state.jobElapsedBase = targetElapsed;
      state.jobElapsedAnchorMs = nowMs;
    } else {
      state.jobElapsedBase = serverElapsed;
      state.jobElapsedAnchorMs = 0;
    }
    const speedEl = byId("live-speed");
    if (speedEl) {
      speedEl.textContent =
        typeof snap.units_per_minute === "number" && snap.units_per_minute > 0
          ? `${snap.units_per_minute.toLocaleString("id-ID", { maximumFractionDigits: 1 })} unit/mnt`
          : "— unit/mnt";
    }
    const hasNumericEta =
      snap.status === "running" &&
      typeof snap.eta_seconds === "number" &&
      Number.isFinite(snap.eta_seconds) &&
      snap.eta_seconds > 0;
    state.jobEtaBase = hasNumericEta ? snap.eta_seconds : null;
    const etaEl = byId("live-eta");
    if (etaEl) {
      if (hasNumericEta) {
        etaEl.textContent = formatClockDuration(snap.eta_seconds);
      } else if (
        snap.status === "running" &&
        !isBuildPhase &&
        snap.phase === "translating" &&
        (snap.eta_seconds == null || snap.eta_seconds <= 0)
      ) {
        etaEl.textContent = "Menghitung…";
      } else {
        etaEl.textContent = "—";
      }
    }
    const elapsedNow = getLiveElapsedSeconds(snap);
    const elapsedEl = byId("live-elapsed");
    if (elapsedEl) {
      elapsedEl.textContent = formatClockDuration(elapsedNow);
    }
    renderTelemetryPanel("live", snap, elapsedNow);
    if (snap.status === "running") {
      startJobTicker();
    } else {
      stopJobTicker();
    }

    const stageTitles = {
      completed: "Terjemahan Selesai",
      cancelled: "Terjemahan Dibatalkan",
      failed: "Terjemahan Gagal",
      paused: "Penerjemahan Dijeda",
    };
    const stageDescs = {
      completed: "Proses penerjemahan selesai. Lanjutkan ke tahap Hasil untuk mengunduh patch.",
      cancelled: "Penerjemahan dihentikan sebelum selesai.",
      failed: "Terjadi kendala saat menerjemahkan. Periksa pesan peringatan di atas.",
      paused: "Progres aman tersimpan di cache. Pilih cara melanjutkan di bawah ini.",
    };
    byId("live-stage-title").textContent = isBuildPhase
      ? "Menyusun Patch & Laporan"
      : stageTitles[snap.status] || "Sedang Menerjemahkan";
    byId("live-stage-desc").textContent = isBuildPhase
      ? "Terjemahan unit selesai. Sedang menyusun layout, memvalidasi JSON, dan mengemas arsip patch."
      : stageDescs[snap.status] ||
        "Berjalan di latar belakang. Anda aman menyegarkan halaman atau membuka tab lain.";

    const pauseBtn = byId("btn-job-pause");
    pauseBtn.classList.toggle("hidden", isPaused || isTerminal || isBuildPhase);
    pauseBtn.disabled = state.isPausingJob || state.isCancellingJob;
    pauseBtn.textContent = state.isPausingJob ? "Menjeda..." : "Jeda";

    byId("btn-job-resume").classList.add("hidden");

    const cancelBtn = byId("btn-job-cancel");
    cancelBtn.classList.toggle("hidden", isTerminal);
    cancelBtn.disabled = state.isCancellingJob;
    cancelBtn.textContent = state.isCancellingJob ? "Membatalkan..." : "Batalkan";

    const backSettingsBtn = byId("btn-job-back-settings");
    if (backSettingsBtn) {
      backSettingsBtn.classList.toggle("hidden", snap.status !== "failed");
    }

    const resumePanel = byId("resume-switch-panel");
    if (resumePanel) {
      resumePanel.classList.toggle("hidden", !isPaused);
      if (isPaused) {
        syncResumePanelForPause(snap);
      } else {
        state.resumePausedJobId = null;
      }
    }

    if (snap.status === "failed" && snap.error) {
      const localizedError = localizeErrorMessage(snap.error, { provider: snap.provider });
      const alertText = localizedError.startsWith("Penerjemahan gagal:")
        ? localizedError
        : `Penerjemahan gagal: ${localizedError}`;
      showAlert(alertText, "error", { skipLocalize: true });
    } else if (snap.status === "paused" && snap.error) {
      showAlert(snap.error, "error", { provider: snap.provider });
    }
    if (snap.status === "completed") {
      state.maxStep = 4;
      renderTelemetryPanel("result", snap, Number(snap.elapsed_seconds || 0));
      loadJobSummary(snap.job_id);
    }
    applyUiLockState();
    updateActiveConfigBar(state.currentStep, snap);
  }

  const QA_FLAG_LABELS = {
    qa_stiff_dialogue_formal_words_warning: "Dialog terasa agak formal/kaku",
    qa_adj_sekali_warning: "Terlalu sering memakai kata \"sekali\"",
    qa_hapax_consonant_anomaly: "Ada kata asing / dugaan typo",
    qa_untranslated_exact: "Belum diterjemahkan (masih bahasa asal)",
    qa_high_english_overlap: "Masih banyak kata berbahasa Inggris",
    qa_still_english: "Kalimat masih berbahasa Inggris",
    qa_length_ratio: "Panjang terjemahan tidak seimbang",
    qa_empty_translation: "Hasil terjemahan kosong",
    qa_lost_number: "Angka di teks asli hilang/berubah",
    qa_punctuation_drift: "Tanda baca berubah drastis",
    qa_glossary_mismatch: "Istilah tidak sesuai kamus",
    qa_repetition: "Kata atau frasa berulang tidak wajar",
    qa_forbidden_word: "Mengandung kata yang dilarang aturan QA",
    qa_forbidden_format: "Format penulisan tidak sesuai aturan QA",
    qa_end_punctuation_mismatch: "Tanda baca akhir kalimat berbeda",
    qa_emoji_parity: "Jumlah simbol/emoji tidak cocok",
    qa_choice_condition_leak: "Syarat kode pilihan bocor ke teks",
    qa_glued_entity: "Kata atau nama tokoh menempel tanpa spasi",
    qa_lowercase_pronoun_boundary: "Huruf kapital kata ganti/awal tidak tepat",
    qa_tag_leak: "Kode atau tag internal game bocor ke teks",
    qa_script_leak: "Potongan skrip game bocor ke teks",
    qa_pronoun_mix: "Kata sapaan/ganti orang tidak konsisten",
    qa_midword_truncation: "Ada kata yang terpotong di tengah",
    qa_cek_kata_warning: "Kata tidak baku terdeteksi",
    qa_narrator_slang_warning: "Narasi memakai kata terlalu santai/slang",
  };

  const QA_STRUCTURAL_FLAGS = new Set([
    "qa_tag_leak",
    "qa_script_leak",
    "qa_choice_condition_leak",
    "qa_lost_number",
    "qa_empty_translation",
    "qa_midword_truncation",
    "qa_forbidden_format",
  ]);

  function humanizeQaFlag(rawFlag, isQuarantine = false) {
    const raw = String(rawFlag || "").trim();
    if (!raw) {
      return isQuarantine ? "Baris dikarantina: kode game dilindungi" : "Catatan kualitas";
    }
    if (QA_FLAG_LABELS[raw]) {
      return QA_FLAG_LABELS[raw];
    }
    const lower = raw.toLowerCase();
    if (isQuarantine) {
      if (
        lower.includes("escape") ||
        lower.includes("placeholder") ||
        lower.includes("code") ||
        lower.includes("tag")
      ) {
        return "Baris dikarantina: kode/tag game dilindungi";
      }
      if (!raw.includes("_")) {
        return `Karantina: ${raw}`;
      }
      const cleaned = raw.replace(/^quarantined?_?/i, "").replace(/_/g, " ").trim();
      return cleaned ? `Karantina: ${cleaned}` : "Baris dikarantina";
    }
    if (lower.includes("placeholder") || lower.includes("escape")) {
      return "Kode atau penanda teks berubah/terlewat";
    }
    const stripped = raw
      .replace(/^qa_/i, "")
      .replace(/_warning$/i, "")
      .replace(/_/g, " ")
      .trim();
    if (!stripped) {
      return "Catatan kualitas";
    }
    return `Catatan: ${stripped.charAt(0).toUpperCase()}${stripped.slice(1)}`;
  }

  function isStructuralQaFlags(flags, isQuarantine) {
    if (isQuarantine) {
      return true;
    }
    return flags.some((flag) => {
      if (QA_STRUCTURAL_FLAGS.has(flag)) {
        return true;
      }
      const lower = String(flag || "").toLowerCase();
      return (
        lower.includes("escape") ||
        lower.includes("placeholder") ||
        lower.includes("quarantine") ||
        lower.includes("tag_leak") ||
        lower.includes("script_leak")
      );
    });
  }

  function formatQaTranslationPreview(rawText, isStructural) {
    const raw = rawText === undefined || rawText === null ? "" : String(rawText);
    if (!raw) {
      return "-";
    }
    if (isStructural) {
      return raw;
    }
    const normalized = raw
      .replace(/\r\n/g, "\n")
      .replace(/(?:\\n|\n)<([^>\n]+)>/g, "[$1] ")
      .replace(/\\(?:fi|fo|[!.|^])/g, "")
      .replace(/\s+/g, " ")
      .trim();
    return normalized || raw;
  }

  function buildQaLocationCell(locs, count) {
    const wrap = document.createElement("div");
    wrap.className = "qa-loc-cell";

    const locSpan = document.createElement("span");
    locSpan.className = "qa-loc-text";

    const uniqueLocs = [];
    const seenLocs = new Set();
    locs.forEach((loc) => {
      const val = String(loc || "").trim() || "-";
      if (!seenLocs.has(val)) {
        seenLocs.add(val);
        uniqueLocs.push(val);
      }
    });

    let moreCount = 0;
    const bracketMatches = uniqueLocs.map((loc) => loc.match(/^([^[]+\[)([^\]]+)(\].*)$/));
    if (
      uniqueLocs.length > 1 &&
      bracketMatches.every((m) => m !== null) &&
      bracketMatches.every(
        (m) => m[1] === bracketMatches[0][1] && m[3] === bracketMatches[0][3]
      )
    ) {
      const prefix = bracketMatches[0][1];
      const suffix = bracketMatches[0][3];
      const indices = bracketMatches.map((m) => m[2].trim());
      if (indices.length <= 4) {
        locSpan.textContent = `${prefix}${indices.join(", ")}${suffix}`;
      } else {
        locSpan.textContent = `${prefix}${indices.slice(0, 3).join(", ")}${suffix}`;
        moreCount = indices.length - 3;
      }
    } else if (uniqueLocs.length > 3) {
      locSpan.textContent = uniqueLocs.slice(0, 3).join(", ");
      moreCount = uniqueLocs.length - 3;
    } else {
      locSpan.textContent = uniqueLocs.join(", ") || "-";
    }

    wrap.appendChild(locSpan);

    if (moreCount > 0) {
      const moreBadge = document.createElement("span");
      moreBadge.className = "qa-more-badge";
      moreBadge.textContent = `+${moreCount} lainnya`;
      wrap.appendChild(moreBadge);
    }

    if (count > 1) {
      const countBadge = document.createElement("span");
      countBadge.className = "qa-count-badge";
      countBadge.textContent = `x${count}`;
      wrap.appendChild(countBadge);
    }

    return wrap;
  }

  function groupQaFlaggedRows(quarantinedItems, qaFlaggedItems) {
    const groups = new Map();

    const addItem = (isQuarantine, file, location, flagsList, rawText) => {
      const cleanFlags = Array.from(
        new Set(flagsList.map((f) => String(f || "").trim()).filter(Boolean))
      );
      const normText = String(rawText || "").replace(/\r\n/g, "\n").trim();
      const key = `${isQuarantine ? "q" : "f"}::${cleanFlags.slice().sort().join("|")}::${normText}`;
      if (!groups.has(key)) {
        groups.set(key, {
          isQuarantine,
          flags: cleanFlags,
          rawText: rawText || "-",
          files: [],
          locations: [],
          count: 0,
        });
      }
      const g = groups.get(key);
      g.count += 1;
      g.files.push(file || "-");
      g.locations.push(location || "-");
    };

    (quarantinedItems || []).forEach((q) => {
      addItem(true, q.file_name, q.location, [q.reason || "quarantine"], "-");
    });

    (qaFlaggedItems || []).forEach((f) => {
      const flags = Array.isArray(f.flags) && f.flags.length > 0 ? f.flags : ["qa_warning"];
      addItem(false, f.file_name, f.location, flags, f.translation_id || "-");
    });

    return Array.from(groups.values());
  }

  function renderJobSummary(data) {
    const cov = data.coverage;
    byId("cov-percent").textContent = `${cov.translated_percent}%`;
    byId("cov-units").textContent = `${cov.translated_units} / ${cov.total_units}`;
    byId("cov-qa-flags").textContent = String(cov.qa_flagged_count);
    byId("cov-quarantined").textContent = String(cov.quarantined_count);
    byId("cov-mapinfos").textContent = cov.mapinfos_untouched ? "Ya (Utuh)" : "Dimodifikasi";
    byId("cov-logic").textContent = String(cov.untouched_logic_total);
    updateInstallGuide(cov.engine || state.engine || "mv", state.externalLocalizationFile);
    const assetNote = byId("cov-asset-note");
    const assetSkipped =
      (cov.system_report && cov.system_report.commands_skipped_asset_bound) || 0;
    if (assetSkipped > 0) {
      assetNote.textContent = `${assetSkipped} perintah menu otomatis dikunci karena terikat aset gambar UI.`;
      assetNote.classList.remove("hidden");
    } else {
      assetNote.textContent = "";
      assetNote.classList.add("hidden");
    }

    const qaBody = byId("tbody-qa-flagged");
    qaBody.replaceChildren();
    const groupedRows = groupQaFlaggedRows(cov.quarantined_items, data.qa_flagged_items);
    if (groupedRows.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.textContent = "Tidak ada baris karantina atau peringatan QA.";
      tr.appendChild(td);
      qaBody.appendChild(tr);
    } else {
      groupedRows.forEach((group) => {
        const tr = document.createElement("tr");

        // 1. File column
        const tdFile = document.createElement("td");
        const uniqueFiles = Array.from(new Set(group.files.filter(Boolean)));
        if (uniqueFiles.length <= 1) {
          tdFile.textContent = uniqueFiles[0] || "-";
        } else {
          tdFile.textContent = `${uniqueFiles[0]} (+${uniqueFiles.length - 1} file)`;
          tdFile.title = uniqueFiles.join(", ");
        }

        // 2. Lokasi column (compressed prefix + count badge + full list tooltip)
        const tdLoc = document.createElement("td");
        tdLoc.title = group.locations.join("\n");
        tdLoc.appendChild(buildQaLocationCell(group.locations, group.count));

        // 3. Catatan column (gamer-friendly Indonesian + raw flag tooltip)
        const tdReason = document.createElement("td");
        const friendlyReasons = Array.from(
          new Set(group.flags.map((fl) => humanizeQaFlag(fl, group.isQuarantine)))
        );
        tdReason.textContent = friendlyReasons.join(" · ") || "-";
        tdReason.title = group.flags.join(", ");

        // 4. Terjemahan (ID) preview column (cleaned for style warnings, raw for code errors)
        const tdText = document.createElement("td");
        const structural = isStructuralQaFlags(group.flags, group.isQuarantine);
        tdText.textContent = formatQaTranslationPreview(group.rawText, structural);
        tdText.title = group.rawText;

        tr.append(tdFile, tdLoc, tdReason, tdText);
        qaBody.appendChild(tr);
      });
    }

    const prevBody = byId("tbody-preview");
    prevBody.replaceChildren();
    const seenPreviewKeys = new Set();
    (data.preview_samples || []).forEach((item) => {
      const srcText = String(item.source_en || "");
      const dstText = String(item.translation_id || "");
      const dedupKey = `${srcText.trim()}||${dstText.trim()}`;
      if (seenPreviewKeys.has(dedupKey)) {
        return;
      }
      seenPreviewKeys.add(dedupKey);
      const tr = document.createElement("tr");
      const c1 = document.createElement("td");
      c1.textContent = `${item.speaker} (${item.bucket})`;
      const c2 = document.createElement("td");
      c2.textContent = srcText;
      const c3 = document.createElement("td");
      c3.textContent = dstText;
      tr.append(c1, c2, c3);
      prevBody.appendChild(tr);
    });
  }

  async function loadJobSummary(jobId) {
    try {
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/summary`);
      const data = await resp.json();
      renderJobSummary(data);
      goToStep(4);
    } catch (err) {
      showAlert(err.message);
    }
  }

  async function connectJobStream(jobId) {
    if (state.sseController) {
      state.sseController.abort();
    }
    const ctrl = new AbortController();
    state.sseController = ctrl;
    byId("status-connection").textContent = "Memantau langsung";

    const scheduleReconnect = () => {
      if (state.sseController === ctrl) {
        state.sseController = null;
      }
      byId("status-connection").textContent = "Menyambung ulang...";
      setTimeout(() => {
        const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
        if (
          !ctrl.signal.aborted &&
          state.jobId === jobId &&
          !isTerminal &&
          !state.sseController
        ) {
          connectJobStream(jobId);
        }
      }, 1500);
    };

    try {
      const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/events`, {
        headers: apiHeaders(),
        signal: ctrl.signal,
      });
      if (!resp.ok || !resp.body) {
        const err = new Error(`Koneksi SSE gagal (HTTP ${resp.status})`);
        if (resp.status >= 400 && resp.status < 500) {
          err.fatal = true;
          err.status = resp.status;
        }
        throw err;
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let pendingCR = false;

      const normalizeChunk = (chunkText) => {
        const combined = (pendingCR ? "\r" : "") + chunkText;
        pendingCR = combined.endsWith("\r");
        const clean = pendingCR ? combined.slice(0, -1) : combined;
        return clean.replace(/\r\n?/g, "\n");
      };

      const consumeFrames = async (flushEof) => {
        let sepIdx = buffer.indexOf("\n\n");
        while (sepIdx !== -1 || (flushEof && buffer.length > 0)) {
          let frame;
          if (sepIdx !== -1) {
            frame = buffer.slice(0, sepIdx);
            buffer = buffer.slice(sepIdx + 2);
          } else {
            frame = buffer;
            buffer = "";
          }
          const dataLines = [];
          frame.split("\n").forEach((line) => {
            if (line.startsWith("data:")) {
              let val = line.slice(5);
              if (val.startsWith(" ")) {
                val = val.slice(1);
              }
              dataLines.push(val);
            }
          });
          if (dataLines.length > 0) {
            const snap = JSON.parse(dataLines.join("\n"));
            applyJobSnapshot(snap);
            if (["completed", "cancelled", "failed"].includes(snap.status)) {
              await reader.cancel().catch(() => {});
              if (state.sseController === ctrl) {
                state.sseController = null;
              }
              byId("status-connection").textContent = "Selesai";
              return true;
            }
          }
          if (sepIdx === -1) {
            break;
          }
          sepIdx = buffer.indexOf("\n\n");
        }
        return false;
      };

      while (true) {
        const { value, done } = await reader.read();
        if (done) {
          buffer += normalizeChunk(decoder.decode());
          if (pendingCR) {
            buffer += "\n";
            pendingCR = false;
          }
          const finished = await consumeFrames(true);
          const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
          if (!finished && !ctrl.signal.aborted && state.jobId === jobId && !isTerminal) {
            scheduleReconnect();
          } else if (state.sseController === ctrl) {
            state.sseController = null;
          }
          return;
        }
        buffer += normalizeChunk(decoder.decode(value, { stream: true }));
        if (await consumeFrames(false)) {
          return;
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        return;
      }
      if (err && err.fatal) {
        if (state.sseController === ctrl) {
          state.sseController = null;
        }
        if (err.status === 404) {
          clearSessionState();
        }
        byId("status-connection").textContent = "Terputus";
        showAlert(err.message);
        return;
      }
      scheduleReconnect();
    }
  }

  function validateExtraParamsInput() {
    const inputEl = byId("ai-extra-params");
    const errEl = byId("ai-extra-params-error");
    const setErr = (msg) => {
      state.extraParamsError = Boolean(msg);
      if (errEl) {
        errEl.textContent = msg;
        errEl.classList.toggle("hidden", !msg);
      }
    };
    if (!inputEl) {
      setErr("");
      return {};
    }
    const raw = (inputEl.value || "").trim();
    if (!raw) {
      setErr("");
      return {};
    }
    const byteLen =
      typeof TextEncoder !== "undefined" ? new TextEncoder().encode(raw).length : raw.length;
    if (byteLen > 8192) {
      setErr("Parameter lanjutan melebihi batas ukuran 8192 byte.");
      return null;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (_err) {
      setErr("Format JSON parameter lanjutan tidak valid.");
      return null;
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      setErr("Parameter lanjutan harus berupa objek JSON (contoh: {\"top_p\": 0.9}).");
      return null;
    }
    const countShape = (val, depth) => {
      if (val !== null && typeof val === "object") {
        if (depth > 4) {
          return { maxDepth: depth, totalKeys: 0 };
        }
        const entries = Array.isArray(val) ? val : Object.values(val);
        let maxD = depth;
        let keys = Array.isArray(val) ? 0 : Object.keys(val).length;
        for (const child of entries) {
          const sub = countShape(child, depth + 1);
          maxD = Math.max(maxD, sub.maxDepth);
          keys += sub.totalKeys;
        }
        return { maxDepth: maxD, totalKeys: keys };
      }
      return { maxDepth: depth - 1, totalKeys: 0 };
    };
    const shape = countShape(parsed, 1);
    if (shape.totalKeys > 32) {
      setErr("Parameter lanjutan melebihi batas maksimal 32 kunci.");
      return null;
    }
    if (shape.maxDepth > 4) {
      setErr("Parameter lanjutan melebihi batas kedalaman nesting 4.");
      return null;
    }
    setErr("");
    return parsed;
  }

  function renderBaseUrlPresets(provider) {
    const container = byId("base-url-presets");
    if (!container) {
      return;
    }
    const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
    const info = catalog[provider] || {};
    const presets =
      provider === "openai_compat" && Array.isArray(info.base_url_presets)
        ? info.base_url_presets
        : [];
    container.replaceChildren();
    container.classList.toggle("hidden", presets.length === 0);
    presets.forEach((preset) => {
      if (!preset || !preset.label || !preset.url) {
        return;
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-soft btn-compact";
      btn.textContent = preset.label;
      btn.dataset.baseUrl = preset.url;
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        const input = byId("ai-base-url");
        if (input) {
          input.value = preset.url;
        }
        setCredTestBadge("", "muted");
      });
      container.appendChild(btn);
    });
  }

  function syncRefreshModelsVisibility(provider) {
    const btn = byId("btn-refresh-models");
    if (btn) {
      btn.classList.toggle("hidden", provider !== "openai_compat");
    }
  }

  async function refreshOpenAiCompatModels() {
    if (isMutationLocked()) {
      return;
    }
    const provSel = byId("ai-provider");
    if (!provSel || provSel.value !== "openai_compat") {
      return;
    }
    const btn = byId("btn-refresh-models");
    const presetSel = byId("ai-model-preset");
    const modelInput = byId("ai-model");
    const apiKeyInput = byId("ai-api-key");
    hideAlert();
    setBusy(btn, true);
    try {
      const resp = await apiFetch("/api/providers/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: "openai_compat",
          base_url: getAiBaseUrl("openai_compat"),
          api_key: apiKeyInput && apiKeyInput.value.trim() ? apiKeyInput.value.trim() : null,
        }),
      });
      const data = await resp.json();
      if (!data || !data.ok) {
        showAlert((data && data.detail) || "Gagal memuat daftar model dari server.");
        return;
      }
      const models = Array.isArray(data.models) ? data.models : [];
      if (presetSel) {
        const currentCustom = modelInput ? modelInput.value.trim() : "";
        const prevModel =
          presetSel.value && presetSel.value !== "__custom__" ? presetSel.value : currentCustom;
        presetSel.replaceChildren();
        models.forEach((id) => {
          const opt = document.createElement("option");
          opt.value = id;
          opt.textContent = id;
          opt.dataset.baseLabel = id;
          presetSel.appendChild(opt);
        });
        const customOpt = document.createElement("option");
        customOpt.value = "__custom__";
        customOpt.textContent = "Model kustom...";
        presetSel.appendChild(customOpt);

        if (prevModel && models.includes(prevModel)) {
          presetSel.value = prevModel;
          if (modelInput) {
            modelInput.value = prevModel;
            modelInput.classList.add("hidden");
          }
        } else if (prevModel) {
          presetSel.value = "__custom__";
          if (modelInput) {
            modelInput.value = prevModel;
            modelInput.classList.remove("hidden");
          }
        } else if (models.length > 0) {
          presetSel.value = models[0];
          if (modelInput) {
            modelInput.value = models[0];
            modelInput.classList.add("hidden");
          }
        } else {
          presetSel.value = "__custom__";
          if (modelInput) {
            modelInput.classList.remove("hidden");
          }
        }
        syncCustomSelect(presetSel);
      }
      refreshEstimate();
      if (data.detail) {
        showAlert(data.detail, "info");
      }
    } catch (err) {
      showAlert((err && err.message) || "Gagal memuat daftar model.");
    } finally {
      setBusy(btn, false);
    }
  }

  async function startJob(mode) {
    if (!state.scanId) {
      showAlert("Lakukan Scan Folder atau ZIP terlebih dahulu.");
      return;
    }
    if (state.customGlossaryError || state.customQaRulesError) {
      showAlert("Perbaiki atau hapus file aturan kustom yang tidak valid sebelum memulai.");
      return;
    }
    hideAlert();

    const body = { scan_id: state.scanId, mode };
    const usesFreeLane = mode === "free" || mode === "hybrid";
    const selectedFreeEngine = usesFreeLane ? state.freeEngine || "google_free" : "google_free";
    body.free_engine = selectedFreeEngine;
    if (state.customGlossaryYaml !== null) {
      body.custom_glossary_yaml = state.customGlossaryYaml;
    }
    if (state.customQaRulesYaml !== null) {
      body.custom_qa_rules_yaml = state.customQaRulesYaml;
    }
    if (mode === "free") {
      body.register = state.freeRegister;
    } else {
      const extraParams = validateExtraParamsInput();
      if (extraParams === null) {
        const advDisc = byId("advanced-settings-disclosure");
        if (advDisc) {
          advDisc.open = true;
        }
        const paramDisc = byId("ai-params-disclosure");
        if (paramDisc) {
          paramDisc.open = true;
        }
        showAlert("Perbaiki format JSON pada Parameter Lanjutan sebelum memulai.");
        return;
      }
      const tempEl = byId("ai-temperature");
      let effTemp = 0.2;
      if (tempEl && String(tempEl.value || "").trim() !== "") {
        const parsedTemp = Number(tempEl.value);
        if (!Number.isFinite(parsedTemp) || parsedTemp < 0 || parsedTemp > 2) {
          showAlert("Temperature harus berupa angka antara 0.0 hingga 2.0.");
          return;
        }
        effTemp = parsedTemp;
      }
      body.provider = byId("ai-provider").value;
      body.model = byId("ai-model").value.trim() || null;
      body.base_url = getAiBaseUrl(body.provider);
      body.billing_tier = body.provider === "gemini" ? state.geminiBillingTier : "free";
      body.temperature = effTemp;
      if (Object.keys(extraParams).length > 0) {
        body.extra_params = extraParams;
      }
      const yamlText = byId("profile-yaml").value.trim();
      if (yamlText) {
        body.profile_yaml = yamlText;
      }
      if (Array.isArray(state.fallbackChain) && state.fallbackChain.length > 0) {
        body.fallback_chain = state.fallbackChain.map((entry) => ({
          provider: entry.provider,
          model_id: entry.model_id || null,
        }));
      }
    }

    // Create on-device Translator inside click gesture before async /api/jobs fetch.
    if (usesFreeLane && selectedFreeEngine === "chrome_builtin") {
      await prepareChromeTranslatorForGesture(mode);
    }

    state.isCancellingJob = false;
    state.isPausingJob = false;
    state.isResumingJob = false;
    state.resumePausedJobId = null;

    let snap;
    try {
      const resp = await apiFetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      snap = await resp.json();
    } catch (err) {
      destroyChromeTranslator();
      throw err;
    }
    state.jobId = snap.job_id;
    state.jobStatus = snap.status;
    state.maxStep = Math.max(state.maxStep, 3);
    persistSessionState();
    applyJobSnapshot(snap);
    goToStep(3);
    if (bc) {
      bc.postMessage({ type: "job", jobId: snap.job_id });
    }
    connectJobStream(snap.job_id);
    if (snap.free_engine === "chrome_builtin" && state.chromeTranslator) {
      runChromeBridgeLoop(snap.job_id);
    }
  }

  async function downloadArtifact(kind) {
    if (!state.jobId) {
      return;
    }
    try {
      const collapsedChk = kind === "xlsx" ? byId("chk-collapsed-review") : null;
      const suffix = collapsedChk && collapsedChk.checked ? "?collapsed=true" : "";
      const resp = await apiFetch(
        `/api/jobs/${encodeURIComponent(state.jobId)}/download/${encodeURIComponent(kind)}${suffix}`
      );
      const blob = await resp.blob();
      const fallbackNames = {
        zip: "patch-id.zip",
        delta: "patch-delta.json",
        xlsx: "review.xlsx",
        report: "coverage_report.json",
        mtool: "ManualTransFile.json",
      };
      const link = document.createElement("a");
      const url = URL.createObjectURL(blob);
      link.href = url;
      link.download = fallbackNames[kind] || "download.bin";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      showAlert(err.message);
    }
  }

  function populateProviderSelect(selectEl, catalog, preferredProvider, includeDefaultModel = true) {
    if (!selectEl) {
      return;
    }
    const source = catalog || FALLBACK_PROVIDER_CATALOG;
    const keys = Object.keys(source);
    if (keys.length === 0) {
      return;
    }
    const current = preferredProvider || selectEl.value;
    selectEl.replaceChildren();
    keys.forEach((provId) => {
      const meta = source[provId] || {};
      const opt = document.createElement("option");
      opt.value = provId;
      const baseLabel = meta.label || (FALLBACK_PROVIDER_CATALOG[provId] && FALLBACK_PROVIDER_CATALOG[provId].label) || provId;
      opt.textContent =
        includeDefaultModel && meta.default_model
          ? `${baseLabel} (${meta.default_model})`
          : baseLabel;
      selectEl.appendChild(opt);
    });
    selectEl.value = current && source[current] ? current : keys[0];
    syncCustomSelect(selectEl);
  }

  function getEffectiveProviderHint(provider, info) {
    if (provider === "gemini" && state.geminiBillingTier === "paid") {
      return "Paid Tier aktif: hingga 150 RPM / 2M TPM (konkurensi 6 worker). Gunakan jika billing Gemini aktif.";
    }
    return (info && info.hint) || "";
  }

  function updateBillingTierHints() {
    const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
    const aiProv = byId("ai-provider");
    const aiHint = byId("ai-model-hint");
    if (aiProv && aiHint && aiProv.value === "gemini") {
      aiHint.textContent = getEffectiveProviderHint("gemini", catalog.gemini);
    }
    const resProv = byId("resume-provider");
    const resHint = byId("resume-model-hint");
    if (resProv && resHint && resProv.value === "gemini") {
      resHint.textContent = getEffectiveProviderHint("gemini", catalog.gemini);
    }
  }

  function setGeminiBillingTier(tier) {
    const normalized = tier === "paid" ? "paid" : "free";
    state.geminiBillingTier = normalized;
    document.querySelectorAll(".billing-tier-pill, .resume-billing-tier-pill").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.dataset.billingTier === normalized ? "true" : "false");
    });
    updateBillingTierHints();
  }

  function applyProviderPresetsTo(provider, targets) {
    const info =
      state.providerCatalog[provider] || FALLBACK_PROVIDER_CATALOG[provider] || {
        default_model: "",
        hint: "",
        notice: "",
        models: [],
      };
    const { presetSel, modelInput, hintEl, noticeEl, billingGroupEl } = targets;
    const customOptLabel = "Model kustom...";
    if (presetSel) {
      presetSel.replaceChildren();
      (info.models || []).forEach((item) => {
        const opt = document.createElement("option");
        opt.value = item.id;
        const text = item.note ? `${item.label} (${item.note})` : item.label;
        opt.textContent = text;
        opt.dataset.baseLabel = text;
        presetSel.appendChild(opt);
      });
      const customOpt = document.createElement("option");
      customOpt.value = "__custom__";
      customOpt.textContent = customOptLabel;
      presetSel.appendChild(customOpt);
      presetSel.value = info.default_model || "__custom__";
    }
    if (modelInput) {
      modelInput.value = info.default_model || "";
      modelInput.classList.toggle("hidden", Boolean(presetSel && presetSel.value !== "__custom__"));
    }
    if (billingGroupEl) {
      billingGroupEl.classList.toggle("hidden", provider !== "gemini");
    }
    if (hintEl) {
      hintEl.textContent = getEffectiveProviderHint(provider, info);
    }
    if (noticeEl) {
      const noticeText = info.notice || "";
      noticeEl.textContent = noticeText;
      noticeEl.classList.toggle("hidden", !noticeText);
    }
    syncCustomSelect(presetSel);
  }

  function getSelectedOllamaModel() {
    const presetSel = byId("ai-model-preset");
    const modelInput = byId("ai-model");
    if (presetSel && presetSel.value && presetSel.value !== "__custom__") {
      return presetSel.value.trim();
    }
    return modelInput ? modelInput.value.trim() : "";
  }

  function isOllamaModelInstalled(modelId, installedModels) {
    const id = String(modelId || "").trim();
    if (!id || id === "__custom__") {
      return false;
    }
    const list = Array.isArray(installedModels) ? installedModels : [];
    if (list.some((name) => String(name || "").trim() === id)) {
      return true;
    }
    if (!id.includes(":")) {
      const withLatest = `${id}:latest`;
      return list.some((name) => String(name || "").trim() === withLatest);
    }
    return false;
  }

  function clearInstalledOllamaAnnotations() {
    annotateInstalledOllamaModels([]);
  }

  function annotateInstalledOllamaModels(installedModels) {
    const presetSel = byId("ai-model-preset");
    if (!presetSel) {
      return;
    }
    const hasModels = Array.isArray(installedModels) && installedModels.length > 0;
    Array.from(presetSel.options).forEach((opt) => {
      if (opt.value === "__custom__") {
        return;
      }
      const base = opt.dataset.baseLabel || opt.textContent.replace(/\s+\[Terpasang\]$/, "");
      opt.dataset.baseLabel = base;
      const installed =
        hasModels &&
        state.ollamaReachable === true &&
        isOllamaModelInstalled(opt.value, installedModels);
      opt.textContent = installed ? `${base} [Terpasang]` : base;
    });
    syncCustomSelect(presetSel);
  }

  function updateOllamaPullCommand() {
    const pullCmdEl = byId("ollama-pull-cmd");
    if (!pullCmdEl) {
      return;
    }
    const selected = getSelectedOllamaModel();
    pullCmdEl.textContent = selected ? `ollama pull ${selected}` : "";
  }

  function syncOllamaSetupGuideVisibility() {
    const provSel = byId("ai-provider");
    if (!provSel || provSel.value !== "ollama") {
      return;
    }
    const guideEl = byId("ollama-setup-guide");
    const downloadRow = byId("ollama-download-row");
    const pullRow = byId("ollama-pull-row");
    const msgEl = byId("ollama-status-message");
    const selectedModel = getSelectedOllamaModel();
    const hasSelectedModel = Boolean(selectedModel);
    updateOllamaPullCommand();

    if (state.ollamaReachable === null) {
      if (guideEl) {
        guideEl.classList.add("hidden");
      }
      return;
    }

    if (!state.ollamaReachable) {
      if (guideEl) {
        guideEl.classList.remove("hidden");
      }
      if (downloadRow) {
        downloadRow.classList.remove("hidden");
      }
      if (pullRow) {
        pullRow.classList.toggle("hidden", !hasSelectedModel);
      }
      return;
    }

    if (downloadRow) {
      downloadRow.classList.add("hidden");
    }
    const installed = hasSelectedModel
      ? isOllamaModelInstalled(selectedModel, state.ollamaModels)
      : true;
    if (guideEl) {
      guideEl.classList.toggle("hidden", installed);
    }
    if (pullRow) {
      pullRow.classList.toggle("hidden", installed);
    }
    if (msgEl) {
      const baseMsg =
        state.ollamaStatusMessage ||
        `Ollama lokal aktif (${formatNumber(state.ollamaModels.length)} model terpasang).`;
      msgEl.textContent = installed
        ? baseMsg
        : `${baseMsg} Model '${selectedModel}' belum terpasang di Ollama lokal; jalankan perintah di bawah.`;
    }
  }

  function syncOllamaCardForProvider(provider) {
    const card = byId("ollama-status-card");
    const isOllama = provider === "ollama";
    if (card) {
      card.classList.toggle("hidden", !isOllama);
    }
    if (!isOllama) {
      // Increment sequence so any in-flight status probe discards its result.
      state.requestSeq += 1;
      state.ollamaReachable = null;
      state.ollamaErrorCode = null;
      state.ollamaModels = [];
      state.ollamaStatusMessage = "";
      clearInstalledOllamaAnnotations();
      setBusy(byId("btn-ollama-recheck"), false);
      return;
    }
    updateOllamaPullCommand();
  }

  async function checkOllamaStatus() {
    const provSel = byId("ai-provider");
    if (!provSel || provSel.value !== "ollama") {
      syncOllamaCardForProvider(provSel ? provSel.value : "");
      return;
    }
    const seq = ++state.requestSeq;
    const card = byId("ollama-status-card");
    const badge = byId("ollama-status-badge");
    const msgEl = byId("ollama-status-message");
    const guideEl = byId("ollama-setup-guide");
    const recheckBtn = byId("btn-ollama-recheck");

    if (card) {
      card.classList.remove("hidden");
    }
    updateOllamaPullCommand();
    state.ollamaReachable = null;
    if (badge) {
      badge.textContent = "Memeriksa...";
      badge.className = "status-tag status-tag-muted";
    }
    if (msgEl) {
      msgEl.textContent = "Memeriksa layanan Ollama lokal...";
    }
    if (guideEl) {
      guideEl.classList.add("hidden");
    }
    setBusy(recheckBtn, true);

    const baseUrl = getAiBaseUrl("ollama");
    const endpoint = baseUrl
      ? `/api/ollama/status?base_url=${encodeURIComponent(baseUrl)}`
      : "/api/ollama/status";

    try {
      const resp = await apiFetch(endpoint);
      const data = await resp.json();
      if (seq !== state.requestSeq || byId("ai-provider").value !== "ollama") {
        return;
      }
      state.ollamaReachable = Boolean(data && data.reachable);
      state.ollamaErrorCode = (data && data.error_code) || null;
      state.ollamaModels = Array.isArray(data && data.models) ? data.models : [];
      state.ollamaStatusMessage =
        data && typeof data.message === "string" ? data.message : "";

      if (state.ollamaReachable) {
        if (badge) {
          badge.textContent = `Aktif · ${formatNumber(state.ollamaModels.length)} model`;
          badge.className = "status-tag";
        }
        annotateInstalledOllamaModels(state.ollamaModels);
        syncOllamaSetupGuideVisibility();
      } else {
        clearInstalledOllamaAnnotations();
        if (badge) {
          badge.textContent =
            state.ollamaErrorCode === "invalid_url" ? "URL Tidak Valid" : "Belum Terdeteksi";
          badge.className = "status-tag status-tag-warn";
        }
        if (msgEl) {
          msgEl.textContent =
            state.ollamaStatusMessage ||
            "Ollama lokal belum terpasang atau belum berjalan. Buka aplikasi Ollama atau unduh melalui tautan di bawah.";
        }
        syncOllamaSetupGuideVisibility();
      }
    } catch (err) {
      if (seq !== state.requestSeq || byId("ai-provider").value !== "ollama") {
        return;
      }
      clearInstalledOllamaAnnotations();
      state.ollamaReachable = false;
      state.ollamaErrorCode = "unreachable";
      state.ollamaModels = [];
      state.ollamaStatusMessage =
        (err && err.message) ||
        "Gagal memeriksa status Ollama lokal. Pastikan aplikasi Ollama berjalan.";
      if (badge) {
        badge.textContent = "Belum Terdeteksi";
        badge.className = "status-tag status-tag-warn";
      }
      if (msgEl) {
        msgEl.textContent = state.ollamaStatusMessage;
      }
      syncOllamaSetupGuideVisibility();
    } finally {
      if (seq === state.requestSeq) {
        setBusy(recheckBtn, false);
      }
    }
  }

  function applyFallbackProviderPresets(provider) {
    applyProviderPresetsTo(provider, {
      presetSel: byId("fallback-model-preset"),
      modelInput: byId("fallback-model-input"),
    });
  }

  function renderFallbackChain() {
    const listEl = byId("fallback-chain-list");
    if (!listEl) {
      return;
    }
    listEl.replaceChildren();
    if (!Array.isArray(state.fallbackChain) || state.fallbackChain.length === 0) {
      listEl.classList.add("hidden");
      return;
    }
    listEl.classList.remove("hidden");
    const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
    state.fallbackChain.forEach((entry, idx) => {
      const row = document.createElement("div");
      row.className = "cred-key-row";

      const meta = document.createElement("div");
      meta.className = "cred-key-meta";
      const label = document.createElement("strong");
      const provMeta = catalog[entry.provider] || {};
      label.textContent = `${idx + 1}. ${provMeta.label || entry.provider}`;
      const modelCode = document.createElement("code");
      modelCode.textContent = entry.model_id || provMeta.default_model || "-";
      meta.append(label, modelCode);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-text-danger btn-compact";
      delBtn.textContent = "Hapus";
      delBtn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        state.fallbackChain.splice(idx, 1);
        renderFallbackChain();
      });

      const leftCol = document.createElement("div");
      leftCol.appendChild(meta);
      const cacheSt = state.credentialsCache && state.credentialsCache[entry.provider];
      if (
        entry.provider !== "ollama" &&
        state.credentialsCache &&
        Object.keys(state.credentialsCache).length > 0 &&
        !(cacheSt && cacheSt.configured)
      ) {
        const warnNote = document.createElement("small");
        warnNote.className = "fallback-key-warn";
        warnNote.textContent = "Belum ada kunci API — atur terlebih dahulu jika ingin dipakai.";
        leftCol.appendChild(warnNote);
      }

      row.append(leftCol, delBtn);
      listEl.appendChild(row);
    });
  }

  function applyProviderPresets(provider) {
    applyProviderPresetsTo(provider, {
      presetSel: byId("ai-model-preset"),
      modelInput: byId("ai-model"),
      hintEl: byId("ai-model-hint"),
      noticeEl: byId("ai-provider-notice"),
      billingGroupEl: byId("gemini-billing-tier-group"),
    });
    renderBaseUrlPresets(provider);
    syncRefreshModelsVisibility(provider);
    if (provider === "ollama") {
      if (state.ollamaReachable === true) {
        annotateInstalledOllamaModels(state.ollamaModels);
        syncOllamaSetupGuideVisibility();
      } else {
        updateOllamaPullCommand();
      }
    } else {
      syncOllamaCardForProvider(provider);
    }
  }

  function applyResumeProviderPresets(provider) {
    applyProviderPresetsTo(provider, {
      presetSel: byId("resume-model-preset"),
      modelInput: byId("resume-model"),
      hintEl: byId("resume-model-hint"),
      noticeEl: byId("resume-provider-notice"),
      billingGroupEl: byId("resume-gemini-billing-tier-group"),
    });
  }

  async function loadProviderCatalog() {
    try {
      const resp = await apiFetch("/api/providers");
      const data = await resp.json();
      if (data && data.providers) {
        state.providerCatalog = data.providers;
        const aiProvSel = byId("ai-provider");
        const prevAiProv = aiProvSel ? aiProvSel.value : data.default_provider || "gemini";
        const prevPresetEl = byId("ai-model-preset");
        const prevModelEl = byId("ai-model");
        const prevPreset = prevPresetEl ? prevPresetEl.value : "";
        const prevModel = prevModelEl ? prevModelEl.value : "";
        populateProviderSelect(aiProvSel, state.providerCatalog, prevAiProv, true);
        if (aiProvSel) {
          applyProviderPresets(aiProvSel.value);
          const presetSel = byId("ai-model-preset");
          const modelInput = byId("ai-model");
          if (presetSel && prevPreset) {
            const hasOpt = Array.from(presetSel.options).some((opt) => opt.value === prevPreset);
            if (hasOpt) {
              presetSel.value = prevPreset;
              if (modelInput) {
                modelInput.classList.toggle("hidden", prevPreset !== "__custom__");
                if (prevModel) {
                  modelInput.value = prevModel;
                }
              }
              syncCustomSelect(presetSel);
            }
          }
          if (aiProvSel.value === "ollama") {
            if (state.ollamaReachable === true) {
              annotateInstalledOllamaModels(state.ollamaModels);
              syncOllamaSetupGuideVisibility();
            } else {
              updateOllamaPullCommand();
            }
          }
        }

        const resumeProvSel = byId("resume-provider");
        if (resumeProvSel) {
          const prevResumeProv = resumeProvSel.value || data.default_provider || "gemini";
          populateProviderSelect(resumeProvSel, state.providerCatalog, prevResumeProv, true);
          applyResumeProviderPresets(resumeProvSel.value);
        }
        const fbProvSel = byId("fallback-provider-select");
        if (fbProvSel) {
          populateProviderSelect(fbProvSel, state.providerCatalog, fbProvSel.value || "groq", false);
          applyFallbackProviderPresets(fbProvSel.value);
        }
      }
    } catch (_err) {
      // Keep bundled fallback catalog if startup fetch fails.
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const themeToggleBtn = byId("btn-theme-toggle");
    if (themeToggleBtn) {
      syncThemeToggleButton(resolveInitialTheme());
      themeToggleBtn.addEventListener("click", () => {
        const current =
          document.documentElement &&
          document.documentElement.dataset &&
          document.documentElement.dataset.theme === "dark"
            ? "dark"
            : "light";
        applyTheme(current === "dark" ? "light" : "dark", true);
      });
    }

    setGeminiBillingTier(state.geminiBillingTier);
    populateProviderSelect(byId("ai-provider"), state.providerCatalog, byId("ai-provider").value, true);
    applyProviderPresets(byId("ai-provider").value);
    populateProviderSelect(byId("resume-provider"), state.providerCatalog, "gemini", true);
    applyResumeProviderPresets("gemini");
    const fbProvInit = byId("fallback-provider-select");
    if (fbProvInit) {
      populateProviderSelect(fbProvInit, state.providerCatalog, "groq", false);
      applyFallbackProviderPresets(fbProvInit.value);
    }
    initCustomSelects();
    loadProviderCatalog();
    refreshCredentials();

    byId("btn-close-alert").addEventListener("click", hideAlert);

    document.querySelectorAll(".step-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = Number(btn.dataset.step);
        if (target <= state.maxStep) {
          goToStep(target);
        }
      });
    });

    function setScanLoadingUi(active) {
      const scanBtn = byId("btn-scan-path");
      const scanLabel = byId("btn-scan-path-label");
      const spinner = scanBtn ? scanBtn.querySelector(".btn-spinner") : null;
      const pathInput = byId("input-project-path");
      const pickBtn = byId("btn-pick-folder");
      const zipBtn = byId("btn-scan-zip");

      if (scanBtn) {
        if (active) {
          scanBtn.setAttribute("aria-disabled", "true");
          scanBtn.classList.add("is-scanning");
        } else {
          scanBtn.removeAttribute("aria-disabled");
          scanBtn.classList.remove("is-scanning");
        }
      }
      if (spinner) {
        spinner.classList.toggle("hidden", !active);
      }
      if (scanLabel) {
        scanLabel.textContent = active ? "Memindai…" : "Periksa Folder";
      }
      if (pathInput) {
        pathInput.readOnly = active;
      }
      if (pickBtn) {
        if (active) {
          pickBtn.setAttribute("aria-disabled", "true");
        } else {
          pickBtn.removeAttribute("aria-disabled");
        }
      }
      if (zipBtn) {
        if (active) {
          zipBtn.setAttribute("aria-disabled", "true");
        } else {
          zipBtn.removeAttribute("aria-disabled");
        }
      }
    }

    async function runScanRequest(requestFactory) {
      if (state.isScanning || isMutationLocked()) {
        return;
      }
      hideAlert();
      state.isScanning = true;
      applyUiLockState();
      const ctrl = new AbortController();
      state.scanAbortController = ctrl;

      const banner = byId("scan-status-banner");
      const statusText = byId("scan-status-text");
      const elapsedEl = byId("scan-elapsed");
      const defaultMsg = "Memindai folder game, membaca file Map & mendeteksi plugin…";
      if (statusText) {
        statusText.textContent = defaultMsg;
      }
      if (elapsedEl) {
        elapsedEl.textContent = "";
        elapsedEl.classList.add("hidden");
      }
      if (banner) {
        banner.classList.add("hidden");
      }

      setScanLoadingUi(true);
      const startedAt = Date.now();
      const showTimer = window.setTimeout(() => {
        if (state.isScanning && banner) {
          banner.classList.remove("hidden");
        }
      }, 150);
      const elapsedTimer = window.setInterval(() => {
        if (!state.isScanning) {
          return;
        }
        const elapsedSec = Math.floor((Date.now() - startedAt) / 1000);
        if (elapsedEl && elapsedSec >= 2) {
          elapsedEl.textContent = `${elapsedSec} dtk`;
          elapsedEl.classList.remove("hidden");
        }
        if (statusText && elapsedSec > 8) {
          statusText.textContent = "Game berukuran besar — masih membaca file Map & plugin…";
        }
      }, 1000);

      try {
        const resp = await requestFactory(ctrl.signal);
        renderScanSummary(await resp.json());
      } catch (err) {
        if (err && err.name === "AbortError") {
          return;
        }
        showAlert(err.message);
      } finally {
        window.clearTimeout(showTimer);
        window.clearInterval(elapsedTimer);
        if (banner) {
          banner.classList.add("hidden");
        }
        if (elapsedEl) {
          elapsedEl.textContent = "";
          elapsedEl.classList.add("hidden");
        }
        if (statusText) {
          statusText.textContent = defaultMsg;
        }
        setScanLoadingUi(false);
        state.isScanning = false;
        if (state.scanAbortController === ctrl) {
          state.scanAbortController = null;
        }
        applyUiLockState();
      }
    }

    const cancelScanBtn = byId("btn-cancel-scan");
    if (cancelScanBtn) {
      cancelScanBtn.addEventListener("click", () => {
        if (state.scanAbortController) {
          state.scanAbortController.abort();
        }
      });
    }

    byId("btn-pick-folder").addEventListener("click", async () => {
      if (state.isScanning || isMutationLocked()) {
        return;
      }
      hideAlert();
      const btn = byId("btn-pick-folder");
      setBusy(btn, true);
      let chosenPath = null;
      try {
        const pick = await apiFetch("/api/pick-folder", { method: "POST" });
        const data = await pick.json();
        chosenPath = data && data.path ? data.path : null;
      } catch (err) {
        showAlert(err.message);
      } finally {
        setBusy(btn, false);
      }
      if (chosenPath) {
        byId("input-project-path").value = chosenPath;
        await runScanRequest((signal) =>
          apiFetch("/api/scan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ project_path: chosenPath }),
            signal,
          })
        );
      }
    });

    byId("btn-scan-path").addEventListener("click", async () => {
      if (state.isScanning || isMutationLocked()) {
        return;
      }
      hideAlert();
      const pathVal = byId("input-project-path").value.trim();
      if (!pathVal) {
        showAlert("Masukkan path folder game terlebih dahulu.");
        return;
      }
      await runScanRequest((signal) =>
        apiFetch("/api/scan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ project_path: pathVal }),
          signal,
        })
      );
    });

    byId("btn-scan-zip").addEventListener("click", async () => {
      if (state.isScanning || isMutationLocked()) {
        return;
      }
      hideAlert();
      const fileInput = byId("input-zip-file");
      const file = fileInput.files && fileInput.files[0];
      if (!file) {
        showAlert("Pilih file data.zip terlebih dahulu.");
        return;
      }
      await runScanRequest((signal) => {
        const form = new FormData();
        form.append("file", file);
        return apiFetch("/api/scan", { method: "POST", body: form, signal });
      });
    });

    const changeFolderBtn = byId("btn-change-folder");
    if (changeFolderBtn) {
      changeFolderBtn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        goToStep(1);
        const pathInput = byId("input-project-path");
        if (pathInput) {
          pathInput.focus();
        }
      });
    }
    byId("tab-mode-free").addEventListener("click", () => {
      if (isMutationLocked()) {
        return;
      }
      setMode("free");
    });
    const hybridTab = byId("tab-mode-hybrid");
    if (hybridTab) {
      hybridTab.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        setMode("hybrid");
        refreshCredentials();
        refreshEstimate();
        if (byId("ai-provider").value === "ollama") {
          checkOllamaStatus();
        } else {
          syncOllamaCardForProvider(byId("ai-provider").value);
        }
      });
    }
    byId("tab-mode-ai").addEventListener("click", () => {
      if (isMutationLocked()) {
        return;
      }
      setMode("ai");
      refreshCredentials();
      refreshEstimate();
      if (byId("ai-provider").value === "ollama") {
        checkOllamaStatus();
      } else {
        syncOllamaCardForProvider(byId("ai-provider").value);
      }
    });

    document.querySelectorAll(".free-register-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        state.freeRegister = btn.dataset.register || "santai";
        document.querySelectorAll(".free-register-pill").forEach((p) => {
          p.setAttribute("aria-pressed", p === btn ? "true" : "false");
        });
      });
    });

    document.querySelectorAll(".free-engine-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked() || btn.getAttribute("aria-disabled") === "true" || btn.disabled) {
          return;
        }
        setFreeEngine(btn.dataset.freeEngine || "google_free");
      });
    });

    document.querySelectorAll(".slot-option").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked() || btn.getAttribute("aria-disabled") === "true") {
          return;
        }
        const isEngine = Boolean(btn.dataset.engineSlot);
        const sel = isEngine ? "[data-engine-slot]" : "[data-lang-slot]";
        document.querySelectorAll(sel).forEach((other) => {
          other.setAttribute("aria-pressed", other === btn ? "true" : "false");
        });
      });
    });

    document.querySelectorAll(".persist-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        state.persistTouched = true;
        syncPersistPills(btn.dataset.persist || "session");
      });
    });

    const togglePoolBtn = byId("btn-toggle-pool-keys");
    if (togglePoolBtn) {
      togglePoolBtn.addEventListener("click", () => {
        state.poolDrawerExpanded = !state.poolDrawerExpanded;
        const st = state.credentialsCache[byId("ai-provider").value];
        syncCredPoolDrawer((st && st.key_count) || 0);
      });
    }

    document.querySelectorAll(".billing-tier-pill, .resume-billing-tier-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const lockScope = btn.classList.contains("resume-billing-tier-pill") ? "resume" : "all";
        if (isMutationLocked(lockScope)) {
          return;
        }
        setGeminiBillingTier(btn.dataset.billingTier || "free");
        if (btn.classList.contains("billing-tier-pill")) {
          refreshEstimate();
        }
      });
    });

    byId("ai-provider").addEventListener("change", () => {
      const prov = byId("ai-provider").value;
      setCredTestBadge("", "muted");
      applyProviderPresets(prov);
      refreshCredentials();
      refreshEstimate();
      if (prov === "ollama") {
        checkOllamaStatus();
      } else {
        syncOllamaCardForProvider(prov);
      }
    });

    const aiBaseUrlInput = byId("ai-base-url");
    if (aiBaseUrlInput) {
      aiBaseUrlInput.addEventListener("change", () => {
        if (byId("ai-provider").value === "ollama") {
          checkOllamaStatus();
        }
      });
    }

    const refreshModelsBtn = byId("btn-refresh-models");
    if (refreshModelsBtn) {
      refreshModelsBtn.addEventListener("click", () => {
        refreshOpenAiCompatModels();
      });
    }

    const aiTempInput = byId("ai-temperature");
    if (aiTempInput) {
      aiTempInput.addEventListener("change", () => {
        persistSessionState();
      });
    }

    const aiExtraParamsInput = byId("ai-extra-params");
    if (aiExtraParamsInput) {
      aiExtraParamsInput.addEventListener("input", () => {
        validateExtraParamsInput();
      });
      aiExtraParamsInput.addEventListener("change", () => {
        validateExtraParamsInput();
        persistSessionState();
      });
    }

    const ollamaRecheckBtn = byId("btn-ollama-recheck");
    if (ollamaRecheckBtn) {
      ollamaRecheckBtn.addEventListener("click", () => {
        checkOllamaStatus();
      });
    }

    const copyOllamaPullBtn = byId("btn-copy-ollama-pull");
    if (copyOllamaPullBtn) {
      copyOllamaPullBtn.addEventListener("click", async () => {
        const cmdEl = byId("ollama-pull-cmd");
        const feedbackEl = byId("ollama-copy-feedback");
        const cmdText = cmdEl ? cmdEl.textContent.trim() : "";
        if (!cmdText) {
          return;
        }
        let copied = false;
        try {
          if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
            await navigator.clipboard.writeText(cmdText);
            copied = true;
          }
        } catch (_err) {
          copied = false;
        }
        if (!copied) {
          try {
            const ta = document.createElement("textarea");
            ta.className = "sr-only";
            ta.value = cmdText;
            ta.setAttribute("readonly", "");
            document.body.appendChild(ta);
            ta.select();
            copied = document.execCommand("copy");
            ta.remove();
          } catch (_err) {
            copied = false;
          }
        }
        if (feedbackEl) {
          feedbackEl.textContent = copied
            ? "Perintah disalin!"
            : "Gagal menyalin otomatis; salin teks perintah secara manual.";
          feedbackEl.classList.remove("hidden");
          if (state.ollamaCopyTimer) {
            window.clearTimeout(state.ollamaCopyTimer);
          }
          state.ollamaCopyTimer = window.setTimeout(() => {
            feedbackEl.classList.add("hidden");
            feedbackEl.textContent = "";
            state.ollamaCopyTimer = null;
          }, 2500);
        }
      });
    }

    const presetSelect = byId("ai-model-preset");
    if (presetSelect) {
      presetSelect.addEventListener("change", () => {
        const selected = presetSelect.value;
        const customInput = byId("ai-model");
        if (selected === "__custom__") {
          customInput.classList.remove("hidden");
          customInput.focus();
        } else {
          customInput.classList.add("hidden");
          customInput.value = selected;
          refreshEstimate();
        }
        if (byId("ai-provider").value === "ollama") {
          syncOllamaSetupGuideVisibility();
        }
      });
    }

    byId("ai-model").addEventListener("input", () => {
      if (byId("ai-provider").value === "ollama") {
        syncOllamaSetupGuideVisibility();
      }
    });

    byId("ai-model").addEventListener("change", () => {
      refreshEstimate();
      if (byId("ai-provider").value === "ollama") {
        syncOllamaSetupGuideVisibility();
      }
    });

    const fbProvSelect = byId("fallback-provider-select");
    if (fbProvSelect) {
      fbProvSelect.addEventListener("change", () => {
        applyFallbackProviderPresets(fbProvSelect.value);
      });
    }
    const fbPresetSelect = byId("fallback-model-preset");
    if (fbPresetSelect) {
      fbPresetSelect.addEventListener("change", () => {
        const selected = fbPresetSelect.value;
        const customInput = byId("fallback-model-input");
        if (selected === "__custom__") {
          customInput.classList.remove("hidden");
          customInput.focus();
        } else {
          customInput.classList.add("hidden");
          customInput.value = selected;
        }
      });
    }
    const addFallbackBtn = byId("btn-add-fallback");
    if (addFallbackBtn) {
      addFallbackBtn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        hideAlert();
        if (state.fallbackChain.length >= 3) {
          showAlert("Maksimal 3 provider cadangan dalam rantai failover.");
          return;
        }
        const prov = byId("fallback-provider-select").value;
        const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
        const rawModel = byId("fallback-model-input").value.trim();
        const modelId = rawModel || (catalog[prov] && catalog[prov].default_model) || "";
        const dup = state.fallbackChain.some(
          (e) => e.provider === prov && (e.model_id || "") === modelId
        );
        if (dup) {
          showAlert("Provider & model cadangan ini sudah ada dalam daftar.");
          return;
        }
        state.fallbackChain.push({ provider: prov, model_id: modelId || null });
        renderFallbackChain();
      });
    }

    byId("btn-save-cred").addEventListener("click", async () => {
      if (isMutationLocked("credentials")) {
        return;
      }
      await saveCredentialForProvider(byId("ai-provider").value, byId("ai-api-key"));
    });

    const testCredBtn = byId("btn-test-cred");
    if (testCredBtn) {
      testCredBtn.addEventListener("click", async () => {
        if (isMutationLocked("credentials")) {
          return;
        }
        await testCredentialForProvider(byId("ai-provider").value, {
          keyInputEl: byId("ai-api-key"),
          triggerBtn: testCredBtn,
        });
      });
    }

    const addPoolKeyBtn = byId("btn-add-pool-key");
    if (addPoolKeyBtn) {
      addPoolKeyBtn.addEventListener("click", async () => {
        if (isMutationLocked("credentials")) {
          return;
        }
        await addPoolKeyForProvider(byId("ai-provider").value, byId("ai-api-key"));
      });
    }

    byId("btn-delete-cred").addEventListener("click", async () => {
      if (isMutationLocked("credentials")) {
        return;
      }
      hideAlert();
      const provider = byId("ai-provider").value;
      try {
        await apiFetch(`/api/credentials/${encodeURIComponent(provider)}`, {
          method: "DELETE",
        });
        setCredTestBadge("", "muted");
        await refreshCredentials();
        showAlert("Kredensial dihapus.", "info");
      } catch (err) {
        showAlert(err.message);
      }
    });

    byId("btn-run-profiler").addEventListener("click", async () => {
      if (!state.scanId || isMutationLocked()) {
        return;
      }
      hideAlert();
      const btn = byId("btn-run-profiler");
      setBusy(btn, true);
      try {
        const prov = byId("ai-provider").value;
        const resp = await apiFetch("/api/profile", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            scan_id: state.scanId,
            provider: prov,
            model: byId("ai-model").value.trim() || null,
            base_url: getAiBaseUrl(prov),
            billing_tier: prov === "gemini" ? state.geminiBillingTier : "free",
          }),
        });
        const data = await resp.json();
        byId("profile-yaml").value = data.profile_yaml || "";
        const profDisclosure = byId("profiler-disclosure");
        if (profDisclosure) {
          profDisclosure.open = true;
        }
        showAlert("Auto-Profiler selesai. Silakan periksa Pronoun Matrix di bawah.", "info");
      } catch (err) {
        showAlert(err.message);
      } finally {
        setBusy(btn, false);
      }
    });

    function setStartJobLoadingUi(mode, active) {
      const isFreeTarget = mode === "free";
      const configs = [
        {
          isTarget: active && isFreeTarget,
          btnId: "btn-start-free",
          labelId: "btn-start-free-label",
          idle: "Mulai Terjemahkan",
        },
        {
          isTarget: active && !isFreeTarget,
          btnId: "btn-start-ai",
          labelId: "btn-start-ai-label",
          idle: getAiStartIdleLabel(state.mode),
        },
      ];
      configs.forEach((cfg) => {
        const btn = byId(cfg.btnId);
        const label = byId(cfg.labelId);
        const spinner = btn ? btn.querySelector(".btn-spinner") : null;
        if (btn) {
          if (active) {
            btn.setAttribute("aria-disabled", "true");
          } else {
            btn.removeAttribute("aria-disabled");
          }
        }
        if (spinner) {
          spinner.classList.toggle("hidden", !cfg.isTarget);
        }
        if (label) {
          label.textContent = cfg.isTarget ? "Menyiapkan terjemahan…" : cfg.idle;
        }
      });
    }

    async function handleStartJobClick(mode) {
      if (state.isStartingJob || isMutationLocked()) {
        return;
      }
      state.isStartingJob = true;
      applyUiLockState();
      setStartJobLoadingUi(mode, true);
      try {
        await startJob(mode);
      } catch (err) {
        showAlert(err.message);
      } finally {
        setStartJobLoadingUi(mode, false);
        state.isStartingJob = false;
        applyUiLockState();
      }
    }

    byId("btn-start-free").addEventListener("click", () => handleStartJobClick("free"));
    byId("btn-start-ai").addEventListener("click", () =>
      handleStartJobClick(state.mode === "hybrid" ? "hybrid" : "ai")
    );

    const MAX_CUSTOM_RULES_BYTES = 512 * 1024;
    function setCustomRulesUi(kind, { badgeText, warn = false, errorText = "" }) {
      const isGlossary = kind === "glossary";
      const badgeEl = byId(isGlossary ? "custom-glossary-badge" : "custom-qa-rules-badge");
      const errEl = byId(isGlossary ? "custom-glossary-error" : "custom-qa-rules-error");
      if (badgeEl) {
        badgeEl.textContent = badgeText;
        badgeEl.classList.toggle("status-tag-warn", Boolean(warn));
        badgeEl.classList.toggle("status-tag-muted", !warn && badgeText === "Opsional");
      }
      if (errEl) {
        errEl.textContent = errorText;
        errEl.classList.toggle("hidden", !errorText);
      }
    }

    function openCustomRulesDrawerOnError() {
      const advDisc = byId("advanced-settings-disclosure");
      if (advDisc) {
        advDisc.open = true;
      }
      const crDisc = byId("custom-rules-disclosure");
      if (crDisc) {
        crDisc.open = true;
      }
    }

    async function handleCustomRulesUpload(kind, inputEl) {
      if (isMutationLocked()) {
        return;
      }
      const isGlossary = kind === "glossary";
      const file = inputEl.files && inputEl.files[0];
      if (!file) {
        return;
      }
      if (file.size > MAX_CUSTOM_RULES_BYTES) {
        if (isGlossary) {
          state.customGlossaryError = true;
          state.customGlossaryYaml = null;
        } else {
          state.customQaRulesError = true;
          state.customQaRulesYaml = null;
        }
        openCustomRulesDrawerOnError();
        setCustomRulesUi(kind, {
          badgeText: "Terlalu besar",
          warn: true,
          errorText: "Ukuran file melebihi batas 512 KB.",
        });
        return;
      }
      let text = "";
      try {
        text = await file.text();
        const byteLen =
          typeof TextEncoder !== "undefined" ? new TextEncoder().encode(text).length : text.length;
        if (byteLen > MAX_CUSTOM_RULES_BYTES) {
          throw new Error("Ukuran file melebihi batas 512 KB.");
        }
        const resp = await apiFetch("/api/custom-rules/validate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind, content: text }),
        });
        const data = await resp.json();
        const summary = data.summary || {};
        if (isGlossary) {
          state.customGlossaryYaml = text;
          state.customGlossaryError = false;
          setCustomRulesUi(kind, { badgeText: `${summary.terms || 0} istilah` });
        } else {
          state.customQaRulesYaml = text;
          state.customQaRulesError = false;
          setCustomRulesUi(kind, {
            badgeText: `${summary.avoid || 0} hindari · ${summary.replacements || 0} ganti · ${summary.forbidden || 0} larang`,
          });
        }
      } catch (err) {
        if (isGlossary) {
          state.customGlossaryError = true;
          state.customGlossaryYaml = null;
        } else {
          state.customQaRulesError = true;
          state.customQaRulesYaml = null;
        }
        openCustomRulesDrawerOnError();
        setCustomRulesUi(kind, {
          badgeText: "Tidak valid",
          warn: true,
          errorText: (err && err.message) || "Format aturan kustom tidak valid.",
        });
      }
    }

    function clearCustomRules(kind) {
      if (isMutationLocked()) {
        return;
      }
      const isGlossary = kind === "glossary";
      const inputEl = byId(isGlossary ? "input-custom-glossary" : "input-custom-qa-rules");
      if (inputEl) {
        inputEl.value = "";
      }
      if (isGlossary) {
        state.customGlossaryYaml = "";
        state.customGlossaryError = false;
      } else {
        state.customQaRulesYaml = "";
        state.customQaRulesError = false;
      }
      setCustomRulesUi(kind, { badgeText: "Opsional" });
    }

    async function downloadCustomRulesTemplate(kind) {
      try {
        const resp = await apiFetch(`/api/templates/${encodeURIComponent(kind)}`);
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `${kind}_starter.yaml`;
        document.body.appendChild(link);
        link.click();
        if (link.remove) {
          link.remove();
        }
        URL.revokeObjectURL(url);
      } catch (err) {
        showAlert((err && err.message) || "Gagal mengunduh template.");
      }
    }

    const inputCustomGlossary = byId("input-custom-glossary");
    if (inputCustomGlossary) {
      inputCustomGlossary.addEventListener("change", () =>
        handleCustomRulesUpload("glossary", inputCustomGlossary)
      );
    }
    const inputCustomQaRules = byId("input-custom-qa-rules");
    if (inputCustomQaRules) {
      inputCustomQaRules.addEventListener("change", () =>
        handleCustomRulesUpload("qa_rules", inputCustomQaRules)
      );
    }
    const btnClearGlossary = byId("btn-clear-custom-glossary");
    if (btnClearGlossary) {
      btnClearGlossary.addEventListener("click", () => clearCustomRules("glossary"));
    }
    const btnClearQaRules = byId("btn-clear-custom-qa-rules");
    if (btnClearQaRules) {
      btnClearQaRules.addEventListener("click", () => clearCustomRules("qa_rules"));
    }
    const btnDlGlossary = byId("btn-dl-glossary-template");
    if (btnDlGlossary) {
      btnDlGlossary.addEventListener("click", () => downloadCustomRulesTemplate("glossary"));
    }
    const btnDlQaRules = byId("btn-dl-qa-rules-template");
    if (btnDlQaRules) {
      btnDlQaRules.addEventListener("click", () => downloadCustomRulesTemplate("qa_rules"));
    }

    async function executeResume(payload) {
      if (!state.jobId || state.isResumingJob || isMutationLocked("resume")) {
        return;
      }
      hideAlert();
      setResumeBusy(true);
      try {
        const targetMode =
          (payload && payload.mode) || (state.lastJobSnap && state.lastJobSnap.mode) || state.mode;
        const targetFreeEngine =
          (payload && payload.free_engine) ||
          (state.lastJobSnap && state.lastJobSnap.free_engine) ||
          "google_free";
        const needsBridge =
          (targetMode === "free" || targetMode === "hybrid") &&
          targetFreeEngine === "chrome_builtin";
        if (needsBridge) {
          await prepareChromeTranslatorForGesture(targetMode);
        }

        const opts = { method: "POST" };
        if (payload !== null && payload !== undefined) {
          const reqPayload = Object.assign({}, payload);
          if (
            reqPayload.mode &&
            reqPayload.mode !== "free" &&
            reqPayload.provider === "gemini" &&
            reqPayload.billing_tier === undefined
          ) {
            reqPayload.billing_tier = state.geminiBillingTier || "free";
          }
          opts.headers = { "Content-Type": "application/json" };
          opts.body = JSON.stringify(reqPayload);
        }
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/resume`, opts);
        const snap = await resp.json();
        state.resumePausedJobId = null;
        applyJobSnapshot(snap);
        if (!["completed", "cancelled", "failed"].includes(snap.status) && !state.sseController) {
          connectJobStream(snap.job_id);
        }
        if (snap.free_engine === "chrome_builtin" && state.chromeTranslator) {
          runChromeBridgeLoop(snap.job_id);
        }
      } catch (err) {
        destroyChromeTranslator();
        showAlert(err.message);
      } finally {
        setResumeBusy(false);
      }
    }

    byId("btn-job-pause").addEventListener("click", async () => {
      if (!state.jobId || state.isPausingJob || state.isCancellingJob) {
        return;
      }
      const pauseBtn = byId("btn-job-pause");
      const phaseDetailEl = byId("live-phase-detail");
      state.isPausingJob = true;
      pauseBtn.disabled = true;
      pauseBtn.textContent = "Menjeda...";
      if (phaseDetailEl) {
        phaseDetailEl.textContent = "Menunggu unit aktif selesai untuk jeda aman…";
        phaseDetailEl.classList.remove("hidden");
      }
      try {
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/pause`, {
          method: "POST",
        });
        const snap = await resp.json();
        if (snap.status === "paused" || ["completed", "cancelled", "failed"].includes(snap.status)) {
          state.isPausingJob = false;
        }
        applyJobSnapshot(snap);
      } catch (err) {
        state.isPausingJob = false;
        pauseBtn.disabled = false;
        pauseBtn.textContent = "Jeda";
        showAlert(err.message);
      }
    });

    byId("btn-job-resume").addEventListener("click", () => executeResume(null));

    byId("btn-job-cancel").addEventListener("click", async () => {
      if (!state.jobId || state.isCancellingJob) {
        return;
      }
      const cancelBtn = byId("btn-job-cancel");
      const pauseBtn = byId("btn-job-pause");
      const statusLabelEl = byId("live-status-label");
      const phaseDetailEl = byId("live-phase-detail");
      state.isCancellingJob = true;
      cancelBtn.disabled = true;
      cancelBtn.textContent = "Membatalkan...";
      if (pauseBtn) {
        pauseBtn.disabled = true;
      }
      if (statusLabelEl) {
        statusLabelEl.textContent = "Membatalkan...";
      }
      if (phaseDetailEl) {
        phaseDetailEl.textContent = "Menghentikan proses & menyimpan progres cache…";
        phaseDetailEl.classList.remove("hidden");
      }
      try {
        destroyChromeTranslator();
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/cancel`, {
          method: "POST",
        });
        const snap = await resp.json();
        if (["completed", "cancelled", "failed"].includes(snap.status)) {
          state.isCancellingJob = false;
        }
        applyJobSnapshot(snap);
      } catch (err) {
        state.isCancellingJob = false;
        cancelBtn.disabled = false;
        cancelBtn.textContent = "Batalkan";
        if (pauseBtn) {
          pauseBtn.disabled = false;
        }
        showAlert(err.message);
      }
    });

    const backSettingsBtn = byId("btn-job-back-settings");
    if (backSettingsBtn) {
      backSettingsBtn.addEventListener("click", () => {
        hideAlert();
        goToStep(2);
      });
    }

    const resumeSameBtn = byId("btn-resume-same");
    if (resumeSameBtn) {
      resumeSameBtn.addEventListener("click", () => executeResume(null));
    }

    const resumeFreeBtn = byId("btn-resume-free");
    if (resumeFreeBtn) {
      resumeFreeBtn.addEventListener("click", () =>
        executeResume({
          mode: "free",
          free_engine: "google_free",
          register: state.freeRegister || "santai",
        })
      );
    }

    const resumeProviderSel = byId("resume-provider");
    if (resumeProviderSel) {
      resumeProviderSel.addEventListener("change", () => {
        applyResumeProviderPresets(resumeProviderSel.value);
        refreshResumeCredentials();
      });
    }

    const resumePresetSel = byId("resume-model-preset");
    if (resumePresetSel) {
      resumePresetSel.addEventListener("change", () => {
        const selected = resumePresetSel.value;
        const customInput = byId("resume-model");
        if (selected === "__custom__") {
          customInput.classList.remove("hidden");
          customInput.focus();
        } else {
          customInput.classList.add("hidden");
          customInput.value = selected;
        }
      });
    }

    const resumeSaveCredBtn = byId("btn-resume-save-cred");
    if (resumeSaveCredBtn) {
      resumeSaveCredBtn.addEventListener("click", async () => {
        if (isMutationLocked("credentials")) {
          return;
        }
        const prov = byId("resume-provider").value;
        await saveCredentialForProvider(prov, byId("resume-api-key"));
      });
    }

    const resumeSwitchBtn = byId("btn-resume-switch");
    if (resumeSwitchBtn) {
      resumeSwitchBtn.addEventListener("click", async () => {
        const provider = byId("resume-provider").value;
        const mode = byId("resume-mode").value === "ai" ? "ai" : "hybrid";
        const model = byId("resume-model").value.trim() || null;
        const baseUrlEl = byId("resume-base-url");
        const baseUrl =
          (provider === "ollama" || provider === "openai_compat") && baseUrlEl
            ? baseUrlEl.value.trim() || null
            : null;
        const billingTier = provider === "gemini" ? state.geminiBillingTier || "free" : "free";
        await executeResume({
          mode,
          provider,
          model,
          base_url: baseUrl,
          billing_tier: billingTier,
        });
      });
    }

    document.querySelectorAll(".btn-download").forEach((btn) => {
      btn.addEventListener("click", () => downloadArtifact(btn.dataset.artifact));
    });

    byId("btn-import-xlsx").addEventListener("click", async () => {
      if (!state.jobId || state.isImportingXlsx || isMutationLocked()) {
        return;
      }
      hideAlert();
      const input = byId("input-import-xlsx");
      const file = input.files && input.files[0];
      if (!file) {
        showAlert("Pilih file review.xlsx yang sudah diedit terlebih dahulu.");
        return;
      }
      const btn = byId("btn-import-xlsx");
      state.isImportingXlsx = true;
      applyUiLockState();
      setBusy(btn, true);
      try {
        const form = new FormData();
        form.append("file", file);
        const resp = await apiFetch(
          `/api/jobs/${encodeURIComponent(state.jobId)}/import-xlsx`,
          { method: "POST", body: form }
        );
        const data = await resp.json();
        await loadJobSummary(state.jobId);
        if (data.imported_rows > 0) {
          showAlert(
            `Berhasil memperbarui ${data.imported_rows} baris dari review manual. Silakan unduh ulang patch.`,
            "info"
          );
        } else {
          showAlert(
            "Tidak ada baris valid yang diimpor. Periksa isi kolom translation_id dan keutuhan kode escape MV/MZ."
          );
        }
      } catch (err) {
        showAlert(err.message);
      } finally {
        state.isImportingXlsx = false;
        setBusy(btn, false);
        applyUiLockState();
      }
    });

    async function attachJob(jobId, options = {}) {
      const fromRestore = Boolean(options && options.fromRestore);
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      let snap = await resp.json();
      state.jobId = snap.job_id;
      state.scanId = snap.scan_id;
      state.jobStatus = snap.status;
      state.maxStep = snap.status === "completed" ? 4 : Math.max(state.maxStep, 3);
      persistSessionState();
      try {
        const scanResp = await apiFetch(`/api/scans/${encodeURIComponent(snap.scan_id)}`);
        renderScanSummary(await scanResp.json(), {
          preserveJob: true,
          skipStepChange: true,
          silent: true,
        });
      } catch (_err) {
        // Scan summary may not exist across process boundaries; job UI still renders cleanly.
      }
      if (snap.mode === "free" || snap.mode === "hybrid" || snap.mode === "ai") {
        setMode(snap.mode);
      }
      if (snap.free_engine === "chrome_builtin" || snap.free_engine === "google_free") {
        setFreeEngine(snap.free_engine);
      }
      if (
        fromRestore &&
        snap.free_engine === "chrome_builtin" &&
        (snap.status === "running" || snap.status === "queued") &&
        !state.chromeTranslator
      ) {
        try {
          const pauseResp = await apiFetch(`/api/jobs/${encodeURIComponent(snap.job_id)}/pause`, {
            method: "POST",
          });
          snap = await pauseResp.json();
          showAlert(
            "Halaman dimuat ulang. Klik Lanjutkan untuk mengaktifkan kembali Chrome Built-in Translator.",
            "info"
          );
        } catch (_pauseErr) {
          // Best-effort pause when restoring a reloaded bridge job.
        }
      }
      const aiProvSel = byId("ai-provider");
      if (snap.provider && aiProvSel && state.providerCatalog[snap.provider]) {
        aiProvSel.value = snap.provider;
        applyProviderPresets(snap.provider);
        refreshCredentials();
        const snapModel = snap.model_id || snap.model;
        if (snapModel) {
          const presetSel = byId("ai-model-preset");
          const modelInput = byId("ai-model");
          const hasOpt =
            presetSel && Array.from(presetSel.options).some((opt) => opt.value === snapModel);
          if (hasOpt) {
            presetSel.value = snapModel;
            if (modelInput) {
              modelInput.value = snapModel;
              modelInput.classList.add("hidden");
            }
          } else if (presetSel && modelInput) {
            presetSel.value = "__custom__";
            modelInput.value = snapModel;
            modelInput.classList.remove("hidden");
          }
          if (snap.provider === "ollama") {
            updateOllamaPullCommand();
          }
          syncCustomSelect(presetSel);
        }
      }
      applyJobSnapshot(snap);
      goToStep(snap.status === "completed" ? 4 : 3);
      if (["completed", "cancelled", "failed"].includes(snap.status)) {
        byId("status-connection").textContent = "Selesai";
      } else {
        connectJobStream(snap.job_id);
      }
    }

    async function resyncActiveJobFromServer() {
      try {
        const jobsResp = await fetch("/api/jobs", { headers: apiHeaders() });
        if (!jobsResp.ok) {
          return;
        }
        const jobs = await jobsResp.json();
        const active = Array.isArray(jobs)
          ? jobs.find((j) => ["queued", "running", "paused"].includes(j.status))
          : null;
        if (active) {
          await attachJob(active.job_id);
        } else {
          state.jobStatus = null;
          applyUiLockState();
        }
      } catch (_err) {
        // Ignore resync errors if backend is unreachable.
      }
    }
    activeResyncHandler = resyncActiveJobFromServer;

    async function restoreSession() {
      try {
        const saved = loadSessionState();
        if (saved) {
          const tempEl = byId("ai-temperature");
          if (tempEl && typeof saved.temperature === "string" && saved.temperature.trim() !== "") {
            tempEl.value = saved.temperature;
          }
          const extraEl = byId("ai-extra-params");
          if (extraEl && typeof saved.extraParamsText === "string" && saved.extraParamsText) {
            extraEl.value = saved.extraParamsText;
            validateExtraParamsInput();
          }
        }
        if (saved && saved.jobId) {
          try {
            await attachJob(saved.jobId, { fromRestore: true });
            return;
          } catch (_err) {
            clearSessionState();
          }
        } else if (saved && saved.scanId) {
          try {
            const scanResp = await apiFetch(`/api/scans/${encodeURIComponent(saved.scanId)}`);
            renderScanSummary(await scanResp.json(), { silent: true });
            return;
          } catch (_err) {
            clearSessionState();
          }
        }
        try {
          const jobsResp = await apiFetch("/api/jobs");
          const jobs = await jobsResp.json();
          const active = Array.isArray(jobs)
            ? jobs.find((j) => ["queued", "running", "paused"].includes(j.status))
            : null;
          if (active) {
            await attachJob(active.job_id, { fromRestore: true });
          }
        } catch (_err) {
          // Fresh server session with no active jobs.
        }
      } finally {
        state.isHydrating = false;
        applyUiLockState();
      }
    }

    if (bc) {
      bc.addEventListener("message", async (evt) => {
        const msg = evt.data;
        if (!msg) {
          return;
        }
        if (msg.type === "ping") {
          if (state.scanId || state.jobId) {
            bc.postMessage({ type: "sync", scanId: state.scanId, jobId: state.jobId });
          }
          return;
        }
        if ((msg.type === "job" || msg.type === "sync") && msg.jobId && msg.jobId !== state.jobId) {
          try {
            await attachJob(msg.jobId);
          } catch (_err) {
            // Ignore stale cross-tab job references.
          }
          return;
        }
        if (
          (msg.type === "scan" || msg.type === "sync") &&
          msg.scanId &&
          msg.scanId !== state.scanId &&
          !state.jobId
        ) {
          try {
            const scanResp = await apiFetch(`/api/scans/${encodeURIComponent(msg.scanId)}`);
            renderScanSummary(await scanResp.json(), { silent: true });
          } catch (_err) {
            // Ignore stale scan references.
          }
        }
      });
      bc.postMessage({ type: "ping" });
    }
    async function syncActiveJob() {
      if (!state.jobId) {
        return;
      }
      const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
      if (isTerminal) {
        return;
      }
      updateLiveDurationDisplay();
      try {
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}`);
        const snap = await resp.json();
        applyJobSnapshot(snap);
        if (!["completed", "cancelled", "failed"].includes(snap.status) && !state.sseController) {
          connectJobStream(state.jobId);
        }
      } catch (_err) {
        // Ignore transient resync failure; active SSE reconnects automatically.
      }
    }

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        syncActiveJob();
      }
    });

    if (typeof window.addEventListener === "function") {
      window.addEventListener("beforeunload", (event) => {
        if (state.jobStatus === "running" || state.jobStatus === "queued") {
          event.preventDefault();
          event.returnValue = "";
        }
      });
      window.addEventListener("pagehide", () => {
        destroyChromeTranslator();
      });
    }

    if (typeof window !== "undefined") {
      window.__LOKARPG_EDITOR_BRIDGE__ = {
        getJobId: () => state.jobId,
        apiFetch,
        onClose: (updatedSummary) => {
          const edView = byId("result-editor-view");
          if (edView) edView.classList.add("hidden");
          const sumView = byId("result-summary-view");
          if (sumView) sumView.classList.remove("hidden");
          if (updatedSummary) {
            renderJobSummary(updatedSummary);
          }
        },
        triggerPatchDownload: () => downloadArtifact("zip"),
        showAlert,
        syncCustomSelect,
      };
    }

    initChromeTranslatorSupport();
    applyUiLockState();
    restoreSession();
  });
})();
