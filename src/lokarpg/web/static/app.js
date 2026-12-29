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
  try {
    delete window.__LOCAL_TOKEN__;
  } catch (_err) {
    // Non-configurable property in synthetic harnesses.
  }
  const FALLBACK_PROVIDER_CATALOG = {
    gemini: {
      label: "Google Gemini",
      default_model: "gemini-3.5-flash-lite",
      hint: "Rekomendasi EN/JP->ID cepat; Free 15 RPM / 250K TPM / 500 RPD.",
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
      hint: "Kualitas naratif EN/JP->ID tinggi untuk dialog RPG panjang.",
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
      default_model: "qwen3:8b",
      hint: "100% offline di komputer sendiri tanpa API key.",
      notice: "",
      models: [
        {
          id: "qwen3:8b",
          label: "qwen3:8b",
          note: "Lokal 8B default (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)",
        },
        {
          id: "sailor2:8b",
          label: "sailor2:8b",
          note: "Model Asia Tenggara 8B (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)",
        },
        {
          id: "translategemma:4b",
          label: "translategemma:4b",
          note: "Khusus Stage 2 ringan 4B (VRAM ~3 GB, bukan Stage 1)",
        },
        { id: "gemma4:e4b", label: "gemma4:e4b", note: "Lokal ringan 4B (VRAM ~5 GB, RAM >=8 GB)" },
        {
          id: "gemma4:12b",
          label: "gemma4:12b",
          note: "Opsional 12B (VRAM >=10-12 GB, bisa spill di 8 GB)",
        },
        { id: "qwen3:14b", label: "qwen3:14b", note: "Opsional 14B (VRAM >=12 GB, RAM >=16 GB)" },
        { id: "gemma4:26b", label: "gemma4:26b", note: "Lokal MoE 26B (~17 GB, RAM >=24 GB)" },
        { id: "gemma4:31b", label: "gemma4:31b", note: "Lokal 31B (~20 GB, RAM >=24 GB)" },
        {
          id: "translategemma:12b",
          label: "translategemma:12b",
          note: "Khusus Stage 2 opsional 12B (~8 GB, bukan Stage 1)",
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
    sourceLang: "auto",
    sourceLangTouched: false,
    detectedSourceLang: "en",
    rawDetectedSourceLang: "en",
    sourceLangCounts: null,
    freeRegister: "santai",
    freeEngine: "google_free",
    chromeTranslator: null,
    chromeTranslatorCache: {},
    chromeBridgeController: null,
    chromeBridgeJobId: null,
    chromeAvailability: "unknown",
    mode: "free",
    activePreset: "free",
    sfxMode: "localize",
    qaMetadata: null,
    persistMode: "session",
    persistTouched: false,
    poolDrawerExpanded: false,
    geminiBillingTier: "free",
    sseController: null,
    sseReconnectTimer: null,
    sseFallbackPollTimer: null,
    sseRetries: 0,
    jobEpoch: 0,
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
    lastJobRequestBody: null,
    pendingBroadcastJobId: null,
    eventsLogJobId: null,
    eventsLog: [],
    lastEventSeq: 0,
    eventFilter: "all",
    hybridRegister: "",
    providerParams: {},
    providerBaseUrls: {},
    resumeProviderBaseUrls: {},
    maxFallbackChain: 5,
    customGlossaryYaml: null,
    customGlossaryError: false,
    customQaRulesYaml: null,
    customQaRulesError: false,
    glossaryDrawerDirty: false,
    extraParamsError: false,
    fallbackChain: [],
  };

  let estimateSeq = 0;
  let estimateAbort = null;
  let credentialsSeq = 0;
  let credentialsAbort = null;
  let resumeCredsSeq = 0;
  let resumeCredsAbort = null;
  let testCredSeq = 0;
  let testCredAbort = null;
  let modelsSeq = 0;
  let modelsAbort = null;
  let chromeSupportSeq = 0;
  let attachJobSeq = 0;
  let resumeOpSeq = 0;
  const customRulesSeq = { glossary: 0, qa_rules: 0 };
  const customRulesAbort = { glossary: null, qa_rules: null };
  const pendingTelemetry = { live: null, result: null };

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

  const renderedEventState = {
    live: { jobId: null, filter: "all", lastSeq: -1, count: 0, empty: false },
    result: { jobId: null, filter: "all", lastSeq: -1, count: 0, empty: false },
  };

  function isTerminalJobStatus(status) {
    return status === "completed" || status === "cancelled" || status === "failed";
  }

  function resetEventsLog(nextJobId = null) {
    state.eventsLogJobId = nextJobId;
    state.eventsLog = [];
    state.lastEventSeq = 0;
    ["live", "result"].forEach((prefix) => {
      renderedEventState[prefix] = {
        jobId: nextJobId,
        filter: state.eventFilter || "all",
        lastSeq: -1,
        count: 0,
        empty: false,
      };
    });
    const resEventsEl =
      typeof document !== "undefined" && typeof document.getElementById === "function"
        ? document.getElementById("result-events-list")
        : null;
    if (resEventsEl) {
      renderEventsIncremental("result", resEventsEl, []);
    }
  }

  function mergeJobEvents(snap) {
    if (!snap) {
      resetEventsLog(null);
      return [];
    }
    const snapJobId = snap.job_id || state.jobId || null;
    if (snapJobId !== state.eventsLogJobId) {
      resetEventsLog(snapJobId);
    }
    const incoming = Array.isArray(snap.recent_events) ? snap.recent_events : [];
    const hasSeqs = incoming.some((ev) => ev && typeof ev.seq === "number" && ev.seq > 0);
    if (hasSeqs) {
      const seen = new Set(
        state.eventsLog.filter((e) => e && typeof e.seq === "number" && e.seq > 0).map((e) => e.seq)
      );
      incoming.forEach((ev) => {
        if (!ev) return;
        const seq = typeof ev.seq === "number" ? ev.seq : 0;
        if (seq > 0) {
          if (!seen.has(seq)) {
            seen.add(seq);
            state.eventsLog.push(ev);
          }
          if (seq > state.lastEventSeq) {
            state.lastEventSeq = seq;
          }
        }
      });
      state.eventsLog.sort((a, b) => (a.seq || 0) - (b.seq || 0));
      if (state.eventsLog.length > 150) {
        state.eventsLog = state.eventsLog.slice(-150);
      }
    } else if (incoming.length > 0) {
      state.eventsLog = incoming.slice(-150);
    }
    return state.eventsLog;
  }

  function getFilteredEvents() {
    const filter = state.eventFilter || "all";
    if (filter === "warn_error") {
      return state.eventsLog.filter((ev) => {
        const lvl = (ev && ev.level) || "info";
        return lvl === "warn" || lvl === "error";
      });
    }
    return state.eventsLog;
  }

  function buildEventListItem(ev) {
    const level = (ev && ev.level) || "info";
    const li = document.createElement("li");
    li.className = `telemetry-event event-level-${level}`;
    if (ev && typeof ev.seq === "number" && ev.seq > 0) {
      li.dataset.seq = String(ev.seq);
    }
    const timeCode = document.createElement("code");
    timeCode.className = "event-time tabular";
    timeCode.textContent = formatOffsetTimestamp(ev && ev.offset_seconds);

    const msg = document.createElement("span");
    msg.className = "event-msg";
    msg.textContent = (ev && ev.message) || "";

    li.append(timeCode, msg);
    return li;
  }

  function renderEventsIncremental(prefix, eventsEl, filtered) {
    const filter = state.eventFilter || "all";
    const curJobId = state.eventsLogJobId;
    const prev = renderedEventState[prefix];
    const hasSeqs = filtered.some((ev) => ev && typeof ev.seq === "number" && ev.seq > 0);

    if (filtered.length === 0) {
      if (prev.empty && prev.jobId === curJobId && prev.filter === filter) {
        return;
      }
      const emptyLi = document.createElement("li");
      emptyLi.className = "telemetry-event telemetry-event-empty";
      emptyLi.textContent =
        filter === "warn_error"
          ? "Belum ada peringatan atau error."
          : "Belum ada aktivitas tercatat.";
      eventsEl.replaceChildren(emptyLi);
      renderedEventState[prefix] = { jobId: curJobId, filter, lastSeq: -1, count: 0, empty: true };
      return;
    }

    const canAppend =
      hasSeqs &&
      !prev.empty &&
      prev.jobId === curJobId &&
      prev.filter === filter &&
      prev.lastSeq >= 0 &&
      typeof eventsEl.appendChild === "function" &&
      filtered.length >= prev.count &&
      filtered.length <= 150 &&
      prev.count > 0;

    if (canAppend) {
      const minSeq =
        filtered.length > 0 && typeof filtered[0].seq === "number" ? filtered[0].seq : 0;
      while (eventsEl.firstChild) {
        const rawFirstSeq =
          eventsEl.firstChild.dataset && eventsEl.firstChild.dataset.seq;
        const firstSeq = rawFirstSeq !== undefined ? Number(rawFirstSeq) : NaN;
        if (!Number.isFinite(firstSeq) || (minSeq > 0 && firstSeq < minSeq)) {
          eventsEl.removeChild(eventsEl.firstChild);
        } else {
          break;
        }
      }
      const toAppend = filtered.filter(
        (ev) => ev && typeof ev.seq === "number" && ev.seq > prev.lastSeq
      );
      toAppend.forEach((ev) => eventsEl.appendChild(buildEventListItem(ev)));
      while (eventsEl.children && eventsEl.children.length > 150 && eventsEl.firstChild) {
        eventsEl.removeChild(eventsEl.firstChild);
      }
      if (!eventsEl.children || eventsEl.children.length === filtered.length) {
        const maxSeq = filtered[filtered.length - 1].seq || prev.lastSeq;
        renderedEventState[prefix] = {
          jobId: curJobId,
          filter,
          lastSeq: maxSeq,
          count: filtered.length,
          empty: false,
        };
        return;
      }
    }

    const evNodes = filtered.map(buildEventListItem);
    eventsEl.replaceChildren(...evNodes);
    const maxSeq =
      hasSeqs && typeof filtered[filtered.length - 1].seq === "number"
        ? filtered[filtered.length - 1].seq
        : -1;
    renderedEventState[prefix] = {
      jobId: curJobId,
      filter,
      lastSeq: maxSeq,
      count: filtered.length,
      empty: false,
    };
  }

  function applyEventFilter(nextFilter) {
    state.eventFilter = nextFilter === "warn_error" ? "warn_error" : "all";
    document.querySelectorAll("[data-event-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.dataset.eventFilter === state.eventFilter ? "true" : "false");
    });
    ["live", "result"].forEach((prefix) => {
      const eventsEl = byId(`${prefix}-events-list`);
      if (eventsEl) {
        renderEventsIncremental(prefix, eventsEl, getFilteredEvents());
      }
    });
  }

  async function copyEventsLog(triggerBtn) {
    const filtered = getFilteredEvents();
    const lines = filtered.map((ev) => {
      const ts = formatOffsetTimestamp(ev && ev.offset_seconds);
      const lvl = String((ev && ev.level) || "info").toUpperCase();
      return `[${ts}] [${lvl}] ${(ev && ev.message) || ""}`;
    });
    const emptyCopyText =
      state.eventFilter === "warn_error"
        ? "Belum ada peringatan atau error."
        : "Belum ada aktivitas tercatat.";
    const text = lines.length > 0 ? lines.join("\n") : emptyCopyText;
    let copied = false;
    if (
      typeof navigator !== "undefined" &&
      navigator.clipboard &&
      typeof navigator.clipboard.writeText === "function"
    ) {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch (_err) {
        copied = false;
      }
    }
    if (!copied && typeof document.createElement === "function" && document.body) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.className = "sr-only";
      ta.setAttribute("readonly", "readonly");
      document.body.appendChild(ta);
      if (typeof ta.select === "function") ta.select();
      try {
        copied = typeof document.execCommand === "function" && document.execCommand("copy");
      } catch (_err) {
        copied = false;
      }
      document.body.removeChild(ta);
    }
    if (triggerBtn) {
      const prev = triggerBtn.dataset.origLabel || triggerBtn.textContent || "Salin Log";
      triggerBtn.dataset.origLabel = prev;
      triggerBtn.textContent = copied ? "Disalin!" : "Gagal Salin";
      setTimeout(() => {
        triggerBtn.textContent = prev;
      }, 1500);
    }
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

    // Skip redundant body DOM rebuilds while the disclosure is collapsed and unchanged.
    const disc = byId(`${prefix}-telemetry-disclosure`);
    const isCollapsed = Boolean(disc && !disc.open);
    const prevPending = pendingTelemetry[prefix];
    const eventsSig = snap
      ? [snap.event_seq || 0, Array.isArray(snap.recent_events) ? snap.recent_events.length : 0]
      : [0, 0];
    const renderSig = isCollapsed
      ? JSON.stringify([
          snap && snap.mode,
          snap && snap.free_engine,
          snap && snap.phase_steps,
          snap && snap.timing_breakdown,
          eventsSig,
          state.eventFilter,
        ])
      : "";
    if (snap) {
      mergeJobEvents(snap);
    }
    if (isCollapsed && prevPending && prevPending.sig === renderSig) {
      return;
    }
    pendingTelemetry[prefix] = isCollapsed
      ? { snap, elapsedOverride: elapsedSec, sig: renderSig }
      : null;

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
      bar.setAttribute("aria-label", item.label);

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

    const filteredEvents = snap ? getFilteredEvents() : [];
    renderEventsIncremental(prefix, eventsEl, filteredEvents);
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
      const provEl = byId("ai-provider");
      const prov = provEl ? provEl.value || "gemini" : "gemini";
      const tempEl = byId("ai-temperature");
      const extraEl = byId("ai-extra-params");
      const extraVal = extraEl ? extraEl.value : "";
      if (!state.providerParams || typeof state.providerParams !== "object") {
        state.providerParams = {};
      }
      if (extraVal.length < 8192) {
        state.providerParams[prov] = {
          temperature: tempEl ? tempEl.value : "0.2",
          extraParamsText: extraVal,
        };
      }
      const payloadStr = JSON.stringify({
        scanId: state.scanId,
        jobId: state.jobId,
        sourceLang: state.sourceLang,
        sourceLangTouched: Boolean(state.sourceLangTouched),
        provider: prov,
        providerParams: Object.fromEntries(
          Object.entries(state.providerParams).map(([k, s]) => [k, { temperature: s?.temperature }])
        ),
      });
      if (payloadStr.length < 8192) {
        window.sessionStorage.setItem("rpgmv_id_session", payloadStr);
      }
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

  function setConnectionStatus(text, kind = "ok") {
    const connEl = byId("status-connection");
    if (!connEl) {
      return;
    }
    connEl.textContent = text;
    if (connEl.classList) {
      connEl.classList.toggle("is-disconnected", kind === "disconnected");
      connEl.classList.toggle("is-reconnecting", kind === "reconnecting");
    }
  }

  function resetCustomRulesForNewScan() {
    ["glossary", "qa_rules"].forEach((bucket) => {
      if (customRulesAbort[bucket]) {
        customRulesAbort[bucket].abort();
        customRulesAbort[bucket] = null;
      }
      customRulesSeq[bucket] += 1;
    });
    state.customGlossaryYaml = null;
    state.customGlossaryError = false;
    state.customQaRulesYaml = null;
    state.customQaRulesError = false;
    [
      ["input-custom-glossary", "custom-glossary-badge", "custom-glossary-error"],
      ["input-custom-qa-rules", "custom-qa-rules-badge", "custom-qa-rules-error"],
    ].forEach(([inputId, badgeId, errId]) => {
      const inputEl = byId(inputId);
      if (inputEl) inputEl.value = "";
      const badgeEl = byId(badgeId);
      if (badgeEl) {
        badgeEl.textContent = "Opsional";
        if (badgeEl.classList) badgeEl.classList.remove("status-tag-warn");
      }
      const errEl = byId(errId);
      if (errEl) {
        errEl.textContent = "";
        if (errEl.classList) errEl.classList.add("hidden");
      }
    });
  }

  function clearSessionState() {
    clearSseReconnectTimer();
    hideSseReconnectButton();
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
    const provSel = byId("ai-provider");
    const activeProv = provSel ? provSel.value : "";
    if (activeProv && activeProv !== provider) {
      const saved = state.providerBaseUrls && state.providerBaseUrls[provider];
      return typeof saved === "string" && saved.trim() ? saved.trim() : null;
    }
    const input = byId("ai-base-url");
    const raw = input ? input.value.trim() : "";
    return raw || null;
  }

  function resetJobProgressUi() {
    stopJobTicker();
    state.lastJobSnap = null;
    resetEventsLog(null);
    state.jobElapsedBase = 0;
    state.jobElapsedAnchorMs = 0;
    state.jobEtaBase = null;
    state.isCancellingJob = false;
    state.isPausingJob = false;
    resumeOpSeq += 1;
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
    setConnectionStatus("Berjalan Offline (Lokal)", "ok");
    setResumeBusy(false);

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

    const isTimeout =
      lower.includes("timed out") ||
      lower.includes("timeout") ||
      lower.includes("waktu permintaan habis") ||
      lower.includes("waktu koneksi habis") ||
      lower.includes("waktu habis");
    if (isOllamaContext && isTimeout) {
      return "Ollama lokal tidak merespons (timeout). Pastikan aplikasi Ollama berjalan atau pilih model lebih ringan; jika belum terpasang, unduh di ollama.com/download.";
    }

    const isTransportConnect =
      lower.includes("ai transport error") ||
      lower.includes("connecterror") ||
      lower.includes("connection refused") ||
      lower.includes("koneksi ditolak") ||
      lower.includes("koneksi terputus") ||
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
    box.setAttribute("role", kind === "info" ? "status" : "alert");
    box.setAttribute("aria-live", kind === "info" ? "polite" : "assertive");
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

  function showErrorAlert(err, fallback = "", options = {}) {
    const rawMsg =
      err && typeof err === "object" && typeof err.message === "string"
        ? err.message
        : typeof err === "string"
          ? err
          : "";
    const effective = rawMsg.trim() || String(fallback || "Terjadi kesalahan yang tidak terduga.");
    showAlert(localizeErrorMessage(effective, options), "error", Object.assign({}, options, { skipLocalize: true }));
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
    let hasAccessibleName = false;
    if (typeof document.querySelector === "function") {
      const labelEl = document.querySelector(`label[for="${baseId}"]`);
      if (labelEl && labelEl.textContent) {
        trigger.setAttribute("aria-label", labelEl.textContent.trim());
        hasAccessibleName = true;
      }
    }
    if (!hasAccessibleName && typeof selectEl.getAttribute === "function") {
      const ariaLabel = selectEl.getAttribute("aria-label");
      const ariaLabelledBy = selectEl.getAttribute("aria-labelledby");
      if (ariaLabel && ariaLabel.trim()) {
        trigger.setAttribute("aria-label", ariaLabel.trim());
      } else if (ariaLabelledBy && ariaLabelledBy.trim()) {
        trigger.setAttribute("aria-labelledby", ariaLabelledBy.trim());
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
        if (typeof ev.stopPropagation === "function") ev.stopPropagation();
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
          if (typeof ev.stopImmediatePropagation === "function") {
            ev.stopImmediatePropagation();
          } else if (typeof ev.stopPropagation === "function") {
            ev.stopPropagation();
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
    const reqEpoch =
      typeof options.reqEpoch === "number" ? options.reqEpoch : state.jobEpoch;
    const reqJobId = Object.prototype.hasOwnProperty.call(options, "reqJobId")
      ? options.reqJobId
      : state.jobId;
    const opts = Object.assign({}, options);
    delete opts.reqEpoch;
    delete opts.reqJobId;
    opts.headers = apiHeaders(options.headers || {});
    let resp;
    try {
      resp = await fetch(url, opts);
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw err;
      }
      setConnectionStatus("Server terputus", "disconnected");
      const rawMsg = err && err.message ? err.message : "Failed to fetch";
      throw new Error(localizeErrorMessage(rawMsg));
    }
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      let errors = null;
      let code = null;
      try {
        const body = await resp.json();
        if (body && typeof body.detail === "string") {
          detail = body.detail;
        }
        if (body && Array.isArray(body.errors)) {
          errors = body.errors;
        }
        if (body && typeof body.code === "string") {
          code = body.code;
        } else if (body && typeof body.error_code === "string") {
          code = body.error_code;
        }
      } catch (_err) {
        // Keep status message if response is non-JSON.
      }
      const isStaleForResync =
        reqEpoch !== state.jobEpoch ||
        (reqJobId !== undefined && reqJobId !== null && state.jobId !== reqJobId);
      if (
        resp.status === 409 &&
        code !== "replace_preview_stale" &&
        !isStaleForResync &&
        typeof activeResyncHandler === "function"
      ) {
        await activeResyncHandler();
      }
      const err = new Error(detail);
      err.status = resp.status;
      if (code) {
        err.code = code;
      }
      if (errors) {
        err.errors = errors;
      }
      throw err;
    }
    const connEl = byId("status-connection");
    if (connEl && connEl.textContent === "Server terputus") {
      if (state.sseController) {
        setConnectionStatus("Memantau langsung", "ok");
      } else if (["completed", "cancelled", "failed"].includes(state.jobStatus)) {
        setConnectionStatus("Selesai", "ok");
      } else {
        setConnectionStatus("Berjalan Offline (Lokal)", "ok");
      }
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
    const prefix = mode === "hybrid" ? "Campuran Pintar" : "AI Penuh";
    const baseLabel = `${prefix} · ${provLabel}`;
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
    const eng =
      state.engineDisplayName || (state.engine === "mz" ? "RPG Maker MZ" : "RPG Maker MV");
    if (gameEl) {
      const scanTitleEl = byId("scan-game-title");
      const title =
        state.gameTitle || (scanTitleEl && scanTitleEl.textContent) || "Proyek RPG Maker";
      gameEl.textContent = title;
    }
    const engineEl = byId("active-config-engine");
    if (engineEl) {
      engineEl.textContent = eng;
      engineEl.classList.toggle("hidden", !eng);
    }
    const targetEl = byId("active-config-target");
    if (targetEl) {
      targetEl.textContent = getEffectiveSourceLang(snap) === "ja" ? "JP → ID" : "EN → ID";
    }
    const mode = (snap && snap.mode) || state.mode || "free";
    const modeEl = byId("active-config-mode");
    if (modeEl) {
      modeEl.textContent = formatActiveModeLabel(snap);
    }
    const modelEl = byId("active-config-model");
    if (modelEl) {
      const modelId = mode === "free" ? "" : String((snap && (snap.model_id || snap.model)) || "");
      modelEl.textContent = modelId;
      modelEl.classList.toggle("hidden", !modelId);
    }
  }

  let confirmModalResolve = null;
  let confirmModalReturnFocusEl = null;
  let confirmModalOpen = false;
  let glossaryDrawerIsOpen = false;

  function syncBackgroundInert() {
    if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") {
      return;
    }
    const wysModal = byId("wysiwyg-preview-modal");
    const wysOpen = Boolean(
      wysModal &&
        wysModal.classList &&
        !wysModal.classList.contains("hidden") &&
        wysModal.dataset &&
        wysModal.dataset.open === "true"
    );
    const pageInert = Boolean(confirmModalOpen || glossaryDrawerIsOpen || wysOpen);
    document.querySelectorAll("header, nav.stepper, #active-config-bar, main").forEach((el) => {
      if (el) {
        el.inert = pageInert;
      }
    });
    const drawer = byId("glossary-drawer");
    if (drawer) {
      drawer.inert = Boolean(confirmModalOpen && glossaryDrawerIsOpen);
    }
    if (wysModal) {
      wysModal.inert = Boolean(confirmModalOpen && wysOpen);
    }
    if (document.body && document.body.classList) {
      document.body.classList.toggle("modal-open", pageInert);
    }
  }

  function closeConfirmModal(result) {
    const resolver = confirmModalResolve;
    confirmModalResolve = null;
    confirmModalOpen = false;
    const backdrop = byId("app-confirm-backdrop");
    const modal = byId("app-confirm-modal");
    if (backdrop) {
      backdrop.classList.add("hidden");
    }
    if (modal) {
      modal.classList.add("hidden");
    }
    syncBackgroundInert();
    const prev = confirmModalReturnFocusEl;
    confirmModalReturnFocusEl = null;
    if (prev && prev.isConnected !== false && typeof prev.focus === "function") {
      prev.focus();
    }
    if (typeof resolver === "function") {
      resolver(Boolean(result));
    }
  }

  function openConfirmModal(options = {}) {
    const opts = typeof options === "string" ? { message: options } : options || {};
    const modal = byId("app-confirm-modal");
    const backdrop = byId("app-confirm-backdrop");
    const titleEl = byId("app-confirm-title");
    const msgEl = byId("app-confirm-message");
    const okBtn = byId("btn-app-confirm-ok");
    const cancelBtn = byId("btn-app-confirm-cancel");
    if (!modal || !backdrop || !okBtn || !cancelBtn) {
      return Promise.resolve(true);
    }
    if (confirmModalResolve) {
      closeConfirmModal(false);
    }
    confirmModalReturnFocusEl =
      typeof document !== "undefined" ? document.activeElement || null : null;
    confirmModalOpen = true;
    if (titleEl) {
      titleEl.textContent = opts.title || "Konfirmasi";
    }
    if (msgEl) {
      msgEl.textContent = opts.message || "";
    }
    okBtn.textContent = opts.confirmLabel || "Lanjutkan";
    cancelBtn.textContent = opts.cancelLabel || "Batal";
    okBtn.classList.toggle("btn-danger", Boolean(opts.danger));
    okBtn.classList.toggle("btn-primary", !opts.danger);

    backdrop.classList.remove("hidden");
    modal.classList.remove("hidden");
    syncBackgroundInert();
    if (typeof cancelBtn.focus === "function") {
      cancelBtn.focus();
    } else if (typeof modal.focus === "function") {
      modal.focus();
    }
    return new Promise((resolve) => {
      confirmModalResolve = resolve;
    });
  }

  function _applyGoToStep(stepNum) {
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
      if (
        typeof window !== "undefined" &&
        window.LokaEditor &&
        typeof window.LokaEditor.closeForNavigation === "function"
      ) {
        const rebuiltSummary = window.LokaEditor.closeForNavigation();
        if (rebuiltSummary) {
          renderJobSummary(rebuiltSummary);
        }
      }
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

  function goToStep(stepNum) {
    if (
      state.currentStep === 4 &&
      stepNum !== 4 &&
      typeof window !== "undefined" &&
      window.LokaEditor &&
      typeof window.LokaEditor.hasDirtyTextareaDraft === "function" &&
      window.LokaEditor.hasDirtyTextareaDraft() &&
      typeof window.LokaEditor.confirmDiscardDraftIfNeeded === "function"
    ) {
      Promise.resolve(window.LokaEditor.confirmDiscardDraftIfNeeded()).then((confirmed) => {
        if (confirmed) {
          _applyGoToStep(stepNum);
        }
      });
      return;
    }
    _applyGoToStep(stepNum);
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
      guide.textContent = `Panduan pasang (${label} - Hendrix Localization): cadangkan file ${externalFile} asli, lalu ekstrak file <NamaGame>_patch_id.zip ke folder utama game (sejajar .exe) untuk menimpanya tanpa mengubah folder data/.`;
    } else if (engine === "mz") {
      guide.textContent =
        "Panduan pasang (RPG Maker MZ): cadangkan folder data/ asli, lalu ekstrak file <NamaGame>_patch_id.zip ke folder utama game (sejajar .exe) dan timpa folder data/.";
    } else {
      guide.textContent =
        "Panduan pasang (RPG Maker MV): cadangkan folder www/data/ asli, lalu ekstrak file <NamaGame>_patch_id.zip ke folder utama game dan timpa folder www/data/ (atau data/ untuk proyek datar).";
    }
  }

  function readEditorTextareaDraft() {
    if (
      typeof window !== "undefined" &&
      window.LokaEditor &&
      typeof window.LokaEditor.getTextareaDraftText === "function"
    ) {
      return window.LokaEditor.getTextareaDraftText();
    }
    const ta =
      (typeof document !== "undefined" &&
        typeof document.querySelector === "function" &&
        document.querySelector("textarea.editor-textarea")) ||
      byId("editor-textarea");
    return ta && typeof ta.value === "string" ? ta.value : null;
  }

  function clearEditorArtifactsDirty() {
    if (
      typeof window !== "undefined" &&
      window.LokaEditor &&
      typeof window.LokaEditor.markArtifactsClean === "function"
    ) {
      window.LokaEditor.markArtifactsClean();
    }
  }

  function renderScanSummary(summary, options = {}) {
    const opts = options || {};
    if (!opts.preserveJob) {
      clearSseReconnectTimer();
      hideSseReconnectButton();
      if (state.sseController) {
        state.sseController.abort();
        state.sseController = null;
      }
      state.jobEpoch += 1;
      state.jobId = null;
      state.jobStatus = null;
      state.maxStep = 2;
      clearEditorArtifactsDirty();
      resetJobProgressUi();
    }
    const isDifferentScan = Boolean(state.scanId && summary.scan_id !== state.scanId);
    state.scanId = summary.scan_id;
    state.engine = summary.engine || "mv";
    const rawDetected =
      typeof summary.detected_source_lang === "string" && summary.detected_source_lang
        ? summary.detected_source_lang.toLowerCase()
        : "en";
    const detectedLang = rawDetected === "ja" ? "ja" : "en";
    state.rawDetectedSourceLang = rawDetected;
    state.detectedSourceLang = detectedLang;
    state.sourceLangCounts =
      summary.source_lang_counts && typeof summary.source_lang_counts === "object"
        ? summary.source_lang_counts
        : null;
    if (!opts.preserveJob) {
      // Preserve explicit choice made before the first scan finishes; reset on a different game.
      if (!state.sourceLangTouched || isDifferentScan) {
        state.sourceLang = "auto";
        state.sourceLangTouched = false;
        syncLangSlotButtons(detectedLang);
      } else {
        syncLangSlotButtons(getEffectiveSourceLang());
      }
      initChromeTranslatorSupport();
      if (isDifferentScan) {
        resetCustomRulesForNewScan();
      }
    }
    state.externalLocalizationFile = summary.external_localization_file || null;
    renderScanLanguageGuard();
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
    if (estimateAbort) {
      estimateAbort.abort();
      estimateAbort = null;
    }
    const seq = ++estimateSeq;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    estimateAbort = controller;
    const provider = byId("ai-provider").value;
    const model = byId("ai-model").value.trim() || null;
    const mode = state.mode === "hybrid" ? "hybrid" : "ai";
    const billing_tier = provider === "gemini" ? state.geminiBillingTier : "free";
    try {
      const fetchOpts = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scan_id: state.scanId,
          provider,
          model,
          mode,
          billing_tier,
          source_lang: state.sourceLang || "auto",
        }),
      };
      if (controller) {
        fetchOpts.signal = controller.signal;
      }
      const resp = await apiFetch("/api/estimate", fetchOpts);
      const data = await resp.json();
      if (seq !== estimateSeq) {
        return;
      }
      renderCost(data);
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== estimateSeq) {
        return;
      }
      showErrorAlert(err);
    } finally {
      if (seq === estimateSeq) {
        estimateAbort = null;
      }
    }
  }

  async function fetchCredentialStatuses(signal = null) {
    const resp = await apiFetch("/api/credentials", signal ? { signal } : undefined);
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
          setBusy(delBtn, true);
          try {
            await apiFetch(
              `/api/credentials/${encodeURIComponent(provider)}/keys/${encodeURIComponent(item.id)}`,
              { method: "DELETE" }
            );
            await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
          } catch (err) {
            showErrorAlert(err);
          } finally {
            setBusy(delBtn, false);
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
    if (testCredAbort) {
      testCredAbort.abort();
      testCredAbort = null;
    }
    const seq = ++testCredSeq;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    testCredAbort = controller;
    const payload = { provider, base_url: getAiBaseUrl(provider) };
    if (keyId) {
      payload.key_id = keyId;
    } else if (keyInputEl && keyInputEl.value.trim()) {
      payload.api_key = keyInputEl.value.trim();
    }
    setBusy(triggerBtn, true);
    setCredTestBadge("Menguji...", "muted");
    try {
      const fetchOpts = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      };
      if (controller) {
        fetchOpts.signal = controller.signal;
      }
      const resp = await apiFetch("/api/credentials/test", fetchOpts);
      const res = await resp.json();
      if (seq !== testCredSeq) {
        return;
      }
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
      if ((err && err.name === "AbortError") || seq !== testCredSeq) {
        return;
      }
      setCredTestBadge("Gagal Tes", "danger");
      showErrorAlert(err);
    } finally {
      if (seq === testCredSeq) {
        setBusy(triggerBtn, false);
        testCredAbort = null;
      }
    }
  }

  async function addPoolKeyForProvider(provider, keyInputEl, triggerBtn = null) {
    hideAlert();
    const key = keyInputEl ? keyInputEl.value.trim() : "";
    if (!key) {
      showAlert("API key tidak boleh kosong.");
      return;
    }
    setBusy(triggerBtn, true);
    try {
      const resp = await apiFetch(`/api/credentials/${encodeURIComponent(provider)}/keys`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: key, persist: state.persistMode }),
      });
      const saved = await resp.json().catch(() => null);
      if (keyInputEl) {
        keyInputEl.value = "";
      }
      await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
      if (
        saved &&
        typeof saved === "object" &&
        saved.configured &&
        !(state.credentialsCache[provider] && state.credentialsCache[provider].configured)
      ) {
        state.credentialsCache[provider] = saved;
      }
      if (saved && saved.downgraded) {
        showAlert(
          "OS Keyring tidak tersedia. Key cadangan hanya disimpan untuk sesi ini dan akan hilang saat server di-restart.",
          "warning"
        );
      } else {
        showAlert("Key cadangan ditambahkan ke pool.", "info");
      }
    } catch (err) {
      showErrorAlert(err);
    } finally {
      setBusy(triggerBtn, false);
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
    if (credentialsAbort) {
      credentialsAbort.abort();
      credentialsAbort = null;
    }
    const seq = ++credentialsSeq;
    const provider = byId("ai-provider").value;
    const isOllama = provider === "ollama";
    const credPanel = byId("credential-panel");
    if (credPanel) {
      credPanel.classList.toggle("hidden", isOllama);
    }
    const baseUrlGroup = byId("base-url-group");
    if (baseUrlGroup) {
      baseUrlGroup.classList.toggle(
        "hidden",
        provider !== "ollama" && provider !== "openai_compat"
      );
    }
    if (isOllama) {
      return;
    }
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    credentialsAbort = controller;
    try {
      const all = await fetchCredentialStatuses(controller ? controller.signal : null);
      if (seq !== credentialsSeq) {
        return;
      }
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
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== credentialsSeq) {
        return;
      }
      // Ignore transient startup checks before interaction.
    } finally {
      if (seq === credentialsSeq) {
        credentialsAbort = null;
      }
    }
  }

  async function refreshResumeCredentials() {
    if (resumeCredsAbort) {
      resumeCredsAbort.abort();
      resumeCredsAbort = null;
    }
    const seq = ++resumeCredsSeq;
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
    const isPausedAuthOrQuota = Boolean(
      state.lastJobSnap &&
        state.lastJobSnap.status === "paused" &&
        ["auth_error", "payment_required", "quota_rpd"].includes(
          state.lastJobSnap.pause_reason || ""
        )
    );
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    resumeCredsAbort = controller;
    try {
      const all = await fetchCredentialStatuses(controller ? controller.signal : null);
      if (seq !== resumeCredsSeq) {
        return;
      }
      const st = all[provider];
      credGroup.classList.toggle("hidden", !isPausedAuthOrQuota && Boolean(st && st.configured));
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== resumeCredsSeq) {
        return;
      }
      const cached = state.credentialsCache[provider];
      credGroup.classList.toggle(
        "hidden",
        !isPausedAuthOrQuota && Boolean(cached && cached.configured)
      );
    } finally {
      if (seq === resumeCredsSeq) {
        resumeCredsAbort = null;
      }
    }
  }

  async function saveCredentialForProvider(provider, keyInputEl, triggerBtn = null) {
    hideAlert();
    const key = keyInputEl ? keyInputEl.value.trim() : "";
    if (!key) {
      showAlert("API key tidak boleh kosong.");
      return;
    }
    setBusy(triggerBtn, true);
    try {
      const resp = await apiFetch("/api/credentials", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider, api_key: key, persist: state.persistMode }),
      });
      const saved = await resp.json().catch(() => null);
      if (keyInputEl) {
        keyInputEl.value = "";
      }
      await Promise.all([refreshCredentials(), refreshResumeCredentials()]);
      if (
        saved &&
        typeof saved === "object" &&
        saved.configured &&
        !(state.credentialsCache[provider] && state.credentialsCache[provider].configured)
      ) {
        state.credentialsCache[provider] = saved;
      }
      if (saved && saved.downgraded) {
        showAlert(
          "OS Keyring tidak tersedia. API key hanya disimpan untuk sesi ini dan akan hilang saat server di-restart.",
          "warning"
        );
      } else {
        showAlert("API key tersimpan aman.", "info");
      }
    } catch (err) {
      showErrorAlert(err);
    } finally {
      setBusy(triggerBtn, false);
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

    document.querySelectorAll("[data-ai-scope]").forEach((btn) => {
      if (typeof btn.setAttribute === "function") {
        const scope = btn.dataset && btn.dataset.aiScope;
        btn.setAttribute("aria-pressed", !isFree && scope === normalized ? "true" : "false");
      }
    });

    const panelModeFree = byId("panel-mode-free");
    if (panelModeFree) {
      panelModeFree.classList.toggle("hidden", !isFree);
    }
    const panelModeAi = byId("panel-mode-ai");
    if (panelModeAi) {
      panelModeAi.classList.toggle("hidden", isFree);
    }

    const hybridFreeGroup = byId("hybrid-free-engine-group");
    if (hybridFreeGroup) {
      hybridFreeGroup.classList.toggle("hidden", !isHybrid);
    }
    const hybridRegGroup = byId("hybrid-register-group");
    if (hybridRegGroup) {
      hybridRegGroup.classList.toggle("hidden", !isHybrid);
    }
    const aiBtnLabel = byId("btn-start-ai-label");
    if (aiBtnLabel && !state.isStartingJob) {
      aiBtnLabel.textContent = getAiStartIdleLabel(normalized);
    }
    syncPresetCardsFromState();
  }

  function syncPresetCardsFromState() {
    const cards = document.querySelectorAll(".preset-card[data-preset]");
    if (!cards || !cards.length) {
      return;
    }
    let activeKey = "";
    if (state.mode === "free") {
      activeKey = "free";
    } else {
      const provEl = byId("ai-provider");
      const prov = provEl ? provEl.value : "";
      if (prov === "ollama") {
        activeKey = "local";
      } else if (state.mode === "hybrid") {
        activeKey = "value";
      } else if (state.mode === "ai") {
        activeKey = "quality";
      }
    }
    state.activePreset = activeKey;
    cards.forEach((card) => {
      if (typeof card.setAttribute === "function") {
        card.setAttribute(
          "aria-pressed",
          Boolean(activeKey) && card.dataset.preset === activeKey ? "true" : "false"
        );
      }
    });
  }

  function syncDeepSeekPresetBadge() {
    const presetBadge = byId("deepseek-preset-status");
    if (!presetBadge) {
      return;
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

  // Mirrors core/script_detect.py ratios without double-counting zh_simplified inside ja_kanji_only.
  function evaluateSourceLangMismatch(selectedLang, rawDetected, counts) {
    const c = counts && typeof counts === "object" ? counts : {};
    const jaKana = Number(c.ja_kana || 0);
    const jaKanjiOnly = Number(c.ja_kanji_only || 0);
    const jaTotal = jaKana + jaKanjiOnly;
    const ko = Number(c.ko_hangul || 0);
    const en = Number(c.en_latin || 0);
    const zh = Number(c.zh_simplified || 0);
    const total = jaTotal + ko + en;
    const detected = typeof rawDetected === "string" ? rawDetected.toLowerCase() : "";
    const selected =
      selectedLang === "ja" || selectedLang === "en"
        ? selectedLang
        : detected === "ja"
          ? "ja"
          : "en";
    const jaRatio = total > 0 ? jaTotal / total : 0;
    const kanaRatio = total > 0 ? jaKana / total : 0;
    const enRatio = total > 0 ? en / total : 0;
    const koRatio = total > 0 ? ko / total : 0;
    const zhRatio = total > 0 ? zh / total : 0;
    const base = {
      level: "ok",
      suggestedLang: null,
      script: null,
      total,
      jaTotal,
      jaKana,
      jaKanjiOnly,
      ko,
      en,
      zh,
      jaRatio,
      kanaRatio,
      enRatio,
      koRatio,
      zhRatio,
    };
    if (total < 10) {
      return base;
    }
    if (detected === "zh" || detected === "ko" || koRatio >= 0.3 || (jaKana === 0 && zhRatio >= 0.2)) {
      return Object.assign(base, {
        level: "unsupported_script",
        script: detected === "ko" || koRatio >= 0.3 ? "ko" : "zh",
      });
    }
    if (selected === "ja" && detected === "en" && jaRatio < 0.05 && enRatio >= 0.85) {
      return Object.assign(base, { level: "strong_mismatch", suggestedLang: "en" });
    }
    if (
      selected === "en" &&
      detected === "ja" &&
      (kanaRatio >= 0.3 || jaRatio >= 0.6) &&
      enRatio < 0.15
    ) {
      return Object.assign(base, { level: "strong_mismatch", suggestedLang: "ja" });
    }
    if (jaRatio >= 0.05 && enRatio >= 0.15) {
      return Object.assign(base, { level: "mixed" });
    }
    return base;
  }

  function renderScanLanguageGuard() {
    const badge = byId("scan-detected-lang-badge");
    const banner = byId("scan-lang-mismatch-banner");
    const bannerText = byId("scan-lang-mismatch-text");
    const switchBtn = byId("btn-switch-detected-lang");
    const extHint = byId("step2-lang-hint");
    if (extHint) {
      if (state.externalLocalizationFile) {
        extHint.textContent = `File lokalisasi eksternal aktif: ${state.externalLocalizationFile}`;
        extHint.classList.remove("hidden");
      } else {
        extHint.textContent = "";
        extHint.classList.add("hidden");
      }
    }
    if (!state.scanId) {
      if (badge) badge.classList.add("hidden");
      if (banner) banner.classList.add("hidden");
      if (switchBtn) switchBtn.classList.add("hidden");
      return;
    }

    const selected = getEffectiveSourceLang();
    const res = evaluateSourceLangMismatch(
      selected,
      state.rawDetectedSourceLang,
      state.sourceLangCounts
    );
    const detRaw = String(state.rawDetectedSourceLang || "en").toLowerCase();
    const enPct = Math.round(res.enRatio * 100);
    const jaPct = Math.round(res.jaRatio * 100);

    if (badge) {
      badge.classList.remove("hidden", "status-tag-muted", "status-tag-warn", "status-tag-danger");
      if (res.total > 0) {
        badge.setAttribute(
          "title",
          `Rincian unit: ${formatNumber(res.en)} EN · ${formatNumber(res.jaTotal)} JP (${formatNumber(res.jaKana)} kana, ${formatNumber(res.jaKanjiOnly)} kanji) · ${formatNumber(res.ko)} KO · ${formatNumber(res.zh)} ZH`
        );
      } else {
        badge.setAttribute("title", "Bahasa terdeteksi dari teks game.");
      }

      if (res.level === "unsupported_script") {
        badge.textContent =
          res.script === "ko" ? "Terdeteksi: KO (Belum didukung)" : "Terdeteksi: ZH (Belum didukung)";
        badge.classList.add("status-tag-danger");
      } else if (res.level === "mixed") {
        badge.textContent = `Campuran: EN ${enPct}% · JP ${jaPct}%`;
        badge.classList.add("status-tag-warn");
      } else if (res.total > 0) {
        const isJaDet = detRaw === "ja";
        badge.textContent = `Terdeteksi: ${isJaDet ? "JP" : "EN"} (${isJaDet ? jaPct : enPct}%)`;
        if (res.level === "strong_mismatch") {
          badge.classList.add("status-tag-warn");
        }
      } else {
        const label =
          detRaw === "ja" ? "JP" : detRaw === "zh" ? "ZH" : detRaw === "ko" ? "KO" : "EN";
        badge.textContent = `Terdeteksi: ${label}`;
        badge.classList.add("status-tag-muted");
      }
    }

    if (!banner || !bannerText) {
      return;
    }
    banner.classList.remove("hidden", "is-info", "is-danger");
    if (switchBtn) {
      switchBtn.classList.add("hidden");
    }

    if (res.level === "strong_mismatch" && res.suggestedLang) {
      const selLabel = selected === "ja" ? "JP" : "EN";
      const sugLabel = res.suggestedLang === "ja" ? "JP" : "EN";
      const sugPct = res.suggestedLang === "ja" ? jaPct : enPct;
      bannerText.textContent = `Bahasa game terdeteksi dominan ${sugLabel} (${sugPct}%), tetapi pilihan saat ini ${selLabel} → ID. Hasil bisa gagal atau tidak diterjemahkan jika bahasa sumber salah.`;
      if (switchBtn) {
        switchBtn.textContent = `Pindah ke ${sugLabel} → ID`;
        switchBtn.dataset.targetLang = res.suggestedLang;
        switchBtn.classList.remove("hidden");
      }
    } else if (res.level === "unsupported_script") {
      const scriptName = res.script === "ko" ? "Korea (Hangul)" : "Mandarin Sederhana";
      bannerText.textContent = `Aksara game terdeteksi dominan ${scriptName}, yang belum didukung penuh (saat ini EN/JP → ID).`;
      banner.classList.add("is-danger");
    } else if (res.level === "mixed") {
      bannerText.textContent = `Game campuran terdeteksi (EN ${enPct}% · JP ${jaPct}%). Pilih bahasa sumber utama yang ingin diprioritaskan.`;
      banner.classList.add("is-info");
    } else {
      banner.classList.add("hidden");
      bannerText.textContent = "";
    }
  }

  function getEffectiveSourceLang(snap = null) {
    const preferSnap = Boolean(
      snap || (state.lastJobSnap && (state.currentStep === 3 || state.currentStep === 4))
    );
    const activeSnap = snap || (preferSnap ? state.lastJobSnap : null);
    if (activeSnap) {
      if (activeSnap.resolved_source_lang === "ja" || activeSnap.resolved_source_lang === "en") {
        return activeSnap.resolved_source_lang;
      }
      if (activeSnap.source_lang === "ja" || activeSnap.source_lang === "en") {
        return activeSnap.source_lang;
      }
    }
    if (state.sourceLang === "ja" || state.sourceLang === "en") {
      return state.sourceLang;
    }
    if (state.lastJobSnap) {
      if (
        state.lastJobSnap.resolved_source_lang === "ja" ||
        state.lastJobSnap.resolved_source_lang === "en"
      ) {
        return state.lastJobSnap.resolved_source_lang;
      }
      if (state.lastJobSnap.source_lang === "ja" || state.lastJobSnap.source_lang === "en") {
        return state.lastJobSnap.source_lang;
      }
    }
    return state.detectedSourceLang === "ja" ? "ja" : "en";
  }

  function syncPreviewSourceLabels(snap = null) {
    const isJa = getEffectiveSourceLang(snap) === "ja";
    const headingEl = byId("preview-compare-heading");
    if (headingEl) {
      headingEl.textContent = isJa
        ? "Contoh Sebelum vs Sesudah (JP vs ID)"
        : "Contoh Sebelum vs Sesudah (EN vs ID)";
    }
    const headerEl = byId("preview-src-header");
    if (headerEl) {
      headerEl.textContent = isJa ? "Asli (JP)" : "Asli (EN)";
    }
  }

  function syncLangSlotButtons(lang) {
    const activeSlot = lang === "ja" ? "jp-id" : "en-id";
    const activeLang = lang === "ja" ? "ja" : "en";
    document.querySelectorAll("[data-lang-slot]").forEach((btn) => {
      if (btn.getAttribute("aria-disabled") === "true") {
        return;
      }
      btn.setAttribute("aria-pressed", btn.dataset.langSlot === activeSlot ? "true" : "false");
    });
    document.querySelectorAll("[data-step2-lang]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.dataset.step2Lang === activeLang ? "true" : "false");
    });
    syncPreviewSourceLabels();
  }

  function setSourceLang(lang) {
    const normalized = lang === "ja" || lang === "en" ? lang : "auto";
    state.sourceLang = normalized;
    state.sourceLangTouched = normalized === "en" || normalized === "ja";
    persistSessionState();
    syncLangSlotButtons(getEffectiveSourceLang());
    renderScanLanguageGuard();
    updateActiveConfigBar(state.currentStep, state.lastJobSnap);
    initChromeTranslatorSupport();
    if (state.scanId && (state.mode === "ai" || state.mode === "hybrid")) {
      refreshEstimate();
    }
  }

  async function initChromeTranslatorSupport() {
    const seq = ++chromeSupportSeq;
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
    const srcLang = getEffectiveSourceLang();
    const srcLabel = srcLang === "ja" ? "JP" : "EN";
    if (typeof self.Translator.availability === "function") {
      try {
        const avail = await self.Translator.availability({
          sourceLanguage: srcLang,
          targetLanguage: "id",
        });
        if (seq !== chromeSupportSeq) {
          return;
        }
        state.chromeAvailability = avail || "available";
        if (avail === "unavailable") {
          chromePills.forEach((btn) => {
            btn.setAttribute("aria-disabled", "true");
            btn.disabled = true;
          });
          setChromeNotice(`Pasangan bahasa ${srcLabel} ke ID belum tersedia pada perangkat ini.`);
          setFreeEngine("google_free");
        } else if (avail === "downloadable") {
          setChromeNotice(
            `Paket bahasa ${srcLabel} ke ID akan diunduh otomatis saat tombol Mulai diklik.`
          );
        } else {
          setChromeNotice("");
        }
      } catch (_err) {
        if (seq !== chromeSupportSeq) {
          return;
        }
        state.chromeAvailability = "unknown";
      }
    }
  }

  function destroyChromeTranslator(options = {}) {
    const clearCache = options && options.clearCache !== undefined ? Boolean(options.clearCache) : true;
    if (state.chromeBridgeController) {
      state.chromeBridgeController.abort();
      state.chromeBridgeController = null;
    }
    state.chromeBridgeJobId = null;
    if (clearCache) {
      Object.keys(state.chromeTranslatorCache || {}).forEach((pairKey) => {
        const inst = state.chromeTranslatorCache[pairKey];
        try {
          if (inst && typeof inst.destroy === "function") {
            inst.destroy();
          }
        } catch (_err) {
          // Ignore cleanup errors on already-closed translator instances.
        }
      });
      state.chromeTranslatorCache = {};
      state.chromeTranslator = null;
    } else if (state.chromeTranslator) {
      const cachedSet = new Set(Object.values(state.chromeTranslatorCache || {}));
      if (!cachedSet.has(state.chromeTranslator)) {
        try {
          if (typeof state.chromeTranslator.destroy === "function") {
            state.chromeTranslator.destroy();
          }
        } catch (_err) {
          // Ignore cleanup errors on already-closed translator instances.
        }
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
    const srcLang = getEffectiveSourceLang();
    const pairKey = `${srcLang}->id`;
    destroyChromeTranslator({ clearCache: false });
    if (state.chromeTranslatorCache && state.chromeTranslatorCache[pairKey]) {
      state.chromeTranslator = state.chromeTranslatorCache[pairKey];
      setChromeDownloadStatus("");
      return state.chromeTranslator;
    }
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
    let translator;
    try {
      translator = await self.Translator.create({
        sourceLanguage: srcLang,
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
    } catch (err) {
      setChromeDownloadStatus("");
      if (err && (err.name === "NotAllowedError" || err.name === "NotSupportedError")) {
        const srcLabel = srcLang === "ja" ? "JP" : "EN";
        setChromeNotice(`Chrome Translator ${srcLabel} ke ID tidak tersedia; gunakan Google Translate.`);
        setFreeEngine("google_free");
      }
      throw err;
    }
    state.chromeTranslatorCache[pairKey] = translator;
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
        showAlert((err && err.message) || String(err || ""), "error");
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
      const isAuthQuotaPause = ["auth_error", "payment_required", "quota_rpd"].includes(
        snap.pause_reason || ""
      );
      disclosure.open = Boolean(snap.error || isAuthQuotaPause);
    }
    const retryWrap = byId("retry-quarantined-wrap");
    const retryChk = byId("chk-retry-quarantined");
    if (retryChk) {
      retryChk.checked = false;
    }
    if (retryWrap) {
      retryWrap.classList.toggle("hidden", Number(snap.quarantined_units || 0) <= 0);
    }
    refreshResumeCredentials();
  }

  function setResumeBusy(busy) {
    state.isResumingJob = busy;
    [
      "btn-resume-same",
      "btn-resume-free",
      "btn-resume-switch",
      "btn-job-resume",
      "btn-retry-quarantined",
    ].forEach((id) => {
      const btn = byId(id);
      if (btn) {
        btn.disabled = busy;
      }
    });
  }

  function applyJobSnapshot(snap, options = {}) {
    if (!snap || (state.jobId && snap.job_id && snap.job_id !== state.jobId)) {
      return false;
    }
    const allowReopen = Boolean(options && options.allowReopen);
    const existingSnap = state.lastJobSnap;
    if (!allowReopen && existingSnap && existingSnap.job_id && existingSnap.job_id === snap.job_id) {
      const prevTerminal = isTerminalJobStatus(existingSnap.status);
      const nextTerminal = isTerminalJobStatus(snap.status);
      if (prevTerminal && !nextTerminal) {
        return false;
      }
      if (!nextTerminal) {
        const prevSeq =
          typeof existingSnap.event_seq === "number" ? existingSnap.event_seq : -1;
        const nextSeq = typeof snap.event_seq === "number" ? snap.event_seq : -1;
        if (prevSeq >= 0 && nextSeq >= 0) {
          if (nextSeq < prevSeq) {
            return false;
          }
          if (
            nextSeq === prevSeq &&
            (snap.completed_units || 0) < (existingSnap.completed_units || 0)
          ) {
            return false;
          }
        }
      }
    }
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
      clearSseReconnectTimer();
      hideSseReconnectButton();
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
      backSettingsBtn.classList.toggle(
        "hidden",
        snap.status !== "failed" && snap.status !== "cancelled"
      );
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
    return true;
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
    qa_forbidden_word: "Mengandung kata yang dilarang",
    qa_forbidden_format: "Format penulisan tidak sesuai aturan",
    qa_glued_escape_clitic: "Klitik menempel pada kode teks game",
    qa_cjk_punct_residual: "Tanda baca CJK/Jepang masih tersisa",
    qa_csv_formula_prefix: "Awalan formula spreadsheet di sel CSV",
    qa_end_punctuation_mismatch: "Tanda baca akhir kalimat berbeda",
    qa_emoji_parity: "Jumlah simbol/emoji tidak cocok",
    qa_choice_condition_leak: "Kode syarat pilihan ikut tampil",
    qa_glued_entity: "Kata atau nama tokoh menempel tanpa spasi",
    qa_lowercase_pronoun_boundary: "Huruf kapital kata ganti/awal tidak tepat",
    qa_adjacent_duplicate_word: "Kata berulang bersebelahan",
    qa_tag_leak: "Kode game bocor ke teks",
    qa_script_leak: "Aksara asing tersisa",
    qa_polarity_inversion: "Makna menang/kalah terbalik",
    qa_pronoun_mix: "Kata sapaan/ganti orang tidak konsisten",
    qa_midword_truncation: "Ada kata yang terpotong di tengah",
    qa_cek_kata_warning: "Kata tidak baku terdeteksi",
    qa_narrator_slang_warning: "Narasi terlalu santai / bahasa gaul",
    qa_voice_archetype_drift_warning: "Gaya bicara tokoh bergeser dari profil",
    qa_hapax_typo_warning: "Kemungkinan salah ketik pada kata langka",
  };

  const EXTRA_FLAG_LABELS = {
    qa_warning: "Catatan kualitas",
    internal_tag_leak: "Tag internal game bocor ke teks",
    unexpected_angle_tag: "Muncul tag kurung sudut tidak dikenal",
    layer1_token_mismatch: "Kode kendali game tidak cocok",
    choice_condition_mismatch: "Syarat kode pilihan berubah",
    layer2_style_mismatch: "Kode gaya teks (warna/ikon) tidak cocok",
    midword_closing_tag: "Tag penutup memotong kata di tengah",
    dangling_color_tag: "Tag warna tidak ditutup dengan benar",
    caret_count_mismatch: "Jumlah penanda jeda akhir (^) tidak cocok",
    caret_not_at_end: "Penanda jeda akhir (^) tidak berada di ujung kalimat",
    raw_newline_forbidden: "Ada baris baru mentah yang tidak diizinkan",
    wait_pair_count_mismatch: "Jumlah penanda jeda waktu tidak cocok",
    wait_pair_unbalanced: "Pasangan penanda jeda waktu tidak seimbang",
    pause_shifted_to_start: "Penanda jeda berpindah ke awal kalimat",
    pause_mid_word: "Penanda jeda memotong kata di tengah",
    empty_translation_body: "Isi terjemahan kosong",
    continuation_indent_mismatch: "Indentasi baris lanjutan tidak cocok",
    malformed_continuation_line: "Format baris lanjutan rusak",
    malformed_402_parameters: "Parameter pilihan dialog (402) rusak",
    choice_402_label_desync: "Label cabang pilihan (402) tidak sinkron",
    command_skeleton_mismatch: "Struktur perintah event tidak cocok",
    fallback_per_segment: "Terjemahan cadangan per potongan kalimat",
    fallback_free_plain: "Terjemahan cadangan mode gratis sederhana",
    short_phrase_dict: "Diterjemahkan dari kamus frasa singkat",
    nonverbal_onomatopoeia: "Seruan atau bunyi non-verbal",
    expressive_vocalization: "Ekspresi vokal singkat",
  };

  const QA_FLAG_SEVERITY = {
    qa_empty_translation: "high",
    qa_tag_leak: "high",
    qa_choice_condition_leak: "high",
    qa_lost_number: "high",
    qa_midword_truncation: "high",
    qa_glued_escape_clitic: "high",
    qa_script_leak: "high",
    qa_polarity_inversion: "high",
    qa_untranslated_exact: "high",
    qa_still_english: "high",
    qa_forbidden_format: "medium",
    qa_cjk_punct_residual: "medium",
    qa_csv_formula_prefix: "medium",
    qa_high_english_overlap: "medium",
    qa_glossary_mismatch: "medium",
    qa_pronoun_mix: "medium",
    qa_forbidden_word: "medium",
    qa_repetition: "medium",
    qa_glued_entity: "medium",
    qa_length_ratio: "medium",
    qa_punctuation_drift: "medium",
    qa_end_punctuation_mismatch: "medium",
    qa_hapax_consonant_anomaly: "medium",
    qa_lowercase_pronoun_boundary: "low",
    qa_adjacent_duplicate_word: "low",
    qa_emoji_parity: "low",
    qa_adj_sekali_warning: "low",
    qa_stiff_dialogue_formal_words_warning: "low",
    qa_cek_kata_warning: "low",
    qa_narrator_slang_warning: "low",
    qa_voice_archetype_drift_warning: "low",
    qa_hapax_typo_warning: "low",
    qa_warning: "low",
    internal_tag_leak: "high",
    unexpected_angle_tag: "high",
    layer1_token_mismatch: "high",
    choice_condition_mismatch: "high",
    layer2_style_mismatch: "high",
    midword_closing_tag: "high",
    dangling_color_tag: "high",
    caret_count_mismatch: "high",
    caret_not_at_end: "high",
    raw_newline_forbidden: "high",
    wait_pair_count_mismatch: "high",
    wait_pair_unbalanced: "high",
    pause_shifted_to_start: "high",
    pause_mid_word: "high",
    empty_translation_body: "high",
    continuation_indent_mismatch: "high",
    malformed_continuation_line: "high",
    malformed_402_parameters: "high",
    choice_402_label_desync: "high",
    command_skeleton_mismatch: "high",
    fallback_per_segment: "medium",
    fallback_free_plain: "medium",
    short_phrase_dict: "low",
    nonverbal_onomatopoeia: "low",
    expressive_vocalization: "low",
  };

  const SEVERITY_RANK = { high: 3, medium: 2, low: 1 };

  function getEffectiveQaLabels() {
    const meta = state.qaMetadata;
    if (meta && meta.labels && typeof meta.labels === "object") {
      return Object.assign({}, QA_FLAG_LABELS, meta.labels);
    }
    return QA_FLAG_LABELS;
  }

  function getEffectiveExtraLabels() {
    const meta = state.qaMetadata;
    if (meta && meta.extra_labels && typeof meta.extra_labels === "object") {
      return Object.assign({}, EXTRA_FLAG_LABELS, meta.extra_labels);
    }
    return EXTRA_FLAG_LABELS;
  }

  function getEffectiveQaSeverities() {
    const meta = state.qaMetadata;
    if (meta && (meta.qa_flags || meta.non_core_flags)) {
      return Object.assign(
        {},
        QA_FLAG_SEVERITY,
        meta.non_core_flags && typeof meta.non_core_flags === "object" ? meta.non_core_flags : {},
        meta.qa_flags && typeof meta.qa_flags === "object" ? meta.qa_flags : {}
      );
    }
    return QA_FLAG_SEVERITY;
  }

  function getQaFlagSeverity(rawFlag) {
    const key = String(rawFlag || "").trim();
    const map = getEffectiveQaSeverities();
    if (key && Object.prototype.hasOwnProperty.call(map, key)) {
      return map[key];
    }
    return "high";
  }

  function classifyQaFlagsSeverity(flags) {
    if (!Array.isArray(flags) || flags.length === 0) {
      return "high";
    }
    let best = "low";
    for (let i = 0; i < flags.length; i += 1) {
      const sev = getQaFlagSeverity(flags[i]);
      if ((SEVERITY_RANK[sev] || 3) > (SEVERITY_RANK[best] || 0)) {
        best = sev;
      }
      if (best === "high") {
        return "high";
      }
    }
    return best;
  }

  const QA_STRUCTURAL_FLAGS = new Set([
    "qa_tag_leak",
    "qa_choice_condition_leak",
    "qa_lost_number",
    "qa_empty_translation",
    "qa_midword_truncation",
    "qa_glued_escape_clitic",
  ]);

  function humanizeQaFlag(rawFlag, isQuarantine = false) {
    const raw = String(rawFlag || "").trim();
    if (!raw) {
      return isQuarantine ? "Baris dikarantina: kode game dilindungi" : "Catatan kualitas";
    }
    if (Object.prototype.hasOwnProperty.call(QA_FLAG_LABELS, raw)) {
      return QA_FLAG_LABELS[raw];
    }
    if (Object.prototype.hasOwnProperty.call(EXTRA_FLAG_LABELS, raw)) {
      return EXTRA_FLAG_LABELS[raw];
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
      return "Baris dikarantina: format atau kode game dilindungi";
    }
    if (lower.includes("placeholder") || lower.includes("escape")) {
      return "Kode atau penanda teks berubah/terlewat";
    }
    return "Catatan kualitas";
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
        lower.includes("tag_leak")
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
      const expanded = [];
      flagsList.forEach((entry) => {
        const str = String(entry || "").trim();
        if (!str) {
          return;
        }
        if (isQuarantine) {
          str.split(/[;,]/).forEach((part) => {
            const clean = part.trim();
            if (clean) {
              expanded.push(clean);
            }
          });
        } else {
          expanded.push(str);
        }
      });
      const cleanFlags = Array.from(new Set(expanded));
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
    const breakdownEl = byId("cov-qa-breakdown");
    if (breakdownEl) {
      const flaggedTotal = Number(cov.qa_flagged_count || 0);
      const hasExplicit =
        typeof cov.qa_high_count === "number" &&
        typeof cov.qa_medium_count === "number" &&
        typeof cov.qa_low_count === "number" &&
        (cov.qa_high_count > 0 ||
          cov.qa_medium_count > 0 ||
          cov.qa_low_count > 0 ||
          flaggedTotal === 0);
      let highCount = null;
      let mediumCount = null;
      let lowCount = null;
      if (hasExplicit) {
        highCount = cov.qa_high_count;
        mediumCount = cov.qa_medium_count;
        lowCount = cov.qa_low_count;
      } else if (Array.isArray(data.qa_flagged_items) && data.qa_flagged_items.length > 0) {
        highCount = 0;
        mediumCount = 0;
        lowCount = 0;
        data.qa_flagged_items.forEach((item) => {
          const flags = Array.isArray(item.flags) ? item.flags : [];
          let sev = item.severity;
          if (sev !== "high" && sev !== "medium" && sev !== "low") {
            sev = classifyQaFlagsSeverity(flags);
          }
          if (sev === "low") {
            lowCount += 1;
          } else if (sev === "medium") {
            mediumCount += 1;
          } else {
            highCount += 1;
          }
        });
      }
      if (highCount !== null && mediumCount !== null && lowCount !== null) {
        breakdownEl.textContent = `Tinggi: ${highCount} · Sedang: ${mediumCount} · Rendah: ${lowCount}`;
        breakdownEl.classList.remove("hidden");
      } else {
        breakdownEl.textContent = "";
        breakdownEl.classList.add("hidden");
      }
    }
    byId("cov-quarantined").textContent = String(cov.quarantined_count);
    const retryStep4Btn = byId("btn-retry-quarantined");
    if (retryStep4Btn) {
      retryStep4Btn.classList.toggle("hidden", Number(cov.quarantined_count || 0) <= 0);
    }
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

        // 3. Catatan column (severity badges with raw flag tooltip)
        const tdReason = document.createElement("td");
        const labelSeverity = new Map();
        group.flags.forEach((fl) => {
          const label = humanizeQaFlag(fl, group.isQuarantine);
          const sev = group.isQuarantine ? "high" : getQaFlagSeverity(fl);
          const prev = labelSeverity.get(label);
          if (!prev || (SEVERITY_RANK[sev] || 3) > (SEVERITY_RANK[prev] || 0)) {
            labelSeverity.set(label, sev);
          }
        });
        if (labelSeverity.size === 0) {
          tdReason.textContent = "-";
        } else {
          const flagList = document.createElement("div");
          flagList.className = "qa-flag-list";
          labelSeverity.forEach((sev, label) => {
            const badge = document.createElement("span");
            badge.className = `qa-flag-badge is-${sev}`;
            badge.textContent = label;
            flagList.appendChild(badge);
          });
          tdReason.appendChild(flagList);
        }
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
    syncPreviewSourceLabels();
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

  let summaryLoadController = null;
  let summaryLoadSeq = 0;

  async function loadJobSummary(jobId) {
    if (summaryLoadController && typeof summaryLoadController.abort === "function") {
      summaryLoadController.abort();
    }
    const seq = ++summaryLoadSeq;
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    summaryLoadController = ctrl;
    try {
      const opts = ctrl ? { signal: ctrl.signal } : undefined;
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/summary`, opts);
      const data = await resp.json();
      if (seq !== summaryLoadSeq || (state.jobId && state.jobId !== jobId)) {
        return;
      }
      renderJobSummary(data);
      goToStep(4);
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== summaryLoadSeq) {
        return;
      }
      showErrorAlert(err);
    } finally {
      if (summaryLoadController === ctrl) {
        summaryLoadController = null;
      }
    }
  }

  function clearSseFallbackPollTimer() {
    if (state.sseFallbackPollTimer !== null) {
      clearTimeout(state.sseFallbackPollTimer);
      state.sseFallbackPollTimer = null;
    }
  }

  function clearSseReconnectTimer() {
    clearSseFallbackPollTimer();
    if (state.sseReconnectTimer !== null) {
      clearTimeout(state.sseReconnectTimer);
      state.sseReconnectTimer = null;
    }
  }

  function startSseFallbackPolling(jobId) {
    clearSseFallbackPollTimer();
    const tick = async () => {
      state.sseFallbackPollTimer = null;
      if (state.jobId !== jobId || state.sseController) {
        return;
      }
      const reqEpoch = state.jobEpoch;
      try {
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
        const snap = await resp.json();
        if (
          reqEpoch !== state.jobEpoch ||
          state.jobId !== jobId ||
          state.sseController ||
          isTerminalJobStatus(state.jobStatus)
        ) {
          return;
        }
        if (applyJobSnapshot(snap) === false) {
          return;
        }
        if (isTerminalJobStatus(snap.status)) {
          clearSseFallbackPollTimer();
          return;
        }
      } catch (_err) {
        if (state.jobId !== jobId) {
          return;
        }
      }
      if (state.jobId === jobId && !state.sseController) {
        state.sseFallbackPollTimer = setTimeout(tick, 3000);
      }
    };
    state.sseFallbackPollTimer = setTimeout(tick, 3000);
  }

  function hideSseReconnectButton() {
    const btn = byId("btn-sse-reconnect");
    if (btn) {
      btn.classList.add("hidden");
    }
  }

  async function connectJobStream(jobId, options = {}) {
    clearSseReconnectTimer();
    if (state.sseController) {
      state.sseController.abort();
    }
    if (!(options && options.isRetry)) {
      state.sseRetries = 0;
    }
    hideSseReconnectButton();
    const ctrl = new AbortController();
    state.sseController = ctrl;
    setConnectionStatus("Memantau langsung", "ok");

    const showReconnectButton = () => {
      const connEl = byId("status-connection");
      let btn = byId("btn-sse-reconnect");
      if (!btn && connEl && connEl.parentNode) {
        btn = document.createElement("button");
        btn.id = "btn-sse-reconnect";
        btn.type = "button";
        btn.className = "btn btn-soft btn-compact";
        btn.textContent = "Sambung Ulang";
        btn.addEventListener("click", () => {
          const targetId = btn.dataset.jobId || state.jobId;
          state.sseRetries = 0;
          hideSseReconnectButton();
          if (targetId) {
            connectJobStream(targetId);
          }
        });
        connEl.parentNode.insertBefore(btn, connEl.nextSibling);
      }
      if (btn) {
        btn.dataset.jobId = jobId || state.jobId || "";
        btn.classList.remove("hidden");
      }
    };

    const IDLE_WATCHDOG_MS = 45000;
    const MAX_RETRIES = 6;
    let idleTimer = null;
    let idleTimedOut = false;
    let badFrameCount = 0;

    const clearIdleWatchdog = () => {
      if (idleTimer !== null) {
        clearTimeout(idleTimer);
        idleTimer = null;
      }
    };

    const scheduleReconnect = () => {
      clearIdleWatchdog();
      clearSseReconnectTimer();
      if (state.sseController === ctrl) {
        state.sseController = null;
      }
      const isTerminalNow = ["completed", "cancelled", "failed"].includes(state.jobStatus);
      if (isTerminalNow || state.jobId !== jobId) {
        hideSseReconnectButton();
        return;
      }
      if (state.sseRetries >= MAX_RETRIES) {
        setConnectionStatus("Terputus", "disconnected");
        showReconnectButton();
        return;
      }
      const attempt = state.sseRetries;
      state.sseRetries += 1;
      const delay = Math.min(15000, 1000 * Math.pow(2, attempt)) + Math.floor(Math.random() * 500);
      setConnectionStatus("Menyambung ulang...", "reconnecting");
      state.sseReconnectTimer = setTimeout(() => {
        state.sseReconnectTimer = null;
        const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
        if (
          (!ctrl.signal.aborted || idleTimedOut) &&
          state.jobId === jobId &&
          !isTerminal &&
          !state.sseController
        ) {
          connectJobStream(jobId, { isRetry: true });
        }
      }, delay);
    };

    const resetIdleWatchdog = () => {
      clearIdleWatchdog();
      idleTimer = setTimeout(() => {
        idleTimer = null;
        const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
        if (
          state.sseController === ctrl &&
          !ctrl.signal.aborted &&
          state.jobId === jobId &&
          !isTerminal
        ) {
          idleTimedOut = true;
          ctrl.abort();
          scheduleReconnect();
        }
      }, IDLE_WATCHDOG_MS);
    };

    try {
      const afterSeq =
        options &&
        options.isRetry &&
        state.eventsLogJobId === jobId &&
        state.lastEventSeq > 0
          ? `?after_seq=${encodeURIComponent(String(state.lastEventSeq))}`
          : "";
      const resp = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/events${afterSeq}`, {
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
      resetIdleWatchdog();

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
            let snap;
            try {
              snap = JSON.parse(dataLines.join("\n"));
            } catch (parseErr) {
              badFrameCount += 1;
              console.warn("Skipping malformed SSE frame", badFrameCount, parseErr);
              if (sepIdx === -1) {
                break;
              }
              sepIdx = buffer.indexOf("\n\n");
              continue;
            }
            if (ctrl.signal.aborted || state.sseController !== ctrl || state.jobId !== jobId) {
              await reader.cancel().catch(() => {});
              return true;
            }
            state.sseRetries = 0;
            hideSseReconnectButton();
            applyJobSnapshot(snap);
            if (["completed", "cancelled", "failed"].includes(snap.status)) {
              clearIdleWatchdog();
              clearSseReconnectTimer();
              await reader.cancel().catch(() => {});
              if (state.sseController === ctrl) {
                state.sseController = null;
              }
              setConnectionStatus("Selesai", "ok");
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
          clearIdleWatchdog();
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
        resetIdleWatchdog();
        buffer += normalizeChunk(decoder.decode(value, { stream: true }));
        if (await consumeFrames(false)) {
          return;
        }
      }
    } catch (err) {
      clearIdleWatchdog();
      if (state.sseController !== ctrl || state.jobId !== jobId) {
        return;
      }
      if (err && err.name === "AbortError") {
        return;
      }
      if (err && err.fatal) {
        clearSseReconnectTimer();
        if (state.sseController === ctrl) {
          state.sseController = null;
        }
        if (err.status === 409) {
          setConnectionStatus("Mode hemat (polling)", "reconnecting");
          showReconnectButton();
          showAlert("Batas pemantauan langsung tercapai; beralih ke pembaruan berkala.", "info");
          startSseFallbackPolling(jobId);
          return;
        }
        if (err.status === 404) {
          stopJobTicker();
          state.jobId = null;
          state.jobStatus = null;
          clearSessionState();
          applyUiLockState();
        }
        setConnectionStatus("Terputus", "disconnected");
        showErrorAlert(err);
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
          if (!state.providerBaseUrls || typeof state.providerBaseUrls !== "object") {
            state.providerBaseUrls = {};
          }
          state.providerBaseUrls[provider] = preset.url;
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
    if (modelsAbort) {
      modelsAbort.abort();
      modelsAbort = null;
    }
    const seq = ++modelsSeq;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    modelsAbort = controller;
    const btn = byId("btn-refresh-models");
    const presetSel = byId("ai-model-preset");
    const modelInput = byId("ai-model");
    const apiKeyInput = byId("ai-api-key");
    hideAlert();
    setBusy(btn, true);
    try {
      const fetchOpts = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: "openai_compat",
          base_url: getAiBaseUrl("openai_compat"),
          api_key: apiKeyInput && apiKeyInput.value.trim() ? apiKeyInput.value.trim() : null,
        }),
      };
      if (controller) {
        fetchOpts.signal = controller.signal;
      }
      const resp = await apiFetch("/api/providers/models", fetchOpts);
      const data = await resp.json();
      if (seq !== modelsSeq || !provSel || provSel.value !== "openai_compat") {
        return;
      }
      if (!data || !data.ok) {
        showAlert((data && data.detail) || "Gagal memuat daftar model dari server.");
        return;
      }
      const models = Array.isArray(data.models) ? data.models : [];
      if (presetSel) {
        const currentCustom = modelInput ? modelInput.value.trim() : "";
        const wasCustomMode = presetSel.value === "__custom__";
        const prevModel = !wasCustomMode && presetSel.value ? presetSel.value : currentCustom;
        const catalog = state.providerCatalog || FALLBACK_PROVIDER_CATALOG;
        const staticPresets = new Set(
          ((catalog.openai_compat && catalog.openai_compat.models) || []).map((m) => m.id)
        );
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
        } else if (wasCustomMode && prevModel) {
          presetSel.value = "__custom__";
          if (modelInput) {
            modelInput.value = prevModel;
            modelInput.classList.remove("hidden");
          }
        } else if (models.length > 0 && (!prevModel || staticPresets.has(prevModel))) {
          presetSel.value = models[0];
          if (modelInput) {
            modelInput.value = models[0];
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
      if ((err && err.name === "AbortError") || seq !== modelsSeq) {
        return;
      }
      showAlert((err && err.message) || "Gagal memuat daftar model.");
    } finally {
      if (seq === modelsSeq) {
        setBusy(btn, false);
        modelsAbort = null;
      }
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
    const usesFreeLane = mode === "free" || mode === "hybrid";
    const selectedFreeEngine = usesFreeLane ? state.freeEngine || "google_free" : "google_free";

    // Create on-device Translator inside click gesture before ANY async confirmation modal or fetch.
    if (usesFreeLane && selectedFreeEngine === "chrome_builtin") {
      await prepareChromeTranslatorForGesture(mode);
    }

    const mismatch = evaluateSourceLangMismatch(
      getEffectiveSourceLang(),
      state.rawDetectedSourceLang,
      state.sourceLangCounts
    );
    if (mismatch.level === "strong_mismatch") {
      const selLabel = getEffectiveSourceLang() === "ja" ? "JP" : "EN";
      const sugLabel = mismatch.suggestedLang === "ja" ? "JP" : "EN";
      const sugPct = Math.round(
        (mismatch.suggestedLang === "ja" ? mismatch.jaRatio : mismatch.enRatio) * 100
      );
      const confirmed = await openConfirmModal({
        title: "Konfirmasi Bahasa Sumber",
        message: `Teks game terdeteksi dominan ${sugLabel} (${sugPct}%), sedangkan Anda memilih ${selLabel} → ID.\n\nTetap mulai terjemahkan dengan ${selLabel} → ID? Klik Batal untuk mengganti bahasa sumber.`,
        confirmLabel: `Tetap ${selLabel} → ID`,
        cancelLabel: "Batal",
      });
      if (!confirmed) {
        if (usesFreeLane && selectedFreeEngine === "chrome_builtin") {
          destroyChromeTranslator({ clearCache: false });
        }
        return;
      }
    }
    hideAlert();

    const body = { scan_id: state.scanId, mode };
    body.source_lang = state.sourceLang || "auto";
    body.free_engine = selectedFreeEngine;
    const layoutProfileEl = byId("select-layout-profile");
    body.layout_profile =
      layoutProfileEl && layoutProfileEl.value === "joiplay-safe" ? "joiplay-safe" : "default";
    const saveSafeEl = byId("chk-save-safe");
    body.save_safe = Boolean(saveSafeEl && saveSafeEl.checked);
    body.sfx_mode = state.sfxMode || "localize";
    if (state.customGlossaryYaml !== null) {
      body.custom_glossary_yaml = state.customGlossaryYaml;
    }
    if (state.customQaRulesYaml !== null) {
      body.custom_qa_rules_yaml = state.customQaRulesYaml;
    }
    if (mode === "free") {
      body.register = state.freeRegister;
    } else {
      if (mode === "hybrid" && state.hybridRegister) {
        body.register = state.hybridRegister;
      }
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
      const unsavedKeyEl = byId("ai-api-key");
      const cachedCred = state.credentialsCache && state.credentialsCache[body.provider];
      if (
        body.provider !== "ollama" &&
        !(cachedCred && cachedCred.configured) &&
        unsavedKeyEl &&
        typeof unsavedKeyEl.value === "string" &&
        unsavedKeyEl.value.trim()
      ) {
        showAlert(
          "Kunci API sudah diketik tetapi belum disimpan. Klik tombol Simpan di sebelah kolom Kunci API terlebih dahulu."
        );
        return;
      }
      body.model = byId("ai-model").value.trim() || null;
      body.base_url = getAiBaseUrl(body.provider);
      body.billing_tier = body.provider === "gemini" ? state.geminiBillingTier : "free";
      body.temperature = effTemp;
      if (Object.keys(extraParams).length > 0) {
        body.extra_params = extraParams;
      }
      const profileYaml = byId("profile-yaml").value.trim();
      if (profileYaml) {
        const profileBytes =
          typeof TextEncoder !== "undefined"
            ? new TextEncoder().encode(profileYaml).length
            : profileYaml.length;
        if (profileBytes > 524288) {
          const advDisc = byId("advanced-settings-disclosure");
          if (advDisc) {
            advDisc.open = true;
          }
          const profDisc = byId("profiler-disclosure");
          if (profDisc) {
            profDisc.open = true;
          }
          showAlert("Profil gaya YAML melebihi batas ukuran 512 KB.");
          return;
        }
        body.profile_yaml = profileYaml;
      }
      if (Array.isArray(state.fallbackChain) && state.fallbackChain.length > 0) {
        body.fallback_chain = state.fallbackChain.map((entry) => ({
          provider: entry.provider,
          model_id: entry.model_id || null,
        }));
      }
    }

    state.lastJobRequestBody = JSON.parse(JSON.stringify(body));
    state.isCancellingJob = false;
    state.isPausingJob = false;
    resumeOpSeq += 1;
    setResumeBusy(false);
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
      if (err && err.code === "missing_credential") {
        showAlert(
          err.message ||
            "Kunci API untuk penyedia AI belum disimpan. Masukkan dan simpan kunci API terlebih dahulu."
        );
        return;
      }
      throw err;
    }
    state.jobEpoch += 1;
    clearEditorArtifactsDirty();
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

  function parseContentDispositionFilename(headerValue, fallback) {
    if (!headerValue || typeof headerValue !== "string") {
      return fallback;
    }
    const cleanName = (raw) => {
      if (!raw || typeof raw !== "string") {
        return "";
      }
      const noCtrl = raw.replace(/[\x00-\x1f\x7f]/g, "");
      const parts = noCtrl.split(/[\\/]/);
      const leaf = (parts[parts.length - 1] || "").trim();
      if (leaf === "." || leaf === "..") {
        return "";
      }
      return leaf;
    };
    const extMatch = headerValue.match(/filename\*\s*=\s*(?:UTF-8)''([^;\r\n]+)/i);
    if (extMatch && extMatch[1]) {
      const encoded = extMatch[1].trim().replace(/^"(.*)"$/, "$1");
      try {
        const decoded = cleanName(decodeURIComponent(encoded));
        if (decoded) {
          return decoded;
        }
      } catch (_err) {
        // Fall through to standard filename parameter when filename* encoding is malformed.
      }
    }
    const stdMatch = headerValue.match(/filename\s*=\s*(?:"([^"\r\n]*)"|([^;\r\n]+))/i);
    if (stdMatch) {
      const candidate = cleanName(stdMatch[1] || stdMatch[2] || "");
      if (candidate) {
        return candidate;
      }
    }
    return fallback;
  }

  async function downloadArtifact(kind, triggerBtn = null) {
    if (!state.jobId) {
      return;
    }
    const targetJobId = state.jobId;
    setBusy(triggerBtn, true);
    try {
      const editorApi = typeof window !== "undefined" ? window.LokaEditor : null;
      const wasDirty = Boolean(
        editorApi &&
          typeof editorApi.hasDirtyArtifacts === "function" &&
          editorApi.hasDirtyArtifacts()
      );
      const dirtyArtifacts = kind === "zip" && wasDirty;
      if (dirtyArtifacts) {
        const rebuildResp = await apiFetch(
          `/api/jobs/${encodeURIComponent(targetJobId)}/rebuild`,
          { method: "POST" }
        );
        const rebuildData = await rebuildResp.json();
        if (state.jobId !== targetJobId) {
          return;
        }
        if (!rebuildData.artifacts_dirty && typeof editorApi.markArtifactsClean === "function") {
          editorApi.markArtifactsClean(rebuildData.summary || null);
        }
        if (rebuildData.summary) {
          renderJobSummary(rebuildData.summary);
        }
        showAlert("Patch dibangun ulang dengan edit terbaru sebelum diunduh.", "info");
      }
      const collapsedChk = kind === "xlsx" ? byId("chk-collapsed-review") : null;
      const suffix = collapsedChk && collapsedChk.checked ? "?collapsed=true" : "";
      const resp = await apiFetch(
        `/api/jobs/${encodeURIComponent(targetJobId)}/download/${encodeURIComponent(kind)}${suffix}`
      );
      const blob = await resp.blob();
      if (state.jobId !== targetJobId) {
        return;
      }
      if (kind !== "zip" && wasDirty) {
        try {
          const snapResp = await apiFetch(`/api/jobs/${encodeURIComponent(targetJobId)}`);
          const latestSnap = await snapResp.json();
          if (state.jobId === targetJobId && !latestSnap.artifacts_dirty) {
            if (typeof editorApi.markArtifactsClean === "function") {
              editorApi.markArtifactsClean(null);
            }
            loadJobSummary(targetJobId);
          }
        } catch (_err) {
          // Keep current dirty indicator when server status cannot be refreshed.
        }
      }
      const fallbackNames = {
        zip: "lokarpg_patch_id.zip",
        delta: "patch-delta.json",
        xlsx: "review.xlsx",
        report: "coverage_report.json",
        mtool: "ManualTransFile.json",
      };
      const cdHeader =
        resp.headers && typeof resp.headers.get === "function"
          ? resp.headers.get("content-disposition")
          : null;
      const link = document.createElement("a");
      const url = URL.createObjectURL(blob);
      link.href = url;
      link.download = parseContentDispositionFilename(
        cdHeader,
        fallbackNames[kind] || "download.bin"
      );
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      showErrorAlert(err);
    } finally {
      setBusy(triggerBtn, false);
    }
  }

  function filterCatalogForMainProvider(catalog, scope) {
    const source = catalog || FALLBACK_PROVIDER_CATALOG;
    const filtered = {};
    Object.keys(source).forEach((provId) => {
      if (scope === "local" ? provId === "ollama" : provId !== "ollama") {
        filtered[provId] = source[provId];
      }
    });
    return Object.keys(filtered).length > 0 ? filtered : source;
  }

  function syncMainProviderOptions(scope, preferredProvider) {
    const aiProvSel = byId("ai-provider");
    if (!aiProvSel) {
      return;
    }
    const normalizedScope = scope === "local" ? "local" : "cloud";
    const filtered = filterCatalogForMainProvider(state.providerCatalog, normalizedScope);
    populateProviderSelect(aiProvSel, filtered, preferredProvider, true);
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
    const dsBadgeEl = targets.offPeakBadgeEl || null;
    if (dsBadgeEl) {
      const offPeak =
        (state.providerCatalog.deepseek && state.providerCatalog.deepseek.off_peak) ||
        state.deepseekOffPeak ||
        null;
      if (provider === "deepseek" && offPeak) {
        const isOffPeak = Boolean(offPeak.is_off_peak);
        dsBadgeEl.textContent = isOffPeak
          ? "DeepSeek Off-Peak ($0.003 hit / $0.15 miss / $0.60 out)"
          : "DeepSeek Peak (Sen-Jum 08-11 & 13-17 WIB)";
        dsBadgeEl.classList.remove("hidden", "status-tag-muted", "status-tag-ok", "status-tag-warn");
        dsBadgeEl.classList.add(isOffPeak ? "status-tag-ok" : "status-tag-warn");
      } else {
        dsBadgeEl.textContent = "";
        dsBadgeEl.classList.add("hidden");
      }
    }
    syncDeepSeekPresetBadge();
    syncPresetCardsFromState();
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
      offPeakBadgeEl: byId("deepseek-offpeak-badge"),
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

  async function loadAppMeta() {
    try {
      const resp = await apiFetch("/api/meta");
      const data = await resp.json();
      if (data && typeof data === "object") {
        state.qaMetadata = data;
      }
    } catch (_err) {
      // Keep bundled fallback QA metadata if startup fetch fails.
    }
  }

  async function loadProviderCatalog() {
    try {
      const resp = await apiFetch("/api/providers");
      const data = await resp.json();
      if (typeof data.max_fallback_chain === "number" && data.max_fallback_chain > 0) {
        state.maxFallbackChain = Math.floor(data.max_fallback_chain);
      }
      if (data && data.deepseek_off_peak) {
        state.deepseekOffPeak = data.deepseek_off_peak;
        syncDeepSeekPresetBadge();
      }
      if (data && data.providers) {
        state.providerCatalog = data.providers;
        const aiProvSel = byId("ai-provider");
        const prevAiProv = aiProvSel ? aiProvSel.value : data.default_provider || "gemini";
        const prevPresetEl = byId("ai-model-preset");
        const prevModelEl = byId("ai-model");
        const prevPreset = prevPresetEl ? prevPresetEl.value : "";
        const prevModel = prevModelEl ? prevModelEl.value : "";
        const prevScope = prevAiProv === "ollama" ? "local" : "cloud";
        syncMainProviderOptions(prevScope, prevAiProv);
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
    const initAiProvSel = byId("ai-provider");
    const initAiProv = initAiProvSel ? initAiProvSel.value : "gemini";
    syncMainProviderOptions(initAiProv === "ollama" ? "local" : "cloud", initAiProv);
    applyProviderPresets(initAiProvSel ? initAiProvSel.value : "gemini");
    populateProviderSelect(byId("resume-provider"), state.providerCatalog, "gemini", true);
    applyResumeProviderPresets("gemini");
    const fbProvInit = byId("fallback-provider-select");
    if (fbProvInit) {
      populateProviderSelect(fbProvInit, state.providerCatalog, "groq", false);
      applyFallbackProviderPresets(fbProvInit.value);
    }
    initCustomSelects();
    syncDeepSeekPresetBadge();
    syncPresetCardsFromState();
    loadProviderCatalog();
    loadAppMeta();
    refreshCredentials();

    byId("btn-close-alert").addEventListener("click", hideAlert);

    ["live", "result"].forEach((prefix) => {
      const disc = byId(`${prefix}-telemetry-disclosure`);
      if (disc) {
        disc.addEventListener("toggle", () => {
          if (disc.open && pendingTelemetry[prefix]) {
            const pending = pendingTelemetry[prefix];
            renderTelemetryPanel(prefix, pending.snap, pending.elapsedOverride);
          }
        });
      }
      const copyBtn = byId(`btn-${prefix}-copy-events`);
      if (copyBtn) {
        copyBtn.addEventListener("click", () => copyEventsLog(copyBtn));
      }
    });
    document.querySelectorAll("[data-event-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        applyEventFilter(btn.dataset.eventFilter || "all");
      });
    });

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

    async function runScanRequest(requestFactory, options = {}) {
      const alreadyScanning = Boolean(options && options.alreadyScanning);
      if (!alreadyScanning && (state.isScanning || isMutationLocked())) {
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
        showErrorAlert(err);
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
      state.isScanning = true;
      applyUiLockState();
      setBusy(btn, true);
      let chosenPath = null;
      let handingOffToScan = false;
      try {
        const pick = await apiFetch("/api/pick-folder", { method: "POST" });
        const data = await pick.json();
        chosenPath = data && data.path ? data.path : null;
        handingOffToScan = Boolean(chosenPath);
      } catch (err) {
        showErrorAlert(err);
      } finally {
        setBusy(btn, false);
        if (!handingOffToScan) {
          state.isScanning = false;
          applyUiLockState();
        }
      }
      if (chosenPath) {
        const pathInput = byId("input-project-path");
        if (pathInput) {
          pathInput.value = chosenPath;
        }
        await runScanRequest(
          (signal) =>
            apiFetch("/api/scan", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ project_path: chosenPath }),
              signal,
            }),
          { alreadyScanning: true }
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
        showAlert("Masukkan lokasi folder game terlebih dahulu.");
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
    const applyCloudPreset = (targetMode, fallbackProv, aiProvSel) => {
      setMode(targetMode);
      if (aiProvSel) {
        const currentProv = aiProvSel.value || "";
        const nextProv = currentProv && currentProv !== "ollama" ? currentProv : fallbackProv;
        syncMainProviderOptions("cloud", nextProv);
        const resolvedProv = aiProvSel.value || nextProv;
        state.prevAiProvider = resolvedProv;
        applyProviderPresets(resolvedProv);
        syncCustomSelect(aiProvSel);
      }
      refreshCredentials();
      refreshEstimate();
    };
    document.querySelectorAll(".preset-card[data-preset]").forEach((card) => {
      card.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        const preset = card.dataset.preset;
        state.activePreset = preset;
        const aiProvSel = byId("ai-provider");
        if (preset === "free") {
          setMode("free");
        } else if (preset === "local") {
          setMode("ai");
          if (aiProvSel) {
            syncMainProviderOptions("local", "ollama");
            aiProvSel.value = "ollama";
            state.prevAiProvider = "ollama";
            applyProviderPresets("ollama");
            syncCustomSelect(aiProvSel);
          }
          const presetSel = byId("ai-model-preset");
          const modelInput = byId("ai-model");
          if (presetSel && Array.from(presetSel.options).some((opt) => opt.value === "qwen3:8b")) {
            presetSel.value = "qwen3:8b";
            if (modelInput) {
              modelInput.value = "qwen3:8b";
              modelInput.classList.add("hidden");
            }
            syncCustomSelect(presetSel);
          }
          refreshCredentials();
          checkOllamaStatus();
          refreshEstimate();
        } else if (preset === "value") {
          applyCloudPreset("hybrid", "deepseek", aiProvSel);
        } else if (preset === "quality") {
          applyCloudPreset("ai", "gemini", aiProvSel);
        }
        syncPresetCardsFromState();
      });
    });

    const sfxModeSel = byId("select-sfx-mode");
    if (sfxModeSel) {
      sfxModeSel.addEventListener("change", async () => {
        const nextSfx = sfxModeSel.value;
        state.sfxMode = nextSfx === "keep" || nextSfx === "hybrid" ? nextSfx : "localize";
        const profileEl = byId("profile-yaml");
        if (!profileEl) {
          return;
        }
        const curYaml = typeof profileEl.value === "string" ? profileEl.value : "";
        if (!curYaml.trim()) {
          return;
        }
        try {
          const resp = await apiFetch("/api/glossary/serialize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              target: "profile",
              base_yaml: curYaml,
              glossary: null,
              meta: { sfx_mode: state.sfxMode },
              dirty: true,
            }),
          });
          const data = await resp.json();
          if (data && typeof data.yaml === "string") {
            profileEl.value = data.yaml;
          }
        } catch (err) {
          showErrorAlert(err, "Gagal memperbarui mode efek suara (SFX) pada profil.");
        }
      });
    }

    document.querySelectorAll("[data-ai-scope]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        const scope = btn.dataset && btn.dataset.aiScope === "hybrid" ? "hybrid" : "ai";
        setMode(scope);
        refreshCredentials();
        refreshEstimate();
        const provSel = byId("ai-provider");
        const prov = provSel ? provSel.value : "";
        if (prov === "ollama") {
          checkOllamaStatus();
        } else {
          syncOllamaCardForProvider(prov);
        }
      });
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

    document.querySelectorAll(".hybrid-register-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        state.hybridRegister = btn.dataset.hybridRegister || "";
        document.querySelectorAll(".hybrid-register-pill").forEach((p) => {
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
        if (isMutationLocked()) {
          return;
        }
        if (btn.getAttribute("aria-disabled") === "true") {
          const soonMsg =
            (typeof btn.getAttribute === "function" && btn.getAttribute("title")) ||
            "Fitur ini akan hadir gratis di pembaruan mendatang.";
          showAlert(soonMsg, "info");
          return;
        }
        const isEngine = Boolean(btn.dataset.engineSlot);
        if (isEngine) {
          document.querySelectorAll("[data-engine-slot]").forEach((other) => {
            other.setAttribute("aria-pressed", other === btn ? "true" : "false");
          });
        } else {
          const slot = btn.dataset.langSlot || "en-id";
          document.querySelectorAll("[data-lang-slot]").forEach((other) => {
            other.setAttribute("aria-pressed", other === btn ? "true" : "false");
          });
          setSourceLang(slot === "jp-id" ? "ja" : "en");
        }
      });
    });

    document.querySelectorAll("[data-step2-lang]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        const targetLang = btn.dataset.step2Lang;
        if (targetLang === "en" || targetLang === "ja") {
          setSourceLang(targetLang);
        }
      });
    });

    const switchDetectedBtn = byId("btn-switch-detected-lang");
    if (switchDetectedBtn) {
      switchDetectedBtn.addEventListener("click", () => {
        if (isMutationLocked()) {
          return;
        }
        const targetLang = switchDetectedBtn.dataset.targetLang;
        if (targetLang === "en" || targetLang === "ja") {
          setSourceLang(targetLang);
        }
      });
    }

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

    const aiProviderSelect = byId("ai-provider");
    state.prevAiProvider = aiProviderSelect ? aiProviderSelect.value || "gemini" : "gemini";
    aiProviderSelect.addEventListener("change", () => {
      const prov = byId("ai-provider").value;
      const tempEl = byId("ai-temperature");
      const extraEl = byId("ai-extra-params");
      const baseUrlEl = byId("ai-base-url");
      const prevProv = state.prevAiProvider || "gemini";
      if (!state.providerParams || typeof state.providerParams !== "object") {
        state.providerParams = {};
      }
      if (!state.providerBaseUrls || typeof state.providerBaseUrls !== "object") {
        state.providerBaseUrls = {};
      }
      state.providerParams[prevProv] = {
        temperature: tempEl ? tempEl.value : "0.2",
        extraParamsText: extraEl ? extraEl.value : "",
      };
      if (prevProv === "ollama" || prevProv === "openai_compat") {
        state.providerBaseUrls[prevProv] = baseUrlEl ? baseUrlEl.value.trim() : "";
      }
      if (prov !== "openai_compat") {
        if (modelsAbort) {
          modelsAbort.abort();
          modelsAbort = null;
        }
        modelsSeq += 1;
      }
      if (baseUrlEl) {
        baseUrlEl.value =
          prov === "ollama" || prov === "openai_compat" ? state.providerBaseUrls[prov] || "" : "";
      }
      const nextSlot = state.providerParams[prov];
      if (tempEl) {
        tempEl.value = nextSlot && typeof nextSlot.temperature === "string" ? nextSlot.temperature : "0.2";
      }
      if (extraEl) {
        extraEl.value = nextSlot && typeof nextSlot.extraParamsText === "string" ? nextSlot.extraParamsText : "";
        validateExtraParamsInput();
      }
      state.prevAiProvider = prov;
      setCredTestBadge("", "muted");
      applyProviderPresets(prov);
      refreshCredentials();
      refreshEstimate();
      persistSessionState();
      if (prov === "ollama") {
        checkOllamaStatus();
      } else {
        syncOllamaCardForProvider(prov);
      }
    });

    const aiBaseUrlInput = byId("ai-base-url");
    if (aiBaseUrlInput) {
      const syncActiveBaseUrl = () => {
        const activeProv = byId("ai-provider").value;
        if (activeProv === "ollama" || activeProv === "openai_compat") {
          if (!state.providerBaseUrls || typeof state.providerBaseUrls !== "object") {
            state.providerBaseUrls = {};
          }
          state.providerBaseUrls[activeProv] = aiBaseUrlInput.value.trim();
        }
      };
      aiBaseUrlInput.addEventListener("input", syncActiveBaseUrl);
      aiBaseUrlInput.addEventListener("change", () => {
        syncActiveBaseUrl();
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
        const maxFallback = Number(state.maxFallbackChain || 5);
        if (state.fallbackChain.length >= maxFallback) {
          showAlert(`Maksimal ${maxFallback} provider cadangan dalam rantai failover.`);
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

    const saveCredBtn = byId("btn-save-cred");
    saveCredBtn.addEventListener("click", async () => {
      if (isMutationLocked("credentials")) {
        return;
      }
      await saveCredentialForProvider(byId("ai-provider").value, byId("ai-api-key"), saveCredBtn);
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
        await addPoolKeyForProvider(byId("ai-provider").value, byId("ai-api-key"), addPoolKeyBtn);
      });
    }

    const deleteCredBtn = byId("btn-delete-cred");
    deleteCredBtn.addEventListener("click", async () => {
      if (isMutationLocked("credentials")) {
        return;
      }
      hideAlert();
      const provider = byId("ai-provider").value;
      setBusy(deleteCredBtn, true);
      try {
        await apiFetch(`/api/credentials/${encodeURIComponent(provider)}`, {
          method: "DELETE",
        });
        setCredTestBadge("", "muted");
        await refreshCredentials();
        showAlert("Kredensial dihapus.", "info");
      } catch (err) {
        showErrorAlert(err);
      } finally {
        setBusy(deleteCredBtn, false);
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
            source_lang: state.sourceLang || "auto",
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
        showErrorAlert(err);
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
        showErrorAlert(err);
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
      const bucket = isGlossary ? "glossary" : "qa_rules";
      if (customRulesAbort[bucket]) {
        customRulesAbort[bucket].abort();
        customRulesAbort[bucket] = null;
      }
      const seq = ++customRulesSeq[bucket];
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
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      customRulesAbort[bucket] = controller;
      let text = "";
      try {
        text = await file.text();
        if (seq !== customRulesSeq[bucket]) {
          return;
        }
        const byteLen =
          typeof TextEncoder !== "undefined" ? new TextEncoder().encode(text).length : text.length;
        if (byteLen > MAX_CUSTOM_RULES_BYTES) {
          throw new Error("Ukuran file melebihi batas 512 KB.");
        }
        const fetchOpts = {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind, content: text }),
        };
        if (controller) {
          fetchOpts.signal = controller.signal;
        }
        const resp = await apiFetch("/api/custom-rules/validate", fetchOpts);
        const data = await resp.json();
        if (seq !== customRulesSeq[bucket]) {
          return;
        }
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
        if ((err && err.name === "AbortError") || seq !== customRulesSeq[bucket]) {
          return;
        }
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
      } finally {
        if (seq === customRulesSeq[bucket]) {
          customRulesAbort[bucket] = null;
        }
      }
    }

    function clearCustomRules(kind) {
      if (isMutationLocked()) {
        return;
      }
      const isGlossary = kind === "glossary";
      const bucket = isGlossary ? "glossary" : "qa_rules";
      if (customRulesAbort[bucket]) {
        customRulesAbort[bucket].abort();
        customRulesAbort[bucket] = null;
      }
      customRulesSeq[bucket] += 1;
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
        setTimeout(() => URL.revokeObjectURL(url), 1000);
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

    function getPendingResumeApiKey(targetMode, payload) {
      const prov =
        (payload && payload.provider) ||
        (state.lastJobSnap && state.lastJobSnap.provider) ||
        state.provider;
      if (
        targetMode === "free" ||
        prov === "ollama" ||
        prov === "google_free" ||
        prov === "chrome_builtin"
      ) {
        return "";
      }
      const el = byId("resume-api-key");
      return el && typeof el.value === "string" ? el.value.trim() : "";
    }

    async function executeResume(payload) {
      if (!state.jobId || state.isResumingJob || isMutationLocked("resume")) {
        return;
      }
      const reqEpoch = state.jobEpoch;
      const reqJobId = state.jobId;
      const opSeq = ++resumeOpSeq;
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

        const retryChk = byId("chk-retry-quarantined");
        const wantsRetryQuarantined = Boolean(retryChk && retryChk.checked);
        const opts = { method: "POST" };
        const resumeKeyEl = byId("resume-api-key");
        const pendingResumeKey = getPendingResumeApiKey(targetMode, payload);
        if (
          payload !== null && payload !== undefined ||
          pendingResumeKey ||
          wantsRetryQuarantined
        ) {
          const reqPayload = Object.assign({}, payload || {});
          if (wantsRetryQuarantined && reqPayload.retry_quarantined === undefined) {
            reqPayload.retry_quarantined = true;
          }
          if (pendingResumeKey) {
            reqPayload.api_key = pendingResumeKey;
          }
          if (
            reqPayload.source_lang === undefined &&
            (state.sourceLang === "en" || state.sourceLang === "ja")
          ) {
            reqPayload.source_lang = state.sourceLang;
          }
          const rawJobLang =
            state.lastJobSnap &&
            (state.lastJobSnap.resolved_source_lang || state.lastJobSnap.source_lang);
          const currentJobLang =
            rawJobLang === "en" || rawJobLang === "ja"
              ? rawJobLang
              : rawJobLang === "auto"
                ? state.detectedSourceLang
                : null;
          if (
            reqPayload.source_lang &&
            currentJobLang &&
            reqPayload.source_lang !== currentJobLang
          ) {
            const confirmed = await openConfirmModal({
              title: "Ganti Bahasa Sumber",
              message: `Mengganti bahasa sumber (${currentJobLang.toUpperCase()} → ${reqPayload.source_lang.toUpperCase()}) akan mereset progres job. Lanjutkan?`,
              confirmLabel: "Lanjutkan",
              cancelLabel: "Batal",
              danger: true,
            });
            if (!confirmed) {
              destroyChromeTranslator();
              return;
            }
          }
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
        if (reqEpoch !== state.jobEpoch || state.jobId !== reqJobId) {
          return;
        }
        const prevWasTerminal = isTerminalJobStatus(state.jobStatus);
        const prevCompleted =
          state.lastJobSnap && typeof state.lastJobSnap.completed_units === "number"
            ? state.lastJobSnap.completed_units
            : 0;
        opts.reqEpoch = reqEpoch;
        opts.reqJobId = reqJobId;
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(reqJobId)}/resume`, opts);
        const snap = await resp.json();
        if (reqEpoch !== state.jobEpoch || state.jobId !== reqJobId) {
          return;
        }
        if (pendingResumeKey && resumeKeyEl) {
          resumeKeyEl.value = "";
        }
        state.resumePausedJobId = null;
        state.jobEpoch += 1;
        applyJobSnapshot(snap, { allowReopen: true });
        if (!["completed", "cancelled", "failed"].includes(snap.status)) {
          if (state.currentStep !== 3) {
            goToStep(3);
          }
          const didResetOrReopen =
            prevWasTerminal || (snap.completed_units || 0) < prevCompleted;
          if (!state.sseController || didResetOrReopen) {
            connectJobStream(snap.job_id);
          }
        }
        if (snap.free_engine === "chrome_builtin" && state.chromeTranslator) {
          runChromeBridgeLoop(snap.job_id);
        }
      } catch (err) {
        if (reqEpoch !== state.jobEpoch || state.jobId !== reqJobId) {
          return;
        }
        destroyChromeTranslator();
        showErrorAlert(err);
      } finally {
        if (opSeq === resumeOpSeq) {
          setResumeBusy(false);
        }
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
        showErrorAlert(err);
      }
    });

    byId("btn-job-resume").addEventListener("click", () => executeResume(null));

    byId("btn-job-cancel").addEventListener("click", async () => {
      if (!state.jobId || state.isCancellingJob) {
        return;
      }
      const cancelJobId = state.jobId;
      state.jobEpoch += 1;
      const cancelEpoch = state.jobEpoch;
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
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(cancelJobId)}/cancel`, {
          method: "POST",
          reqEpoch: cancelEpoch,
          reqJobId: cancelJobId,
        });
        const snap = await resp.json();
        if (cancelEpoch !== state.jobEpoch || state.jobId !== cancelJobId) {
          return;
        }
        if (["completed", "cancelled", "failed"].includes(snap.status)) {
          state.isCancellingJob = false;
        }
        applyJobSnapshot(snap);
      } catch (err) {
        if (cancelEpoch !== state.jobEpoch || state.jobId !== cancelJobId) {
          return;
        }
        state.isCancellingJob = false;
        cancelBtn.disabled = false;
        cancelBtn.textContent = "Batalkan";
        if (pauseBtn) {
          pauseBtn.disabled = false;
        }
        showErrorAlert(err);
      }
    });

    const backSettingsBtn = byId("btn-job-back-settings");
    if (backSettingsBtn) {
      backSettingsBtn.addEventListener("click", () => {
        hideAlert();
        if (["failed", "cancelled", "completed"].includes(state.jobStatus)) {
          clearSessionState();
        }
        goToStep(2);
      });
    }

    const retryStep4Btn = byId("btn-retry-quarantined");
    if (retryStep4Btn) {
      retryStep4Btn.addEventListener("click", () => executeResume({ retry_quarantined: true }));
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
      let prevResumeProvider = resumeProviderSel.value || "gemini";
      resumeProviderSel.addEventListener("change", () => {
        const nextProv = resumeProviderSel.value;
        const resumeBaseEl = byId("resume-base-url");
        if (!state.resumeProviderBaseUrls || typeof state.resumeProviderBaseUrls !== "object") {
          state.resumeProviderBaseUrls = {};
        }
        if (prevResumeProvider === "ollama" || prevResumeProvider === "openai_compat") {
          state.resumeProviderBaseUrls[prevResumeProvider] = resumeBaseEl
            ? resumeBaseEl.value.trim()
            : "";
        }
        if (resumeBaseEl) {
          resumeBaseEl.value =
            nextProv === "ollama" || nextProv === "openai_compat"
              ? state.resumeProviderBaseUrls[nextProv] || ""
              : "";
        }
        const resumeKeyEl = byId("resume-api-key");
        if (resumeKeyEl && nextProv === "ollama") {
          resumeKeyEl.value = "";
        }
        prevResumeProvider = nextProv;
        applyResumeProviderPresets(nextProv);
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
        await saveCredentialForProvider(prov, byId("resume-api-key"), resumeSaveCredBtn);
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
      btn.addEventListener("click", () => downloadArtifact(btn.dataset.artifact, btn));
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
        showErrorAlert(err);
      } finally {
        input.value = "";
        state.isImportingXlsx = false;
        setBusy(btn, false);
        applyUiLockState();
      }
    });

    async function attachJob(jobId, options = {}) {
      const seq = ++attachJobSeq;
      let reqEpoch = state.jobEpoch;
      const fromRestore = Boolean(options && options.fromRestore);
      const guardEditor = Boolean(options && options.guardEditor);
      const confirmDirtyOnSwitch = Boolean(options && options.confirmDirtyOnSwitch);
      const wasDirtyBefore = Boolean(options && options.wasDirtyBefore);
      const confirmedDraftSnapshot =
        options && typeof options.confirmedDraftSnapshot === "string"
          ? options.confirmedDraftSnapshot
          : null;
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
      let snap = await resp.json();
      if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
      if (guardEditor && snap.job_id !== state.jobId && hasActiveEditorGuardState()) {
        if (state.pendingBroadcastJobId !== snap.job_id) {
          state.pendingBroadcastJobId = snap.job_id;
          showBroadcastJobSwitchBanner(snap.job_id);
        }
        return;
      }
      let scanData = null;
      try {
        const scanResp = await apiFetch(`/api/scans/${encodeURIComponent(snap.scan_id)}`);
        if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
        scanData = await scanResp.json();
        if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
      } catch (_err) {
        if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
        // Scan summary may not exist across process boundaries; job UI still renders cleanly.
      }
      if (guardEditor && snap.job_id !== state.jobId && hasActiveEditorGuardState()) {
        if (state.pendingBroadcastJobId !== snap.job_id) {
          state.pendingBroadcastJobId = snap.job_id;
          showBroadcastJobSwitchBanner(snap.job_id);
        }
        return;
      }
      if (
        confirmDirtyOnSwitch &&
        snap.job_id !== state.jobId &&
        typeof window !== "undefined" &&
        window.LokaEditor &&
        typeof window.LokaEditor.hasDirtyTextareaDraft === "function" &&
        window.LokaEditor.hasDirtyTextareaDraft()
      ) {
        const curDraftText = readEditorTextareaDraft();
        const editedDuringFetch =
          !wasDirtyBefore ||
          (confirmedDraftSnapshot !== null && curDraftText !== confirmedDraftSnapshot);
        if (editedDuringFetch) {
          let confirmed = false;
          if (typeof window.LokaEditor.confirmDiscardDraftIfNeeded === "function") {
            confirmed = await window.LokaEditor.confirmDiscardDraftIfNeeded();
          }
          if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
          if (!confirmed) {
            state.pendingBroadcastJobId = snap.job_id;
            showBroadcastJobSwitchBanner(snap.job_id);
            return;
          }
        }
      }
      const prevJobId = state.jobId;
      if (prevJobId && snap.job_id !== prevJobId) {
        state.jobEpoch += 1;
        reqEpoch = state.jobEpoch;
        resumeOpSeq += 1;
        setResumeBusy(false);
        clearSseReconnectTimer();
        clearSseFallbackPollTimer();
        if (state.sseController) {
          state.sseController.abort();
          state.sseController = null;
        }
        if (typeof window !== "undefined" && window.LokaEditor) {
          if (typeof window.LokaEditor.closeForNavigation === "function") {
            window.LokaEditor.closeForNavigation();
          }
          clearEditorArtifactsDirty();
        }
        const edView = byId("result-editor-view");
        if (edView) edView.classList.add("hidden");
        const sumView = byId("result-summary-view");
        if (sumView) sumView.classList.remove("hidden");
        state.lastJobSnap = null;
        resetEventsLog(snap.job_id);
      }
      state.jobId = snap.job_id;
      state.scanId = snap.scan_id;
      state.jobStatus = snap.status;
      state.maxStep = snap.status === "completed" ? 4 : Math.max(state.maxStep, 3);
      persistSessionState();
      if (scanData) {
        renderScanSummary(scanData, {
          preserveJob: true,
          skipStepChange: true,
          silent: true,
        });
      }
      const snapLang = snap.resolved_source_lang || snap.source_lang;
      if (snapLang === "ja" || snapLang === "en") {
        state.sourceLang = snapLang;
        state.detectedSourceLang = snapLang;
        state.sourceLangTouched = true;
        syncLangSlotButtons(snapLang);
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
          if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
          snap = await pauseResp.json();
          if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
          showAlert(
            "Halaman dimuat ulang. Klik Lanjutkan untuk mengaktifkan kembali Chrome Built-in Translator.",
            "info"
          );
        } catch (_pauseErr) {
          if (seq !== attachJobSeq || reqEpoch !== state.jobEpoch) return;
          // Best-effort pause when restoring a reloaded bridge job.
        }
      }
      const aiProvSel = byId("ai-provider");
      if (snap.provider && aiProvSel && state.providerCatalog[snap.provider]) {
        const snapScope = snap.provider === "ollama" ? "local" : "cloud";
        syncMainProviderOptions(snapScope, snap.provider);
        aiProvSel.value = snap.provider;
        state.prevAiProvider = snap.provider;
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
        clearSseReconnectTimer();
        clearSseFallbackPollTimer();
        if (state.sseController) {
          state.sseController.abort();
          state.sseController = null;
        }
        setConnectionStatus("Selesai", "ok");
      } else {
        connectJobStream(snap.job_id);
      }
    }

    async function resyncActiveJobFromServer() {
      const reqEpoch = state.jobEpoch;
      const reqJobId = state.jobId;
      try {
        const jobsResp = await fetch("/api/jobs", { headers: apiHeaders() });
        if (reqEpoch !== state.jobEpoch || state.jobId !== reqJobId) {
          return;
        }
        if (!jobsResp.ok) {
          return;
        }
        const jobs = await jobsResp.json();
        if (reqEpoch !== state.jobEpoch || state.jobId !== reqJobId) {
          return;
        }
        const active = Array.isArray(jobs)
          ? jobs.find((j) => ["queued", "running", "paused"].includes(j.status))
          : null;
        if (active) {
          if (active.job_id !== state.jobId && hasActiveEditorGuardState()) {
            if (state.pendingBroadcastJobId !== active.job_id) {
              state.pendingBroadcastJobId = active.job_id;
              showBroadcastJobSwitchBanner(active.job_id);
            }
            return;
          }
          await attachJob(active.job_id, { guardEditor: true });
        } else {
          const matching =
            state.jobId && Array.isArray(jobs)
              ? jobs.find((j) => j && j.job_id === state.jobId)
              : null;
          if (matching && matching.status) {
            if (isTerminalJobStatus(matching.status)) {
              clearSseReconnectTimer();
              clearSseFallbackPollTimer();
              if (state.sseController) {
                state.sseController.abort();
                state.sseController = null;
              }
            }
            const mergedSnap =
              state.lastJobSnap && state.lastJobSnap.job_id === matching.job_id
                ? Object.assign({}, state.lastJobSnap, matching)
                : matching;
            applyJobSnapshot(mergedSnap);
          } else if (!isTerminalJobStatus(state.jobStatus)) {
            state.jobStatus = null;
            applyUiLockState();
          } else {
            applyUiLockState();
          }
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
          if (
            saved.sourceLang === "auto" ||
            saved.sourceLang === "en" ||
            saved.sourceLang === "ja"
          ) {
            state.sourceLang = saved.sourceLang;
            state.sourceLangTouched = Boolean(
              saved.sourceLangTouched && (saved.sourceLang === "en" || saved.sourceLang === "ja")
            );
          }
          const provEl = byId("ai-provider");
          const curProv = provEl ? provEl.value || "gemini" : "gemini";
          if (saved.providerParams && typeof saved.providerParams === "object") {
            state.providerParams = saved.providerParams;
            const slot =
              typeof saved.provider === "string" && saved.provider === curProv
                ? saved.providerParams[curProv]
                : null;
            const tempEl = byId("ai-temperature");
            if (tempEl && slot && typeof slot.temperature === "string" && slot.temperature.trim() !== "") {
              tempEl.value = slot.temperature;
            }
            const extraEl = byId("ai-extra-params");
            if (extraEl && slot && typeof slot.extraParamsText === "string" && slot.extraParamsText) {
              extraEl.value = slot.extraParamsText;
              validateExtraParamsInput();
            }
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
            state.sourceLang = "auto";
            state.sourceLangTouched = false;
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

    function hasActiveEditorDirtyState() {
      if (state.glossaryDrawerDirty) {
        return true;
      }
      const ed = typeof window !== "undefined" ? window.LokaEditor : null;
      if (!ed) {
        return false;
      }
      const unsaved = typeof ed.hasUnsavedChanges === "function" && ed.hasUnsavedChanges();
      const dirty = typeof ed.hasDirtyArtifacts === "function" && ed.hasDirtyArtifacts();
      return Boolean(unsaved || dirty);
    }

    function hasActiveEditorGuardState() {
      if (hasActiveEditorDirtyState()) {
        return true;
      }
      const ed = typeof window !== "undefined" ? window.LokaEditor : null;
      return Boolean(ed && typeof ed.isOpen === "function" && ed.isOpen());
    }

    function hideBroadcastJobSwitchBanner() {
      const banner = byId("bc-sync-banner");
      if (banner) {
        banner.classList.add("hidden");
      }
    }

    function showBroadcastJobSwitchBanner(nextJobId) {
      const container = byId("global-alert");
      if (!container || typeof document.createElement !== "function") {
        return;
      }
      let banner = byId("bc-sync-banner");
      if (!banner) {
        banner = document.createElement("div");
        banner.id = "bc-sync-banner";
        banner.className = "alert";
        banner.setAttribute("role", "status");
        const textEl = document.createElement("span");
        textEl.id = "bc-sync-banner-text";
        const loadBtn = document.createElement("button");
        loadBtn.id = "btn-bc-load-job";
        loadBtn.type = "button";
        loadBtn.className = "btn btn-primary btn-compact";
        loadBtn.textContent = "Muat Tugas Baru";
        loadBtn.addEventListener("click", async () => {
          const targetId = state.pendingBroadcastJobId;
          if (!targetId) {
            hideBroadcastJobSwitchBanner();
            return;
          }
          const wasDirtyBefore = Boolean(
            typeof window !== "undefined" &&
              window.LokaEditor &&
              typeof window.LokaEditor.hasDirtyTextareaDraft === "function" &&
              window.LokaEditor.hasDirtyTextareaDraft()
          );
          if (
            wasDirtyBefore &&
            typeof window.LokaEditor.confirmDiscardDraftIfNeeded === "function"
          ) {
            const confirmed = await window.LokaEditor.confirmDiscardDraftIfNeeded();
            if (!confirmed) {
              return;
            }
          }
          const confirmedDraftSnapshot = wasDirtyBefore ? readEditorTextareaDraft() : null;
          state.pendingBroadcastJobId = null;
          hideBroadcastJobSwitchBanner();
          try {
            await attachJob(targetId, {
              confirmDirtyOnSwitch: true,
              wasDirtyBefore,
              confirmedDraftSnapshot,
            });
          } catch (_err) {
            // Ignore stale cross-tab job references.
          }
        });
        const dismissBtn = document.createElement("button");
        dismissBtn.id = "btn-bc-dismiss-job";
        dismissBtn.type = "button";
        dismissBtn.className = "btn btn-soft btn-compact";
        dismissBtn.textContent = "Abaikan";
        dismissBtn.addEventListener("click", () => {
          state.pendingBroadcastJobId = null;
          hideBroadcastJobSwitchBanner();
        });
        banner.appendChild(textEl);
        banner.appendChild(loadBtn);
        banner.appendChild(dismissBtn);
        if (container.parentNode && typeof container.parentNode.insertBefore === "function") {
          container.parentNode.insertBefore(banner, container.nextSibling);
        }
      }
      const msgEl = byId("bc-sync-banner-text");
      if (msgEl) {
        msgEl.textContent = hasActiveEditorDirtyState()
          ? "Tab lain memulai tugas terjemahan baru. Draft editor Anda belum disimpan."
          : "Tab lain memulai tugas terjemahan baru. Panel editor sedang terbuka.";
      }
      banner.dataset.jobId = nextJobId;
      banner.classList.remove("hidden");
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
          if (hasActiveEditorGuardState()) {
            if (state.pendingBroadcastJobId === msg.jobId) {
              return;
            }
            state.pendingBroadcastJobId = msg.jobId;
            showBroadcastJobSwitchBanner(msg.jobId);
            return;
          }
          try {
            await attachJob(msg.jobId, { guardEditor: true });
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
          if (hasActiveEditorGuardState()) {
            return;
          }
          try {
            const scanResp = await apiFetch(`/api/scans/${encodeURIComponent(msg.scanId)}`);
            const scanPayload = await scanResp.json();
            if (hasActiveEditorGuardState() || state.jobId) {
              return;
            }
            renderScanSummary(scanPayload, { silent: true });
          } catch (_err) {
            // Ignore stale scan references.
          }
        }
      });
      bc.postMessage({ type: "ping" });
    }
    async function syncActiveJob() {
      const requestedJobId = state.jobId;
      if (!requestedJobId) {
        return;
      }
      if (isTerminalJobStatus(state.jobStatus)) {
        return;
      }
      const reqEpoch = state.jobEpoch;
      updateLiveDurationDisplay();
      try {
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(requestedJobId)}`);
        const snap = await resp.json();
        if (
          reqEpoch !== state.jobEpoch ||
          state.jobId !== requestedJobId ||
          isTerminalJobStatus(state.jobStatus)
        ) {
          return;
        }
        if (applyJobSnapshot(snap) === false) {
          return;
        }
        if (!isTerminalJobStatus(state.jobStatus) && !state.sseController) {
          connectJobStream(requestedJobId);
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
        const editorApi = typeof window !== "undefined" ? window.LokaEditor : null;
        const editorDirty =
          editorApi &&
          typeof editorApi.hasUnsavedChanges === "function" &&
          editorApi.hasUnsavedChanges();
        const artifactsDirty =
          editorApi &&
          typeof editorApi.hasDirtyArtifacts === "function" &&
          editorApi.hasDirtyArtifacts();
        if (
          state.jobStatus === "running" ||
          state.jobStatus === "queued" ||
          editorDirty ||
          artifactsDirty ||
          state.glossaryDrawerDirty
        ) {
          event.preventDefault();
          event.returnValue = "";
        } else {
          clearSseReconnectTimer();
          clearSseFallbackPollTimer();
        }
      });
      window.addEventListener("pagehide", () => {
        clearSseReconnectTimer();
        clearSseFallbackPollTimer();
        destroyChromeTranslator();
      });
    }

    // --- Glossary & Character Drawer (V042-GLOS-01) ---
    const glossaryDrawerState = {
      open: false,
      activeTab: "terms",
      terms: [],
      chars: [],
      meta: null,
      termsDirty: false,
      profileTermsDirty: false,
      charsDirty: false,
      search: "",
      returnFocusEl: null,
      abortCtrl: null,
      busy: false,
    };

    function syncGlossaryDrawerDirtyUi() {
      const isDirty = Boolean(
        glossaryDrawerState.termsDirty ||
          glossaryDrawerState.profileTermsDirty ||
          glossaryDrawerState.charsDirty
      );
      state.glossaryDrawerDirty = isDirty;
      const badge = byId("glossary-drawer-dirty");
      if (badge) {
        badge.classList.toggle("hidden", !isDirty);
      }
    }

    function setGlossaryDrawerError(message) {
      const errEl = byId("glossary-drawer-error");
      if (!errEl) {
        return;
      }
      errEl.textContent = message || "";
      errEl.classList.toggle("hidden", !message);
    }

    function setGlossaryDrawerTab(tab) {
      const next = tab === "chars" ? "chars" : "terms";
      glossaryDrawerState.activeTab = next;
      const tabTerms = byId("tab-glossary-terms");
      const tabChars = byId("tab-glossary-chars");
      const panelTerms = byId("panel-glossary-terms");
      const panelChars = byId("panel-glossary-chars");
      if (tabTerms) {
        tabTerms.setAttribute("aria-selected", next === "terms" ? "true" : "false");
        tabTerms.setAttribute("tabindex", next === "terms" ? "0" : "-1");
        tabTerms.classList.toggle("is-active", next === "terms");
      }
      if (tabChars) {
        tabChars.setAttribute("aria-selected", next === "chars" ? "true" : "false");
        tabChars.setAttribute("tabindex", next === "chars" ? "0" : "-1");
        tabChars.classList.toggle("is-active", next === "chars");
      }
      if (panelTerms) {
        panelTerms.classList.toggle("hidden", next !== "terms");
      }
      if (panelChars) {
        panelChars.classList.toggle("hidden", next !== "chars");
      }
      renderGlossaryDrawerTables();
    }

    function renderGlossaryTermsTable() {
      const tbody = byId("glossary-terms-tbody");
      const emptyEl = byId("glossary-terms-empty");
      if (!tbody || typeof document.createElement !== "function") {
        return;
      }
      while (tbody.firstChild) {
        tbody.removeChild(tbody.firstChild);
      }
      const query = (glossaryDrawerState.search || "").trim().toLowerCase();
      let shown = 0;
      glossaryDrawerState.terms.forEach((entry, idx) => {
        const hay = `${entry.source || ""} ${entry.target || ""} ${entry.category || ""}`.toLowerCase();
        if (query && !hay.includes(query)) {
          return;
        }
        shown += 1;
        const tr = document.createElement("tr");

        const tdSrc = document.createElement("td");
        const inpSrc = document.createElement("input");
        inpSrc.type = "text";
        inpSrc.value = entry.source || "";
        inpSrc.setAttribute("aria-label", "Istilah sumber");
        inpSrc.addEventListener("input", () => {
          entry.source = inpSrc.value;
          entry.edited = true;
          glossaryDrawerState.termsDirty = true;
          syncGlossaryDrawerDirtyUi();
        });
        tdSrc.appendChild(inpSrc);

        const tdTgt = document.createElement("td");
        const inpTgt = document.createElement("input");
        inpTgt.type = "text";
        inpTgt.value = entry.target || "";
        inpTgt.setAttribute("aria-label", "Terjemahan target");
        inpTgt.addEventListener("input", () => {
          entry.target = inpTgt.value;
          entry.edited = true;
          glossaryDrawerState.termsDirty = true;
          syncGlossaryDrawerDirtyUi();
        });
        tdTgt.appendChild(inpTgt);

        const tdMode = document.createElement("td");
        const selMode = document.createElement("select");
        selMode.setAttribute("aria-label", "Mode istilah");
        [
          ["keep", "Biarkan (keep)"],
          ["translate", "Terjemahkan"],
        ].forEach(([val, label]) => {
          const opt = document.createElement("option");
          opt.value = val;
          opt.textContent = label;
          selMode.appendChild(opt);
        });
        selMode.value = entry.mode === "translate" ? "translate" : "keep";
        selMode.addEventListener("change", () => {
          entry.mode = selMode.value === "translate" ? "translate" : "keep";
          entry.edited = true;
          glossaryDrawerState.termsDirty = true;
          syncGlossaryDrawerDirtyUi();
        });
        tdMode.appendChild(selMode);

        const tdCat = document.createElement("td");
        const inpCat = document.createElement("input");
        inpCat.type = "text";
        inpCat.value = entry.category || "";
        inpCat.setAttribute("aria-label", "Kategori");
        inpCat.addEventListener("input", () => {
          entry.category = inpCat.value;
          entry.edited = true;
          glossaryDrawerState.termsDirty = true;
          syncGlossaryDrawerDirtyUi();
        });
        tdCat.appendChild(inpCat);

        const tdAct = document.createElement("td");
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-text-danger btn-compact";
        delBtn.textContent = "Hapus";
        delBtn.addEventListener("click", () => {
          const removed = glossaryDrawerState.terms[idx];
          glossaryDrawerState.terms.splice(idx, 1);
          glossaryDrawerState.termsDirty = true;
          if (removed && removed.origin === "profile") {
            glossaryDrawerState.profileTermsDirty = true;
          }
          syncGlossaryDrawerDirtyUi();
          renderGlossaryTermsTable();
        });
        tdAct.appendChild(delBtn);

        tr.appendChild(tdSrc);
        tr.appendChild(tdTgt);
        tr.appendChild(tdMode);
        tr.appendChild(tdCat);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
      if (emptyEl) {
        emptyEl.classList.toggle("hidden", shown > 0);
      }
    }

    function renderGlossaryCharsTable() {
      const tbody = byId("glossary-chars-tbody");
      const emptyEl = byId("glossary-chars-empty");
      if (!tbody || typeof document.createElement !== "function") {
        return;
      }
      while (tbody.firstChild) {
        tbody.removeChild(tbody.firstChild);
      }
      const query = (glossaryDrawerState.search || "").trim().toLowerCase();
      let shown = 0;
      glossaryDrawerState.chars.forEach((ch, idx) => {
        const hay = `${ch.speaker || ""} ${ch.self_pronoun || ""} ${ch.other_pronoun || ""} ${ch.tone || ""}`.toLowerCase();
        if (query && !hay.includes(query)) {
          return;
        }
        shown += 1;
        const tr = document.createElement("tr");

        const makeTextCell = (val, label, onChange) => {
          const td = document.createElement("td");
          const inp = document.createElement("input");
          inp.type = "text";
          inp.value = val || "";
          inp.setAttribute("aria-label", label);
          inp.addEventListener("input", () => {
            onChange(inp.value);
            glossaryDrawerState.charsDirty = true;
            syncGlossaryDrawerDirtyUi();
          });
          td.appendChild(inp);
          return td;
        };

        tr.appendChild(makeTextCell(ch.speaker, "Nama tokoh", (v) => { ch.speaker = v; }));
        tr.appendChild(makeTextCell(ch.self_pronoun, "Kata ganti diri", (v) => { ch.self_pronoun = v; }));
        tr.appendChild(makeTextCell(ch.other_pronoun, "Sapaan lawan", (v) => { ch.other_pronoun = v; }));
        tr.appendChild(makeTextCell(ch.tone, "Nada bicara", (v) => { ch.tone = v; }));

        const tdAct = document.createElement("td");
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-text-danger btn-compact";
        delBtn.textContent = "Hapus";
        delBtn.addEventListener("click", () => {
          glossaryDrawerState.chars.splice(idx, 1);
          glossaryDrawerState.charsDirty = true;
          syncGlossaryDrawerDirtyUi();
          renderGlossaryCharsTable();
        });
        tdAct.appendChild(delBtn);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
      if (emptyEl) {
        emptyEl.classList.toggle("hidden", shown > 0);
      }
    }

    let glossarySearchTimer = null;

    function renderGlossaryDrawerTables() {
      if (glossaryDrawerState.activeTab === "chars") {
        renderGlossaryCharsTable();
      } else {
        renderGlossaryTermsTable();
      }
    }

    async function closeGlossaryDrawer(force = false) {
      if (
        !force &&
        (glossaryDrawerState.termsDirty ||
          glossaryDrawerState.profileTermsDirty ||
          glossaryDrawerState.charsDirty)
      ) {
        const confirmed = await openConfirmModal({
          title: "Buang Perubahan Glosarium?",
          message: "Perubahan di Glosarium belum disimpan. Tutup dan buang perubahan?",
          confirmLabel: "Tutup & Buang",
          cancelLabel: "Batal",
          danger: true,
        });
        if (!confirmed) {
          return;
        }
      }
      if (glossaryDrawerState.abortCtrl && typeof glossaryDrawerState.abortCtrl.abort === "function") {
        glossaryDrawerState.abortCtrl.abort();
      }
      if (glossarySearchTimer !== null) {
        clearTimeout(glossarySearchTimer);
        glossarySearchTimer = null;
      }
      glossaryDrawerState.abortCtrl = null;
      glossaryDrawerState.open = false;
      glossaryDrawerIsOpen = false;
      glossaryDrawerState.termsDirty = false;
      glossaryDrawerState.profileTermsDirty = false;
      glossaryDrawerState.charsDirty = false;
      syncGlossaryDrawerDirtyUi();
      setGlossaryDrawerError("");
      const backdrop = byId("glossary-drawer-backdrop");
      const drawer = byId("glossary-drawer");
      if (backdrop) {
        backdrop.classList.remove("is-open");
        backdrop.classList.add("hidden");
      }
      if (drawer) {
        drawer.classList.remove("is-open");
        drawer.classList.add("hidden");
      }
      if (document.body && document.body.classList) {
        document.body.classList.remove("glossary-drawer-open");
      }
      syncBackgroundInert();
      const prev = glossaryDrawerState.returnFocusEl;
      glossaryDrawerState.returnFocusEl = null;
      if (prev && typeof prev.focus === "function") {
        prev.focus();
      }
    }

    async function openGlossaryDrawer(triggerEl) {
      const drawer = byId("glossary-drawer");
      const backdrop = byId("glossary-drawer-backdrop");
      if (!drawer || !backdrop) {
        return;
      }
      glossaryDrawerState.returnFocusEl = triggerEl || document.activeElement || null;
      glossaryDrawerState.open = true;
      glossaryDrawerIsOpen = true;
      glossaryDrawerState.termsDirty = false;
      glossaryDrawerState.profileTermsDirty = false;
      glossaryDrawerState.charsDirty = false;
      glossaryDrawerState.search = "";
      const searchEl = byId("glossary-drawer-search");
      if (searchEl) {
        searchEl.value = "";
      }
      setGlossaryDrawerError("");
      syncGlossaryDrawerDirtyUi();
      const noteEl = byId("glossary-drawer-context-note");
      if (noteEl) {
        const hasJobContext = Boolean(state.jobId);
        noteEl.classList.toggle("hidden", !hasJobContext);
      }
      backdrop.classList.remove("hidden");
      backdrop.classList.add("is-open");
      drawer.classList.remove("hidden");
      drawer.classList.add("is-open");
      if (document.body && document.body.classList) {
        document.body.classList.add("glossary-drawer-open");
      }
      syncBackgroundInert();
      if (typeof drawer.focus === "function") {
        drawer.focus();
      }
      setGlossaryDrawerTab(
        triggerEl && triggerEl.id === "btn-open-glossary-drawer-profile" ? "chars" : "terms"
      );

      if (glossaryDrawerState.abortCtrl && typeof glossaryDrawerState.abortCtrl.abort === "function") {
        glossaryDrawerState.abortCtrl.abort();
      }
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      glossaryDrawerState.abortCtrl = ctrl;
      const profileEl = byId("profile-yaml");
      const payload = {
        profile_yaml: profileEl && typeof profileEl.value === "string" ? profileEl.value : "",
        custom_glossary_yaml:
          state.customGlossaryYaml !== null ? state.customGlossaryYaml : "",
      };
      try {
        const opts = {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        };
        if (ctrl) {
          opts.signal = ctrl.signal;
        }
        const resp = await apiFetch("/api/glossary/parse", opts);
        const data = await resp.json();
        glossaryDrawerState.terms = Array.isArray(data.glossary)
          ? data.glossary.map((item) => Object.assign({ edited: false }, item))
          : [];
        glossaryDrawerState.chars = Array.isArray(data.characters)
          ? data.characters.map((ch) => Object.assign({}, ch))
          : [];
        glossaryDrawerState.meta = data.meta || null;
        if (data.meta && (data.meta.sfx_mode === "localize" || data.meta.sfx_mode === "keep" || data.meta.sfx_mode === "hybrid")) {
          state.sfxMode = data.meta.sfx_mode;
          const sfxEl = byId("select-sfx-mode");
          if (sfxEl) {
            sfxEl.value = state.sfxMode;
            syncCustomSelect(sfxEl);
          }
        }
        renderGlossaryDrawerTables();
      } catch (err) {
        if (err && err.name === "AbortError") {
          return;
        }
        setGlossaryDrawerError(
          (err && err.message) || "Gagal memuat data kamus & tokoh."
        );
      } finally {
        if (glossaryDrawerState.abortCtrl === ctrl) {
          glossaryDrawerState.abortCtrl = null;
        }
      }
    }

    async function applyGlossaryDrawer() {
      if (glossaryDrawerState.busy) {
        return;
      }
      if (
        !glossaryDrawerState.termsDirty &&
        !glossaryDrawerState.profileTermsDirty &&
        !glossaryDrawerState.charsDirty
      ) {
        await closeGlossaryDrawer(true);
        return;
      }
      if (glossaryDrawerState.termsDirty) {
        const seenSources = new Set();
        for (const item of glossaryDrawerState.terms) {
          const src = String(item.source || "").trim();
          if (!src) {
            setGlossaryDrawerError("Istilah sumber tidak boleh kosong.");
            return;
          }
          const key = src.toLowerCase();
          if (seenSources.has(key)) {
            setGlossaryDrawerError(`Istilah sumber duplikat ditemukan: "${src}".`);
            return;
          }
          seenSources.add(key);
        }
      }
      glossaryDrawerState.busy = true;
      setGlossaryDrawerError("");
      const applyBtn = byId("btn-glossary-drawer-apply");
      if (applyBtn) {
        applyBtn.disabled = true;
      }
      let termsSaved = false;
      try {
        if (glossaryDrawerState.termsDirty) {
          const resp = await apiFetch("/api/glossary/serialize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              target: "custom_glossary",
              base_yaml: state.customGlossaryYaml !== null ? state.customGlossaryYaml : "",
              glossary: glossaryDrawerState.terms.map((item) => ({
                source: String(item.source || ""),
                target: String(item.target || ""),
                mode: item.mode === "translate" ? "translate" : "keep",
                confidence: item.confidence || "high",
                category: String(item.category || ""),
                buckets: Array.isArray(item.buckets) ? item.buckets : [],
                origin: item.origin === "profile" ? "profile" : "custom",
                edited: Boolean(item.edited),
              })),
              dirty: true,
            }),
          });
          const data = await resp.json();
          if (data.changed) {
            state.customGlossaryYaml = data.yaml;
            state.customGlossaryError = false;
            const customCount = glossaryDrawerState.terms.filter(
              (item) => item.origin === "custom" || item.edited
            ).length;
            setCustomRulesUi("glossary", { badgeText: `${customCount} istilah` });
          }
          termsSaved = true;
          glossaryDrawerState.termsDirty = false;
          syncGlossaryDrawerDirtyUi();
        }
        if (glossaryDrawerState.charsDirty || glossaryDrawerState.profileTermsDirty) {
          const profileEl = byId("profile-yaml");
          const resp = await apiFetch("/api/glossary/serialize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              target: "profile",
              base_yaml: profileEl && typeof profileEl.value === "string" ? profileEl.value : "",
              glossary: glossaryDrawerState.terms
                .filter((item) => item.origin === "profile")
                .map((item) => ({
                  source: String(item.source || ""),
                  target: String(item.target || ""),
                  mode: item.mode === "translate" ? "translate" : "keep",
                  confidence: item.confidence || "high",
                  category: String(item.category || ""),
                  buckets: Array.isArray(item.buckets) ? item.buckets : [],
                  origin: "profile",
                  edited: Boolean(item.edited),
                })),
              characters: glossaryDrawerState.chars.map((ch) => ({
                speaker: String(ch.speaker || ""),
                self_pronoun: String(ch.self_pronoun || ""),
                other_pronoun: String(ch.other_pronoun || ""),
                tone: String(ch.tone || ""),
                casualness_tier: ch.casualness_tier || "tier_2_santai_natural",
                emotional_style_shifts: String(ch.emotional_style_shifts || ""),
                addressee_overrides: ch.addressee_overrides || {},
              })),
              meta: glossaryDrawerState.meta || null,
              dirty: true,
            }),
          });
          const data = await resp.json();
          if (data.changed && profileEl) {
            profileEl.value = data.yaml;
          }
          glossaryDrawerState.charsDirty = false;
          glossaryDrawerState.profileTermsDirty = false;
          syncGlossaryDrawerDirtyUi();
        }
        await closeGlossaryDrawer(true);
      } catch (err) {
        if (termsSaved) {
          showAlert(
            "Kamus istilah sudah tersimpan, tetapi aturan tokoh gagal disimpan.",
            "warning"
          );
          setGlossaryDrawerError(
            (err && err.message) || "Gagal menyimpan aturan tokoh."
          );
        } else {
          setGlossaryDrawerError(
            (err && err.message) || "Gagal menghubungi server saat menyimpan perubahan."
          );
        }
      } finally {
        glossaryDrawerState.busy = false;
        if (applyBtn) {
          applyBtn.disabled = false;
        }
      }
    }

    document.querySelectorAll(".btn-open-glossary-drawer").forEach((btn) => {
      btn.addEventListener("click", () => {
        openGlossaryDrawer(btn);
      });
    });
    const drawerBackdropEl = byId("glossary-drawer-backdrop");
    if (drawerBackdropEl) {
      drawerBackdropEl.addEventListener("click", () => closeGlossaryDrawer());
    }
    const drawerCloseBtn = byId("btn-glossary-drawer-close");
    if (drawerCloseBtn) {
      drawerCloseBtn.addEventListener("click", () => closeGlossaryDrawer());
    }
    const drawerCancelBtn = byId("btn-glossary-drawer-cancel");
    if (drawerCancelBtn) {
      drawerCancelBtn.addEventListener("click", () => closeGlossaryDrawer());
    }
    const drawerApplyBtn = byId("btn-glossary-drawer-apply");
    if (drawerApplyBtn) {
      drawerApplyBtn.addEventListener("click", () => {
        applyGlossaryDrawer();
      });
    }
    const drawerSearchEl = byId("glossary-drawer-search");
    if (drawerSearchEl) {
      drawerSearchEl.addEventListener("input", () => {
        glossaryDrawerState.search = drawerSearchEl.value || "";
        if (glossarySearchTimer !== null) {
          clearTimeout(glossarySearchTimer);
        }
        glossarySearchTimer = setTimeout(() => {
          glossarySearchTimer = null;
          renderGlossaryDrawerTables();
        }, 150);
      });
    }
    const drawerAddBtn = byId("btn-glossary-drawer-add");
    if (drawerAddBtn) {
      drawerAddBtn.addEventListener("click", () => {
        if (glossaryDrawerState.activeTab === "chars") {
          glossaryDrawerState.chars.push({
            speaker: "",
            self_pronoun: "aku",
            other_pronoun: "kamu",
            tone: "",
            casualness_tier: "tier_2_santai_natural",
            emotional_style_shifts: "",
            addressee_overrides: {},
          });
          glossaryDrawerState.charsDirty = true;
          syncGlossaryDrawerDirtyUi();
          renderGlossaryCharsTable();
        } else {
          glossaryDrawerState.terms.push({
            source: "",
            target: "",
            mode: "keep",
            confidence: "high",
            category: "Custom",
            buckets: [],
            origin: "custom",
            edited: true,
          });
          glossaryDrawerState.termsDirty = true;
          syncGlossaryDrawerDirtyUi();
          renderGlossaryTermsTable();
        }
      });
    }
    const tabTermsBtn = byId("tab-glossary-terms");
    const tabCharsBtn = byId("tab-glossary-chars");
    if (tabTermsBtn) {
      tabTermsBtn.addEventListener("click", () => setGlossaryDrawerTab("terms"));
      tabTermsBtn.addEventListener("keydown", (ev) => {
        if (ev && (ev.key === "ArrowRight" || ev.key === "ArrowLeft")) {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          setGlossaryDrawerTab("chars");
          if (tabCharsBtn && typeof tabCharsBtn.focus === "function") tabCharsBtn.focus();
        }
      });
    }
    if (tabCharsBtn) {
      tabCharsBtn.addEventListener("click", () => setGlossaryDrawerTab("chars"));
      tabCharsBtn.addEventListener("keydown", (ev) => {
        if (ev && (ev.key === "ArrowRight" || ev.key === "ArrowLeft")) {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          setGlossaryDrawerTab("terms");
          if (tabTermsBtn && typeof tabTermsBtn.focus === "function") tabTermsBtn.focus();
        }
      });
    }
    const confirmBackdropEl = byId("app-confirm-backdrop");
    if (confirmBackdropEl) {
      confirmBackdropEl.addEventListener("click", () => closeConfirmModal(false));
    }
    const confirmModalEl = byId("app-confirm-modal");
    if (confirmModalEl) {
      confirmModalEl.addEventListener("click", (ev) => {
        if (ev && ev.target === confirmModalEl) {
          closeConfirmModal(false);
        }
      });
    }
    const confirmCancelBtn = byId("btn-app-confirm-cancel");
    if (confirmCancelBtn) {
      confirmCancelBtn.addEventListener("click", () => closeConfirmModal(false));
    }
    const confirmOkBtn = byId("btn-app-confirm-ok");
    if (confirmOkBtn) {
      confirmOkBtn.addEventListener("click", () => closeConfirmModal(true));
    }

    function getVisibleFocusables(container) {
      if (!container || typeof container.querySelectorAll !== "function") {
        return [];
      }
      return Array.from(
        container.querySelectorAll("button, input, select, textarea, [tabindex]")
      ).filter((el) => {
        if (!el || el.disabled || el.getAttribute("tabindex") === "-1") {
          return false;
        }
        if (typeof el.closest === "function" && el.closest(".hidden")) {
          return false;
        }
        return true;
      });
    }

    if (document && typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (ev) => {
        if (!ev || ev.isComposing || ev.keyCode === 229) {
          return;
        }
        if (confirmModalOpen) {
          if (ev.key === "Escape") {
            if (typeof ev.preventDefault === "function") ev.preventDefault();
            if (typeof ev.stopPropagation === "function") ev.stopPropagation();
            closeConfirmModal(false);
            return;
          }
          if (ev.key === "Tab") {
            const modal = byId("app-confirm-modal");
            const focusables = getVisibleFocusables(modal);
            if (!focusables.length) {
              return;
            }
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            const active = document.activeElement;
            const inside = modal && typeof modal.contains === "function" ? modal.contains(active) : false;
            if (!inside || active === modal) {
              if (typeof ev.preventDefault === "function") ev.preventDefault();
              const target = ev.shiftKey ? last : first;
              if (typeof target.focus === "function") target.focus();
            } else if (ev.shiftKey && active === first) {
              if (typeof ev.preventDefault === "function") ev.preventDefault();
              if (typeof last.focus === "function") last.focus();
            } else if (!ev.shiftKey && active === last) {
              if (typeof ev.preventDefault === "function") ev.preventDefault();
              if (typeof first.focus === "function") first.focus();
            }
          }
          return;
        }
        if (!glossaryDrawerState.open) {
          return;
        }
        if (ev.key === "Escape") {
          if (openCustomSelectEntry) {
            return;
          }
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          closeGlossaryDrawer();
          return;
        }
        if (ev.key === "Tab") {
          const drawer = byId("glossary-drawer");
          const focusables = getVisibleFocusables(drawer);
          if (!focusables.length) {
            return;
          }
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          const active = document.activeElement;
          const inside = drawer && typeof drawer.contains === "function" ? drawer.contains(active) : false;
          if (!inside || active === drawer) {
            if (typeof ev.preventDefault === "function") ev.preventDefault();
            const target = ev.shiftKey ? last : first;
            if (typeof target.focus === "function") target.focus();
          } else if (ev.shiftKey && active === first) {
            if (typeof ev.preventDefault === "function") ev.preventDefault();
            if (typeof last.focus === "function") last.focus();
          } else if (!ev.shiftKey && active === last) {
            if (typeof ev.preventDefault === "function") ev.preventDefault();
            if (typeof first.focus === "function") first.focus();
          }
        }
      });
    }

    if (typeof window !== "undefined") {
      window.__LOKARPG_EDITOR_BRIDGE__ = {
        getJobId: () => state.jobId,
        getSourceLang: () => getEffectiveSourceLang(),
        getQaFlagLabels: () => Object.assign({}, getEffectiveQaLabels()),
        getExtraFlagLabels: () => Object.assign({}, getEffectiveExtraLabels()),
        getQaFlagSeverities: () => Object.assign({}, getEffectiveQaSeverities()),
        apiFetch,
        openConfirmModal,
        syncBackgroundInert,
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
        parseContentDispositionFilename,
        showAlert,
        syncCustomSelect,
      };
    }

    initChromeTranslatorSupport();
    applyUiLockState();
    restoreSession();
  });
})();
