(() => {
  "use strict";

  const TOKEN = typeof window.__LOCAL_TOKEN__ === "string" ? window.__LOCAL_TOKEN__ : "";
  const FALLBACK_PROVIDER_CATALOG = {
    gemini: {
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
      default_model: "deepseek-flash",
      hint: "Kualitas naratif EN->ID tinggi untuk dialog RPG panjang.",
      notice: "",
      models: [
        { id: "deepseek-flash", label: "deepseek-flash (Non-thinking)", note: "Cepat & ekonomis" },
        { id: "deepseek-v4-pro", label: "deepseek-v4-pro", note: "Naratif kualitas tinggi" },
      ],
    },
    groq: {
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
      default_model: "openrouter/free",
      hint: "Akses fleksibel ke model gratis (:free) maupun berbayar.",
      notice: "",
      models: [
        { id: "openrouter/free", label: "openrouter/free", note: "Router gratis otomatis" },
        { id: "google/gemma-4-26b-a4b-it:free", label: "google/gemma-4-26b-a4b-it:free", note: "Tier gratis" },
        { id: "google/gemma-4-31b-it:free", label: "google/gemma-4-31b-it:free", note: "Tier gratis" },
        { id: "tencent/hy4-flash:free", label: "tencent/hy4-flash:free", note: "Tier gratis" },
        { id: "deepseek/deepseek-v4-flash-0731", label: "deepseek/deepseek-v4-flash-0731", note: "DeepSeek v4 Flash" },
      ],
    },
    openai_compat: {
      default_model: "gpt-6-luna",
      hint: "OpenAI (gpt-6-luna / gpt-6.1-terra) atau endpoint /v1/chat/completions.",
      notice: "",
      models: [
        { id: "gpt-6-luna", label: "gpt-6-luna", note: "Cepat, reasoning=none" },
        { id: "gpt-6.1-terra", label: "gpt-6.1-terra", note: "Kualitas tinggi" },
      ],
    },
    mistral: {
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
      default_model: "gemma4:12b",
      hint: "100% offline di komputer sendiri tanpa API key.",
      notice: "",
      models: [
        { id: "gemma4:12b", label: "gemma4:12b", note: "Lokal 12B" },
        { id: "gemma4:e4b", label: "gemma4:e4b", note: "Lokal ringan" },
        { id: "gemma4:26b", label: "gemma4:26b", note: "Lokal 26B" },
        { id: "gemma4:31b", label: "gemma4:31b", note: "Lokal 31B" },
        { id: "qwen3:8b", label: "qwen3:8b", note: "Lokal 8B" },
        { id: "qwen3:14b", label: "qwen3:14b", note: "Lokal 14B" },
        { id: "sailor2", label: "sailor2", note: "Asia Tenggara" },
        { id: "translategemma:12b", label: "translategemma:12b", note: "Stage 2 khusus terjemah" },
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
    freeRegister: "santai",
    mode: "free",
    persistMode: "session",
    sseController: null,
    isScanning: false,
    isStartingJob: false,
    scanAbortController: null,
    providerCatalog: FALLBACK_PROVIDER_CATALOG,
  };

  function formatNumber(val) {
    const num = Number(val || 0);
    return Number.isFinite(num) ? num.toLocaleString("id-ID") : "0";
  }

  function persistSessionState() {
    try {
      window.sessionStorage.setItem(
        "rpgmv_id_session",
        JSON.stringify({ scanId: state.scanId, jobId: state.jobId })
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
    byId("live-stage-title").textContent = "Sedang Menerjemahkan";
    byId("live-stage-desc").textContent =
      "Berjalan di latar belakang. Anda aman menyegarkan halaman atau membuka tab lain.";
    byId("job-progress").value = 0;
    byId("live-progress-pct").textContent = "0%";
    byId("live-status-label").textContent = "Menunggu...";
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
    byId("status-connection").textContent = "Siap";
    byId("btn-job-pause").classList.remove("hidden");
    byId("btn-job-resume").classList.add("hidden");
    const cancelBtn = byId("btn-job-cancel");
    cancelBtn.classList.remove("hidden");
    cancelBtn.disabled = false;
  }

  const bc =
    typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("rpgmv-id-sync") : null;

  const byId = (id) => document.getElementById(id);

  function localizeErrorMessage(message) {
    const msg = String(message || "");
    const keyMatch = msg.match(/^Missing API key credentials for provider '([^']+)'/);
    if (keyMatch) {
      return `API key untuk provider '${keyMatch[1]}' belum diisi. Simpan API key terlebih dahulu di panel Kredensial.`;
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
    return msg;
  }

  function showAlert(message, kind = "error") {
    const box = byId("global-alert");
    const txt = byId("global-alert-text");
    txt.textContent = kind === "error" ? localizeErrorMessage(message) : String(message || "");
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

  function apiHeaders(extra = {}) {
    return Object.assign({ "X-Local-Token": TOKEN }, extra);
  }

  async function apiFetch(url, options = {}) {
    const opts = Object.assign({}, options);
    opts.headers = apiHeaders(options.headers || {});
    const resp = await fetch(url, opts);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = await resp.json();
        if (body && typeof body.detail === "string") {
          detail = body.detail;
        }
      } catch (_err) {
        // Keep status message if response is non-JSON.
      }
      throw new Error(detail);
    }
    return resp;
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
      btn.disabled = num > state.maxStep;
    });
    if (stepNum === 2 && state.mode === "ai") {
      refreshEstimate();
    }
  }

  function setBusy(btn, busy) {
    if (btn) {
      btn.disabled = busy;
    }
  }

  function updateInstallGuide(engine) {
    const guide = byId("install-guide-box");
    if (!guide) {
      return;
    }
    if (engine === "mz") {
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
    byId("scan-game-title").textContent = summary.game_title || "Proyek RPG Maker MV/MZ";
    const engineBadge = byId("scan-engine-badge");
    if (engineBadge) {
      engineBadge.textContent =
        summary.engine_display_name || (state.engine === "mz" ? "RPG Maker MZ" : "RPG Maker MV");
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
      compactTotal.textContent = `${formatNumber(summary.translatable_units)} unit`;
    }
    const compactBreakdown = byId("scan-compact-breakdown");
    if (compactBreakdown) {
      compactBreakdown.textContent = `(${formatNumber(summary.dialogue_blocks)} dialog · ${formatNumber(summary.choice_groups)} pilihan · ${formatNumber(mapCount)} map · ${formatNumber(plugins.length)} plugin)`;
    }
    const detailsSummary = byId("scan-details-summary");
    if (detailsSummary) {
      detailsSummary.textContent = `Lihat rincian scan, statistik unit & ${formatNumber(plugins.length)} plugin aktif`;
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
        noteParts.push(`${formatNumber(encAssets)} aset terenkripsi (${extLabel}) dideteksi read-only`);
      }
      if (state.engine === "mz" || speakerUnits > 0) {
        noteParts.push(`speakerName 101[4]: ${formatNumber(speakerUnits)} unit`);
      }
      if (state.engine === "mz" || mzSkipped > 0) {
        noteParts.push(`plugin command 357 dilewati: ${formatNumber(mzSkipped)}`);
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

    updateInstallGuide(state.engine);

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
    byId("ai-cost-tokens").textContent = `${est.input_tokens || 0} token input`;
    byId("ai-cost-note").textContent =
      est.provider === "ollama"
        ? "Lokal 100% gratis (tanpa biaya API)"
        : `Estimasi (${est.tokenizer_backend || "heuristic"})`;
  }

  async function refreshEstimate() {
    if (!state.scanId) {
      return;
    }
    const provider = byId("ai-provider").value;
    const model = byId("ai-model").value.trim() || null;
    try {
      const resp = await apiFetch("/api/estimate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scan_id: state.scanId, provider, model }),
      });
      renderCost(await resp.json());
    } catch (err) {
      showAlert(err.message);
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
      const resp = await apiFetch("/api/credentials");
      const all = await resp.json();
      const st = all[provider];
      const badge = byId("cred-status-badge");
      if (st && st.configured) {
        badge.textContent = `Tersimpan (${st.source})`;
        badge.classList.remove("badge-muted", "status-tag-muted");
      } else {
        badge.textContent = "Belum dikonfigurasi";
        badge.classList.add("badge-muted", "status-tag-muted");
      }
    } catch (_err) {
      // Ignore transient startup checks before interaction.
    }
  }

  function setMode(mode) {
    state.mode = mode;
    const isFree = mode === "free";
    byId("tab-mode-free").setAttribute("aria-pressed", isFree ? "true" : "false");
    byId("tab-mode-free").setAttribute("aria-selected", isFree ? "true" : "false");
    byId("tab-mode-ai").setAttribute("aria-pressed", isFree ? "false" : "true");
    byId("tab-mode-ai").setAttribute("aria-selected", isFree ? "false" : "true");
    byId("panel-mode-free").classList.toggle("hidden", !isFree);
    byId("panel-mode-ai").classList.toggle("hidden", isFree);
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

    const buildPhases = ["finalizing", "layout", "qa", "packaging", "exporting"];
    const isBuildPhase = snap.status === "running" && buildPhases.includes(snap.phase || "");
    const phaseText = typeof snap.phase_detail === "string" ? snap.phase_detail.trim() : "";

    byId("job-progress").value = pct;
    byId("live-progress-pct").textContent = `${pct}%`;
    byId("live-status-label").textContent =
      isBuildPhase && phaseText ? phaseText : `Status: ${snap.status.toUpperCase()}`;
    const phaseDetailEl = byId("live-phase-detail");
    if (phaseDetailEl) {
      const showPhaseDetail =
        Boolean(phaseText) &&
        !isBuildPhase &&
        (snap.status === "running" || snap.status === "queued");
      phaseDetailEl.textContent = showPhaseDetail ? phaseText : "";
      phaseDetailEl.classList.toggle("hidden", !showPhaseDetail);
    }
    byId("live-current-file").textContent = snap.current_file || "-";
    byId("live-completed").textContent = `${formatNumber(done)} / ${formatNumber(total)}`;
    byId("live-translated").textContent = formatNumber(snap.translated_units || 0);
    byId("live-cache-hits").textContent = formatNumber(snap.cache_hits || 0);
    byId("live-retries").textContent = formatNumber(snap.retries || 0);
    byId("live-quarantined").textContent = formatNumber(snap.quarantined_units || 0);
    byId("live-skipped").textContent = formatNumber(snap.skipped_units || 0);

    const isPaused = snap.status === "paused";
    const isTerminal = ["completed", "cancelled", "failed"].includes(snap.status);
    const stageTitles = {
      completed: "Terjemahan Selesai",
      cancelled: "Terjemahan Dibatalkan",
      failed: "Terjemahan Gagal",
    };
    const stageDescs = {
      completed: "Proses penerjemahan selesai. Lanjutkan ke tahap Hasil untuk mengunduh patch.",
      cancelled: "Penerjemahan dihentikan sebelum selesai.",
      failed: "Terjadi kendala saat menerjemahkan. Periksa pesan peringatan di atas.",
      paused: "Penerjemahan dijeda. Klik Lanjutkan saat Anda siap meneruskan.",
    };
    byId("live-stage-title").textContent = isBuildPhase
      ? "Menyusun Patch & Laporan"
      : stageTitles[snap.status] || "Sedang Menerjemahkan";
    byId("live-stage-desc").textContent = isBuildPhase
      ? "Terjemahan unit selesai. Sedang menyusun layout, memvalidasi JSON, dan mengemas arsip patch."
      : stageDescs[snap.status] ||
        "Berjalan di latar belakang. Anda aman menyegarkan halaman atau membuka tab lain.";
    byId("btn-job-pause").classList.toggle("hidden", isPaused || isTerminal || isBuildPhase);
    byId("btn-job-resume").classList.toggle("hidden", !isPaused);
    const cancelBtn = byId("btn-job-cancel");
    cancelBtn.classList.toggle("hidden", isTerminal);
    cancelBtn.disabled = isTerminal;

    if (snap.status === "failed" && snap.error) {
      showAlert(`Penerjemahan gagal: ${snap.error}`);
    } else if (snap.status === "paused" && snap.error) {
      showAlert(snap.error);
    }
    if (snap.status === "completed") {
      state.maxStep = 4;
      loadJobSummary(snap.job_id);
    }
  }

  async function loadJobSummary(jobId) {
    try {
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/summary`);
      const data = await resp.json();
      const cov = data.coverage;
      byId("cov-percent").textContent = `${cov.translated_percent}%`;
      byId("cov-units").textContent = `${cov.translated_units} / ${cov.total_units}`;
      byId("cov-qa-flags").textContent = String(cov.qa_flagged_count);
      byId("cov-quarantined").textContent = String(cov.quarantined_count);
      byId("cov-mapinfos").textContent = cov.mapinfos_untouched ? "Ya (Utuh)" : "Dimodifikasi";
      byId("cov-logic").textContent = String(cov.untouched_logic_total);
      updateInstallGuide(cov.engine || state.engine || "mv");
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
      const flaggedRows = [
        ...(cov.quarantined_items || []).map((q) => ({
          file: q.file_name,
          location: q.location,
          reason: `Karantina: ${q.reason}`,
          text: "-",
        })),
        ...(data.qa_flagged_items || []).map((f) => ({
          file: f.file_name,
          location: f.location,
          reason: (f.flags || []).join(", "),
          text: f.translation_id,
        })),
      ];
      if (flaggedRows.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 4;
        td.textContent = "Tidak ada baris karantina atau peringatan QA.";
        tr.appendChild(td);
        qaBody.appendChild(tr);
      } else {
        flaggedRows.forEach((row) => {
          const tr = document.createElement("tr");
          [row.file, row.location, row.reason, row.text].forEach((val) => {
            const td = document.createElement("td");
            td.textContent = val || "-";
            tr.appendChild(td);
          });
          qaBody.appendChild(tr);
        });
      }

      const prevBody = byId("tbody-preview");
      prevBody.replaceChildren();
      (data.preview_samples || []).forEach((item) => {
        const tr = document.createElement("tr");
        const c1 = document.createElement("td");
        c1.textContent = `${item.speaker} (${item.bucket})`;
        const c2 = document.createElement("td");
        c2.textContent = item.source_en;
        const c3 = document.createElement("td");
        c3.textContent = item.translation_id;
        tr.append(c1, c2, c3);
        prevBody.appendChild(tr);
      });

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
    byId("status-connection").textContent = "Terhubung SSE";

    const scheduleReconnect = () => {
      byId("status-connection").textContent = "Menyambung ulang...";
      setTimeout(() => {
        const isTerminal = ["completed", "cancelled", "failed"].includes(state.jobStatus);
        if (!ctrl.signal.aborted && state.jobId === jobId && !isTerminal) {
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

  async function startJob(mode) {
    if (!state.scanId) {
      showAlert("Lakukan Scan Folder atau ZIP terlebih dahulu.");
      return;
    }
    hideAlert();
    const body = { scan_id: state.scanId, mode };
    if (mode === "free") {
      body.register = state.freeRegister;
    } else {
      body.provider = byId("ai-provider").value;
      body.model = byId("ai-model").value.trim() || null;
      body.base_url = getAiBaseUrl(body.provider);
      const yamlText = byId("profile-yaml").value.trim();
      if (yamlText) {
        body.profile_yaml = yamlText;
      }
    }

    const resp = await apiFetch("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const snap = await resp.json();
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
  }

  async function downloadArtifact(kind) {
    if (!state.jobId) {
      return;
    }
    try {
      const resp = await apiFetch(
        `/api/jobs/${encodeURIComponent(state.jobId)}/download/${encodeURIComponent(kind)}`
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

  function applyProviderPresets(provider) {
    const info =
      state.providerCatalog[provider] || FALLBACK_PROVIDER_CATALOG[provider] || {
        default_model: "",
        hint: "",
        notice: "",
        models: [],
      };
    const presetSel = byId("ai-model-preset");
    const modelInput = byId("ai-model");
    if (presetSel) {
      presetSel.replaceChildren();
      (info.models || []).forEach((item) => {
        const opt = document.createElement("option");
        opt.value = item.id;
        opt.textContent = item.note ? `${item.label} (${item.note})` : item.label;
        presetSel.appendChild(opt);
      });
      const customOpt = document.createElement("option");
      customOpt.value = "__custom__";
      customOpt.textContent = "Custom Model ID...";
      presetSel.appendChild(customOpt);
      presetSel.value = info.default_model || "__custom__";
    }
    if (modelInput) {
      modelInput.value = info.default_model || "";
      modelInput.classList.toggle("hidden", presetSel && presetSel.value !== "__custom__");
    }
    byId("ai-model-hint").textContent = info.hint || "";
    const noticeEl = byId("ai-provider-notice");
    if (noticeEl) {
      const noticeText = info.notice || "";
      noticeEl.textContent = noticeText;
      noticeEl.classList.toggle("hidden", !noticeText);
    }
  }

  async function loadProviderCatalog() {
    try {
      const resp = await apiFetch("/api/providers");
      const data = await resp.json();
      if (data && data.providers) {
        state.providerCatalog = data.providers;
        applyProviderPresets(byId("ai-provider").value);
      }
    } catch (_err) {
      // Keep bundled fallback catalog if startup fetch fails.
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    applyProviderPresets(byId("ai-provider").value);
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
        scanLabel.textContent = active ? "Memindai…" : "Scan Folder";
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
      if (state.isScanning) {
        return;
      }
      hideAlert();
      state.isScanning = true;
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
      if (state.isScanning) {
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
      if (state.isScanning) {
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
      if (state.isScanning) {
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
        goToStep(1);
        const pathInput = byId("input-project-path");
        if (pathInput) {
          pathInput.focus();
        }
      });
    }
    byId("tab-mode-free").addEventListener("click", () => setMode("free"));
    byId("tab-mode-ai").addEventListener("click", () => {
      setMode("ai");
      refreshCredentials();
      refreshEstimate();
    });

    document.querySelectorAll(".free-register-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.freeRegister = btn.dataset.register || "santai";
        document.querySelectorAll(".free-register-pill").forEach((p) => {
          p.setAttribute("aria-pressed", p === btn ? "true" : "false");
        });
      });
    });

    document.querySelectorAll(".persist-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.persistMode = btn.dataset.persist || "session";
        document.querySelectorAll(".persist-pill").forEach((p) => {
          p.setAttribute("aria-pressed", p === btn ? "true" : "false");
        });
      });
    });

    byId("ai-provider").addEventListener("change", () => {
      const prov = byId("ai-provider").value;
      applyProviderPresets(prov);
      refreshCredentials();
      refreshEstimate();
    });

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
      });
    }

    byId("ai-model").addEventListener("change", refreshEstimate);

    byId("btn-save-cred").addEventListener("click", async () => {
      hideAlert();
      const provider = byId("ai-provider").value;
      const key = byId("ai-api-key").value.trim();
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
        byId("ai-api-key").value = "";
        await refreshCredentials();
        showAlert("API key tersimpan aman.", "info");
      } catch (err) {
        showAlert(err.message);
      }
    });

    byId("btn-delete-cred").addEventListener("click", async () => {
      hideAlert();
      const provider = byId("ai-provider").value;
      try {
        await apiFetch(`/api/credentials/${encodeURIComponent(provider)}`, {
          method: "DELETE",
        });
        await refreshCredentials();
        showAlert("Kredensial dihapus.", "info");
      } catch (err) {
        showAlert(err.message);
      }
    });

    byId("btn-run-profiler").addEventListener("click", async () => {
      if (!state.scanId) {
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
      const configs = [
        {
          key: "free",
          btnId: "btn-start-free",
          labelId: "btn-start-free-label",
          idle: "Mulai Terjemahkan",
        },
        {
          key: "ai",
          btnId: "btn-start-ai",
          labelId: "btn-start-ai-label",
          idle: "Mulai Terjemahkan dengan AI",
        },
      ];
      configs.forEach((cfg) => {
        const btn = byId(cfg.btnId);
        const label = byId(cfg.labelId);
        const spinner = btn ? btn.querySelector(".btn-spinner") : null;
        const isTarget = active && cfg.key === mode;
        if (btn) {
          if (active) {
            btn.setAttribute("aria-disabled", "true");
          } else {
            btn.removeAttribute("aria-disabled");
          }
        }
        if (spinner) {
          spinner.classList.toggle("hidden", !isTarget);
        }
        if (label) {
          label.textContent = isTarget ? "Menyiapkan terjemahan…" : cfg.idle;
        }
      });
    }

    async function handleStartJobClick(mode) {
      if (state.isStartingJob) {
        return;
      }
      state.isStartingJob = true;
      setStartJobLoadingUi(mode, true);
      try {
        await startJob(mode);
      } catch (err) {
        showAlert(err.message);
      } finally {
        setStartJobLoadingUi(mode, false);
        state.isStartingJob = false;
      }
    }

    byId("btn-start-free").addEventListener("click", () => handleStartJobClick("free"));
    byId("btn-start-ai").addEventListener("click", () => handleStartJobClick("ai"));

    byId("btn-job-pause").addEventListener("click", async () => {
      if (!state.jobId) {
        return;
      }
      try {
        await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/pause`, { method: "POST" });
      } catch (err) {
        showAlert(err.message);
      }
    });

    byId("btn-job-resume").addEventListener("click", async () => {
      if (!state.jobId) {
        return;
      }
      try {
        await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/resume`, { method: "POST" });
      } catch (err) {
        showAlert(err.message);
      }
    });

    byId("btn-job-cancel").addEventListener("click", async () => {
      if (!state.jobId) {
        return;
      }
      try {
        await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}/cancel`, { method: "POST" });
      } catch (err) {
        showAlert(err.message);
      }
    });

    document.querySelectorAll(".btn-download").forEach((btn) => {
      btn.addEventListener("click", () => downloadArtifact(btn.dataset.artifact));
    });

    byId("btn-import-xlsx").addEventListener("click", async () => {
      if (!state.jobId) {
        return;
      }
      hideAlert();
      const input = byId("input-import-xlsx");
      const file = input.files && input.files[0];
      if (!file) {
        showAlert("Pilih file review.xlsx yang sudah disunting terlebih dahulu.");
        return;
      }
      const btn = byId("btn-import-xlsx");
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
            `Berhasil memperbarui ${data.imported_rows} baris suntingan manusia. Silakan unduh ulang patch.`,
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
        setBusy(btn, false);
      }
    });

    async function attachJob(jobId) {
      const resp = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      const snap = await resp.json();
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
      applyJobSnapshot(snap);
      goToStep(snap.status === "completed" ? 4 : 3);
      if (["completed", "cancelled", "failed"].includes(snap.status)) {
        byId("status-connection").textContent = "Selesai";
      } else {
        connectJobStream(snap.job_id);
      }
    }

    async function restoreSession() {
      const saved = loadSessionState();
      if (saved && saved.jobId) {
        try {
          await attachJob(saved.jobId);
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
        const active = jobs.find((j) => ["queued", "running", "paused"].includes(j.status));
        if (active) {
          await attachJob(active.job_id);
        }
      } catch (_err) {
        // Fresh server session with no active jobs.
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
      try {
        const resp = await apiFetch(`/api/jobs/${encodeURIComponent(state.jobId)}`);
        const snap = await resp.json();
        applyJobSnapshot(snap);
        if (!["completed", "cancelled", "failed"].includes(snap.status)) {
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

    restoreSession();
  });
})();
