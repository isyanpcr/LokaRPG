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
  const FLAG_LABELS = {
    qa_untranslated_exact: "Belum diterjemahkan",
    qa_high_english_overlap: "Banyak kata Inggris tersisa",
    qa_still_english: "Masih berbahasa Inggris",
    qa_length_ratio: "Panjang teks janggal",
    qa_empty_translation: "Terjemahan kosong",
    qa_lost_number: "Angka berbeda",
    qa_punctuation_drift: "Tanda baca berubah",
    qa_glossary_mismatch: "Istilah glosarium tidak cocok",
    qa_repetition: "Pengulangan kata berlebih",
    qa_forbidden_word: "Kata terlarang / kaku",
    qa_forbidden_format: "Format penulisan janggal",
    qa_end_punctuation_mismatch: "Tanda baca akhir berbeda",
    qa_emoji_parity: "Emoji / emotikon berbeda",
    qa_hapax_consonant_anomaly: "Susunan huruf janggal",
    qa_choice_condition_leak: "Syarat pilihan bocor",
    qa_glued_entity: "Nama / istilah menempel",
    qa_lowercase_pronoun_boundary: "Huruf kecil di awal kalimat",
    qa_tag_leak: "Tag / kode placeholder bocor",
    qa_script_leak: "Aksara asing tersisa",
    qa_pronoun_mix: "Kata ganti tak konsisten",
    qa_midword_truncation: "Kata terpotong kode escape",
    qa_adj_sekali_warning: "Gaya bahasa terlalu kaku",
    qa_stiff_dialogue_formal_words_warning: "Kata sambung dialog kaku",
    qa_cek_kata_warning: "Perlu cek pilihan kata",
    qa_narrator_slang_warning: "Narator memakai bahasa gaul",
    editor_line_overflow: "Melebihi batas baris",
    editor_double_space: "Spasi ganda / berlebih",
    editor_unbalanced_brackets: "Kurung / kutip tak seimbang",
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
    artifactsDirty: false,
    canUndoBatch: false,
    activeUnitId: null,
    lastRebuiltSummary: null,
    searchTimer: null,
    replacePreviewReady: false,
  };

  let activeLoadController = null;
  let activeLoadSeq = 0;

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

  function formatFlagLabel(flagCode) {
    const key = String(flagCode || "");
    if (Object.prototype.hasOwnProperty.call(FLAG_LABELS, key)) {
      return FLAG_LABELS[key];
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
    if (Object.prototype.hasOwnProperty.call(FLAG_LABELS, code)) {
      return FLAG_LABELS[code];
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
    const undoBtn = byId("btn-editor-undo");
    if (undoBtn) {
      undoBtn.disabled = !editorState.canUndoBatch || editorState.isLoading;
    }
    const resetBtn = byId("btn-editor-reset-scope");
    if (resetBtn) {
      resetBtn.textContent = editorState.file ? "Reset File" : "Reset Semua";
      resetBtn.disabled = editorState.isLoading;
    }
    document.querySelectorAll(".editor-status-pill").forEach((btn) => {
      const st = btn.dataset ? btn.dataset.status : "";
      btn.setAttribute("aria-pressed", st === editorState.status ? "true" : "false");
    });
    updateDirtyBadge();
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

      btn.addEventListener("click", () => {
        if (editorState.file === opts.fileName) {
          return;
        }
        editorState.file = opts.fileName;
        editorState.offset = 0;
        editorState.activeUnitId = null;
        const scopeSel = byId("editor-replace-scope");
        if (scopeSel) {
          scopeSel.value = opts.fileName ? "file" : "all";
          syncCustomSelectEl(scopeSel);
        }
        hideResetConfirm();
        renderFileSidebar();
        loadUnits();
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
      (prev && Object.prototype.hasOwnProperty.call(counts, prev));
    sel.value = keepSelected ? prev : "";
    editorState.flag = sel.value;
    syncCustomSelectEl(sel);
  }

  function renderPagination() {
    const prevBtn = byId("btn-editor-prev");
    const nextBtn = byId("btn-editor-next");
    const infoEl = byId("editor-page-info");
    const total = editorState.totalFiltered || 0;
    const totalPages = Math.max(1, Math.ceil(total / editorState.limit));
    const currentPage = Math.floor(editorState.offset / editorState.limit) + 1;
    if (infoEl) {
      infoEl.textContent = `Halaman ${currentPage} / ${totalPages} · ${total.toLocaleString("id-ID")} baris`;
    }
    if (prevBtn) {
      prevBtn.disabled = editorState.offset <= 0 || editorState.isLoading;
    }
    if (nextBtn) {
      nextBtn.disabled =
        editorState.offset + editorState.units.length >= total || editorState.isLoading;
    }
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

  async function saveUnitEdit(unit, textarea, errorEl, options = {}) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isSaving) {
      return;
    }
    const newText = textarea.value;
    if (errorEl) {
      errorEl.textContent = "";
      errorEl.classList.add("hidden");
    }
    editorState.isSaving = true;
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/${encodeURIComponent(unit.unit_id)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ translated_text: newText }),
        }
      );
      const data = await resp.json();
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      replaceUnitInState(data.unit);

      if (options.advanceNext) {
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
      renderUnitList();
      updateToolbarControls();
      await refreshSidebarSummaryOnly();
      if (editorState.activeUnitId) {
        focusActiveTextarea();
      }
    } catch (err) {
      const msgList =
        Array.isArray(err && err.errors) && err.errors.length > 0
          ? err.errors
          : [err && err.message ? err.message : "Gagal menyimpan terjemahan."];
      if (errorEl) {
        errorEl.textContent = msgList.join(" · ");
        errorEl.classList.remove("hidden");
      }
    } finally {
      editorState.isSaving = false;
    }
  }

  async function resetSingleUnit(unit, errorEl) {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId || editorState.isSaving) {
      return;
    }
    editorState.isSaving = true;
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/${encodeURIComponent(unit.unit_id)}/reset`,
        { method: "POST" }
      );
      const data = await resp.json();
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      replaceUnitInState(data.unit);
      editorState.activeUnitId = null;
      showFeedback("Baris dikembalikan ke hasil terjemahan mesin.", "info");
      renderUnitList();
      updateToolbarControls();
      await refreshSidebarSummaryOnly();
    } catch (err) {
      if (errorEl) {
        errorEl.textContent = (err && err.message) || "Gagal mereset baris.";
        errorEl.classList.remove("hidden");
      }
    } finally {
      editorState.isSaving = false;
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

  function buildUnitRowNode(unit) {
    const isEditing = editorState.activeUnitId === unit.unit_id;
    const card = document.createElement("article");
    card.className = "editor-unit-row";
    card.dataset.unitId = unit.unit_id;
    if (isEditing) {
      card.classList.add("is-editing");
    }
    if (unit.status === "edited") {
      card.classList.add("is-edited");
    } else if (unit.status === "flagged" || unit.status === "quarantined") {
      card.classList.add("is-flagged");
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
        const flBadge = document.createElement("span");
        flBadge.className = "editor-mini-badge is-warn";
        flBadge.textContent = label;
        flBadge.title = label;
        metaRight.appendChild(flBadge);
      });
    }

    const stBadge = document.createElement("span");
    stBadge.className = STATUS_CLASS[unit.status] || "status-tag status-tag-muted";
    stBadge.textContent = STATUS_LABELS[unit.status] || unit.status;
    metaRight.appendChild(stBadge);

    head.append(metaLeft, metaRight);

    const cols = document.createElement("div");
    cols.className = "editor-unit-cols";

    const srcCol = document.createElement("div");
    srcCol.className = "editor-unit-source";
    const srcLabel = document.createElement("span");
    srcLabel.className = "editor-col-label";
    srcLabel.textContent = "Asli (EN)";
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
      textarea.value = unit.translated_text || unit.machine_text || "";
      textarea.setAttribute("aria-label", `Terjemahan unit ${unit.index + 1}`);

      const errEl = document.createElement("div");
      errEl.className = "field-error hidden";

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
      btnSave.addEventListener("click", () => saveUnitEdit(unit, textarea, errEl));

      const btnCancel = document.createElement("button");
      btnCancel.type = "button";
      btnCancel.className = "btn btn-soft btn-compact";
      btnCancel.textContent = "Batal";
      btnCancel.addEventListener("click", () => {
        editorState.activeUnitId = null;
        renderUnitList();
      });

      actions.append(btnSave, btnCancel);

      if (unit.origin === "human_edit") {
        const btnReset = document.createElement("button");
        btnReset.type = "button";
        btnReset.className = "btn btn-text-danger btn-compact";
        btnReset.textContent = "Reset ke Mesin";
        btnReset.addEventListener("click", () => resetSingleUnit(unit, errEl));
        actions.appendChild(btnReset);
      }

      const shortcutHint = document.createElement("span");
      shortcutHint.className = "editor-shortcut-hint";
      shortcutHint.textContent = "Ctrl+Enter simpan & lanjut · Esc batal · Alt+↑/↓ pindah";
      actions.appendChild(shortcutHint);

      textarea.addEventListener("keydown", (e) => {
        if (e.isComposing || e.keyCode === 229) {
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          saveUnitEdit(unit, textarea, errEl, { advanceNext: true });
          return;
        }
        if (e.key === "Escape") {
          e.preventDefault();
          editorState.activeUnitId = null;
          renderUnitList();
          return;
        }
        if (e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
          e.preventDefault();
          const nextId = findAdjacentUnitId(unit.unit_id, e.key === "ArrowDown" ? 1 : -1);
          if (nextId) {
            editorState.activeUnitId = nextId;
            renderUnitList();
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
      displayBtn.addEventListener("click", () => {
        editorState.activeUnitId = unit.unit_id;
        renderUnitList();
        focusActiveTextarea();
      });
      dstCol.appendChild(displayBtn);
    }

    cols.append(srcCol, dstCol);
    card.append(head, cols);
    return card;
  }

  function renderUnitList() {
    const listEl = byId("editor-unit-list");
    if (!listEl) {
      return;
    }
    if (editorState.units.length === 0) {
      const empty = document.createElement("p");
      empty.className = "editor-empty-state";
      empty.textContent = "Tidak ada baris terjemahan yang cocok dengan filter.";
      listEl.replaceChildren(empty);
      renderPagination();
      return;
    }
    const cards = editorState.units.map(buildUnitRowNode);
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
    try {
      const qs = new URLSearchParams({ limit: "1", offset: "0" }).toString();
      const resp = await bridge.apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/units?${qs}`);
      const data = await resp.json();
      editorState.files = Array.isArray(data.files) ? data.files : [];
      editorState.summary = data.summary || null;
      editorState.qaFlagCounts = data.qa_flag_counts || {};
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

  async function loadUnits() {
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
      editorState.units = Array.isArray(data.units) ? data.units : [];
      editorState.totalFiltered = Number(data.total_filtered || 0);
      editorState.files = Array.isArray(data.files) ? data.files : [];
      editorState.summary = data.summary || null;
      editorState.qaFlagCounts = data.qa_flag_counts || {};
      if (data.summary) {
        editorState.artifactsDirty = Boolean(data.summary.artifacts_dirty);
        editorState.canUndoBatch = Boolean(data.summary.can_undo_batch);
      }
      renderFileSidebar();
      renderFlagDropdown();
      renderUnitList();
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

  function clearReplacePreview() {
    editorState.replacePreviewReady = false;
    const applyBtn = byId("btn-editor-replace-apply");
    if (applyBtn) {
      applyBtn.disabled = true;
    }
    const box = byId("editor-replace-preview-box");
    if (box) {
      box.classList.add("hidden");
    }
  }

  function hideResetConfirm() {
    const box = byId("editor-reset-confirm");
    if (box) {
      box.classList.add("hidden");
    }
  }

  function openEditor() {
    const bridge = getBridge();
    const jobId = bridge && bridge.getJobId();
    if (!bridge || !jobId) {
      return;
    }
    const sumView = byId("result-summary-view");
    const edView = byId("result-editor-view");
    if (sumView) {
      sumView.classList.add("hidden");
    }
    if (edView) {
      edView.classList.remove("hidden");
    }
    editorState.isOpen = true;
    editorState.jobId = jobId;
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
    if (textSearch) textSearch.value = "";
    const scopeSel = byId("editor-replace-scope");
    if (scopeSel) {
      scopeSel.value = "all";
      syncCustomSelectEl(scopeSel);
    }
    const repPanel = byId("editor-replace-panel");
    if (repPanel) repPanel.classList.add("hidden");
    const repToggle = byId("btn-editor-replace-toggle");
    if (repToggle) repToggle.setAttribute("aria-expanded", "false");
    clearReplacePreview();
    hideResetConfirm();
    showFeedback("");
    loadUnits();
  }

  async function handleRebuildAndDownload() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    const btn = byId("btn-editor-rebuild-download");
    if (btn) btn.disabled = true;
    try {
      if (editorState.artifactsDirty) {
        const resp = await bridge.apiFetch(
          `/api/jobs/${encodeURIComponent(jobId)}/rebuild`,
          { method: "POST" }
        );
        const data = await resp.json();
        editorState.artifactsDirty = Boolean(data.artifacts_dirty);
        if (data.summary) {
          editorState.lastRebuiltSummary = data.summary;
        }
        updateDirtyBadge();
        showFeedback("Patch berhasil diperbarui dan siap diunduh.", "info");
      }
      await bridge.triggerPatchDownload();
    } catch (err) {
      showFeedback((err && err.message) || "Gagal membangun ulang patch.", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleReplacePreview() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    const findInput = byId("editor-replace-find");
    const withInput = byId("editor-replace-with");
    const scopeSel = byId("editor-replace-scope");
    const caseChk = byId("editor-replace-case");
    const wordChk = byId("editor-replace-word");
    if (!bridge || !jobId || !findInput) {
      return;
    }
    const find = findInput.value;
    if (!find) {
      showFeedback("Masukkan teks yang ingin dicari.", "warn");
      return;
    }
    const scope = scopeSel && scopeSel.value === "file" && editorState.file ? "file" : "all";
    if (scopeSel && scopeSel.value === "file" && !editorState.file) {
      showFeedback("Pilih file di panel kiri terlebih dahulu atau gunakan cakupan Semua file.", "warn");
      return;
    }
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/replace-preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            find,
            replace: withInput ? withInput.value : "",
            scope,
            file_name: scope === "file" ? editorState.file : null,
            case_sensitive: Boolean(caseChk && caseChk.checked),
            whole_word: Boolean(wordChk && wordChk.checked),
          }),
        }
      );
      const data = await resp.json();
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
      const applyBtn = byId("btn-editor-replace-apply");
      if (applyBtn) {
        applyBtn.disabled = !editorState.replacePreviewReady;
      }
    } catch (err) {
      showFeedback((err && err.message) || "Gagal membuat pratinjau ganti massal.", "error");
    }
  }

  async function handleReplaceApply() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    const findInput = byId("editor-replace-find");
    const withInput = byId("editor-replace-with");
    const scopeSel = byId("editor-replace-scope");
    const caseChk = byId("editor-replace-case");
    const wordChk = byId("editor-replace-word");
    if (!bridge || !jobId || !findInput || !editorState.replacePreviewReady) {
      return;
    }
    const scope = scopeSel && scopeSel.value === "file" && editorState.file ? "file" : "all";
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/replace-apply`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            find: findInput.value,
            replace: withInput ? withInput.value : "",
            scope,
            file_name: scope === "file" ? editorState.file : null,
            case_sensitive: Boolean(caseChk && caseChk.checked),
            whole_word: Boolean(wordChk && wordChk.checked),
          }),
        }
      );
      const data = await resp.json();
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      clearReplacePreview();
      const skippedMsg =
        data.skipped_invalid > 0 ? ` (${data.skipped_invalid} dilewati karena validasi)` : "";
      showFeedback(`Ganti massal selesai: ${data.updated_count} baris diperbarui${skippedMsg}.`, "info");
      await loadUnits();
    } catch (err) {
      showFeedback((err && err.message) || "Gagal menerapkan ganti massal.", "error");
    }
  }

  async function handleUndoBatch() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/undo-batch`,
        { method: "POST" }
      );
      const data = await resp.json();
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      showFeedback(`Undo berhasil: ${data.affected_count} baris dikembalikan.`, "info");
      await loadUnits();
    } catch (err) {
      showFeedback((err && err.message) || "Gagal membatalkan batch.", "error");
    }
  }

  async function handleResetScopeConfirmed() {
    const bridge = getBridge();
    const jobId = editorState.jobId || (bridge && bridge.getJobId());
    if (!bridge || !jobId) {
      return;
    }
    const scope = editorState.file ? "file" : "all";
    try {
      const resp = await bridge.apiFetch(
        `/api/jobs/${encodeURIComponent(jobId)}/units/reset-all`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scope, file_name: editorState.file }),
        }
      );
      const data = await resp.json();
      editorState.artifactsDirty = Boolean(data.artifacts_dirty);
      editorState.canUndoBatch = Boolean(data.can_undo_batch);
      editorState.lastRebuiltSummary = null;
      hideResetConfirm();
      showFeedback(`Reset selesai: ${data.affected_count} edit manual dihapus.`, "info");
      await loadUnits();
    } catch (err) {
      showFeedback((err && err.message) || "Gagal mereset edit manual.", "error");
    }
  }

  function bindEvents() {
    const openBtn = byId("btn-open-editor");
    if (openBtn) {
      openBtn.addEventListener("click", openEditor);
    }

    const backBtn = byId("btn-editor-back");
    if (backBtn) {
      backBtn.addEventListener("click", () => {
        editorState.isOpen = false;
        const bridge = getBridge();
        if (bridge && typeof bridge.onClose === "function") {
          bridge.onClose(editorState.lastRebuiltSummary);
        }
      });
    }

    const rebuildBtn = byId("btn-editor-rebuild-download");
    if (rebuildBtn) {
      rebuildBtn.addEventListener("click", handleRebuildAndDownload);
    }

    const fileSearch = byId("editor-file-search");
    if (fileSearch) {
      fileSearch.addEventListener("input", () => {
        editorState.fileQuery = fileSearch.value || "";
        renderFileSidebar();
      });
    }

    document.querySelectorAll(".editor-status-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextStatus = (btn.dataset && btn.dataset.status) || "all";
        if (editorState.status === nextStatus) {
          return;
        }
        editorState.status = nextStatus;
        editorState.offset = 0;
        editorState.activeUnitId = null;
        updateToolbarControls();
        loadUnits();
      });
    });

    const flagSel = byId("editor-flag-filter");
    if (flagSel) {
      flagSel.addEventListener("change", () => {
        editorState.flag = flagSel.value || "";
        editorState.offset = 0;
        editorState.activeUnitId = null;
        loadUnits();
      });
    }

    const textSearch = byId("editor-text-search");
    if (textSearch) {
      textSearch.addEventListener("input", () => {
        if (editorState.searchTimer !== null && typeof window !== "undefined") {
          window.clearTimeout(editorState.searchTimer);
        }
        const val = textSearch.value || "";
        if (typeof window !== "undefined" && typeof window.setTimeout === "function") {
          editorState.searchTimer = window.setTimeout(() => {
            editorState.q = val;
            editorState.offset = 0;
            editorState.activeUnitId = null;
            loadUnits();
          }, 250);
        } else {
          editorState.q = val;
          editorState.offset = 0;
          loadUnits();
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
    const resetMsg = byId("editor-reset-confirm-msg");
    if (resetBtn && resetBox) {
      resetBtn.addEventListener("click", () => {
        if (resetMsg) {
          resetMsg.textContent = editorState.file
            ? `Hapus semua edit manual di ${editorState.file}?`
            : "Hapus semua edit manual di seluruh file proyek?";
        }
        resetBox.classList.remove("hidden");
      });
    }

    const resetYes = byId("btn-editor-reset-confirm-yes");
    if (resetYes) {
      resetYes.addEventListener("click", handleResetScopeConfirmed);
    }
    const resetNo = byId("btn-editor-reset-confirm-no");
    if (resetNo) {
      resetNo.addEventListener("click", hideResetConfirm);
    }

    const prevBtn = byId("btn-editor-prev");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        if (editorState.offset <= 0 || editorState.isLoading) {
          return;
        }
        editorState.offset = Math.max(0, editorState.offset - editorState.limit);
        editorState.activeUnitId = null;
        loadUnits();
      });
    }

    const nextBtn = byId("btn-editor-next");
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        if (
          editorState.offset + editorState.units.length >= editorState.totalFiltered ||
          editorState.isLoading
        ) {
          return;
        }
        editorState.offset += editorState.limit;
        editorState.activeUnitId = null;
        loadUnits();
      });
    }
  }

  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  }
})();
