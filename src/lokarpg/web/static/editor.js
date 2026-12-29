(() => {
  "use strict";

  const PAGE_LIMIT = 100;
  const STATUS_LABELS = {
    edited: "Diedit",
    flagged: "Perlu Cek",
    quarantined: "Karantina",
    translated: "Terjemahan",
    unchanged: "Belum Berubah",
  };
  const STATUS_CLASS = {
    edited: "status-tag",
    flagged: "status-tag status-tag-warn",
    quarantined: "status-tag status-tag-danger",
    translated: "status-tag status-tag-muted",
    unchanged: "status-tag status-tag-muted",
  };
  const EDITOR_FLAG_LABELS = {
    editor_line_overflow: "Melebihi batas baris",
    editor_double_space: "Spasi ganda / berlebih",
    editor_unbalanced_brackets: "Kurung / kutip tak seimbang",
  };
  const EDITOR_FLAG_SEVERITY = {
    editor_line_overflow: "medium",
    editor_unbalanced_brackets: "medium",
    editor_double_space: "low",
  };
  const SEVERITY_RANK = { high: 3, medium: 2, low: 1 };
  const SEVERITY_BADGE_CLASS = {
    high: "is-danger",
    medium: "is-warn",
    low: "is-info",
  };

  const editorState = {
    isOpen: false,
    isLoading: false,
    isSaving: false,
    jobId: null,
    file: null,
    fileQuery: "",
    status: "all",
    flag: "",
    q: "",
    limit: PAGE_LIMIT,
    offset: 0,
    totalFiltered: 0,
    units: [],
    files: [],
    summary: null,
    qaFlagCounts: {},
    qaHighCount: null,
    qaMediumCount: null,
    qaLowCount: null,
    artifactsDirty: false,
    canUndoBatch: false,
    activeUnitId: null,
    lastRebuiltSummary: null,
    searchTimer: null,
    replacePreviewReady: false,
    replacePreviewSnapshot: null,
    replacePreviewHash: null,
    isBatchBusy: false,
    isPreviewingReplace: false,
    isComposing: false,
  };

  let activeLoadController = null;
  let activeLoadSeq = 0;
  let activeComposingUnitId = null;
  let virtualizerInstance = null;
  let virtualUnmount = null;
  let isRenderingVirtual = false;
  let wysiwygReturnFocus = null;
  let wysiwygReturnUnitId = null;
  const VIRTUAL_THRESHOLD = 30;
  const ESTIMATED_ROW_HEIGHT = 132;
  const SVG_NS = ["http:", "", "www.w3.org", "2000", "svg"].join("/");
  let summaryRefreshSeq = 0;
  let saveSeq = 0;
  let activeSaveController = null;
  let replacePreviewSeq = 0;
  let replacePreviewController = null;
  let replaceApplySeq = 0;
  let batchOpSeq = 0;
  let skippedRequestSeq = 0;
  let activeSkippedController = null;
  let resetConfirmReturnFocus = null;

  const byId = (id) =>
    typeof document !== "undefined" && typeof document.getElementById === "function"
      ? document.getElementById(id)
      : null;

  function getBridge() {
    return typeof window !== "undefined" && window.__LOKARPG_EDITOR_BRIDGE__
      ? window.__LOKARPG_EDITOR_BRIDGE__
      : null;
  }

  function syncCustomSelectEl(selectEl) {
    const bridge = getBridge();
    if (selectEl && bridge && typeof bridge.syncCustomSelect === "function") {
      bridge.syncCustomSelect(selectEl);
    }
  }

  function getFlagLabels() {
    const bridge = getBridge();
    const shared =
      bridge && typeof bridge.getQaFlagLabels === "function" ? bridge.getQaFlagLabels() : null;
    const extra =
      bridge && typeof bridge.getExtraFlagLabels === "function"
        ? bridge.getExtraFlagLabels()
        : null;
    if ((shared && typeof shared === "object") || (extra && typeof extra === "object")) {
      return Object.assign({}, extra || {}, shared || {}, EDITOR_FLAG_LABELS);
    }
    return EDITOR_FLAG_LABELS;
  }

  function getFlagSeverities() {
    const bridge = getBridge();
    const shared =
      bridge && typeof bridge.getQaFlagSeverities === "function"
        ? bridge.getQaFlagSeverities()
        : null;
    if (shared && typeof shared === "object") {
      return Object.assign({}, shared, EDITOR_FLAG_SEVERITY);
    }
    return EDITOR_FLAG_SEVERITY;
  }

  function getFlagSeverity(flagCode) {
    const key = String(flagCode || "").trim();
    const sevs = getFlagSeverities();
    if (key && Object.prototype.hasOwnProperty.call(sevs, key)) {
      return sevs[key];
    }
    return "high";
  }

  function classifyUnitSeverity(unit) {
    if (unit && unit.status === "quarantined") {
      return "high";
    }
    if (unit && (unit.severity === "high" || unit.severity === "medium" || unit.severity === "low")) {
      return unit.severity;
    }
    const flags = unit && Array.isArray(unit.qa_flags) ? unit.qa_flags : [];
    if (flags.length === 0) {
      return "high";
    }
    let best = "low";
    for (let i = 0; i < flags.length; i += 1) {
      const sev = getFlagSeverity(flags[i]);
      if ((SEVERITY_RANK[sev] || 3) > (SEVERITY_RANK[best] || 0)) {
        best = sev;
      }
      if (best === "high") {
        return "high";
      }
    }
    return best;
  }

  function formatFlagLabel(flagCode) {
    const key = String(flagCode || "");
    const labels = getFlagLabels();
    if (Object.prototype.hasOwnProperty.call(labels, key)) {
      return labels[key];
    }
    const cleaned = key.replace(/^(qa|editor)_/, "").replace(/_/g, " ").trim();
    if (!cleaned) {
      return "Catatan kualitas";
    }
    return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
  }

  function formatWarningItem(rawWarning) {
    const text = String(rawWarning || "");
    const sepIdx = text.indexOf(": ");
    const code = sepIdx > 0 ? text.slice(0, sepIdx) : text;
    const labels = getFlagLabels();
    if (Object.prototype.hasOwnProperty.call(labels, code)) {
      return labels[code];
    }
    if (sepIdx > 0) {
      return formatFlagLabel(code);
    }
    return text;
  }

  function setLoadingIndicator(isLoading) {
    const loadingEl = byId("editor-loading");
    if (loadingEl) {
      loadingEl.hidden = !isLoading;
    }
    const listEl = byId("editor-unit-list");
    if (listEl && listEl.classList) {
      listEl.classList.toggle("is-loading", Boolean(isLoading));
    }
  }

  function showFeedback(message, kind = "info") {
    const box = byId("editor-feedback");
    if (!box) {
      return;
    }
    if (!message) {
      box.textContent = "";
      box.classList.add("hidden");
      box.classList.remove("is-warn", "is-danger");
      return;
    }
    box.textContent = String(message);
    box.classList.remove("hidden", "is-warn", "is-danger");
    if (kind === "warn") {
      box.classList.add("is-warn");
    } else if (kind === "error") {
      box.classList.add("is-danger");
    }
  }

  function updateDirtyBadge() {
    const badge = byId("editor-dirty-badge");
    if (!badge) {
      return;
    }
    badge.classList.remove("status-tag-warn");
    if (editorState.artifactsDirty) {
      badge.textContent = "Perubahan belum di-build";
      badge.classList.add("status-tag-warn");
    } else {
      badge.textContent = "Tersimpan";
    }
  }

  function updateToolbarControls() {
    const busy = editorState.isLoading || editorState.isBatchBusy || editorState.isSaving;
    const undoBtn = byId("btn-editor-undo");
    if (undoBtn) {
      undoBtn.disabled = !editorState.canUndoBatch || busy;
    }
    const resetBtn = byId("btn-editor-reset-scope");
    if (resetBtn) {
      resetBtn.textContent = editorState.file ? "Reset File" : "Reset Semua";
      resetBtn.disabled = busy;
    }
    const resetYes = byId("btn-editor-reset-confirm-yes");
    if (resetYes) {
      resetYes.disabled = editorState.isBatchBusy || editorState.isSaving;
    }
    const resetNo = byId("btn-editor-reset-confirm-no");
    if (resetNo) {
      resetNo.disabled = editorState.isBatchBusy || editorState.isSaving;
    }
    const repPreviewBtn = byId("btn-editor-replace-preview");
    if (repPreviewBtn) {
      repPreviewBtn.disabled =
        editorState.isBatchBusy || editorState.isSaving || editorState.isPreviewingReplace;
    }
    const repApplyBtn = byId("btn-editor-replace-apply");
    if (repApplyBtn) {
      repApplyBtn.disabled =
        !editorState.replacePreviewReady ||
        editorState.isBatchBusy ||
        editorState.isSaving ||
        editorState.isPreviewingReplace;
    }
    document.querySelectorAll(".editor-status-pill").forEach((btn) => {
      const st = btn.dataset ? btn.dataset.status : "";
      btn.setAttribute("aria-pressed", st === editorState.status ? "true" : "false");
    });
    updateFlagTriagePills();
    updateDirtyBadge();
  }

  function updateFlagTriagePills() {
    const highBtn = byId("btn-editor-flag-high");
    const medBtn = byId("btn-editor-flag-medium");
    const lowBtn = byId("btn-editor-flag-low");
    if (highBtn) {
      highBtn.setAttribute("aria-pressed", editorState.flag === "__high__" ? "true" : "false");
      highBtn.textContent =
        typeof editorState.qaHighCount === "number"
          ? `Tinggi (${editorState.qaHighCount})`
          : "Tinggi";
    }
    if (medBtn) {
      medBtn.setAttribute("aria-pressed", editorState.flag === "__medium__" ? "true" : "false");
      medBtn.textContent =
        typeof editorState.qaMediumCount === "number"
          ? `Sedang (${editorState.qaMediumCount})`
          : "Sedang";
    }
    if (lowBtn) {
      lowBtn.setAttribute("aria-pressed", editorState.flag === "__low__" ? "true" : "false");
      lowBtn.textContent =
        typeof editorState.qaLowCount === "number"
          ? `Rendah (${editorState.qaLowCount})`
          : "Rendah";
    }
  }

  function formatFileLabel(fileItem) {
    const stem = String(fileItem.file_name || "").replace(/\.json$/i, "");
    if (fileItem.display_name) {
      return `${stem} · ${fileItem.display_name}`;
    }
    return stem || fileItem.file_name;
  }

  function renderFileSidebar() {
    const listEl = byId("editor-file-list");
    if (!listEl) {
      return;
    }
    const nodes = [];
    const sum = editorState.summary || {
      total: 0,
      translated: 0,
      edited: 0,
      flagged: 0,
      quarantined: 0,
    };

    const buildFileItem = (opts) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "editor-file-item";
      btn.setAttribute("role", "option");
      const isSelected = opts.fileName === editorState.file;
      btn.setAttribute("aria-selected", isSelected ? "true" : "false");
      btn.setAttribute("tabindex", isSelected ? "0" : "-1");
      if (isSelected) {
        btn.classList.add("is-active");
      }

      const head = document.createElement("div");
      head.className = "editor-file-head";
      const nameSpan = document.createElement("span");
      nameSpan.className = "editor-file-name";
      nameSpan.textContent = opts.label;
      nameSpan.title = opts.title || opts.label;
      const ratioSpan = document.createElement("span");
      ratioSpan.className = "editor-file-ratio tabular";
      ratioSpan.textContent = `${opts.translated}/${opts.total}`;
      head.append(nameSpan, ratioSpan);

      const prog = document.createElement("progress");
      prog.className = "editor-file-progress";
      prog.value = opts.translated;
      prog.max = Math.max(1, opts.total);

      btn.append(head, prog);

      if (opts.edited > 0 || opts.flagged > 0 || opts.quarantined > 0) {
        const meta = document.createElement("div");
        meta.className = "editor-file-badges";
        if (opts.edited > 0) {
          const b = document.createElement("span");
          b.className = "editor-mini-badge is-ok";
          b.textContent = `${opts.edited} edit`;
          meta.appendChild(b);
        }
        if (opts.flagged > 0) {
          const b = document.createElement("span");
          b.className = "editor-mini-badge is-warn";
          b.textContent = `${opts.flagged} catatan`;
          meta.appendChild(b);
        }
        if (opts.quarantined > 0) {
          const b = document.createElement("span");
          b.className = "editor-mini-badge is-danger";
          b.textContent = `${opts.quarantined} cek`;
          meta.appendChild(b);
        }
        btn.appendChild(meta);
      }

      btn.addEventListener("click", async () => {
        if (editorState.isSaving) {
          return;
        }
        if (editorState.file === opts.fileName) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        clearSearchTimer();
        editorState.file = opts.fileName;
        editorState.offset = 0;
        editorState.activeUnitId = null;
        const scopeSel = byId("editor-replace-scope");
        if (scopeSel) {
          scopeSel.value = opts.fileName ? "file" : "all";
          syncCustomSelectEl(scopeSel);
        }
        clearReplacePreview();
        hideResetConfirm();
        renderFileSidebar();
        loadUnits(false, { resetScroll: true });
      });
      return btn;
    };

    const query = editorState.fileQuery.trim().toLowerCase();
    if (!query || "semua file".includes(query)) {
      nodes.push(
        buildFileItem({
          fileName: null,
          label: "Semua File",
          title: "Tampilkan seluruh file proyek",
          total: sum.total || 0,
          translated: sum.translated || 0,
          edited: sum.edited || 0,
          flagged: sum.flagged || 0,
          quarantined: sum.quarantined || 0,
        })
      );
    }

    editorState.files.forEach((f) => {
      const label = formatFileLabel(f);
      const hay = `${f.file_name} ${f.display_name || ""} ${label}`.toLowerCase();
      if (query && !hay.includes(query)) {
        return;
      }
      nodes.push(
        buildFileItem({
          fileName: f.file_name,
          label,
          title: f.display_name ? `${f.file_name} (${f.display_name})` : f.file_name,
          total: f.total || 0,
          translated: f.translated || 0,
          edited: f.edited || 0,
          flagged: f.flagged || 0,
          quarantined: f.quarantined || 0,
        })
      );
    });

    if (nodes.length === 0) {
      const empty = document.createElement("p");
      empty.className = "editor-sidebar-empty";
      empty.textContent = "File tidak ditemukan.";
      listEl.replaceChildren(empty);
      return;
    }
    const hasTabStop = nodes.some((n) => n.getAttribute("tabindex") === "0");
    if (!hasTabStop) {
      nodes[0].setAttribute("tabindex", "0");
    }
    listEl.replaceChildren(...nodes);
  }

  function renderFlagDropdown() {
    const sel = byId("editor-flag-filter");
    if (!sel) {
      return;
    }
    const prev = editorState.flag;
    const flaggedCount = Number((editorState.summary && editorState.summary.flagged) || 0);
    const counts = editorState.qaFlagCounts || {};
    const opts = [];

    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "Semua baris";
    opts.push(allOpt);

    const anyOpt = document.createElement("option");
    anyOpt.value = "__any__";
    anyOpt.textContent = `Ada catatan kualitas (${flaggedCount})`;
    opts.push(anyOpt);

    const highOpt = document.createElement("option");
    highOpt.value = "__high__";
    highOpt.textContent =
      typeof editorState.qaHighCount === "number"
        ? `Tinggi (${editorState.qaHighCount})`
        : "Tinggi";
    opts.push(highOpt);

    const medOpt = document.createElement("option");
    medOpt.value = "__medium__";
    medOpt.textContent =
      typeof editorState.qaMediumCount === "number"
        ? `Sedang (${editorState.qaMediumCount})`
        : "Sedang";
    opts.push(medOpt);

    const lowOpt = document.createElement("option");
    lowOpt.value = "__low__";
    lowOpt.textContent =
      typeof editorState.qaLowCount === "number"
        ? `Rendah (${editorState.qaLowCount})`
        : "Rendah";
    opts.push(lowOpt);

    const noneOpt = document.createElement("option");
    noneOpt.value = "__none__";
    noneOpt.textContent = "Tanpa catatan (bersih)";
    opts.push(noneOpt);

    Object.entries(counts).forEach(([flagCode, count]) => {
      const opt = document.createElement("option");
      opt.value = flagCode;
      opt.textContent = `${formatFlagLabel(flagCode)} (${count})`;
      opts.push(opt);
    });

    sel.replaceChildren(...opts);
    const keepSelected =
      prev === "__any__" ||
      prev === "__none__" ||
      prev === "__high__" ||
      prev === "__medium__" ||
      prev === "__low__" ||
      (prev && Object.prototype.hasOwnProperty.call(counts, prev));
    sel.value = keepSelected ? prev : "";
    editorState.flag = sel.value;
    updateFlagTriagePills();
    syncCustomSelectEl(sel);
  }

  function renderPagination() {
    const prevBtn = byId("btn-editor-prev");
    const nextBtn = byId("btn-editor-next");
    const infoEl = byId("editor-page-info");
    const total = editorState.totalFiltered || 0;
    const totalPages = Math.max(1, Math.ceil(total / editorState.limit));
    const rawPage = Math.floor(editorState.offset / editorState.limit) + 1;
    const currentPage = Math.min(rawPage, totalPages);
    if (infoEl) {
      infoEl.textContent = `Halaman ${currentPage} / ${totalPages} · ${total.toLocaleString("id-ID")} baris`;
    }
    if (prevBtn) {
      prevBtn.disabled = editorState.offset <= 0 || editorState.isLoading || editorState.isSaving;
    }
    if (nextBtn) {
      nextBtn.disabled =
        editorState.offset + editorState.units.length >= total ||
        editorState.isLoading ||
        editorState.isSaving;
    }
  }

  function isDynamicFilterActive() {
    return editorState.status !== "all" || Boolean(editorState.flag);
  }

  function insertTextAtCursor(textarea, snippet) {
    if (!textarea) {
      return;
    }
    const start =
      typeof textarea.selectionStart === "number"
        ? textarea.selectionStart
        : textarea.value.length;
    const end =
      typeof textarea.selectionEnd === "number" ? textarea.selectionEnd : start;
    const val = textarea.value;
    textarea.value = val.slice(0, start) + snippet + val.slice(end);
    const caret = start + snippet.length;
    if (typeof textarea.setSelectionRange === "function") {
      textarea.setSelectionRange(caret, caret);
    }
    textarea.focus();
  }

  function findAdjacentUnitId(unitId, delta) {
    const idx = editorState.units.findIndex((u) => u.unit_id === unitId);
    if (idx < 0) {
      return null;
    }
    const nextIdx = idx + delta;
    if (nextIdx < 0 || nextIdx >= editorState.units.length) {
      return null;
    }
    return editorState.units[nextIdx].unit_id;
  }

  function replaceUnitInState(updatedUnit) {
    const idx = editorState.units.findIndex((u) => u.unit_id === updatedUnit.unit_id);
    if (idx >= 0) {
      editorState.units[idx] = updatedUnit;
    }
  }

  function getTextareaDraftText() {
    if (!editorState.isOpen) {
      return null;
    }
    const listEl = byId("editor-unit-list");
    if (!listEl || typeof listEl.querySelector !== "function") {
      return null;
    }
    const ta = listEl.querySelector("textarea.editor-textarea");
    return ta && typeof ta.value === "string" ? ta.value : null;
  }

  function hasDirtyTextareaDraft() {
    if (!editorState.isOpen || !editorState.activeUnitId) {
      return false;
    }
    const draftText = getTextareaDraftText();
    if (draftText === null) {
      return false;
    }
    const unit = editorState.units.find((u) => u.unit_id === editorState.activeUnitId);
    if (!unit) {
      return false;
    }
    const saved = unit.translated_text ?? unit.machine_text ?? "";
    return draftText !== saved;
  }

  function hasDirtyArtifacts() {
    return Boolean(editorState.artifactsDirty);
  }

  function markArtifactsClean(updatedSummary = null) {
    editorState.artifactsDirty = false;
    if (updatedSummary) {
      editorState.lastRebuiltSummary = updatedSummary;
    }
    updateDirtyBadge();
  }

  function hasUnsavedChanges() {
    if (!editorState.isOpen) {
      return false;
    }
    const edView = byId("result-editor-view");
    if (edView && edView.classList && edView.classList.contains("hidden")) {
      return false;
    }
    return Boolean(editorState.isSaving || editorState.artifactsDirty || hasDirtyTextareaDraft());
  }

  function getResetLabelForBaseTier(baseTier) {
    switch (baseTier) {
      case "ai_repair":
        return "Reset ke Perbaikan AI";
      case "manual_xlsx":
      case "manual_mtool":
      case "human_tm":
      case "legacy_human_job":
        return "Reset ke Memori Manual";
      case "skipped":
        return "Reset ke Teks Asli";
      case "quarantined":
        return "Reset ke Karantina";
      case "untranslated":
        return "Reset ke Belum Diterjemahkan";
      default:
        return "Reset ke Mesin";
    }
  }

  function getResetFeedbackForTier(sourceTier) {
    switch (sourceTier) {
      case "ai_repair":
        return "Baris dikembalikan ke hasil perbaikan AI.";
      case "manual_xlsx":
      case "manual_mtool":
      case "human_tm":
      case "legacy_human_job":
        return "Baris dikembalikan ke terjemahan memori manual.";
      case "skipped":
        return "Baris dikembalikan ke teks asli (dilewati).";
      case "quarantined":
        return "Baris dikembalikan ke status karantina.";
      case "untranslated":
        return "Baris dikembalikan ke status belum diterjemahkan.";
      default:
        return "Baris dikembalikan ke hasil terjemahan mesin.";
    }
  }

  async function confirmDiscardDraftIfNeeded() {
    if (!hasDirtyTextareaDraft()) {
      return true;
    }
    const bridge = getBridge();
    if (bridge && typeof bridge.openConfirmModal === "function") {
      return Boolean(
        await bridge.openConfirmModal({
          title: "Buang Draft Belum Disimpan?",
          message: "Ada perubahan teks yang belum disimpan. Buang draft ini?",
          confirmLabel: "Buang Draft",
          cancelLabel: "Batal",
          danger: true,
        })
      );
    }
    return true;
  }

  function setRowActionButtonsDisabled(buttons, disabled) {
    if (!Array.isArray(buttons)) {
      return;
    }
    buttons.forEach((btn) => {
      if (btn) {
        btn.disabled = disabled;
      }
    });
  }

  async function saveUnitEdit(unit, textarea, errorEl, options = {}) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isSaving || editorState.isBatchBusy) {
      return;
    }
    const newText = textarea.value;
    if (errorEl) {
      errorEl.textContent = "";
      errorEl.classList.add("hidden");
    }
    const seq = ++saveSeq;
    const savedJobId = jobId;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    activeSaveController = controller;
    const rowButtons = options.rowButtons || [];
    editorState.isSaving = true;
    setRowActionButtonsDisabled(rowButtons, true);
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/${encodeURIComponent(unit.unit_id)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ translated_text: newText }),
          signal: controller ? controller.signal : undefined,
        }
      );
      const data = await resp.json();
      if (seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      const unitStillPresent = editorState.units.some((u) => u.unit_id === unit.unit_id);
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      if (unitStillPresent && data.unit) {
        replaceUnitInState(data.unit);
      }

      if (options.advanceNext && unitStillPresent) {
        editorState.activeUnitId = findAdjacentUnitId(unit.unit_id, 1);
      } else {
        editorState.activeUnitId = null;
      }
      if (Array.isArray(data.warnings) && data.warnings.length > 0) {
        const formattedWarnings = Array.from(
          new Set(data.warnings.map(formatWarningItem).filter(Boolean))
        );
        showFeedback(`Tersimpan dengan catatan kualitas: ${formattedWarnings.join(" · ")}`, "warn");
      } else {
        showFeedback("Perubahan baris disimpan.", "info");
      }
      const shouldRestorePreview = !options.advanceNext && unitStillPresent;
      if (unitStillPresent) {
        patchUnitRowInDom(unit.unit_id);
        if (editorState.activeUnitId && editorState.activeUnitId !== unit.unit_id) {
          patchUnitRowInDom(editorState.activeUnitId);
        }
      } else {
        renderUnitList();
      }
      updateToolbarControls();
      if (isDynamicFilterActive()) {
        await loadUnits();
      } else {
        await refreshSidebarSummaryOnly();
      }
      if (seq === saveSeq && editorState.jobId === savedJobId) {
        if (editorState.activeUnitId) {
          focusActiveTextarea();
        } else if (shouldRestorePreview) {
          focusUnitPreview(unit.unit_id);
        }
      }
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      const msgList =
        Array.isArray(err && err.errors) && err.errors.length > 0
          ? err.errors
          : [err && err.message ? err.message : "Gagal menyimpan terjemahan."];
      if (errorEl) {
        errorEl.textContent = msgList.join(" · ");
        errorEl.classList.remove("hidden");
      }
    } finally {
      if (activeSaveController === controller) {
        activeSaveController = null;
      }
      setRowActionButtonsDisabled(rowButtons, false);
      if (seq === saveSeq || editorState.jobId !== savedJobId) {
        editorState.isSaving = false;
        updateToolbarControls();
      }
    }
  }

  async function resetSingleUnit(unit, errorEl, options = {}) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isSaving || editorState.isBatchBusy) {
      return;
    }
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    const seq = ++saveSeq;
    const savedJobId = jobId;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    activeSaveController = controller;
    const rowButtons = options.rowButtons || [];
    editorState.isSaving = true;
    setRowActionButtonsDisabled(rowButtons, true);
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/${encodeURIComponent(unit.unit_id)}/reset`,
        {
          method: "POST",
          signal: controller ? controller.signal : undefined,
        }
      );
      const data = await resp.json();
      if (seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      const unitStillPresent = editorState.units.some((u) => u.unit_id === unit.unit_id);
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      if (unitStillPresent && data.unit) {
        replaceUnitInState(data.unit);
      }
      editorState.activeUnitId = null;
      const restoredTier = data.unit && data.unit.source_tier ? data.unit.source_tier : "mt";
      showFeedback(getResetFeedbackForTier(restoredTier), "info");
      if (unitStillPresent) {
        patchUnitRowInDom(unit.unit_id);
      } else {
        renderUnitList();
      }
      updateToolbarControls();
      if (isDynamicFilterActive()) {
        await loadUnits();
      } else {
        await refreshSidebarSummaryOnly();
      }
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      if (errorEl) {
        errorEl.textContent = (err && err.message) || "Gagal mereset baris.";
        errorEl.classList.remove("hidden");
      }
    } finally {
      if (activeSaveController === controller) {
        activeSaveController = null;
      }
      setRowActionButtonsDisabled(rowButtons, false);
      if (seq === saveSeq || editorState.jobId !== savedJobId) {
        editorState.isSaving = false;
        updateToolbarControls();
      }
    }
  }

  async function rejectUnitRepair(unit, errorEl, options = {}) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isSaving || editorState.isBatchBusy) {
      return;
    }
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    if (errorEl) {
      errorEl.textContent = "";
      errorEl.classList.add("hidden");
    }
    const seq = ++saveSeq;
    const savedJobId = jobId;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    activeSaveController = controller;
    const rowButtons = options.rowButtons || [];
    editorState.isSaving = true;
    setRowActionButtonsDisabled(rowButtons, true);
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/${encodeURIComponent(unit.unit_id)}/repair`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "reject" }),
          signal: controller ? controller.signal : undefined,
        }
      );
      const data = await resp.json();
      if (seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      const unitStillPresent = editorState.units.some((u) => u.unit_id === unit.unit_id);
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      if (unitStillPresent && data.unit) {
        replaceUnitInState(data.unit);
      }
      editorState.activeUnitId = null;
      if (Array.isArray(data.warnings) && data.warnings.length > 0) {
        const formattedWarnings = Array.from(
          new Set(data.warnings.map(formatWarningItem).filter(Boolean))
        );
        showFeedback(
          `Perbaikan AI ditolak dengan catatan kualitas: ${formattedWarnings.join(" · ")}`,
          "warn"
        );
      } else {
        showFeedback("Perbaikan AI ditolak; dikembalikan ke terjemahan mesin.", "info");
      }
      if (unitStillPresent) {
        patchUnitRowInDom(unit.unit_id);
      } else {
        renderUnitList();
      }
      updateToolbarControls();
      if (isDynamicFilterActive()) {
        await loadUnits();
      } else {
        await refreshSidebarSummaryOnly();
      }
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== saveSeq || editorState.jobId !== savedJobId) {
        return;
      }
      if (errorEl) {
        errorEl.textContent = (err && err.message) || "Gagal menolak perbaikan AI.";
        errorEl.classList.remove("hidden");
      }
    } finally {
      if (activeSaveController === controller) {
        activeSaveController = null;
      }
      setRowActionButtonsDisabled(rowButtons, false);
      if (seq === saveSeq || editorState.jobId !== savedJobId) {
        editorState.isSaving = false;
        updateToolbarControls();
      }
    }
  }

  function focusActiveTextarea() {
    if (!editorState.activeUnitId) {
      return;
    }
    const listEl = byId("editor-unit-list");
    if (!listEl) {
      return;
    }
    const activeTa = listEl.querySelector("textarea.editor-textarea");
    if (activeTa && typeof activeTa.focus === "function") {
      activeTa.focus();
    }
  }

  function focusUnitPreview(unitId) {
    if (!unitId) {
      return;
    }
    const listEl = byId("editor-unit-list");
    if (!listEl || typeof listEl.querySelectorAll !== "function") {
      return;
    }
    const rows = listEl.querySelectorAll("[data-unit-id]");
    for (let i = 0; i < rows.length; i += 1) {
      const row = rows[i];
      if (row && row.dataset && row.dataset.unitId === unitId) {
        const previewBtn =
          typeof row.querySelector === "function"
            ? row.querySelector(".editor-target-preview")
            : null;
        if (previewBtn && typeof previewBtn.focus === "function") {
          previewBtn.focus();
        }
        return;
      }
    }
  }

  function computeUnitRenderKey(unit, arrayIndex, isEditing) {
    const flagsKey = Array.isArray(unit.qa_flags) ? unit.qa_flags.join(",") : "";
    return [
      arrayIndex,
      unit.status || "",
      unit.translated_text || "",
      unit.line_count || 0,
      unit.line_overflow ? 1 : 0,
      flagsKey,
      isEditing ? 1 : 0,
    ].join("|");
  }

  function buildUnitRowNode(unit, arrayIndex) {
    const isEditing = editorState.activeUnitId === unit.unit_id;
    const card = document.createElement("article");
    card.className = "editor-unit-row";
    card.dataset.unitId = unit.unit_id;
    if (typeof arrayIndex === "number" && arrayIndex >= 0) {
      card.dataset.index = String(arrayIndex);
      card.dataset.renderKey = computeUnitRenderKey(unit, arrayIndex, isEditing);
    }
    if (isEditing) {
      card.classList.add("is-editing");
    }
    if (unit.status === "edited") {
      card.classList.add("is-edited");
    } else if (unit.status === "flagged" || unit.status === "quarantined") {
      const rowSev = classifyUnitSeverity(unit);
      card.classList.add("is-flagged", `is-flagged-${rowSev}`);
    }

    const head = document.createElement("div");
    head.className = "editor-unit-head";

    const metaLeft = document.createElement("div");
    metaLeft.className = "editor-unit-meta";
    const numSpan = document.createElement("span");
    numSpan.className = "editor-unit-num tabular";
    numSpan.textContent = `#${unit.index + 1}`;
    const locSpan = document.createElement("span");
    locSpan.className = "editor-unit-loc";
    locSpan.textContent = `${unit.file_name} · ${unit.location}`;
    metaLeft.append(numSpan, locSpan);

    if (unit.speaker && unit.speaker !== "NARRATOR") {
      const spBadge = document.createElement("span");
      spBadge.className = "editor-mini-badge";
      spBadge.textContent = unit.speaker;
      metaLeft.appendChild(spBadge);
    }

    const metaRight = document.createElement("div");
    metaRight.className = "editor-unit-badges";
    const lineBadge = document.createElement("span");
    lineBadge.className = unit.line_overflow
      ? "editor-mini-badge is-warn tabular"
      : "editor-mini-badge tabular";
    lineBadge.textContent = `${unit.line_count}/${unit.max_lines} baris`;
    metaRight.appendChild(lineBadge);

    if (Array.isArray(unit.qa_flags)) {
      unit.qa_flags.forEach((fl) => {
        const label = formatFlagLabel(fl);
        const sev = unit.status === "quarantined" ? "high" : getFlagSeverity(fl);
        const badgeCls = SEVERITY_BADGE_CLASS[sev] || "is-danger";
        const flBadge = document.createElement("span");
        flBadge.className = `editor-mini-badge ${badgeCls}`;
        flBadge.textContent = label;
        flBadge.title = label;
        metaRight.appendChild(flBadge);
      });
    }

    const stBadge = document.createElement("span");
    stBadge.className = STATUS_CLASS[unit.status] || "status-tag status-tag-muted";
    stBadge.textContent = STATUS_LABELS[unit.status] || unit.status;
    metaRight.appendChild(stBadge);

    if (unit.bucket === "DIALOGUE" || unit.bucket === "SCROLL") {
      const prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "editor-mini-badge btn-preview-unit";
      prevBtn.textContent = "Pratinjau";
      prevBtn.setAttribute("aria-label", `Pratinjau kotak dialog baris ${unit.index + 1}`);
      prevBtn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") {
          ev.stopPropagation();
        }
        const activeTextarea = card.querySelector("textarea.editor-textarea");
        const draft = activeTextarea ? activeTextarea.value : unit.translated_text;
        openWysiwygPreview(unit, draft);
      });
      metaRight.appendChild(prevBtn);
    }

    head.append(metaLeft, metaRight);

    const cols = document.createElement("div");
    cols.className = "editor-unit-cols";

    const srcCol = document.createElement("div");
    srcCol.className = "editor-unit-source";
    const srcLabel = document.createElement("span");
    srcLabel.className = "editor-col-label";
    const srcLang =
      (getBridge() && typeof getBridge().getSourceLang === "function" && getBridge().getSourceLang()) ||
      "en";
    srcLabel.textContent = srcLang === "ja" ? "Asli (JP)" : "Asli (EN)";
    const srcPre = document.createElement("div");
    srcPre.className = "editor-source-text";
    srcPre.textContent = unit.source_text;
    srcCol.append(srcLabel, srcPre);

    const dstCol = document.createElement("div");
    dstCol.className = "editor-unit-target";
    const dstLabel = document.createElement("span");
    dstLabel.className = "editor-col-label";
    dstLabel.textContent = "Terjemahan (ID)";
    dstCol.appendChild(dstLabel);

    if (isEditing) {
      const textarea = document.createElement("textarea");
      textarea.className = "editor-textarea";
      textarea.rows = 3;
      textarea.value = unit.translated_text ?? unit.machine_text ?? "";
      textarea.setAttribute("aria-label", `Terjemahan unit ${unit.index + 1}`);

      const errEl = document.createElement("div");
      errEl.className = "field-error hidden";
      errEl.setAttribute("role", "alert");

      if (Array.isArray(unit.tags) && unit.tags.length > 0) {
        const chipBar = document.createElement("div");
        chipBar.className = "editor-tag-chips";
        const uniqueTags = Array.from(new Set(unit.tags));
        uniqueTags.forEach((tag) => {
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className = "editor-tag-chip";
          chip.textContent = tag;
          chip.title = `Sisipkan ${tag} ke posisi kursor`;
          chip.addEventListener("click", () => insertTextAtCursor(textarea, tag));
          chipBar.appendChild(chip);
        });
        dstCol.append(textarea, chipBar, errEl);
      } else {
        dstCol.append(textarea, errEl);
      }

      const actions = document.createElement("div");
      actions.className = "editor-edit-actions";

      const btnSave = document.createElement("button");
      btnSave.type = "button";
      btnSave.className = "btn btn-primary btn-compact";
      btnSave.textContent = "Simpan";

      const btnCancel = document.createElement("button");
      btnCancel.type = "button";
      btnCancel.className = "btn btn-soft btn-compact";
      btnCancel.textContent = "Batal";
      btnCancel.addEventListener("click", async () => {
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        const prevActiveId = editorState.activeUnitId;
        editorState.activeUnitId = null;
        if (prevActiveId) {
          patchUnitRowInDom(prevActiveId);
        }
        focusUnitPreview(unit.unit_id);
      });

      const rowButtons = [btnSave, btnCancel];
      actions.append(btnSave, btnCancel);

      let btnReset = null;
      if (Boolean(unit.has_unit_override)) {
        btnReset = document.createElement("button");
        btnReset.type = "button";
        btnReset.className = "btn btn-text-danger btn-compact";
        btnReset.textContent = getResetLabelForBaseTier(unit.base_tier);
        rowButtons.push(btnReset);
        btnReset.addEventListener("click", () => resetSingleUnit(unit, errEl, { rowButtons }));
        actions.appendChild(btnReset);
      }

      if (unit.source_tier === "ai_repair") {
        const btnRejectRepair = document.createElement("button");
        btnRejectRepair.type = "button";
        btnRejectRepair.className = "btn btn-text-danger btn-compact";
        btnRejectRepair.textContent = "Tolak Perbaikan AI";
        rowButtons.push(btnRejectRepair);
        btnRejectRepair.addEventListener("click", () =>
          rejectUnitRepair(unit, errEl, { rowButtons })
        );
        actions.appendChild(btnRejectRepair);
      }

      btnSave.addEventListener("click", () => saveUnitEdit(unit, textarea, errEl, { rowButtons }));

      const shortcutHint = document.createElement("span");
      shortcutHint.className = "editor-shortcut-hint";
      shortcutHint.textContent = "Ctrl+Enter simpan & lanjut · Esc batal · Alt+↑/↓ pindah";
      actions.appendChild(shortcutHint);

      textarea.addEventListener("compositionstart", () => {
        activeComposingUnitId = unit.unit_id;
      });
      textarea.addEventListener("compositionend", () => {
        if (activeComposingUnitId === unit.unit_id) {
          activeComposingUnitId = null;
        }
      });
      textarea.addEventListener("keydown", async (e) => {
        if (e.isComposing || e.keyCode === 229) {
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          saveUnitEdit(unit, textarea, errEl, { advanceNext: true, rowButtons });
          return;
        }
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          if (editorState.isSaving) {
            return;
          }
          if (!(await confirmDiscardDraftIfNeeded())) {
            return;
          }
          const prevActiveId = editorState.activeUnitId;
          editorState.activeUnitId = null;
          if (prevActiveId) {
            patchUnitRowInDom(prevActiveId);
          }
          focusUnitPreview(unit.unit_id);
          return;
        }
        if (e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
          e.preventDefault();
          if (editorState.isSaving) {
            return;
          }
          const nextId = findAdjacentUnitId(unit.unit_id, e.key === "ArrowDown" ? 1 : -1);
          if (nextId) {
            if (!(await confirmDiscardDraftIfNeeded())) {
              return;
            }
            const prevActiveId = editorState.activeUnitId;
            editorState.activeUnitId = nextId;
            if (prevActiveId) {
              patchUnitRowInDom(prevActiveId);
            }
            if (nextId !== prevActiveId) {
              patchUnitRowInDom(nextId);
            }
            focusActiveTextarea();
          }
        }
      });

      dstCol.appendChild(actions);
    } else {
      const displayBtn = document.createElement("button");
      displayBtn.type = "button";
      displayBtn.className = "editor-target-preview";
      if (!unit.translated_text) {
        displayBtn.classList.add("is-empty");
        displayBtn.textContent =
          unit.status === "quarantined"
            ? "(Karantina — klik untuk isi terjemahan manual)"
            : "(Kosong — klik untuk menerjemahkan)";
      } else {
        displayBtn.textContent = unit.translated_text;
      }
      displayBtn.addEventListener("click", async () => {
        if (editorState.isSaving) {
          return;
        }
        if (unit.unit_id !== editorState.activeUnitId && !(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        const prevActiveId = editorState.activeUnitId;
        editorState.activeUnitId = unit.unit_id;
        if (prevActiveId && prevActiveId !== unit.unit_id) {
          patchUnitRowInDom(prevActiveId);
        }
        patchUnitRowInDom(unit.unit_id);
        focusActiveTextarea();
      });
      dstCol.appendChild(displayBtn);
      if (unit.status === "quarantined" && unit.quarantine_reason) {
        const qReasonEl = document.createElement("div");
        qReasonEl.className = "editor-quarantine-reason";
        qReasonEl.textContent = `Alasan karantina: ${unit.quarantine_reason}`;
        dstCol.appendChild(qReasonEl);
      }
    }

    cols.append(srcCol, dstCol);
    card.append(head, cols);
    return card;
  }

  function patchUnitRowInDom(unitId) {
    const listEl = byId("editor-unit-list");
    const unitIdx = editorState.units.findIndex((u) => u.unit_id === unitId);
    const updatedUnit = unitIdx >= 0 ? editorState.units[unitIdx] : null;
    if (!listEl || !updatedUnit || typeof listEl.querySelectorAll !== "function") {
      renderUnitList();
      return;
    }
    const rows = listEl.querySelectorAll("[data-unit-id]");
    for (let i = 0; i < rows.length; i += 1) {
      const row = rows[i];
      if (row && row.dataset && row.dataset.unitId === unitId) {
        if (typeof row.replaceWith === "function") {
          const newRow = buildUnitRowNode(updatedUnit, unitIdx);
          row.replaceWith(newRow);
          if (
            virtualizerInstance &&
            typeof virtualizerInstance.measureElement === "function"
          ) {
            virtualizerInstance.measureElement(newRow);
          }
        } else {
          renderUnitList();
        }
        return;
      }
    }
    renderUnitList();
  }

  function createSvgSpacer(heightPx) {
    const h = Math.max(0, Math.round(heightPx));
    const svg =
      typeof document.createElementNS === "function"
        ? document.createElementNS(SVG_NS, "svg")
        : document.createElement("svg");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("width", "1");
    svg.setAttribute("height", String(h));
    svg.setAttribute("class", "virtual-spacer");
    return svg;
  }

  function getVirtualCore() {
    if (typeof globalThis !== "undefined" && globalThis.TanStackVirtualCore) {
      return globalThis.TanStackVirtualCore;
    }
    if (typeof window !== "undefined" && window.TanStackVirtualCore) {
      return window.TanStackVirtualCore;
    }
    return null;
  }

  function destroyVirtualizer() {
    if (typeof virtualUnmount === "function") {
      try {
        virtualUnmount();
      } catch (_err) {
        // Ignore cleanup errors on detached nodes.
      }
    }
    virtualUnmount = null;
    virtualizerInstance = null;
  }

  function reconcileListChildren(listEl, desiredNodes, preservedNode) {
    if (!preservedNode || preservedNode.parentNode !== listEl) {
      listEl.replaceChildren(...desiredNodes);
      return;
    }
    const anchorIdx = desiredNodes.indexOf(preservedNode);
    if (anchorIdx < 0) {
      listEl.replaceChildren(...desiredNodes);
      return;
    }
    const desiredSet = new Set(desiredNodes);
    Array.from(listEl.children).forEach((child) => {
      if (child !== preservedNode && !desiredSet.has(child)) {
        listEl.removeChild(child);
      }
    });
    for (let i = anchorIdx - 1; i >= 0; i -= 1) {
      const node = desiredNodes[i];
      const ref = desiredNodes[i + 1] || preservedNode;
      if (node.nextSibling !== ref) {
        listEl.insertBefore(node, ref);
      }
    }
    for (let i = anchorIdx + 1; i < desiredNodes.length; i += 1) {
      const node = desiredNodes[i];
      const prev = desiredNodes[i - 1];
      if (prev.nextSibling !== node) {
        listEl.insertBefore(node, prev.nextSibling);
      }
    }
  }

  function renderUnitList() {
    const listEl = byId("editor-unit-list");
    if (!listEl) {
      return;
    }
    if (editorState.units.length === 0) {
      destroyVirtualizer();
      const empty = document.createElement("p");
      empty.className = "editor-empty-state";
      empty.textContent = "Tidak ada baris terjemahan yang cocok dengan filter.";
      listEl.replaceChildren(empty);
      renderPagination();
      return;
    }
    const vc = getVirtualCore();
    const totalCount = editorState.units.length;
    if (vc && totalCount > VIRTUAL_THRESHOLD) {
      if (isRenderingVirtual) {
        return;
      }
      isRenderingVirtual = true;
      try {
        const opts = {
          count: totalCount,
          getScrollElement: () => listEl,
          getItemKey: (index) =>
            (editorState.units[index] && editorState.units[index].unit_id) || index,
          estimateSize: () => ESTIMATED_ROW_HEIGHT,
          gap: 8,
          overscan: 4,
          scrollToFn: vc.elementScroll,
          observeElementOffset: vc.observeElementOffset,
          observeElementRect: vc.observeElementRect,
          onChange: () => {
            if (!isRenderingVirtual && editorState.units.length > VIRTUAL_THRESHOLD) {
              renderUnitList();
            }
          },
        };
        if (!virtualizerInstance) {
          virtualizerInstance = new vc.Virtualizer(opts);
          if (typeof virtualizerInstance._didMount === "function") {
            virtualUnmount = virtualizerInstance._didMount();
          }
        } else if (typeof virtualizerInstance.setOptions === "function") {
          virtualizerInstance.setOptions(opts);
        }
        if (typeof virtualizerInstance._willUpdate === "function") {
          virtualizerInstance._willUpdate();
        }
        const activeEl =
          typeof document !== "undefined" ? document.activeElement : null;
        let focusedRow = null;
        if (activeEl && activeEl.tagName === "TEXTAREA" && listEl.contains(activeEl)) {
          focusedRow =
            typeof activeEl.closest === "function"
              ? activeEl.closest("[data-unit-id]")
              : null;
        }
        const existingRowsById = new Map();
        Array.from(listEl.children).forEach((child) => {
          if (child && child.dataset && child.dataset.unitId) {
            existingRowsById.set(child.dataset.unitId, child);
          }
        });
        const preservedUnitId =
          activeComposingUnitId ||
          (focusedRow && focusedRow.dataset ? focusedRow.dataset.unitId : null) ||
          editorState.activeUnitId ||
          null;
        const preservedNode =
          (focusedRow && focusedRow.parentNode === listEl ? focusedRow : null) ||
          (preservedUnitId && existingRowsById.has(preservedUnitId)
            ? existingRowsById.get(preservedUnitId)
            : null);
        const getOrBuildRow = (unit, index) => {
          if (
            preservedNode &&
            preservedNode.dataset &&
            preservedNode.dataset.unitId === unit.unit_id
          ) {
            preservedNode.dataset.index = String(index);
            return preservedNode;
          }
          const existing = existingRowsById.get(unit.unit_id);
          const expectedKey = computeUnitRenderKey(
            unit,
            index,
            editorState.activeUnitId === unit.unit_id
          );
          if (
            existing &&
            existing.dataset &&
            existing.dataset.renderKey === expectedKey
          ) {
            existing.dataset.index = String(index);
            return existing;
          }
          return buildUnitRowNode(unit, index);
        };

        const vItems = virtualizerInstance.getVirtualItems();
        const totalSize = virtualizerInstance.getTotalSize();
        const children = [];
        const mountedIndices = new Set();
        const preservedIdx = preservedUnitId
          ? editorState.units.findIndex((u) => u.unit_id === preservedUnitId)
          : -1;
        if (vItems.length > 0) {
          const topPx = vItems[0].start;
          const bottomPx = Math.max(0, totalSize - vItems[vItems.length - 1].end);
          let adjustedTopPx = topPx;
          let adjustedBottomPx = bottomPx;
          const preservedRowHeight =
            preservedIdx >= 0 && preservedNode && typeof preservedNode.getBoundingClientRect === "function"
              ? Math.max(0, Math.round(preservedNode.getBoundingClientRect().height || ESTIMATED_ROW_HEIGHT))
              : ESTIMATED_ROW_HEIGHT;
          if (preservedIdx >= 0 && preservedIdx < vItems[0].index) {
            adjustedTopPx = Math.max(0, topPx - preservedRowHeight);
          } else if (preservedIdx >= 0 && preservedIdx > vItems[vItems.length - 1].index) {
            adjustedBottomPx = Math.max(0, bottomPx - preservedRowHeight);
          }
          if (adjustedTopPx > 0) {
            children.push(createSvgSpacer(adjustedTopPx));
          }
          if (preservedIdx >= 0 && preservedIdx < vItems[0].index) {
            mountedIndices.add(preservedIdx);
            children.push(getOrBuildRow(editorState.units[preservedIdx], preservedIdx));
          }
          vItems.forEach((vi) => {
            mountedIndices.add(vi.index);
            const u = editorState.units[vi.index];
            if (u) {
              children.push(getOrBuildRow(u, vi.index));
            }
          });
          // Keep composing or focused row mounted until composition/edit finishes.
          if (preservedIdx >= 0 && !mountedIndices.has(preservedIdx)) {
            mountedIndices.add(preservedIdx);
            children.push(getOrBuildRow(editorState.units[preservedIdx], preservedIdx));
          }
          if (adjustedBottomPx > 0) {
            children.push(createSvgSpacer(adjustedBottomPx));
          }
        } else {
          const sliceEnd = Math.min(totalCount, 20);
          for (let i = 0; i < sliceEnd; i += 1) {
            mountedIndices.add(i);
            children.push(getOrBuildRow(editorState.units[i], i));
          }
          if (preservedIdx >= 0 && !mountedIndices.has(preservedIdx)) {
            mountedIndices.add(preservedIdx);
            children.push(getOrBuildRow(editorState.units[preservedIdx], preservedIdx));
          }
          const remainPx = Math.max(0, (totalCount - sliceEnd) * ESTIMATED_ROW_HEIGHT);
          if (remainPx > 0) {
            children.push(createSvgSpacer(remainPx));
          }
        }
        reconcileListChildren(listEl, children, preservedNode);
        if (typeof virtualizerInstance.measureElement === "function") {
          children.forEach((node) => {
            if (node && node.dataset && node.dataset.unitId && node.dataset.index) {
              virtualizerInstance.measureElement(node);
            }
          });
        }
        renderPagination();
        return;
      } finally {
        isRenderingVirtual = false;
      }
    }
    destroyVirtualizer();
    const cards = editorState.units.map((u, idx) => buildUnitRowNode(u, idx));
    listEl.replaceChildren(...cards);
    renderPagination();
  }

  function buildUnitsQueryString(overrideLimit = null, overrideOffset = null) {
    const params = new URLSearchParams();
    params.set("limit", String(overrideLimit !== null ? overrideLimit : editorState.limit));
    params.set("offset", String(overrideOffset !== null ? overrideOffset : editorState.offset));
    if (editorState.file) {
      params.set("file", editorState.file);
    }
    if (editorState.status && editorState.status !== "all") {
      params.set("status", editorState.status);
    }
    if (editorState.flag) {
      params.set("flag", editorState.flag);
    }
    if (editorState.q && editorState.q.trim()) {
      params.set("q", editorState.q.trim());
    }
    return params.toString();
  }

  async function refreshSidebarSummaryOnly() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    const seq = ++summaryRefreshSeq;
    const savedJobId = jobId;
    try {
      const qs = new URLSearchParams({ limit: "1", offset: "0" }).toString();
      const resp = await bridge.apiFetch(`/api/jobs/${encodeURIComponent(savedJobId)}/units?${qs}`);
      const data = await resp.json();
      if (seq !== summaryRefreshSeq || editorState.jobId !== savedJobId) {
        return;
      }
      editorState.files = Array.isArray(data.files) ? data.files : [];
      editorState.summary = data.summary || null;
      editorState.qaFlagCounts = data.qa_flag_counts || {};
      syncQaSeverityCounts(data);
      if (data.summary) {
        editorState.artifactsDirty = Boolean(data.summary.artifacts_dirty);
        editorState.canUndoBatch = Boolean(data.summary.can_undo_batch);
      }
      renderFileSidebar();
      renderFlagDropdown();
      updateToolbarControls();
    } catch (_err) {
      // Keep current sidebar if lightweight refresh fails.
    }
  }

  async function loadUnits(retriedClamp = false, options = {}) {
    const resetScroll = Boolean(options && options.resetScroll);
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    if (activeLoadController) {
      activeLoadController.abort();
      activeLoadController = null;
    }
    const seq = ++activeLoadSeq;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    activeLoadController = controller;
    editorState.jobId = jobId;
    editorState.isLoading = true;
    setLoadingIndicator(true);
    updateToolbarControls();
    renderPagination();
    try {
      const qs = buildUnitsQueryString();
      const fetchOpts = controller ? { signal: controller.signal } : undefined;
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units?${qs}`,
        fetchOpts
      );
      const data = await resp.json();
      if (seq !== activeLoadSeq) {
        return;
      }
      const nextUnits = Array.isArray(data.units) ? data.units : [];
      const nextTotal = Number(data.total_filtered || 0);
      if (nextTotal === 0) {
        editorState.offset = 0;
      } else if (
        !retriedClamp &&
        nextTotal > 0 &&
        editorState.offset >= nextTotal &&
        nextUnits.length === 0
      ) {
        const clampedOffset =
          Math.floor((nextTotal - 1) / editorState.limit) * editorState.limit;
        if (clampedOffset !== editorState.offset) {
          editorState.offset = clampedOffset;
          await loadUnits(true);
          return;
        }
      }
      editorState.units = nextUnits;
      editorState.totalFiltered = nextTotal;
      if (
        editorState.activeUnitId &&
        !nextUnits.some((u) => u.unit_id === editorState.activeUnitId)
      ) {
        editorState.activeUnitId = null;
      }
      editorState.files = Array.isArray(data.files) ? data.files : [];
      editorState.summary = data.summary || null;
      editorState.qaFlagCounts = data.qa_flag_counts || {};
      syncQaSeverityCounts(data);
      if (data.summary) {
        editorState.artifactsDirty = Boolean(data.summary.artifacts_dirty);
        editorState.canUndoBatch = Boolean(data.summary.can_undo_batch);
      }
      renderFileSidebar();
      renderFlagDropdown();
      renderUnitList();
      if (resetScroll) {
        const listEl = byId("editor-unit-list");
        if (listEl) {
          listEl.scrollTop = 0;
        }
      }
    } catch (err) {
      if ((err && err.name === "AbortError") || seq !== activeLoadSeq) {
        return;
      }
      showFeedback((err && err.message) || "Gagal memuat daftar unit.", "error");
    } finally {
      if (seq === activeLoadSeq) {
        activeLoadController = null;
        editorState.isLoading = false;
        setLoadingIndicator(false);
        updateToolbarControls();
        renderPagination();
      }
    }
  }

  function getReplaceParams() {
    const findInput = byId("editor-replace-find");
    const withInput = byId("editor-replace-with");
    const scopeSel = byId("editor-replace-scope");
    const caseChk = byId("editor-replace-case");
    const wordChk = byId("editor-replace-word");
    const scope = scopeSel && scopeSel.value === "file" && editorState.file ? "file" : "all";
    return {
      scope,
      file_name: scope === "file" ? editorState.file : null,
      find: findInput ? findInput.value : "",
      replace: withInput ? withInput.value : "",
      case_sensitive: Boolean(caseChk && caseChk.checked),
      whole_word: Boolean(wordChk && wordChk.checked),
    };
  }

  function replaceParamsMatch(a, b) {
    return Boolean(
      a &&
        b &&
        a.scope === b.scope &&
        a.file_name === b.file_name &&
        a.find === b.find &&
        a.replace === b.replace &&
        a.case_sensitive === b.case_sensitive &&
        a.whole_word === b.whole_word
    );
  }

  function abortReplacePreview() {
    if (replacePreviewController) {
      replacePreviewController.abort();
      replacePreviewController = null;
    }
    replacePreviewSeq += 1;
    editorState.isPreviewingReplace = false;
  }

  function clearSearchTimer() {
    if (
      editorState.searchTimer !== null &&
      typeof window !== "undefined" &&
      typeof window.clearTimeout === "function"
    ) {
      window.clearTimeout(editorState.searchTimer);
      editorState.searchTimer = null;
    }
  }

  function syncQaSeverityCounts(data) {
    const sum = data && data.summary;
    const readCount = (field) => {
      if (typeof (data && data[field]) === "number") {
        return data[field];
      }
      if (typeof (sum && sum[field]) === "number") {
        return sum[field];
      }
      return null;
    };
    editorState.qaHighCount = readCount("qa_high_count");
    editorState.qaMediumCount = readCount("qa_medium_count");
    editorState.qaLowCount = readCount("qa_low_count");
  }

  function cleanupPendingEditorWork() {
    clearSearchTimer();
    if (activeLoadController) {
      activeLoadController.abort();
      activeLoadController = null;
    }
    if (activeSaveController) {
      activeSaveController.abort();
      activeSaveController = null;
    }
    if (activeSkippedController) {
      activeSkippedController.abort();
      activeSkippedController = null;
    }
    skippedRequestSeq += 1;
    activeLoadSeq += 1;
    summaryRefreshSeq += 1;
    saveSeq += 1;
    replaceApplySeq += 1;
    batchOpSeq += 1;
    editorState.isLoading = false;
    editorState.isSaving = false;
    editorState.isBatchBusy = false;
    setLoadingIndicator(false);
    abortReplacePreview();
    const rebuildBtn = byId("btn-editor-rebuild-download");
    if (rebuildBtn) {
      rebuildBtn.disabled = false;
    }
    updateToolbarControls();
  }

  function closeForNavigation() {
    cleanupPendingEditorWork();
    destroyVirtualizer();
    closeWysiwygPreview();
    activeComposingUnitId = null;
    hideResetConfirm();
    editorState.isOpen = false;
    const summary = editorState.lastRebuiltSummary;
    editorState.lastRebuiltSummary = null;
    return summary;
  }

  function clearReplacePreview() {
    abortReplacePreview();
    editorState.replacePreviewReady = false;
    editorState.replacePreviewSnapshot = null;
    editorState.replacePreviewHash = null;
    const applyBtn = byId("btn-editor-replace-apply");
    if (applyBtn) {
      applyBtn.disabled = true;
    }
    const previewBtn = byId("btn-editor-replace-preview");
    if (previewBtn) {
      previewBtn.disabled = editorState.isBatchBusy || editorState.isSaving;
    }
    const box = byId("editor-replace-preview-box");
    if (box) {
      box.classList.add("hidden");
    }
  }

  async function openResetConfirm() {
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    const resetBox = byId("editor-reset-confirm");
    const resetMsg = byId("editor-reset-confirm-msg");
    if (!resetBox) {
      return;
    }
    resetConfirmReturnFocus =
      (typeof document !== "undefined" && document.activeElement) ||
      byId("btn-editor-reset-scope");
    if (resetMsg) {
      resetMsg.textContent = editorState.file
        ? `Hapus semua edit manual di ${editorState.file}?`
        : "Hapus semua edit manual di seluruh file proyek?";
    }
    resetBox.classList.remove("hidden");
    const resetNo = byId("btn-editor-reset-confirm-no");
    if (resetNo && typeof resetNo.focus === "function") {
      resetNo.focus();
    }
  }

  function hideResetConfirm(restoreFocus = false) {
    const box = byId("editor-reset-confirm");
    if (box) {
      box.classList.add("hidden");
    }
    if (restoreFocus) {
      const target =
        resetConfirmReturnFocus && typeof resetConfirmReturnFocus.focus === "function"
          ? resetConfirmReturnFocus
          : byId("btn-editor-reset-scope");
      if (target && typeof target.focus === "function") {
        target.focus();
      }
    }
    resetConfirmReturnFocus = null;
  }

  function openEditor() {
    const bridge = getBridge();
    const jobId = bridge && bridge.getJobId();
    if (!bridge || !jobId) {
      return;
    }
    cleanupPendingEditorWork();
    const sumView = byId("result-summary-view");
    const edView = byId("result-editor-view");
    if (sumView) {
      sumView.classList.add("hidden");
    }
    if (edView) {
      edView.classList.remove("hidden");
    }
    const prevEditorJobId = editorState.jobId;
    editorState.isOpen = true;
    editorState.jobId = jobId;
    if (prevEditorJobId && prevEditorJobId !== jobId) {
      editorState.artifactsDirty = false;
      updateDirtyBadge();
    }
    editorState.file = null;
    editorState.fileQuery = "";
    editorState.status = "all";
    editorState.flag = "";
    editorState.q = "";
    editorState.offset = 0;
    editorState.activeUnitId = null;
    editorState.lastRebuiltSummary = null;

    const fileSearch = byId("editor-file-search");
    if (fileSearch) fileSearch.value = "";
    const textSearch = byId("editor-text-search");
    if (textSearch) {
      textSearch.value = "";
      editorState.isComposing = false;
    }
    const scopeSel = byId("editor-replace-scope");
    if (scopeSel) {
      scopeSel.value = "all";
      syncCustomSelectEl(scopeSel);
    }
    const repPanel = byId("editor-replace-panel");
    if (repPanel) repPanel.classList.add("hidden");
    const repToggle = byId("btn-editor-replace-toggle");
    if (repToggle) repToggle.setAttribute("aria-expanded", "false");
    skippedRequestSeq += 1;
    if (activeSkippedController) {
      activeSkippedController.abort();
      activeSkippedController = null;
    }
    const skippedPanel = byId("skipped-inspector-panel");
    if (skippedPanel) skippedPanel.classList.add("hidden");
    const skippedBtn = byId("btn-skipped-inspector");
    if (skippedBtn) skippedBtn.setAttribute("aria-expanded", "false");
    const skippedSum = byId("skipped-inspector-summary");
    if (skippedSum) skippedSum.textContent = "";
    const skippedList = byId("skipped-inspector-list");
    if (skippedList && typeof skippedList.replaceChildren === "function") {
      skippedList.replaceChildren();
    }
    clearReplacePreview();
    hideResetConfirm();
    showFeedback("");
    loadUnits(false, { resetScroll: true });
  }

  async function handleRebuildAndDownload() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    if (editorState.isSaving || editorState.isBatchBusy || editorState.isLoading) {
      showFeedback("Tunggu proses editor selesai sebelum mengunduh patch.", "warn");
      return;
    }
    if (hasDirtyTextareaDraft() && !(await confirmDiscardDraftIfNeeded())) {
      showFeedback("Simpan draft terlebih dahulu sebelum membangun ulang & mengunduh patch.", "warn");
      return;
    }
    const savedJobId = jobId;
    const opSeq = ++batchOpSeq;
    editorState.isBatchBusy = true;
    updateToolbarControls();
    const btn = byId("btn-editor-rebuild-download");
    if (btn) btn.disabled = true;
    try {
      if (editorState.artifactsDirty) {
        const resp = await bridge.apiFetch(
          `/api/jobs/${encodeURIComponent(savedJobId)}/rebuild`,
          { method: "POST" }
        );
        const data = await resp.json();
        if (opSeq !== batchOpSeq || editorState.jobId !== savedJobId) {
          return;
        }
        editorState.artifactsDirty = Boolean(data.artifacts_dirty);
        if (data.summary) {
          editorState.lastRebuiltSummary = data.summary;
        }
        updateDirtyBadge();
        showFeedback("Patch berhasil diperbarui dan siap diunduh.", "info");
      }
      if (opSeq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      await bridge.triggerPatchDownload();
    } catch (err) {
      if (opSeq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      showFeedback((err && err.message) || "Gagal membangun ulang patch.", "error");
    } finally {
      if (btn) btn.disabled = false;
      if (opSeq === batchOpSeq || editorState.jobId !== savedJobId) {
        editorState.isBatchBusy = false;
        updateToolbarControls();
      }
    }
  }

  async function handleReplacePreview() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    const findInput = byId("editor-replace-find");
    const scopeSel = byId("editor-replace-scope");
    if (!bridge || !jobId || !findInput || editorState.isBatchBusy || editorState.isSaving) {
      return;
    }
    const params = getReplaceParams();
    if (!params.find) {
      showFeedback("Masukkan teks yang ingin dicari.", "warn");
      return;
    }
    if (scopeSel && scopeSel.value === "file" && !editorState.file) {
      showFeedback("Pilih file di panel kiri terlebih dahulu atau gunakan cakupan Semua file.", "warn");
      return;
    }
    abortReplacePreview();
    const seq = ++replacePreviewSeq;
    const savedJobId = jobId;
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    replacePreviewController = controller;
    editorState.isPreviewingReplace = true;
    editorState.replacePreviewReady = false;
    editorState.replacePreviewSnapshot = null;
    editorState.replacePreviewHash = null;
    updateToolbarControls();
    try {
      const fetchOpts = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(params),
      };
      if (controller) {
        fetchOpts.signal = controller.signal;
      }
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/replace-preview`,
        fetchOpts
      );
      const data = await resp.json();
      if (seq !== replacePreviewSeq || editorState.jobId !== savedJobId) {
        return;
      }
      const box = byId("editor-replace-preview-box");
      const sumEl = byId("editor-replace-preview-summary");
      const listEl = byId("editor-replace-samples");
      if (sumEl) {
        sumEl.textContent = `${data.match_count} kecocokan pada ${data.unit_count} baris (kode escape terlindungi).`;
      }
      if (listEl) {
        const items = (data.samples || []).map((s) => {
          const li = document.createElement("li");
          li.className = "editor-replace-sample";
          const head = document.createElement("span");
          head.className = "editor-sample-file";
          head.textContent = `${s.file_name} (${s.unit_id})`;
          const before = document.createElement("div");
          before.className = "editor-sample-before";
          before.textContent = `- ${s.before}`;
          const after = document.createElement("div");
          after.className = "editor-sample-after";
          after.textContent = `+ ${s.after}`;
          li.append(head, before, after);
          return li;
        });
        listEl.replaceChildren(...items);
      }
      if (box) {
        box.classList.remove("hidden");
      }
      editorState.replacePreviewReady = Number(data.unit_count || 0) > 0;
      editorState.replacePreviewSnapshot = editorState.replacePreviewReady ? params : null;
      editorState.replacePreviewHash =
        editorState.replacePreviewReady && typeof data.preview_hash === "string"
          ? data.preview_hash
          : null;
    } catch (err) {
      if (
        (err && err.name === "AbortError") ||
        seq !== replacePreviewSeq ||
        editorState.jobId !== savedJobId
      ) {
        return;
      }
      showFeedback((err && err.message) || "Gagal membuat pratinjau ganti massal.", "error");
    } finally {
      if (seq === replacePreviewSeq) {
        replacePreviewController = null;
        editorState.isPreviewingReplace = false;
        updateToolbarControls();
      }
    }
  }

  async function handleReplaceApply() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    const findInput = byId("editor-replace-find");
    if (
      !bridge ||
      !jobId ||
      !findInput ||
      !editorState.replacePreviewReady ||
      editorState.isBatchBusy ||
      editorState.isSaving
    ) {
      return;
    }
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    const params = getReplaceParams();
    if (!replaceParamsMatch(params, editorState.replacePreviewSnapshot)) {
      clearReplacePreview();
      showFeedback("Parameter ganti massal berubah. Klik Pratinjau ulang sebelum menerapkan.", "warn");
      return;
    }
    const applyPayload = Object.assign({}, params);
    if (editorState.replacePreviewHash) {
      applyPayload.expected_preview_hash = editorState.replacePreviewHash;
    }
    const seq = ++replaceApplySeq;
    const opSeq = ++batchOpSeq;
    const savedJobId = jobId;
    editorState.isBatchBusy = true;
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/replace-apply`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(applyPayload),
        }
      );
      const data = await resp.json();
      if (seq !== replaceApplySeq || opSeq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      clearReplacePreview();
      const skippedMsg =
        data.skipped_invalid > 0 ? ` (${data.skipped_invalid} dilewati karena validasi)` : "";
      showFeedback(`Ganti massal selesai: ${data.updated_count} baris diperbarui${skippedMsg}.`, "info");
      await loadUnits();
    } catch (err) {
      if (seq !== replaceApplySeq || opSeq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      if (err && err.status === 409 && err.code === "replace_preview_stale") {
        clearReplacePreview();
        showFeedback(
          err.message ||
            "Pratinjau ganti massal sudah kedaluwarsa karena data berubah. Klik Pratinjau ulang.",
          "warn"
        );
        await loadUnits();
        return;
      }
      showFeedback((err && err.message) || "Gagal menerapkan ganti massal.", "error");
    } finally {
      if (seq === replaceApplySeq && opSeq === batchOpSeq && editorState.jobId === savedJobId) {
        editorState.isBatchBusy = false;
        updateToolbarControls();
      }
    }
  }

  async function handleUndoBatch() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isBatchBusy || editorState.isSaving) {
      return;
    }
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    if (typeof bridge.openConfirmModal === "function") {
      const confirmedUndo = await bridge.openConfirmModal({
        title: "Konfirmasi Undo Batch",
        message:
          "Undo batch terakhir akan mengembalikan baris terkait dan dapat menimpa edit manual setelahnya. Lanjutkan?",
        confirmLabel: "Ya, Undo",
        cancelLabel: "Batal",
        danger: true,
      });
      if (!confirmedUndo) {
        return;
      }
    }
    const seq = ++batchOpSeq;
    const savedJobId = jobId;
    editorState.isBatchBusy = true;
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/undo-batch`,
        { method: "POST" }
      );
      const data = await resp.json();
      if (seq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      showFeedback(`Undo berhasil: ${data.affected_count} baris dikembalikan.`, "info");
      await loadUnits();
    } catch (err) {
      if (seq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      showFeedback((err && err.message) || "Gagal membatalkan batch.", "error");
    } finally {
      if (seq === batchOpSeq && editorState.jobId === savedJobId) {
        editorState.isBatchBusy = false;
        updateToolbarControls();
      }
    }
  }

  async function handleResetScopeConfirmed() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isBatchBusy || editorState.isSaving) {
      return;
    }
    if (!(await confirmDiscardDraftIfNeeded())) {
      return;
    }
    const seq = ++batchOpSeq;
    const savedJobId = jobId;
    const scope = editorState.file ? "file" : "all";
    editorState.isBatchBusy = true;
    updateToolbarControls();
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(savedJobId)}/units/reset-all`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scope, file_name: editorState.file }),
        }
      );
      const data = await resp.json();
      if (seq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      hideResetConfirm(true);
      showFeedback(`Reset selesai: ${data.affected_count} edit manual dihapus.`, "info");
      await loadUnits();
    } catch (err) {
      if (seq !== batchOpSeq || editorState.jobId !== savedJobId) {
        return;
      }
      showFeedback((err && err.message) || "Gagal mereset edit manual.", "error");
    } finally {
      if (seq === batchOpSeq && editorState.jobId === savedJobId) {
        editorState.isBatchBusy = false;
        updateToolbarControls();
      }
    }
  }

  function bindEvents() {
    const openBtn = byId("btn-open-editor");
    if (openBtn) {
      openBtn.addEventListener("click", openEditor);
    }

    const backBtn = byId("btn-editor-back");
    if (backBtn) {
      backBtn.addEventListener("click", async () => {
        if (editorState.isSaving) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        const rebuiltSummary = closeForNavigation();
        const bridge = getBridge();
        if (bridge && typeof bridge.onClose === "function") {
          bridge.onClose(rebuiltSummary);
        }
      });
    }

    const rebuildBtn = byId("btn-editor-rebuild-download");
    if (rebuildBtn) {
      rebuildBtn.addEventListener("click", handleRebuildAndDownload);
    }

    const fileListEl = byId("editor-file-list");
    if (fileListEl) {
      fileListEl.addEventListener("keydown", (e) => {
        if (typeof fileListEl.querySelectorAll !== "function") {
          return;
        }
        const items = Array.from(fileListEl.querySelectorAll(".editor-file-item"));
        if (items.length === 0) {
          return;
        }
        const currentIdx = Math.max(
          0,
          items.findIndex((el) => el === (typeof document !== "undefined" ? document.activeElement : null))
        );
        let targetIdx = -1;
        if (e.key === "ArrowDown") {
          targetIdx = Math.min(items.length - 1, currentIdx + 1);
        } else if (e.key === "ArrowUp") {
          targetIdx = Math.max(0, currentIdx - 1);
        } else if (e.key === "Home") {
          targetIdx = 0;
        } else if (e.key === "End") {
          targetIdx = items.length - 1;
        }
        if (targetIdx < 0) {
          return;
        }
        e.preventDefault();
        items.forEach((el, idx) => el.setAttribute("tabindex", idx === targetIdx ? "0" : "-1"));
        if (typeof items[targetIdx].focus === "function") {
          items[targetIdx].focus();
        }
      });
    }

    const fileSearch = byId("editor-file-search");
    if (fileSearch) {
      fileSearch.addEventListener("input", () => {
        editorState.fileQuery = fileSearch.value || "";
        renderFileSidebar();
      });
    }

    document.querySelectorAll(".editor-status-pill").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (editorState.isSaving) {
          return;
        }
        const nextStatus = (btn.dataset && btn.dataset.status) || "all";
        if (editorState.status === nextStatus) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        clearSearchTimer();
        editorState.status = nextStatus;
        editorState.offset = 0;
        editorState.activeUnitId = null;
        clearReplacePreview();
        updateToolbarControls();
        loadUnits(false, { resetScroll: true });
      });
    });

    const flagSel = byId("editor-flag-filter");
    if (flagSel) {
      flagSel.addEventListener("change", async () => {
        if (editorState.isSaving) {
          flagSel.value = editorState.flag || "";
          syncCustomSelectEl(flagSel);
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          flagSel.value = editorState.flag || "";
          syncCustomSelectEl(flagSel);
          return;
        }
        clearSearchTimer();
        editorState.flag = flagSel.value || "";
        editorState.offset = 0;
        editorState.activeUnitId = null;
        clearReplacePreview();
        updateFlagTriagePills();
        loadUnits(false, { resetScroll: true });
      });
    }

    [
      byId("btn-editor-flag-high"),
      byId("btn-editor-flag-medium"),
      byId("btn-editor-flag-low"),
    ].forEach((pill) => {
      if (!pill) {
        return;
      }
      pill.addEventListener("click", async () => {
        if (editorState.isSaving) {
          return;
        }
        const targetFlag = (pill.dataset && pill.dataset.flag) || "";
        if (!targetFlag) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        clearSearchTimer();
        editorState.flag = editorState.flag === targetFlag ? "" : targetFlag;
        editorState.offset = 0;
        editorState.activeUnitId = null;
        if (flagSel) {
          flagSel.value = editorState.flag;
          syncCustomSelectEl(flagSel);
        }
        clearReplacePreview();
        updateFlagTriagePills();
        loadUnits(false, { resetScroll: true });
      });
    });

    const textSearch = byId("editor-text-search");
    if (textSearch) {
      const scheduleTextSearch = (val) => {
        clearReplacePreview();
        clearSearchTimer();
        if (typeof window !== "undefined" && typeof window.setTimeout === "function") {
          editorState.searchTimer = window.setTimeout(async () => {
            editorState.searchTimer = null;
            if (editorState.isComposing) {
              return;
            }
            if (editorState.isSaving) {
              textSearch.value = editorState.q || "";
              return;
            }
            if (!(await confirmDiscardDraftIfNeeded())) {
              textSearch.value = editorState.q || "";
              return;
            }
            editorState.q = val;
            editorState.offset = 0;
            editorState.activeUnitId = null;
            loadUnits(false, { resetScroll: true });
          }, 250);
        } else {
          if (editorState.isComposing) {
            return;
          }
          if (editorState.isSaving) {
            textSearch.value = editorState.q || "";
            return;
          }
          Promise.resolve(confirmDiscardDraftIfNeeded()).then((confirmed) => {
            if (!confirmed) {
              textSearch.value = editorState.q || "";
              return;
            }
            editorState.q = val;
            editorState.offset = 0;
            loadUnits(false, { resetScroll: true });
          });
        }
      };
      textSearch.addEventListener("compositionstart", () => {
        editorState.isComposing = true;
        clearSearchTimer();
      });
      textSearch.addEventListener("compositionend", () => {
        editorState.isComposing = false;
        scheduleTextSearch(textSearch.value || "");
      });
      textSearch.addEventListener("input", (ev) => {
        if ((ev && ev.isComposing) || editorState.isComposing) {
          clearSearchTimer();
          return;
        }
        scheduleTextSearch(textSearch.value || "");
      });
    }

    const skippedBtn = byId("btn-skipped-inspector");
    const skippedPanel = byId("skipped-inspector-panel");
    if (skippedBtn && skippedPanel) {
      skippedBtn.addEventListener("click", async () => {
        const opening = skippedPanel.classList.contains("hidden");
        skippedPanel.classList.toggle("hidden", !opening);
        skippedBtn.setAttribute("aria-expanded", opening ? "true" : "false");
        skippedRequestSeq += 1;
        if (activeSkippedController) {
          activeSkippedController.abort();
          activeSkippedController = null;
        }
        if (!opening) {
          return;
        }
        const bridge = getBridge();
        const jobId = editorState.jobId || (bridge && bridge.getJobId());
        if (!bridge || !jobId) {
          return;
        }
        const reqSeq = skippedRequestSeq;
        const controller =
          typeof AbortController !== "undefined" ? new AbortController() : null;
        activeSkippedController = controller;
        const sumEl = byId("skipped-inspector-summary");
        const listEl = byId("skipped-inspector-list");
        try {
          const fetchOpts = controller ? { signal: controller.signal } : undefined;
          const resp = await bridge.apiFetch(
            `/api/jobs/${encodeURIComponent(jobId)}/skipped?limit=50&offset=0`,
            fetchOpts
          );
          const data = await resp.json();
          if (reqSeq !== skippedRequestSeq) {
            return;
          }
          if (sumEl) {
            sumEl.textContent =
              `Total dilewati: ${data.total || 0} unit ` +
              `(Plugin MZ: ${data.mz_plugin_commands_skipped || 0}, ` +
              `Asset-bound: ${data.commands_skipped_asset_bound || 0})`;
          }
          if (listEl) {
            const items = Array.isArray(data.items) ? data.items : [];
            const total = Number(data.total || 0);
            const rows = items.map((it) => {
              const li = document.createElement("li");
              li.className = "editor-replace-sample skipped-inspector-item";
              li.textContent = `[${it.reason}] ${it.file_name} (${it.location}): ${it.source_text}`;
              return li;
            });
            if (total > items.length) {
              const notice = document.createElement("li");
              notice.className = "editor-replace-sample skipped-inspector-item";
              notice.textContent = `Menampilkan ${items.length} dari ${total} baris yang dilewati.`;
              rows.push(notice);
            }
            listEl.replaceChildren(...rows);
          }
        } catch (err) {
          if (reqSeq !== skippedRequestSeq || (err && err.name === "AbortError")) {
            return;
          }
          if (sumEl) {
            sumEl.textContent = "Gagal memuat daftar baris yang dilewati.";
          }
          if (listEl && typeof listEl.replaceChildren === "function") {
            listEl.replaceChildren();
          }
        } finally {
          if (activeSkippedController === controller) {
            activeSkippedController = null;
          }
        }
      });
    }

    const repToggle = byId("btn-editor-replace-toggle");
    const repPanel = byId("editor-replace-panel");
    const repClose = byId("btn-editor-replace-close");
    if (repToggle && repPanel) {
      repToggle.addEventListener("click", () => {
        const opening = repPanel.classList.contains("hidden");
        repPanel.classList.toggle("hidden", !opening);
        repToggle.setAttribute("aria-expanded", opening ? "true" : "false");
        if (opening) {
          const findEl = byId("editor-replace-find");
          if (findEl && typeof findEl.focus === "function") {
            findEl.focus();
          }
        }
      });
    }
    if (repClose && repPanel && repToggle) {
      repClose.addEventListener("click", () => {
        repPanel.classList.add("hidden");
        repToggle.setAttribute("aria-expanded", "false");
        repToggle.focus();
      });
    }

    [
      "editor-replace-find",
      "editor-replace-with",
      "editor-replace-scope",
      "editor-replace-case",
      "editor-replace-word",
    ].forEach((id) => {
      const el = byId(id);
      if (el) {
        el.addEventListener("input", clearReplacePreview);
        el.addEventListener("change", clearReplacePreview);
      }
    });

    const repPreviewBtn = byId("btn-editor-replace-preview");
    if (repPreviewBtn) {
      repPreviewBtn.addEventListener("click", handleReplacePreview);
    }

    const repApplyBtn = byId("btn-editor-replace-apply");
    if (repApplyBtn) {
      repApplyBtn.addEventListener("click", handleReplaceApply);
    }

    const undoBtn = byId("btn-editor-undo");
    if (undoBtn) {
      undoBtn.addEventListener("click", handleUndoBatch);
    }

    const resetBtn = byId("btn-editor-reset-scope");
    const resetBox = byId("editor-reset-confirm");
    if (resetBtn && resetBox) {
      resetBtn.addEventListener("click", () => {
        openResetConfirm();
      });
    }

    const resetYes = byId("btn-editor-reset-confirm-yes");
    if (resetYes) {
      resetYes.addEventListener("click", handleResetScopeConfirmed);
    }
    const resetNo = byId("btn-editor-reset-confirm-no");
    if (resetNo) {
      resetNo.addEventListener("click", () => hideResetConfirm(true));
    }

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (e) => {
        if (e.defaultPrevented || e.isComposing || e.keyCode === 229) {
          return;
        }
        const confirmModal = byId("app-confirm-modal");
        const confirmOpen = Boolean(
          confirmModal && confirmModal.classList && !confirmModal.classList.contains("hidden")
        );
        const wysModal = byId("wysiwyg-preview-modal");
        const wysOpen = Boolean(
          wysModal && wysModal.classList && !wysModal.classList.contains("hidden")
        );
        if (wysOpen && !confirmOpen && e.key === "Tab") {
          const focusables = Array.from(
            wysModal.querySelectorAll(
              'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
            )
          ).filter((el) => el && typeof el.focus === "function" && (!el.classList || !el.classList.contains("hidden")));
          if (focusables.length === 0) {
            e.preventDefault();
            if (typeof wysModal.focus === "function") {
              wysModal.focus();
            }
            return;
          }
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          const active = typeof document !== "undefined" ? document.activeElement : null;
          if (e.shiftKey) {
            if (active === first || !wysModal.contains(active)) {
              e.preventDefault();
              last.focus();
            }
          } else if (active === last || !wysModal.contains(active)) {
            e.preventDefault();
            first.focus();
          }
          return;
        }
        if (e.key !== "Escape") {
          return;
        }
        if (wysOpen && !confirmOpen) {
          e.preventDefault();
          closeWysiwygPreview();
          return;
        }
        const box = byId("editor-reset-confirm");
        if (box && box.classList && !box.classList.contains("hidden")) {
          e.preventDefault();
          hideResetConfirm(true);
          return;
        }
        const repPanel = byId("editor-replace-panel");
        if (repPanel && repPanel.classList && !repPanel.classList.contains("hidden")) {
          e.preventDefault();
          repPanel.classList.add("hidden");
          const repToggle = byId("btn-editor-replace-toggle");
          if (repToggle) {
            repToggle.setAttribute("aria-expanded", "false");
            if (typeof repToggle.focus === "function") {
              repToggle.focus();
            }
          }
        }
      });
      document.addEventListener("click", (e) => {
        const box = byId("editor-reset-confirm");
        if (!box || !box.classList || box.classList.contains("hidden")) {
          return;
        }
        const target = e && e.target;
        const trigger = byId("btn-editor-reset-scope");
        const insideBox = target && typeof box.contains === "function" && box.contains(target);
        const insideTrigger =
          target && trigger && typeof trigger.contains === "function" && trigger.contains(target);
        if (!insideBox && !insideTrigger) {
          hideResetConfirm(false);
        }
      });
    }

    const prevBtn = byId("btn-editor-prev");
    if (prevBtn) {
      prevBtn.addEventListener("click", async () => {
        if (editorState.offset <= 0 || editorState.isLoading || editorState.isSaving) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        clearSearchTimer();
        editorState.offset = Math.max(0, editorState.offset - editorState.limit);
        editorState.activeUnitId = null;
        loadUnits(false, { resetScroll: true });
      });
    }

    const nextBtn = byId("btn-editor-next");
    if (nextBtn) {
      nextBtn.addEventListener("click", async () => {
        if (
          editorState.offset + editorState.units.length >= editorState.totalFiltered ||
          editorState.isLoading ||
          editorState.isSaving
        ) {
          return;
        }
        if (!(await confirmDiscardDraftIfNeeded())) {
          return;
        }
        clearSearchTimer();
        editorState.offset += editorState.limit;
        editorState.activeUnitId = null;
        loadUnits(false, { resetScroll: true });
      });
    }
  }

  let lastPreviewData = null;
  let lastPreviewFaceImg = null;
  let previewRequestSeq = 0;

  function drawTextboxScene(ctx, data, faceImg, originX, originY, boxW, boxH) {
    const layout = (data && data.layout) || {};
    const bgMode = Number(data && data.window_background);
    const pad = Math.max(12, Math.min(28, Math.round(Number(layout.padding || 36) / 2)));
    const lineH = Math.max(24, Number(layout.line_height || 36));
    const hasFace = Boolean(data && data.has_face);
    const faceIndent = hasFace ? Number(layout.face_indent || 168) : 0;

    ctx.save();
    ctx.translate(originX, originY);

    if (bgMode === 1) {
      const dimGrad = ctx.createLinearGradient(0, 0, 0, boxH);
      dimGrad.addColorStop(0, "rgba(0, 0, 0, 0)");
      dimGrad.addColorStop(0.18, "rgba(0, 0, 0, 0.62)");
      dimGrad.addColorStop(0.82, "rgba(0, 0, 0, 0.62)");
      dimGrad.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = dimGrad;
      ctx.fillRect(0, 0, boxW, boxH);
    } else if (bgMode !== 2) {
      const grad = ctx.createLinearGradient(0, 0, 0, boxH);
      grad.addColorStop(0, "rgba(28, 36, 62, 0.94)");
      grad.addColorStop(1, "rgba(12, 16, 30, 0.96)");
      ctx.fillStyle = grad;
      ctx.fillRect(0, 0, boxW, boxH);
      ctx.strokeStyle = "#e8eaed";
      ctx.lineWidth = 3;
      ctx.strokeRect(1.5, 1.5, boxW - 3, boxH - 3);
      ctx.strokeStyle = "#5f749c";
      ctx.lineWidth = 1.5;
      ctx.strokeRect(5, 5, boxW - 10, boxH - 10);
    } else {
      ctx.strokeStyle = "rgba(255, 255, 255, 0.3)";
      ctx.setLineDash([6, 4]);
      ctx.strokeRect(1, 1, boxW - 2, boxH - 2);
      ctx.setLineDash([]);
    }

    if (hasFace) {
      const fx = pad;
      const fy = Math.max(8, Math.round((boxH - 144) / 2));
      if (faceImg) {
        ctx.drawImage(faceImg, fx, fy, 144, 144);
      } else {
        ctx.fillStyle = "rgba(255, 255, 255, 0.08)";
        ctx.fillRect(fx, fy, 144, 144);
        ctx.strokeStyle = "rgba(255, 255, 255, 0.25)";
        ctx.strokeRect(fx, fy, 144, 144);
      }
    }

    const textStartX = pad + faceIndent;
    const maxWidthPx = Number(layout.max_width_px || boxW - textStartX - pad);
    const guideX = Math.min(boxW - 6, textStartX + maxWidthPx);
    ctx.strokeStyle = "rgba(255, 196, 86, 0.45)";
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(guideX, 8);
    ctx.lineTo(guideX, boxH - 8);
    ctx.stroke();
    ctx.setLineDash([]);

    const lines = Array.isArray(layout.lines) ? layout.lines : [];
    const maxLines = Number(layout.max_lines || 4);
    ctx.textBaseline = "middle";

    ctx.save();
    ctx.beginPath();
    ctx.rect(textStartX - 4, 6, Math.max(0, boxW - textStartX - 2), Math.max(0, boxH - 12));
    ctx.clip();
    for (let r = 0; r < lines.length; r += 1) {
      const row = lines[r];
      const cy = pad + r * lineH + lineH * 0.5;
      if (cy > boxH + lineH) {
        break;
      }
      if (r >= maxLines) {
        ctx.fillStyle = "rgba(220, 68, 68, 0.26)";
        ctx.fillRect(textStartX - 4, cy - lineH * 0.45, boxW - textStartX - 4, lineH * 0.9);
      }
      let cx = textStartX;
      const tokens = Array.isArray(row.tokens) ? row.tokens : [];
      for (let t = 0; t < tokens.length; t += 1) {
        const tok = tokens[t];
        const fSize = Math.max(12, Number(tok.font_size || layout.font_size || 26));
        if (tok.kind === "icon") {
          ctx.fillStyle = "#3f5378";
          ctx.fillRect(cx + 2, cy - 12, 26, 24);
          ctx.strokeStyle = "#cbd5e1";
          ctx.lineWidth = 1;
          ctx.strokeRect(cx + 2, cy - 12, 26, 24);
          ctx.fillStyle = "#f8fafc";
          ctx.font = "600 10px sans-serif";
          ctx.fillText(String(tok.text || "#"), cx + 5, cy);
          cx += Number(tok.width_px || 34);
        } else {
          ctx.font = `${fSize}px "Plus Jakarta Sans", sans-serif`;
          ctx.fillStyle = String(tok.color_hex || "#f8fafc");
          const txt = String(tok.text || "");
          ctx.fillText(txt, cx, cy);
          cx += Number(tok.width_px || ctx.measureText(txt).width);
        }
      }
      if (Number(row.overflow_px || 0) > 0) {
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 2;
        ctx.strokeRect(guideX, cy - lineH * 0.4, Math.max(8, boxW - guideX - 4), lineH * 0.8);
      }
    }
    ctx.restore();

    ctx.restore();
  }

  function drawSpeakerNamebox(ctx, speakerLabel, x, y, maxWidth, height) {
    const spLabel = String(speakerLabel || "");
    if (!spLabel) {
      return;
    }
    ctx.save();
    ctx.font = '700 18px "Plus Jakarta Sans", sans-serif';
    const boxW = Math.min(maxWidth, Math.max(120, Math.round(ctx.measureText(spLabel).width + 32)));
    ctx.fillStyle = "#202b48";
    ctx.fillRect(x, y, boxW, height);
    ctx.strokeStyle = "#e8eaed";
    ctx.lineWidth = 2;
    ctx.strokeRect(x, y, boxW, height);
    ctx.beginPath();
    ctx.rect(x + 8, y, Math.max(12, boxW - 16), height);
    ctx.clip();
    ctx.fillStyle = "#f8fafc";
    ctx.textBaseline = "middle";
    ctx.fillText(spLabel, x + 16, y + Math.round(height / 2), Math.max(12, boxW - 32));
    ctx.restore();
  }

  function renderWysiwygCanvas(data, faceImg) {
    const canvas = byId("wysiwyg-preview-canvas");
    if (!canvas || typeof canvas.getContext !== "function") {
      return;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return;
    }
    const layout = (data && data.layout) || {};
    const boxW = Math.max(480, Number(layout.box_width || 816));
    const hasSpeaker = Boolean(data && data.speaker);
    const speakerOffset = hasSpeaker ? 40 : 0;
    const rows = Math.max(4, Math.min(8, Number(layout.line_count || 4)));
    const boxH = Math.max(180, rows * Number(layout.line_height || 36) + 36);
    const dpr =
      typeof window !== "undefined" && Number(window.devicePixelRatio) > 0
        ? Math.min(3, Number(window.devicePixelRatio))
        : 1;
    const logicalH = boxH + speakerOffset;
    canvas.width = Math.round(boxW * dpr);
    canvas.height = Math.round(logicalH * dpr);
    if (typeof ctx.setTransform === "function") {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    ctx.fillStyle = "#182032";
    ctx.fillRect(0, 0, boxW, logicalH);

    if (hasSpeaker) {
      drawSpeakerNamebox(ctx, data.speaker, 12, 6, boxW - 24, 32);
    }

    drawTextboxScene(ctx, data, faceImg, 0, speakerOffset, boxW, boxH);
  }

  function renderWysiwygMetrics(data) {
    const el = byId("wysiwyg-preview-metrics");
    if (!el || !data || !data.layout) {
      return;
    }
    const layout = data.layout;
    const chips = [
      { text: `${layout.line_count}/${layout.max_lines} baris`, danger: Boolean(layout.overflow_row) },
      {
        text: `Lebar ${Math.round(layout.max_measured_px || 0)} / ${Math.round(layout.max_width_px || 0)} px`,
        danger: Number(layout.overflow_px || 0) > 0,
      },
      { text: `Font ${layout.font_size}px · Line-height ${layout.line_height}px`, danger: false },
    ];
    if (Number(layout.overflow_px || 0) > 0) {
      chips.push({ text: `Overflow +${Math.round(layout.overflow_px)} px`, danger: true });
    }
    if (layout.overflow_row) {
      chips.push({ text: "Melebihi batas 4 baris dialog", danger: true });
    }
    el.replaceChildren(
      ...chips.map((c) => {
        const span = document.createElement("span");
        span.className = c.danger ? "wysiwyg-metric-chip is-danger" : "wysiwyg-metric-chip";
        span.textContent = c.text;
        return span;
      })
    );
  }

  function loadFaceImage(faceUrl) {
    return new Promise((resolve) => {
      const bridge = getBridge();
      if (
        !faceUrl ||
        !bridge ||
        typeof bridge.apiFetch !== "function" ||
        typeof FileReader !== "function" ||
        typeof Image !== "function"
      ) {
        resolve(null);
        return;
      }
      Promise.resolve(bridge.apiFetch(faceUrl))
        .then((resp) => {
          if (!resp || !resp.ok || typeof resp.blob !== "function") {
            resolve(null);
            return null;
          }
          return resp.blob();
        })
        .then((blob) => {
          if (!blob) {
            resolve(null);
            return;
          }
          const reader = new FileReader();
          reader.onload = () => {
            const dataUrl = typeof reader.result === "string" ? reader.result : "";
            if (!dataUrl.startsWith("data:image/")) {
              resolve(null);
              return;
            }
            const img = new Image();
            img.onload = () => resolve(img);
            img.onerror = () => resolve(null);
            img.src = dataUrl;
          };
          reader.onerror = () => resolve(null);
          reader.readAsDataURL(blob);
        })
        .catch(() => resolve(null));
    });
  }

  function closeWysiwygPreview() {
    previewRequestSeq += 1;
    const modal = byId("wysiwyg-preview-modal");
    const backdrop = byId("wysiwyg-preview-backdrop");
    const wasOpen = Boolean(modal && modal.classList && !modal.classList.contains("hidden"));
    if (modal) {
      modal.classList.add("hidden");
      if (modal.dataset) {
        modal.dataset.open = "false";
      }
    }
    if (backdrop) backdrop.classList.add("hidden");
    const confirmModal = byId("app-confirm-modal");
    const confirmOpen = Boolean(
      confirmModal && confirmModal.classList && !confirmModal.classList.contains("hidden")
    );
    const bridge = getBridge();
    if (bridge && typeof bridge.syncBackgroundInert === "function") {
      bridge.syncBackgroundInert();
    } else if (!confirmOpen && document.body && document.body.classList) {
      document.body.classList.remove("modal-open");
    }
    const exportProofBtn = byId("btn-export-proof-card");
    if (exportProofBtn) {
      exportProofBtn.disabled = true;
    }
    const ret = wysiwygReturnFocus;
    const retUnitId = wysiwygReturnUnitId;
    wysiwygReturnFocus = null;
    wysiwygReturnUnitId = null;
    lastPreviewData = null;
    lastPreviewFaceImg = null;
    if (!wasOpen) {
      return;
    }
    let focusTarget = ret && ret.isConnected !== false ? ret : null;
    if (!focusTarget && retUnitId) {
      const listEl = byId("editor-unit-list");
      if (listEl && typeof listEl.querySelectorAll === "function") {
        const rows = listEl.querySelectorAll("[data-unit-id]");
        for (let i = 0; i < rows.length; i += 1) {
          const row = rows[i];
          if (row && row.dataset && row.dataset.unitId === retUnitId) {
            focusTarget = row.querySelector(".btn-preview-unit") || row.querySelector(".editor-target-preview");
            break;
          }
        }
      }
    }
    if (!focusTarget) {
      focusTarget = byId("editor-text-search") || byId("btn-editor-back");
    }
    if (focusTarget && typeof focusTarget.focus === "function") {
      try {
        focusTarget.focus();
      } catch (_err) {
        // Ignore focus errors on detached trigger nodes.
      }
    }
  }

  async function openWysiwygPreview(unit, draftText) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || !unit) {
      return;
    }
    wysiwygReturnFocus =
      typeof document !== "undefined" && document.activeElement
        ? document.activeElement
        : null;
    wysiwygReturnUnitId = unit.unit_id || null;
    lastPreviewData = null;
    lastPreviewFaceImg = null;
    const exportProofBtn = byId("btn-export-proof-card");
    if (exportProofBtn) {
      exportProofBtn.disabled = true;
    }
    const canvasEl = byId("wysiwyg-preview-canvas");
    if (canvasEl && typeof canvasEl.getContext === "function") {
      const clearCtx = canvasEl.getContext("2d");
      if (clearCtx && typeof clearCtx.clearRect === "function") {
        clearCtx.clearRect(0, 0, canvasEl.width, canvasEl.height);
      }
    }
    const metricsEl = byId("wysiwyg-preview-metrics");
    if (metricsEl && typeof metricsEl.replaceChildren === "function") {
      metricsEl.replaceChildren();
    }
    const modal = byId("wysiwyg-preview-modal");
    const backdrop = byId("wysiwyg-preview-backdrop");
    const sub = byId("wysiwyg-preview-subtitle");
    if (modal) {
      modal.classList.remove("hidden");
      if (modal.dataset) {
        modal.dataset.open = "true";
      }
    }
    if (backdrop) backdrop.classList.remove("hidden");
    if (typeof bridge.syncBackgroundInert === "function") {
      bridge.syncBackgroundInert();
    } else if (document.body && document.body.classList) {
      document.body.classList.add("modal-open");
    }
    const closeBtn = byId("btn-wysiwyg-close");
    if (closeBtn && typeof closeBtn.focus === "function") {
      closeBtn.focus();
    }
    if (sub) {
      sub.textContent = `${unit.file_name} · ${unit.location}`;
    }
    const seq = ++previewRequestSeq;
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/${encodeURIComponent(unit.unit_id)}/preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: String(draftText || "") }),
        }
      );
      const data = await resp.json();
      if (seq !== previewRequestSeq) {
        return;
      }
      const faceImg = await loadFaceImage(data.face_url);
      if (seq !== previewRequestSeq) {
        return;
      }
      lastPreviewData = data;
      lastPreviewFaceImg = faceImg;
      if (exportProofBtn) {
        exportProofBtn.disabled = false;
      }
      renderWysiwygCanvas(data, faceImg);
      renderWysiwygMetrics(data);
    } catch (_err) {
      if (seq !== previewRequestSeq) {
        return;
      }
      if (exportProofBtn) {
        exportProofBtn.disabled = true;
      }
      if (sub) {
        sub.textContent = "Gagal memuat pratinjau kotak dialog.";
      }
    }
  }

  function exportProofCardPng() {
    if (!lastPreviewData || typeof document === "undefined") {
      return;
    }
    const data = lastPreviewData;
    const card = document.createElement("canvas");
    card.width = 900;
    card.height = 520;
    const ctx = card.getContext("2d");
    if (!ctx) {
      return;
    }

    ctx.fillStyle = "#111622";
    ctx.fillRect(0, 0, card.width, card.height);
    ctx.strokeStyle = "#947451";
    ctx.lineWidth = 3;
    ctx.strokeRect(12, 12, card.width - 24, card.height - 24);

    ctx.fillStyle = "#f1f5f9";
    ctx.font = '700 24px "Fraunces", serif';
    ctx.fillText("LokaRPG Proof Card", 36, 54);
    ctx.save();
    ctx.beginPath();
    ctx.rect(36, 62, 828, 30);
    ctx.clip();
    ctx.fillStyle = "#cbd5e1";
    ctx.font = '500 15px "Plus Jakarta Sans", sans-serif';
    ctx.fillText(
      `${data.game_title || "RPG Maker"} · ${data.engine_display_name || data.engine} · ${data.file_name} (${data.location})`,
      36,
      82,
      828
    );
    ctx.restore();

    ctx.fillStyle = "#1c2438";
    ctx.fillRect(36, 104, 828, 106);
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 1;
    ctx.strokeRect(36, 104, 828, 106);
    ctx.save();
    ctx.beginPath();
    ctx.rect(36, 104, 828, 106);
    ctx.clip();
    ctx.fillStyle = "#94a3b8";
    ctx.font = '600 12px "Plus Jakarta Sans", sans-serif';
    ctx.fillText("TEKS ASLI", 52, 126);
    ctx.fillStyle = "#e2e8f0";
    ctx.font = '400 16px "Plus Jakarta Sans", sans-serif';
    const maxSrcLines = 3;
    const maxSrcWidth = 796;
    const measureW = (txt) =>
      typeof ctx.measureText === "function" ? ctx.measureText(txt).width : txt.length * 9;
    const pushWrappedWord = (outLines, cur, word) => {
      if (measureW(word) <= maxSrcWidth) {
        if (cur) {
          outLines.push(cur);
        }
        return word;
      }
      if (cur) {
        outLines.push(cur);
      }
      let active = "";
      const chars = Array.from(word);
      for (let ci = 0; ci < chars.length; ci += 1) {
        const ch = chars[ci];
        const nextChLine = active + ch;
        if (active && measureW(nextChLine) > maxSrcWidth) {
          outLines.push(active);
          active = ch;
        } else {
          active = nextChLine;
        }
      }
      return active;
    };
    const rawSrcParas = String(data.source_text || "").split(/\r?\n/);
    const wrappedSrcLines = [];
    for (let pi = 0; pi < rawSrcParas.length; pi += 1) {
      const words = rawSrcParas[pi].split(/\s+/).filter(Boolean);
      if (words.length === 0) {
        wrappedSrcLines.push("");
        continue;
      }
      let curLine = "";
      for (let wi = 0; wi < words.length; wi += 1) {
        const word = words[wi];
        const nextLine = curLine ? `${curLine} ${word}` : word;
        if (measureW(nextLine) > maxSrcWidth) {
          curLine = pushWrappedWord(wrappedSrcLines, curLine, word);
        } else {
          curLine = nextLine;
        }
      }
      if (curLine) {
        wrappedSrcLines.push(curLine);
      }
    }
    const truncatedSrc = wrappedSrcLines.length > maxSrcLines;
    const srcLines = wrappedSrcLines.slice(0, maxSrcLines);
    if (truncatedSrc && srcLines.length > 0) {
      const codePoints = Array.from(srcLines[srcLines.length - 1]);
      while (
        codePoints.length > 0 &&
        typeof ctx.measureText === "function" &&
        ctx.measureText(`${codePoints.join("")}...`).width > maxSrcWidth
      ) {
        codePoints.pop();
        while (codePoints.length > 0 && /\s/.test(codePoints[codePoints.length - 1])) {
          codePoints.pop();
        }
      }
      srcLines[srcLines.length - 1] = `${codePoints.join("").trimEnd()}...`;
    }
    srcLines.forEach((ln, idx) => {
      ctx.fillText(ln, 52, 152 + idx * 22, maxSrcWidth);
    });
    ctx.restore();

    const layout = data.layout || {};
    const hasSpeaker = Boolean(data && data.speaker);
    const speakerOffset = hasSpeaker ? 40 : 0;
    const sceneW = Math.max(480, Number(layout.box_width || 816));
    const sceneRows = Math.max(4, Math.min(8, Number(layout.line_count || 4)));
    const boxH = Math.max(180, sceneRows * Number(layout.line_height || 36) + 36);
    const sceneH = boxH + speakerOffset;
    const areaX = 36;
    const areaY = 224;
    const areaW = 828;
    const areaH = 212;
    const scale = Math.min(1, areaW / sceneW, areaH / sceneH);
    const drawX = areaX + Math.round((areaW - sceneW * scale) / 2);
    const drawY = areaY + Math.round((areaH - sceneH * scale) / 2);
    ctx.save();
    ctx.beginPath();
    ctx.rect(areaX, areaY, areaW, areaH);
    ctx.clip();
    ctx.translate(drawX, drawY);
    ctx.scale(scale, scale);
    if (hasSpeaker) {
      drawSpeakerNamebox(ctx, data.speaker, 12, 4, sceneW - 24, 32);
    }
    drawTextboxScene(ctx, data, lastPreviewFaceImg, 0, speakerOffset, sceneW, boxH);
    ctx.restore();

    const statusText =
      layout.overflow_row || Number(layout.overflow_px || 0) > 0
        ? `PERLU CEK · ${layout.line_count}/${layout.max_lines} baris · ${Math.round(layout.max_measured_px || 0)}/${Math.round(layout.max_width_px || 0)} px`
        : `AMAN · ${layout.line_count}/${layout.max_lines} baris · ${Math.round(layout.max_measured_px || 0)}/${Math.round(layout.max_width_px || 0)} px`;
    ctx.fillStyle = layout.overflow_row || Number(layout.overflow_px || 0) > 0 ? "#7f1d1d" : "#14532d";
    ctx.fillRect(36, 448, 828, 42);
    ctx.save();
    ctx.beginPath();
    ctx.rect(36, 448, 828, 42);
    ctx.clip();
    ctx.fillStyle = "#f8fafc";
    ctx.font = '600 14px "Plus Jakarta Sans", sans-serif';
    ctx.fillText(statusText, 52, 474, 796);
    ctx.restore();

    const safeUnit = String(data.unit_id || "unit").replace(/[^a-zA-Z0-9_-]/g, "_");
    const filename = `lokarpg-proof-${safeUnit}.png`;

    const triggerDownload = (href, revoke) => {
      const a = document.createElement("a");
      a.href = href;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      if (revoke && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        setTimeout(() => URL.revokeObjectURL(href), 1000);
      }
    };

    if (typeof card.toBlob === "function" && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      card.toBlob((blob) => {
        if (!blob) {
          triggerDownload(card.toDataURL("image/png"), false);
          return;
        }
        triggerDownload(URL.createObjectURL(blob), true);
      }, "image/png");
    } else if (typeof card.toDataURL === "function") {
      triggerDownload(card.toDataURL("image/png"), false);
    }
  }

  function isOpen() {
    return Boolean(editorState.isOpen);
  }

  if (typeof window !== "undefined") {
    window.LokaEditor = {
      isOpen,
      hasUnsavedChanges,
      getTextareaDraftText,
      hasDirtyTextareaDraft,
      hasDirtyArtifacts,
      markArtifactsClean,
      closeForNavigation,
      confirmDiscardDraftIfNeeded,
      openWysiwygPreview,
      exportProofCardPng,
    };
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("DOMContentLoaded", () => {
      bindEvents();
      const closeBtn = byId("btn-wysiwyg-close");
      const dismissBtn = byId("btn-wysiwyg-dismiss");
      const backdrop = byId("wysiwyg-preview-backdrop");
      const exportBtn = byId("btn-export-proof-card");
      if (closeBtn) closeBtn.addEventListener("click", closeWysiwygPreview);
      if (dismissBtn) dismissBtn.addEventListener("click", closeWysiwygPreview);
      if (backdrop) backdrop.addEventListener("click", closeWysiwygPreview);
      if (exportBtn) {
        exportBtn.disabled = true;
        exportBtn.addEventListener("click", exportProofCardPng);
      }
    });
  }
})();
