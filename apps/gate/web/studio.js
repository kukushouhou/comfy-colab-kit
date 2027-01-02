// Comfy Colab Kit — Dual-Mode Studio, Dynamic GPU Queue Hunting & 10-Channel Notification UI
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  const HEAVY_PROFILES = new Set(["minimax-h3-image", "minimax-h3-video", "qwen-image", "moss-image"]);
  // 暂时下线隐藏「运行态后台抢更高配显卡」前端入口（仅做 UI 隐藏，完整保留前后端抢卡、预热与切隧道实现代码）：
  // 下线原因：实测即便在最高级别订阅账号（Colab Pro+）下，只要当前已持有 1 台低配付费显卡（如 L4），
  // 后台再申请第 2 台高级别显卡（G4 / H100 / A100）均会被 Colab 账号前置资格校验 100% 秒拒，无法做到占着低配卡抢高配卡。
  // 暂时隐藏入口避免产生无效轮询请求；若未来 Colab 并发配额政策放宽支持双显卡并存换卡，将此开关改回 true 即可恢复。
  const ENABLE_BACKGROUND_GPU_UPGRADE_UI = false;
  const DEFAULT_GPUS = [
    { id: "L4", name: "L4", vram: "24 GB", eligible: true },
    { id: "G4", name: "G4", vram: "96 GB", eligible: true },
    { id: "A100", name: "A100", vram: "80 GB", eligible: true },
    { id: "H100", name: "H100", vram: "80 GB", eligible: true },
    { id: "T4", name: "T4", vram: "16 GB", eligible: true },
  ];

  function loadSavedMap(key) {
    try {
      const raw = localStorage.getItem(key);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
      }
    } catch (_) { /* ignore */ }
    return {};
  }

  function saveMap(key, obj) {
    try {
      localStorage.setItem(key, JSON.stringify(obj || {}));
    } catch (_) { /* ignore */ }
  }

  function loadEnhancerPref() {
    try {
      const raw = localStorage.getItem("kit.enhancer_pref");
      if (raw === "1" || raw === "true") return true;
      if (raw === "0" || raw === "false") return false;
    } catch (_) { /* ignore */ }
    return null;
  }

  function saveEnhancerPref(val) {
    try {
      localStorage.setItem("kit.enhancer_pref", val ? "1" : "0");
    } catch (_) { /* ignore */ }
  }

  const st = {
    mode: localStorage.getItem("kit.view_mode") === "pro" ? "pro" : "easy",
    enhancerPref: loadEnhancerPref(),
    preBridgeEdits: {},
    loadedProfileId: "",
    gpuQueuesByProfile: {},
    wakeGpuProfiles: loadSavedMap("kit.wake_gpu_profiles"),
    upgGpuProfiles: loadSavedMap("kit.upg_gpu_profiles"),
    cascadeCtx: null,
    cascadeSortMode: "default", // 'default' | 'latest'
    sessOpen: false,
    sessTab: "overview", // 'overview' | 'logs'
    sessLogFilter: "all", // 'all' | 'err' | 'comfyui' | 'watchdog'
    sessLogQuery: "",
    sessLogWrap: true,
    sessLogPullBusy: false,
    runtimeLogs: [],
    unseenLogErrors: 0,
    _logSeq: 0,
    _prevSessionState: "",
    _prevSessionStarted: null,
    sessExtVal: "45",
    sessExtUnit: "min",
    sessExtBusy: false,
    sessExtMsg: "",
    sessStopConfirm: false,
    sessSwitchTarget: "",
    sessSwitchPreview: null,
    sessSwitchLoading: false,
    sessSwitchBusy: false,
    sessSwitchErr: "",
    _sessSwitchSeq: 0,
    _sessStopTimer: null,
    _sessToastTimer: null,
    activeWorkflowId: "",
    preparedBridge: null,
    formProject: "",
    plainIsolating: false,
    frameError: false,
    plainLoading: null,
    plainError: false,
    hy15: null,
    h3: null,
    h3Session: null,
    widgets: [],
    seedLocked: {},
    uploadedThumbs: {},
    pendingRefUpload: null,
    jobs: [],
    selectedJobId: "",
    selectedOutIdx: 0,
    liveProgress: null,
    liveStage: null,
    livePreviewUrl: "",
    livePreviewPid: "",
    jobPipelines: {},
    liveExecByPid: {},
    latestExecPid: "",
    _fetchingJobPipelines: new Set(),
    _pipelineReqEpoch: 0,
    _jobPipelineSeq: {},
    _progRaf: 0,
    _filmstripSig: "",
    _heroRunningJobId: "",
    _heroStagesSig: "",
    _pendingTextWrites: new Map(),
    _textDebounceTimer: null,
    openAssetSlotIdx: -1,
    mobilePickerSlotIdx: -1,
    easyAdvOpen: false,
    easyFormWarn: "",
    missingReqSlotKey: "",
    dimFollowRef: {},
    refDimsCache: {},
    audioClipCache: {},
    assetFilterSrc: "all", // 'all' | 'comfy' | 'archive'
    assetSearchQuery: "",
    libraryAssets: [],
    libraryLoading: false,
    _libReqSeq: 0,
    _jobsReqSeq: 0,
    upgOpen: false,
    upgHoldMin: 10,
    upgQueue: null,
    upgQueueForGpu: "",
    upgActionBusy: false,
    _lastUpgState: "idle",
    huntAdoptBusy: false,
    huntAdoptMsg: "",
    huntAdoptTone: "",
    _huntAdoptTimer: null,
    webGpuProbing: false,
    _webGpuSilentProbing: false,
    webGpuDetected: null,
    webGpuAdopting: false,
    webGpuManualProbeBusy: false,
    webGpuNotice: "",
    webGpuNoticeTone: "",
    _webGpuInitialProbed: false,
    _webGpuLastProbeAt: 0,
    _webGpuProbeSeq: 0,
    _webGpuNoticeTimer: null,
    _sleepCardOverridden: false,
    _inHostOnRender: false,
    submitting: false,
    mobileDrawerOpen: false,
    notifyLoaded: false,
    providers: [],
    notifyPrefs: {
      sound_enabled: true,
      browser_notify: true,
      on_allocated: true,
      on_ready: true,
      on_job_completed: true,
    },
    channels: [],
    canManageNotify: true,
    editingChannelId: null,
    editorOpen: false,
    editorType: "bark",
    editorName: "",
    editorEnabled: true,
    editorConfig: {},
    _prevFetchingCount: 0,
    _prevBgFilesDone: null,
    graphFetchMenuOpen: false,
    graphBannerDismissed: false,
    _pendingLoadWfAfterFetch: "",
    _activeFetchingWf: "",
    _lastFailedFetchWf: "",
    _dismissedFetchError: "",
  };

  function isZh() {
    return (typeof lang !== "undefined" ? lang : "zh") === "zh";
  }

  function cssEsc(s) {
    return (typeof CSS !== "undefined" && typeof CSS.escape === "function")
      ? CSS.escape(String(s))
      : String(s).replace(/(["\\])/g, "\\$1");
  }

  function currentStatus() {
    return typeof S !== "undefined" ? S : null;
  }

  function applyUpgradePatch(upgPayload, extraFields = null) {
    if (typeof S !== "undefined" && S) {
      if (upgPayload && typeof upgPayload === "object") {
        S.upgrade = upgPayload;
      }
      if (extraFields && typeof extraFields === "object") {
        Object.assign(S, extraFields);
      }
    }
  }

  function effectiveUpgradeState(sOrUpg) {
    const raw = (sOrUpg && typeof sOrUpg === "object" && "upgrade" in sOrUpg)
      ? (sOrUpg.upgrade?.state || "idle")
      : (sOrUpg?.state || "idle");
    return raw === "stopping" ? "idle" : raw;
  }

  function isUpgradeUiEnabled(s) {
    if (!ENABLE_BACKGROUND_GPU_UPGRADE_UI) return false;
    return Boolean(
      s && (
        s.can_upgrade != null
          ? s.can_upgrade
          : ((s.can_wake !== false && s.can_stop !== false) || s.you?.owner)
      )
    );
  }

  function currentProfiles() {
    if (typeof profiles !== "undefined" && Array.isArray(profiles)) return profiles;
    const initP = typeof window !== "undefined" ? window.__INIT__?.profiles : null;
    if (Array.isArray(initP)) return initP;
    if (initP && Array.isArray(initP.profiles)) return initP.profiles;
    return [];
  }

  function currentSelectedProfileId() {
    return typeof selectedProfileId !== "undefined" ? selectedProfileId : "";
  }

  function currentActiveProjectId() {
    return (window.kitProjects && typeof window.kitProjects.getActiveProjectId === "function")
      ? (window.kitProjects.getActiveProjectId() || "default")
      : "default";
  }

  async function gateApi(path, opts = {}) {
    const r = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
    const j = await r.json().catch(() => ({}));
    if (r.status === 401 && (j.error === "login_required" || j.error === "setup_required")) {
      window.location.replace("/login?next=" + encodeURIComponent(window.location.pathname + window.location.search));
      throw new Error(j.message || "请先登录");
    }
    if (!r.ok) {
      const err = new Error(j.message || j.error || `HTTP ${r.status}`);
      err.status = r.status;
      err.code = j.error || "";
      err.projectId = j.project_id || "";
      throw err;
    }
    return j;
  }

  // ── Web Audio Chime & Browser Notification ───────────────────────────────
  function playChime() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      [587.33, 880, 1174.66].forEach((freq, i) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        const t0 = ctx.currentTime + i * 0.11;
        gain.gain.setValueAtTime(0.001, t0);
        gain.gain.exponentialRampToValueAtTime(0.15, t0 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, t0 + 0.25);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(t0);
        osc.stop(t0 + 0.26);
      });
    } catch (_) { /* autoplay policy */ }
  }

  function triggerBrowserNotify(payload) {
    if (!payload || payload.enabled === false) return;
    if (payload.sound_enabled !== false) playChime();
    if (payload.browser_notify !== false && "Notification" in window && Notification.permission === "granted") {
      try {
        new Notification(payload.title || "Comfy Colab Kit", {
          body: payload.body || "",
          icon: "/_gate/static/logo.svg",
        });
      } catch (_) { /* ignore */ }
    }
  }

  // ── Dynamic GPU Queue State & Persistence ────────────────────────────────
  function serverGpus() {
    const s = currentStatus();
    return (s && Array.isArray(s.gpus) && s.gpus.length) ? s.gpus : DEFAULT_GPUS;
  }

  function isHeavyProfile(pid) {
    if (HEAVY_PROFILES.has(pid)) return true;
    const p = currentProfiles().find((x) => x.id === pid);
    return Boolean(p && (p.high_mem || Number(p.size_gb_default || 0) >= 20));
  }

  function buildDefaultQueueForProfile(pid) {
    const catalog = serverGpus();
    const prof = currentProfiles().find((x) => x.id === pid);
    const preferred = [];
    if (prof) {
      if (prof.accelerator) preferred.push(String(prof.accelerator).toUpperCase());
      if (Array.isArray(prof.fallback_accelerators)) {
        for (const fb of prof.fallback_accelerators) {
          const u = String(fb || "").toUpperCase();
          if (u && !preferred.includes(u)) preferred.push(u);
        }
      }
    }
    const heavy = isHeavyProfile(pid);
    const byId = new Map(catalog.map((g) => [g.id, g]));
    const orderedIds = [];
    for (const pId of preferred) {
      if (byId.has(pId) && !orderedIds.includes(pId)) orderedIds.push(pId);
    }
    for (const g of catalog) {
      if (!orderedIds.includes(g.id)) orderedIds.push(g.id);
    }
    return orderedIds.map((id) => {
      const meta = byId.get(id) || { id, name: id, vram: "", eligible: true };
      const defaultOn = id === "T4" ? !heavy : meta.eligible !== false;
      return { id, enabled: defaultOn };
    });
  }

  function getQueueForProfile(pid) {
    const key = pid || "default";
    const catalog = serverGpus();
    let list = st.gpuQueuesByProfile[key];
    if (!list) {
      try {
        const raw = localStorage.getItem(`kit.gpu_queue.${key}`);
        if (raw) {
          const parsed = JSON.parse(raw);
          if (Array.isArray(parsed) && parsed.length) list = parsed;
        }
      } catch (_) { /* ignore */ }
    }
    if (!list) {
      list = buildDefaultQueueForProfile(key);
    }
    // Merge any newly discovered Google Colab GPUs from serverGpus() without losing saved order
    const knownIds = new Set(catalog.map((g) => g.id));
    const merged = list.filter((x) => x && knownIds.has(x.id)).map((x) => ({ id: x.id, enabled: Boolean(x.enabled) }));
    for (const g of catalog) {
      if (!merged.some((x) => x.id === g.id)) {
        const insertAt = merged.findIndex((x) => x.id === "T4");
        const item = { id: g.id, enabled: g.id === "T4" ? !isHeavyProfile(key) : g.eligible !== false };
        if (insertAt >= 0) merged.splice(insertAt, 0, item);
        else merged.push(item);
      }
    }
    if (!merged.some((x) => x.enabled) && merged.length) {
      merged[0].enabled = true;
    }
    st.gpuQueuesByProfile[key] = merged;
    return merged;
  }

  function saveQueueForProfile(pid, queue) {
    const key = pid || "default";
    st.gpuQueuesByProfile[key] = queue;
    try {
      localStorage.setItem(`kit.gpu_queue.${key}`, JSON.stringify(queue));
    } catch (_) { /* ignore */ }
  }

  function getEnabledAccelerators(pid) {
    const q = getQueueForProfile(pid || currentSelectedProfileId());
    return q.filter((x) => x.enabled).map((x) => x.id);
  }

  function isActivelyHunting() {
    const s = currentStatus();
    return Boolean(s && s.state === "allocating" && !s.accelerator);
  }

  function findProfileById(pid) {
    if (!pid) return null;
    return currentProfiles().find((p) => p.id === pid) || null;
  }

  function getGpuProfilesForWake(basePid) {
    const validIds = new Set(currentProfiles().map((p) => p.id));
    const out = {};
    for (const [gpu, pid] of Object.entries(st.wakeGpuProfiles || {})) {
      if (pid && validIds.has(pid) && pid !== basePid) {
        out[String(gpu).toUpperCase()] = pid;
      }
    }
    return out;
  }

  function getGpuProfilesForUpgrade(activePid) {
    const validIds = new Set(currentProfiles().map((p) => p.id));
    const enabledSet = new Set((st.upgQueue || []).filter((x) => x.enabled).map((x) => String(x.id).toUpperCase()));
    const out = {};
    for (const [gpu, pid] of Object.entries(st.upgGpuProfiles || {})) {
      const g = String(gpu).toUpperCase();
      if (pid && validIds.has(pid) && pid !== activePid && (!enabledSet.size || enabledSet.has(g))) {
        out[g] = pid;
      }
    }
    return out;
  }

  // ── Two-Level Cascading Model Profile Picker (Family -> Edition + Quant + Description) ──
  function parseIsoDateUtc(dateStr) {
    const m = /^(000[1-9]|00[1-9]\d|0[1-9]\d{2}|[1-9]\d{3})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/.exec(String(dateStr || "").trim());
    if (!m) return null;
    const y = Number(m[1]);
    const mo = Number(m[2]) - 1;
    const d = Number(m[3]);
    const dt = new Date(0);
    dt.setUTCHours(0, 0, 0, 0);
    dt.setUTCFullYear(y, mo, d);
    if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo || dt.getUTCDate() !== d) return null;
    return dt.getTime();
  }

  function isFreshReleaseDate(dateStr) {
    const relUtc = parseIsoDateUtc(dateStr);
    if (relUtc == null) return false;
    // Tradeoff note: _serverClockOffset is initialized to 0 and updated solely from finite server
    // epoch timestamps; comparing UTC calendar days matches Hugging Face's UTC createdAt dates
    // consistently across browser timezones.
    const nowMs = Date.now() + ((typeof _serverClockOffset === "number" ? _serverClockOffset : 0) * 1000);
    const nowObj = new Date(nowMs);
    const todayUtc = Date.UTC(nowObj.getUTCFullYear(), nowObj.getUTCMonth(), nowObj.getUTCDate());
    const diffDays = Math.floor((todayUtc - relUtc) / 86400000);
    return diffDays >= 0 && diffDays <= 30;
  }

  function formatReleaseYearMonth(dateStr) {
    const raw = String(dateStr || "").trim();
    const m = /^(\d{4}-\d{2})/.exec(raw);
    return m ? m[1] : raw;
  }

  function deriveFamilyEarliestReleaseDate(famGroup) {
    let earliest = "";
    let earliestTs = null;
    for (const p of (famGroup?.items || [])) {
      const d = String(p?.release_date || "").trim();
      const ts = parseIsoDateUtc(d);
      if (ts == null) continue;
      if (earliestTs == null || ts < earliestTs) {
        earliestTs = ts;
        earliest = d;
      }
    }
    return earliest;
  }

  function renderFamilyReleaseMonthTagHtml(earliestDateStr) {
    const raw = String(earliestDateStr || "").trim();
    if (!raw || parseIsoDateUtc(raw) == null) return "";
    const ym = formatReleaseYearMonth(raw);
    const fresh = isFreshReleaseDate(raw);
    const tip = isZh()
      ? (fresh ? `家族最早公开月份：${ym}（最早档位 ${raw}，近 30 天新发布）` : `家族最早公开月份：${ym}（最早档位 ${raw}）`)
      : (fresh ? `Earliest family release on Hugging Face: ${ym} (earliest tier ${raw}, new in 30d)` : `Earliest family release on Hugging Face: ${ym} (earliest tier ${raw})`);
    return `<span class="kit-date-tag${fresh ? " kit-date-fresh" : ""}" title="${esc(tip)}">${esc(ym)}</span>`;
  }

  function renderTierReleaseDateTagHtml(dateStr) {
    const raw = String(dateStr || "").trim();
    if (!raw || parseIsoDateUtc(raw) == null) return "";
    const fresh = isFreshReleaseDate(raw);
    const tip = isZh()
      ? (fresh ? `Hugging Face 公开日期：${raw}（近 30 天新发布）` : `Hugging Face 公开日期：${raw}`)
      : (fresh ? `Published on Hugging Face: ${raw} (new in 30d)` : `Published on Hugging Face: ${raw}`);
    return `<span class="kit-date-tag${fresh ? " kit-date-fresh" : ""}" title="${esc(tip)}">${esc(raw)}</span>`;
  }

  function groupProfilesByFamily() {
    const groups = [];
    const byFam = new Map();
    for (const p of currentProfiles()) {
      const fam = String(p.family || p.title || p.id).trim();
      let g = byFam.get(fam);
      if (!g) {
        g = { name: fam, items: [], origIdx: groups.length };
        byFam.set(fam, g);
        groups.push(g);
      }
      g.items.push(p);
    }
    if (st.cascadeSortMode === "latest") {
      return groups.map((g) => {
        const sortedItems = g.items
          .map((item, idx) => ({
            item,
            idx,
            ts: parseIsoDateUtc(item?.release_date),
          }))
          .sort((a, b) => {
            if (a.ts !== b.ts) {
              if (a.ts == null) return 1;
              if (b.ts == null) return -1;
              return b.ts - a.ts;
            }
            return a.idx - b.idx;
          })
          .map((x) => x.item);
        return { name: g.name, items: sortedItems, origIdx: g.origIdx };
      }).sort((a, b) => {
        const ta = parseIsoDateUtc(deriveFamilyEarliestReleaseDate(a));
        const tb = parseIsoDateUtc(deriveFamilyEarliestReleaseDate(b));
        if (ta !== tb) {
          if (ta == null) return 1;
          if (tb == null) return -1;
          return tb - ta;
        }
        return a.origIdx - b.origIdx;
      });
    }
    return groups;
  }

  function notifyHostMenuBackdrop() {
    if (typeof window.updateMenuBackdrop === "function") {
      window.updateMenuBackdrop();
    }
  }

  function hasOpenFloatingMenu() {
    return Boolean(st.sessOpen || st.upgOpen || st.cascadeCtx);
  }

  function isHostAuthModalOpen() {
    const tm = $("token-modal");
    const pm = $("passwd-modal");
    return Boolean(
      (tm && tm.style.display && tm.style.display !== "none")
      || (pm && pm.style.display && pm.style.display !== "none")
      || document.querySelector?.("dialog[open]")
    );
  }

  function resetSessionPopoverState({ closeOwnedCascade = true } = {}) {
    if (st._sessStopTimer) {
      clearTimeout(st._sessStopTimer);
      st._sessStopTimer = null;
    }
    // Tradeoff note: st.sessSwitchBusy is owned and cleared solely by executeHotSwitch's finally block;
    // closing the popover must not clear sessSwitchBusy while an in-flight POST /_gate/switch is pending.
    st.sessOpen = false;
    st.sessStopConfirm = false;
    st._sessSwitchSeq += 1;
    st.sessSwitchTarget = "";
    st.sessSwitchPreview = null;
    st.sessSwitchLoading = false;
    st.sessSwitchErr = "";
    const sPop = $("sess-popover");
    if (sPop) sPop.hidden = true;
    const hGpu = $("h-gpu");
    if (hGpu) {
      hGpu.classList.remove("open");
      hGpu.setAttribute("aria-expanded", "false");
    }
    if (closeOwnedCascade && st.cascadeCtx?.kind === "hot-switch") {
      st.cascadeCtx = null;
      const l1 = $("kit-cascade-l1");
      const l2 = $("kit-cascade-l2");
      if (l1) l1.hidden = true;
      if (l2) l2.hidden = true;
    }
  }

  function resetUpgradePopoverState({ closeOwnedCascade = true } = {}) {
    st.upgOpen = false;
    const uPop = $("upg-popover");
    if (uPop) uPop.hidden = true;
    $("upg-trigger-btn")?.setAttribute("aria-expanded", "false");
    if (closeOwnedCascade && st.cascadeCtx?.kind === "upg-gpu") {
      st.cascadeCtx = null;
      const l1 = $("kit-cascade-l1");
      const l2 = $("kit-cascade-l2");
      if (l1) l1.hidden = true;
      if (l2) l2.hidden = true;
    }
  }

  function closeCascadeMenu() {
    st.cascadeCtx = null;
    const l1 = $("kit-cascade-l1");
    const l2 = $("kit-cascade-l2");
    if (l1) l1.hidden = true;
    if (l2) l2.hidden = true;
    notifyHostMenuBackdrop();
  }

  function closeFloatingMenus() {
    st.cascadeCtx = null;
    const l1 = $("kit-cascade-l1");
    const l2 = $("kit-cascade-l2");
    if (l1) l1.hidden = true;
    if (l2) l2.hidden = true;
    if (st.sessOpen || st._sessStopTimer || st.sessSwitchTarget || st.sessSwitchLoading) {
      resetSessionPopoverState({ closeOwnedCascade: false });
    }
    if (st.upgOpen) {
      resetUpgradePopoverState({ closeOwnedCascade: false });
    }
    notifyHostMenuBackdrop();
  }

  function resolveCascadeAnchor(ctx) {
    if (!ctx) return null;
    if (ctx.anchorEl && ctx.anchorEl.isConnected) return ctx.anchorEl;
    if (ctx.anchorSelector) {
      const found = document.querySelector(ctx.anchorSelector);
      if (found && found.isConnected) {
        ctx.anchorEl = found;
        return found;
      }
    }
    return null;
  }

  function isCascadeAnchorUsable(anch) {
    if (!anch || !anch.isConnected) return false;
    const r = anch.getBoundingClientRect();
    return !(r.width === 0 && r.height === 0);
  }

  function liveViewportBounds() {
    const vv = window.visualViewport;
    const layoutH = window.innerHeight || document.documentElement.clientHeight || 800;
    if (vv && Number(vv.scale) > 1.01) {
      return { top: 0, height: layoutH, bottom: layoutH };
    }
    const top = Math.max(0, Number(vv?.offsetTop) || 0);
    const height = Number(vv?.height) || layoutH;
    return { top, height, bottom: top + height };
  }

  function shouldCascadeUseDrill(anchorEl) {
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const { height: vh } = liveViewportBounds();
    if (vw <= 760 || vh <= 480) return true;
    const liveAnchor = (anchorEl && anchorEl.isConnected) ? anchorEl : resolveCascadeAnchor(st.cascadeCtx);
    if (!liveAnchor) return false;
    const rect = liveAnchor.getBoundingClientRect();
    const l1W = Math.min(268, vw - 20);
    const l1Left = Math.max(10, Math.min(rect.left, vw - l1W - 10));
    const l1Right = l1Left + l1W;
    const rightSpace = vw - 10 - (l1Right + 6);
    const leftSpace = (l1Left - 6) - 10;
    return Math.max(rightSpace, leftSpace) < 300;
  }

  function positionCascadeL1(anchorEl) {
    const l1 = $("kit-cascade-l1");
    const liveAnchor = (anchorEl && anchorEl.isConnected) ? anchorEl : resolveCascadeAnchor(st.cascadeCtx);
    if (!l1 || !liveAnchor) return;
    l1.style.maxHeight = "";
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const { top: vTop, height: vh, bottom: vBottom } = liveViewportBounds();
    const minTop = vTop + 10;
    const maxBottom = vBottom - 10;
    const rect = liveAnchor.getBoundingClientRect();
    const useDrill = Boolean(st.cascadeCtx?.useDrill);
    const maxW = useDrill ? 436 : 268;
    const menuW = Math.min(maxW, vw - 20);
    l1.style.width = `${Math.round(menuW)}px`;
    const left = Math.max(10, Math.min(rect.left, vw - menuW - 10));
    l1.style.left = `${Math.round(left)}px`;
    const capH = useDrill ? 520 : 420;
    const measuredH = l1.scrollHeight ? (l1.scrollHeight + 2) : (l1.offsetHeight || 280);
    const naturalH = Math.min(capH, measuredH);
    const belowStart = Math.max(minTop, rect.bottom + 6);
    const aboveEnd = Math.min(maxBottom, rect.top - 6);
    const spaceBelow = maxBottom - belowStart;
    const spaceAbove = aboveEnd - minTop;
    let top;
    let availH;
    if (spaceBelow >= naturalH) {
      top = belowStart;
      availH = maxBottom - top;
    } else if (spaceAbove >= naturalH) {
      top = Math.max(minTop, aboveEnd - naturalH);
      availH = Math.min(aboveEnd - top, maxBottom - top);
    } else if (Math.max(spaceBelow, spaceAbove) >= 200) {
      if (spaceBelow >= spaceAbove) {
        top = belowStart;
        availH = maxBottom - top;
      } else {
        availH = Math.min(capH, spaceAbove);
        top = Math.max(minTop, aboveEnd - availH);
        availH = Math.min(aboveEnd - top, maxBottom - top);
      }
    } else {
      const clampedH = Math.min(naturalH, Math.max(48, vh - 20));
      top = Math.max(minTop, Math.min(belowStart, maxBottom - clampedH));
      availH = maxBottom - top;
    }
    const finalMaxH = Math.max(48, Math.min(capH, Math.floor(availH)));
    l1.style.maxHeight = `${finalMaxH}px`;
    l1.style.top = `${Math.round(Math.max(minTop, top))}px`;
  }

  function positionCascadeL2(rowEl) {
    const l1 = $("kit-cascade-l1");
    const l2 = $("kit-cascade-l2");
    if (!l1 || !l2 || l2.hidden) return;
    l2.style.maxHeight = "";
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const { top: vTop, height: vh, bottom: vBottom } = liveViewportBounds();
    const minTop = vTop + 10;
    const maxBottom = vBottom - 10;
    const r1 = l1.getBoundingClientRect();
    const rRow = rowEl ? rowEl.getBoundingClientRect() : r1;
    // Tradeoff note: positionCascadeL2 only runs when shouldCascadeUseDrill returned false, which
    // guarantees max(rightSpace, leftSpace) >= 300 (and body has overflow: hidden, so no root scrollbar
    // skew exists); hence !placeRight implies leftSpace >= 300 > rightSpace, and subW never overlaps l1.
    const rightSpace = vw - 10 - (r1.right + 6);
    const leftSpace = (r1.left - 6) - 10;
    const placeRight = rightSpace >= 300 && (rightSpace >= leftSpace || rightSpace >= 360);
    const sideSpace = placeRight ? rightSpace : Math.max(rightSpace, leftSpace);
    const subW = Math.max(240, Math.min(436, sideSpace, vw - 20));
    l2.style.width = `${Math.round(subW)}px`;
    const left = placeRight
      ? Math.min(r1.right + 6, vw - subW - 10)
      : Math.max(10, r1.left - subW - 6);
    l2.style.left = `${Math.round(left)}px`;
    const capH = 540;
    const measuredH = l2.scrollHeight ? (l2.scrollHeight + 2) : (l2.offsetHeight || 200);
    const naturalH = Math.min(capH, measuredH);
    const targetH = Math.min(naturalH, Math.max(48, vh - 20));
    const top = Math.max(minTop, Math.min(rRow.top - 6, maxBottom - targetH));
    const finalMaxH = Math.max(48, Math.min(capH, Math.floor(maxBottom - top)));
    l2.style.maxHeight = `${finalMaxH}px`;
    l2.style.top = `${Math.round(top)}px`;
  }

  function applyCascadeSelection(ctx, chosenPid) {
    if (!ctx) return;
    if (ctx.kind === "main") {
      if (chosenPid && typeof selectedProfileId !== "undefined") {
        selectedProfileId = chosenPid;
        if (typeof renderCustomSelect === "function") renderCustomSelect();
        window.kitStudio?.onProfileChanged(chosenPid);
      }
    } else if (ctx.kind === "wake-gpu" && ctx.gpu) {
      const sNow = currentStatus();
      const basePid = (isActivelyHunting() && sNow?.profile) ? sNow.profile : currentSelectedProfileId();
      if (!chosenPid || chosenPid === basePid) {
        delete st.wakeGpuProfiles[ctx.gpu];
      } else {
        st.wakeGpuProfiles[ctx.gpu] = chosenPid;
      }
      saveMap("kit.wake_gpu_profiles", st.wakeGpuProfiles);
      if (isActivelyHunting() && sNow?.hunt) {
        sNow.hunt.gpu_profiles = getGpuProfilesForWake(basePid);
      }
      renderGpuQueueChecklist();
      pushHotHuntUpdate(basePid);
    } else if (ctx.kind === "upg-gpu" && ctx.gpu) {
      const activePid = currentStatus()?.profile || currentSelectedProfileId();
      if (!chosenPid || chosenPid === activePid) {
        delete st.upgGpuProfiles[ctx.gpu];
      } else {
        st.upgGpuProfiles[ctx.gpu] = chosenPid;
      }
      saveMap("kit.upg_gpu_profiles", st.upgGpuProfiles);
      syncHeaderAndViewport();
    } else if (ctx.kind === "hot-switch") {
      const activePid = currentStatus()?.profile || "";
      if (!chosenPid || chosenPid === activePid) {
        st.sessSwitchTarget = "";
        st.sessSwitchPreview = null;
        st.sessSwitchLoading = false;
        st.sessSwitchErr = "";
        const pop = $("sess-popover");
        if (pop && !pop.hidden && currentStatus()) renderSessionPopoverBody(pop, currentStatus(), true);
      } else {
        loadHotSwitchPreview(chosenPid);
      }
    }
    closeCascadeMenu();
  }

  const MODALITY_ORDER = ["img", "vid", "aud", "3d"];

  function deriveWorkflowModalities(prof, wf) {
    const wfText = `${wf?.id || ""} ${wf?.short_title || ""} ${wf?.title || ""}`;
    const found = new Set();
    if (/有声|声道|立体声|音频|配音|\baudio\b|\bstereo\b|\bsound\b|\bvoice\b|\btts\b/i.test(wfText)) {
      found.add("aud");
    }
    if (/(?:^|[\s\-_（(·/])3d(?:$|[\s\-_）)·/])|网格|\bmesh\b|triposr|hunyuan3d/i.test(wfText)) {
      found.add("3d");
    }
    if (/视频|续接|续写|video|t2v|i2v|ti2v|r2v|ref2v|fl2v|v2v|ltxv|wan2/i.test(wfText)) {
      found.add("vid");
    }
    const wfImgText = wfText.replace(/首帧图生视频|图生视频|首帧图|参考图生视频/g, "");
    if (/文生图|图生图|生图|改图|图像|图片|重绘|海报|排版|上色|放大|修复|t2i|i2i|img2img|inpaint|upscale|(?<!video[-_ ])edit|\bimage\b/i.test(wfImgText)) {
      found.add("img");
    }
    if (!found.size && prof) {
      const pText = `${prof.id || ""} ${prof.family || ""} ${prof.title || ""} ${prof.description || ""}`;
      if (/有声|声道|立体声|\baudio\b/i.test(pText)) found.add("aud");
      if (/(?:^|[\s\-_（(·/])3d(?:$|[\s\-_）)·/])|\bmesh\b/i.test(pText)) found.add("3d");
      if (/视频|video|ltx|wan\b/i.test(pText)) found.add("vid");
      const pImgText = pText.replace(/图生视频|文生\/图生/g, "");
      if (/文生图|图生图|生图|改图|图像|图片|image|flux|sd\b|moss/i.test(pImgText)) found.add("img");
    }
    if (!found.size) found.add("img");
    return MODALITY_ORDER.filter((m) => found.has(m));
  }

  function deriveProfileModalities(prof) {
    const found = new Set();
    const wfs = Array.isArray(prof?.workflows) ? prof.workflows : [];
    if (wfs.length) {
      for (const wf of wfs) {
        for (const m of deriveWorkflowModalities(prof, wf)) found.add(m);
      }
    } else {
      for (const m of deriveWorkflowModalities(prof, null)) found.add(m);
    }
    return MODALITY_ORDER.filter((m) => found.has(m));
  }

  function deriveFamilyModalities(famGroup) {
    const found = new Set();
    for (const p of (famGroup?.items || [])) {
      for (const m of deriveProfileModalities(p)) found.add(m);
    }
    return MODALITY_ORDER.filter((m) => found.has(m));
  }

  function deriveFamilyStyleTags(famGroup) {
    const out = [];
    for (const p of (famGroup?.items || [])) {
      for (const tag of (Array.isArray(p?.tags) ? p.tags : [])) {
        const s = String(tag || "").trim();
        if (s && !out.includes(s)) out.push(s);
      }
    }
    return out;
  }

  function modalityLabel(mod) {
    if (isZh()) {
      if (mod === "vid") return "视频";
      if (mod === "aud") return "有声";
      if (mod === "3d") return "3D";
      return "图片";
    }
    if (mod === "vid") return "Video";
    if (mod === "aud") return "Audio";
    if (mod === "3d") return "3D";
    return "Image";
  }

  function renderModalityTagsHtml(mods) {
    return (mods || []).map((m) => `<span class="kit-mod-tag kit-mod-${esc(m)}">${esc(modalityLabel(m))}</span>`).join("");
  }

  function deriveFamilyVendor(famGroup) {
    for (const p of (famGroup?.items || [])) {
      const v = String(p?.vendor || "").trim();
      if (v) return v;
    }
    return "";
  }

  function renderVendorTagHtml(vendor) {
    const v = String(vendor || "").trim();
    return v ? `<span class="kit-vendor-tag">${esc(v)}</span>` : "";
  }

  function renderStyleTagsHtml(tags) {
    return (Array.isArray(tags) ? tags : [])
      .map((s) => String(s || "").trim())
      .filter(Boolean)
      .map((s) => `<span class="kit-style-tag">${esc(s)}</span>`)
      .join("");
  }

  function extractProfileWorkflowChips(prof) {
    const wfs = Array.isArray(prof?.workflows) ? prof.workflows : [];
    if (wfs.some((w) => w.hy15)) {
      const labels = isZh() ? ["文生视频 / 首帧图生视频", "480p 快速试片", "720p 快速", "720p 精细"]
        : ["Text / Image to Video", "480p Preview", "720p Fast", "720p Fine"];
      return labels.map((label) => ({ label, full: label, mods: ["vid"], opt: false }));
    }
    const baseCounts = new Map();
    const rawItems = wfs.map((wf) => {
      const full = String(wf?.title || wf?.id || "").trim();
      const explicit = String(wf?.short_title || "").trim();
      const base = explicit || full.split(/[（(]/, 1)[0].trim() || String(wf?.id || "");
      baseCounts.set(base, (baseCounts.get(base) || 0) + 1);
      return { wf, full, explicit, base };
    });
    const chips = [];
    const seen = new Set();
    for (const item of rawItems) {
      let label = item.base;
      if (!item.explicit && (baseCounts.get(item.base) || 0) > 1) {
        const m = item.full.match(/[（(]([^）)]+)[）)]/);
        if (m && m[1]) {
          const hint = m[1].split(/[·/]/, 1)[0].trim().split(/\s+/).slice(0, 2).join(" ");
          if (hint && hint.length <= 16 && !label.includes(hint)) {
            label = `${label} · ${hint}`;
          }
        }
      }
      const opt = Boolean(item.wf?.optional);
      const dedupKey = `${label}|${opt ? "1" : "0"}`;
      if (seen.has(dedupKey)) continue;
      seen.add(dedupKey);
      chips.push({
        label,
        full: item.full,
        opt,
        mods: deriveWorkflowModalities(prof, item.wf),
      });
    }
    return chips;
  }

  function allTiersShareWorkflows(famGroup) {
    const items = famGroup?.items || [];
    if (items.length <= 1) return false;
    const sigOf = (p) => JSON.stringify(
      extractProfileWorkflowChips(p).map((c) => [c.label, c.opt, c.mods])
    );
    const first = sigOf(items[0]);
    return items.every((p) => sigOf(p) === first);
  }

  function allTiersShareTags(famGroup) {
    const items = famGroup?.items || [];
    if (items.length <= 1) return true;
    const sigOf = (p) => JSON.stringify(
      (Array.isArray(p?.tags) ? p.tags : []).map((s) => String(s || "").trim()).filter(Boolean)
    );
    const first = sigOf(items[0]);
    return items.every((p) => sigOf(p) === first);
  }

  function renderWorkflowChipsHtml(chips) {
    if (!Array.isArray(chips) || !chips.length) return "";
    const primaryOf = (c) => {
      if (c.mods.includes("vid")) return "vid";
      if (c.mods.includes("3d")) return "3d";
      if (c.mods.includes("img")) return "img";
      if (c.mods.includes("aud")) return "aud";
      return "img";
    };
    const renderFlat = (list) => {
      const req = list.filter((c) => !c.opt);
      const opt = list.filter((c) => c.opt);
      const optPrefix = isZh() ? "可选·" : "Opt·";
      const optTipPrefix = isZh() ? "按需下载：" : "On-demand: ";
      return `
        <div class="kit-wf-chips">
          ${req.map((c) => `<span class="kit-wf-chip" title="${esc(c.full)}">${esc(c.label)}</span>`).join("")}
          ${opt.map((c) => `<span class="kit-wf-chip kit-wf-chip-opt" title="${esc(optTipPrefix + c.full)}">${esc(optPrefix + c.label)}</span>`).join("")}
        </div>
      `;
    };
    const groups = [...new Set(chips.map(primaryOf))];
    if (groups.length <= 1) return renderFlat(chips);
    const order = ["img", "vid", "aud", "3d"].filter((g) => groups.includes(g));
    return `
      <div class="kit-wf-groups">
        ${order.map((g) => `
          <div class="kit-wf-group">
            <span class="kit-mod-tag kit-mod-${esc(g)}">${esc(modalityLabel(g))}</span>
            ${renderFlat(chips.filter((c) => primaryOf(c) === g))}
          </div>
        `).join("")}
      </div>
    `;
  }

  function formatProfileBadgesHtml(p) {
    if (!p) return "";
    const modHtml = renderModalityTagsHtml(deriveProfileModalities(p));
    const styleHtml = renderStyleTagsHtml(p.tags);
    const quantHtml = p.quant ? `<span class="kit-quant-badge">${esc(p.quant)}</span>` : "";
    return `${modHtml}${styleHtml}${quantHtml}`;
  }

  function formatProfileSummaryLine(p) {
    if (!p) return "";
    const chips = extractProfileWorkflowChips(p);
    const reqLabels = chips.filter((c) => !c.opt).map((c) => c.label);
    const optCount = chips.filter((c) => c.opt).length;
    const sizePart = p.size_gb_default != null ? `~${p.size_gb_default} GB` : "";
    const rawDate = String(p.release_date || "").trim();
    const datePart = parseIsoDateUtc(rawDate) != null ? rawDate : "";
    if (reqLabels.length) {
      const shown = reqLabels.slice(0, 4).join(" / ");
      const more = reqLabels.length > 4
        ? (isZh() ? ` 等 ${reqLabels.length} 项` : ` +${reqLabels.length - 4}`)
        : (optCount > 0 ? (isZh() ? ` (+${optCount} 可选)` : ` (+${optCount} opt)`) : "");
      return [shown + more, sizePart, datePart].filter(Boolean).join(" · ");
    }
    return [p.description || "", sizePart, datePart].filter(Boolean).join(" · ");
  }

  function buildCascadeTierButtonHtml(p, isSelected, opts = {}) {
    const showWorkflows = opts.showWorkflows !== false;
    const showTierMods = Boolean(opts.showTierMods);
    const showTierTags = Boolean(opts.showTierTags);
    const quantHtml = p.quant ? `<span class="kit-quant-badge">${esc(p.quant)}</span>` : "";
    const modHtml = showTierMods ? renderModalityTagsHtml(deriveProfileModalities(p)) : "";
    const styleHtml = showTierTags ? renderStyleTagsHtml(p.tags) : "";
    const dateHtml = renderTierReleaseDateTagHtml(p.release_date);
    const tierLabel = p.short_title || p.title || p.id;
    const wfHtml = showWorkflows ? renderWorkflowChipsHtml(extractProfileWorkflowChips(p)) : "";
    const sizeTxt = p.size_gb_default != null ? `~${p.size_gb_default} GB` : "";
    return `
      <button type="button" class="kit-cas-tier ${isSelected ? "active" : ""}" data-cas-pid="${esc(p.id)}">
        <div class="kit-cas-tier-top">
          <span class="kit-cas-tier-title"><span>${esc(tierLabel)}</span>${quantHtml}${modHtml}${styleHtml}</span>
          <span class="kit-cas-tier-right">
            ${dateHtml}
            ${sizeTxt ? `<span class="kit-cas-tier-size">${esc(sizeTxt)}</span>` : ""}
            ${isSelected ? `<span style="color:var(--y);font-weight:700;font-size:12px">✓</span>` : ""}
          </span>
        </div>
        ${p.description ? `<div class="kit-cas-tier-desc">${esc(p.description)}</div>` : ""}
        ${wfHtml}
      </button>
    `;
  }

  function buildCascadeSharedStripHtml(famGroup) {
    if (!allTiersShareWorkflows(famGroup)) return "";
    const chips = extractProfileWorkflowChips(famGroup.items[0]);
    if (!chips.length) return "";
    const hasOpt = chips.some((c) => c.opt);
    const stripTitle = isZh()
      ? (hasOpt ? "包含工作流（实线默认 · 虚线按需）" : "包含工作流")
      : (hasOpt ? "Workflows (solid: default · dashed: on-demand)" : "Workflows");
    return `
      <div class="kit-cas-wf-strip">
        <div class="kit-cas-wf-strip-lbl">${esc(stripTitle)}</div>
        ${renderWorkflowChipsHtml(chips)}
      </div>
    `;
  }

  function renderCascadeL2(famGroup, rowEl) {
    const ctx = st.cascadeCtx;
    const l2 = $("kit-cascade-l2");
    if (!ctx || !l2 || !famGroup) return;
    const shared = allTiersShareWorkflows(famGroup);
    const famVendorHtml = renderVendorTagHtml(deriveFamilyVendor(famGroup));
    const famModsHtml = renderModalityTagsHtml(deriveFamilyModalities(famGroup));
    const famStyleHtml = renderStyleTagsHtml(deriveFamilyStyleTags(famGroup));
    l2.innerHTML = `
      <div class="kit-cas-head">
        <span class="kit-cas-head-left">
          <span>${esc(famGroup.name)}</span>
          ${famVendorHtml}
          ${famModsHtml}
          ${famStyleHtml}
        </span>
        <span class="kit-cas-head-cnt">${isZh() ? `${famGroup.items.length} 个版本` : `${famGroup.items.length} tier(s)`}</span>
      </div>
      ${shared ? buildCascadeSharedStripHtml(famGroup) : ""}
      ${famGroup.items.map((p) => buildCascadeTierButtonHtml(p, p.id === ctx.currentPid, {
        showWorkflows: !shared,
        showTierMods: !shared && famGroup.items.length > 1,
        showTierTags: !allTiersShareTags(famGroup),
      })).join("")}
    `;
    l2.scrollTop = 0;
    l2.hidden = false;
    l2.querySelectorAll("[data-cas-pid]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        applyCascadeSelection(ctx, btn.dataset.casPid);
      };
    });
    positionCascadeL2(rowEl);
  }

  function renderCascadeMenu() {
    const ctx = st.cascadeCtx;
    const l1 = $("kit-cascade-l1");
    const l2 = $("kit-cascade-l2");
    if (!ctx || !l1 || !l2) return;
    const groups = groupProfilesByFamily();
    if (!groups.length) {
      closeCascadeMenu();
      return;
    }
    const isNarrow = shouldCascadeUseDrill(ctx.anchorEl);
    ctx.useDrill = isNarrow;
    if (!isNarrow) ctx.mobileDrill = false;
    const curGroup = groups.find((g) => g.items.some((p) => p.id === ctx.currentPid)) || groups[0];
    if (!ctx.activeFamily) ctx.activeFamily = curGroup.name;

    // Mobile drill-down into Level 2
    if (isNarrow && ctx.mobileDrill) {
      const famGroup = groups.find((g) => g.name === ctx.activeFamily) || curGroup;
      const shared = allTiersShareWorkflows(famGroup);
      l2.hidden = true;
      l1.innerHTML = `
        <div class="kit-cas-head">
          <button type="button" class="kit-cas-back" id="kit-cas-back-btn">← ${isZh() ? "返回模型列表" : "Back"}</button>
          <span class="kit-cas-head-left">
            <span>${esc(famGroup.name)}</span>
            ${renderVendorTagHtml(deriveFamilyVendor(famGroup))}
            ${renderModalityTagsHtml(deriveFamilyModalities(famGroup))}
            ${renderStyleTagsHtml(deriveFamilyStyleTags(famGroup))}
          </span>
        </div>
        ${shared ? buildCascadeSharedStripHtml(famGroup) : ""}
        ${famGroup.items.map((p) => buildCascadeTierButtonHtml(p, p.id === ctx.currentPid, {
          showWorkflows: !shared,
          showTierMods: !shared && famGroup.items.length > 1,
          showTierTags: !allTiersShareTags(famGroup),
        })).join("")}
      `;
      l1.hidden = false;
      positionCascadeL1(ctx.anchorEl);
      const backBtn = l1.querySelector("#kit-cas-back-btn");
      if (backBtn) {
        backBtn.onclick = (e) => {
          e.stopPropagation();
          ctx.mobileDrill = false;
          renderCascadeMenu();
          l1.scrollTop = 0;
        };
      }
      l1.querySelectorAll("[data-cas-pid]").forEach((btn) => {
        btn.onclick = (e) => {
          e.stopPropagation();
          applyCascadeSelection(ctx, btn.dataset.casPid);
        };
      });
      return;
    }

    const resetLabel = ctx.kind === "wake-gpu"
      ? (isZh() ? "默认（跟随上方运行预设）" : "Default (Follow main profile)")
      : ctx.kind === "upg-gpu"
        ? (isZh() ? "默认（保持当前运行模型）" : "Default (Keep active model)")
        : "";
    const resetHtml = resetLabel
      ? `<button type="button" class="kit-cas-item ${!ctx.hasOverride ? "active" : ""}" data-cas-reset="1">
          <span class="kit-cas-fam-left"><span class="kit-cas-fam-name">${esc(resetLabel)}</span></span>
          ${!ctx.hasOverride ? `<span style="color:var(--y);font-weight:700;font-size:12px">✓</span>` : ""}
        </button>`
      : "";

    const headTitle = ctx.kind === "hot-switch"
      ? (isZh() ? "原地切换模型预设" : "Switch Model")
      : ctx.gpu
        ? (isZh() ? `为 ${ctx.gpu} 指定模型预设` : `Model for ${ctx.gpu}`)
        : (isZh() ? "选择模型家族" : "Select Model Family");
    const sortAria = isZh() ? "模型列表排序" : "Sort models";
    const sortDefaultLbl = isZh() ? "默认" : "Default";
    const sortLatestLbl = isZh() ? "最新" : "Latest";
    const isLatestSort = st.cascadeSortMode === "latest";
    const sortSwitchHtml = `
      <span class="kit-cas-sort" role="group" aria-label="${esc(sortAria)}">
        <button type="button" class="kit-cas-sort-btn ${!isLatestSort ? "active" : ""}" data-cas-sort="default" aria-pressed="${!isLatestSort ? "true" : "false"}">${esc(sortDefaultLbl)}</button>
        <button type="button" class="kit-cas-sort-btn ${isLatestSort ? "active" : ""}" data-cas-sort="latest" aria-pressed="${isLatestSort ? "true" : "false"}">${esc(sortLatestLbl)}</button>
      </span>
    `;

    l1.innerHTML = `
      <div class="kit-cas-head"><span class="kit-cas-head-title">${esc(headTitle)}</span>${sortSwitchHtml}</div>
      ${resetHtml}
      ${groups.map((g, idx) => {
        const hasSelected = g.items.some((p) => p.id === ctx.currentPid) && (ctx.kind === "main" || ctx.kind === "hot-switch" || ctx.hasOverride);
        const isHovered = !isNarrow && g.name === ctx.activeFamily;
        const badgeHtml = g.items.length > 1
          ? `<span class="kit-cas-fam-cnt">${isZh() ? `${g.items.length} 档` : `${g.items.length}`}</span>`
          : (g.items[0].quant ? `<span class="kit-quant-badge">${esc(g.items[0].quant)}</span>` : "");
        const modHtml = renderModalityTagsHtml(deriveFamilyModalities(g));
        const styleHtml = renderStyleTagsHtml(deriveFamilyStyleTags(g));
        const dateHtml = renderFamilyReleaseMonthTagHtml(deriveFamilyEarliestReleaseDate(g));
        return `
          <button type="button" class="kit-cas-item kit-cas-fam-row ${hasSelected ? "active" : ""} ${isHovered ? "hovered" : ""}" data-cas-fam-idx="${idx}">
            <span class="kit-cas-fam-top">
              <span class="kit-cas-fam-name">${esc(g.name)}</span>
              <span class="kit-cas-fam-right">
                ${badgeHtml}
                <span class="kit-cas-fam-cnt">›</span>
              </span>
            </span>
            <span class="kit-cas-fam-tags">${modHtml}${styleHtml}${dateHtml}</span>
          </button>
        `;
      }).join("")}
    `;
    l1.hidden = false;
    positionCascadeL1(ctx.anchorEl);

    l1.querySelectorAll("[data-cas-sort]").forEach((sBtn) => {
      sBtn.onclick = (e) => {
        e.stopPropagation();
        const nextMode = sBtn.dataset.casSort === "latest" ? "latest" : "default";
        if (st.cascadeSortMode === nextMode) return;
        st.cascadeSortMode = nextMode;
        if (nextMode === "latest") {
          const nextGroups = groupProfilesByFamily();
          if (nextGroups.length) {
            ctx.activeFamily = nextGroups[0].name;
          }
        }
        renderCascadeMenu();
        if (nextMode === "latest") {
          l1.scrollTop = 0;
          const firstRow = l1.querySelector('[data-cas-fam-idx="0"]');
          if (!isNarrow && firstRow && !$("kit-cascade-l2")?.hidden) {
            positionCascadeL2(firstRow);
          }
        } else {
          const actRow = l1.querySelector(".kit-cas-fam-row.hovered") || l1.querySelector(".kit-cas-fam-row.active");
          actRow?.scrollIntoView?.({ block: "nearest" });
          if (!isNarrow && actRow && !$("kit-cascade-l2")?.hidden) {
            positionCascadeL2(actRow);
          }
        }
        l1.querySelector(`[data-cas-sort="${nextMode}"]`)?.focus?.({ preventScroll: true });
      };
    });

    const resetBtn = l1.querySelector("[data-cas-reset]");
    if (resetBtn) {
      resetBtn.onmouseenter = () => {
        if (!isNarrow) l2.hidden = true;
      };
      resetBtn.onclick = (e) => {
        e.stopPropagation();
        applyCascadeSelection(ctx, "");
      };
    }

    const famBtns = l1.querySelectorAll("[data-cas-fam-idx]");
    famBtns.forEach((btn) => {
      const idx = Number(btn.dataset.casFamIdx);
      const famGroup = groups[idx];
      btn.onmouseenter = () => {
        if (isNarrow || !famGroup) return;
        ctx.activeFamily = famGroup.name;
        famBtns.forEach((b) => b.classList.toggle("hovered", b === btn));
        renderCascadeL2(famGroup, btn);
      };
      btn.onclick = (e) => {
        e.stopPropagation();
        if (!famGroup) return;
        ctx.activeFamily = famGroup.name;
        if (isNarrow) {
          ctx.mobileDrill = true;
          renderCascadeMenu();
          l1.scrollTop = 0;
          return;
        }
        if (famGroup.items.length === 1) {
          applyCascadeSelection(ctx, famGroup.items[0].id);
        } else {
          renderCascadeL2(famGroup, btn);
        }
      };
    });

    if (!isNarrow) {
      const activeIdx = Math.max(0, groups.findIndex((g) => g.name === ctx.activeFamily));
      const activeBtn = l1.querySelector(`[data-cas-fam-idx="${activeIdx}"]`);
      if (groups[activeIdx]) {
        renderCascadeL2(groups[activeIdx], activeBtn || l1);
      }
    } else {
      l2.hidden = true;
    }
  }

  function openCascadeMenu(opts) {
    const gNorm = opts.gpu || "";
    if (st.cascadeCtx && st.cascadeCtx.kind === opts.kind && st.cascadeCtx.gpu === gNorm && !$("kit-cascade-l1")?.hidden) {
      closeCascadeMenu();
      return;
    }
    if (opts.kind === "hot-switch") {
      if (typeof window.closeAllMenus === "function") window.closeAllMenus({ keepStudio: true });
      if (st.upgOpen) resetUpgradePopoverState({ closeOwnedCascade: false });
    } else if (opts.kind === "upg-gpu") {
      if (typeof window.closeAllMenus === "function") window.closeAllMenus({ keepStudio: true });
      if (st.sessOpen || st._sessStopTimer || st.sessSwitchTarget || st.sessSwitchLoading) {
        resetSessionPopoverState({ closeOwnedCascade: false });
      }
    } else if (typeof window.closeAllMenus === "function") {
      window.closeAllMenus();
    }
    const sel = opts.anchorSelector || (opts.kind === "main"
      ? "#prof-trigger"
      : opts.kind === "wake-gpu"
        ? `[data-wake-prof-gpu="${gNorm}"]`
        : `[data-upg-prof-gpu="${gNorm}"]`);
    st.cascadeCtx = {
      kind: opts.kind,
      gpu: gNorm,
      anchorEl: opts.anchorEl,
      anchorSelector: sel,
      currentPid: opts.currentPid || "",
      hasOverride: Boolean(opts.hasOverride),
      activeFamily: "",
      mobileDrill: false,
      useDrill: false,
    };
    renderCascadeMenu();
    const l1 = $("kit-cascade-l1");
    if (l1) l1.scrollTop = 0;
    notifyHostMenuBackdrop();
  }

  function formatGpuProfileChipHtml(overrideProf, defaultText, baseProf = null) {
    if (!overrideProf) {
      return `<span class="gpu-prof-chip-txt">${esc(defaultText)}</span><span>▾</span>`;
    }
    const sameFam = Boolean(
      baseProf &&
      baseProf.family &&
      overrideProf.family &&
      baseProf.family === overrideProf.family
    );
    const labelTxt = (sameFam && overrideProf.short_title) ? overrideProf.short_title : overrideProf.title;
    const q = overrideProf.quant ? `<span class="kit-quant-badge">${esc(overrideProf.quant)}</span>` : "";
    return `<span class="gpu-prof-chip-left"><span class="gpu-prof-chip-txt">${esc(labelTxt)}</span>${q}</span><span>▾</span>`;
  }

  async function pushHotHuntUpdate(pid) {
    if (!isActivelyHunting()) return;
    const accels = getEnabledAccelerators(pid);
    if (!accels.length) return;
    try {
      await gateApi("/_gate/wake/queue", {
        method: "POST",
        body: JSON.stringify({
          profile: pid,
          accelerators: accels,
          gpu_profiles: getGpuProfilesForWake(pid),
        }),
      });
    } catch (e) {
      const errEl = $("err");
      if (errEl) errEl.textContent = e.message;
    }
  }

  function renderGpuQueueChecklist() {
    const box = $("gpu-queue-list");
    if (!box) return;
    const s = currentStatus();
    const hunting = isActivelyHunting();
    const pid = (hunting && s?.profile) ? s.profile : (currentSelectedProfileId() || s?.profile || "default");
    const queue = getQueueForProfile(pid);
    const catalogMap = new Map(serverGpus().map((g) => [g.id, g]));
    const hasServerMap = Boolean(hunting && s?.hunt && s.hunt.gpu_profiles && typeof s.hunt.gpu_profiles === "object");
    const serverHuntMap = hasServerMap ? s.hunt.gpu_profiles : null;
    if (hasServerMap) {
      // Keep local wake overrides synchronized with authoritative active-hunt server state
      st.wakeGpuProfiles = Object.assign({}, serverHuntMap);
      saveMap("kit.wake_gpu_profiles", st.wakeGpuProfiles);
    }

    const titleEl = $("gpu-queue-title");
    if (titleEl) titleEl.textContent = isZh() ? "候选显卡与顺序" : "Candidate GPUs & Order";

    const cuEl = $("gpu-cu-pill");
    if (cuEl) {
      const bal = s?.cu?.balance;
      cuEl.textContent = bal != null ? (isZh() ? `余额 ${Number(bal).toFixed(1)} CU` : `${Number(bal).toFixed(1)} CU`) : "";
    }

    const sig = JSON.stringify({
      pid,
      hunting,
      lang: isZh() ? "zh" : "en",
      profsLen: currentProfiles().length,
      q: queue.map((item) => {
        const meta = catalogMap.get(item.id) || {};
        const ov = hasServerMap ? (serverHuntMap[item.id] || "") : (st.wakeGpuProfiles[item.id] || "");
        return [item.id, item.enabled, meta.vram || "", ov];
      }),
    });
    if (box.dataset.structKey === sig && box.children.length > 0) {
      return;
    }
    box.dataset.structKey = sig;

    const defaultLbl = isZh() ? "默认" : "Default";
    const baseProfObj = findProfileById(pid);
    let orderRank = 0;
    box.innerHTML = queue.map((item, idx) => {
      const meta = catalogMap.get(item.id) || { id: item.id, name: item.id, vram: "" };
      const rank = item.enabled ? (++orderRank) : "—";
      const ovPid = hasServerMap ? (serverHuntMap[item.id] || "") : (st.wakeGpuProfiles[item.id] || "");
      const ovProf = (ovPid && ovPid !== pid) ? findProfileById(ovPid) : null;
      const chipBtn = `
        <button type="button" class="gpu-prof-chip ${ovProf ? "custom" : ""}" data-wake-prof-gpu="${esc(item.id)}" title="${esc(ovProf ? `${ovProf.title} ${ovProf.quant || ""}`.trim() : (isZh() ? "点击为该显卡单独指定模型预设" : "Assign model for this GPU"))}">
          ${formatGpuProfileChipHtml(ovProf, defaultLbl, baseProfObj)}
        </button>
      `;
      return `
        <div class="gpu-q-row ${item.enabled ? "enabled" : "disabled"} ${ovProf ? "has-custom-prof" : ""}" data-gpu="${esc(item.id)}">
          <div class="gpu-q-top">
            <label class="gpu-q-lbl">
              <input type="checkbox" class="gpu-q-chk" data-idx="${idx}" ${item.enabled ? "checked" : ""}>
              <span class="gpu-q-rank">${rank}</span>
              <span class="gpu-q-name">${esc(meta.name || item.id)}</span>
              ${meta.vram ? `<span class="gpu-q-vram">${esc(meta.vram)}</span>` : ""}
            </label>
            <div class="gpu-q-moves">
              ${ovProf ? "" : chipBtn}
              <button type="button" class="gpu-move-btn" data-dir="-1" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} aria-label="上移">↑</button>
              <button type="button" class="gpu-move-btn" data-dir="1" data-idx="${idx}" ${idx === queue.length - 1 ? "disabled" : ""} aria-label="下移">↓</button>
            </div>
          </div>
          ${ovProf ? `<div class="gpu-q-subrow">${chipBtn}</div>` : ""}
        </div>
      `;
    }).join("");

    box.querySelectorAll(".gpu-q-chk").forEach((chk) => {
      chk.onchange = () => {
        const i = Number(chk.dataset.idx);
        const enCount = queue.filter((x) => x.enabled).length;
        if (queue[i].enabled && enCount <= 1) {
          chk.checked = true;
          return;
        }
        queue[i].enabled = chk.checked;
        saveQueueForProfile(pid, queue);
        renderGpuQueueChecklist();
        pushHotHuntUpdate(pid);
      };
    });

    box.querySelectorAll("[data-wake-prof-gpu]").forEach((chip) => {
      chip.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        const g = chip.dataset.wakeProfGpu;
        const ovPid = hasServerMap ? (serverHuntMap[g] || "") : (st.wakeGpuProfiles[g] || "");
        const hasOv = Boolean(ovPid && ovPid !== pid && findProfileById(ovPid));
        openCascadeMenu({
          kind: "wake-gpu",
          gpu: g,
          anchorEl: chip,
          currentPid: hasOv ? ovPid : pid,
          hasOverride: hasOv,
        });
      };
    });

    box.querySelectorAll(".gpu-move-btn").forEach((btn) => {
      btn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        const i = Number(btn.dataset.idx);
        const t = i + Number(btn.dataset.dir);
        if (t < 0 || t >= queue.length) return;
        const tmp = queue[i];
        queue[i] = queue[t];
        queue[t] = tmp;
        saveQueueForProfile(pid, queue);
        renderGpuQueueChecklist();
        pushHotHuntUpdate(pid);
      };
    });
  }

  // ── Hunt Status Bar & Hunt History Rendering ─────────────────────────────
  function fmtWaitClock(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function fmtTimeOfDay(tsSec) {
    if (!tsSec) return "";
    const d = new Date(tsSec * 1000);
    return d.toTimeString().slice(0, 8);
  }

  function huntStateBadge(state, detail = "") {
    if (state === "allocated" && detail === "adopted") {
      return isZh() ? "已接管" : "Adopted";
    }
    if (isZh()) {
      return {
        trying: "申请中",
        full: "无空闲",
        timeout: "请求超时",
        network: "网络波动",
        rate_limited: "限流退避",
        session_limit: "并发受限",
        loop: "冷却后回队首",
        skipped: "已跳过",
        allocated: "已分配",
        error: "认证或风控中止",
      }[state] || state;
    }
    return {
      trying: "Requesting",
      full: "No capacity",
      timeout: "Timeout",
      network: "Network blip",
      rate_limited: "Rate limited",
      session_limit: "Session limit",
      loop: "Looping to head",
      skipped: "Skipped",
      allocated: "Allocated",
      error: "Fatal error",
    }[state] || state;
  }

  async function triggerManualHuntAdopt() {
    if (st.huntAdoptBusy || !isActivelyHunting()) return;
    if (st._huntAdoptTimer) {
      clearTimeout(st._huntAdoptTimer);
      st._huntAdoptTimer = null;
    }
    st.huntAdoptBusy = true;
    st.huntAdoptMsg = isZh() ? "正在查询账号下已连接的网页端显卡…" : "Checking Colab account for connected GPU…";
    st.huntAdoptTone = "";
    renderHuntPanel();
    try {
      const res = await gateApi("/_gate/wake/adopt", { method: "POST", body: "{}" });
      if (res && res.adopted) {
        const g = res.accelerator || "GPU";
        st.huntAdoptMsg = isZh() ? `已接管网页端 ${g} 实例，正在部署环境…` : `Adopted ${g} runtime, starting setup…`;
        st.huntAdoptTone = "ok";
      } else {
        st.huntAdoptMsg = (isZh() && res?.message)
          ? res.message
          : (isZh() ? "暂未检测到网页端已连接的 GPU 显卡" : "No connected GPU found in Colab Web yet");
        st.huntAdoptTone = "warn";
        st._huntAdoptTimer = setTimeout(() => {
          st.huntAdoptMsg = "";
          st.huntAdoptTone = "";
          renderHuntPanel();
        }, 6000);
      }
    } catch (e) {
      st.huntAdoptMsg = e?.message || (isZh() ? "检测网页端显卡失败" : "Failed to check Colab Web GPU");
      st.huntAdoptTone = "err";
      st._huntAdoptTimer = setTimeout(() => {
        st.huntAdoptMsg = "";
        st.huntAdoptTone = "";
        renderHuntPanel();
      }, 6000);
    } finally {
      st.huntAdoptBusy = false;
      renderHuntPanel();
    }
  }

  // ── Sleep Home Card Direct Web-GPU Detection & One-Click Adoption ────────
  const MINI_SPIN_SVG = '<svg class="sleep-mini-spin" width="14" height="14" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2.6" opacity="0.25"></circle><path d="M12 3a9 9 0 0 1 9 9" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"></path></svg>';
  const ZAP_BTN_SVG = '<svg class="btn-icon" width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>';
  const SPIN_BTN_SVG = '<svg class="btn-icon spinner" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>';

  function isSleepAdoptEligible(s = currentStatus()) {
    if (!s || s.private_task_gate?.locked) return false;
    if (s.state !== "sleeping" && s.state !== "failed") return false;
    const canWake = s.can_wake !== false && (!s.owner_only || !s.owner_only.includes("wake") || Boolean(s.you && s.you.owner));
    return canWake;
  }

  function setSleepWebNotice(msg, tone = "warn", ttlMs = 6500) {
    if (st._webGpuNoticeTimer) {
      clearTimeout(st._webGpuNoticeTimer);
      st._webGpuNoticeTimer = null;
    }
    st.webGpuNotice = String(msg || "");
    st.webGpuNoticeTone = st.webGpuNotice ? tone : "";
    if (st.webGpuNotice && ttlMs > 0) {
      st._webGpuNoticeTimer = setTimeout(() => {
        st._webGpuNoticeTimer = null;
        st.webGpuNotice = "";
        st.webGpuNoticeTone = "";
        renderSleepWebAdoptUi();
      }, ttlMs);
    }
    renderSleepWebAdoptUi();
  }

  async function probeSleepWebGpu({ manual = false, fromFocus = false } = {}) {
    const s = currentStatus();
    if (!isSleepAdoptEligible(s) || st.webGpuAdopting || st.webGpuManualProbeBusy) return;
    if ((st.webGpuProbing || st._webGpuSilentProbing) && !manual) return;
    const hadPrevGpu = Boolean(st.webGpuDetected && st.webGpuDetected.accelerator);
    const prevGpuName = st.webGpuDetected?.accelerator || "";
    const silent = Boolean(fromFocus && !manual && hadPrevGpu);
    const seq = ++st._webGpuProbeSeq;
    if (silent) {
      st._webGpuSilentProbing = true;
    } else {
      st._webGpuSilentProbing = false;
      st.webGpuProbing = true;
    }
    st._webGpuLastProbeAt = Date.now();
    if (manual) {
      if (st._webGpuNoticeTimer) {
        clearTimeout(st._webGpuNoticeTimer);
        st._webGpuNoticeTimer = null;
      }
      st.webGpuNotice = "";
      st.webGpuNoticeTone = "";
    }
    if (!silent) {
      renderSleepWebAdoptUi();
    }
    try {
      const res = await gateApi("/_gate/wake/web-gpu");
      if (seq !== st._webGpuProbeSeq) return;
      if (!isSleepAdoptEligible(currentStatus())) {
        st.webGpuProbing = false;
        st._webGpuSilentProbing = false;
        st.webGpuDetected = null;
        renderSleepWebAdoptUi();
        return;
      }
      if (res && res.available && res.accelerator) {
        st.webGpuDetected = {
          accelerator: String(res.accelerator),
          high_mem: Boolean(res.high_mem),
          vram: String(res.vram || ""),
        };
        if (manual) {
          setSleepWebNotice(
            isZh()
              ? `网页端 ${res.accelerator} 在线就绪，选好预设后点击上方按钮即可启动`
              : `Colab Web ${res.accelerator} is ready to adopt`,
            "ok",
            4500
          );
        }
      } else {
        st.webGpuDetected = null;
        if (hadPrevGpu && (manual || fromFocus)) {
          setSleepWebNotice(
            isZh()
              ? `网页端 ${prevGpuName} 已断开，已恢复候选显卡抢卡列表`
              : `Colab Web ${prevGpuName} disconnected; restored GPU hunt queue`,
            "warn",
            6500
          );
        }
      }
    } catch (_) {
      if (seq !== st._webGpuProbeSeq) return;
      if (manual) {
        setSleepWebNotice(
          isZh() ? "查询网页端显卡状态失败，请稍后重试" : "Failed to check Colab Web GPU status",
          "err",
          5500
        );
      }
    } finally {
      if (seq === st._webGpuProbeSeq) {
        st.webGpuProbing = false;
        st._webGpuSilentProbing = false;
        renderSleepWebAdoptUi();
      }
    }
  }

  async function triggerSleepDirectAdopt({ fromDetectedPrimary = false } = {}) {
    const s = currentStatus();
    if (!isSleepAdoptEligible(s) || st.webGpuAdopting || st.webGpuManualProbeBusy) return;
    ++st._webGpuProbeSeq;
    st.webGpuProbing = false;
    st._webGpuSilentProbing = false;
    if (st._webGpuNoticeTimer) {
      clearTimeout(st._webGpuNoticeTimer);
      st._webGpuNoticeTimer = null;
    }
    st.webGpuNotice = "";
    st.webGpuNoticeTone = "";
    const errEl = $("err");
    if (errEl) errEl.textContent = "";

    const pid = currentSelectedProfileId() || s?.profile || "";
    const hadDetected = Boolean(st.webGpuDetected && st.webGpuDetected.accelerator);
    const prevName = st.webGpuDetected?.accelerator || "";
    const useDetectedPrimary = Boolean(fromDetectedPrimary && hadDetected);
    if (useDetectedPrimary) {
      st.webGpuAdopting = true;
    } else {
      st.webGpuManualProbeBusy = true;
    }
    renderSleepWebAdoptUi();

    const reqBody = { profile: pid };
    if (!useDetectedPrimary) {
      const gpuProfs = getGpuProfilesForWake(pid);
      if (gpuProfs && Object.keys(gpuProfs).length) {
        reqBody.gpu_profiles = gpuProfs;
      }
    }

    try {
      const res = await gateApi("/_gate/wake/adopt", {
        method: "POST",
        body: JSON.stringify(reqBody),
      });
      if (res && res.adopted) {
        st.webGpuAdopting = true;
        st.webGpuManualProbeBusy = false;
        if (res.accelerator) {
          st.webGpuDetected = {
            accelerator: String(res.accelerator),
            high_mem: Boolean(res.high_mem),
            vram: st.webGpuDetected?.vram || "",
          };
        }
        renderSleepWebAdoptUi();
        try {
          const cidParam = typeof cid !== "undefined" ? `?cid=${encodeURIComponent(cid)}` : "";
          const fresh = await gateApi(`/_gate/status${cidParam}`);
          if (typeof S !== "undefined" && fresh) {
            applyGateStatus(fresh);
          }
        } catch (_) { /* SSE will deliver state */ }
        return;
      }
      st.webGpuDetected = null;
      st.webGpuAdopting = false;
      st.webGpuManualProbeBusy = false;
      if (hadDetected) {
        setSleepWebNotice(
          isZh()
            ? `网页端 ${prevName || "显卡"} 已断开，已恢复候选显卡抢卡列表`
            : `Colab Web ${prevName || "GPU"} was disconnected; restored GPU hunt queue`,
          "warn",
          6500
        );
      } else {
        setSleepWebNotice(
          isZh()
            ? "暂未检测到网页端已连接的 GPU 显卡，请先在 Colab 网页右上角连接显卡"
            : "No connected GPU found in Colab Web yet; connect a GPU in Colab Web first",
          "warn",
          6500
        );
      }
    } catch (e) {
      st.webGpuAdopting = false;
      st.webGpuManualProbeBusy = false;
      setSleepWebNotice(
        e?.message || (isZh() ? "接管网页端显卡失败" : "Failed to adopt Colab Web GPU"),
        "err",
        6500
      );
    }
  }

  function renderSleepWebAdoptUi() {
    const bannerEl = $("sleep-web-banner");
    const actionsEl = $("sleep-web-actions");
    const queueBox = $("gpu-queue-box");
    const pickCuEl = $("pick-web-cu-pill");
    const wakeBtn = $("wake");
    const wIcon = $("wicon");
    const wText = $("wtext");
    const badgeEl = $("badge");
    const bTextEl = $("btext");
    const titleEl = $("title");
    const subEl = $("sub");
    const pickEl = $("pick");
    if (!bannerEl || !actionsEl || !wakeBtn) return;

    const s = currentStatus();
    if (!isSleepAdoptEligible(s)) {
      bannerEl.hidden = true;
      bannerEl.dataset.structKey = "";
      actionsEl.hidden = true;
      actionsEl.dataset.structKey = "";
      if (pickCuEl) pickCuEl.hidden = true;
      if (queueBox) queueBox.hidden = false;
      if (pickEl) pickEl.classList.remove("sleep-adopt-lock");
      wakeBtn.classList.remove("web-adopt-mode", "web-adopting-busy");
      st._sleepCardOverridden = false;
      return;
    }

    const det = st.webGpuDetected;
    const isProbing = Boolean(st.webGpuProbing);
    const isAdopting = Boolean(st.webGpuAdopting);
    const isManualBusy = Boolean(st.webGpuManualProbeBusy);
    // While probing (e.g. clicking "刷新"), show the live probing banner & only keep queue hidden if still adopting
    const hasActiveWebGpu = Boolean(det && det.accelerator && !isProbing);

    // If exiting an overridden host-card state outside `window.render()`, immediately re-run `window.render()`
    // so `#badge`, `#btext`, `#title`, `#sub`, `#wicon`, `#wtext`, and `wakeBtn.disabled` restore in 0ms!
    const willOverrideHost = Boolean(isAdopting || hasActiveWebGpu || isManualBusy);
    if (!willOverrideHost && st._sleepCardOverridden) {
      st._sleepCardOverridden = false;
      wakeBtn.classList.remove("web-adopt-mode", "web-adopting-busy");
      if (!st._inHostOnRender && typeof window.render === "function") {
        window.render();
        return;
      }
    }

    if (queueBox) {
      queueBox.hidden = hasActiveWebGpu || isAdopting;
    }
    if (pickCuEl) {
      const bal = s?.cu?.balance;
      const showTopCu = (hasActiveWebGpu || isAdopting) && bal != null;
      pickCuEl.hidden = !showTopCu;
      if (showTopCu) {
        pickCuEl.textContent = isZh() ? `余额 ${Number(bal).toFixed(1)} CU` : `${Number(bal).toFixed(1)} CU`;
      }
    }
    if (pickEl) {
      pickEl.classList.toggle("sleep-adopt-lock", isAdopting);
    }

    const gpuName = det?.accelerator || "GPU";
    const vramParts = [];
    if (det?.vram) vramParts.push(det.vram);
    if (det?.high_mem) vramParts.push(isZh() ? "高内存" : "High-RAM");
    const vramSuffix = vramParts.length ? ` (${vramParts.join(" · ")})` : "";

    // Synchronize top card badge, title, subtitle & primary CTA button without fighting index.html's 1s render()
    if (isAdopting) {
      st._sleepCardOverridden = true;
      if (badgeEl) badgeEl.className = "badge web-adopting";
      if (bTextEl) bTextEl.textContent = isZh() ? "正在接管" : "Adopting";
      if (titleEl) titleEl.textContent = isZh() ? `正在接管 ${gpuName}...` : `Adopting ${gpuName}...`;
      if (subEl) {
        subEl.textContent = isZh()
          ? "正在向 Colab 网页端实例绑定会话凭证，完成后立即进入部署进度…"
          : "Binding session credentials to Colab Web runtime…";
      }
      wakeBtn.classList.add("web-adopt-mode", "web-adopting-busy");
      wakeBtn.disabled = true;
      if (wIcon) wIcon.innerHTML = SPIN_BTN_SVG;
      if (wText) wText.textContent = isZh() ? `正在接管 ${gpuName} 并准备部署…` : `Adopting ${gpuName}…`;
    } else if (hasActiveWebGpu) {
      st._sleepCardOverridden = true;
      // Preserve red FAILED badge, failure title, and failure reason (`S.reason`) when `s.state === "failed"`
      if (s.state !== "failed") {
        if (badgeEl) badgeEl.className = "badge web-ready";
        if (bTextEl) bTextEl.textContent = isZh() ? "待接管" : "Web GPU Ready";
        if (titleEl) titleEl.textContent = isZh() ? `检测到网页端 ${gpuName}` : `Colab Web ${gpuName} Ready`;
        if (subEl) {
          subEl.textContent = isZh()
            ? `选择要运行的模型预设，点击下方按钮即可直接在这台 ${gpuName} 上部署启动。`
            : `Pick a model profile and click below to deploy directly on this ${gpuName}.`;
        }
      }
      wakeBtn.classList.add("web-adopt-mode");
      wakeBtn.classList.remove("web-adopting-busy");
      wakeBtn.disabled = false;
      if (wIcon) wIcon.innerHTML = ZAP_BTN_SVG;
      if (wText) wText.textContent = isZh() ? `接管 ${gpuName} 启动` : `Adopt ${gpuName} & Start`;
    } else {
      wakeBtn.classList.remove("web-adopt-mode", "web-adopting-busy");
      if (isManualBusy) {
        st._sleepCardOverridden = true;
        wakeBtn.disabled = true;
      }
    }

    // Banner (Stage 1 probing OR Stage 3/4 detected Web GPU)
    const bannerSig = JSON.stringify({
      isProbing,
      hasActiveWebGpu,
      isAdopting,
      gpuName,
      vramSuffix,
      lang: isZh() ? "zh" : "en",
    });
    if (isProbing) {
      bannerEl.hidden = false;
      if (bannerEl.dataset.structKey !== bannerSig) {
        bannerEl.dataset.structKey = bannerSig;
        bannerEl.innerHTML = `
          <div class="sleep-web-probe-box" id="sleep-web-probe-box">
            ${MINI_SPIN_SVG}
            <span>${isZh() ? "正在检查 Colab 账号下是否有网页端已连显卡…" : "Checking Colab account for connected Web GPU…"}</span>
          </div>
        `;
      }
    } else if (hasActiveWebGpu || isAdopting) {
      bannerEl.hidden = false;
      if (bannerEl.dataset.structKey !== bannerSig) {
        bannerEl.dataset.structKey = bannerSig;
        bannerEl.innerHTML = `
          <div class="sleep-web-hit-box" id="sleep-web-hit-box">
            <div class="sleep-web-hit-left">
              <span class="sleep-web-dot"></span>
              <span>${esc(isZh() ? `网页端已连接：${gpuName}${vramSuffix}` : `Connected in Colab Web: ${gpuName}${vramSuffix}`)}</span>
            </div>
            <button type="button" class="sleep-web-refresh-btn" id="sleep-web-refresh-btn" ${isAdopting ? "disabled" : ""}>
              ${isZh() ? "刷新" : "Refresh"}
            </button>
          </div>
        `;
        const refBtn = $("sleep-web-refresh-btn");
        if (refBtn) {
          refBtn.onclick = (e) => {
            e.preventDefault();
            probeSleepWebGpu({ manual: true });
          };
        }
      }
    } else {
      bannerEl.hidden = true;
      bannerEl.dataset.structKey = "";
      bannerEl.innerHTML = "";
    }

    // Bottom Actions Row & Notice
    actionsEl.hidden = false;
    const actSig = JSON.stringify({
      hasActiveWebGpu: hasActiveWebGpu || isAdopting,
      isProbing,
      isAdopting,
      isManualBusy,
      notice: st.webGpuNotice,
      tone: st.webGpuNoticeTone,
      lang: isZh() ? "zh" : "en",
    });
    if (actionsEl.dataset.structKey !== actSig) {
      actionsEl.dataset.structKey = actSig;
      const noticeHtml = st.webGpuNotice
        ? `<div class="sleep-web-notice ${esc(st.webGpuNoticeTone)}" id="sleep-web-notice">${esc(st.webGpuNotice)}</div>`
        : "";
      if (hasActiveWebGpu || isAdopting) {
        actionsEl.innerHTML = `
          <div class="sleep-web-single-wrap">
            <a href="https://colab.research.google.com/notebooks/empty.ipynb" target="_blank" rel="noopener noreferrer" class="sleep-web-btn-link full" id="sleep-web-open-link">
              <span>${isZh() ? "打开 Colab 网页" : "Open Colab Web"}</span>
              <span>↗</span>
            </a>
            <div class="sleep-web-subhint" id="sleep-web-subhint">
              ${isZh()
                ? "如需换卡或改回队列抢卡，请先在 Colab 网页断开当前实例后点「刷新」"
                : "To switch GPUs or return to queue hunting, disconnect in Colab Web and click Refresh"}
            </div>
            <div class="sleep-web-script-row">
              <span class="sleep-web-script-desc">${isZh() ? "网页端老被降级到 L4？安装脚本锁定高配卡" : "Prevent Colab Web L4 downgrade"}</span>
              <a href="/_gate/static/colab-gpu-hunter.user.js" target="_blank" rel="noopener noreferrer" class="sleep-web-script-link" id="sleep-web-script-link">
                <span>${isZh() ? "安装抢卡脚本" : "Install Script"}</span><span>↗</span>
              </a>
            </div>
          </div>
          ${noticeHtml}
        `;
      } else {
        const rightBusy = isProbing || isManualBusy;
        const rightTxt = isManualBusy
          ? (isZh() ? "正在查询并接管…" : "Checking & adopting…")
          : (isProbing
            ? (isZh() ? "检测中…" : "Checking…")
            : (isZh() ? "接管网页显卡" : "Adopt Web GPU"));
        actionsEl.innerHTML = `
          <div class="sleep-web-row">
            <a href="https://colab.research.google.com/notebooks/empty.ipynb" target="_blank" rel="noopener noreferrer" class="sleep-web-btn-link" id="sleep-web-open-link">
              <span>${isZh() ? "打开 Colab 网页" : "Open Colab Web"}</span>
              <span>↗</span>
            </a>
            <button type="button" class="sleep-web-btn-adopt" id="sleep-direct-adopt-btn" ${rightBusy ? "disabled" : ""}>
              ${rightBusy ? MINI_SPIN_SVG : ""}
              <span>${esc(rightTxt)}</span>
            </button>
          </div>
          <div class="sleep-web-script-row">
            <span class="sleep-web-script-desc">${isZh() ? "网页端老被降级到 L4？安装脚本锁定高配卡" : "Prevent Colab Web L4 downgrade"}</span>
            <a href="/_gate/static/colab-gpu-hunter.user.js" target="_blank" rel="noopener noreferrer" class="sleep-web-script-link" id="sleep-web-script-link">
              <span>${isZh() ? "安装抢卡脚本" : "Install Script"}</span><span>↗</span>
            </a>
          </div>
          ${noticeHtml}
        `;
        const dirBtn = $("sleep-direct-adopt-btn");
        if (dirBtn) {
          dirBtn.onclick = (e) => {
            e.preventDefault();
            triggerSleepDirectAdopt({ fromDetectedPrimary: false });
          };
        }
      }
    }
  }

  let _serverClockOffset = 0;

  function formatHuntLiveTitle(s, nowSec, isAdoptedBoot = false) {
    const hunt = s?.hunt || {};
    const roundNo = hunt.round || 1;
    if (isAdoptedBoot) {
      const g = s?.accelerator || hunt.current_gpu || "GPU";
      return isZh()
        ? `已接管网页端 ${g} 实例 · 正在部署环境`
        : `Adopted ${g} from Colab Web · setting up`;
    }
    if (!isActivelyHunting()) {
      return isZh() ? "抢卡已中止" : "Hunt stopped";
    }
    const remSec = hunt.cooldown_until ? Math.max(0, Math.ceil(hunt.cooldown_until - nowSec)) : 0;
    if (hunt.phase === "cooldown") {
      return isZh()
        ? (remSec > 0 ? `本轮无空闲 · 安全冷却 ${remSec}s 后回到队首 (第 ${roundNo} 轮)` : `本轮无空闲 · 即将回到队首 (第 ${roundNo} 轮)`)
        : (remSec > 0 ? `Round ${roundNo} full · cooling down ${remSec}s` : `Round ${roundNo} full · restarting`);
    }
    if (hunt.phase === "switching") {
      const nextGpu = hunt.current_gpu || "";
      return isZh()
        ? `正在切换至 ${nextGpu}${remSec > 0 ? ` (${remSec}s)` : ""} · 第 ${roundNo} 轮`
        : `Switching to ${nextGpu}${remSec > 0 ? ` (${remSec}s)` : ""} · Round ${roundNo}`;
    }
    if (hunt.phase === "retry_wait") {
      const curGpu = hunt.current_gpu || "";
      return isZh()
        ? `${curGpu} 重试等待${remSec > 0 ? ` ${remSec}s` : ""} · 第 ${roundNo} 轮`
        : `Retrying ${curGpu}${remSec > 0 ? ` in ${remSec}s` : ""} · Round ${roundNo}`;
    }
    const curGpu = hunt.current_gpu || "";
    const attSec = hunt.attempt_started_at ? Math.max(0, Math.floor(nowSec - hunt.attempt_started_at)) : 0;
    return isZh()
      ? (curGpu ? `正在抢卡 · 第 ${roundNo} 轮（请求 ${curGpu} · ${attSec}s）` : `正在抢卡 · 第 ${roundNo} 轮`)
      : (curGpu ? `Hunting GPU · Round ${roundNo} (${curGpu} · ${attSec}s)` : `Hunting GPU · Round ${roundNo}`);
  }

  function renderHuntPanel(serverNow) {
    const panel = $("hunt-panel");
    const cardEl = $("card");
    const gridEl = $("wake-grid");
    if (!panel || !cardEl || !gridEl) return;

    const s = currentStatus();
    const hunt = s?.hunt || {};
    const hist = Array.isArray(hunt.history) ? hunt.history : [];
    const topAdopted = hist[0]?.detail === "adopted";
    const isAdoptedBoot = Boolean(
      topAdopted &&
      s?.accelerator &&
      ["allocating", "installing", "downloading", "booting", "smoke_testing"].includes(s?.state)
    );
    const twoCol = isActivelyHunting() || (s?.state === "failed" && hist.length > 0);
    const show = twoCol || isAdoptedBoot;

    panel.hidden = !show;
    cardEl.classList.toggle("hunting-wide", twoCol);
    gridEl.classList.toggle("hunting-active", twoCol);
    if (!show) {
      if (st.huntAdoptMsg || st.huntAdoptTone) {
        st.huntAdoptMsg = "";
        st.huntAdoptTone = "";
      }
      return;
    }

    const pid = s?.profile || currentSelectedProfileId();
    const baseCands = (Array.isArray(hunt.candidates) && hunt.candidates.length)
      ? hunt.candidates
      : getEnabledAccelerators(pid);
    const adoptedGpu = topAdopted ? (s?.accelerator || hist[0]?.gpu || "") : "";
    const cands = (adoptedGpu && !baseCands.includes(adoptedGpu))
      ? [...baseCands, adoptedGpu]
      : baseCands;
    const curGpu = hunt.current_gpu || "";
    const curIdx = cands.indexOf(curGpu);
    if (serverNow) {
      _serverClockOffset = serverNow - (Date.now() / 1000);
    } else if (s?.server_time) {
      _serverClockOffset = s.server_time - (Date.now() / 1000);
    }
    const nowSec = (Date.now() / 1000) + _serverClockOffset;
    const waitSec = hunt.started_at ? Math.max(0, nowSec - hunt.started_at) : 0;

    const statusTitle = formatHuntLiveTitle(s, nowSec, isAdoptedBoot);
    const lastHist = hist[0] || null;
    const showWebBar = Boolean((isActivelyHunting() || isAdoptedBoot) && s?.can_wake !== false);
    const huntSig = JSON.stringify({
      st: s?.state,
      hunting: isActivelyHunting(),
      isAdoptedBoot,
      adoptedGpu,
      showWebBar,
      phase: hunt.phase,
      round: hunt.round,
      attTot: Number(hunt.attempts_total) || 0,
      curGpu,
      cands,
      hLen: hist.length,
      hTop: lastHist ? [lastHist.ts, lastHist.gpu, lastHist.state, lastHist.attempt, lastHist.detail || ""] : null,
      adoptBusy: st.huntAdoptBusy,
      adoptMsg: st.huntAdoptMsg,
      adoptTone: st.huntAdoptTone,
      lang: isZh() ? "zh" : "en",
    });
    if (panel.dataset.structKey === huntSig && panel.children.length > 0) {
      const clk = $("hunt-wait-clock");
      if (clk) clk.textContent = isZh() ? `已等 ${fmtWaitClock(waitSec)}` : `Waited ${fmtWaitClock(waitSec)}`;
      const titleEl = $("hunt-status-title-txt");
      if (titleEl) titleEl.textContent = statusTitle;
      return;
    }
    const prevScroll = panel.querySelector(".hunt-history-list")?.scrollTop || 0;
    panel.dataset.structKey = huntSig;

    const pillsHtml = cands.map((g, idx) => {
      let cls = "hunt-step-pill";
      let sub = "";
      if (adoptedGpu && g === adoptedGpu) {
        cls += " adopted";
        sub = isZh() ? "已接管" : "Adopted";
      } else if (isActivelyHunting()) {
        if (hunt.phase === "cooldown") {
          cls += " done";
          sub = isZh() ? "无空闲" : "Full";
        } else if (curIdx >= 0 && idx < curIdx) {
          cls += " done";
          sub = isZh() ? "无空闲" : "Full";
        } else if (g === curGpu) {
          cls += " active";
          sub = hunt.phase === "switching"
            ? (isZh() ? "待切换" : "Next")
            : (isZh() ? "申请中" : "Trying");
        }
      }
      const arrow = idx < cands.length - 1 ? "→" : "↻";
      return `
        <span class="${cls}">
          <b>${esc(g)}</b>
          ${sub ? `<span>${esc(sub)}</span>` : ""}
        </span>
        <span class="hunt-step-arrow">${arrow}</span>
      `;
    }).join("");

    const histTries = hist.filter((r) => r.gpu !== "LOOP").length;
    const totalTries = Math.max(Number(hunt.attempts_total) || 0, histTries);
    const rowsHtml = hist.map((r) => {
      const isLoop = r.gpu === "LOOP";
      const isAdoptedRow = r.detail === "adopted";
      const gpuTxt = isLoop ? (isZh() ? "循环" : "Loop") : r.gpu;
      const attTxt = isLoop
        ? r.attempt
        : isAdoptedRow
          ? (isZh() ? "(网页接管)" : "(Web)")
          : `(${r.attempt})`;
      return `
        <div class="hunt-h-row">
          <div class="hunt-h-left">
            <span>${esc(fmtTimeOfDay(r.ts))}</span>
            <span>${isZh() ? `第${r.round}轮` : `R${r.round}`}</span>
            <span class="hunt-h-gpu">${esc(gpuTxt)}</span>
            <span>${esc(attTxt)}</span>
          </div>
          <span class="hunt-h-st ${esc(r.state)}">${esc(huntStateBadge(r.state, r.detail))}</span>
        </div>
      `;
    }).join("");

    const defaultHint = isAdoptedBoot
      ? (isZh() ? `已接管网页端 ${adoptedGpu} 实例，正在部署环境…` : `Adopted ${adoptedGpu} runtime, starting setup…`)
      : (isZh()
        ? "排队较慢时可在网页端连接显卡，系统会自动接管"
        : "Slow queue? Connect a GPU in Colab Web and adopt it here");
    const hintTxt = st.huntAdoptMsg || defaultHint;
    const effTone = isAdoptedBoot ? "ok" : st.huntAdoptTone;
    const adoptBtnDisabled = st.huntAdoptBusy || isAdoptedBoot;
    const adoptBtnTxt = isAdoptedBoot
      ? (isZh() ? "已接管" : "Adopted")
      : (st.huntAdoptBusy ? (isZh() ? "检测中…" : "Checking…") : (isZh() ? "立即接管" : "Adopt Now"));
    const webBarHtml = showWebBar ? `
      <div class="hunt-web-bar">
        <span class="hunt-web-hint ${esc(effTone)}" id="hunt-web-hint">${esc(hintTxt)}</span>
        <div class="hunt-web-actions">
          <a href="https://colab.research.google.com/notebooks/empty.ipynb" target="_blank" rel="noopener noreferrer" class="hunt-web-link" id="hunt-web-open-link">
            <span>${isZh() ? "打开 Colab 网页" : "Open Colab Web"}</span>
            <span>↗</span>
          </a>
          <a href="/_gate/static/colab-gpu-hunter.user.js" target="_blank" rel="noopener noreferrer" class="hunt-web-link" id="hunt-web-script-link">
            <span>${isZh() ? "安装抢卡脚本" : "Install Script"}</span>
            <span>↗</span>
          </a>
          <button type="button" class="hunt-adopt-btn" id="hunt-adopt-btn" ${adoptBtnDisabled ? "disabled" : ""}>
            ${adoptBtnTxt}
          </button>
        </div>
      </div>
    ` : "";

    const dotHtml = isAdoptedBoot
      ? '<span class="hunt-pulse adopted"></span>'
      : (isActivelyHunting() ? '<span class="hunt-pulse"></span>' : "");

    panel.innerHTML = `
      <div class="hunt-status-card">
        <div class="hunt-status-top">
          <div class="hunt-status-title">
            ${dotHtml}
            <span id="hunt-status-title-txt">${esc(statusTitle)}</span>
          </div>
          <span class="hunt-wait-txt" id="hunt-wait-clock">${isZh() ? `已等 ${fmtWaitClock(waitSec)}` : `Waited ${fmtWaitClock(waitSec)}`}</span>
        </div>
        <div class="hunt-stepper">${pillsHtml}</div>
        ${webBarHtml}
      </div>
      <div class="hunt-history-card">
        <div class="hunt-history-head">
          <b>${isZh() ? "抢卡记录" : "Hunt History"}</b>
          <span id="hunt-total-tries">${isZh() ? `共 ${totalTries} 次尝试` : `${totalTries} attempts`}</span>
        </div>
        <div class="hunt-history-list">
          ${rowsHtml || `<div class="ntf-empty">${isZh() ? "正在发起首次申请…" : "Starting first request…"}</div>`}
        </div>
      </div>
    `;
    const adoptBtn = $("hunt-adopt-btn");
    if (adoptBtn) {
      adoptBtn.onclick = (e) => {
        e.preventDefault();
        triggerManualHuntAdopt();
      };
    }
    const newHistList = panel.querySelector(".hunt-history-list");
    if (newHistList && prevScroll > 0) newHistList.scrollTop = prevScroll;
  }

  // ── Header Mode Switch, Timer & Stop Controls ────────────────────────────
  function setMode(nextMode) {
    flushPendingBridgeWrites(false);
    const previous = st.mode;
    st.mode = nextMode === "pro" ? "pro" : "easy";
    if (st.mode === "pro" && typeof stopEasyAudio === "function") stopEasyAudio();
    try { localStorage.setItem("kit.view_mode", st.mode); } catch (_) { /* ignore */ }
    syncHeaderAndViewport();
    if (st.mode === "easy") {
      if (previous === "pro" && st.h3 && st.h3Session && !st.h3Session.loading && !st.h3Session.isolating) {
        const bridge = getBridge();
        const opened = bridge?.getActiveWorkflowId();
        const target = activeProfileObj()?.workflows?.find((w) => w.id === opened);
        if (target && (opened !== st.h3Session.proStart || opened === st.activeWorkflowId)) {
          st.activeWorkflowId = opened;
          const marker = bridge.getH3Workflow?.();
          st.h3Session.fromPro = Boolean(target.h3_enhancer && marker?.id === opened &&
            marker.enhancer?.filename === target.h3_enhancer.filename);
          if (st.h3Session.fromPro) st.h3Session.loadError = st.h3Session.reload = false;
        }
      }
      if (previous === "pro" && st.hy15 && !st.hy15.loading && !st.hy15.isolating) {
        const bridge = getBridge();
        const opened = bridge?.getActiveWorkflowId();
        if (opened && (opened !== st.hy15.proStart ||
          (opened === st.activeWorkflowId && bridge.getHy15WorkflowId?.() !== opened))) {
          adoptHy15Workflow(opened);
        }
      }
      if (previous === "pro" && !st.h3 && !st.hy15 && !st.plainLoading) {
        const bridge = getBridge();
        const opened = bridge?.getActiveWorkflowId?.() || "";
        if (bridge?.isReady?.() && opened && (opened !== st.plainProStart || opened === st.activeWorkflowId)) {
          const matching = activeProfileObj()?.workflows?.find((w) => w.id === opened);
          if (matching) {
            st.activeWorkflowId = opened;
            st.plainError = false;
            st.frameError = false;
          }
        }
      }
      syncEasyFormFromBridge();
      refreshEasyJobs();
    } else {
      const bridge = getBridge();
      if (st.hy15 && previous !== "pro") st.hy15.proStart = bridge?.getActiveWorkflowId();
      if (st.h3Session && previous !== "pro") st.h3Session.proStart = bridge?.getActiveWorkflowId();
      if (!st.hy15 && !st.h3 && previous !== "pro") st.plainProStart = bridge?.getActiveWorkflowId?.() || "";
      if (isolatingCanvas()) syncEasyFormFromBridge();
      else if (bridge?.isReady()) bridge.setProGraphMode?.();
    }
    renderOnDemandFetchUi();
  }

  function syncHeaderAndViewport() {
    const s = currentStatus();
    renderStudioLoading();
    const isReady = Boolean(s && s.state === "ready");
    const modeSeg = $("mode-seg");
    const btnEasy = $("mode-easy-btn");
    const btnPro = $("mode-pro-btn");
    const studioEl = $("easy-studio");
    const frame = $("comfy-frame");
    const hdrStop = $("hdr-stop-btn");
    const hdrExt = $("hdr-ext-btn");
    const notifyBtnLbl = $("notify-btn-lbl");

    // Tradeoff note: all private_task_gate.locked transitions enter through index.html render() and
    // studio.js _onRenderImpl(), which already close all floating menus and clear the backdrop.
    if (s?.private_task_gate?.locked) {
      renderEasyModelStrip();
      if (modeSeg) modeSeg.hidden = true;
      if (hdrStop) hdrStop.hidden = true;
      if (hdrExt) hdrExt.hidden = true;
      if (frame) {
        frame.classList.remove("frame-mounted", "frame-visible", "frame-hidden");
        frame.style.display = "none";
      }
      if (studioEl) {
        studioEl.hidden = true;
      }
      const pBanner = $("pro-fetch-banner");
      if (pBanner) pBanner.hidden = true;
      return;
    }

    if (notifyBtnLbl) notifyBtnLbl.textContent = isZh() ? "通知" : "Alerts";
    if (btnEasy) {
      btnEasy.textContent = isZh() ? "常规" : "Easy";
      btnEasy.classList.toggle("active", st.mode === "easy");
    }
    if (btnPro) {
      btnPro.textContent = isZh() ? "高级" : "Pro";
      btnPro.classList.toggle("active", st.mode === "pro");
    }
    if (modeSeg) modeSeg.hidden = !isReady;

    if (hdrExt) {
      // Single-shot +1h button is superseded by clicking the #h-gpu pill for full details & arbitrary extension
      hdrExt.hidden = true;
    }

    if (hdrStop) {
      const active = Boolean(s && s.state !== "sleeping" && s.state !== "stopping");
      hdrStop.hidden = !active;
      if (active) {
        const canStop = s.can_stop !== false;
        hdrStop.disabled = !canStop;
        hdrStop.title = canStop ? (isZh() ? "关机并释放 GPU" : "Stop & release GPU") : (isZh() ? "仅开机者或管理员可关机" : "Only initiator/owner can stop");
      }
    }

    // Format interactive header GPU + remaining minutes pill & Session Details popover
    renderSessionHeaderControl(isReady, s);
    renderUpgradeHeaderControl(isReady, s);
    renderEasyModelStrip();

    if (isReady) {
      if (frame) {
        frame.classList.add("frame-mounted");
        const visible = st.mode === "pro";
        frame.inert = false;
        frame.classList.toggle("frame-visible", visible);
        frame.classList.toggle("frame-hidden", !visible);
      }
      if (studioEl) {
        studioEl.hidden = st.mode !== "easy";
      }
    } else {
      if (frame) {
        frame.classList.remove("frame-mounted", "frame-visible", "frame-hidden");
      }
      if (studioEl) {
        studioEl.hidden = true;
      }
    }
  }

  function parseRuntimeLogEntry(rawLine, isLive = false) {
    const raw = String(rawLine ?? "").replace(/\r$/, "");
    if (!raw.trim()) return null;
    let rest = raw.trim();
    let ts = "";
    let src = "system";

    const tsMatch = rest.match(/^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$/);
    if (tsMatch) {
      ts = tsMatch[1];
      rest = tsMatch[2];
    } else if (isLive) {
      const d = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      ts = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } else {
      ts = isZh() ? "启动" : "Boot";
    }

    const srcMatch = rest.match(/^\[(comfyui|watchdog|system|upgrade)\]\s*(.*)$/i);
    if (srcMatch) {
      const tag = srcMatch[1].toLowerCase();
      src = tag === "upgrade" ? "system" : tag;
      rest = srcMatch[2];
    }

    let lvl = "INFO";
    const lvlPrefix = rest.match(/^(ERROR|WARN|WARNING|INFO)\b[:\s-]*(.*)$/i);
    if (lvlPrefix) {
      const p = lvlPrefix[1].toUpperCase();
      lvl = p === "ERROR" ? "ERROR" : (p.startsWith("WARN") ? "WARN" : "INFO");
      if (lvlPrefix[2]) rest = lvlPrefix[2];
    } else if (
      /\b(Traceback \(most recent call last\)|RuntimeError:|OutOfMemoryError|CUDA out of memory|MemoryError|DefaultCPUAllocator|SIGKILL|KIT_FAILED|IMPORT FAILED|Segmentation fault)\b/i.test(rest)
      || /^(boot error:|switch error:|stop error:)/i.test(rest)
    ) {
      lvl = "ERROR";
    } else if (/\b(WARNING|WARN)\b/i.test(rest)) {
      lvl = "WARN";
    }

    st._logSeq += 1;
    return {
      id: st._logSeq,
      ts,
      src,
      lvl,
      msg: rest,
    };
  }

  function appendRuntimeLogLine(rawLine, isLive = false) {
    const entry = parseRuntimeLogEntry(rawLine, isLive);
    if (!entry) return;
    st.runtimeLogs.push(entry);
    if (st.runtimeLogs.length > 600) {
      st.runtimeLogs.splice(0, st.runtimeLogs.length - 600);
    }
    if (isLive && entry.lvl === "ERROR" && !(st.sessOpen && st.sessTab === "logs")) {
      st.unseenLogErrors += 1;
      const hGpu = $("h-gpu");
      if (hGpu && currentStatus()) updateSessionHeaderPill(hGpu, currentStatus());
    }
    const pop = $("sess-popover");
    if (st.sessOpen && pop && !pop.hidden) {
      renderSessionLogSectionInPlace(pop);
    }
  }

  function formatTelemetrySummary(s) {
    const tel = s?.telemetry || {};
    const parts = [];
    if (tel.ram_used_gb != null && tel.ram_total_gb != null) {
      parts.push(`RAM ${Number(tel.ram_used_gb).toFixed(1)}/${Number(tel.ram_total_gb).toFixed(1)}G`);
    }
    if (tel.vram_used_gb != null && tel.vram_total_gb != null) {
      parts.push(`VRAM ${Number(tel.vram_used_gb).toFixed(1)}/${Number(tel.vram_total_gb).toFixed(0)}G`);
    }
    return parts.join(" · ");
  }

  async function pullLiveRuntimeLogs(forceRender = false) {
    if (st.sessLogPullBusy || currentStatus()?.state !== "ready") return;
    st.sessLogPullBusy = true;
    const pop = $("sess-popover");
    const refBtn = pop ? pop.querySelector("#sess-log-refresh-btn") : null;
    if (refBtn) refBtn.disabled = true;
    try {
      const res = await gateApi("/_gate/logs/pull", { method: "POST" });
      if (typeof S !== "undefined" && S && res) {
        if (res.telemetry) S.telemetry = res.telemetry;
        if ("last_crash" in res) S.last_crash = res.last_crash;
      }
    } catch (_) {
      /* ignore transient pull error */
    } finally {
      st.sessLogPullBusy = false;
      const pNow = $("sess-popover");
      const rBtn = pNow ? pNow.querySelector("#sess-log-refresh-btn") : null;
      if (rBtn) rBtn.disabled = false;
      if (pNow && !pNow.hidden && currentStatus()) {
        if (forceRender) renderSessionPopoverBody(pNow, currentStatus(), true);
        else renderSessionLogSectionInPlace(pNow);
      }
    }
  }

  function openSessionPopoverLogs(defaultFilter = "") {
    closeCascadeMenu();
    if (typeof window.closeAllMenus === "function") window.closeAllMenus();
    if (st.upgOpen) resetUpgradePopoverState();
    st.sessOpen = true;
    st.sessTab = "logs";
    st.unseenLogErrors = 0;
    if (defaultFilter) st.sessLogFilter = defaultFilter;
    syncHeaderAndViewport();
    const pop = $("sess-popover");
    if (pop && currentStatus()) {
      renderSessionPopoverBody(pop, currentStatus(), true);
      positionSessionPopover();
    }
    pullLiveRuntimeLogs(false);
  }

  function filterRuntimeLogs(entries) {
    const q = (st.sessLogQuery || "").trim().toLowerCase();
    return entries.filter((r) => {
      if (st.sessLogFilter === "err" && r.lvl !== "ERROR" && r.lvl !== "WARN") return false;
      if (st.sessLogFilter === "comfyui" && r.src !== "comfyui") return false;
      if (st.sessLogFilter === "watchdog" && r.src !== "watchdog" && r.src !== "system") return false;
      if (q && !`${r.ts} ${r.src} ${r.lvl} ${r.msg}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }

  function renderSessionLogSectionInPlace(pop) {
    if (!pop) return;
    const s = currentStatus();
    const allLogs = st.runtimeLogs;
    const errTotal = allLogs.filter((r) => r.lvl === "ERROR" || r.lvl === "WARN").length;

    const badgeEl = pop.querySelector("#sess-log-err-badge");
    if (badgeEl) {
      if (errTotal > 0) {
        badgeEl.textContent = String(errTotal);
        badgeEl.hidden = false;
      } else {
        badgeEl.hidden = true;
      }
    }
    const memEl = pop.querySelector("#sess-mem-pill");
    if (memEl) {
      memEl.textContent = formatTelemetrySummary(s);
    }

    const crashEl = pop.querySelector("#sess-crash-strip");
    if (crashEl) {
      const lc = s?.last_crash;
      if (lc && lc.reason) {
        const recTxt = lc.recovered
          ? (isZh() ? "，守护进程已自动重新拉起服务。" : "; watchdog revived ComfyUI.")
          : (isZh() ? "，守护进程正在自动重启服务…" : "; watchdog is restarting ComfyUI…");
        crashEl.textContent = (isZh() ? `最近异常：${lc.reason}` : `Recent crash: ${lc.reason}`) + recTxt;
        crashEl.hidden = false;
      } else {
        crashEl.hidden = true;
      }
    }

    const fltWrap = pop.querySelector("#sess-log-filters");
    if (fltWrap) {
      const defs = [
        { id: "all", label: isZh() ? "全部" : "All", cnt: allLogs.length },
        { id: "err", label: isZh() ? "错误与告警" : "Errors", cnt: errTotal },
        { id: "comfyui", label: "ComfyUI", cnt: allLogs.filter((r) => r.src === "comfyui").length },
        { id: "watchdog", label: isZh() ? "守护与系统" : "System", cnt: allLogs.filter((r) => r.src !== "comfyui").length },
      ];
      fltWrap.innerHTML = defs.map((f) =>
        `<button type="button" class="sess-log-flt ${st.sessLogFilter === f.id ? "active" : ""}" data-sess-log-flt="${f.id}">${esc(f.label)} (${f.cnt})</button>`
      ).join("");
      fltWrap.querySelectorAll("[data-sess-log-flt]").forEach((btn) => {
        btn.onclick = (e) => {
          e.stopPropagation();
          st.sessLogFilter = btn.dataset.sessLogFlt;
          renderSessionLogSectionInPlace(pop);
        };
      });
    }

    const scrollBox = pop.querySelector("#sess-log-scroll");
    const tbody = pop.querySelector("#sess-log-tbody");
    if (!tbody || !scrollBox) return;

    const wasNearBottom = (scrollBox.scrollHeight - scrollBox.scrollTop - scrollBox.clientHeight) <= 40 || scrollBox.scrollHeight === 0;
    const filtered = filterRuntimeLogs(allLogs);
    const wrapCls = st.sessLogWrap ? "wrap" : "nowrap";
    tbody.innerHTML = filtered.length
      ? filtered.map((r) => {
          const lvlCls = r.lvl === "ERROR" ? "lvl-err" : (r.lvl === "WARN" ? "lvl-warn" : "");
          return `
            <tr class="${r.lvl === "ERROR" ? "is-err" : ""}">
              <td class="sess-log-ts">${esc(r.ts)}</td>
              <td class="sess-log-src">${esc(r.src)}</td>
              <td class="sess-log-lvl ${lvlCls}">${esc(r.lvl)}</td>
              <td class="sess-log-msg ${wrapCls} ${r.lvl === "ERROR" ? "msg-err" : ""}">${esc(r.msg)}</td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="4" class="sess-log-empty">${esc(isZh() ? "暂无匹配的运行日志" : "No matching runtime logs")}</td></tr>`;

    if (wasNearBottom && st.sessTab === "logs") {
      scrollBox.scrollTop = scrollBox.scrollHeight;
    }
  }

  // ── Top-Bar Interactive Session & Compute Details Popover (#h-gpu -> #sess-popover) ──
  function fmtHumanDurationMin(mins) {
    const m = Math.max(0, Math.round(mins));
    const h = Math.floor(m / 60);
    const r = m % 60;
    if (isZh()) {
      if (h <= 0) return `${r} 分钟`;
      if (r === 0) return `${h} 小时`;
      return `${h} 小时 ${r} 分`;
    }
    if (h <= 0) return `${r}m`;
    if (r === 0) return `${h}h`;
    return `${h}h ${r}m`;
  }

  function fmtDateTimeFull(tsSec) {
    if (!tsSec) return "—";
    const d = new Date(tsSec * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function fmtClockAt(tsSec) {
    if (!tsSec) return "—";
    const nowD = new Date();
    const tgtD = new Date(tsSec * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    const hm = `${pad(tgtD.getHours())}:${pad(tgtD.getMinutes())}`;
    const sameDay = nowD.getFullYear() === tgtD.getFullYear()
      && nowD.getMonth() === tgtD.getMonth()
      && nowD.getDate() === tgtD.getDate();
    if (sameDay) return hm;
    return isZh() ? `次日 ${hm}` : `+1d ${hm}`;
  }

  function calcLiveSessionRemainingSec(s) {
    if (!s) return null;
    const nowSec = (Date.now() / 1000) + _serverClockOffset;
    if (s.session_started != null && s.session_limit_s != null) {
      return Math.max(0, Number(s.session_limit_s) - (nowSec - Number(s.session_started)));
    }
    return s.remaining_s != null ? Math.max(0, Number(s.remaining_s)) : null;
  }

  let foldedDeadline = null;

  function shutdownMessage(plan) {
    const zh = isZh();
    if (plan.phase === "save_failed") return zh ? "作品尚未保存，正在重试，暂不关机" : "Retrying the save before shutdown.";
    if (plan.reason === "unconfirmed") return zh ? "已连续 20 分钟无法确认任务状态" : "Task status has been unavailable for 20 minutes.";
    if (plan.phase === "busy") return zh ? "任务进行中，暂不关机" : "Work in progress. Shutdown paused.";
    if (plan.phase === "checking") return zh ? "正在确认任务状态，暂不关机" : "Checking for active tasks before shutdown";
    if (plan.phase === "direct" && plan.restricted) {
      return zh ? "已提交的任务完成后自动关机，暂不接收新任务" : "Finishing submitted tasks. New submissions are paused.";
    }
    if (plan.restricted) {
      const why = plan.reason === "quiet_hours" ? (zh ? "已进入禁用时段" : "Quiet hours have started")
        : plan.reason === "low_balance" ? (zh ? "算力余额不足" : "Low compute balance")
        : (zh ? "已达用量上限" : "Usage limit reached");
      if (plan.at != null) return plan.saved ? why + (zh ? "，作品已保存" : ". Your work has been saved.") : why;
      return why + (zh ? "。当前作品保存后再倒计时，排队任务下次继续。" : ". Saving this task before shutdown. Queued tasks will resume next time.");
    }
    if (plan.phase !== "countdown") return zh ? "任务正在运行，已推迟关机" : "Task in progress. Shutdown postponed.";
    if (plan.reason === "max_session") {
      if (plan.saved) return zh ? "已到关机时间，作品已保存" : "Session time is up. Your work has been saved.";
      if (calcLiveSessionRemainingSec(currentStatus()) === 0) return zh ? "本次使用时长已到" : "Session time is up";
      return zh ? "即将达到使用时长上限" : "Session time limit";
    }
    return zh ? "当前没有任务" : "No active tasks";
  }

  function renderShutdown(s) {
    const bar = $("shutdown-bar");
    const dialog = $("shutdown-dialog");
    if (!bar || !dialog) return;
    const plan = s?.state === "ready" && !s.private_task_gate?.locked ? s.shutdown : null;
    // The full idle allowance is a deadline for the gate, not a warning at startup.
    const left = plan?.at == null ? null : Math.max(0, Math.ceil(plan.at - Date.now() / 1000 - _serverClockOffset));
    // Ordinary saves belong in task progress. A usage or schedule limit still
    // needs to explain why the studio no longer accepts new work.
    if (!plan || plan.phase === "busy" || (plan.phase === "saving" && !plan.restricted) || left > 60) {
      bar.hidden = true;
      foldedDeadline = null;
      if (dialog.open) dialog.close();
      return;
    }
    const zh = isZh();
    const timed = left != null && left > 0;
    const message = left === 0 ? (zh ? "正在确认是否可以关机" : "Checking whether it is safe to shut down") : shutdownMessage(plan);
    const extend = plan.reason === "max_session";
    const showAction = timed && plan.reason !== "unconfirmed" && !plan.restricted && s.can_extend_any !== false;
    const showDialog = timed && foldedDeadline !== plan.at;
    for (const id of ["shutdown-clock", "shutdown-countdown"]) {
      const el = $(id);
      el.hidden = !timed;
      if (timed) el.textContent = fmtWaitClock(left);
      el.classList.toggle("urgent", timed && left <= 30);
    }
    for (const id of ["shutdown-continue", "shutdown-keep"]) {
      const button = $(id);
      button.hidden = !showAction;
      button.disabled = st.sessExtBusy;
      button.textContent = extend ? (zh ? "加时 30 分钟" : "Add 30 min") : (zh ? "继续使用" : "Keep using");
    }
    const reason = $("shutdown-reason");
    if (reason.textContent !== message) reason.textContent = message;
    $("shutdown-label").hidden = !timed;
    $("shutdown-label").textContent = zh ? "后自动关机" : "until shutdown";
    $("shutdown-title").textContent = zh ? "自动关机提示" : "Automatic shutdown";
    $("shutdown-detail").textContent = message;
    $("shutdown-fold").textContent = zh ? "收起" : "Minimize";
    bar.hidden = showDialog;
    if (showDialog && !dialog.open) dialog.showModal();
    if (!showDialog && dialog.open) dialog.close();
  }

  function initShutdown() {
    const bar = $("shutdown-bar");
    const dialog = $("shutdown-dialog");
    if (!bar || !dialog) return;
    // Native dialogs make the underlying page inert. Keep one live, actionable bar.
    const panels = Array.from(document.querySelectorAll("dialog")).filter(panel => panel !== dialog);
    const stack = panels.filter(panel => panel.open);
    const measure = () => {
      const height = bar.parentElement === document.body ? bar.offsetHeight : 0;
      document.documentElement.style.setProperty("--shutdown-height", height + "px");
      if (st.sessOpen) positionSessionPopover();
      if (st.upgOpen) positionUpgradePopover();
    };
    const place = () => {
      const fullscreen = $("easy-fs-modal");
      const host = stack.at(-1) || (fullscreen && !fullscreen.hidden ? fullscreen : null);
      if (host) host.prepend(bar);
      else dialog.before(bar);
      measure();
    };
    for (const panel of panels) {
      new MutationObserver(() => {
        const i = stack.indexOf(panel);
        if (i !== -1) stack.splice(i, 1);
        if (panel.open) stack.push(panel);
        place();
      }).observe(panel, {attributes:true, attributeFilter:["open"]});
    }
    window.addEventListener("kit-fullscreen-change", place);
    new ResizeObserver(measure).observe(bar);
    if (stack.length) place();
    dialog.onkeydown = e => e.stopPropagation();
    dialog.oncancel = $("shutdown-fold").onclick = e => {
      e.preventDefault();
      foldedDeadline = currentStatus()?.shutdown?.at;
      renderShutdown(currentStatus());
    };
    $("shutdown-continue").onclick = $("shutdown-keep").onclick = () => {
      const plan = currentStatus()?.shutdown;
      if (plan?.at && !plan.restricted) requestSessionExtend(plan.reason === "max_session" ? 30 : null);
    };
  }

  function positionSessionPopover() {
    const pop = $("sess-popover");
    const trig = $("h-gpu");
    if (!pop || pop.hidden || !trig) return;
    pop.classList.toggle("logs-wide", st.sessTab === "logs");
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const { top: vTop, bottom: vBottom } = liveViewportBounds();
    const hdr = document.querySelector(".site-header");
    const hdrBottom = (hdr && hdr.style.display !== "none") ? hdr.getBoundingClientRect().bottom : 54;
    const shutBar = $("shutdown-bar");
    const shutBottom = (shutBar && !shutBar.hidden) ? shutBar.getBoundingClientRect().bottom : 0;
    if (vw <= 640) {
      const rawTop = Math.round(Math.max(vTop + 10, hdrBottom + 6, shutBottom + 6));
      const topPx = Math.max(vTop + 10, Math.min(rawTop, Math.floor(vBottom - 58)));
      pop.style.top = `${topPx}px`;
      pop.style.left = "10px";
      pop.style.right = "10px";
      pop.style.width = "auto";
      pop.style.maxHeight = `${Math.max(48, Math.floor(vBottom - topPx - 10))}px`;
      return;
    }
    const rect = trig.getBoundingClientRect();
    const targetW = st.sessTab === "logs" ? 580 : 436;
    const popW = Math.min(targetW, vw - 24);
    const clampedLeft = Math.max(12, Math.min(rect.left, vw - popW - 12));
    const rawTop = Math.round(Math.max(vTop + 10, hdrBottom + 6, rect.bottom + 8, shutBottom + 6));
    const topPx = Math.max(vTop + 10, Math.min(rawTop, Math.floor(vBottom - 58)));
    pop.style.width = `${Math.round(popW)}px`;
    pop.style.left = `${Math.round(clampedLeft)}px`;
    pop.style.right = "auto";
    pop.style.top = `${topPx}px`;
    pop.style.maxHeight = `${Math.max(48, Math.floor(vBottom - topPx - 10))}px`;
  }

  function updateSessionHeaderPill(hGpu, s) {
    const compactMobile = (window.innerWidth || 1280) <= 640;
    const upgActive = isUpgradeUiEnabled(s) && effectiveUpgradeState(s) !== "idle";
    const remSec = calcLiveSessionRemainingSec(s);
    const remMins = remSec != null ? Math.ceil(remSec / 60) : null;
    const isWarn = s.warn === "session_ending" || (remSec > 0 && remSec <= (s.auto_stop?.warn_before_min ?? 10) * 60);
    const hasErrAlert = Boolean(st.unseenLogErrors > 0 || (s.last_crash && !s.last_crash.recovered));
    const parts = [];
    if (s.accelerator) parts.push(s.accelerator);
    if (!compactMobile && s.cu && s.cu.per_hour != null) {
      const totRate = Number(s.cu.per_hour || 0) + Number(s.cu.standby_per_hour || 0);
      parts.push(`${totRate.toFixed(2).replace(/\.?0+$/, "")} CU/h`);
    }
    if (!s.shutdown && remMins != null && !(compactMobile && upgActive)) {
      parts.push(compactMobile ? `${remMins}m` : (isZh() ? `剩余 ${remMins}m` : `${remMins}m left`));
    }
    hGpu.classList.toggle("open", Boolean(st.sessOpen));
    hGpu.classList.toggle("warn-ending", isWarn && !hasErrAlert);
    hGpu.classList.toggle("err-alert", hasErrAlert);
    hGpu.setAttribute("aria-expanded", String(Boolean(st.sessOpen)));
    hGpu.title = ENABLE_BACKGROUND_GPU_UPGRADE_UI
      ? (isZh() ? "点击查看实例详情、运行日志、抢高配卡与加时关机" : "Session details, runtime logs, GPU upgrade & stop")
      : (isZh() ? "点击查看实例详情、运行日志与加时关机" : "Session details, runtime logs & stop");
    if (parts.length) {
      hGpu.innerHTML = `<span class="sess-live-dot ${hasErrAlert ? "is-err-dot" : ""}"></span><span>${esc(parts.join(" · "))}</span><span class="gpu-stat-chev">${st.sessOpen ? "▴" : "▾"}</span>`;
      hGpu.style.display = "inline-flex";
    } else {
      hGpu.style.display = "none";
    }
  }

  async function requestSessionExtend(addMins) {
    const idleOnly = addMins === null;
    const mins = Math.max(1, Math.min(2880, Math.round(Number(addMins) || 0)));
    if (!mins || st.sessExtBusy) return;
    st.sessExtBusy = true;
    renderShutdown(currentStatus());
    renderSessionPopoverBody($("sess-popover"), currentStatus(), true);
    try {
      const fresh = await gateApi("/_gate/extend", {
        method: "POST",
        body: JSON.stringify(idleOnly ? { idle_only: true } : { minutes: mins }),
      });
      if (typeof S !== "undefined" && S && fresh) {
        applyGateStatus(fresh);
      }
      st.sessExtMsg = idleOnly ? "" : (isZh() ? `已延长 ${fmtHumanDurationMin(mins)}` : `Extended by ${fmtHumanDurationMin(mins)}`);
      if (st._sessToastTimer) clearTimeout(st._sessToastTimer);
      st._sessToastTimer = setTimeout(() => {
        st.sessExtMsg = "";
        const pop = $("sess-popover");
        if (pop && !pop.hidden && currentStatus()) {
          renderSessionPopoverBody(pop, currentStatus(), true);
        }
      }, 2800);
    } catch (err) {
      alert(err.message);
    } finally {
      st.sessExtBusy = false;
      renderShutdown(currentStatus());
      syncHeaderAndViewport();
    }
  }

  async function loadHotSwitchPreview(targetPid) {
    if (!targetPid) return;
    const reqSeq = ++st._sessSwitchSeq;
    st.sessSwitchTarget = targetPid;
    st.sessSwitchPreview = null;
    st.sessSwitchLoading = true;
    st.sessSwitchErr = "";
    const pop = $("sess-popover");
    if (pop && !pop.hidden && currentStatus()) renderSessionPopoverBody(pop, currentStatus(), true);
    try {
      const data = await gateApi(`/_gate/switch/preview?profile=${encodeURIComponent(targetPid)}`);
      if (st._sessSwitchSeq !== reqSeq || st.sessSwitchTarget !== targetPid) return;
      st.sessSwitchPreview = data;
    } catch (err) {
      if (st._sessSwitchSeq !== reqSeq || st.sessSwitchTarget !== targetPid) return;
      st.sessSwitchErr = err.message || String(err);
    } finally {
      if (st._sessSwitchSeq === reqSeq && st.sessSwitchTarget === targetPid) {
        st.sessSwitchLoading = false;
        const pNow = $("sess-popover");
        if (pNow && !pNow.hidden && currentStatus()) {
          renderSessionPopoverBody(pNow, currentStatus(), true);
          positionSessionPopover();
        }
      }
    }
  }

  async function executeHotSwitch(targetPid) {
    if (!targetPid || st.sessSwitchBusy) return;
    st.sessSwitchBusy = true;
    st.sessSwitchErr = "";
    const pop = $("sess-popover");
    if (pop && !pop.hidden && currentStatus()) renderSessionPopoverBody(pop, currentStatus(), true);
    try {
      await gateApi("/_gate/switch", {
        method: "POST",
        body: JSON.stringify({ profile: targetPid }),
      });
      resetSessionPopoverState();
      notifyHostMenuBackdrop();
    } catch (err) {
      st.sessSwitchErr = err.message || String(err);
      if (pop && !pop.hidden && currentStatus()) renderSessionPopoverBody(pop, currentStatus(), true);
    } finally {
      st.sessSwitchBusy = false;
    }
  }

  function renderSessionPopoverBody(pop, s, forceRebuild = false) {
    if (!pop || !s) return;
    const nowSec = (Date.now() / 1000) + _serverClockOffset;
    const started = s.session_started || s.since || nowSec;
    const elapsedMin = Math.max(0, (nowSec - started) / 60);
    const remSec = calcLiveSessionRemainingSec(s);
    const remMin = remSec != null ? remSec / 60 : 0;
    const limitSec = s.session_limit_s || ((elapsedMin + remMin) * 60) || 21600;
    const remPct = Math.min(100, 100 * (remSec ?? 0) / Math.max(1, limitSec));
    const isWarn = s.warn === "session_ending" || (remSec > 0 && remSec <= (s.auto_stop?.warn_before_min ?? 10) * 60);
    const etaTs = s.shutdown?.at;
    const capLeft = remSec >= 3600 ? fmtHumanDurationMin(remMin) : fmtWaitClock(Math.ceil(remSec));
    const timerTitle = remSec > 0
      ? (isZh() ? `时长上限剩余 ${capLeft}` : `Session time left: ${capLeft}`)
      : (isZh() ? "本次使用时长已到" : "Session time is up");

    const rawProf = findProfileById(s.profile) || {
      id: s.profile || "",
      title: s.profile || "—",
      quant: "",
      description: "",
    };
    const gpu = s.accelerator || "GPU";
    const effQuant = String(rawProf.quant_by_gpu?.[String(gpu).toUpperCase()] || rawProf.quant || "");
    const prof = effQuant !== rawProf.quant ? { ...rawProf, quant: effQuant } : rawProf;
    const catalogMeta = serverGpus().find((g) => g.id === gpu);
    const vram = s.vram || catalogMeta?.vram || "";
    const cu = s.cu || null;
    const standbyGpu = (s.upgrade?.state && ["warming", "ready", "switching"].includes(s.upgrade.state))
      ? (s.upgrade.allocated_gpu || "")
      : "";
    const activeRate = cu?.per_hour != null ? Number(cu.per_hour) : 0;
    const standbyRate = cu?.standby_per_hour != null ? Number(cu.standby_per_hour) : 0;
    const totalRate = activeRate + standbyRate;
    const canExtendAny = Boolean(!s.shutdown?.restricted && s.can_extend_any !== false && (s.you?.owner || !(s.owner_only || []).includes("extend")));
    const canSwitch = Boolean(s.you?.owner || !(s.owner_only || []).includes("switch"));
    const canStop = s.can_stop !== false;
    // Offer "关机并锁定" only while this browser has an encrypted project unlocked. It is part of
    // structKey, so the 1s popover refresh rebuilds the footer when projects are (un)locked.
    const canStopLock = Boolean(canStop && window.kitProjects?.hasUnlockedEncrypted?.());
    const canUpgrade = isUpgradeUiEnabled(s);
    const upgState = effectiveUpgradeState(s);
    const acfg = s.auto_stop || {};
    const busyQueue = Boolean(
      s.queue_busy
      || ((s.queue?.running || 0) + (s.queue?.queued || 0) > 0)
      || st.jobs.some((j) => ["running", "archiving", "queued"].includes(j.status))
    );

    const structKey = [
      st.sessTab, gpu, vram, Boolean(s.high_mem), prof.id, prof.title, prof.quant,
      standbyGpu, Boolean(cu), canExtendAny, canSwitch, canStop, canStopLock, canUpgrade, upgState, st.sessExtBusy,
      st.sessExtMsg, st.sessStopConfirm, st.sessSwitchTarget, st.sessSwitchLoading,
      st.sessSwitchBusy, st.sessSwitchErr, Boolean(st.sessSwitchPreview),
      isWarn, busyQueue, s.shutdown?.phase, s.shutdown?.reason, remSec === 0, isZh() ? "zh" : "en",
    ].join("|");

    // If user is typing in custom/search input and structure hasn't changed, update live numbers in-place without losing focus!
    const activeEl = document.activeElement;
    const focusInsideCustom = Boolean(
      activeEl && (activeEl.id === "sess-custom-inp" || activeEl.id === "sess-custom-unit" || activeEl.id === "sess-log-search-inp")
    );
    const savedFocusId = (!forceRebuild && focusInsideCustom) ? activeEl.id : "";
    const savedSelStart = savedFocusId && typeof activeEl.selectionStart === "number" ? activeEl.selectionStart : null;
    const savedSelEnd = savedFocusId && typeof activeEl.selectionEnd === "number" ? activeEl.selectionEnd : null;
    if (!forceRebuild && pop.dataset.structKey === structKey && (focusInsideCustom || pop.children.length > 0)) {
      const elSub = pop.querySelector("#sess-time-sub");
      if (elSub) {
        elSub.textContent = isZh()
          ? `启动时间 ${fmtDateTimeFull(started)} · 已运行 ${fmtHumanDurationMin(elapsedMin)}`
          : `Started ${fmtDateTimeFull(started)} · Up ${fmtHumanDurationMin(elapsedMin)}`;
      }
      const elRate = pop.querySelector("#sess-rate-val");
      if (elRate && cu) elRate.textContent = `${totalRate.toFixed(2).replace(/\.?0+$/, "")} CU/h`;
      const elCuS = pop.querySelector("#sess-cu-session");
      if (elCuS && cu) elCuS.textContent = `${Number(cu.session || 0).toFixed(2)} CU`;
      const elCuT = pop.querySelector("#sess-cu-today");
      if (elCuT && cu) elCuT.textContent = `${Number(cu.today || 0).toFixed(2)}${acfg.daily_cu_budget ? ` / ${Number(acfg.daily_cu_budget).toFixed(0)}` : ""}`;
      const elCuM = pop.querySelector("#sess-cu-month");
      if (elCuM && cu) elCuM.textContent = `${Number(cu.month || 0).toFixed(1)}${acfg.monthly_cu_budget ? ` / ${Number(acfg.monthly_cu_budget).toFixed(0)}` : ""}`;
      const elCuB = pop.querySelector("#sess-cu-bal");
      if (elCuB && cu) elCuB.textContent = cu.balance != null ? Number(cu.balance).toFixed(1) : "—";
      const elRemT = pop.querySelector("#sess-rem-title");
      if (elRemT) elRemT.textContent = timerTitle;
      const elEta = pop.querySelector("#sess-eta-txt");
      if (elEta && etaTs != null) {
        elEta.textContent = isZh() ? `预计 ${fmtClockAt(etaTs)} 关机` : `Stops at ${fmtClockAt(etaTs)}`;
      }
      const elBar = pop.querySelector("#sess-rem-bar");
      if (elBar) elBar.style.width = `${remPct}%`;
      const elMem = pop.querySelector("#sess-mem-pill");
      if (elMem) elMem.textContent = formatTelemetrySummary(s);
      return;
    }

    pop.dataset.structKey = structKey;

    const cuGridHtml = cu ? `
      <div class="sess-cu-grid">
        <div class="sess-cu-item">
          <div class="sess-cu-lbl">${isZh() ? "本次已用" : "This Session"}</div>
          <div class="sess-cu-val" id="sess-cu-session">${Number(cu.session || 0).toFixed(2)} CU</div>
        </div>
        <div class="sess-cu-item">
          <div class="sess-cu-lbl">${isZh() ? "今日累计" : "Today"}</div>
          <div class="sess-cu-val" id="sess-cu-today">${Number(cu.today || 0).toFixed(2)}${acfg.daily_cu_budget ? ` / ${Number(acfg.daily_cu_budget).toFixed(0)}` : ""}</div>
        </div>
        <div class="sess-cu-item">
          <div class="sess-cu-lbl">${isZh() ? "本月累计" : "Month"}</div>
          <div class="sess-cu-val" id="sess-cu-month">${Number(cu.month || 0).toFixed(1)}${acfg.monthly_cu_budget ? ` / ${Number(acfg.monthly_cu_budget).toFixed(0)}` : ""}</div>
        </div>
        <div class="sess-cu-item">
          <div class="sess-cu-lbl">${isZh() ? "CU 余额" : "Balance"}</div>
          <div class="sess-cu-val" id="sess-cu-bal">${cu.balance != null ? Number(cu.balance).toFixed(1) : "—"}</div>
        </div>
      </div>
    ` : "";

    const extendControlsHtml = canExtendAny ? `
      <div class="sess-ext-presets">
        <button type="button" class="sess-ext-btn" data-sess-ext="30" ${st.sessExtBusy ? "disabled" : ""}>+30m</button>
        <button type="button" class="sess-ext-btn" data-sess-ext="60" ${st.sessExtBusy ? "disabled" : ""}>+1h</button>
        <button type="button" class="sess-ext-btn" data-sess-ext="180" ${st.sessExtBusy ? "disabled" : ""}>+3h</button>
        <button type="button" class="sess-ext-btn" data-sess-ext="360" ${st.sessExtBusy ? "disabled" : ""}>+6h</button>
      </div>
      <div class="sess-ext-custom">
        <span class="sess-ext-lbl">${isZh() ? "自定义加时" : "Custom"}</span>
        <input type="number" class="sess-ext-inp" id="sess-custom-inp" min="1" max="2880" value="${esc(st.sessExtVal)}" ${st.sessExtBusy ? "disabled" : ""}>
        <select class="sess-ext-unit" id="sess-custom-unit" ${st.sessExtBusy ? "disabled" : ""}>
          <option value="min" ${st.sessExtUnit === "min" ? "selected" : ""}>${isZh() ? "分钟" : "min"}</option>
          <option value="hour" ${st.sessExtUnit === "hour" ? "selected" : ""}>${isZh() ? "小时" : "hours"}</option>
        </select>
        <button type="button" class="sess-ext-apply" id="sess-custom-apply" ${st.sessExtBusy ? "disabled" : ""}>
          ${isZh() ? "加时" : "Extend"}
        </button>
      </div>
      ${st.sessExtMsg ? `<div class="sess-ext-feedback">${esc(st.sessExtMsg)}</div>` : ""}
    ` : "";

    const idleMin = acfg.idle_timeout_min ?? 30;
    const closeMin = acfg.stop_on_page_close_min ?? 5;
    const policyParts = [];
    if (idleMin) policyParts.push(isZh() ? `空闲 ${idleMin}m 休眠` : `Idle ${idleMin}m`);
    if (closeMin) policyParts.push(isZh() ? `关网页 ${closeMin}m 休眠` : `Tab close ${closeMin}m`);
    if (s.shutdown?.phase === "busy") policyParts.push(shutdownMessage(s.shutdown));

    const hasPopErrDot = Boolean(st.unseenLogErrors > 0 || (s.last_crash && !s.last_crash.recovered));
    const errLogTotal = st.runtimeLogs.filter((r) => r.lvl === "ERROR" || r.lvl === "WARN").length;
    const memSummaryTxt = formatTelemetrySummary(s);

    pop.innerHTML = `
      <div class="sess-top">
        <div style="min-width:0">
          <div class="sess-gpu-line">
            <span class="sess-gpu-dot ${hasPopErrDot ? "is-err-dot" : ""}"></span>
            <span class="sess-gpu-title">${esc(vram ? `${gpu} · ${vram}` : gpu)}</span>
            ${s.high_mem ? `<span class="sess-hm-tag">${isZh() ? "高内存" : "High-RAM"}</span>` : ""}
          </div>
          <div class="sess-time-sub" id="sess-time-sub">
            ${esc(isZh()
              ? `启动时间 ${fmtDateTimeFull(started)} · 已运行 ${fmtHumanDurationMin(elapsedMin)}`
              : `Started ${fmtDateTimeFull(started)} · Up ${fmtHumanDurationMin(elapsedMin)}`)}
          </div>
        </div>
        <div class="sess-top-right">
          ${canUpgrade && upgState === "idle" ? `
            <button type="button" class="sess-upg-open-btn" id="sess-open-upg-btn">${isZh() ? "抢高配卡" : "Upgrade GPU"}</button>
          ` : ""}
          ${cu ? `
            <div class="sess-rate-box">
              <div class="sess-rate-val" id="sess-rate-val">${totalRate.toFixed(2).replace(/\.?0+$/, "")} CU/h</div>
              <div class="sess-rate-sub">
                ${esc(standbyGpu
                  ? (isZh() ? `当前 ${activeRate.toFixed(2)} + 预热 ${standbyGpu} ${standbyRate.toFixed(1)}` : `${activeRate.toFixed(2)} + ${standbyGpu} ${standbyRate.toFixed(1)}`)
                  : (isZh() ? "实时费率" : "Live rate"))}
              </div>
            </div>
          ` : ""}
        </div>
      </div>

      <div class="sess-tab-row">
        <div class="sess-tab-seg" role="tablist">
          <button type="button" class="sess-tab-btn ${st.sessTab !== "logs" ? "active" : ""}" id="sess-pop-tab-overview" role="tab" aria-selected="${st.sessTab !== "logs"}">
            ${isZh() ? "实例与算力" : "Instance"}
          </button>
          <button type="button" class="sess-tab-btn ${st.sessTab === "logs" ? "active" : ""}" id="sess-pop-tab-logs" role="tab" aria-selected="${st.sessTab === "logs"}">
            <span>${isZh() ? "运行日志" : "Logs"}</span>
            <span class="sess-tab-err-cnt" id="sess-log-err-badge" ${errLogTotal > 0 ? "" : "hidden"}>${errLogTotal}</span>
          </button>
        </div>
        <span class="sess-mem-pill" id="sess-mem-pill" title="${esc(memSummaryTxt)}">${esc(memSummaryTxt)}</span>
      </div>

      <div class="sess-pane" id="sess-pane-overview" ${st.sessTab === "logs" ? "hidden" : ""}>
      <div class="sess-prof-box">
        <div class="sess-prof-meta">
          <span>${isZh() ? "当前模型" : "Active Model"}</span>
          ${s.woken_by ? `<span class="sess-prof-by" title="${esc(s.woken_by)}">${esc(isZh() ? `开机账号：${s.woken_by}` : `By: ${s.woken_by}`)}</span>` : ""}
        </div>
        <div class="sess-prof-head-row">
          <div class="sess-prof-name">
            <span>${esc(prof.title)}</span>
            ${prof.quant ? `<span class="kit-quant-badge">${esc(prof.quant)}</span>` : ""}
          </div>
          ${canSwitch ? `<button type="button" class="sess-switch-btn" id="sess-switch-btn" ${st.sessSwitchBusy ? "disabled" : ""}>${isZh() ? "切换预设 ▾" : "Switch ▾"}</button>` : ""}
        </div>
        ${prof.description ? `<div class="sess-prof-desc">${esc(prof.description)}</div>` : ""}
        ${st.sessSwitchTarget ? (() => {
          const tgtProf = findProfileById(st.sessSwitchTarget);
          const pv = st.sessSwitchPreview;
          const tTitle = pv?.target_title || tgtProf?.title || st.sessSwitchTarget;
          const tQuant = pv?.target_quant || tgtProf?.quant || "";
          const hasVramWarn = Boolean(pv && pv.vram_warning);
          const hasJobWarn = Boolean((pv && pv.active_jobs > 0) || busyQueue);
          return `
            <div class="sess-switch-confirm ${hasVramWarn ? "danger" : ""}">
              <div class="sess-switch-target">
                <span>${esc(isZh() ? `切换至：${tTitle}` : `Switch to: ${tTitle}`)}</span>
                ${tQuant ? `<span class="kit-quant-badge">${esc(tQuant)}</span>` : ""}
              </div>
              ${st.sessSwitchLoading ? `<div class="sess-prof-desc">${isZh() ? "正在计算共享权重与下载体积…" : "Calculating weight reuse…"}</div>` : (pv ? `
                <div class="sess-switch-stats">
                  <span class="sess-switch-pill good">${esc(isZh() ? `保留当前 ${gpu} 显卡` : `Keep ${gpu}`)}</span>
                  ${pv.shared_gb > 0 ? `<span class="sess-switch-pill good">${esc(isZh() ? `复用共享权重 ${pv.shared_gb} GB` : `Reuse ${pv.shared_gb} GB`)}</span>` : ""}
                  <span class="sess-switch-pill">${esc(isZh() ? `需补下 ${pv.download_gb} GB` : `Download ${pv.download_gb} GB`)}</span>
                </div>
                ${hasVramWarn ? `<div class="sess-switch-warn err">${esc(pv.vram_warning)}</div>` : ""}
                ${hasJobWarn ? `<div class="sess-switch-warn">${esc(isZh() ? "当前有任务正在运行或排队，切换将中断当前任务并自动清理不再使用的旧模型文件以腾出空间。" : "Active job will be interrupted and unused weights pruned.")}</div>` : ""}
              ` : "")}
              ${st.sessSwitchErr ? `<div class="sess-switch-warn err">${esc(st.sessSwitchErr)}</div>` : ""}
              <div class="sess-switch-acts">
                <button type="button" class="sess-ext-btn" id="sess-sw-cancel" ${st.sessSwitchBusy ? "disabled" : ""}>${isZh() ? "取消" : "Cancel"}</button>
                <button type="button" class="sess-ext-apply" id="sess-sw-confirm" ${st.sessSwitchLoading || st.sessSwitchBusy ? "disabled" : ""}>
                  ${esc(st.sessSwitchBusy
                    ? (isZh() ? "正在发起切换…" : "Switching…")
                    : (hasVramWarn ? (isZh() ? "仍要原地切换" : "Switch Anyway") : (isZh() ? "确认原地切换" : "Switch In-Place")))}
                </button>
              </div>
            </div>
          `;
        })() : ""}
      </div>

      ${cuGridHtml}

      ${remSec != null || s.shutdown ? `
        <div class="sess-timer-box ${isWarn ? "warn" : ""}">
          <div class="sess-timer-head">
            <span class="sess-timer-title" id="sess-rem-title">
              ${esc(timerTitle)}
            </span>
            <span class="sess-timer-eta" id="sess-eta-txt">
              ${esc(etaTs != null ? (isZh() ? `预计 ${fmtClockAt(etaTs)} 关机` : `Stops at ${fmtClockAt(etaTs)}`) : "")}
            </span>
          </div>
          <div class="easy-progress-track" style="height:6px" ${remSec > 0 ? "" : "hidden"}>
            <div class="easy-progress-fill" id="sess-rem-bar" style="width:${remPct}%"></div>
          </div>
          ${extendControlsHtml}
        </div>
      ` : ""}
      </div>

      <div class="sess-pane" id="sess-pane-logs" ${st.sessTab === "logs" ? "" : "hidden"}>
        <div class="sess-crash-strip" id="sess-crash-strip" hidden></div>
        <div class="sess-log-toolbar">
          <div class="sess-log-filters" id="sess-log-filters"></div>
          <div class="sess-log-tools">
            <label class="sess-log-chk">
              <input type="checkbox" id="sess-log-wrap-chk" ${st.sessLogWrap ? "checked" : ""}>
              <span>${isZh() ? "换行" : "Wrap"}</span>
            </label>
            <button type="button" class="sess-log-act" id="sess-log-refresh-btn" ${st.sessLogPullBusy ? "disabled" : ""}>
              ${isZh() ? "刷新" : "Refresh"}
            </button>
            <button type="button" class="sess-log-act" id="sess-log-copy-btn">
              ${isZh() ? "复制" : "Copy"}
            </button>
          </div>
        </div>
        <input type="search" class="sess-log-search" id="sess-log-search-inp" value="${esc(st.sessLogQuery)}" placeholder="${esc(isZh() ? "搜索日志、节点名、Traceback 或内存关键字…" : "Filter logs, node, traceback…")}" autocomplete="off">
        <div class="sess-log-scroll" id="sess-log-scroll">
          <table class="sess-log-table">
            <thead>
              <tr>
                <th>${isZh() ? "时间" : "Time"}</th>
                <th>${isZh() ? "来源" : "Source"}</th>
                <th>${isZh() ? "级别" : "Level"}</th>
                <th>${isZh() ? "内容" : "Message"}</th>
              </tr>
            </thead>
            <tbody id="sess-log-tbody"></tbody>
          </table>
        </div>
      </div>

      <div class="sess-foot">
        <span style="min-width:0">${esc(policyParts.join(" · "))}</span>
        ${canStop ? `
          <span style="display:inline-flex;gap:6px;flex-shrink:0">
          <button type="button" class="sess-stop-btn ${st.sessStopConfirm === "stop" ? "confirming" : ""}" id="sess-pop-stop-btn">
            ${esc(st.sessStopConfirm === "stop"
              ? (isZh() ? (canStopLock ? "确认仅关机" : "确认关机") : "Confirm?")
              : (isZh() ? (canStopLock ? "仅关机" : "关机") : (canStopLock ? "Stop only" : "Stop")))}
          </button>
          ${canStopLock ? `
          <button type="button" class="sess-stop-btn ${st.sessStopConfirm === "lock" ? "confirming" : ""}" id="sess-pop-stop-lock-btn" style="display:inline-flex;align-items:center;gap:4px">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>
            ${esc(st.sessStopConfirm === "lock"
              ? (isZh() ? "确认关机并锁定" : "Confirm?")
              : (isZh() ? "关机并锁定" : "Stop & lock"))}
          </button>
          ` : ""}
          </span>
        ` : ""}
      </div>
    `;

    const openUpgBtn = pop.querySelector("#sess-open-upg-btn");
    const tabOvBtn = pop.querySelector("#sess-pop-tab-overview");
    if (tabOvBtn) {
      tabOvBtn.onclick = (e) => {
        e.stopPropagation();
        if (st.sessTab === "overview") return;
        st.sessTab = "overview";
        renderSessionPopoverBody(pop, s, true);
        positionSessionPopover();
      };
    }
    const tabLgBtn = pop.querySelector("#sess-pop-tab-logs");
    if (tabLgBtn) {
      tabLgBtn.onclick = (e) => {
        e.stopPropagation();
        st.sessTab = "logs";
        st.unseenLogErrors = 0;
        const hGpu = $("h-gpu");
        if (hGpu) updateSessionHeaderPill(hGpu, s);
        renderSessionPopoverBody(pop, s, true);
        positionSessionPopover();
        pullLiveRuntimeLogs(false);
      };
    }
    const wrapChk = pop.querySelector("#sess-log-wrap-chk");
    if (wrapChk) {
      wrapChk.onchange = () => {
        st.sessLogWrap = wrapChk.checked;
        renderSessionLogSectionInPlace(pop);
      };
    }
    const logSearchInp = pop.querySelector("#sess-log-search-inp");
    if (logSearchInp) {
      logSearchInp.oninput = () => {
        st.sessLogQuery = logSearchInp.value;
        renderSessionLogSectionInPlace(pop);
      };
    }
    const logRefreshBtn = pop.querySelector("#sess-log-refresh-btn");
    if (logRefreshBtn) {
      logRefreshBtn.onclick = (e) => {
        e.stopPropagation();
        pullLiveRuntimeLogs(false);
      };
    }
    const logCopyBtn = pop.querySelector("#sess-log-copy-btn");
    if (logCopyBtn) {
      logCopyBtn.onclick = async (e) => {
        e.stopPropagation();
        const text = filterRuntimeLogs(st.runtimeLogs)
          .map((r) => `[${r.ts}] [${r.src}] [${r.lvl}] ${r.msg}`)
          .join("\n");
        try {
          await navigator.clipboard.writeText(text);
          logCopyBtn.textContent = isZh() ? "已复制" : "Copied";
          setTimeout(() => {
            if (logCopyBtn.isConnected) logCopyBtn.textContent = isZh() ? "复制" : "Copy";
          }, 1200);
        } catch (_) { /* ignore */ }
      };
    }
    renderSessionLogSectionInPlace(pop);
    if (openUpgBtn) {
      openUpgBtn.onclick = (e) => {
        e.stopPropagation();
        resetSessionPopoverState();
        st.upgOpen = true;
        syncHeaderAndViewport();
      };
    }

    const swBtn = pop.querySelector("#sess-switch-btn");
    if (swBtn) {
      swBtn.onclick = (e) => {
        e.stopPropagation();
        openCascadeMenu({
          kind: "hot-switch",
          gpu: "",
          anchorEl: swBtn,
          anchorSelector: "#sess-switch-btn",
          currentPid: st.sessSwitchTarget || s.profile || "",
          hasOverride: false,
        });
      };
    }
    const swCancel = pop.querySelector("#sess-sw-cancel");
    if (swCancel) {
      swCancel.onclick = (e) => {
        e.stopPropagation();
        st.sessSwitchTarget = "";
        st.sessSwitchPreview = null;
        st.sessSwitchLoading = false;
        st.sessSwitchErr = "";
        renderSessionPopoverBody(pop, s, true);
      };
    }
    const swConfirm = pop.querySelector("#sess-sw-confirm");
    if (swConfirm) {
      swConfirm.onclick = (e) => {
        e.stopPropagation();
        executeHotSwitch(st.sessSwitchTarget);
      };
    }
    pop.querySelectorAll("[data-sess-ext]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        requestSessionExtend(Number(btn.dataset.sessExt));
      };
    });
    const inp = pop.querySelector("#sess-custom-inp");
    const sel = pop.querySelector("#sess-custom-unit");
    const appBtn = pop.querySelector("#sess-custom-apply");
    if (inp) {
      inp.oninput = () => { st.sessExtVal = inp.value; };
      inp.onkeydown = (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          const n = Number(inp.value);
          if (n > 0) requestSessionExtend(st.sessExtUnit === "hour" ? n * 60 : n);
        }
      };
    }
    if (sel) {
      sel.onchange = () => { st.sessExtUnit = sel.value; };
    }
    if (appBtn) {
      appBtn.onclick = (e) => {
        e.stopPropagation();
        const n = Number(inp ? inp.value : st.sessExtVal);
        if (!n || n <= 0) return;
        requestSessionExtend(st.sessExtUnit === "hour" ? n * 60 : n);
      };
    }
    const bindStop = (btn, kind) => {
      if (!btn) return;
      btn.onclick = async (e) => {
        e.stopPropagation();
        if (st.sessStopConfirm !== kind) {
          st.sessStopConfirm = kind;
          if (st._sessStopTimer) clearTimeout(st._sessStopTimer);
          st._sessStopTimer = setTimeout(() => {
            st.sessStopConfirm = false;
            if (!pop.hidden && currentStatus()) renderSessionPopoverBody(pop, currentStatus(), true);
          }, 3800);
          renderSessionPopoverBody(pop, s, true);
          return;
        }
        resetSessionPopoverState();
        notifyHostMenuBackdrop();
        const lock = kind === "lock";
        try {
          if (window.kitProjects?.stopGpu) await window.kitProjects.stopGpu(lock);
          else await gateApi("/_gate/stop", { method: "POST", body: JSON.stringify(lock ? { lock_projects: true } : {}) });
        } catch (err) {
          alert(err.message);
        }
      };
    };
    bindStop(pop.querySelector("#sess-pop-stop-btn"), "stop");
    bindStop(pop.querySelector("#sess-pop-stop-lock-btn"), "lock");
    if (savedFocusId) {
      const nextFocusEl = pop.querySelector(`#${savedFocusId}`);
      if (nextFocusEl) {
        nextFocusEl.focus();
        if (savedSelStart !== null && savedSelEnd !== null && typeof nextFocusEl.setSelectionRange === "function") {
          try { nextFocusEl.setSelectionRange(savedSelStart, savedSelEnd); } catch (_) { /* ignore */ }
        }
      }
    }
  }

  function renderSessionHeaderControl(isReady, s) {
    const cap = $("compute-capsule");
    const hGpu = $("h-gpu");
    const pop = $("sess-popover");
    if (!hGpu || !pop) return;
    if (!isReady || !s) {
      if (cap) cap.hidden = true;
      hGpu.style.display = "none";
      const hadFloating = Boolean(st.sessOpen || st.cascadeCtx?.kind === "hot-switch" || st._sessStopTimer);
      resetSessionPopoverState();
      if (hadFloating) notifyHostMenuBackdrop();
      return;
    }
    if (cap) cap.hidden = false;
    updateSessionHeaderPill(hGpu, s);
    pop.hidden = !st.sessOpen;
    notifyHostMenuBackdrop();
    if (!st.sessOpen) return;
    renderSessionPopoverBody(pop, s, false);
    positionSessionPopover();
  }

  // ── Background High-Tier GPU Upgrade Hunt & Manual Cutover UI ────────────
  const TIER_RANK = { B200: 100, H200: 95, G4: 90, H100: 85, A100_HIGH_MEM: 80, A100: 75, L40S: 60, L4: 40, T4: 10 };

  function ensureUpgradeQueue(curGpu) {
    const cur = String(curGpu || "").toUpperCase();
    const catalog = serverGpus().filter((g) => g.id !== cur);
    const curRank = TIER_RANK[cur] ?? 35;
    if (!st.upgQueue || st.upgQueueForGpu !== cur) {
      const sorted = [...catalog].sort((a, b) => (TIER_RANK[b.id] ?? 50) - (TIER_RANK[a.id] ?? 50));
      st.upgQueue = sorted.map((g) => ({
        id: g.id,
        enabled: g.eligible !== false && g.id !== "T4" && (TIER_RANK[g.id] ?? 50) > curRank,
      }));
      if (!st.upgQueue.some((x) => x.enabled)) {
        st.upgQueue.forEach((x) => {
          if (x.id !== "T4") x.enabled = true;
        });
      }
      st.upgQueueForGpu = cur;
      return;
    }
    const known = new Set(st.upgQueue.map((x) => x.id));
    for (const g of catalog) {
      if (!known.has(g.id)) {
        st.upgQueue.push({ id: g.id, enabled: g.id !== "T4" && (TIER_RANK[g.id] ?? 50) > curRank });
      }
    }
    st.upgQueue = st.upgQueue.filter((x) => x.id !== cur);
  }

  function calcUpgradeRemainHoldSec(upg) {
    if (!upg || upg.state !== "ready") return null;
    if (upg.hold_expires_at != null) {
      const nowSec = (Date.now() / 1000) + _serverClockOffset;
      return Math.max(0, Math.round(Number(upg.hold_expires_at) - nowSec));
    }
    return typeof upg.remaining_hold_s === "number" ? upg.remaining_hold_s : null;
  }

  function formatUpgradeTriggerHtml(upg) {
    const uState = upg?.state || "idle";
    const tgt = upg?.allocated_gpu || "GPU";
    if (uState === "hunting") {
      const rTxt = upg.round ? `第 ${upg.round} 轮` : "";
      const fullTxt = isZh() ? `后台抢卡 ${rTxt}`.trim() : `Hunting R${upg.round || 1}`;
      const shortTxt = isZh() ? `抢卡 R${upg.round || 1}` : `Hunt R${upg.round || 1}`;
      return `<span class="hunt-pulse"></span><span class="upg-lbl-full">${esc(fullTxt)}</span><span class="upg-lbl-short">${esc(shortTxt)}</span>`;
    }
    if (uState === "warming") {
      const pct = upg.progress?.pct ? ` ${upg.progress.pct}%` : "";
      const fullTxt = `${tgt} ${isZh() ? `预热中${pct}` : `Warming${pct}`}`;
      const shortTxt = `${tgt}${pct || (isZh() ? " 预热" : "")}`;
      return `<span class="hunt-pulse"></span><span class="upg-lbl-full">${esc(fullTxt)}</span><span class="upg-lbl-short">${esc(shortTxt)}</span>`;
    }
    if (uState === "ready") {
      const rem = calcUpgradeRemainHoldSec(upg);
      const clkFull = rem != null ? ` (${fmtWaitClock(rem)})` : "";
      const clkShort = rem != null ? ` ${fmtWaitClock(rem)}` : "";
      const fullTxt = `${tgt} ${isZh() ? `已就绪 · 切换${clkFull}` : `Ready · Switch${clkFull}`}`;
      const shortTxt = isZh() ? `切 ${tgt}${clkShort}` : `${tgt}${clkShort}`;
      return `<span class="upg-lbl-full">${esc(fullTxt)}</span><span class="upg-lbl-short">${esc(shortTxt)}</span>`;
    }
    if (uState === "switching") {
      const fullTxt = isZh() ? "正在切换实例…" : "Switching…";
      const shortTxt = isZh() ? "切换中…" : "Switch…";
      return `<span class="hunt-pulse"></span><span class="upg-lbl-full">${esc(fullTxt)}</span><span class="upg-lbl-short">${esc(shortTxt)}</span>`;
    }
    const fullTxt = isZh() ? "↑ 后台抢高配卡" : "↑ Upgrade GPU";
    const shortTxt = isZh() ? "↑抢卡" : "↑GPU";
    return `<span class="upg-lbl-full">${esc(fullTxt)}</span><span class="upg-lbl-short">${esc(shortTxt)}</span>`;
  }

  function positionUpgradePopover() {
    const pop = $("upg-popover");
    const wrap = $("upg-dropdown");
    const trig = $("upg-trigger-btn");
    const anchor = (!trig || !wrap || wrap.hidden) ? ($("compute-capsule") || $("h-gpu")) : trig;
    if (!pop || pop.hidden || !anchor) return;
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const { top: vTop, bottom: vBottom } = liveViewportBounds();
    const hdr = document.querySelector(".site-header");
    const hdrBottom = (hdr && hdr.style.display !== "none") ? hdr.getBoundingClientRect().bottom : 54;
    const shutBar = $("shutdown-bar");
    const shutBottom = (shutBar && !shutBar.hidden) ? shutBar.getBoundingClientRect().bottom : 0;
    if (vw <= 640) {
      const rawTop = Math.round(Math.max(vTop + 10, hdrBottom + 6, shutBottom + 6));
      const topPx = Math.max(vTop + 10, Math.min(rawTop, Math.floor(vBottom - 58)));
      pop.style.top = `${topPx}px`;
      pop.style.left = "10px";
      pop.style.right = "10px";
      pop.style.width = "auto";
      pop.style.maxHeight = `${Math.max(48, Math.floor(vBottom - topPx - 10))}px`;
      return;
    }
    const rect = anchor.getBoundingClientRect();
    const popW = Math.min(490, vw - 24);
    const clampedLeft = Math.max(12, Math.min(rect.right - popW, vw - popW - 12));
    const rawTop = Math.round(Math.max(vTop + 10, hdrBottom + 6, rect.bottom + 8, shutBottom + 6));
    const topPx = Math.max(vTop + 10, Math.min(rawTop, Math.floor(vBottom - 58)));
    pop.style.width = `${Math.round(popW)}px`;
    pop.style.left = `${Math.round(clampedLeft)}px`;
    pop.style.right = "auto";
    pop.style.top = `${topPx}px`;
    pop.style.maxHeight = `${Math.max(48, Math.floor(vBottom - topPx - 10))}px`;
  }

  function renderUpgradeHeaderControl(isReady, s) {
    const cap = $("compute-capsule");
    const wrap = $("upg-dropdown");
    const trig = $("upg-trigger-btn");
    const pop = $("upg-popover");
    if (!wrap || !trig || !pop) return;

    const canControl = Boolean(isReady && isUpgradeUiEnabled(s));
    if (!canControl) {
      wrap.hidden = true;
      if (cap) cap.classList.remove("has-upg");
      const hadFloating = Boolean(st.upgOpen || st.cascadeCtx?.kind === "upg-gpu");
      resetUpgradePopoverState();
      st._lastUpgState = "idle";
      if (hadFloating) notifyHostMenuBackdrop();
      return;
    }
    const upg = s.upgrade || { state: "idle" };
    const uState = effectiveUpgradeState(upg);
    const showBarTrig = uState !== "idle";
    wrap.hidden = !showBarTrig;
    if (cap) cap.classList.toggle("has-upg", showBarTrig);

    // Auto-open the popover once when a background upgrade GPU finishes pre-warming (unless a modal dialog is open)!
    if (uState === "ready" && st._lastUpgState !== "ready" && !isHostAuthModalOpen()) {
      if (typeof window.closeAllMenus === "function") window.closeAllMenus();
      resetSessionPopoverState();
      st.upgOpen = true;
    }
    st._lastUpgState = uState;

    trig.className = "upg-trigger-btn";
    if (uState === "hunting") trig.classList.add("hunting");
    else if (uState === "warming" || uState === "switching") trig.classList.add("warming");
    else if (uState === "ready") trig.classList.add("ready-switch");
    trig.innerHTML = formatUpgradeTriggerHtml(upg);

    trig.setAttribute("aria-expanded", String(st.upgOpen));
    pop.hidden = !st.upgOpen;
    notifyHostMenuBackdrop();
    if (!st.upgOpen) return;

    renderUpgradePopoverBody(pop, s, upg);
    positionUpgradePopover();
  }

  function renderUpgradePopoverBody(pop, s, upg) {
    const curGpu = s.accelerator || "GPU";
    const activePid = s.profile || currentSelectedProfileId();
    const uState = effectiveUpgradeState(upg);
    ensureUpgradeQueue(curGpu);
    const catalogMap = new Map(serverGpus().map((g) => [g.id, g]));
    const hasBusyJob = st.jobs.some((j) => ["running", "archiving", "queued"].includes(j.status))
      || ((s.queue?.running || 0) + (s.queue?.queued || 0) > 0);
    const topHist = Array.isArray(upg.history) && upg.history.length ? upg.history[0] : null;
    const upgSig = JSON.stringify({
      uState,
      curGpu,
      activePid,
      hold: st.upgHoldMin,
      busy: st.upgActionBusy,
      hasBusyJob,
      err: upg.error || "",
      profsLen: currentProfiles().length,
      q: (st.upgQueue || []).map((x) => [x.id, x.enabled, st.upgGpuProfiles[x.id] || ""]),
      cands: upg.candidates || [],
      gp: upg.gpu_profiles || {},
      curTry: upg.current_gpu || "",
      phase: upg.phase || "",
      round: upg.round || 0,
      attTot: upg.attempts_total || 0,
      alloc: upg.allocated_gpu || "",
      tgtPid: upg.target_profile || "",
      pct: upg.progress?.pct ?? null,
      ext: upg.extends_used || 0,
      hLen: Array.isArray(upg.history) ? upg.history.length : 0,
      hTop: topHist ? [topHist.ts, topHist.gpu, topHist.state] : null,
      lang: isZh() ? "zh" : "en",
    });
    if (pop.dataset.structKey === upgSig && pop.children.length > 0) {
      return;
    }
    const prevGridScroll = pop.querySelector(".upg-gpu-grid")?.scrollTop || 0;
    const prevHistScroll = pop.querySelector(".hunt-history-list")?.scrollTop || 0;
    pop.dataset.structKey = upgSig;

    if (uState === "idle") {
      const enabledIds = st.upgQueue.filter((x) => x.enabled).map((x) => x.id);
      const curModelLbl = isZh() ? "当前模型" : "Current";
      const activeProfObj = findProfileById(activePid);
      let rankNo = 0;
      const rowsHtml = st.upgQueue.map((item, idx) => {
        const meta = catalogMap.get(item.id) || { id: item.id, vram: "" };
        const ovPid = st.upgGpuProfiles[item.id] || "";
        const ovProf = (ovPid && ovPid !== activePid) ? findProfileById(ovPid) : null;
        const badgeNum = item.enabled ? (++rankNo) : null;
        const chipBtn = `
          <button type="button" class="gpu-prof-chip upg-inline-chip ${ovProf ? "custom" : ""}" data-upg-prof-gpu="${esc(item.id)}" title="${esc(ovProf ? `${ovProf.title} ${ovProf.quant || ""}`.trim() : (isZh() ? "点击为该显卡单独指定切换后的模型预设" : "Assign model for this GPU"))}">
            ${formatGpuProfileChipHtml(ovProf, curModelLbl, activeProfObj)}
          </button>
        `;
        return `
          <div class="upg-gpu-row ${item.enabled ? "enabled" : "disabled"}">
            <label class="upg-gpu-lbl">
              <input type="checkbox" data-upg-chk="${idx}" ${item.enabled ? "checked" : ""}>
              <span class="upg-rank-badge ${badgeNum ? "active" : ""}">${badgeNum || "·"}</span>
              <span class="upg-gpu-name">${esc(item.id)}</span>
              ${meta.vram ? `<span class="upg-gpu-vram">${esc(meta.vram)}</span>` : ""}
            </label>
            <div class="upg-row-right">
              ${chipBtn}
              <div class="upg-order-btns">
                <button type="button" class="upg-order-btn" data-upg-up="${idx}" ${idx === 0 ? "disabled" : ""}>↑</button>
                <button type="button" class="upg-order-btn" data-upg-dn="${idx}" ${idx === st.upgQueue.length - 1 ? "disabled" : ""}>↓</button>
              </div>
            </div>
          </div>
        `;
      }).join("");

      const holdPills = [5, 10, 15, 30].map((m) =>
        `<button type="button" class="easy-choice-pill ${st.upgHoldMin === m ? "active" : ""}" data-upg-hold="${m}" style="height:26px;padding:0 8px;font-size:11.5px">${m}${isZh() ? "分" : "m"}</button>`
      ).join("");

      const errBanner = upg.error
        ? `<div class="upg-err-banner">${esc(upg.error)}</div>`
        : "";

      pop.innerHTML = `
        <div class="upg-head">
          <span class="upg-head-title">${esc(isZh() ? `后台抢更高配显卡（当前 ${curGpu} 照常使用）` : `Hunt Higher GPU (keep ${curGpu} live)`)}</span>
          <button type="button" class="easy-asset-close" id="upg-close-btn">✕</button>
        </div>
        ${errBanner}
        ${rowsHtml ? `<div class="upg-gpu-grid">${rowsHtml}</div>` : `<div class="upg-hold-hint">${isZh() ? "暂无其他可选显卡档位" : "No other GPU tiers available"}</div>`}
        <div class="upg-foot-row">
          <div class="upg-hold-inline" title="${esc(isZh() ? `超时未切自动释放新卡，不打断当前 ${curGpu}；任务未跑完可随时加时保留` : "Auto-releases standby VM on timeout without interrupting active VM.")}">
            <span class="upg-hold-lbl">${isZh() ? "新卡保留" : "Hold"}</span>
            <div class="easy-pill-choices">${holdPills}</div>
          </div>
          <button type="button" class="upg-btn-primary" id="upg-start-btn" ${enabledIds.length === 0 || st.upgActionBusy ? "disabled" : ""}>
            ${esc(st.upgActionBusy ? (isZh() ? "启动中…" : "Starting…") : (isZh() ? "开始抢卡" : "Start Hunt"))}
          </button>
        </div>
      `;
    } else if (uState === "hunting") {
      const cands = Array.isArray(upg.candidates) ? upg.candidates : [];
      const gpMap = upg.gpu_profiles || {};
      const allHist = Array.isArray(upg.history) ? upg.history : [];
      const hist = allHist.slice(0, 20);
      const totalAttempts = Math.max(Number(upg.attempts_total) || 0, allHist.length);
      const isPreflight = allHist.length === 0 && !upg.current_gpu;
      const isCooldown = !isPreflight && !upg.current_gpu;
      const activeRound = Math.max(1, Number(upg.round) || 1);
      const firstGpu = cands[0] || "";
      const focusGpu = (isPreflight || isCooldown) ? firstGpu : (upg.current_gpu || firstGpu);
      const activeProfObj = findProfileById(activePid);
      const focusMappedPid = focusGpu && gpMap[focusGpu] ? gpMap[focusGpu] : activePid;
      const focusProfObj = findProfileById(focusMappedPid) || activeProfObj;
      const focusLabel = (focusGpu && gpMap[focusGpu] && gpMap[focusGpu] !== activePid && focusProfObj)
        ? focusProfObj.title
        : (focusProfObj ? `${isZh() ? "当前模型 · " : "Current · "}${focusProfObj.title}` : (isZh() ? "当前模型" : "Current"));
      const focusQuant = focusProfObj?.quant || "";

      const chainHtml = cands.map((g, i) => {
        const isCurrentTry = !isPreflight && g === upg.current_gpu && upg.phase === "trying";
        const isNextSwitch = !isPreflight && g === upg.current_gpu && upg.phase !== "trying";
        const isNextFirst = (isPreflight || isCooldown) && i === 0;
        const mappedProf = gpMap[g] && gpMap[g] !== activePid ? findProfileById(gpMap[g]) : activeProfObj;
        const qTag = mappedProf?.quant ? `<span class="upg-pill-quant">${esc(mappedProf.quant)}</span>` : "";
        let cls = "upg-cand-pill";
        if (isCurrentTry) cls += " active";
        else if (isNextFirst || isNextSwitch) cls += " next-first";
        const arrow = i > 0 ? `<span class="hunt-step-arrow">→</span>` : "";
        return `
          ${arrow}
          <span class="${cls}">
            ${isCurrentTry ? `<span class="upg-pill-dot"></span>` : ""}
            <span>${esc(g)}</span>
            ${qTag}
          </span>
        `;
      }).join("");

      const histBodyHtml = isPreflight
        ? `
          <div class="upg-preflight-row">
            <span class="upg-preflight-left">
              <span class="upg-mini-spin"></span>
              <span class="upg-preflight-txt">${isZh() ? "正在准备后台环境，即将申请首张候选卡" : "Preparing background session, requesting"} <b>${esc(firstGpu || "GPU")}</b></span>
            </span>
            <span class="hunt-h-st trying">${isZh() ? "准备中" : "Preparing"}</span>
          </div>
        `
        : hist.map((h) => {
            const d = new Date((h.ts || 0) * 1000);
            const tStr = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}:${String(d.getSeconds()).padStart(2, "0")}`;
            const stLbl = h.state === "trying" ? (isZh() ? "申请中" : "Trying")
              : h.state === "allocated" ? (isZh() ? "已抢到" : "Allocated")
              : h.state === "session_limit" ? (isZh() ? "并发受限" : "Session limit")
              : h.state === "network" ? (isZh() ? "网络波动" : "Network")
              : h.state === "rate_limited" ? (isZh() ? "冷却限流" : "Rate limit")
              : h.state === "timeout" ? (isZh() ? "请求超时" : "Timeout")
              : (isZh() ? "无空闲" : "Full");
            return `
              <div class="hunt-h-row">
                <span class="hunt-h-left"><span>${esc(tStr)} · ${isZh() ? `第${Number(h.round) || 1}轮` : `R${Number(h.round) || 1}`}</span><span class="hunt-h-gpu">${esc(h.gpu)}</span></span>
                <span class="hunt-h-st ${esc(h.state)}">${esc(stLbl)}</span>
              </div>
            `;
          }).join("");

      const sawSessionLimit = allHist.some((h) => h.state === "session_limit");
      const limitNoteHtml = sawSessionLimit
        ? `<div class="upg-err-banner">${esc(isZh() ? "Colab 返回账号并发实例已达上限；已持有显卡时申请第 2 台受当前订阅档位与高配卡动态配额限制。" : "Colab rejected a 2nd concurrent GPU session for this account tier.")}</div>`
        : "";
      const holdMin = Number(upg.hold_minutes) || st.upgHoldMin || 10;
      const focusTitlePrefix = isPreflight
        ? (isZh() ? "首卡预设：" : "First target:")
        : isCooldown
          ? (isZh() ? "冷却后首卡预设：" : "Next after cooldown:")
          : (isZh() ? "当前申请预设：" : "Target preset:");

      pop.innerHTML = `
        <div class="upg-head">
          <span class="upg-head-title"><span class="hunt-pulse"></span><span>${esc(isZh() ? `后台静默抢卡中 · 当前 ${curGpu} 不受影响` : `Background hunt active (${curGpu} unaffected)`)}</span></span>
          <button type="button" class="easy-asset-close" id="upg-close-btn">✕</button>
        </div>
        <div class="upg-cand-chain">${chainHtml}</div>
        ${focusGpu ? `
          <div class="upg-focus-preset">
            <span class="upg-focus-lbl">${focusTitlePrefix}</span>
            <span class="upg-focus-title">${esc(focusLabel)}</span>
            ${focusQuant ? `<span class="kit-quant-badge">${esc(focusQuant)}</span>` : ""}
          </div>
        ` : ""}
        <div class="hunt-history-card">
          <div class="hunt-history-head">
            <b>${esc(isZh() ? `抢卡记录 · 第 ${activeRound} 轮` : `Hunt History · Round ${activeRound}`)}</b>
            <span>${esc(totalAttempts > 0 ? (isZh() ? `已尝试 ${totalAttempts} 次` : `${totalAttempts} attempts`) : (isZh() ? "即将发起第 1 次申请" : "Starting 1st request"))}</span>
          </div>
          <div class="hunt-history-list" style="max-height:132px">${histBodyHtml}</div>
        </div>
        ${limitNoteHtml}
        <div class="upg-foot-row" style="border-top:0;padding-top:2px">
          <span class="upg-hold-hint">${esc(isZh() ? `新卡就绪后保留 ${holdMin} 分钟待你确认切换` : `Holds new GPU for ${holdMin}m once ready`)}</span>
          <button type="button" class="upg-btn-danger" id="upg-cancel-btn" ${st.upgActionBusy ? "disabled" : ""}>
            ${esc(st.upgActionBusy ? (isZh() ? "停止中…" : "Stopping…") : (isZh() ? "停止抢卡" : "Stop Hunt"))}
          </button>
        </div>
      `;
    } else if (uState === "warming" || uState === "switching") {
      const tgt = upg.allocated_gpu || "GPU";
      const pct = Math.min(100, Math.max(0, Number(upg.progress?.pct ?? (uState === "switching" ? 100 : 15))));
      const tgtProf = findProfileById(upg.target_profile || activePid);
      const tgtProfHtml = tgtProf
        ? `<div class="upg-hold-hint" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap"><span>${isZh() ? "预装模型：" : "Target model:"}</span><b style="color:var(--fg)">${esc(tgtProf.title)}</b>${tgtProf.quant ? `<span class="kit-quant-badge">${esc(tgtProf.quant)}</span>` : ""}</div>`
        : "";
      pop.innerHTML = `
        <div class="upg-head">
          <span class="upg-head-title"><span class="hunt-pulse"></span><span>${esc(
            uState === "switching"
              ? (isZh() ? `正在关闭 ${curGpu} 并将隧道切至 ${tgt}…` : `Switching tunnel to ${tgt}…`)
              : (isZh() ? `已抢到 ${tgt} · 正在后台预装模型与启动引擎` : `Allocated ${tgt} · Pre-warming models`)
          )}</span></span>
          <span style="font:700 12.5px var(--mono);color:var(--y)">${pct}%</span>
        </div>
        ${tgtProfHtml}
        <div class="easy-progress-track"><div class="easy-progress-fill" style="width:${pct}%"></div></div>
        <div class="upg-hold-row" style="border-top:0;padding-top:2px">
          <span class="upg-hold-hint">${esc(isZh() ? `预热期间暂不接管隧道，当前 ${curGpu} 可继续正常生图` : `Tunnel stays on ${curGpu} until you switch.`)}</span>
          ${uState === "warming" ? `<button type="button" class="upg-btn-danger" id="upg-cancel-btn" ${st.upgActionBusy ? "disabled" : ""}>${isZh() ? "放弃新卡" : "Discard"}</button>` : ""}
        </div>
      `;
    } else if (uState === "ready") {
      const tgt = upg.allocated_gpu || "GPU";
      const meta = catalogMap.get(tgt);
      const vramTxt = meta?.vram ? ` (${meta.vram})` : "";
      const remSec = calcUpgradeRemainHoldSec(upg) ?? 0;
      const totalHold = Math.max(60, ((upg.hold_minutes || 10) + (upg.extends_used || 0) * 10) * 60);
      const pctLeft = Math.min(100, Math.max(0, Math.round((remSec / totalHold) * 100)));
      const hasBusyJob = st.jobs.some((j) => ["running", "archiving", "queued"].includes(j.status))
        || ((s.queue?.running || 0) + (s.queue?.queued || 0) > 0);
      const tgtProf = findProfileById(upg.target_profile || activePid);
      const tgtProfHtml = tgtProf
        ? `<div class="upg-hold-hint" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap"><span>${isZh() ? "就绪模型：" : "Ready model:"}</span><b style="color:var(--fg)">${esc(tgtProf.title)}</b>${tgtProf.quant ? `<span class="kit-quant-badge">${esc(tgtProf.quant)}</span>` : ""}</div>`
        : "";

      pop.innerHTML = `
        <div class="upg-head">
          <span class="upg-head-title"><span class="dot" style="width:8px;height:8px;border-radius:50%;background:var(--ok);display:inline-block"></span><span>${esc(tgt)}${esc(vramTxt)} ${isZh() ? "已预热就绪，随时可切！" : "Pre-warmed & ready!"}</span></span>
          <span id="upg-hold-clock" style="font:700 12px var(--mono);color:var(--y)">${isZh() ? `为你保留剩余 ${fmtWaitClock(remSec)}` : `Hold ${fmtWaitClock(remSec)}`}</span>
        </div>
        ${tgtProfHtml}
        <div class="easy-progress-track" style="height:6px"><div class="easy-progress-fill" id="upg-hold-bar" style="width:${pctLeft}%"></div></div>
        ${hasBusyJob
          ? `<div class="upg-busy-warn">${esc(isZh() ? `提示：当前 ${curGpu} 正在生成画面或仍有排队任务。如结果还没出来，可点「稍后再切 (+10 分钟)」继续保留新卡。` : `${curGpu} is currently running a job. Click "Switch Later (+10m)" if you want to wait for it to finish.`)}</div>`
          : `<div class="upg-hold-hint">${esc(isZh() ? `点「立即切换」将关停 ${curGpu} 并在 2~3 秒内切至 ${tgt}；若手头还没忙完可点「稍后再切」加时保留（倒计时归零未操作会自动释放新卡，绝不打断 ${curGpu}）。` : `Click Switch Now to close ${curGpu} and cut over to ${tgt} in ~3s.`)}</div>`}
        <div class="upg-actions">
          <div class="upg-actions-left">
            <button type="button" class="upg-btn-primary" id="upg-switch-now-btn" ${st.upgActionBusy ? "disabled" : ""}>
              ${esc(isZh() ? `切换至 ${tgt}` : `Switch to ${tgt}`)}
            </button>
            <button type="button" class="upg-btn-secondary" id="upg-extend-btn" ${st.upgActionBusy ? "disabled" : ""}>
              ${isZh() ? "延后 10 分钟" : "+10m"}
            </button>
          </div>
          <button type="button" class="upg-btn-danger" id="upg-cancel-btn" ${st.upgActionBusy ? "disabled" : ""}>
            ${isZh() ? "放弃新卡" : "Discard"}
          </button>
        </div>
      `;
    }

    bindUpgradePopoverEvents(pop);
    const newGrid = pop.querySelector(".upg-gpu-grid");
    if (newGrid && prevGridScroll > 0) newGrid.scrollTop = prevGridScroll;
    const newHist = pop.querySelector(".hunt-history-list");
    if (newHist && prevHistScroll > 0) newHist.scrollTop = prevHistScroll;
  }

  function bindUpgradePopoverEvents(pop) {
    const closeBtn = pop.querySelector("#upg-close-btn");
    if (closeBtn) {
      closeBtn.onclick = (e) => {
        e.stopPropagation();
        resetUpgradePopoverState();
        notifyHostMenuBackdrop();
      };
    }
    pop.querySelectorAll("[data-upg-chk]").forEach((chk) => {
      chk.onchange = () => {
        const idx = Number(chk.dataset.upgChk);
        if (st.upgQueue && st.upgQueue[idx]) {
          st.upgQueue[idx].enabled = chk.checked;
          syncHeaderAndViewport();
        }
      };
    });
    pop.querySelectorAll("[data-upg-up]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const i = Number(b.dataset.upgUp);
        if (st.upgQueue && i > 0) {
          [st.upgQueue[i - 1], st.upgQueue[i]] = [st.upgQueue[i], st.upgQueue[i - 1]];
          syncHeaderAndViewport();
        }
      };
    });
    pop.querySelectorAll("[data-upg-dn]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const i = Number(b.dataset.upgDn);
        if (st.upgQueue && i < st.upgQueue.length - 1) {
          [st.upgQueue[i + 1], st.upgQueue[i]] = [st.upgQueue[i], st.upgQueue[i + 1]];
          syncHeaderAndViewport();
        }
      };
    });
    pop.querySelectorAll("[data-upg-hold]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        st.upgHoldMin = Number(b.dataset.upgHold) || 10;
        syncHeaderAndViewport();
      };
    });

    pop.querySelectorAll("[data-upg-prof-gpu]").forEach((chip) => {
      chip.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        const g = chip.dataset.upgProfGpu;
        const activePid = currentStatus()?.profile || currentSelectedProfileId();
        const ovPid = st.upgGpuProfiles[g] || "";
        const hasOv = Boolean(ovPid && ovPid !== activePid && findProfileById(ovPid));
        openCascadeMenu({
          kind: "upg-gpu",
          gpu: g,
          anchorEl: chip,
          currentPid: hasOv ? ovPid : activePid,
          hasOverride: hasOv,
        });
      };
    });

    const startBtn = pop.querySelector("#upg-start-btn");
    if (startBtn) {
      startBtn.onclick = async () => {
        const accels = (st.upgQueue || []).filter((x) => x.enabled).map((x) => x.id);
        if (!accels.length || st.upgActionBusy) return;
        const activePid = currentStatus()?.profile || currentSelectedProfileId();
        st.upgActionBusy = true;
        syncHeaderAndViewport();
        try {
          const res = await gateApi("/_gate/upgrade/start", {
            method: "POST",
            body: JSON.stringify({
              accelerators: accels,
              hold_minutes: st.upgHoldMin,
              gpu_profiles: getGpuProfilesForUpgrade(activePid),
            }),
          });
          if (res?.upgrade) {
            applyUpgradePatch(res.upgrade);
          }
        } catch (err) {
          alert(err.message);
        } finally {
          st.upgActionBusy = false;
          syncHeaderAndViewport();
        }
      };
    }

    const cancelBtn = pop.querySelector("#upg-cancel-btn");
    if (cancelBtn) {
      cancelBtn.onclick = async () => {
        if (st.upgActionBusy) return;
        st.upgActionBusy = true;
        syncHeaderAndViewport();
        try {
          const res = await gateApi("/_gate/upgrade/cancel", { method: "POST" });
          if (res?.upgrade) {
            applyUpgradePatch(res.upgrade);
          }
          st.upgOpen = false;
        } catch (err) {
          alert(err.message);
        } finally {
          st.upgActionBusy = false;
          syncHeaderAndViewport();
        }
      };
    }

    const extBtn = pop.querySelector("#upg-extend-btn");
    if (extBtn) {
      extBtn.onclick = async () => {
        if (st.upgActionBusy) return;
        st.upgActionBusy = true;
        syncHeaderAndViewport();
        try {
          const res = await gateApi("/_gate/upgrade/extend", {
            method: "POST",
            body: JSON.stringify({ minutes: 10 }),
          });
          if (res?.upgrade) {
            applyUpgradePatch(res.upgrade);
          }
          if (typeof window.showToast === "function") {
            window.showToast(isZh() ? "已延长新卡保留时间 10 分钟" : "Extended hold time by 10 minutes");
          }
        } catch (err) {
          alert(err.message);
        } finally {
          st.upgActionBusy = false;
          syncHeaderAndViewport();
        }
      };
    }

    const swBtn = pop.querySelector("#upg-switch-now-btn");
    if (swBtn) {
      swBtn.onclick = async () => {
        if (st.upgActionBusy) return;
        st.upgActionBusy = true;
        syncHeaderAndViewport();
        const prevPid = currentStatus()?.profile || "";
        try {
          const res = await gateApi("/_gate/upgrade/switch", { method: "POST" });
          applyUpgradePatch(res?.upgrade, {
            ...(res?.accelerator ? { accelerator: res.accelerator } : {}),
            ...(res?.profile ? { profile: res.profile } : {}),
          });
          st.upgOpen = false;
          if (res.profile && res.profile !== prevPid) {
            st.activeWorkflowId = "";
            st.widgets = [];
          }
          const frame = $("comfy-frame");
          if (frame) {
            frame.src = `/?embed=1&upg=${Date.now()}`;
          }
          if (typeof window.showToast === "function") {
            window.showToast(isZh() ? `已切换至 ${res.accelerator || "新实例"}，旧实例已自动关机` : `Switched to ${res.accelerator || "new GPU"}`);
          }
        } catch (err) {
          alert(err.message);
        } finally {
          st.upgActionBusy = false;
          syncHeaderAndViewport();
        }
      };
    }
  }

  // ── Easy Mode: Bridge & Workflow Form ────────────────────────────────────
  function getBridge() {
    const frame = $("comfy-frame");
    try {
      const bridge = frame?.contentWindow?.__kitBridge;
      return bridge && bridge !== st.replacedBridge ? bridge : null;
    } catch (_) {
      return null;
    }
  }

  function isolatingCanvas() {
    return Boolean(st.h3?.isolating || st.hy15?.isolating || st.plainIsolating);
  }

  function emptyEditorReady(bridge) {
    // A scaffold with an explicitly empty catalog has no workflow to wait
    // for. Pro is the only place to open one. Keep Easy read-only.
    return !isolatingCanvas() && activeProfileObj()?.workflows?.length === 0 && bridge?.canLoadWorkflow?.();
  }

  // The server is ready before the browser has even started loading ComfyUI.
  // Unlock the first form only after reading this canvas and applying its draft.
  // Later workflow switches on that same canvas retain their editable drafts.
  function preparingStudio() {
    const bridge = getBridge();
    return !bridge || st.preparedBridge !== bridge || isolatingCanvas();
  }

  function workflowErrorTooltip() {
    return isZh()
      ? "工作流未能打开，请切换工作流或在高级视图检查。"
      : "The workflow could not open. Switch workflows or inspect in Pro view.";
  }

  function currentWorkflowError() {
    const s = currentStatus();
    if (s?.state !== "ready" || s.private_task_gate?.locked) return false;
    if (s.models?.on_demand?.includes(st.activeWorkflowId) || s.models?.fetching?.includes(st.activeWorkflowId)) {
      return false;
    }
    const h = st.h3 || st.hy15;
    if (h?.waiting) return false;
    return Boolean(st.frameError || (h ? h.loadError : st.plainError));
  }

  function isWorkflowLoading() {
    const s = currentStatus();
    if (s?.state !== "ready" || s.private_task_gate?.locked) return false;
    if (s.models?.on_demand?.includes(st.activeWorkflowId) || s.models?.fetching?.includes(st.activeWorkflowId)) {
      return false;
    }
    const bridge = getBridge();
    if (emptyEditorReady(bridge) || currentWorkflowError()) return false;
    const h = st.h3 || st.hy15;
    return Boolean(preparingStudio() || h?.loading || st.plainLoading);
  }

  function syncEasyRunButtonStatus() {
    if (st.submitting || st.mode !== "easy") return;
    const s = currentStatus();
    if (s?.state !== "ready" || s.private_task_gate?.locked) return;
    const onDemand = Array.isArray(s.models?.on_demand) ? s.models.on_demand : [];
    const fetching = Array.isArray(s.models?.fetching) ? s.models.fetching : [];
    if (onDemand.includes(st.activeWorkflowId) || fetching.includes(st.activeWorkflowId)) return;
    const runBtn = $("easy-run-btn");
    const mobRun = $("easy-mobile-run");
    if (currentWorkflowError()) {
      const errTxt = isZh() ? "工作流出错" : "Workflow error";
      const errTip = workflowErrorTooltip();
      if (runBtn) { runBtn.disabled = true; runBtn.textContent = errTxt; runBtn.title = errTip; }
      if (mobRun) { mobRun.disabled = true; mobRun.textContent = errTxt; mobRun.title = errTip; }
      return;
    }
    if (s.shutdown?.restricted) return;
    if (isWorkflowLoading() || emptyEditorReady(getBridge())) {
      const runTxt = isZh() ? "运行" : "Run";
      if (runBtn) { runBtn.disabled = true; runBtn.textContent = runTxt; if (!st.h3) runBtn.title = ""; }
      if (mobRun) { mobRun.disabled = true; mobRun.textContent = runTxt; if (!st.h3) mobRun.title = ""; }
      return;
    }
    if (!st.h3 && !st.hy15) {
      const runTxt = isZh() ? "运行" : "Run";
      if (runBtn) { runBtn.disabled = false; runBtn.textContent = runTxt; runBtn.title = ""; }
      if (mobRun) { mobRun.disabled = false; mobRun.textContent = runTxt; mobRun.title = ""; }
    }
  }

  function renderStudioLoading() {
    const panel = $("studio-loading");
    if (!panel) return;
    const s = currentStatus();
    const h = st.h3 || st.hy15;
    const sReady = Boolean(s?.state === "ready" && !s.private_task_gate?.locked);
    const bridge = getBridge();
    const empty = sReady && emptyEditorReady(bridge);
    const download = Boolean(s?.models?.on_demand?.includes(st.activeWorkflowId) || s?.models?.fetching?.includes(st.activeWorkflowId));
    const activelyLoading = isWorkflowLoading();
    // Keep #easy-wf-tabs reachable at all times (only lock the whole column when a profile has zero workflows).
    for (const id of ["easy-controls-col", "easy-mobile-bar"]) {
      const el = $(id);
      if (el) el.inert = Boolean(empty);
    }
    const editorReady = Boolean(bridge?.canLoadWorkflow?.() ?? bridge?.isReady());
    const lockForm = Boolean(activelyLoading || (sReady && !editorReady && download));
    for (const id of ["easy-form-scroll", "easy-mobile-enh-wrap", "easy-mobile-prompt"]) {
      const el = $(id);
      if (el) el.inert = lockForm;
    }
    syncEasyRunButtonStatus();
    const pro = st.mode === "pro";
    const stageHost = $("easy-stage-col");
    if (stageHost && panel.parentElement !== stageHost) stageHost.prepend(panel);
    panel.classList.remove("pro");
    panel.hidden = pro || (!activelyLoading && !empty);
    if (panel.hidden) return;
    if (activelyLoading && !download && st.mobileDrawerOpen) {
      st.mobileDrawerOpen = false;
      $("easy-studio")?.classList.remove("drawer-open");
    }
    const editor = bridge?.hasEditor?.() || bridge?.isReady();
    const wf = activeProfileObj()?.workflows?.find(w => w.id === st.activeWorkflowId);
    const opening = h?.loading || st.plainLoading || bridge?.getActiveWorkflowId?.() === wf?.id;
    const label = opening && wf ? wfShortTitle(wf) : "";
    const zh = isZh();
    panel.classList.toggle("failed", Boolean(empty));
    panel.classList.toggle("compact", st.jobs.some(j => ["running","queued","archiving"].includes(j.status)));
    $("studio-loading-title").textContent = empty ? (zh ? "此预设没有内置工作流" : "No preset workflow")
      : !editor ? (zh ? "正在加载 ComfyUI" : "Loading ComfyUI")
      : (zh ? `正在打开${label}工作流` : `Opening ${label || "workflow"}`);
    $("studio-loading-detail").textContent = empty ? (zh ? "请在高级视图中打开工作流。" : "Open a workflow in Pro.")
      : (zh ? "加载完成后即可编辑参数。" : "You can edit settings once loading finishes.");
    const retry = $("studio-retry");
    if (retry) retry.hidden = true;
  }

  function studioPrepared(bridge) {
    if (bridge !== getBridge() || !bridge?.isReady()) return;
    const first = st.preparedBridge !== bridge;
    st.preparedBridge = bridge;
    st.frameError = false;
    st.replacedBridge = null;
    st.plainError = false;
    // Clear inert on the real frame even when the form finished in Easy mode.
    if (first) syncHeaderAndViewport();
    else renderStudioLoading();
    if (first && st.mode === "pro") bridge.setProGraphMode?.();
  }

  function checkStudioLoading() {
    const s = currentStatus();
    if (s?.state !== "ready" || s.private_task_gate?.locked || !preparingStudio()) return;
    const bridge = getBridge();
    const h = st.h3 || st.hy15;
    if (bridge) st.frameError = Boolean(bridge.editorFailed?.());
    if (emptyEditorReady(bridge)) {
      const frame = $("comfy-frame");
      if (frame) frame.inert = false;
      renderStudioLoading();
      return;
    }
    if (h?.loading && h.loadingBridge !== bridge) {
      h.loading = "";
      h.loadingBridge = null;
    }
    // A bridge notification can precede widget registration or the host listener.
    // Inspect live readiness on the existing UI clock, without network polling.
    if ((bridge?.canLoadWorkflow?.() ?? bridge?.isReady()) && !h?.loading && !h?.loadError &&
        !st.plainError && !st.plainLoading && !s.models?.on_demand?.includes(st.activeWorkflowId) &&
        !s.models?.fetching?.includes(st.activeWorkflowId)) {
      syncEasyFormFromBridge();
    }
    renderStudioLoading();
  }

  function retryStudioLoading() {
    const h = st.h3 || st.hy15;
    const bridge = getBridge();
    st.frameError = false;
    st.plainError = false;
    if (h) {
      h.loadError = false;
      h.reload = true;
    }
    if (bridge?.canLoadWorkflow?.() && !h?.loading && !st.plainLoading) {
      syncEasyFormFromBridge();
    } else {
      // Only replace the embedded editor. The gate and current project stay open.
      const frame = $("comfy-frame");
      st.replacedBridge = bridge;
      st.plainLoading = null;
      if (frame) frame.src = frame.src;
    }
    renderStudioLoading();
  }

  function activeProfileObj() {
    const s = currentStatus();
    const pid = s?.profile || currentSelectedProfileId();
    const prof = currentProfiles().find((p) => p.id === pid) || currentProfiles()[0] || null;
    const gpu = String(s?.accelerator || s?.gpu || "").toUpperCase();
    const workflows = prof?.workflows_by_gpu?.[gpu];
    const quant = prof?.quant_by_gpu?.[gpu];
    if (prof && ((Array.isArray(workflows) && workflows.length) || quant)) {
      return {
        ...prof,
        ...(Array.isArray(workflows) && workflows.length ? { workflows } : {}),
        ...(quant ? { quant } : {}),
      };
    }
    return prof;
  }

  function isVideoDecoderWidget(w) {
    if (!w) return false;
    const req = String(w.requestedName || w.widgetName || "");
    const act = String(w.widgetName || "");
    if (req !== "vae_name" && act !== "vae_name") return false;
    return !/音频|audio/i.test(String(w.label || ""));
  }

  function detectPrecisionTag(fname) {
    const s = String(fname || "").toLowerCase();
    if (s.includes("int8")) return "INT8";
    if (s.includes("nvfp4") || s.includes("int4") || s.includes("w4a8")) return "INT4";
    if (s.includes("fp8")) return "FP8";
    if (s.includes("bf16")) return "BF16";
    if (s.includes("fp16")) return "FP16";
    if (s.includes("fp32")) return "FP32";
    return "";
  }

  function buildVideoDecoderOptionItems(rawValues, curValue) {
    const rawList = (Array.isArray(rawValues) ? rawValues : [])
      .map((x) => String(x || "").trim())
      .filter(Boolean);
    const curStr = String(curValue || "").trim();
    const curInRaw = rawList.includes(curStr);
    const seen = new Set();
    const filtered = [];
    for (const fname of rawList) {
      if (seen.has(fname)) continue;
      const isNonVideoVae = /(?:^|[\\/])(minimax_h3_audio_vae|audio[_-]?vae|relayvsr[_-]?flash[_-]?vae)/i.test(fname);
      if (isNonVideoVae && fname !== curStr) continue;
      seen.add(fname);
      filtered.push(fname);
    }
    if (curStr && !seen.has(curStr) && (rawList.length === 0 || curInRaw)) {
      filtered.unshift(curStr);
    }
    const rankOf = (f) => {
      const lo = f.toLowerCase();
      if (lo.includes("minimax_h3_sol_vae")) return 0;
      if (lo.includes("minimax_h3_video_vae")) return 1;
      return 2;
    };
    filtered.sort((a, b) => rankOf(a) - rankOf(b));

    const solCount = filtered.filter((f) => /minimax_h3_sol_vae/i.test(f)).length;
    const stockCount = filtered.filter((f) => /minimax_h3_video_vae/i.test(f)).length;
    const multiPrec = solCount > 1 || stockCount > 1;

    return filtered.map((fname) => {
      const base = fname.split(/[\\/]/).pop() || fname;
      const stem = base.replace(/\.(safetensors|pt|ckpt|bin)$/i, "");
      const prec = detectPrecisionTag(base);
      const isSol = /minimax_h3_sol_vae/i.test(base);
      const isStock = /minimax_h3_video_vae/i.test(base);
      if (isSol) {
        const suffix = prec ? ` (${prec})` : "";
        return {
          value: fname,
          shortLabel: isZh()
            ? (multiPrec ? `高速解码 Sol-VAE${suffix}` : "高速解码 (Sol-VAE)")
            : (multiPrec ? `Fast Sol-VAE${suffix}` : "Fast (Sol-VAE)"),
          fullLabel: isZh()
            ? `高速解码 Sol-VAE${suffix} — ViT 分块加速`
            : `Fast Sol-VAE${suffix} — ViT Tiled Decoder`,
          badge: prec ? `Sol-VAE · ${prec}` : "Sol-VAE",
        };
      }
      if (isStock) {
        const suffix = prec ? ` (${prec})` : "";
        return {
          value: fname,
          shortLabel: isZh()
            ? (multiPrec ? `原版精细解码${suffix}` : "原版精细解码")
            : (multiPrec ? `Standard VAE${suffix}` : "Standard VAE"),
          fullLabel: isZh()
            ? `原版精细解码${suffix} — 标准因果 3D 卷积`
            : `Standard Video VAE${suffix} — Causal 3D Conv`,
          badge: prec ? `${isZh() ? "标准 VAE" : "Std VAE"} · ${prec}` : (isZh() ? "标准 VAE" : "Std VAE"),
        };
      }
      return {
        value: fname,
        shortLabel: stem,
        fullLabel: base,
        badge: prec ? `${isZh() ? "自定义" : "Custom"} · ${prec}` : (isZh() ? "自定义 VAE" : "Custom VAE"),
      };
    });
  }

  function matchInstalledVideoDecoderValue(desiredVal, availableVals) {
    const want = String(desiredVal || "").trim();
    if (!want || !Array.isArray(availableVals) || availableVals.length === 0) return want;
    if (availableVals.includes(want)) return want;
    if (/minimax_h3_sol_vae/i.test(want)) {
      const altSol = availableVals.find((v) => /minimax_h3_sol_vae/i.test(v));
      if (altSol) return altSol;
    }
    if (/minimax_h3_video_vae/i.test(want)) {
      const altStock = availableVals.find((v) => /minimax_h3_video_vae/i.test(v));
      if (altStock) return altStock;
    }
    return availableVals[0];
  }

  function isVideoWorkflowContext(prof, wf, widgetsList) {
    const pSig = `${prof?.id || ""} ${prof?.family || ""} ${prof?.title || ""}`;
    const wSig = `${wf?.id || ""} ${wf?.title || ""}`;
    if (/video|t2v|i2v|r2v|ref2v|fl2v|ltxv|wan2|hunyuanvideo|视频/i.test(`${pSig} ${wSig}`)) {
      return true;
    }
    if (Array.isArray(wf?.app_inputs)) {
      for (const spec of wf.app_inputs) {
        const wname = String(spec?.[1] || "");
        const wlbl = String(spec?.[2] || "");
        if (
          ["vae_name", "length", "fps", "frame_rate", "audio"].includes(wname) ||
          /视频时长|duration\s*seconds|reference\s*video|control\s*video|待续写视频|动作参考视频|驱动音频|配乐音频/i.test(wlbl)
        ) {
          return true;
        }
      }
    }
    if (Array.isArray(widgetsList)) {
      if (widgetsList.some((w) => w && (w.kind === "video" || w.kind === "audio" || isVideoDecoderWidget(w)))) {
        return true;
      }
    }
    return false;
  }

  function isVaultProject(projectId) {
    const pid = String(projectId || currentActiveProjectId() || "default");
    const list = window.kitProjects && typeof window.kitProjects.getProjects === "function"
      ? (window.kitProjects.getProjects() || [])
      : [];
    const found = list.find((p) => p && String(p.id) === pid);
    return Boolean(found && found.mode === "vault");
  }

  function fallbackInputsFromProfile(wf) {
    const raw = Array.isArray(wf?.app_inputs) ? wf.app_inputs : [];
    const prof = activeProfileObj();
    const curSt = currentStatus();
    const statusGpu = String(curSt?.accelerator || curSt?.gpu || "").toUpperCase();
    const effGpu = statusGpu || String(prof?.accelerator || "").toUpperCase();
    const isVideoWf = isVideoWorkflowContext(prof, wf, null);
    const isH3Video = /minimax[-_ ]?h3[-_ ]?video/i.test(`${prof?.id || ""} ${prof?.family || ""}`);
    const isFixedInt8Prof = /w4a8/i.test(String(prof?.id || "")) || String(prof?.quant || "").toUpperCase() === "W4A8";
    const isFixedFp16Prof = /bf16/i.test(String(prof?.id || "")) || String(prof?.quant || "").toUpperCase() === "BF16";
    const preferInt8Vae = isFixedInt8Prof || (!isFixedFp16Prof && effGpu === "L4");
    return raw.map((spec) => {
      const [nodeId, widgetName, customLbl] = spec;
      const rawLbl = String(customLbl || "");
      const isMp = widgetName === "megapixels" || String(widgetName || "").endsWith(".megapixels");
      const isLongCat = /longcat/i.test(`${prof?.id || ""} ${wf?.id || ""}`);
      let kind = "text";
      let defaultVal = "";
      let options = {};
      if (widgetName === "image") {
        kind = "image";
        defaultVal = (isLongCat || wf.hy15 || wf.h3_enhancer) ? "" : "example.png";
      } else if (widgetName === "audio") {
        kind = "audio";
        defaultVal = isLongCat ? "" : "reference_audio.mp3";
      } else if (widgetName === "file") {
        kind = "video";
        defaultVal = wf.h3_enhancer ? "" : "reference_video.mp4";
      } else if (wf.h3_enhancer && ["enhance", "original_size"].includes(widgetName)) {
        kind = "boolean";
        defaultVal = false;
      } else if (wf.h3_enhancer && widgetName === "seconds") {
        kind = "number";
        defaultVal = 5;
      } else if (widgetName === "vae_name") {
        kind = "combo";
        if (isH3Video) {
          const vals = preferInt8Vae
            ? ["minimax_h3_sol_vae_int8_convrot.safetensors", "minimax_h3_video_vae_int8_convrot.safetensors"]
            : ["minimax_h3_sol_vae_fp16.safetensors", "minimax_h3_video_vae_fp16.safetensors"];
          defaultVal = vals[0];
          options = { values: vals };
        } else {
          options = { values: [] };
        }
      } else if (widgetName === "stage_1") {
        kind = "combo";
        defaultVal = "ai2v";
        options = { values: ["ai2v", "at2v"] };
      } else if (widgetName === "resolution" && isLongCat) {
        kind = "combo";
        defaultVal = effGpu === "L4" ? "480p" : "720p";
        options = { values: ["480p", "720p"] };
      } else if (widgetName === "run_mode") {
        kind = "combo";
        defaultVal = "clip_by_clip";
        options = { values: ["clip_by_clip", "full"] };
      } else if ((widgetName === "start_time" || widgetName === "end_time") && !/秒|\bsec|[(\uff08]\s*s\s*[)\uff09]/i.test(rawLbl)) {
        kind = "text";
        defaultVal = widgetName === "start_time" ? "0:00" : "0:30";
      } else if (widgetName === "choice" || widgetName === "choice_1" || widgetName === "choice_2") {
        kind = "combo";
        if (/舞蹈风格|dance\s*style/i.test(rawLbl)) {
          options = { values: ["Chinese Classic Dance 古典舞", "K-Pop 韩舞", "Street Dance 街舞", "Latin Dance 拉丁舞", "Tap Dance 踢踏舞"] };
          defaultVal = "Latin Dance 拉丁舞";
        } else if (/动作幅度|amplitude/i.test(rawLbl)) {
          options = { values: ["low 低", "medium 中等", "high 高", "max 最大"] };
          defaultVal = "low 低";
        } else if (widgetName === "choice_2" || /时长|duration/i.test(rawLbl)) {
          options = { values: ["5", "10", "15", "20", "25", "30"] };
          defaultVal = "5";
        } else {
          options = { values: ["Fast · fix + lodestones DMD 0.35 · 10 steps", "Balanced · banding fix · 14 steps", "Quality · banding fix · 25 steps", "Quality+ · stronger fix · 25 steps"] };
          defaultVal = options.values[0];
        }
      } else if (
        // Tradeoff: fallback boolean regex targets promoted profile labels before the iframe canvas loads;
        // once `bridge.readPromotedInputs` is live, authoritative LiteGraph widget types take over.
        widgetName === "switch" ||
        widgetName === "switch_1" ||
        (/润色|扩写|增强|enhancer|refine|自定义|4步|4-step|8步|8-step|加速\s*lora|生成模式|精修|self-correction|题材|分类|classifier|启用.*风格|启用.*lora|enable.*lora|裁切|裁剪|trim|分块|split_latent/i.test(rawLbl) &&
          !["choice", "stage_1", "width", "height", "resize_type.width", "resize_type.height_1", "denoise", "steps", "length", "batch_size", "strength", "strength_model", "strength_model_1", "resolution", "fps", "frame_rate", "duration", "start_index", "start_time", "block_num", "context_length"].includes(widgetName) &&
          !/^strength_model/i.test(String(widgetName || "")) &&
          !(/^value(_\d+)?$/i.test(String(widgetName || "")) && /秒|时长|duration|步数|steps|帧|frames|宽|高|width|height|强度|strength/i.test(rawLbl)))
      ) {
        kind = "boolean";
        const isEnh = !/自定义|尺寸|size|\bslg\b|生成模式|4步|4-step|8步|8-step|精修|self-correction|题材|分类|classifier|裁切|裁剪|trim|分块|split_latent|lora/i.test(rawLbl) && (/润色|扩写|增强|enhancer|refine|\bpe\b/i.test(rawLbl) || (widgetName === "switch" && (!rawLbl || rawLbl.toLowerCase() === "switch")));
        if (isEnh && st.enhancerPref !== null) {
          defaultVal = st.enhancerPref;
        } else if (/自定义|custom|启用.*风格|启用.*lora|enable.*lora|裁切|裁剪|trim|分块|split_latent/i.test(rawLbl)) {
          defaultVal = false;
        } else if (/精修|self-correction/i.test(rawLbl)) {
          defaultVal = /edit|i2i/i.test(String(wf?.id || ""));
        } else {
          defaultVal = widgetName !== "switch" || isEnh;
        }
      } else if (widgetName === "aspect_ratio") {
        kind = "combo";
        defaultVal = "1:1 (Square)";
        options = { values: ["1:1 (Square)", "16:9 (Widescreen)", "9:16 (Vertical)", "4:3 (Standard)", "3:4 (Portrait)", "3:2 (Photo)", "2:3 (Classic Portrait)"] };
        if ((isH3Video || (wf.id === "h3-edit" && Number(nodeId) === 115)) && wf.h3_enhancer) {
          options = { values: window.kitH3.RATIOS };
          defaultVal = ["h3-controlnet", "h3-t2v"].includes(wf.id) ? "16:9 (Widescreen)" : "original";
        }
      } else if (isMp) {
        kind = "number";
        if (isVideoWf) {
          defaultVal = effGpu === "L4" ? 0.4 : ((effGpu === "G4" || effGpu === "H100") ? 0.9 : 0.8);
          options = { min: 0.2, max: 4, step: 0.05 };
        } else if (wf.id === "h3-edit" && Number(nodeId) === 115 && wf.h3_enhancer) {
          defaultVal = 4;
          options = { min: 0.1, max: 16, step: 0.01 };
        } else {
          defaultVal = 4;
          options = { min: 0.25, max: 16, step: 0.1 };
        }
      } else if (widgetName === "seed" || widgetName === "noise_seed" || /种子|画面编号|\bseed\b/i.test(rawLbl)) {
        kind = "seed";
        defaultVal = 573390858548243;
      } else if (
        ["width", "height", "resize_type.width", "resize_type.height_1", "denoise", "steps", "length", "batch_size", "strength", "strength_model", "strength_model_1", "resolution", "fps", "frame_rate", "duration", "start_index", "start_time", "block_num", "context_length", "value_1", "value_2", "value_3", "value_4", "value_5"].includes(widgetName) ||
        /^strength_model/i.test(String(widgetName || "")) ||
        (/^value(_\d+)?$/i.test(String(widgetName || "")) && /秒|时长|duration|步数|steps|帧|frames|宽|高|width|height|强度|strength/i.test(rawLbl))
      ) {
        kind = "number";
        const isW = widgetName === "width" || widgetName === "resize_type.width" || /宽|width/i.test(rawLbl);
        const isH = widgetName === "height" || widgetName === "resize_type.height_1" || /高|height/i.test(rawLbl);
        const isDur = (/秒|时长|duration/i.test(rawLbl) && widgetName !== "start_time" && widgetName !== "start_index") || (widgetName === "value_1" && isVideoWf && !isH);
        const isFps = widgetName === "fps" || widgetName === "frame_rate" || /流畅度|帧率|\bfps\b/i.test(rawLbl);
        if (isW) defaultVal = wf.hy15?.width ?? (isVideoWf ? 832 : 1024);
        else if (isH) defaultVal = wf.hy15?.height ?? (isVideoWf ? 480 : 1024);
        else if (widgetName === "length") defaultVal = wf.hy15?.frames ?? 81;
        else if (isFps) defaultVal = 24;
        else if (widgetName === "denoise") defaultVal = 0.75;
        else if (widgetName === "strength") defaultVal = 0.85;
        else if (/^strength_model/i.test(String(widgetName || ""))) {
          defaultVal = /参考|reference/i.test(rawLbl) ? 1 : 0.8;
          options = { min: 0, max: 2, step: 0.05 };
        } else if (widgetName === "start_index" || widgetName === "start_time") defaultVal = 0;
        else if (widgetName === "block_num") defaultVal = effGpu === "L4" ? 4 : 0;
        else if (widgetName === "context_length") defaultVal = 22;
        else if (isDur) defaultVal = 5;
        else defaultVal = 1;
      } else if (["prompt", "negative_prompt", "text", "replace", "value"].includes(widgetName)) {
        kind = "multiline";
      }
      const label = String(customLbl || widgetName)
        .replace(/^正向提示词\s*(\([^)]*\))?$/i, "提示词")
        .replace(/^(负面|负向|反向)提示词\s*(\([^)]*\))?$/i, "不想出现的内容");
      return {
        nodeId,
        widgetName,
        requestedName: widgetName,
        label,
        kind,
        value: defaultVal,
        options,
      };
    });
  }

  function wfShortTitle(wf) {
    if (!wf) return "";
    if (wf.id === "h3-extend" && wf.h3_enhancer) return isZh() ? "末帧续拍（图片）" : "Continue from image";
    const explicit = String(wf.short_title || "").trim();
    if (explicit) return explicit;
    return String(wf.title || wf.id || "").split("（")[0].split("(")[0].trim() || String(wf.id || "");
  }

  function formatBytesGb(bytes) {
    const gb = Number(bytes || 0) / (1024 ** 3);
    return gb >= 10 ? gb.toFixed(1) : gb.toFixed(2);
  }

  function formatRateStr(bytesPerSec) {
    const bps = Number(bytesPerSec || 0);
    if (bps <= 0) return "";
    if (bps >= 1024 ** 3) return `${(bps / (1024 ** 3)).toFixed(2)} GB/s`;
    if (bps >= 1024 ** 2) return `${Math.round(bps / (1024 ** 2))} MB/s`;
    return `${Math.round(bps / 1024)} KB/s`;
  }

  function formatEtaStr(sec) {
    const s = Math.round(Number(sec || 0));
    if (s <= 0) return "";
    if (s < 60) return isZh() ? `预计剩余 ${s}s` : `ETA ${s}s`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    return isZh() ? `预计剩余 ${m}m${r > 0 ? `${r}s` : ""}` : `ETA ${m}m${r}s`;
  }

  function computeFetchProgress(s, wf) {
    const dl = s?.progress?.download || null;
    const totalBytes = Number(dl?.bytes_total ?? dl?.total ?? 0);
    const doneBytes = Number(dl?.bytes_done ?? dl?.done ?? 0);
    const fallbackTotalGb = Number(wf?.size_gb || 0);
    const pct = totalBytes > 0
      ? Math.max(0, Math.min(100, Math.round((doneBytes / totalBytes) * 100)))
      : 0;
    const doneGb = totalBytes > 0 ? formatBytesGb(doneBytes) : "0.00";
    const totalGb = totalBytes > 0 ? formatBytesGb(totalBytes) : (fallbackTotalGb > 0 ? fallbackTotalGb.toFixed(1) : "—");
    const filesDone = Number(dl?.files_done || 0);
    const filesTotal = Number(dl?.files_total || 0);
    const rateTxt = formatRateStr(dl?.bytes_per_s ?? dl?.rate);
    const etaTxt = formatEtaStr(dl?.eta_s ?? dl?.eta);
    return { pct, doneGb, totalGb, filesDone, filesTotal, rateTxt, etaTxt };
  }

  async function triggerOnDemandFetch(wfId) {
    if (!wfId) return false;
    const s = currentStatus();
    if (!s || s.state !== "ready") return false;
    if (s.shutdown?.restricted) {
      window.showToast?.(isZh() ? "已到用量或时段限制，暂时不能下载新模型。" : "New downloads are paused by the usage or schedule limit.");
      return false;
    }
    const h = st.hy15 || st.h3;
    if (h?.fetchRequest) return false;
    const fetching = Array.isArray(s.models?.fetching) ? s.models.fetching : [];
    if (fetching.includes(wfId)) return true;
    if (fetching.length > 0) {
      if (typeof window.showToast === "function") {
        window.showToast(isZh() ? "已有其他补充模型正在下载中，请稍候完成后再试" : "Another model download is already in progress");
      }
      return false;
    }
    if (h) {
      h.fetchRequest = wfId;
      h.fetchFailed = "";
      renderOnDemandFetchUi();
    }
    try {
      await gateApi("/_gate/fetch", { method: "POST", body: JSON.stringify({ workflows: [wfId] }) });
      if (h && (h !== (st.hy15 || st.h3) || !currentStatus()?.models?.on_demand?.includes(wfId))) return true;
      st.graphBannerDismissed = false;
      st._dismissedFetchError = "";
      st._pendingLoadWfAfterFetch = wfId === window.kitH3?.fetchId ? "" : wfId;
      st._activeFetchingWf = wfId;
      const models = h ? currentStatus().models : s.models;
      if (models) {
        models.fetching = Array.from(new Set([...(models.fetching || []), wfId]));
        models.fetch_error = "";
        if (h) st._prevFetchingCount = models.fetching.length;
      }
      renderWorkflowTabs();
      renderOnDemandFetchUi();
      return true;
    } catch (e) {
      if (h && h !== (st.hy15 || st.h3)) return false;
      const msg = String(e?.message || "");
      if (h && e?.code !== "fetch_in_progress" && !/fetch_in_progress|409/i.test(msg)) h.fetchFailed = wfId;
      if (wfId === window.kitH3?.fetchId && h?.fetchFailed) return false;
      if (typeof window.showToast === "function") {
        if (/fetch_in_progress|409/i.test(msg)) {
          window.showToast(isZh() ? "已有其他补充模型正在下载中，请稍候完成后再试" : "Another model download is already in progress");
        } else {
          window.showToast(isZh() ? `发起补下载失败：${msg}` : `Failed to start download: ${msg}`);
        }
      }
      return false;
    } finally {
      if (h) {
        h.fetchRequest = "";
        if (h === (st.hy15 || st.h3)) renderOnDemandFetchUi();
      }
    }
  }

  function renderHy15Download(wf, card, prog, pending, downloading, failed) {
    const h = st.hy15;
    const zh = isZh();
    const ready = hy15CanWrite(getBridge(), wf.id);
    const starting = h.fetchRequest === wf.id;
    const wfErr = Boolean(st.frameError || h.loadError) && !pending && !downloading && !starting;
    const state = downloading || starting ? (zh ? "下载中，尚未运行" : "Downloading")
      : failed ? (zh ? "下载失败，尚未运行" : "Download failed")
      : pending ? (zh ? "需下载模型，尚未运行" : "Download required")
      : wfErr ? (zh ? "工作流出错，尚未运行" : "Workflow error")
      : !ready ? (zh ? "准备中，尚未运行" : "Preparing") : "";
    h.planState = state ? (zh ? `计划参数 · ${state}` : `Planned settings · ${state}`) : "";
    const stateEl = $("hy15-plan-state");
    if (stateEl) stateEl.textContent = h.planState;
    card.hidden = st.mode !== "easy" || ready || (!pending && !downloading);
    if (card.hidden) {
      card.innerHTML = "";
    } else if (downloading || starting) {
      const pct = downloading ? prog.pct : 0;
      card.className = "easy-fetch-card downloading";
      card.innerHTML = `<div class="easy-fetch-title">${zh ? `正在下载模型 ${pct}%，完成后请点「运行」。` : `Downloading ${pct}%. Click Run when ready.`}</div>
        <div class="kit-fetch-prog-track"><div class="kit-fetch-prog-fill" style="width:${pct}%"></div></div>
        <div class="easy-fetch-meta">${downloading ? esc([`${prog.doneGb} / ${prog.totalGb} GB`, prog.rateTxt, prog.etaTxt].filter(Boolean).join(" · ")) : ""}</div>`;
    } else {
      const retry = failed;
      const msg = failed ? (zh ? "下载未完成，视频尚未生成。请重试。" : "Download failed. No video generated. Please retry.")
        : (zh ? "当前模式需要下载模型。下载完成后，点击「运行」生成视频。" : "Download the model first. Click Run when ready to generate a video.");
      card.className = "easy-fetch-card" + (retry ? " error" : "");
      card.innerHTML = `<div class="easy-fetch-head"><span class="easy-fetch-title">${msg}</span>
        <button type="button" class="kit-fetch-btn" id="easy-fetch-${retry ? "retry" : "start"}-btn">${retry ? (zh ? "重试" : "Retry") : (zh ? "立即下载" : "Download")}</button></div>`;
      card.querySelector("button").onclick = () => triggerOnDemandFetch(wf.id);
    }
    if (st.submitting || st.mode !== "easy") return;
    const staging = h.spec?.task === "i2v" && h.imageRequest;
    const run = $("easy-run-btn");
    const hyTip = wfErr ? workflowErrorTooltip() : "";
    if (run) {
      run.disabled = Boolean(!ready || staging || wfErr);
      run.textContent = wfErr ? (zh ? "工作流出错" : "Workflow error") : (zh ? "运行" : "Run");
      run.title = hyTip;
    }
    // The collapsed mobile bar is never shown alongside the download card.
    const mobile = $("easy-mobile-run");
    if (mobile) {
      mobile.disabled = Boolean(starting || downloading || wfErr || (!pending && (!ready || staging)));
      mobile.textContent = starting || downloading ? `${downloading ? prog.pct : 0}%`
        : failed ? (zh ? "重试" : "Retry")
        : pending ? (zh ? "下载" : "Download")
        : wfErr ? (zh ? "工作流出错" : "Workflow error")
        : (zh ? "运行" : "Run");
      mobile.title = hyTip;
    }
  }

  function renderOnDemandFetchUi() {
    const s = currentStatus();
    const prof = activeProfileObj();
    const easyCard = $("easy-fetch-card");
    const proBanner = $("pro-fetch-banner");
    const runBtn = $("easy-run-btn");
    const mobRun = $("easy-mobile-run");
    const isReady = Boolean(s && s.state === "ready" && !s.private_task_gate?.locked && prof);

    if (!isReady) {
      if (easyCard) { easyCard.hidden = true; easyCard.innerHTML = ""; }
      if (proBanner) { proBanner.hidden = true; proBanner.innerHTML = ""; }
      return;
    }

    const onDemand = Array.isArray(s.models?.on_demand) ? s.models.on_demand : [];
    const fetching = Array.isArray(s.models?.fetching) ? s.models.fetching : [];
    const fetchErr = String(s.models?.fetch_error || "").trim();
    const wfs = Array.isArray(prof.workflows) ? prof.workflows : [];
    const curWf = wfs.find((w) => w.id === st.activeWorkflowId) || wfs[0] || null;
    const fetchingWfId = fetching[0] || "";
    const model = curWf?.h3_enhancer || (st.mode === "pro" && wfs.find((w) => w.h3_enhancer)?.h3_enhancer);
    const polish = model && {
      id: window.kitH3.fetchId, title: isZh() ? "润色模型" : "Prompt model", size_gb: model.size_gb,
    };
    const fetchingWf = fetchingWfId === window.kitH3?.fetchId
      ? polish
      : wfs.find((w) => w.id === fetchingWfId) || curWf;
    // An H3 workflow size counts shared weights already on the VM. Only
    // the downloader's measured total describes the outstanding transfer.
    const prog = computeFetchProgress(s, fetchingWf?.h3_enhancer ? null : fetchingWf);
    if (s.shutdown?.restricted) {
      // Keep showing progress for a download that started before the limit, while preserving
      // the explicit "工作流出错" label if the current workflow also failed to open.
      if (!st.submitting && st.mode === "easy") {
        const isErr = currentWorkflowError();
        const btnTxt = isErr ? (isZh() ? "工作流出错" : "Workflow error") : (isZh() ? "运行" : "Run");
        const btnTip = isErr ? workflowErrorTooltip() : "";
        for (const button of [runBtn, mobRun]) {
          if (button) {
            button.disabled = true;
            button.textContent = btnTxt;
            if (!st.h3) button.title = btnTip;
          }
        }
      }
      if (easyCard) easyCard.hidden = !fetching.length || st.mode !== "easy";
      if (proBanner) proBanner.hidden = !fetching.length || st.mode !== "pro";
      const active = st.mode === "easy" ? easyCard : proBanner;
      if (active && fetching.length) active.textContent = isZh()
        ? `正在下载模型 ${prog.pct}%，完成后自动关机` : `Downloading model (${prog.pct}%). Shutdown will follow.`;
      st.h3?.update();
      return;
    }

    // 1. Easy Studio Fetch Card & Run Button sync
    if (easyCard && curWf && st.hy15) {
      const failed = st.hy15.fetchFailed === curWf.id || (fetchErr && st._lastFailedFetchWf === curWf.id);
      renderHy15Download(curWf, easyCard, prog, onDemand.includes(curWf.id),
        fetching.includes(curWf.id), onDemand.includes(curWf.id) && failed);
    } else if (easyCard) {
      const curIsFetching = Boolean(curWf && fetching.includes(curWf.id));
      const curIsPending = Boolean(curWf && onDemand.includes(curWf.id));
      const curHasError = Boolean(curWf && curIsPending && fetchErr && (!st._lastFailedFetchWf || st._lastFailedFetchWf === curWf.id));

      if (st.mode === "easy" && curWf && (curIsFetching || curHasError || curIsPending)) {
        easyCard.hidden = false;
        easyCard.className = "easy-fetch-card" + (curIsFetching ? " downloading" : (curHasError ? " error" : ""));
        const wfName = wfShortTitle(curWf);
        const h3Hint = isZh() ? "准备好后，请点击「运行」开始生成。" : "Click Run when ready to generate.";
        if (curIsFetching) {
          const filePart = prog.filesTotal > 0
            ? (isZh() ? ` · 文件 ${Math.min(prog.filesTotal, prog.filesDone + (prog.pct < 100 ? 1 : 0))}/${prog.filesTotal}` : ` · file ${Math.min(prog.filesTotal, prog.filesDone + (prog.pct < 100 ? 1 : 0))}/${prog.filesTotal}`)
            : "";
          const speedEta = [prog.rateTxt, prog.etaTxt].filter(Boolean).join(" · ") || (isZh() ? "正在连接高速节点…" : "Connecting…");
          easyCard.innerHTML = `
            <div class="easy-fetch-head">
              <span class="easy-fetch-title">${esc(isZh() ? `正在补充「${wfName}」所需模型…` : `Downloading models for "${wfName}"…`)}</span>
              <span class="easy-fetch-pct">${prog.pct}%</span>
            </div>
            <div class="kit-fetch-prog-track"><div class="kit-fetch-prog-fill" style="width:${prog.pct}%"></div></div>
            <div class="easy-fetch-meta">
              <span>${esc(`${prog.doneGb} / ${prog.totalGb} GB${filePart}`)}</span>
              <span>${esc(speedEta)}</span>
            </div>
            <div class="easy-fetch-hint">${esc(polish ? h3Hint : isZh() ? "下载完成后将自动刷新 ComfyUI 节点列表并加载表单，无需手动刷新页面。" : "Node definitions and form will refresh automatically when download finishes.")}</div>
          `;
        } else if (curHasError) {
          easyCard.innerHTML = `
            <div class="easy-fetch-head">
              <span class="easy-fetch-title">${esc(isZh() ? `「${wfName}」补充模型下载中断` : `"${wfName}" model download failed`)}</span>
              <button type="button" class="kit-fetch-btn danger" id="easy-fetch-retry-btn">${esc(isZh() ? "重试下载" : "Retry")}</button>
            </div>
            <div class="easy-fetch-err-txt">${esc(fetchErr)}</div>
            <div class="easy-fetch-hint">${esc(isZh() ? "已下完的文件会自动跳过，点击重试继续补齐剩余模型。" : "Already downloaded files are skipped on retry.")}</div>
          `;
          const retryBtn = $("easy-fetch-retry-btn");
          if (retryBtn) retryBtn.onclick = () => triggerOnDemandFetch(curWf.id);
        } else {
          const szTxt = curWf.size_gb && !curWf.h3_enhancer ? `（约 ${curWf.size_gb} GB）` : "";
          easyCard.innerHTML = `
            <div class="easy-fetch-head">
              <span class="easy-fetch-title">${esc(polish ? (isZh() ? `「${wfName}」尚未准备好` : `"${wfName}" needs setup`) : isZh() ? `「${wfName}」需补充模型文件${szTxt}` : `"${wfName}" needs additional models`)}</span>
              <button type="button" class="kit-fetch-btn" id="easy-fetch-start-btn">${esc(isZh() ? "立即下载" : "Download")}</button>
            </div>
            <div class="easy-fetch-hint">${esc(polish ? h3Hint : isZh() ? "下载完成前暂不加载节点图以避免缺失模型报错，完成后自动刷新并解锁运行。" : "Workflow will load automatically once required models finish downloading.")}</div>
          `;
          const startBtn = $("easy-fetch-start-btn");
          if (startBtn) startBtn.onclick = () => triggerOnDemandFetch(curWf.id);
        }
      } else {
        easyCard.hidden = true;
        easyCard.innerHTML = "";
      }

      // Sync Run buttons cleanly when not actively submitting a generation
      if (!st.submitting && st.mode === "easy") {
        const wfErr = currentWorkflowError();
        const wfLoading = isWorkflowLoading() || emptyEditorReady(getBridge());
        if (!st.h3) {
          const tip = wfErr ? workflowErrorTooltip() : "";
          if (runBtn) runBtn.title = tip;
          if (mobRun) mobRun.title = tip;
        }
        if (curIsFetching) {
          if (runBtn) { runBtn.disabled = true; runBtn.textContent = isZh() ? `模型下载中 ${prog.pct}%…` : `Downloading ${prog.pct}%…`; }
          if (mobRun) { mobRun.disabled = true; mobRun.textContent = `${prog.pct}%`; }
        } else if (curHasError) {
          if (runBtn) { runBtn.disabled = false; runBtn.textContent = isZh() ? "重试下载模型" : "Retry Download"; }
          if (mobRun) { mobRun.disabled = false; mobRun.textContent = isZh() ? "重试" : "Retry"; }
        } else if (curIsPending) {
          if (runBtn) { runBtn.disabled = false; runBtn.textContent = isZh() ? "下载模型" : "Download model"; }
          if (mobRun) { mobRun.disabled = false; mobRun.textContent = isZh() ? "下载" : "Fetch"; }
        } else if (wfErr) {
          const errTxt = isZh() ? "工作流出错" : "Workflow error";
          if (runBtn) { runBtn.disabled = true; runBtn.textContent = errTxt; }
          if (mobRun) { mobRun.disabled = true; mobRun.textContent = errTxt; }
        } else if (wfLoading) {
          const runTxt = isZh() ? "运行" : "Run";
          if (runBtn) { runBtn.disabled = true; runBtn.textContent = runTxt; }
          if (mobRun) { mobRun.disabled = true; mobRun.textContent = runTxt; }
        } else {
          if (runBtn) { runBtn.disabled = false; runBtn.textContent = isZh() ? "运行" : "Run"; }
          if (mobRun) { mobRun.disabled = false; mobRun.textContent = isZh() ? "运行" : "Run"; }
        }
      }
    }

    st.h3?.update();

    // 2. Pro Graph Mode Top Floating Banner
    if (proBanner) {
      const pendingWfs = wfs.filter((w) => onDemand.includes(w.id));
      const pendingPolish = polish && onDemand.includes(polish.id);
      const choices = pendingPolish ? [...pendingWfs, polish] : pendingWfs;
      const hasVisibleErr = Boolean(fetchErr && st._dismissedFetchError !== fetchErr);
      const showPro = st.mode === "pro" && (
        fetching.length > 0 ||
        hasVisibleErr ||
        (choices.length > 0 && !st.graphBannerDismissed)
      );
      if (!showPro) {
        proBanner.hidden = true;
        proBanner.innerHTML = "";
      } else {
        proBanner.hidden = false;
        proBanner.className = "pro-fetch-banner" + (wfs.some((w) => w.hy15 || w.h3_enhancer) ? " hy15-banner" : "")
          + (fetching.length === 0 && hasVisibleErr ? " error" : "");
        if (fetching.length > 0) {
          const wfName = wfShortTitle(fetchingWf);
          const extra = [
            `${prog.doneGb}/${prog.totalGb} GB`,
            prog.rateTxt,
            prog.etaTxt,
          ].filter(Boolean).join(" · ");
          proBanner.innerHTML = `
            <div class="pro-fetch-row">
              <span>${esc(isZh() ? `正在下载「${wfName}」 · ${prog.pct}%（${extra}）` : `Downloading "${wfName}" · ${prog.pct}% (${extra})`)}</span>
              <span class="easy-fetch-hint">${esc(isZh() ? "完成后自动刷新节点列表" : "Node list refreshes automatically")}</span>
            </div>
            <div class="kit-fetch-prog-track"><div class="kit-fetch-prog-fill" style="width:${prog.pct}%"></div></div>
          `;
        } else if (hasVisibleErr) {
          const retryId = st._lastFailedFetchWf || (!st.hy15 && (!polish || choices.length === 1) && choices[0]?.id) || "";
          proBanner.innerHTML = `
            <div class="pro-fetch-row">
              <span class="easy-fetch-err-txt">${esc(isZh() ? `补充模型下载失败：${fetchErr}` : `Model download failed: ${fetchErr}`)}</span>
              <div class="pro-fetch-actions">
                ${retryId ? `<button type="button" class="kit-fetch-btn danger" id="pro-fetch-retry-btn">${esc(isZh() ? "重试下载" : "Retry")}</button>` : ""}
                <button type="button" class="kit-fetch-btn ghost" id="pro-fetch-dismiss-btn">✕</button>
              </div>
            </div>
          `;
          const rb = $("pro-fetch-retry-btn");
          if (rb && retryId) rb.onclick = () => triggerOnDemandFetch(retryId);
          const db = $("pro-fetch-dismiss-btn");
          if (db) db.onclick = () => { st._dismissedFetchError = fetchErr; st.graphBannerDismissed = true; renderOnDemandFetchUi(); };
        } else {
          const summary = polish ? [
            pendingWfs.length ? (isZh() ? `${pendingWfs.length} 个工作流` : `${pendingWfs.length} workflow(s)`) : "",
            pendingPolish ? polish.title : "",
          ].filter(Boolean).join(isZh() ? "和" : " and ") + (isZh() ? "可按需下载" : " available to download")
            : isZh() ? `当前预设还有 ${pendingWfs.length} 个按需工作流未下载模型，点击可直接补下（免切回常规界面）` : `${pendingWfs.length} on-demand workflow(s) have models ready to fetch`;
          const dropHtml = st.graphFetchMenuOpen ? `
            <div class="pro-fetch-drop">
              ${choices.map((w) => `
                <button type="button" class="pro-fetch-chip ${w.optional ? "opt" : ""}" data-pro-dl="${esc(w.id)}" title="${esc(w.title || w.id)}">
                  <span>${esc(wfShortTitle(w))}</span>
                  <span class="pro-fetch-chip-sz">⬇ ${w.size_gb && !w.h3_enhancer ? `${w.size_gb}${w === polish ? " GiB" : "G"}` : ""}</span>
                </button>
              `).join("")}
            </div>
          ` : "";
          proBanner.innerHTML = `
            <div class="pro-fetch-row">
              <span>${esc(summary)}</span>
              <div class="pro-fetch-actions">
                <button type="button" class="kit-fetch-btn ghost" id="pro-fetch-toggle-btn">${esc(isZh() ? `选择补充 (${choices.length}) ${st.graphFetchMenuOpen ? "▴" : "▾"}` : `Fetch (${choices.length}) ${st.graphFetchMenuOpen ? "▴" : "▾"}`)}</button>
                <button type="button" class="kit-fetch-btn ghost" id="pro-fetch-dismiss-btn" title="${esc(isZh() ? "收起提示" : "Dismiss")}">✕</button>
              </div>
            </div>
            ${dropHtml}
          `;
          const tb = $("pro-fetch-toggle-btn");
          if (tb) tb.onclick = () => { st.graphFetchMenuOpen = !st.graphFetchMenuOpen; renderOnDemandFetchUi(); };
          const db = $("pro-fetch-dismiss-btn");
          if (db) db.onclick = () => { st.graphBannerDismissed = true; st.graphFetchMenuOpen = false; renderOnDemandFetchUi(); };
          proBanner.querySelectorAll("[data-pro-dl]").forEach((btn) => {
            btn.onclick = () => {
              st.graphFetchMenuOpen = false;
              triggerOnDemandFetch(btn.dataset.proDl);
            };
          });
        }
      }
    }
  }

  function hy15Workflow(prof, task, mode) {
    // The catalog emits HY metadata as a complete set only. For custom or
    // incomplete model lists we keep the ordinary workflow picker.
    return prof.workflows.find((w) => w.hy15?.task === task && w.hy15.mode === mode);
  }

  function hy15Default(prof) {
    const s = currentStatus();
    const gpu = String(s?.accelerator || s?.gpu || prof.accelerator || "").toUpperCase();
    const preview = gpu === "L4" || prof.id === "hunyuan-video-fp8";
    return hy15Workflow(prof, "t2v", preview ? "preview" : "fast");
  }

  function adoptHy15Workflow(id) {
    const prof = activeProfileObj();
    const wf = prof?.workflows?.find((w) => w.id === id);
    if (!wf || !hy15Default(prof) || (!wf.hy15 && !/^hy15-720p-(t2v|i2v)$/.test(id))) return;
    // Filenames alone do not identify configured modes. Preserve a manually
    // opened legacy graph or an old same-name file as the user's native graph.
    const native = !wf.hy15 || getBridge()?.getHy15WorkflowId?.() !== id;
    // Simply returning from Pro cannot validate the same rejected default while still loading.
    if (native && isWorkflowLoading()) return;
    if (!st.hy15) renderWorkflowTabs();
    st.hy15.nativeId = native ? id : "";
    st.activeWorkflowId = id;
    renderWorkflowTabs();
    st.hy15.opened = id;
    st.hy15.loadError = false;
    st.hy15.reload = false;
    st.easyFormWarn = "";
    st.missingReqSlotKey = "";
  }

  function hy15GraphMatches(bridge, id) {
    // A pending download leaves the previous canvas in place. Its filename
    // may match a preset even after we have left an unmarked native graph.
    return bridge.getActiveWorkflowId() === id &&
      (st.hy15.nativeId === id || bridge.getHy15WorkflowId?.() === id);
  }

  function hy15CanWrite(bridge, id) {
    const h = st.hy15;
    const s = currentStatus();
    return Boolean(h && h.readyId === id && id === st.activeWorkflowId && !h.loading &&
      s?.state === "ready" && !s.private_task_gate?.locked && h.project === currentActiveProjectId() &&
      !s.models?.on_demand?.includes(id) && !s.models?.fetching?.includes(id) &&
      bridge?.isReady() && hy15GraphMatches(bridge, id));
  }

  // Only creative inputs follow a task or tier change. The graph owns the
  // checkpoint, sampler and acceleration parameters, including edits in Pro.
  function hy15Field(w) {
    if (isPrimaryPromptWidget(w)) return "prompt";
    if (isNegativePromptWidget(w)) return "negative";
    if (w.kind === "image" || w.kind === "seed") return w.kind;
    if (isFrameLengthWidget(w, true)) return "frames";
    return "";
  }

  function hy15LiveSettings(plan, bridge) {
    const t2v = plan.task === "t2v";
    const nodes = bridge.readActiveNodeWidgets?.({
      UNETLoader: 12, BasicScheduler: t2v ? 128 : 126, CFGGuider: t2v ? 131 : 129,
      ModelSamplingSD3: t2v ? 132 : 130, KSamplerSelect: t2v ? 130 : 128,
      EasyCache: 105, LoraLoaderModelOnly: t2v ? 148 : 142, CreateVideo: 101, RandomNoise: t2v ? 129 : 127,
    });
    // Older bridges can still run the native graph; keep the catalog settings
    // until the frame reloads with support for reading the hidden widgets.
    if (!nodes) return plan;
    const model = nodes.UNETLoader?.unet_name;
    const cache = nodes.EasyCache;
    const lora = nodes.LoraLoaderModelOnly;
    return {
      ...plan, model, precision: model === plan.model ? plan.precision : detectPrecisionTag(model),
      steps: nodes.BasicScheduler?.steps,
      scheduler: nodes.BasicScheduler?.scheduler,
      sampler: nodes.KSamplerSelect?.sampler_name,
      cfg: nodes.CFGGuider?.cfg,
      shift: nodes.ModelSamplingSD3?.shift,
      fps: nodes.CreateVideo?.fps,
      cache: Boolean(cache), cache_threshold: cache?.reuse_threshold,
      cache_start: cache?.start_percent, cache_end: cache?.end_percent,
      lora: !lora || lora.strength_model === 0 ? "" : lora.lora_name,
      lora_strength: lora?.strength_model,
      seedMode: nodes.RandomNoise?.control_after_generate,
    };
  }

  function syncHy15Form(wf, bridge, waiting) {
    const h = st.hy15;
    const id = wf.id;
    const native = h.nativeId === id;
    const plan = native ? { task: id.includes("-i2v") ? "i2v" : "t2v", mode: "native" } : wf.hy15;
    const canLoad = !waiting && !h.loading && !h.loadError && (bridge?.canLoadWorkflow?.() ?? bridge?.isReady());
    const live = canLoad && !h.reload && bridge.isReady() && hy15GraphMatches(bridge, id);
    const readBack = live && (h.readyId === id || h.opened === id);
    const spec = live ? hy15LiveSettings(plan, bridge) : plan;
    const inputs = wf.app_inputs.slice();
    // All HY 1.5 templates keep the negative encoder wired, including the
    // distilled variants where it is omitted from the App controls by default.
    if (live && !inputs.some(([nid]) => String(nid) === "93")) inputs.push([93, "text", "不想出现的内容"]);
    const widgets = live ? bridge.readPromotedInputs(inputs, { explicitOnly: true }) : fallbackInputsFromProfile(wf);
    const width = widgets.find(isWidthWidget);
    const height = widgets.find(isHeightWidget);
    const prevWidth = st.widgets.find(isWidthWidget);
    const prevHeight = st.widgets.find(isHeightWidget);
    if (native) spec.resolution = /_480p_/i.test(spec.model || "") ? "480p" : "720p";
    const res = spec.resolution;
    const manualSize = readBack && width && height && (h.opened === id
      ? width.value !== spec.width || height.value !== spec.height
      : width.value !== prevWidth?.value || height.value !== prevHeight?.value);
    if (manualSize) h.custom[res] = [width.value, height.value];
    const tier = getDimensionClarityTiers(true, 16, spec).find((t) => t.id === (res === "480p" ? "sd" : "hd"));
    // With no explicit size choice, keep the actual per-GPU graph defaults.
    const dims = h.custom[res] || tier.dims[h.ratio];
    const apply = (w, val) => {
      if (val === undefined || val === w.value) return;
      w.value = val;
      if (live) writeWidgetToBridge(bridge, w, val);
    };
    if (!readBack && dims && width && height) {
      apply(width, dims[0]);
      apply(height, dims[1]);
    }
    for (const w of widgets) {
      const field = hy15Field(w);
      if (!field) continue;
      const key = `${w.nodeId}:${w.widgetName}`;
      if (!readBack) apply(w, h.values[field]);
      if (field === "image" && readBack && w.value !== h.values.image) {
        clearSlotUploadedThumb(key);
        h.imageRequest = null;
      }
      if (field === "seed") {
        if ((readBack || !h.seedMode) && spec.seedMode) h.seedMode = spec.seedMode;
        st.seedLocked[key] = Boolean(h.seedMode && h.seedMode !== "randomize");
        if (live && !readBack && spec.seedMode && h.seedMode !== spec.seedMode) {
          bridge.writeWidgetValue(w.nodeId, "control_after_generate", h.seedMode);
        }
      }
      // Keep explicit edits (including empty strings), not the default duration
      // from a different GPU or task. Pro changes are read back from the canvas.
      const previous = st.widgets.find((item) => hy15Field(item) === field);
      if (live && (field !== "frames" || (readBack && w.value !== previous?.value))) h.values[field] = w.value;
    }
    h.spec = spec;
    h.waiting = waiting;
    // Linked inputs are absent from the editable form. The native graph still
    // supplies their values and can be submitted without reloading anything.
    h.readyId = live ? id : "";
    if (live) h.opened = "";
    st.widgets = widgets;
    if (h.isolating && (live || waiting)) h.isolating = false;
    if (canLoad && !live && (st.mode === "easy" || h.isolating || preparingStudio())) {
      // There is only one Comfy canvas. Finish the current load before loading
      // the latest selection, never applying the draft to an intermediate graph.
      h.loading = id;
      h.loadingBridge = bridge;
      bridge.loadWorkflow(id, {
        requireHy15: !native,
        isCurrentWorkflow: () => h === st.hy15 && st.activeWorkflowId === id && getBridge() === bridge,
      }).then((loaded) => {
        if (h !== st.hy15 || bridge !== getBridge()) return;
        h.loading = "";
        if (st.activeWorkflowId === id) h.isolating = false;
        if (st.activeWorkflowId === id && (!loaded || !bridge.isReady() || !hy15GraphMatches(bridge, id))) {
          h.loadError = true;
          renderOnDemandFetchUi();
          renderStudioLoading();
        } else {
          if (st.activeWorkflowId === id) h.reload = false;
          syncEasyFormFromBridge();
        }
      }).catch((err) => {
        if (h !== st.hy15 || bridge !== getBridge()) return;
        h.loading = "";
        if (st.activeWorkflowId === id) h.isolating = false;
        if (st.activeWorkflowId !== id) return syncEasyFormFromBridge();
        h.loadError = err?.code === "not_installed" ? "not_installed" : true;
        renderOnDemandFetchUi();
        renderStudioLoading();
      });
    }
    renderEasyControls();
    renderOnDemandFetchUi();
    if (live) studioPrepared(bridge);
    else renderStudioLoading();
  }

  function renderEasyModelStrip() {
    const stripEl = $("easy-model-strip");
    if (!stripEl) return;
    const s = currentStatus();
    const activeId = s?.state === "ready" && !s?.private_task_gate?.locked ? String(s?.profile || "").trim() : "";
    const matched = activeId ? currentProfiles().find((p) => p.id === activeId) || null : null;
    if (!activeId) {
      stripEl.hidden = true;
      if (stripEl.dataset.sig) {
        stripEl.dataset.sig = "";
        stripEl.innerHTML = "";
      }
      return;
    }
    const gpu = String(s?.accelerator || s?.gpu || "").trim().toUpperCase();
    const title = String(matched?.title || s?.profile_title || activeId).trim();
    const quant = String(matched?.quant_by_gpu?.[gpu] || matched?.quant || "").trim();
    // Tradeoff note: pipe-delimited dataset.sig avoids redundant DOM rebuilds on 2s status polls;
    // profile titles and short quant tags do not form colliding pipe tuples in normal configs.
    const sig = `${title}|${quant}|${gpu}`;
    stripEl.hidden = false;
    if (stripEl.dataset.sig !== sig) {
      stripEl.dataset.sig = sig;
      stripEl.innerHTML = `
        <div class="easy-model-strip-main">
          <span class="easy-model-strip-dot" aria-hidden="true"></span>
          <span class="easy-model-strip-name">${esc(title)}</span>
          ${quant ? `<span class="kit-quant-badge">${esc(quant)}</span>` : ""}
        </div>
        ${gpu ? `<span class="easy-model-strip-gpu">${esc(gpu)}</span>` : ""}
      `;
    }
  }

  function renderWorkflowTabs() {
    renderEasyModelStrip();
    const tabsEl = $("easy-wf-tabs");
    if (!tabsEl) return;
    const prof = activeProfileObj();
    if (!prof || !Array.isArray(prof.workflows)) {
      tabsEl.innerHTML = "";
      return;
    }
    const s = currentStatus();
    const onDemand = new Set(s?.models?.on_demand || []);
    const fetching = new Set(s?.models?.fetching || []);
    const fetchErr = String(s?.models?.fetch_error || "").trim();
    let wfs = prof.workflows;
    const hyDefault = hy15Default(prof);
    tabsEl.classList.toggle("hy15-tabs", Boolean(hyDefault));
    if (hyDefault) {
      st.hy15 ||= { project: currentActiveProjectId(), values: {}, custom: {}, hdMode: "fast" };
      const native = st.hy15.nativeId && st.hy15.nativeId === st.activeWorkflowId;
      const current = wfs.find((w) => w.id === st.activeWorkflowId && (w.hy15 || native)) || hyDefault;
      st.activeWorkflowId = current.id;
      const { task, mode } = native
        ? { task: current.id.includes("-i2v") ? "i2v" : "t2v", mode: "fast" } : current.hy15;
      if (mode === "fast" || mode === "fine") st.hy15.hdMode = mode;
      wfs = ["t2v", "i2v"].map((t) => t === task ? { ...current, hy15: { task } } : hy15Workflow(prof, t, mode === "lora" ? "fast" : mode));
    }
    if (!st.activeWorkflowId || !wfs.some((w) => w.id === st.activeWorkflowId)) {
      const firstReady = wfs.find((w) => !w.optional) || wfs[0];
      st.activeWorkflowId = (firstReady && firstReady.id) || "";
    }
    // A custom profile may mix installed H3 templates and plain workflows.
    // Keep the H3 drafts for this project without applying their widgets to the latter.
    st.h3?.leave(st.activeWorkflowId);
    if (wfs.find((w) => w.id === st.activeWorkflowId)?.h3_enhancer) {
      st.h3Session ||= window.kitH3.create({
        st, $, esc, isZh, currentStatus, activeProfileObj, currentActiveProjectId, getBridge,
        syncEasyFormFromBridge, fallbackInputsFromProfile, renderEasyControls, renderOnDemandFetchUi, setWidgetVal,
        isEnhancerWidget, isMediaWidget, readImageSize: readHy15ImageSize, gateApi, uploadFileToComfy,
        refreshAssetLibrary, triggerOnDemandFetch, computeFetchProgress, isTypingInEasyForm,
      });
      st.h3 = st.h3Session;
    } else st.h3 = null;
    const dlProg = computeFetchProgress(s, wfs.find((w) => fetching.has(w.id)));
    tabsEl.innerHTML = wfs.map((w) => {
      if (w.hy15) {
        const active = w.id === st.activeWorkflowId;
        const label = w.hy15.task === "t2v" ? (isZh() ? "文生视频" : "Text to Video") : (isZh() ? "首帧图生视频" : "Image to Video");
        return `<button type="button" role="tab" aria-selected="${active}" class="easy-wf-tab ${active ? "active" : ""}" data-wf="${esc(w.id)}">${label}</button>`;
      }
      const shortTitle = wfShortTitle(w);
      const isFetching = fetching.has(w.id);
      const needFetch = onDemand.has(w.id);
      const isErr = needFetch && fetchErr && st._lastFailedFetchWf === w.id;
      const badge = isFetching
        ? `<span class="easy-wf-tab-pct">${dlProg.pct}%</span>`
        : isErr
          ? `<span class="easy-wf-tab-err">!</span>`
          : (needFetch ? " ⬇" : "");
      return `<button type="button" class="easy-wf-tab ${w.id === st.activeWorkflowId ? "active" : ""} ${w.optional ? "opt-tab" : ""}" data-wf="${esc(w.id)}" title="${esc(w.title || w.id)}">${esc(shortTitle)}${badge}</button>`;
    }).join("");

    tabsEl.querySelectorAll(".easy-wf-tab").forEach((btn) => {
      btn.onclick = () => {
        if (!st.frameError && (st.hy15 && !st.hy15.loadError || st.h3 && !st.h3.loadError) && btn.dataset.wf === st.activeWorkflowId) return;
        selectEasyWorkflow(btn.dataset.wf);
      };
    });

    const mobWf = $("easy-mobile-wf");
    if (mobWf) {
      const curWf = wfs.find((w) => w.id === st.activeWorkflowId);
      mobWf.textContent = curWf ? (curWf.title || curWf.id) : "";
    }
  }

  async function selectEasyWorkflow(wfId, pendingUpload = null) {
    if (!wfId) return;
    if (st.hy15 && wfId === st.activeWorkflowId && !pendingUpload && !st.hy15.loadError && !st.frameError && st.hy15.nativeId !== wfId) return;
    flushPendingBridgeWrites(st.mode === "easy");
    if (st.hy15) st.hy15.nativeId = "";
    st.activeWorkflowId = wfId;
    st.easyFormWarn = "";
    st.missingReqSlotKey = "";
    st.openAssetSlotIdx = -1;
    st.mobilePickerSlotIdx = -1;
    stopEasyAudio();
    st.pendingRefUpload = pendingUpload;
    if (st.frameError && !getBridge()?.canLoadWorkflow?.()) {
      retryStudioLoading();
      renderWorkflowTabs();
      syncEasyFormFromBridge();
      return;
    }
    st.frameError = false;
    renderWorkflowTabs();

    const s = currentStatus();
    const onDemand = s?.models?.on_demand || [];
    const fetching = s?.models?.fetching || [];
    const needsModels = onDemand.includes(wfId) || fetching.includes(wfId);
    const targetWf = activeProfileObj()?.workflows?.find((w) => w.id === wfId);
    if (st.h3) {
      if (st.plainIsolating && targetWf?.h3_enhancer) {
        st.h3.isolating = true;
        st.plainIsolating = false;
      }
      st.h3.loadError = false;
      syncEasyFormFromBridge();
      return;
    }
    if (st.hy15) {
      if (st.plainIsolating) {
        st.hy15.isolating = true;
        st.plainIsolating = false;
      }
      st.hy15.opened = "";
      st.hy15.reload = Boolean(st.hy15.loadError || st.hy15.isolating);
      st.hy15.loadError = false;
      syncEasyFormFromBridge();
      return;
    }
    if (needsModels) {
      // Show pending download card (or live progress if already fetching) without loading missing-model graph into ComfyUI
      renderOnDemandFetchUi();
      syncEasyFormFromBridge();
      return;
    }

    st.plainError = false;
    await syncEasyFormFromBridge();
    if (st.plainError && pendingUpload && st.pendingRefUpload === pendingUpload) {
      st.pendingRefUpload = null;
      throw new Error(isZh() ? "工作流未能打开，请重试。" : "Could not open workflow. Please retry.");
    }
  }

  async function openPlainWorkflow(bridge, id) {
    const project = currentActiveProjectId();
    // GPU/profile changes reset their specialised sessions. Never install a
    // plain graph over an active H3 or Hunyuan selection.
    const current = () => getBridge() === bridge && project === currentActiveProjectId()
      && st.activeWorkflowId === id && !st.hy15 && !st.h3;
    const load = bridge.loadWorkflow(id, { isCurrentWorkflow: current });
    st.plainLoading = load;
    renderStudioLoading();
    try {
      const loaded = await load;
      if (current()) {
        st.plainError = !loaded || !bridge.isReady() || bridge.getActiveWorkflowId() !== id;
        st.plainIsolating = false;
      }
    } catch (_) {
      if (current()) {
        st.plainError = true;
        st.plainIsolating = false;
      }
    } finally {
      if (st.plainLoading === load) {
        st.plainLoading = null;
        if (currentStatus()?.state === "ready" && !currentStatus()?.private_task_gate?.locked) syncEasyFormFromBridge();
      }
    }
  }

  function syncEasyFormFromBridge() {
    renderWorkflowTabs();
    renderOnDemandFetchUi();
    const prof = activeProfileObj();
    const wf = prof?.workflows?.find((w) => w.id === st.activeWorkflowId) || prof?.workflows?.[0];
    if (!wf) return;

    st.formProject = currentActiveProjectId();
    const s = currentStatus();
    const onDemand = s?.models?.on_demand || [];
    const fetching = s?.models?.fetching || [];
    const wfWaitingModels = onDemand.includes(wf.id) || fetching.includes(wf.id);
    if (wfWaitingModels && st.plainIsolating) st.plainIsolating = false;

    const bridge = getBridge();
    if (wf.hy15 || st.hy15?.nativeId === wf.id) {
      if (st.plainIsolating) {
        if (st.hy15) {
          st.hy15.isolating = true;
          st.hy15.reload = true;
        }
        st.plainIsolating = false;
      }
      syncHy15Form(wf, bridge, wfWaitingModels);
      return;
    }
    if (st.h3 && wf.h3_enhancer && st.plainIsolating) {
      st.h3.isolating = true;
      st.plainIsolating = false;
    }
    const h3 = st.h3?.sync(wf, bridge, wfWaitingModels);
    const isBridgeReady = h3 ? h3.live : Boolean(bridge?.isReady() && !wfWaitingModels && !st.plainIsolating &&
      bridge.getActiveWorkflowId() === wf.id && !st.plainLoading && !st.plainError);
    if (h3) {
      st.widgets = h3.inputs;
    } else if (isBridgeReady) {
      const liveInputs = bridge.readPromotedInputs(wf.app_inputs);
      // Preserve a pending slot selection when returning from Pro to the
      // same graph. A project change clears the old widget objects instead.
      st.widgets = liveInputs.length ? liveInputs.map(input => {
        const pending = st.widgets.find(w => w._assetRequest && w._assetWorkflow === wf.id &&
          w.nodeId === input.nodeId && w.widgetName === input.widgetName && w.value === input.value);
        return pending ? Object.assign(pending, input) : input;
      }) : fallbackInputsFromProfile(wf);
    } else if (!wfWaitingModels && !st.plainLoading && !st.plainError && (bridge?.canLoadWorkflow?.() ?? bridge?.isReady())) {
      return openPlainWorkflow(bridge, wf.id);
    } else {
      st.widgets = fallbackInputsFromProfile(wf);
    }

    // Re-apply persisted Prompt Enhancer preference and any pre-bridge user edits
    for (const w of st.widgets) {
      const editKey = `${wf.id}:${w.nodeId}:${w.requestedName || w.widgetName}`;
      if (Object.prototype.hasOwnProperty.call(st.preBridgeEdits, editKey)) {
        let nextVal = st.preBridgeEdits[editKey];
        if (isBridgeReady && isVideoDecoderWidget(w) && Array.isArray(w.options?.values) && w.options.values.length > 0) {
          nextVal = matchInstalledVideoDecoderValue(nextVal, w.options.values);
        }
        w.value = nextVal;
        if (isBridgeReady && writeWidgetToBridge(bridge, w, w.value)) {
          delete st.preBridgeEdits[editKey];
        }
      } else if (!h3 && isEnhancerWidget(w) && st.enhancerPref !== null) {
        if (Boolean(w.value) !== st.enhancerPref) {
          w.value = st.enhancerPref;
        }
        if (isBridgeReady) {
          writeWidgetToBridge(bridge, w, st.enhancerPref);
        }
      }
      if (isVideoDecoderWidget(w) && Array.isArray(w.options?.values)) {
        const items = buildVideoDecoderOptionItems(w.options.values, w.value);
        const validVals = items.map((it) => it.value);
        w.options.values = validVals;
        w.options.decoderItems = items;
        if (validVals.length > 0 && !validVals.includes(String(w.value || ""))) {
          w.value = matchInstalledVideoDecoderValue(w.value, validVals);
          if (isBridgeReady) writeWidgetToBridge(bridge, w, w.value);
        }
      }
    }

    // Apply pending reference image (e.g. from clicking "用作参考图" on a T2I output!)
    if (st.pendingRefUpload) {
      const firstMedia = st.widgets.find((w) => w.kind === "image" || w.kind === "video");
      if (firstMedia) {
        const { uploadedName, previewUrl } = st.pendingRefUpload;
        st.pendingRefUpload = null;
        firstMedia.value = uploadedName;
        st.easyFormWarn = "";
        st.missingReqSlotKey = "";
        setSlotUploadedThumb(`${firstMedia.nodeId}:${firstMedia.widgetName}`, previewUrl);
        st.h3?.remember(firstMedia, uploadedName);
        const mediaKey = `${wf.id}:${firstMedia.nodeId}:${firstMedia.requestedName || firstMedia.widgetName}`;
        if (!isBridgeReady || !writeWidgetToBridge(bridge, firstMedia, uploadedName)) {
          st.preBridgeEdits[mediaKey] = uploadedName;
        }
        if (st.h3) st.h3.sync(wf, bridge, wfWaitingModels);
      }
    }

    renderEasyControls();
    if (isBridgeReady) studioPrepared(bridge);
    else renderStudioLoading();
    if (h3) {
      renderOnDemandFetchUi();
      if (st.mode === "pro") syncHeaderAndViewport();
    }
  }

  function writeWidgetToBridge(bridge, w, val, skipRedraw = false) {
    if (!bridge || !w) return false;
    let ok = bridge.writeWidgetValue(w.nodeId, w.widgetName, val, skipRedraw);
    if (!ok && w.requestedName && w.requestedName !== w.widgetName) {
      ok = bridge.writeWidgetValue(w.nodeId, w.requestedName, val, skipRedraw);
    }
    return ok;
  }

  function cancelPendingBridgeWrites() {
    if (st._textDebounceTimer) {
      clearTimeout(st._textDebounceTimer);
      st._textDebounceTimer = null;
    }
    st._pendingTextWrites.clear();
  }

  function flushPendingBridgeWrites(skipRedraw = true) {
    if (st._textDebounceTimer) {
      clearTimeout(st._textDebounceTimer);
      st._textDebounceTimer = null;
    }
    if (!st._pendingTextWrites.size) return;
    const entries = Array.from(st._pendingTextWrites.values());
    st._pendingTextWrites.clear();
    const bridge = getBridge();
    const ready = Boolean(bridge && bridge.isReady());
    const bridgeWf = ready ? (bridge.getActiveWorkflowId() || st.activeWorkflowId || "") : "";
    for (const { wfId, w, val, editKey } of entries) {
      if (st.hy15 && !hy15CanWrite(bridge, wfId)) continue;
      if (st.h3 && !st.h3.canWrite(bridge, wfId)) continue;
      const sameWf = !bridgeWf || !wfId || bridgeWf === wfId;
      if (ready && sameWf && writeWidgetToBridge(bridge, w, val, skipRedraw)) {
        delete st.preBridgeEdits[editKey];
      } else {
        st.preBridgeEdits[editKey] = val;
      }
    }
  }

  function setWidgetVal(w, val, rerender = false, debounceText = false) {
    if (w.kind === "audio" && w.value !== val && typeof stopEasyAudio === "function") stopEasyAudio();
    w.value = val;
    if (isEnhancerWidget(w) && !st.h3?.video()) {
      st.enhancerPref = Boolean(val);
      saveEnhancerPref(st.enhancerPref);
    }
    const prof = activeProfileObj();
    const wf = prof?.workflows?.find((x) => x.id === st.activeWorkflowId) || prof?.workflows?.[0];
    const wfId = wf?.id || st.activeWorkflowId || "default";
    const editKey = `${wfId}:${w.nodeId}:${w.requestedName || w.widgetName}`;
    const mobInput = $("easy-mobile-prompt");
    if (mobInput && isPrimaryPromptWidget(w)) {
      mobInput.value = String(val || "");
    }
    if (st.h3) {
      st.h3.remember(w, val);
      if (!st.h3.canWrite(getBridge(), wfId)) {
        if (rerender) renderEasyControls();
        return;
      }
    }
    if (st.hy15) {
      const field = hy15Field(w);
      if (field) st.hy15.values[field] = val;
      if (!hy15CanWrite(getBridge(), wfId)) {
        if (rerender) renderEasyControls();
        return;
      }
    }
    if (debounceText && !rerender) {
      st.preBridgeEdits[editKey] = val;
      st._pendingTextWrites.set(editKey, { wfId, w, val, editKey });
      if (st._textDebounceTimer) clearTimeout(st._textDebounceTimer);
      st._textDebounceTimer = setTimeout(() => flushPendingBridgeWrites(st.mode === "easy"), 160);
      return;
    }
    st._pendingTextWrites.delete(editKey);
    const bridge = getBridge();
    if (bridge?.isReady() && bridge.getActiveWorkflowId() === wfId && writeWidgetToBridge(bridge, w, val, st.mode === "easy")) {
      delete st.preBridgeEdits[editKey];
    } else {
      st.preBridgeEdits[editKey] = val;
    }
    if (rerender) renderEasyControls();
  }

  // Tradeoff: Easy Mode form grouping intentionally uses profile-agnostic label/widget-name semantics rather than
  // live API graph topology or hardcoded node IDs so fallback forms render immediately before the iframe canvas loads.
  function isEnhancerWidget(w) {
    if (!w || w.kind !== "boolean") return false;
    if (Number(w.nodeId) === 9101 && w.widgetName === "enhance") return true;
    const lbl = String(w.label || "");
    if (/自定义|尺寸|size|\bslg\b|生成模式|4步|4-step|8步|8-step|精修|self-correction|题材|分类|classifier|裁切|裁剪|trim|分块|split_latent|lora/i.test(lbl)) return false;
    if (/润色|扩写|增强|enhancer|refine|\bpe\b/i.test(lbl)) return true;
    return w.requestedName === "switch" && (!lbl || lbl.toLowerCase() === "switch");
  }

  function isMediaWidget(w) {
    return Boolean(w && (w.kind === "image" || w.kind === "video" || w.kind === "audio"));
  }

  function isAudioMimeOrName(mime, fname) {
    return /^audio\//i.test(mime || "") || /\.(mp3|wav|flac|m4a|ogg|aac)$/i.test(fname || "");
  }

  function isOptionalMediaSlot(prof, wf, mediaWidgets, mw) {
    if (!mw) return false;
    const pid = String(prof?.id || "").toLowerCase();
    const wid = String(wf?.id || "").toLowerCase();
    const wTitle = String(wf?.title || "");
    const mLbl = String(mw.label || "");
    if (wf?.h3_enhancer) {
      const isH3MultiEdit = wid === "h3-edit" && Array.isArray(wf.app_inputs) &&
        wf.app_inputs.some((it) => Number(it?.[0]) === 115 && it?.[1] === "aspect_ratio");
      const optIds = isH3MultiEdit ? [139, 718, 63, 64, 65, 66] : [139, 718];
      return mw.kind === "image" && optIds.includes(Number(mw.nodeId));
    }
    if (/longcat/i.test(`${pid} ${wid}`) && mw.kind === "image") {
      const stageW = st.widgets.find((x) => x && (x.requestedName === "stage_1" || x.widgetName === "stage_1"));
      return String(stageW?.value || "").toLowerCase() === "at2v";
    }
    if (/flf2v|首尾帧/i.test(`${wid} ${wTitle}`) || /首帧|尾帧|first\s*frame|last\s*frame|end\s*image/i.test(mLbl)) {
      return false;
    }
    if (mw.kind === "image") {
      const imgList = (Array.isArray(mediaWidgets) ? mediaWidgets : []).filter((x) => x && x.kind === "image");
      const imgOrder = imgList.indexOf(mw);
      return imgOrder >= 1;
    }
    return false;
  }

  function resolveReferenceTagSpec(prof, wf, mediaWidgets) {
    if (!Array.isArray(mediaWidgets) || mediaWidgets.length === 0) return null;
    const pid = String(prof?.id || "").toLowerCase();
    const fam = `${prof?.family || ""} ${prof?.title || ""}`.trim().toLowerCase();
    const wid = String(wf?.id || "").toLowerCase();
    const sig = `${pid} ${fam}`;

    if (/minimax[-_ ]?h3/.test(sig)) {
      const hasImageSlot = mediaWidgets.some((mw) => mw.kind === "image");
      const hasVideoSlot = mediaWidgets.some((mw) => mw.kind === "video");
      const usesH3VideoPrompt = Array.isArray(wf?.app_inputs) &&
        wf.app_inputs.some((it) => Number(it?.[0]) === 9101);
      const isRefVideo = /r2v|ref2v/.test(wid);
      const isNonRefH3Video = !isRefVideo && (
        usesH3VideoPrompt ||
        hasVideoSlot ||
        isVideoWorkflowContext(null, wf, mediaWidgets) ||
        /^h3-(i2v|extend|controlnet|t2v|continue|extender-latent|character-swap)$/.test(wid) ||
        /(?:^|[-_])(i2v|t2v|v2v|vid2vid|flf2v|fl2v|fl2va|s2v|ti2v|video)(?:$|[-_])/.test(wid)
      );
      const isH3ImageFamily = /h3[-_ ]?image/.test(fam);
      const isH3VideoProfile = !isH3ImageFamily && (/h3[-_ ]?video/.test(sig) || pid.includes("video"));
      const isH3ImageProfile = isH3ImageFamily || (!isH3VideoProfile && (/h3[-_ ]?image/.test(sig) || pid.includes("image")));
      const isImageEdit = hasImageSlot && !isNonRefH3Video && (
        wid === "h3-edit" || /edit/.test(wid) || isH3ImageProfile
      );
      if (!isImageEdit && !isRefVideo) return null;
      let imgN = 0;
      let vidN = 0;
      const slotEntries = mediaWidgets.map((mw, idx) => {
        if (mw.kind === "audio") {
          return { idx, tag: "", friendly: "", filled: Boolean(String(mw.value || "").trim()) };
        }
        if (mw.kind === "video") {
          vidN += 1;
          return { idx, tag: `<Video ${vidN}>`, friendly: isZh() ? `视频${vidN}` : `Video ${vidN}`, filled: Boolean(String(mw.value || "").trim()) };
        }
        imgN += 1;
        return { idx, tag: `<Picture ${imgN}>`, friendly: isZh() ? `图${imgN}` : `Pic ${imgN}`, filled: Boolean(String(mw.value || "").trim()) };
      });
      const slotTags = slotEntries.map((e) => e.tag);
      const activeEntries = slotEntries.filter((e) => e.tag && e.filled);
      return {
        scheme: "minimax-h3",
        slotTags,
        slotFriendly: slotEntries.map((e) => e.friendly),
        activeEntries,
        firstTag: slotTags.find(Boolean) || "<Picture 1>",
        hasTagRegex: /<(Picture|Video)\s*\d+>/i,
        autoBindOnEnhancerOff: false,
      };
    }

    if (/qwen[-_ ]?image/.test(sig)) {
      let imgN = 0;
      const slotEntries = mediaWidgets.map((mw, idx) => {
        if (mw.kind !== "image") {
          return { idx, tag: "", friendly: "", filled: Boolean(String(mw.value || "").trim()) };
        }
        imgN += 1;
        return { idx, tag: `<image${imgN}>`, friendly: isZh() ? `图${imgN}` : `Img ${imgN}`, filled: Boolean(String(mw.value || "").trim()) };
      });
      const slotTags = slotEntries.map((e) => e.tag);
      const activeEntries = slotEntries.filter((e) => e.tag && e.filled);
      return {
        scheme: "qwen-image",
        slotTags,
        slotFriendly: slotEntries.map((e) => e.friendly),
        activeEntries: activeEntries.length > 0 ? activeEntries : slotEntries.filter((e) => e.tag).slice(0, 1),
        firstTag: slotTags.find(Boolean) || "<image1>",
        hasTagRegex: /<image\s*\d+>/i,
        autoBindOnEnhancerOff: true,
        formatAutoBound(raw) {
          return `<image1> ${String(raw || "").trim()}`;
        },
      };
    }

    return null;
  }

  function isNegativePromptWidget(w) {
    if (!w || (w.kind !== "multiline" && w.kind !== "text")) return false;
    const lbl = String(w.label || "");
    const req = String(w.requestedName || w.widgetName || "");
    return /不想出现|反向|负面|负向|negative/i.test(lbl) || req === "negative_prompt";
  }

  function isPrimaryPromptWidget(w) {
    return Boolean(w && w.kind === "multiline" && !isNegativePromptWidget(w));
  }

  async function uploadFileToComfy(file, overwrite = true) {
    const project = currentActiveProjectId();
    const fd = new FormData();
    fd.append("image", file, file.name);
    fd.append("overwrite", String(overwrite));
    const r = await fetch("/upload/image", { method: "POST", body: fd });
    const j = await r.json().catch(() => ({}));
    if (r.status === 423 && project === currentActiveProjectId() && window.kitProjects?.handleLockedError) {
      window.kitProjects.handleLockedError(j.project_id || project);
    }
    if (!r.ok) throw new Error(j.message || j.error || `上传失败 (${r.status})`);
    return j.name || file.name;
  }

  function isMobileViewport() {
    return window.innerWidth <= 860;
  }

  async function refreshAssetLibrary() {
    const pid = currentActiveProjectId();
    const reqSeq = (st._libReqSeq || 0) + 1;
    st._libReqSeq = reqSeq;
    st.libraryLoading = true;
    try {
      const res = await gateApi(`/_gate/archive/library?limit=80&project_id=${encodeURIComponent(pid)}`);
      if (reqSeq !== st._libReqSeq || pid !== currentActiveProjectId() || currentStatus()?.private_task_gate?.locked) return;
      st.libraryAssets = Array.isArray(res.assets) ? res.assets : [];
    } catch (err) {
      if (reqSeq !== st._libReqSeq || pid !== currentActiveProjectId() || currentStatus()?.private_task_gate?.locked) return;
      if (err && err.status === 423) st.libraryAssets = [];
      else if (st.openAssetSlotIdx >= 0 || st.mobilePickerSlotIdx >= 0) {
        window.showToast?.(isZh() ? "素材加载失败，请重新打开素材库。" : "Reopen the library to retry loading.");
      }
    } finally {
      if (reqSeq === st._libReqSeq) {
        st.libraryLoading = false;
        if (st.openAssetSlotIdx >= 0 || st.mobilePickerSlotIdx >= 0) renderEasyControls();
      }
    }
  }

  function collectUnifiedAssetItems(mw) {
    const items = [];
    const seenComfy = new Set();
    const bridge = getBridge();
    const optVals = Array.isArray(mw?.options?.values) ? mw.options.values : [];
    const bridgeVals = (bridge && typeof bridge.listComfyInputFiles === "function") ? bridge.listComfyInputFiles() : [];
    const isMediaMatch = (fname, mime = "") => {
      if (mw?.kind === "audio") {
        return isAudioMimeOrName(mime, fname) || isVideoMimeOrName(mime, fname);
      }
      if (mw?.kind === "video") {
        return isVideoMimeOrName(mime, fname);
      }
      return !isVideoMimeOrName(mime, fname) && !isAudioMimeOrName(mime, fname);
    };
    for (const raw of [...optVals, ...bridgeVals]) {
      const fname = String(raw || "").trim();
      if (!fname || seenComfy.has(fname)) continue;
      if (!isMediaMatch(fname)) continue;
      seenComfy.add(fname);
      items.push({
        key: `comfy:${fname}`,
        src: "comfy",
        filename: fname,
        thumbUrl: st.h3?.inputUrl(fname) || `/view?filename=${encodeURIComponent(fname)}&type=input`,
        assetId: "",
      });
    }
    for (const a of st.libraryAssets) {
      if (!a || !a.id) continue;
      if (!isMediaMatch(a.filename || "", a.mime || "")) continue;
      items.push({
        key: `arch:${a.id}`,
        src: "archive",
        filename: a.filename || a.id,
        thumbUrl: a.thumb_url || a.url || `/_gate/archive/assets/${encodeURIComponent(a.id)}`,
        assetUrl: a.url || `/_gate/archive/assets/${encodeURIComponent(a.id)}`,
        assetId: a.id,
        sha256: a.sha256 || "",
        kind: a.kind || "output",
      });
    }
    return items;
  }

  function computeOptimisticStagedName(asset) {
    const rawName = String(asset.filename || "reference.png").split(/[\\/]/).pop() || "reference.png";
    const sha10 = String(asset.sha256 || "").slice(0, 10);
    const prefix = sha10 ? `ref_${sha10}_` : "ref_";
    if (sha10 && rawName.startsWith(prefix)) return rawName;
    // Match the archive's VM name. encodeInto stops before a partial UTF-8
    // character, preserving the digest prefix and file extension.
    const dot = rawName.lastIndexOf(".");
    const cut = dot > 0 && dot < rawName.length - 1 ? dot : rawName.length;
    const suffix = rawName.slice(cut);
    const codec = new TextEncoder();
    const limit = Math.max(0, 255 - codec.encode(prefix + suffix).length);
    const { read } = codec.encodeInto(rawName.slice(0, cut), new Uint8Array(limit));
    return prefix + rawName.slice(0, read) + suffix;
  }

  function readHy15ImageSize(url) {
    return new Promise((resolve) => {
      if (typeof Image === "undefined") return resolve(null);
      const image = new Image();
      const finish = (size) => {
        clearTimeout(timer);
        image.onload = image.onerror = null;
        resolve(size);
      };
      // A missing thumbnail must not permanently block a valid staged input.
      const timer = setTimeout(() => finish(null), 8000);
      image.onload = () => finish(image.naturalWidth && image.naturalHeight
        ? { w: image.naturalWidth, h: image.naturalHeight } : null);
      image.onerror = () => finish(null);
      image.src = url;
    });
  }

  async function setHy15Reference(mw, { file, asset }) {
    const h = st.hy15;
    const request = {};
    const key = `${mw.nodeId}:${mw.widgetName}`;
    h.imageRequest = request;
    const current = () => h === st.hy15 && h.imageRequest === request && h.project === currentActiveProjectId();
    renderOnDemandFetchUi();
    let localUrl = "";
    try {
      const id = asset?.id || asset?.assetId;
      let name, url, dims;
      if (file) {
        if (file.type && !file.type.startsWith("image/")) throw new Error(isZh() ? "请先选择一张图片。" : "Choose an image.");
        url = localUrl = URL.createObjectURL(file);
        dims = await readHy15ImageSize(url);
        if (!current()) return false;
        if (!dims) throw new Error(isZh() ? "图片没能打开，请换一张再试。" : "Could not open that image. Choose another.");
        // Ask ComfyUI to disambiguate duplicate filenames. A late upload must
        // not overwrite the bytes referenced by a more recent selection.
        name = await uploadFileToComfy(file, false);
      } else {
        const result = asset.src === "comfy" ? { name: asset.filename }
          : await gateApi(`/_gate/archive/assets/${encodeURIComponent(id)}/stage_input`, { method: "POST" });
        if (!current()) return false;
        name = result.name || computeOptimisticStagedName(asset);
        url = result.thumb_url || asset.thumb_url || asset.thumbUrl || asset.url || asset.assetUrl
          || `/_gate/archive/assets/${encodeURIComponent(id)}`;
        dims = st.refDimsCache[url]?.w ? st.refDimsCache[url] : await readHy15ImageSize(url);
      }
      if (!current()) return false;
      // A failed remote size probe leaves the current dimensions intact.
      st.refDimsCache[url] = dims || "failed";
      setSlotUploadedThumb(key, url);
      localUrl = "";
      h.values.image = name;
      // The user can move between tiers or tasks while the server copies the image.
      // Use the new slot when present, otherwise retain it for the next image task.
      const slot = st.widgets.find((w) => w.kind === "image");
      if (slot) {
        st.openAssetSlotIdx = st.mobilePickerSlotIdx = -1;
        st.easyFormWarn = st.missingReqSlotKey = "";
        if (!h.custom[h.spec.resolution]) h.ratio = "ref";
        setWidgetVal(slot, name, true);
      }
      if (file) refreshAssetLibrary();
      return true;
    } catch (err) {
      if (current()) window.showToast?.(err.message);
      return false;
    } finally {
      if (localUrl) URL.revokeObjectURL(localUrl);
      if (current()) {
        h.imageRequest = null;
        renderOnDemandFetchUi();
      }
    }
  }

  async function applyArchivedAssetToWidget(mw, asset) {
    if (!mw || !asset) return;
    if (st.h3) return st.h3.selectMedia(mw, { asset });
    if (st.hy15) return setHy15Reference(mw, { asset });
    const wkey = `${mw.nodeId}:${mw.widgetName}`;
    const rawUrl = asset.url || asset.assetUrl || `/_gate/archive/assets/${encodeURIComponent(asset.id || asset.assetId)}`;
    // 音频槽位的“缩略图”就是试听与波形的数据源，必须指向原始音频而不是封面图
    const isAudio = mw.kind === "audio";
    const previewUrl = isAudio ? rawUrl : (asset.thumb_url || asset.thumbUrl || rawUrl);
    const aid = asset.id || asset.assetId;
    if (!aid) return false;
    const project = currentActiveProjectId();
    const previous = mw.value;
    const request = gateApi(`/_gate/archive/assets/${encodeURIComponent(aid)}/stage_input`, { method: "POST" });
    mw._assetWorkflow = st.activeWorkflowId;
    mw._assetRequest = request;
    try {
      const res = await request;
      if (mw._assetRequest !== request) return false;
      if (!res?.name || currentActiveProjectId() !== project || !st.widgets.includes(mw) || mw.value !== previous) return false;
      if (isAudio) stopEasyAudio();
      setSlotUploadedThumb(wkey, isAudio ? previewUrl : (res.thumb_url || previewUrl));
      st.openAssetSlotIdx = st.mobilePickerSlotIdx = -1;
      st.easyFormWarn = st.missingReqSlotKey = "";
      setWidgetVal(mw, res.name, true);
    } catch (err) {
      if (mw._assetRequest === request) window.showToast?.(err.message);
      return false;
    } finally {
      if (mw._assetRequest === request) delete mw._assetRequest;
    }
  }

  function renderAssetLibraryBodyHtml(mw, slotIdx) {
    const allItems = collectUnifiedAssetItems(mw);
    const q = (st.assetSearchQuery || "").trim().toLowerCase();
    const filtered = allItems.filter((it) => {
      if (st.assetFilterSrc !== "all" && it.src !== st.assetFilterSrc) return false;
      if (q && !it.filename.toLowerCase().includes(q)) return false;
      return true;
    });
    const curVal = String(mw.value || "");
    const isAudSlot = mw?.kind === "audio";
    const isVidSlot = mw?.kind === "video";
    const uploadBtnTxt = isZh()
      ? (isAudSlot ? "+ 上传音频" : (isVidSlot ? "+ 上传视频" : "+ 上传本地图"))
      : "+ Upload";

    const gridHtml = filtered.length > 0
      ? filtered.map((it, i) => {
          const isAct = curVal === it.filename || (it.sha256 && curVal.includes(it.sha256.slice(0, 10)));
          // A failed cover may show a play icon. Never use a full video as an image fallback.
          const thumbInner = isAudSlot
            ? `<div style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;font:700 18px var(--mono);color:var(--y)">♪</div>`
            : isVidSlot
            ? it.assetUrl && it.assetUrl !== it.thumbUrl
              ? `<img src="${esc(it.thumbUrl)}" loading="lazy" alt="" onerror="this.replaceWith('▶')">`
              : `<span class="h3-video-icon" aria-hidden="true">▶</span>`
            : `<img src="${esc(it.thumbUrl)}" data-fallback-src="${esc(it.assetUrl || it.url || it.thumbUrl)}" onerror="if(this.dataset.fallbackSrc&&this.src!==new window.URL(this.dataset.fallbackSrc,location.origin).href)this.src=this.dataset.fallbackSrc" alt="" loading="lazy">`;
          return `
            <button type="button" class="easy-asset-item ${isAct ? "active" : ""}" data-pick-slot="${slotIdx}" data-pick-idx="${i}" title="${esc(it.filename)}">
              <div class="easy-asset-thumb-box">
                ${thumbInner}
                <span class="easy-asset-badge">${it.src === "comfy" ? (isZh() ? "实例" : "VM") : (isZh() ? "归档" : "Arch")}</span>
              </div>
              <div class="easy-asset-fname">${esc(it.filename)}</div>
            </button>
          `;
        }).join("")
      : `<div class="easy-asset-empty">${st.libraryLoading ? (isZh() ? "正在读取素材…" : "Loading assets…") : (isZh() ? "暂无匹配素材，可直接点击右上角上传" : "No matching assets")}</div>`;

    return {
      filtered,
      html: `
        <div class="easy-asset-toolbar">
          <input type="text" class="easy-asset-search" id="easy-asset-search-inp" value="${esc(st.assetSearchQuery)}" placeholder="${isZh() ? "搜索素材文件名…" : "Search filename…"}">
          <button type="button" class="easy-asset-upload-btn" data-trigger-upload="${slotIdx}">${uploadBtnTxt}</button>
        </div>
        <div class="easy-asset-filters">
          <div class="easy-asset-pills">
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "all" ? "active" : ""}" data-asset-filter="all">${isZh() ? "全部" : "All"} (${allItems.length})</button>
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "comfy" ? "active" : ""}" data-asset-filter="comfy">${isZh() ? "已有素材" : "VM input"}</button>
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "archive" ? "active" : ""}" data-asset-filter="archive">${isZh() ? "历史作品" : "Archive"}</button>
          </div>
          <span class="easy-asset-count">${filtered.length} ${isZh() ? "项" : "items"}</span>
        </div>
        <div class="easy-asset-grid">${gridHtml}</div>
      `,
    };
  }

  function isMegapixelWidget(w) {
    return w.kind === "number" && (
      w.requestedName === "megapixels" ||
      w.widgetName === "megapixels" ||
      String(w.requestedName || "").endsWith(".megapixels") ||
      String(w.widgetName || "").endsWith(".megapixels")
    );
  }

  function cleanEasyLabel(rawLbl, w) {
    let s = String(rawLbl || w?.label || w?.widgetName || "").trim();
    if (!isZh()) return s;
    const low = s.toLowerCase();
    const directMap = {
      prompt: "提示词",
      positive_prompt: "提示词",
      text: "提示词",
      value: "提示词",
      negative_prompt: "不想出现的内容",
      image: "参考图",
      audio: "配乐音频",
      file: "参考视频",
      width: "画面宽度",
      "resize_type.width": "画面宽度",
      height: "画面高度",
      "resize_type.height_1": "画面高度",
      aspect_ratio: "画面比例",
      megapixels: "画面清晰度",
      "resize_type.megapixels": "画面清晰度",
      resolution: "画面清晰度",
      length: "视频时长",
      duration: "时长（秒）",
      fps: "视频流畅度",
      frame_rate: "视频流畅度",
      batch_size: "生成张数",
      denoise: "画面改动幅度",
      strength: "动作跟随强度",
      seed: "固定画面编号",
      noise_seed: "固定画面编号",
      vae_name: "画面解码方式",
      choice: "生成模式",
      stage_1: "数字人生成方式",
      run_mode: "续写方式",
      block_num: "显存省用档位",
      context_length: "衔接连贯帧数",
      filename_prefix: "保存文件名前缀",
    };
    if (directMap[low]) return directMap[low];
    // Strip trailing ASCII/English parenthetical suffix like " (Width)" or " (4-Step LoRA)" while keeping Chinese "（含音频描述）"
    s = s.replace(/\s*\([A-Za-z0-9 _./&+-]+\)\s*$/, "").trim();
    if (/^启用\s*4\s*步加速\s*lora$/i.test(s)) return "生成模式";
    if (/^(随机种子|种子)$/.test(s)) return "固定画面编号";
    if (/^(反向提示词|负面提示词|负向提示词)$/.test(s)) return "不想出现的内容";
    if (/^(提示词增强|提示词自动扩写)$/.test(s)) return "自动润色提示词";
    if (/^(视频时长秒数|最终视频时长|视频帧数)$/.test(s)) return "视频时长";
    if (/^(分辨率百万像素|画面清晰度\s*\(百万像素\s*MP\))$/i.test(s)) return "画面清晰度";
    if (/^画幅比例$/.test(s)) return "画面比例";
    if (/^视频解码器$/.test(s)) return "画面解码方式";
    if (/^帧率$/.test(s)) return "视频流畅度";
    return s;
  }

  function isCustomSizeSwitchWidget(w) {
    if (!w || w.kind !== "boolean") return false;
    return /自定义.*尺寸|custom.*size/i.test(`${w.label || ""} ${w.widgetName || ""} ${w.requestedName || ""}`);
  }

  function isTurboModeBoolWidget(w) {
    if (!w || w.kind !== "boolean" || isEnhancerWidget(w) || isCustomSizeSwitchWidget(w)) return false;
    const sig = `${w.label || ""} ${w.widgetName || ""} ${w.requestedName || ""}`;
    return /生成模式|4\s*步|4-?step|4steps|turbo|加速\s*lora/i.test(sig);
  }

  function isWidthWidget(w) {
    if (!w || w.kind !== "number") return false;
    const req = String(w.requestedName || w.widgetName || "");
    const act = String(w.widgetName || "");
    if (req === "width" || act === "width" || req === "resize_type.width" || act === "resize_type.width") return true;
    return /图像宽度|视频宽度|画面宽度|\bwidth\b/i.test(String(w.label || ""));
  }

  function isHeightWidget(w) {
    if (!w || w.kind !== "number") return false;
    const req = String(w.requestedName || w.widgetName || "");
    const act = String(w.widgetName || "");
    if (req === "height" || act === "height" || req === "resize_type.height_1" || act === "resize_type.height_1") return true;
    return /图像高度|视频高度|画面高度|\bheight\b/i.test(String(w.label || ""));
  }

  function isFrameLengthWidget(w, isVideoWf) {
    return Boolean(isVideoWf && w && w.kind === "number" && (w.requestedName === "length" || w.widgetName === "length"));
  }

  function isDurationSecondsWidget(w, isVideoWf) {
    if (!isVideoWf || !w || w.kind !== "number" || isFrameLengthWidget(w, isVideoWf)) return false;
    const lbl = String(w.label || "");
    if (/音|乐|裁剪|起始|截取|audio|music|start/i.test(lbl)) return false;
    if (/视频时长|^时长$|duration\s*seconds|final\s*duration/i.test(lbl)) return true;
    const req = String(w.requestedName || w.widgetName || "");
    return req === "duration";
  }

  function isUnitStrengthWidget(w) {
    if (!w || w.kind !== "number") return false;
    const req = String(w.requestedName || w.widgetName || "");
    const act = String(w.widgetName || "");
    if (["denoise", "strength"].includes(req) || ["denoise", "strength"].includes(act)) return true;
    return /改动幅度|重绘幅度|跟随强度|control\s*strength|\bdenoise\b/i.test(String(w.label || ""));
  }

  function isSecondaryMoreSettingWidget(w) {
    if (!w) return false;
    if (w.kind === "seed") return true;
    if (isNegativePromptWidget(w)) return true;
    if (isVideoDecoderWidget(w)) return true;
    const req = String(w.requestedName || w.widgetName || "");
    const act = String(w.widgetName || "");
    if (["fps", "frame_rate", "batch_size", "block_num", "context_length", "filename_prefix"].includes(req)) return true;
    if (["fps", "frame_rate", "batch_size", "block_num", "context_length", "filename_prefix"].includes(act)) return true;
    return /视频流畅度|帧率|\bfps\b|生成张数|batch\s*size|显存|上下文帧数|连贯帧数|文件名前缀/i.test(String(w.label || ""));
  }

  function resolveWorkflowFps(prof, wf, widgetsList) {
    const fpsW = (Array.isArray(widgetsList) ? widgetsList : []).find((x) => {
      if (!x || x.kind !== "number") return false;
      const r = String(x.requestedName || x.widgetName || "");
      return r === "fps" || r === "frame_rate" || /流畅度|帧率|\bfps\b/i.test(String(x.label || ""));
    });
    const liveFps = Number(fpsW?.value);
    if (Number.isFinite(liveFps) && liveFps >= 8 && liveFps <= 120) return liveFps;
    const sig = `${prof?.id || ""} ${wf?.id || ""}`.toLowerCase();
    if (/wan-animate|dancer/.test(sig)) return 30;
    if (/hy15|hunyuan|wan22-ti2v-5b|ltxv|ltx2/.test(sig)) return 24;
    if (/wan/.test(sig)) return 16;
    return 24;
  }

  function secondsToAlignedFrames(sec, fps) {
    const raw = Math.max(1, Number(sec) || 5) * Math.max(8, Number(fps) || 24);
    // Snap to 8n + 1 (which is also 4(2n) + 1), satisfying LTX-Video (8n+1), Wan (4n+1), and HunyuanVideo (4n+1).
    return Math.max(9, Math.round(raw / 8) * 8 + 1);
  }

  function framesToDisplaySeconds(frames, fps) {
    const f = Math.max(1, Number(frames) || 81);
    const rate = Math.max(8, Number(fps) || 24);
    const sec = Math.max(1, (f - 1) / rate);
    return Math.abs(sec - Math.round(sec)) < 0.16 ? Math.round(sec) : Number(sec.toFixed(1));
  }

  const EASY_RATIO_SPECS = [
    { id: "16:9", nameZh: "横屏", nameEn: "Wide", wBox: 16, hBox: 10, ratio: 16 / 9 },
    { id: "9:16", nameZh: "竖屏", nameEn: "Vertical", wBox: 10, hBox: 16, ratio: 9 / 16 },
    { id: "1:1",  nameZh: "方图", nameEn: "Square", wBox: 13, hBox: 13, ratio: 1 },
    { id: "4:3",  nameZh: "横版", nameEn: "Standard", wBox: 15, hBox: 11, ratio: 4 / 3 },
    { id: "3:4",  nameZh: "竖版", nameEn: "Portrait", wBox: 11, hBox: 15, ratio: 3 / 4 },
  ];

  function snapDimToStep(val, step, minV = 64, maxV = 8192) {
    const s = Math.max(8, Number(step) || 16);
    const snapped = Math.round(Number(val) / s) * s;
    return Math.min(maxV, Math.max(minV, snapped));
  }

  // Reference-image natural size cache, keyed by preview URL. Video I2V nodes (e.g. WanImageToVideo) center-crop
  // the start image to the requested width/height, so a fixed ratio that differs from the photo cuts off heads.
  function getRefImageDims(mw) {
    if (!mw || mw.kind !== "image") return null;
    const curName = String(mw.value || "").trim();
    if (!curName) return null;
    const key = `${mw.nodeId}:${mw.widgetName}`;
    const url = st.uploadedThumbs[key] || `/view?filename=${encodeURIComponent(curName)}&type=input`;
    const cached = st.refDimsCache[url];
    if (cached && cached.w > 0 && cached.h > 0) return cached;
    if (cached === undefined && typeof Image !== "undefined") {
      const cache = st.refDimsCache;
      cache[url] = "loading";
      const img = new Image();
      img.onload = () => {
        if (cache !== st.refDimsCache) return;
        if (img.naturalWidth > 0 && img.naturalHeight > 0) {
          st.refDimsCache[url] = { w: img.naturalWidth, h: img.naturalHeight };
          // Avoid wiping an in-progress text edit / IME composition; the size is applied on the next render or at Run.
          const ae = document.activeElement;
          const formEl = $("easy-form-scroll");
          const typing = Boolean(ae && formEl && formEl.contains(ae) && /^(TEXTAREA|INPUT)$/.test(ae.tagName) && ae.type !== "checkbox" && ae.type !== "range");
          if (st.mode === "easy" && !typing) renderEasyControls();
        } else {
          st.refDimsCache[url] = "failed";
        }
      };
      // Tradeoff note: a failed probe only disables auto-follow for this image (keeps current size); never blocks Run.
      img.onerror = () => { cache[url] = "failed"; };
      img.src = url;
    }
    return null;
  }

  function computeRefFollowDims(refDims, tierObj, alignStep, widthW, heightW, preserveRatio = false) {
    const base = tierObj.dims["1:1"] || [1024, 1024];
    const area = base[0] * base[1];
    const r = preserveRatio ? refDims.w / refDims.h : Math.min(3, Math.max(1 / 3, refDims.w / refDims.h));
    const wRaw = Math.sqrt(area * r);
    return [
      snapDimToStep(wRaw, alignStep, widthW.options.min ?? 64, widthW.options.max ?? 8192),
      snapDimToStep(area / wRaw, alignStep, heightW.options.min ?? 64, heightW.options.max ?? 8192),
    ];
  }

  function nativeVideoSeconds(prof, wf) {
    const sig = `${prof?.id || ""} ${prof?.family || ""} ${wf?.id || ""}`.toLowerCase();
    if (/wan|hunyuan|hy15/.test(sig)) return 5;
    return 8;
  }

  // ── Music segment picker (audio-driven workflows: Wan Dancer, LTX image+audio, LongCat avatar) ──
  function isTypingInEasyForm() {
    const ae = typeof document !== "undefined" ? document.activeElement : null;
    const formEl = $("easy-form-scroll");
    return Boolean(ae && formEl && formEl.contains(ae) && /^(TEXTAREA|INPUT)$/.test(ae.tagName) && ae.type !== "checkbox" && ae.type !== "range");
  }

  function parseClockSec(v) {
    const s = String(v ?? "").trim();
    if (/^\d+(\.\d+)?$/.test(s)) return Number(s);
    const m = s.match(/^(\d+):(\d{1,2}(?:\.\d+)?)$/);
    return m ? Number(m[1]) * 60 + Number(m[2]) : 0;
  }

  function fmtClock(sec) {
    const t = Math.max(0, Math.round(Number(sec) || 0));
    return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
  }

  function findAudioSegmentSpec(widgets, mediaWidgets) {
    const audioW = (mediaWidgets || []).find((m) => m.kind === "audio");
    if (!audioW) return null;
    const req = (w) => String(w.requestedName || w.widgetName || "");
    const startW = widgets.find((w) => ["start_index", "start_time"].includes(req(w))) || null;
    if (!startW) return null;
    const endW = widgets.find((w) => req(w) === "end_time") || null;
    const trimW = widgets.find((w) => req(w) === "duration" && /截取|audio/i.test(String(w.label || ""))) || null;
    const lengthW = endW ? null : (
      widgets.find((w) => req(w) === "choice_2")
      || widgets.find((w) => w.kind === "number" && isDurationSecondsWidget(w, true))
      || null
    );
    return { audioW, startW, endW, trimW, lengthW };
  }

  function segStartSec(spec) {
    return spec.startW.kind === "number" ? Math.max(0, Number(spec.startW.value) || 0) : parseClockSec(spec.startW.value);
  }

  function segLenSec(spec) {
    if (spec.endW) return Math.max(1, parseClockSec(spec.endW.value) - segStartSec(spec));
    if (spec.lengthW) return Math.max(1, Number(spec.lengthW.value) || 5);
    return Math.max(1, Number(spec.trimW?.value) || 5);
  }

  function writeAudioSegment(spec, start, len, rerender) {
    const s = Math.max(0, Math.round(Number(start) || 0));
    const l = Math.max(1, Math.round(Number(len) || 5));
    if (spec.startW.kind === "number") {
      if (Number(spec.startW.value) !== s) setWidgetVal(spec.startW, s, false);
    } else if (String(spec.startW.value) !== fmtClock(s)) {
      setWidgetVal(spec.startW, fmtClock(s), false);
    }
    if (spec.endW && String(spec.endW.value) !== fmtClock(s + l)) setWidgetVal(spec.endW, fmtClock(s + l), false);
    if (spec.trimW && Number(spec.trimW.value) !== l) setWidgetVal(spec.trimW, l, false);
    if (rerender) renderEasyControls();
  }

  let easyAudioCtx = null;
  function getEasyAudioCtx() {
    if (!easyAudioCtx && typeof window !== "undefined") {
      const C = window.AudioContext || window.webkitAudioContext;
      if (C) easyAudioCtx = new C();
    }
    return easyAudioCtx;
  }

  function audioSrcForSlot(mw) {
    const name = String(mw?.value || "").trim();
    if (!name) return "";
    const key = `${mw.nodeId}:${mw.widgetName}`;
    return st.uploadedThumbs[key] || `/view?filename=${encodeURIComponent(name)}&type=input`;
  }

  function computeAudioPeaks(buf, bins) {
    const data = buf.getChannelData(0);
    const step = Math.max(1, Math.floor(data.length / bins));
    const peaks = new Float32Array(bins);
    let maxPeak = 0;
    for (let b = 0; b < bins; b += 1) {
      let m = 0;
      const end = Math.min(data.length, (b + 1) * step);
      for (let i = b * step; i < end; i += 4) {
        const v = Math.abs(data[i]);
        if (v > m) m = v;
      }
      peaks[b] = m;
      if (m > maxPeak) maxPeak = m;
    }
    if (maxPeak > 0) for (let b = 0; b < bins; b += 1) peaks[b] /= maxPeak;
    return peaks;
  }

  function getAudioClip(url) {
    if (!url) return null;
    const cached = st.audioClipCache[url];
    if (cached) return cached;
    const ent = { state: "loading" };
    st.audioClipCache[url] = ent;
    const ctx = getEasyAudioCtx();
    if (!ctx) {
      ent.state = "failed";
      return ent;
    }
    // Tradeoff note: a failed fetch/decode only hides the waveform; the start-second box in 更多设置 still works and Run is never blocked.
    fetch(url)
      .then((r) => { if (!r.ok) throw new Error(String(r.status)); return r.arrayBuffer(); })
      .then((ab) => new Promise((res, rej) => ctx.decodeAudioData(ab, res, rej)))
      .then((buf) => {
        ent.state = "ready";
        ent.buffer = buf;
        ent.duration = buf.duration;
        ent.peaks = computeAudioPeaks(buf, 600);
        if (st.mode === "easy" && !isTypingInEasyForm()) renderEasyControls();
      })
      .catch(() => {
        ent.state = "failed";
        if (st.mode === "easy" && !isTypingInEasyForm()) renderEasyControls();
      });
    return ent;
  }

  const EASY_PLAY_SVG = '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2.5 1.2 L8.8 5 L2.5 8.8 Z" fill="currentColor"/></svg>';
  const EASY_STOP_SVG = '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><rect x="1" y="1" width="8" height="8" rx="1" fill="currentColor"/></svg>';
  const easyPlayer = { src: null, raf: 0, t0: 0, from: 0, until: 0, total: 1, showHead: false };

  function syncEasyAudioHead() {
    const head = $("easy-audio-head");
    const wave = $("easy-audio-wave");
    const btn = $("easy-audio-play");
    const playing = Boolean(easyPlayer.src && easyPlayer.showHead);
    if (head && wave) {
      head.hidden = !playing;
      const ctx = getEasyAudioCtx();
      if (playing && ctx) {
        const pos = Math.min(easyPlayer.until, easyPlayer.from + (ctx.currentTime - easyPlayer.t0));
        head.style.left = `${(pos / easyPlayer.total) * wave.clientWidth}px`;
      }
    }
    if (btn) {
      // Only swap the icon on state change: rewriting it every frame removes the <svg> under the pointer
      // between mousedown and mouseup, which swallows the click.
      const want = playing ? "stop" : "play";
      if (btn.dataset.state !== want) {
        btn.dataset.state = want;
        btn.innerHTML = playing ? EASY_STOP_SVG : EASY_PLAY_SVG;
        const t = playing ? (isZh() ? "停止" : "Stop") : (isZh() ? "试听" : "Play");
        btn.title = t;
        btn.setAttribute("aria-label", t);
      }
    }
  }

  function stopEasyAudio() {
    if (easyPlayer.src) {
      try { easyPlayer.src.onended = null; easyPlayer.src.stop(); } catch (_) { /* ignore */ }
      easyPlayer.src = null;
    }
    if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(easyPlayer.raf);
    easyPlayer.showHead = false;
    syncEasyAudioHead();
  }

  function playEasyAudio(clip, from, until, showHead) {
    const ctx = getEasyAudioCtx();
    if (!ctx || !clip?.buffer) return;
    if (ctx.state === "suspended") ctx.resume();
    if (easyPlayer.src) {
      try { easyPlayer.src.onended = null; easyPlayer.src.stop(); } catch (_) { /* ignore */ }
    }
    const begin = Math.max(0, Math.min(clip.duration - 0.05, from));
    const end = Math.min(clip.duration, until);
    const src = ctx.createBufferSource();
    src.buffer = clip.buffer;
    src.connect(ctx.destination);
    src.start(0, begin, Math.max(0.05, end - begin));
    Object.assign(easyPlayer, { src, t0: ctx.currentTime, from: begin, until: end, total: clip.duration, showHead });
    src.onended = () => {
      if (easyPlayer.src !== src) return;
      easyPlayer.src = null;
      easyPlayer.showHead = false;
      cancelAnimationFrame(easyPlayer.raf);
      syncEasyAudioHead();
    };
    cancelAnimationFrame(easyPlayer.raf);
    if (showHead) {
      const tick = () => {
        if (easyPlayer.src !== src) return;
        syncEasyAudioHead();
        easyPlayer.raf = requestAnimationFrame(tick);
      };
      tick();
    } else {
      syncEasyAudioHead();
    }
  }

  function drawEasyWave(canvas, peaks, total, selStart, selLen) {
    if (!canvas || !peaks) return;
    const r = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(r.width * dpr));
    canvas.height = Math.max(1, Math.round(r.height * dpr));
    const c = canvas.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, r.width, r.height);
    const muted = (getComputedStyle(canvas).getPropertyValue("--muted") || "#888").trim() || "#888";
    const accent = (getComputedStyle(canvas).getPropertyValue("--y") || "#F59E0B").trim() || "#F59E0B";
    const bars = Math.max(1, Math.floor(r.width / 3));
    const selL = (selStart / total) * r.width;
    const selR = ((selStart + selLen) / total) * r.width;
    for (let i = 0; i < bars; i += 1) {
      const p = peaks[Math.min(peaks.length - 1, Math.floor((i / bars) * peaks.length))] || 0;
      const h = Math.max(2, p * (r.height - 14));
      const bx = i * 3;
      const inside = bx + 2 > selL && bx < selR;
      c.fillStyle = inside ? accent : muted;
      c.globalAlpha = inside ? 0.95 : 0.35;
      c.fillRect(bx, (r.height - h) / 2, 2, h);
    }
    c.globalAlpha = 1;
  }

  function getDimensionClarityTiers(isVideoWf, alignStep, hy15 = null) {
    if (isVideoWf) {
      const hdShort = alignStep >= 32 ? 704 : 720;
      const sdWidth = hy15?.resolution === "480p" ? (hy15.width ?? 848) : 832;
      return [
        {
          id: "sd",
          title: isZh() ? "流畅标清" : "Standard 480p",
          sub: isZh() ? "480p · 省显存速度快" : "Faster & lower VRAM",
          dims: { "16:9": [sdWidth, 480], "9:16": [480, sdWidth], "1:1": [640, 640], "4:3": [736, 544], "3:4": [544, 736] },
        },
        {
          id: "hd",
          title: isZh() ? "高清画质" : "HD 720p",
          sub: isZh() ? "720p · 细节更清晰" : "Sharper details",
          dims: { "16:9": [1280, hdShort], "9:16": [hdShort, 1280], "1:1": [960, 960], "4:3": [1088, 832], "3:4": [832, 1088] },
        },
      ];
    }
    return [
      {
        id: "sd",
        title: isZh() ? "标准画质" : "Standard 1K",
        sub: isZh() ? "1K · 快速出图" : "~1 MP fast",
        dims: { "16:9": [1344, 768], "9:16": [768, 1344], "1:1": [1024, 1024], "4:3": [1152, 864], "3:4": [864, 1152] },
      },
      {
        id: "hd",
        title: isZh() ? "高清画质" : "High 1.5K",
        sub: isZh() ? "1.5K · 细节更佳" : "~1.7 MP sharp",
        dims: { "16:9": [1664, 960], "9:16": [960, 1664], "1:1": [1280, 1280], "4:3": [1472, 1120], "3:4": [1120, 1472] },
      },
      {
        id: "fhd",
        title: isZh() ? "超清精绘" : "Ultra 2K",
        sub: isZh() ? "2K · 大幅面高精" : "~2.3 MP ultra",
        dims: { "16:9": [1920, 1088], "9:16": [1088, 1920], "1:1": [1536, 1536], "4:3": [1728, 1312], "3:4": [1312, 1728] },
      },
    ];
  }

  function detectRatioAndClarity(curW, curH, isVideoWf, alignStep) {
    const w = Math.max(64, Number(curW) || (isVideoWf ? 832 : 1024));
    const h = Math.max(64, Number(curH) || (isVideoWf ? 480 : 1024));
    const r = w / h;
    let bestRatio = "";
    let bestDiff = Infinity;
    for (const sp of EASY_RATIO_SPECS) {
      const diff = Math.abs(Math.log(r / sp.ratio));
      if (diff < bestDiff) {
        bestDiff = diff;
        bestRatio = sp.id;
      }
    }
    const matchedRatio = bestDiff <= 0.085 ? bestRatio : "";
    const tiers = getDimensionClarityTiers(isVideoWf, alignStep);
    const area = w * h;
    let bestTier = tiers[0].id;
    let bestAreaDiff = Infinity;
    const refRatio = matchedRatio || "1:1";
    for (const t of tiers) {
      const [tw, th] = t.dims[refRatio] || t.dims["1:1"];
      const d = Math.abs(Math.log(area / (tw * th)));
      if (d < bestAreaDiff) {
        bestAreaDiff = d;
        bestTier = t.id;
      }
    }
    return { matchedRatio, matchedTier: bestAreaDiff <= 0.28 ? bestTier : "", fallbackRatio: bestRatio || "16:9", fallbackTier: bestTier };
  }

  function formatComboOptionDisplay(w, rawVal) {
    const s = String(rawVal ?? "");
    if (!isZh()) return s;
    const req = String(w?.requestedName || w?.widgetName || "");
    const lbl = String(w?.label || "");
    if (req === "stage_1") {
      if (s === "ai2v") return "图音驱动（参考图 + 音频）";
      if (s === "at2v") return "纯音文生（仅音频 + 提示词）";
    }
    if (req === "run_mode") {
      if (s === "clip_by_clip") return "分段顺滑续写";
      if (s === "full" || s === "single_pass") return "单次完整续写";
    }
    if (req === "choice_2" || (/视频时长/.test(lbl) && /^\d+(\.\d+)?$/.test(s))) {
      return `${s} 秒`;
    }
    if (/^low\s*低$/i.test(s)) return "轻柔微动";
    if (/^medium\s*中等$/i.test(s)) return "自然适中";
    if (/^high\s*高$/i.test(s)) return "大幅舒展";
    if (/^max\s*最大$/i.test(s)) return "全力爆发";
    if (/Chinese Classic Dance\s*古典舞/i.test(s)) return "古典舞";
    if (/K-Pop\s*韩舞/i.test(s)) return "韩舞";
    if (/Street Dance\s*街舞/i.test(s)) return "街舞";
    if (/Latin Dance\s*拉丁舞/i.test(s)) return "拉丁舞";
    if (/Tap Dance\s*踢踏舞/i.test(s)) return "踢踏舞";
    if (/steps/i.test(s) && /deband|banding|quality|fast|balanced/i.test(s)) {
      const mStep = s.match(/(\d+)\s*steps/i);
      const stepSuffix = mStep ? `（${mStep[1]}步）` : "";
      if (/fast\s*alt/i.test(s)) return `快速备选${stepSuffix}`;
      if (/fast/i.test(s)) return `快速出图${stepSuffix}`;
      if (/balanced/i.test(s)) return `均衡画质${stepSuffix}`;
      if (/deband\+|quality\+|stronger/i.test(s)) return `强效抗色带精绘${stepSuffix}`;
      return `标准高画质${stepSuffix}`;
    }
    if (req === "aspect_ratio") {
      const code = s.split(/\s+/)[0];
      const mapAr = { "1:1": "方图 1:1", "16:9": "横屏 16:9", "9:16": "竖屏 9:16", "4:3": "横版 4:3", "3:4": "竖版 3:4", "3:2": "横版 3:2", "2:3": "竖版 2:3" };
      if (mapAr[code]) return mapAr[code];
    }
    return s.replace(/\s*\([A-Za-z0-9 _./&+-]+\)\s*$/, "").trim() || s;
  }

  function formatEnhancerHintText(enhancerWidget, refTagSpec, promptVal) {
    if (!refTagSpec || !enhancerWidget) return "";
    const hasTag = refTagSpec.hasTagRegex.test(String(promptVal || ""));
    if (enhancerWidget.value) {
      return isZh()
        ? "已开启自动润色：自动把简短描述扩写为丰富的画面细节。"
        : "Prompt Enhancer ON: expands short instructions into detailed captions.";
    }
    if (hasTag) {
      return isZh()
        ? "已关闭自动润色：按你写的提示词与素材代称原样生成。"
        : "Prompt Enhancer OFF: reference tag detected; prompt passes straight to the model.";
    }
    if (refTagSpec.autoBindOnEnhancerOff) {
      return isZh()
        ? "已关闭自动润色：按你写的提示词原样生成，提交时自动关联第 1 张参考图。"
        : `Prompt Enhancer OFF: ${refTagSpec.firstTag} will be bound automatically on Run.`;
    }
    return isZh()
      ? "已关闭自动润色：按你写的提示词原样生成。"
      : "Prompt Enhancer OFF: prompt passes straight to the base model.";
  }

  function syncEasyFormWarnBanner() {
    const warnBox = $("easy-form-warn");
    if (!warnBox) return;
    if (st.easyFormWarn) {
      warnBox.textContent = st.easyFormWarn;
      warnBox.hidden = false;
    } else {
      warnBox.textContent = "";
      warnBox.hidden = true;
    }
  }

  function getSlotDisplayTitle(mw, mediaWidgets, idx, isOpt) {
    const cleaned = cleanEasyLabel(mw?.label, mw);
    const sameKindCount = mediaWidgets.filter((x) => x.kind === mw.kind).length;
    let base = cleaned;
    if (!base || (sameKindCount > 1 && base === "参考图")) {
      const imgIdx = mediaWidgets.filter((x) => x.kind === "image").indexOf(mw);
      base = imgIdx >= 0 ? (isZh() ? `参考图 ${imgIdx + 1}` : `Reference ${imgIdx + 1}`) : `${isZh() ? "参考素材" : "Media"} ${idx + 1}`;
    }
    if (isOpt && isZh() && !/可选/.test(base)) {
      return `${base}（可选）`;
    }
    return base;
  }

  function hy15ModeHtml(prof, wf, spec, width, height, frames) {
    const zh = isZh();
    const preview = spec.mode === "preview";
    const native = spec.mode === "native";
    const open = Boolean(st.hy15.details);
    const advanced = zh ? "由高级视图控制" : "Set in Pro";
    const steps = (n) => n == null ? advanced : zh ? `${n} 步` : `${n} steps`;
    const technology = (p) => {
      const items = [steps(p.steps)];
      if (p.lora && p.lora_strength !== 0) items.push(/lightx2v/i.test(p.lora) ? "LightX2V LoRA" : "LoRA");
      if (/step_distilled/i.test(p.model)) items.push(zh ? "步数蒸馏" : "Step distillation");
      if (p.cache) items.push("EasyCache");
      if (items.length === 1) items.push(zh ? "关闭缓存" : "Cache off");
      return items.join(" · ");
    };
    const cards = ["fast", "fine"].map((mode) => {
      const fast = mode === "fast";
      const active = spec.mode === mode || (fast && spec.mode === "lora");
      const target = active ? wf : hy15Workflow(prof, spec.task, mode);
      const p = active ? spec : target.hy15;
      const title = fast ? (zh ? "快速生成" : "Fast") : (zh ? "精细生成" : "Fine");
      const note = p.lora && p.lora_strength !== 0
        ? (zh ? "用加速权重减少步数，动作可能不连贯。" : "Fewer steps, motion may be less smooth.")
        : p.cache
          ? (zh ? "相近步骤复用结果，快速运动可能丢细节。" : "Reuses similar steps. Fast motion may lose detail.")
          : (zh ? "逐步计算，适合复杂动作和细节，耗时更长。" : "Computes every step. More time for motion and detail.");
      return `<button type="button" class="easy-mode-card ${active ? "active" : ""}" data-hy15-mode="${esc(target.id)}" aria-pressed="${active}">
        <span class="easy-card-title">${title}</span><span class="hy15-tech">${esc(technology(p))}</span>
        <span class="easy-card-sub">${note}</span></button>`;
    }).join("");
    const previewNote = spec.lora && spec.lora_strength !== 0
      ? (zh ? "用加速权重减少步数，方便先看构图。细节可能简化。" : "Preview framing in fewer steps. Detail may be simplified.")
      : /step_distilled/i.test(spec.model)
        ? (zh ? "用专门训练的模型减少计算步数，方便先看动作。画面纹理可能减少。" : "Preview motion with a distilled model. Textures may be softer.")
        : (zh ? "适合先看构图和动作，细节可能简化。" : "Preview framing and motion. Detail may be simplified.");
    const type = /cfg_distilled/i.test(spec.model) ? (zh ? "引导蒸馏" : "CFG distilled")
      : /step_distilled/i.test(spec.model) ? (zh ? "步数蒸馏" : "Step distilled") : (zh ? "标准" : "Standard");
    const task = spec.task === "t2v" ? (zh ? "文生视频" : "Text to Video") : (zh ? "首帧图生视频" : "Image to Video");
    const model = spec.model && spec.precision && spec.model === wf.hy15?.model && !native
      ? [zh ? "混元视频 1.5" : "HunyuanVideo 1.5", task, type, spec.precision].join(" · ")
      : spec.model || advanced;
    const sampler = spec.sampler === "euler" ? "Euler" : spec.sampler;
    const lora = spec.lora_strength === 0 ? "" : (/lightx2v/i.test(spec.lora) ? "LightX2V" : spec.lora);
    const strength = Number.isInteger(spec.lora_strength) ? spec.lora_strength.toFixed(1) : spec.lora_strength ?? advanced;
    const row = (label, val, full = false) => `<div class="${full ? "wide" : ""}"><dt>${label}</dt><dd>${esc(val ?? advanced)}</dd></div>`;
    const percent = (v) => `${Number((v * 100).toFixed(3))}%`;
    const negative = spec.cfg == null ? advanced : Number(spec.cfg) === 1
      ? (zh ? "不参与本次生成。引导强度为 1，切回支持此设置的模式可继续编辑。" : "Unused at CFG 1. Switch back to a supported mode to edit.")
      : st.widgets.some(isNegativePromptWidget) ? (zh ? "支持，填写后生效" : "Active when filled") : advanced;
    const dimensions = width == null || height == null ? advanced : `${width}×${height}`;
    const length = frames == null ? advanced : `${frames}${zh ? "帧" : " frames"}`;
    const rate = spec.fps == null ? advanced : `${spec.fps}fps`;
    return `<div class="easy-field hy15-mode">
      <div class="easy-field-head">
        <div class="easy-lbl">${native ? (zh ? "高级设置" : "Pro settings") : preview ? (zh ? "快速预览" : "Quick preview") : (zh ? "生成模式" : "Generation mode")}
          ${preview || native ? `<span class="hy15-tech">${esc(technology(spec))}</span>` : ""}</div>
        <button type="button" class="hy15-details-toggle" id="hy15-details-toggle" aria-controls="hy15-details" aria-expanded="${open}">
          ${open ? (zh ? "收起详情 ▴" : "Hide details ▴") : (zh ? "参数详情 ▾" : "Parameters ▾")}</button>
      </div>
      ${preview ? `<div class="easy-card-sub">${previewNote}</div>` : `<div class="easy-mode-grid">${cards}</div>`}
      <div id="hy15-details" ${open ? "" : "hidden"}>
        <div id="hy15-plan-state" role="status">${esc(st.hy15.planState)}</div>
        <dl>
          ${row(zh ? "主模型" : "Model", model, true)}
          ${row(zh ? "输出规格" : "Output", `${dimensions} / ${length} / ${rate}`, true)}
          ${row(zh ? "采样器 / 调度" : "Sampler / Schedule", `${sampler ?? advanced} / ${spec.scheduler ?? advanced}`)}
          ${row(zh ? "采样步数" : "Steps", steps(spec.steps))}
          ${row(zh ? "引导强度 CFG" : "CFG", spec.cfg)}
          ${row(zh ? "采样偏移 Shift" : "Shift", spec.shift)}
          ${row(zh ? "加速权重 LoRA" : "LoRA", lora == null ? advanced : lora ? `${lora} · ${zh ? "强度" : "Strength"} ${strength}` : (zh ? "未使用" : "None"))}
          ${row(zh ? "缓存 EasyCache" : "EasyCache", spec.cache ? (zh ? "开启" : "On") : (zh ? "关闭" : "Off"))}
          ${spec.cache ? row(zh ? "复用阈值" : "Reuse threshold", spec.cache_threshold == null ? advanced : Number(spec.cache_threshold).toLocaleString("en", {minimumFractionDigits: 2, maximumFractionDigits: 8}))
            + row(zh ? "允许复用的区间" : "Reuse interval", spec.cache_start == null || spec.cache_end == null ? advanced : `${percent(spec.cache_start)} – ${percent(spec.cache_end)}`) : ""}
          ${row(zh ? "不想出现的内容" : "Negative prompt", negative, true)}
        </dl>
      </div>
    </div>`;
  }

  function isEnhancerSubordinateWidget(w) {
    if (!w || w.kind !== "boolean" || isEnhancerWidget(w)) return false;
    return /题材.*润色|分类.*润色|润色.*(?:题材|分类|风格)|prompt.*classifier|enable.*classifier/i.test(String(w.label || ""));
  }

  function isLoraToggleParentWidget(w) {
    if (!w || w.kind !== "boolean" || isEnhancerWidget(w) || isTurboModeBoolWidget(w)) return false;
    return /启用.*(?:风格|lora)|enable.*lora/i.test(String(w.label || ""));
  }

  function isLoraStrengthChildWidget(w) {
    if (!w || w.kind !== "number") return false;
    const lbl = String(w.label || "");
    const req = String(w.requestedName || w.widgetName || "");
    if (/参考.*强度|reference.*strength/i.test(lbl)) return false;
    return /lora.*强度|风格.*强度|lora.*strength/i.test(lbl) || /^strength_model/i.test(req);
  }

  function isVideoTrimParentWidget(w) {
    if (!w || w.kind !== "boolean" || isEnhancerWidget(w)) return false;
    return /裁切.*片段|裁剪.*片段|截取.*片段|trim.*video/i.test(String(w.label || ""));
  }

  function isVideoTrimChildWidget(w) {
    if (!w || w.kind !== "number") return false;
    const req = String(w.requestedName || w.widgetName || "");
    const lbl = String(w.label || "");
    if (/音|乐|audio|music/i.test(lbl)) return false;
    if (["start_time", "start_index"].includes(req) && /起始|裁剪|裁切|截取|trim|start/i.test(lbl)) return true;
    return req === "duration" && /截取|裁剪|裁切|trim/i.test(lbl);
  }

  function resolveParentChildControlGroups(enhancerWidget, otherWidgets, hasAudioSpec) {
    // Tradeoff: each workflow promotes at most one style-LoRA toggle and at most one video-trim toggle (mutually
    // exclusive with `!hasAudioSpec` so audio waveform `start_time` fields are never absorbed into `video_trim`).
    const list = Array.isArray(otherWidgets) ? otherWidgets : [];
    const enhChildren = enhancerWidget ? list.filter(isEnhancerSubordinateWidget) : [];
    const childrenByParent = new Map();
    const subordinateSet = new Set(enhChildren);

    const loraParent = list.find(isLoraToggleParentWidget) || null;
    if (loraParent) {
      const loraChildren = list.filter((w) => w !== loraParent && !subordinateSet.has(w) && isLoraStrengthChildWidget(w));
      if (loraChildren.length > 0) {
        childrenByParent.set(loraParent, { kind: "lora_strength", children: loraChildren });
        for (const c of loraChildren) subordinateSet.add(c);
      }
    }

    if (!hasAudioSpec) {
      const trimParent = list.find(isVideoTrimParentWidget) || null;
      if (trimParent) {
        const trimChildren = list.filter((w) => w !== trimParent && !subordinateSet.has(w) && isVideoTrimChildWidget(w));
        if (trimChildren.length > 0) {
          childrenByParent.set(trimParent, { kind: "video_trim", children: trimChildren });
          for (const c of trimChildren) subordinateSet.add(c);
        }
      }
    }

    return { enhChildren, childrenByParent, subordinateSet };
  }

  function renderEasyControls() {
    const formEl = $("easy-form-scroll");
    if (!formEl) return;

    const prof = activeProfileObj();
    const curWf = prof?.workflows?.find((w) => w.id === st.activeWorkflowId) || prof?.workflows?.[0] || null;
    const hy = st.hy15;
    const hySpec = hy?.spec;
    const h3 = st.h3?.layout();
    const seedMode = (hy || st.h3)?.seedMode;
    const seedSequence = seedMode === "increment" ? (isZh() ? "每次递增" : "Increment")
      : seedMode === "decrement" ? (isZh() ? "每次递减" : "Decrement") : "";
    formEl.classList.toggle("hy15-form", Boolean(hySpec));
    formEl.classList.toggle("h3-form", Boolean(h3));
    const isVideoWf = isVideoWorkflowContext(prof, curWf, st.widgets);
    const mediaWidgets = st.widgets.filter(isMediaWidget);
    const enhancerWidget = st.widgets.find(isEnhancerWidget) || null;
    const mainPrompt = st.widgets.find(isPrimaryPromptWidget) || null;
    const refTagSpec = resolveReferenceTagSpec(prof, curWf, mediaWidgets);
    const otherWidgets = st.widgets.filter(
      (w) => w !== enhancerWidget && w !== mainPrompt && !isMediaWidget(w) &&
        !h3?.skip.has(w) &&
        !(Number(hySpec?.cfg) === 1 && isNegativePromptWidget(w))
    );

    syncEasyFormWarnBanner();

    const fileAcceptFor = (mw) => {
      if (mw?.kind === "audio") return "audio/*,video/*";
      if (mw?.kind === "video") return "video/*";
      return "image/*";
    };

    // Mobile Page-Jump Sub-View for Asset Picker (when mobilePickerSlotIdx >= 0)
    if (isMobileViewport() && st.mobilePickerSlotIdx >= 0 && mediaWidgets[st.mobilePickerSlotIdx]) {
      const slotIdx = st.mobilePickerSlotIdx;
      const mw = mediaWidgets[slotIdx];
      const isOpt = isOptionalMediaSlot(prof, curWf, mediaWidgets, mw);
      const slotLbl = getSlotDisplayTitle(mw, mediaWidgets, slotIdx, isOpt);
      const pickerData = renderAssetLibraryBodyHtml(mw, slotIdx);
      formEl.innerHTML = `
        <div class="easy-field easy-mobile-picker-view">
          <div class="easy-mobile-picker-head">
            <button type="button" class="easy-mobile-back-btn" id="easy-mob-picker-back">${isZh() ? "← 返回参数" : "← Back"}</button>
            <span class="easy-lbl">${esc(isZh() ? `选择${slotLbl}` : `Select ${slotLbl}`)}</span>
          </div>
          ${pickerData.html}
          <input type="file" accept="${fileAcceptFor(mw)}" hidden data-ref-file="${slotIdx}">
        </div>
      `;
      bindAssetLibraryEvents(formEl, mediaWidgets, slotIdx, pickerData.filtered);
      return;
    }

    const htmlParts = [];
    const advParts = [];
    const desktopPopoversMap = new Map();

    // 1. Reference Image / Video / Audio Slots (Hand pointer cursor + one-click ✕ clear + optional slot support)
    if (mediaWidgets.length > 0) {
      const hasMultiKinds = new Set(mediaWidgets.map((m) => m.kind)).size > 1;
      const h3MultiEdit = Boolean(st.h3?.multiEdit?.());
      const filledImgCount = h3MultiEdit
        ? mediaWidgets.filter((m) => m.kind === "image" && String(m.value || "").trim()).length
        : 0;
      // Tradeoff note: denominator 5 reflects the fixed KitH3Resolution.MAX_IMAGES = 5 multi-reference contract.
      const sectionLbl = h3?.cont ? (isZh() ? "要续接的视频" : "Video to continue")
        : h3MultiEdit ? (isZh() ? `参考图（已选 ${filledImgCount}/5）` : `References (${filledImgCount}/5)`)
        : isZh() ? (hasMultiKinds || mediaWidgets[0].kind !== "image" ? "参考素材" : "参考图")
        : "Reference";
      const slotsHtml = mediaWidgets.map((mw, idx) => {
        if (st.h3?.isSlotVisible && !st.h3.isSlotVisible(mw)) return "";
        const key = `${mw.nodeId}:${mw.widgetName}`;
        const curName = String(mw.value || "").trim();
        const hasVal = Boolean(curName);
        const isOpt = isOptionalMediaSlot(prof, curWf, mediaWidgets, mw);
        const h3Media = st.h3?.mediaInfo(mw);
        const slotTitle = h3Media?.label || getSlotDisplayTitle(mw, mediaWidgets, idx, isOpt);
        const emptyPrompt = h3 ? slotTitle : isZh()
          ? (isOpt ? `点击选择${slotTitle.replace(/（可选）$/, "")}（可选，不选则跳过）` : `点击选择${slotTitle}`)
          : (isOpt ? `Choose ${slotTitle} (optional)` : `Choose ${slotTitle}`);
        const isOpen = !isMobileViewport() && st.openAssetSlotIdx === idx;
        const isMissingReq = !hasVal && st.missingReqSlotKey === key;
        const thumbUrl = mw.kind === "audio"
          ? ""
          : (st.uploadedThumbs[key] || (hasVal ? st.h3?.inputUrl(curName) || `/view?filename=${encodeURIComponent(curName)}&type=input` : ""));
        const thumbHtml = h3Media?.thumb || (hasVal
          ? (mw.kind === "audio"
              ? `<div class="easy-ref-thumb" style="color:var(--y);font-size:16px">♪</div>`
              : (thumbUrl
                  ? `<img class="easy-ref-thumb" src="${esc(thumbUrl)}" alt="" onerror="this.style.display='none'">`
                  : `<div class="easy-ref-thumb">${mw.kind === "video" ? "▶" : "✓"}</div>`))
          : `<div class="easy-ref-thumb">+</div>`);

        let popoverHtml = "";
        if (isOpen) {
          const pData = renderAssetLibraryBodyHtml(mw, idx);
          desktopPopoversMap.set(idx, pData.filtered);
          popoverHtml = `
            <div class="easy-ref-popover" data-ref-popover="${idx}">
              <div class="easy-asset-head">
                <span>${esc(isZh() ? `选择${slotTitle}` : `Select ${slotTitle}`)}</span>
                <button type="button" class="easy-asset-close" data-close-asset-pop="1" aria-label="关闭">✕</button>
              </div>
              ${pData.html}
            </div>
          `;
        }
        const friendlyTag = refTagSpec?.slotFriendly?.[idx] || refTagSpec?.slotTags?.[idx] || "";
        const rawTag = refTagSpec?.slotTags?.[idx] || "";
        const nameLine = hasVal
          ? (!h3 && mediaWidgets.length > 1 ? `${slotTitle}：${curName}` : curName)
          : emptyPrompt;
        return `
          <div class="easy-ref-slot" data-ref-slot-wrap="${idx}">
            <div class="easy-ref-card ${hasVal ? "filled" : ""} ${isOpen ? "open" : ""} ${isMissingReq ? "missing-req" : ""}" data-ref-idx="${idx}">
              ${hySpec || h3 ? `<button type="button" class="hy15-ref-pick" data-trigger-upload="${idx}" aria-label="${esc(h3Media?.label || (isZh() ? "选择参考图" : "Choose image"))}">${thumbHtml}</button>` : thumbHtml}
              <div class="easy-ref-meta">
                ${hasVal && h3Media?.title ? `<span class="h3-media-info">${esc(h3Media.title)}</span>` : ""}
                <div class="easy-ref-name" title="${esc(hasVal ? curName : emptyPrompt)}">${esc(nameLine)}</div>
                <div class="easy-ref-actions">
                  <button type="button" class="easy-ref-link" data-open-library="${idx}"${(hySpec || h3) && !isMobileViewport() ? ` aria-expanded="${isOpen}"` : ""}>
                    ${isMobileViewport()
                      ? (isZh() ? "打开素材库 →" : "Asset Library →")
                      : (isOpen ? (isZh() ? "收起素材库 ▲" : "Hide Library ▲") : (hasVal ? (isZh() ? "更换素材 ▾" : "Change ▾") : (isZh() ? "从素材库选择 ▾" : "Choose Asset ▾")))}
                  </button>
                  <span style="color:var(--muted)">·</span>
                  <button type="button" class="easy-ref-link muted" data-trigger-upload="${idx}">${isZh() ? "上传本地" : "Upload"}</button>
                </div>
              </div>
              ${(friendlyTag && hasVal && !h3) ? `<span class="easy-ref-tag-badge" title="${esc(isZh() ? `在提示词中代表该素材 (${rawTag})` : `Prompt tag ${rawTag}`)}">${esc(friendlyTag)}</span>` : ""}
              ${(() => {
                const canCollapse = Boolean(st.h3?.canCollapseSlot?.(mw));
                if (!hasVal && !canCollapse) return "";
                const clearLbl = canCollapse
                  ? (hasVal ? (isZh() ? "移除并收起参考图槽位" : "Remove image and slot") : (isZh() ? "收起参考图槽位" : "Remove slot"))
                  : (isZh() ? "清除已选素材" : "Clear selection");
                return `<button type="button" class="easy-ref-clear-btn" data-clear-ref="${idx}" title="${esc(clearLbl)}" aria-label="${esc(clearLbl)}">✕</button>`;
              })()}
              <input type="file" accept="${fileAcceptFor(mw)}" hidden data-ref-file="${idx}">
            </div>
            ${popoverHtml}
          </div>
        `;
      }).join("");
      const addSlotBtnHtml = st.h3?.canAddSlot?.()
        ? `<button type="button" class="easy-ref-add-btn" id="easy-add-ref-btn">${esc(st.h3.addSlotLabel())}</button>`
        : "";
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${esc(sectionLbl)}</span>
            <span style="font-size:11px;color:var(--muted)">${isMobileViewport() ? "" : (isZh() ? "点击选择或拖放文件" : "Click or drag file")}</span>
          </div>
          <div class="easy-ref-list">${slotsHtml}${addSlotBtnHtml}</div>
          ${h3?.reference || ""}
        </div>
      `);
    }

    // 1b. Music segment picker: waveform + draggable window (width = video length), scrub while dragging,
    //     full segment playback on release. Start/end/trim widgets are written from here and hidden below.
    const audioSpec = findAudioSegmentSpec(st.widgets, mediaWidgets);
    const audioHasFile = Boolean(audioSpec && String(audioSpec.audioW.value || "").trim());
    const audioClip = audioHasFile ? getAudioClip(audioSrcForSlot(audioSpec.audioW)) : null;
    let segStart = audioSpec ? segStartSec(audioSpec) : 0;
    const segLen = audioSpec ? segLenSec(audioSpec) : 5;
    if (audioSpec) {
      if (audioClip?.state === "ready" && segStart + segLen > audioClip.duration) {
        segStart = Math.max(0, Math.floor(audioClip.duration - segLen));
      }
      writeAudioSegment(audioSpec, segStart, segLen, false);
    }
    if (audioSpec && audioHasFile) {
      const isDancer = /dancer|舞/i.test(`${curWf?.id || ""} ${curWf?.title || ""}`);
      const pickLbl = isZh() ? (isDancer ? "选择舞蹈用的音乐片段" : "选择音乐片段") : "Pick Music Segment";
      const ready = audioClip?.state === "ready";
      const waveBody = ready
        ? `<canvas class="easy-audio-canvas" id="easy-audio-canvas"></canvas>
           <div class="easy-audio-sel" id="easy-audio-sel" style="left:${(segStart / audioClip.duration) * 100}%;width:${Math.min(100, (segLen / audioClip.duration) * 100)}%"></div>
           <div class="easy-audio-head" id="easy-audio-head" hidden></div>`
        : `<div class="easy-audio-msg">${audioClip?.state === "failed"
            ? esc(isZh() ? "无法读取这段音乐" : "Unable to read this audio")
            : `<span class="easy-audio-spin"></span>${esc(isZh() ? "正在读取音乐…" : "Loading audio…")}`}</div>`;
      const lenPills = audioSpec.endW
        ? `<div class="easy-field-head" style="margin-top:6px"><span class="easy-lbl">${isZh() ? "视频时长" : "Video Duration"}</span><span style="font:600 11.5px var(--mono);color:var(--y)">${segLen} ${isZh() ? "秒" : "s"}</span></div>
           <div class="easy-pill-choices">${[5, 10, 15, 20, 30].map((s) => `<button type="button" class="easy-choice-pill ${Math.abs(segLen - s) < 0.5 ? "active" : ""}" data-seg-len="${s}">${s} ${isZh() ? "秒" : "s"}</button>`).join("")}</div>`
        : "";
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${esc(pickLbl)}</span>
            <span class="easy-audio-top">
              <span class="easy-audio-range" id="easy-audio-range">${fmtClock(segStart)} – ${fmtClock(segStart + segLen)}</span>
              ${ready ? `<button type="button" class="easy-audio-play" id="easy-audio-play" title="${isZh() ? "试听" : "Play"}" aria-label="${isZh() ? "试听" : "Play"}">${EASY_PLAY_SVG}</button>` : ""}
            </span>
          </div>
          <div class="easy-audio-wave" id="easy-audio-wave">${waveBody}</div>
          ${ready ? `<div class="easy-audio-axis"><span>0:00</span><span>${fmtClock(audioClip.duration)}</span></div>` : ""}
          ${lenPills}
        </div>
      `);
    }
    const segSkip = new Set(audioSpec ? [audioSpec.startW, audioSpec.endW, audioSpec.trimW].filter(Boolean) : []);
    if (audioSpec) {
      advParts.push(`
        <div class="easy-field">
          <label class="easy-lbl">${isZh() ? "音乐起始位置（秒）" : "Music Start (s)"}</label>
          <input type="number" class="easy-input" data-seg-start="1" value="${Math.round(segStart)}" min="0" step="1">
        </div>
      `);
    }

    // 2. Main Prompt + Optional Auto-Polish Switch + Active Reference Quick-Insert Tags
    const { enhChildren, childrenByParent, subordinateSet } = resolveParentChildControlGroups(
      enhancerWidget,
      otherWidgets,
      Boolean(audioSpec)
    );
    const enhSubTreeHtml = (enhancerWidget && Boolean(enhancerWidget.value) && enhChildren.length > 0)
      ? `<div class="easy-sub-tree" data-sub-of="${esc(`${enhancerWidget.nodeId}:${enhancerWidget.widgetName}`)}">${enhChildren.map((cw) => {
          const cKey = `${cw.nodeId}:${cw.widgetName}`;
          const cLbl = cleanEasyLabel(cw.label, cw);
          return `
            <div class="easy-field-head">
              <span class="easy-lbl">${esc(cLbl)}</span>
              <button type="button" class="easy-switch-btn" data-bool-key="${esc(cKey)}" role="switch" aria-label="${esc(cLbl)}" aria-checked="${Boolean(cw.value)}">
                <span class="easy-switch-track ${cw.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
              </button>
            </div>
          `;
        }).join("")}</div>`
      : "";
    if (mainPrompt) {
      const enhHtml = enhancerWidget ? `
        <button type="button" class="easy-switch-btn" id="easy-enh-btn" role="switch" aria-checked="${Boolean(enhancerWidget.value)}">
          <span>${isZh() ? "自动润色提示词" : "Auto-Polish"}</span>
          <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
        </button>
      ` : "";
      const activeRefEntries = refTagSpec?.activeEntries || [];
      const refTagsBarHtml = activeRefEntries.length > 0 ? `
        <div class="easy-ref-tag-bar" id="easy-ref-tag-bar">
          <span class="easy-ref-tag-lbl">${isZh() ? "插入已选素材：" : "Insert ref:"}</span>
          ${activeRefEntries.map((ent) => `<button type="button" class="easy-ref-tag-pill" data-insert-ref-tag="${esc(ent.tag)}" title="${esc(ent.tag)}">+ ${esc(ent.friendly || ent.tag)}</button>`).join("")}
        </div>
      ` : "";
      const hintTxt = formatEnhancerHintText(enhancerWidget, refTagSpec, mainPrompt.value);
      const enhHintHtml = h3 && enhancerWidget ? '<div id="h3-enhancement" class="h3-note" role="status"></div>' : (refTagSpec && enhancerWidget)
        ? `<div class="easy-enh-hint" id="easy-enh-hint" ${hintTxt ? "" : "hidden"}>${esc(hintTxt)}</div>`
        : "";
      const mainLbl = h3 && !isZh() ? (curWf.id === "h3-extender-latent" ? "First clip prompt" : "Prompt")
        : cleanEasyLabel(mainPrompt.label, mainPrompt) || (isZh() ? "提示词" : "Prompt");
      const placeholder = h3?.cont ? (isZh() ? "描述接下来的动作和声音" : "Describe the next action and sound")
        : (isZh() ? "用大白话描述你想要的画面、动作或镜头…" : "Describe what to generate…");
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <label class="easy-lbl" for="easy-main-prompt">${esc(mainLbl)}</label>
            ${enhHtml}
          </div>
          ${refTagsBarHtml}
          <textarea id="easy-main-prompt" class="easy-textarea" rows="${h3?.cont ? 2 : 4}" placeholder="${placeholder}">${esc(mainPrompt.value ?? "")}</textarea>
          ${enhHintHtml}
          ${enhSubTreeHtml}
        </div>
      `);
    } else if (enhancerWidget) {
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${isZh() ? "自动润色提示词" : "Auto-Polish"}</span>
            <button type="button" class="easy-switch-btn" id="easy-enh-btn" role="switch" aria-checked="${Boolean(enhancerWidget.value)}">
              <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
            </button>
          </div>
          ${enhSubTreeHtml}
        </div>
      `);
    }

    // 3. Beginner-Friendly Controls + Bottom Collapsible "更多设置"
    if (h3?.controls) htmlParts.push(h3.controls);
    if (h3?.more) advParts.push(h3.more);
    const widthW = otherWidgets.find(isWidthWidget) || null;
    const heightW = otherWidgets.find((w) => w !== widthW && isHeightWidget(w)) || null;
    const customSizeSw = (widthW && heightW) ? (otherWidgets.find(isCustomSizeSwitchWidget) || null) : null;
    const pairedSet = (widthW && heightW) ? new Set([widthW, heightW, ...(customSizeSw ? [customSizeSw] : [])]) : new Set();
    let pairRendered = false;
    const hyTier = !hySpec || hySpec.mode === "native" ? "" : hySpec.resolution === "480p" ? "sd" : "hd";
    const clarityHtml = (tiers, active) => {
      if (hySpec) {
        const preview = hy15Workflow(prof, hySpec.task, "preview").hy15;
        const n = hySpec.mode === "preview" ? hySpec.steps : preview.steps;
        tiers[0].title = isZh() ? "流畅标清 / 480p" : "Standard / 480p";
        tiers[0].sub = n == null ? (isZh() ? "由高级视图控制" : "Set in Pro")
          : isZh() ? `快速预览 · ${n} 步` : `Quick preview · ${n} steps`;
        tiers[1].title = isZh() ? "高清画质 / 720p" : "HD / 720p";
        tiers[1].sub = isZh() ? "细节更清晰" : "Sharper details";
      }
      const cards = tiers.map((t) => `
        <button type="button" class="easy-clarity-card ${active === t.id ? "active" : ""}" data-dim-clarity="${t.id}" aria-pressed="${active === t.id}">
          <div class="easy-card-title">${esc(t.title)}</div>
          <div class="easy-card-sub">${esc(t.sub)}</div>
        </button>
      `).join("");
      return `<div class="easy-field">
        <span class="easy-lbl">${isZh() ? "画面清晰度" : "Quality & Resolution"}</span>
        <div class="easy-clarity-grid ${tiers.length >= 3 ? "cols-3" : ""}">${cards}</div>
      </div>`;
    };
    // In HY the quality selector chooses a workflow, even when a linked
    // width or height leaves aspect-ratio editing to the native graph.
    if (hySpec && !pairedSet.size) htmlParts.push(clarityHtml(getDimensionClarityTiers(true, 16, hySpec), hyTier));

    for (const w of otherWidgets) {
      if (segSkip.has(w) || subordinateSet.has(w)) continue;
      const wkey = `${w.nodeId}:${w.widgetName}`;
      const cleanLbl = cleanEasyLabel(w.label, w);

      // 3a. Paired Width + Height -> Visual Aspect Ratio + Clarity Cards (+ Custom Pixel Boxes inside 更多设置)
      if (pairedSet.has(w)) {
        if (pairRendered) continue;
        pairRendered = true;
        const wKeyStr = `${widthW.nodeId}:${widthW.widgetName}`;
        const hKeyStr = `${heightW.nodeId}:${heightW.widgetName}`;
        const alignStep = hySpec ? 16 : Math.max(16, Number(widthW.options?.step) || 16, Number(heightW.options?.step) || 16);
        let curW = Number(widthW.value ?? (isVideoWf ? 832 : 1024));
        let curH = Number(heightW.value ?? (isVideoWf ? 480 : 1024));
        let det = detectRatioAndClarity(curW, curH, isVideoWf, alignStep);
        const tiers = getDimensionClarityTiers(isVideoWf, alignStep, hySpec);
        if (hySpec) {
          det.matchedTier = hyTier;
          if (hy.custom[hySpec.resolution]) det.matchedRatio = "";
        }
        const customSizeEnabled = customSizeSw ? Boolean(customSizeSw.value) : true;
        const refImgSlot = customSizeSw ? null : (mediaWidgets.find((m) => m.kind === "image") || null);
        const wfKey = curWf?.id || st.activeWorkflowId || "";
        const followRef = Boolean(refImgSlot) && (hySpec
          ? !hy.custom[hySpec.resolution] && hy.ratio === "ref"
          : st.dimFollowRef[wfKey] !== false);
        const refDims = followRef ? getRefImageDims(refImgSlot) : null;
        if (followRef && refDims) {
          const tierObj = tiers.find((t) => t.id === (det.matchedTier || det.fallbackTier)) || tiers[0];
          const [fw, fh] = computeRefFollowDims(refDims, tierObj, alignStep, widthW, heightW, Boolean(hySpec));
          if (fw !== curW || fh !== curH) {
            setWidgetVal(widthW, fw, false);
            setWidgetVal(heightW, fh, false);
            curW = fw;
            curH = fh;
            if (!hySpec) det = detectRatioAndClarity(curW, curH, isVideoWf, alignStep);
          }
        }

        if (customSizeSw) {
          const swKey = `${customSizeSw.nodeId}:${customSizeSw.widgetName}`;
          htmlParts.push(`
            <div class="easy-field">
              <span class="easy-lbl">${isZh() ? "输出画面尺寸" : "Output Size"}</span>
              <div class="easy-pill-choices">
                <button type="button" class="easy-choice-pill ${!customSizeEnabled ? "active" : ""}" data-bool-set-key="${esc(swKey)}" data-bool-val="0">${isZh() ? "跟随参考图比例（推荐）" : "Match Reference"}</button>
                <button type="button" class="easy-choice-pill ${customSizeEnabled ? "active" : ""}" data-bool-set-key="${esc(swKey)}" data-bool-val="1">${isZh() ? "自定义比例与清晰度" : "Custom Ratio & Size"}</button>
              </div>
            </div>
          `);
        }

        if (customSizeEnabled) {
          const refBtnHtml = refImgSlot ? `
            <button type="button" class="easy-ratio-btn ${followRef ? "active" : ""}" data-dim-ratio="ref" aria-pressed="${followRef}">
              <span class="easy-ratio-shape" style="width:12px;height:12px;border-style:dashed"></span>
              <span class="easy-ratio-name">${isZh() ? "原图比例" : "Image Ratio"}</span>
              <span class="easy-ratio-code">${isZh() ? "不裁剪" : "no crop"}</span>
            </button>
          ` : "";
          const ratioBtnsHtml = refBtnHtml + EASY_RATIO_SPECS.map((sp) => `
            <button type="button" class="easy-ratio-btn ${!followRef && det.matchedRatio === sp.id ? "active" : ""}" data-dim-ratio="${sp.id}" aria-pressed="${!followRef && det.matchedRatio === sp.id}">
              <span class="easy-ratio-shape" style="width:${sp.wBox}px;height:${sp.hBox}px"></span>
              <span class="easy-ratio-name">${esc(isZh() ? sp.nameZh : sp.nameEn)}</span>
              <span class="easy-ratio-code">${sp.id}</span>
            </button>
          `).join("");

          const pxReadout = `${curW} × ${curH}${(!followRef && !det.matchedRatio) ? (isZh() ? "（自定义）" : " (custom)") : ""}`;
          const cropWarn = (refImgSlot && !followRef && String(refImgSlot.value || "").trim())
            ? (() => {
                const rd = getRefImageDims(refImgSlot);
                if (!rd) return "";
                const diff = Math.abs(Math.log((rd.w / rd.h) / (curW / curH)));
                return diff > 0.08
                  ? `<div class="easy-mp-warn">${esc(isZh() ? "所选比例与参考图不一致，参考图会被裁掉一部分。" : "Ratio differs from the reference image; part of it will be cropped.")}</div>`
                  : "";
              })()
            : "";
          htmlParts.push(`
            <div class="easy-field">
              <div class="easy-field-head">
                <span class="easy-lbl">${isZh() ? "画面比例" : "Aspect Ratio"}</span>
                <span style="font:500 11.5px var(--mono);color:var(--muted)">${esc(pxReadout)}</span>
              </div>
              <div class="easy-ratio-grid" style="grid-template-columns:repeat(${refImgSlot ? 6 : 5},minmax(0,1fr))">${ratioBtnsHtml}</div>
              ${cropWarn}
            </div>
            ${clarityHtml(tiers, det.matchedTier)}
          `);

          advParts.push(`
            <div class="easy-num-pair">
              <div class="easy-field">
                <label class="easy-lbl">${isZh() ? "自定义宽度（像素）" : "Custom Width (px)"}</label>
                <input type="number" class="easy-input" data-wkey="${esc(wKeyStr)}" data-rerender-change="1" data-dim-custom="1" value="${esc(curW)}" step="${alignStep}" min="${widthW.options.min ?? 64}" max="${widthW.options.max ?? 8192}">
              </div>
              <div class="easy-field">
                <label class="easy-lbl">${isZh() ? "自定义高度（像素）" : "Custom Height (px)"}</label>
                <input type="number" class="easy-input" data-wkey="${esc(hKeyStr)}" data-rerender-change="1" data-dim-custom="1" value="${esc(curH)}" step="${alignStep}" min="${heightW.options.min ?? 64}" max="${heightW.options.max ?? 8192}">
              </div>
            </div>
          `);
        }
        continue;
      }

      // 3b. 4-Step Acceleration Boolean -> Human-Intent "生成模式" Dual Cards
      if (isTurboModeBoolWidget(w)) {
        const isFast = Boolean(w.value);
        htmlParts.push(`
          <div class="easy-field">
            <span class="easy-lbl">${isZh() ? "生成模式" : "Generation Mode"}</span>
            <div class="easy-mode-grid">
              <button type="button" class="easy-mode-card ${isFast ? "active" : ""}" data-bool-set-key="${esc(wkey)}" data-bool-val="1">
                <div class="easy-card-top">
                  <span class="easy-card-title">${isZh() ? "快速出片" : "Fast"}</span>
                  <span class="easy-card-tag">${isZh() ? "推荐" : "Default"}</span>
                </div>
                <div class="easy-card-sub">${isZh() ? "速度快" : "Fastest"}</div>
              </button>
              <button type="button" class="easy-mode-card ${!isFast ? "active" : ""}" data-bool-set-key="${esc(wkey)}" data-bool-val="0">
                <div class="easy-card-top">
                  <span class="easy-card-title">${isZh() ? "标准精绘" : "Standard"}</span>
                </div>
                <div class="easy-card-sub">${isZh() ? "约 5 倍耗时" : "About 5× slower"}</div>
              </button>
            </div>
          </div>
        `);
        continue;
      }

      // 3c. Aspect Ratio Combo (ResolutionSelector) -> Visual Aspect Ratio Grid
      if (w.kind === "combo" && (w.requestedName === "aspect_ratio" || w.widgetName === "aspect_ratio") && Array.isArray(w.options.values)) {
        const vals = w.options.values;
        const specByCode = new Map(EASY_RATIO_SPECS.map((s) => [s.id, s]));
        const extraShapes = { "3:2": [15, 10, "横版", "Photo"], "2:3": [10, 15, "竖版", "Portrait"] };
        if (vals.length <= 7 && vals.every((v) => /^\d+:\d+/.test(String(v)))) {
          const btns = vals.map((v) => {
            const code = String(v).split(/\s+/)[0];
            const sp = specByCode.get(code);
            const ex = extraShapes[code];
            const wb = sp ? sp.wBox : (ex ? ex[0] : 13);
            const hb = sp ? sp.hBox : (ex ? ex[1] : 13);
            const nm = sp ? (isZh() ? sp.nameZh : sp.nameEn) : (ex ? (isZh() ? ex[2] : ex[3]) : code);
            return `
              <button type="button" class="easy-ratio-btn ${String(w.value) === String(v) ? "active" : ""}" data-combo-key="${esc(wkey)}" data-val="${esc(v)}">
                <span class="easy-ratio-shape" style="width:${wb}px;height:${hb}px"></span>
                <span class="easy-ratio-name">${esc(nm)}</span>
                <span class="easy-ratio-code">${esc(code)}</span>
              </button>
            `;
          }).join("");
          htmlParts.push(`
            <div class="easy-field">
              <span class="easy-lbl">${esc(cleanLbl)}</span>
              <div class="easy-ratio-grid" style="grid-template-columns:repeat(${Math.min(5, vals.length)},minmax(0,1fr))">${btns}</div>
            </div>
          `);
          continue;
        }
      }

      // 3d. Megapixel Widget -> Beginner Clarity Tier Cards (+ Custom MP Box in 更多设置)
      if (isMegapixelWidget(w)) {
        const fallbackMp = isVideoWf ? 0.8 : 1;
        const rawMpStr = String(w.value ?? "").trim();
        const curMp = rawMpStr === "" ? NaN : Number(w.value);
        const minMp = typeof w.options.min === "number" && Number.isFinite(w.options.min) && w.options.min > 0
          ? w.options.min
          : (isVideoWf ? 0.2 : 0.25);
        const maxMp = typeof w.options.max === "number" && Number.isFinite(w.options.max) ? w.options.max : 16;
        const stepMp = typeof w.options.step === "number" && Number.isFinite(w.options.step) && w.options.step > 0 && w.options.step <= 1
          ? w.options.step
          : (st.h3?.multiEdit?.() ? 0.01 : (isVideoWf ? 0.05 : 0.1));
        const tierCards = (isVideoWf
          ? [
              { val: 0.4, title: isZh() ? "流畅标清" : "480p", sub: isZh() ? "480p · 省显存速度快" : "Fast & light" },
              { val: 0.6, title: isZh() ? "均衡清晰" : "576p", sub: isZh() ? "576p · 速度画质均衡" : "Balanced" },
              { val: 0.8, title: isZh() ? "高清画质" : "720p HD", sub: isZh() ? "720p · 细节清晰" : "Sharp HD" },
              { val: 1.0, title: isZh() ? "超清画质" : "768p", sub: isZh() ? "768p · 需较大显存" : "Max native" },
            ]
          : [
              { val: 1, title: isZh() ? "标准画质" : "Standard 1K", sub: isZh() ? "1K · 快速出图" : "1 MP" },
              { val: 2, title: isZh() ? "高清画质" : "High 2K", sub: isZh() ? "2K · 细节清晰" : "2 MP" },
              { val: 4, title: isZh() ? "超清精绘" : "Ultra 4K", sub: isZh() ? "4K · 大图高细节" : "4 MP" },
            ]
        ).filter((it) => it.val >= minMp - 1e-6 && it.val <= maxMp + 1e-6);

        const cardsHtml = tierCards.map((it) => `
          <button type="button" class="easy-clarity-card ${Math.abs(curMp - it.val) < 0.04 ? "active" : ""}" data-mp-key="${esc(wkey)}" data-mp-val="${it.val}">
            <div class="easy-card-title">${esc(it.title)}</div>
            <div class="easy-card-sub">${esc(it.sub)}</div>
          </button>
        `).join("");
        const showOverVideoCeiling = isVideoWf && Number.isFinite(curMp) && curMp > 1.05;
        const warnTxt = isZh()
          ? "当前清晰度超出视频模型 768p 舒适上限，耗时将大幅增加且容易显存不足。"
          : "Above the 768p native video canvas ceiling; step time grows rapidly and may exhaust VRAM.";
        htmlParts.push(`
          <div class="easy-field">
            <span class="easy-lbl">${esc(cleanLbl)}</span>
            <div class="easy-clarity-grid ${!isVideoWf && tierCards.length === 3 ? "cols-3" : ""}">${cardsHtml}</div>
            ${isVideoWf ? `<div class="easy-mp-warn" data-mp-warn="${esc(wkey)}" ${showOverVideoCeiling ? "" : "hidden"}>${esc(warnTxt)}</div>` : ""}
          </div>
        `);
        advParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <label class="easy-lbl">${isZh() ? "自定义清晰度（百万像素）" : "Custom Megapixels"}</label>
              <span data-mp-readout="${esc(wkey)}" style="font:600 11.5px var(--mono);color:var(--y)">${Number.isFinite(curMp) ? curMp : fallbackMp} MP</span>
            </div>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" data-rerender-change="1" ${isVideoWf ? 'data-video-mp="1"' : ""} value="${esc(w.value ?? fallbackMp)}" step="${stepMp}" min="${minMp}" max="${maxMp}">
          </div>
        `);
        continue;
      }

      // 3e. Video Duration (Seconds OR Frame Count unified into Seconds Pills!)
      if (isDurationSecondsWidget(w, isVideoWf) || isFrameLengthWidget(w, isVideoWf)) {
        const isFrames = isFrameLengthWidget(w, isVideoWf);
        const fps = hySpec ? Number(hySpec.fps) : isFrames ? resolveWorkflowFps(prof, curWf, st.widgets) : 24;
        const curSec = hySpec ? (fps > 0 ? Number(((w.value - 1) / fps).toFixed(2)) : null) : isFrames
          ? framesToDisplaySeconds(w.value ?? 81, fps)
          : Math.max(1, Number(w.value ?? 5));
        const nativeSec = nativeVideoSeconds(prof, curWf);
        const pillSecs = nativeSec <= 5 ? [3, 5] : [3, 5, 8];
        const pillsHtml = curSec == null ? "" : pillSecs.map((sec) => {
          const active = hySpec ? w.value === Math.round(sec * fps / 4) * 4 + 1 : Math.abs(curSec - sec) <= 0.35;
          const lblTxt = isZh() ? `${sec} 秒${sec === 5 ? "（推荐）" : ""}` : `${sec}s${sec === 5 ? " (Best)" : ""}`;
          return `<button type="button" class="easy-choice-pill ${active ? "active" : ""}" data-dur-key="${esc(wkey)}" data-dur-sec="${sec}" aria-pressed="${active}" data-dur-frames="${isFrames ? "1" : "0"}" data-dur-fps="${fps}">${esc(lblTxt)}</button>`;
        }).join("");
        const overSafe = curSec > nativeSec + 0.2;
        const durWarnTxt = isZh()
          ? `超过 ${nativeSec} 秒后人物容易变形、动作失效，耗时成倍增加。`
          : `Beyond ${nativeSec}s, subjects may deform and motion may fail; render time grows sharply.`;
        htmlParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <span class="easy-lbl">${isZh() ? "视频时长" : "Video Duration"}</span>
              <span style="font:600 11.5px var(--mono);color:var(--y)">${curSec == null ? (isZh() ? "由高级视图控制" : "Set in Pro") : esc(isZh() ? `${curSec} 秒` : `${curSec}s`)}</span>
            </div>
            <div class="easy-pill-choices">${pillsHtml}</div>
            ${overSafe ? `<div class="easy-mp-warn">${esc(durWarnTxt)}</div>` : ""}
          </div>
        `);
        if (isFrames) {
          advParts.push(`
            <div class="easy-field">
              <label class="easy-lbl">${curSec == null ? (isZh() ? "总帧数" : "Frame count") : isZh() ? `自定义视频总帧数（约 ${fps} 帧/秒）` : `Custom Frame Count (~${fps} fps)`}</label>
              <input type="number" class="easy-input" data-wkey="${esc(wkey)}" data-rerender-change="1" value="${esc(w.value ?? 81)}" step="${hySpec ? 4 : w.options.step || 4}" min="${w.options.min ?? (hySpec ? 1 : 9)}" max="${w.options.max ?? 481}">
            </div>
          `);
        } else {
          advParts.push(`
            <div class="easy-field">
              <label class="easy-lbl">${isZh() ? "自定义视频时长（秒）" : "Custom Duration (s)"}</label>
              <input type="number" class="easy-input" data-wkey="${esc(wkey)}" data-rerender-change="1" value="${esc(w.value ?? 5)}" step="${w.options.step || 1}" min="${w.options.min ?? 1}" max="${w.options.max ?? 30}">
            </div>
          `);
        }
        continue;
      }

      // 3f. 0..1 Redraw / Control Strength -> 3-Tier Buttons + Percentage Slider
      if (isUnitStrengthWidget(w)) {
        const rawNum = Number(w.value ?? 0.75);
        const curFloat = Number.isFinite(rawNum) ? Math.min(1, Math.max(0.05, rawNum)) : 0.75;
        const pct = Math.round(curFloat * 100);
        const isCtrl = /跟随|control|strength/i.test(`${w.label || ""} ${w.requestedName || ""}`);
        const tiers = isCtrl
          ? [
              { val: 0.5, label: isZh() ? "轻度参考" : "Light" },
              { val: 0.8, label: isZh() ? "均衡跟随" : "Balanced" },
              { val: 1.0, label: isZh() ? "严格跟随" : "Strict" },
            ]
          : [
              { val: 0.35, label: isZh() ? "微调细节" : "Subtle" },
              { val: 0.65, label: isZh() ? "适中改绘" : "Balanced" },
              { val: 0.85, label: isZh() ? "大幅重绘" : "Strong" },
            ];
        const tierBtns = tiers.map((t) =>
          `<button type="button" class="easy-choice-pill ${Math.abs(curFloat - t.val) <= 0.08 ? "active" : ""}" data-unit-pill="${esc(wkey)}" data-unit-val="${t.val}">${esc(t.label)}</button>`
        ).join("");
        htmlParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <span class="easy-lbl">${esc(cleanLbl)}</span>
              <span data-unit-readout="${esc(wkey)}" style="font:600 11.5px var(--mono);color:var(--y)">${pct}%</span>
            </div>
            <div class="easy-pill-choices">${tierBtns}</div>
            <input type="range" class="easy-range-slider" data-unit-slider="${esc(wkey)}" min="10" max="100" step="5" value="${pct}">
          </div>
        `);
        continue;
      }

      // 3g. Generic Widget Renderer (routed either to primary form or to collapsible 更多设置)
      const targetBucket = isSecondaryMoreSettingWidget(w) ? advParts : htmlParts;

      if (w.kind === "boolean") {
        const subGroup = childrenByParent.get(w) || null;
        let subTreeHtml = "";
        if (subGroup && Boolean(w.value)) {
          if (subGroup.kind === "lora_strength") {
            subTreeHtml = `<div class="easy-sub-tree" data-sub-of="${esc(wkey)}">${subGroup.children.map((cw) => {
              const cKey = `${cw.nodeId}:${cw.widgetName}`;
              const cDomId = `easy-lora-${cKey.replace(/[^a-zA-Z0-9_-]/g, "-")}`;
              const cLbl = cleanEasyLabel(cw.label, cw);
              const rawVal = cw.value;
              const hasRaw = rawVal !== null && rawVal !== undefined && String(rawVal).trim() !== "";
              const rawNum = hasRaw ? Number(rawVal) : NaN;
              // Tradeoff: clamp the interactive slider track to [0, 2] for fine 0.05 control even when upstream
              // nodes declare broad max caps (e.g. 100), while preserving any existing out-of-range value via minV/maxV.
              const baseMin = Number.isFinite(cw.options?.min) ? Math.max(0, cw.options.min) : 0;
              const baseMax = Number.isFinite(cw.options?.max) ? Math.min(2, cw.options.max) : 1.5;
              const rawStep = Number.isFinite(cw.options?.step) && cw.options.step > 0 ? cw.options.step : 0.05;
              const curFloat = Number.isFinite(rawNum) ? rawNum : 0.8;
              const minV = Math.min(baseMin, curFloat);
              const maxV = Math.max(baseMax, curFloat);
              const stepDecimals = String(rawStep).includes(".") ? String(rawStep).split(".")[1].length : 0;
              const valDecimals = String(curFloat).includes(".") ? String(curFloat).split(".")[1].length : 0;
              const dispDecimals = Math.min(6, Math.max(2, stepDecimals, valDecimals));
              const misaligned = Math.abs(Math.round((curFloat - minV) / rawStep) * rawStep + minV - curFloat) > 1e-6;
              const stepV = misaligned ? Number((10 ** -dispDecimals).toFixed(dispDecimals)) : rawStep;
              return `
                <div class="easy-field">
                  <div class="easy-field-head">
                    <label class="easy-lbl" for="${esc(cDomId)}">${esc(cLbl)}</label>
                    <span data-lora-readout="${esc(cKey)}" style="font:700 12px var(--mono);color:var(--y)">${curFloat.toFixed(dispDecimals)}</span>
                  </div>
                  <input type="range" id="${esc(cDomId)}" aria-label="${esc(cLbl)}" class="easy-range-slider" data-lora-slider="${esc(cKey)}" min="${minV}" max="${maxV}" step="${stepV}" value="${curFloat}">
                </div>
              `;
            }).join("")}</div>`;
          } else if (subGroup.kind === "video_trim") {
            // Tradeoff: upstream `Video Slice` accepts open-ended float seconds without the preview demo's 60s/600s cap,
            // and treats `duration = 0` as slicing to the end of the video; allow `>= 0` while rolling back negatives/blanks.
            const innerFields = subGroup.children.map((cw) => {
              const cKey = `${cw.nodeId}:${cw.widgetName}`;
              const cDomId = `easy-trim-${cKey.replace(/[^a-zA-Z0-9_-]/g, "-")}`;
              const cLbl = cleanEasyLabel(cw.label, cw);
              const reqName = String(cw.requestedName || cw.widgetName || "");
              const isStart = ["start_time", "start_index"].includes(reqName);
              const defV = isStart ? 0 : 5;
              const minAttr = Number.isFinite(cw.options?.min) ? Math.max(0, cw.options.min) : 0;
              const stepAttr = cw.options?.step || (reqName === "start_index" ? 1 : 0.5);
              return `
                <div class="easy-field">
                  <label class="easy-lbl" for="${esc(cDomId)}">${esc(cLbl)}</label>
                  <input type="number" id="${esc(cDomId)}" aria-label="${esc(cLbl)}" class="easy-input" data-trim-child="1" data-wkey="${esc(cKey)}" value="${esc(cw.value ?? defV)}" step="${stepAttr}" min="${minAttr}" ${cw.options?.max != null ? `max="${cw.options.max}"` : ""}>
                </div>
              `;
            }).join("");
            subTreeHtml = `<div class="easy-sub-tree" data-sub-of="${esc(wkey)}">${
              subGroup.children.length === 2 ? `<div class="easy-num-pair">${innerFields}</div>` : innerFields
            }</div>`;
          }
        }
        targetBucket.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <span class="easy-lbl">${esc(cleanLbl)}</span>
              <button type="button" class="easy-switch-btn" data-bool-key="${esc(wkey)}" role="switch" aria-checked="${Boolean(w.value)}">
                <span class="easy-switch-track ${w.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
              </button>
            </div>
            ${subTreeHtml}
          </div>
        `);
      } else if (isVideoDecoderWidget(w) && Array.isArray(w.options.values) && w.options.values.length > 0) {
        const items = Array.isArray(w.options.decoderItems) && w.options.decoderItems.length > 0
          ? w.options.decoderItems
          : buildVideoDecoderOptionItems(w.options.values, w.value);
        const curItem = items.find((it) => String(it.value) === String(w.value)) || items[0];
        const usePills = items.length <= 3 && items.every((it) => String(it.shortLabel || "").length <= 20);
        if (usePills) {
          const pills = items.map((it) =>
            `<button type="button" class="easy-choice-pill ${String(w.value) === String(it.value) ? "active" : ""}" data-combo-key="${esc(wkey)}" data-val="${esc(it.value)}" title="${esc(it.value)}">${esc(it.shortLabel)}</button>`
          ).join("");
          targetBucket.push(`
            <div class="easy-field">
              <div class="easy-field-head">
                <span class="easy-lbl">${esc(cleanLbl)}</span>
              </div>
              <div class="easy-pill-choices">${pills}</div>
            </div>
          `);
        } else {
          const opts = items.map((it) =>
            `<option value="${esc(it.value)}" ${String(w.value) === String(it.value) ? "selected" : ""}>${esc(it.shortLabel || it.fullLabel)}</option>`
          ).join("");
          targetBucket.push(`
            <div class="easy-field">
              <label class="easy-lbl">${esc(cleanLbl)}</label>
              <select class="easy-select" data-select-key="${esc(wkey)}" title="${esc(curItem?.value || "")}">${opts}</select>
            </div>
          `);
        }
      } else if (w.kind === "combo" && Array.isArray(w.options.values)) {
        const vals = w.options.values;
        const mapped = vals.map((v) => ({ raw: v, disp: formatComboOptionDisplay(w, v) }));
        const shortPills = mapped.length <= 7 && mapped.every((it) => it.disp.length <= 18);
        if (shortPills) {
          const pills = mapped.map((it) =>
            `<button type="button" class="easy-choice-pill ${String(w.value) === String(it.raw) ? "active" : ""}" data-combo-key="${esc(wkey)}" data-val="${esc(it.raw)}">${esc(it.disp)}</button>`
          ).join("");
          targetBucket.push(`
            <div class="easy-field">
              <span class="easy-lbl">${esc(cleanLbl)}</span>
              <div class="easy-pill-choices">${pills}</div>
            </div>
          `);
        } else {
          const opts = mapped.map((it) => `<option value="${esc(it.raw)}" ${String(w.value) === String(it.raw) ? "selected" : ""}>${esc(it.disp)}</option>`).join("");
          targetBucket.push(`
            <div class="easy-field">
              <label class="easy-lbl">${esc(cleanLbl)}</label>
              <select class="easy-select" data-select-key="${esc(wkey)}">${opts}</select>
            </div>
          `);
        }
      } else if (w.kind === "seed") {
        const locked = Boolean(st.seedLocked[wkey]);
        targetBucket.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <label class="easy-lbl">${esc(seedSequence || cleanLbl || (isZh() ? "固定画面编号" : "Seed"))}</label>
              <label class="ntf-chk-lbl" style="font-size:12px">
                <input type="checkbox" data-seed-lock="${esc(wkey)}" ${locked ? "" : "checked"}>
                <span>${isZh() ? "每次随机" : "Randomize"}</span>
              </label>
            </div>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" value="${esc(w.value ?? 1)}" ${locked ? "" : "disabled"}>
          </div>
        `);
      } else if (w.kind === "number") {
        const isFloat = !Number.isInteger(Number(w.value)) || ["denoise", "cfg", "megapixels", "strength"].includes(w.requestedName);
        targetBucket.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(cleanLbl)}</label>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" value="${esc(w.value ?? 0)}" step="${w.options.step || (isFloat ? 0.05 : 1)}" ${w.options.min != null ? `min="${w.options.min}"` : ""} ${w.options.max != null ? `max="${w.options.max}"` : ""}>
          </div>
        `);
      } else if (w.kind === "multiline") {
        const ph = isNegativePromptWidget(w)
          ? (isZh() ? "填写不希望出现在画面里的元素（可留空）…" : "Things to avoid (optional)…")
          : "";
        targetBucket.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(cleanLbl)}</label>
            <textarea class="easy-textarea" rows="2" data-text-key="${esc(wkey)}" ${ph ? `placeholder="${esc(ph)}"` : ""}>${esc(w.value ?? "")}</textarea>
          </div>
        `);
      } else {
        targetBucket.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(cleanLbl)}</label>
            <input type="text" class="easy-input" data-text-key="${esc(wkey)}" value="${esc(w.value ?? "")}">
          </div>
        `);
      }
    }

    if (hySpec) {
      const frames = st.widgets.find((w) => isFrameLengthWidget(w, true));
      htmlParts.push(hy15ModeHtml(prof, curWf, hySpec, widthW?.value, heightW?.value, frames?.value));
    }
    if (advParts.length > 0) {
      const anySeedLocked = st.widgets.some((w) => w.kind === "seed" && st.seedLocked[`${w.nodeId}:${w.widgetName}`]);
      const advSummary = isZh()
        ? `${seedSequence || (anySeedLocked ? "已固定画面编号" : "每次随机画面")} · ${st.easyAdvOpen ? "收起 ▴" : "展开微调 ▾"}`
        : `${seedSequence || (anySeedLocked ? "Fixed seed" : "Random seed")} · ${st.easyAdvOpen ? "Hide ▴" : "More ▾"}`;
      htmlParts.push(`
        <div class="easy-adv-box">
          <button type="button" class="easy-adv-toggle" id="easy-adv-toggle-btn" aria-expanded="${Boolean(st.easyAdvOpen)}">
            <span class="easy-adv-title">${isZh() ? "更多设置" : "More Settings"}</span>
            <span class="easy-adv-summary">${esc(advSummary)}</span>
          </button>
          ${st.easyAdvOpen ? `<div class="easy-adv-body">${advParts.join("")}</div>` : ""}
        </div>
      `);
    }

    formEl.innerHTML = htmlParts.join("");

    // Bind events
    const findByKey = (k) => st.widgets.find((w) => `${w.nodeId}:${w.widgetName}` === k);
    st.h3?.bind(formEl);

    if (hySpec) {
      formEl.querySelectorAll("[data-dim-clarity]").forEach((btn) => {
        btn.onclick = () => {
          const tier = btn.dataset.dimClarity;
          if (tier === hyTier) return;
          const mode = tier === "sd" ? "preview" : hy.hdMode;
          return selectEasyWorkflow(hy15Workflow(prof, hySpec.task, mode).id);
        };
      });
      formEl.querySelectorAll("[data-hy15-mode]").forEach((btn) => {
        btn.onclick = () => selectEasyWorkflow(btn.dataset.hy15Mode);
      });
      $("hy15-details-toggle").onclick = () => {
        hy.details = !hy.details;
        renderEasyControls();
        renderOnDemandFetchUi();
      };
    }

    const advToggleBtn = $("easy-adv-toggle-btn");
    if (advToggleBtn) {
      advToggleBtn.onclick = () => {
        st.easyAdvOpen = !st.easyAdvOpen;
        renderEasyControls();
      };
    }

    const mainTa = $("easy-main-prompt");
    const updateEnhHintDom = () => {
      const hEl = $("easy-enh-hint");
      if (!hEl || !mainPrompt) return;
      const txt = formatEnhancerHintText(enhancerWidget, refTagSpec, mainPrompt.value);
      hEl.textContent = txt;
      hEl.hidden = !txt;
    };
    if (mainTa && mainPrompt) {
      let composing = false;
      mainTa.addEventListener("compositionstart", () => { composing = true; });
      mainTa.addEventListener("compositionend", () => {
        composing = false;
        setWidgetVal(mainPrompt, mainTa.value, false, true);
        updateEnhHintDom();
      });
      mainTa.oninput = () => {
        mainPrompt.value = mainTa.value;
        const mobInput = $("easy-mobile-prompt");
        if (mobInput) mobInput.value = mainTa.value;
        if (!composing) {
          setWidgetVal(mainPrompt, mainTa.value, false, true);
        }
        updateEnhHintDom();
      };
    }

    formEl.querySelectorAll("[data-insert-ref-tag]").forEach((btn) => {
      btn.onclick = () => {
        if (!mainTa || !mainPrompt) return;
        const tag = btn.dataset.insertRefTag || "";
        if (!tag) return;
        const start = typeof mainTa.selectionStart === "number" ? mainTa.selectionStart : mainTa.value.length;
        const end = typeof mainTa.selectionEnd === "number" ? mainTa.selectionEnd : mainTa.value.length;
        const before = mainTa.value.slice(0, start);
        const after = mainTa.value.slice(end);
        const padLeft = before && !/\s$/.test(before) ? " " : "";
        const padRight = after && !/^\s/.test(after) ? " " : "";
        const nextVal = `${before}${padLeft}${tag}${padRight}${after}`;
        mainTa.value = nextVal;
        setWidgetVal(mainPrompt, nextVal, false);
        updateEnhHintDom();
        mainTa.focus();
        const caret = (before + padLeft + tag + padRight).length;
        try { mainTa.setSelectionRange(caret, caret); } catch (_) { /* ignore */ }
      };
    });

    const enhBtn = $("easy-enh-btn");
    if (enhBtn && enhancerWidget) {
      enhBtn.onclick = () => {
        setWidgetVal(enhancerWidget, !enhancerWidget.value, true);
        syncMobileQuickBar();
      };
    }

    const addRefBtn = $("easy-add-ref-btn");
    if (addRefBtn) {
      addRefBtn.onclick = () => {
        st.openAssetSlotIdx = -1;
        st.mobilePickerSlotIdx = -1;
        st.h3?.addSlot?.();
      };
    }

    formEl.querySelectorAll("[data-clear-ref]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const idx = Number(btn.dataset.clearRef);
        const mw = mediaWidgets[idx];
        if (!mw) return;
        const wkey = `${mw.nodeId}:${mw.widgetName}`;
        if (hy) hy.imageRequest = null;
        const collapses = Boolean(st.h3?.canCollapseSlot?.(mw));
        if (collapses ? st.openAssetSlotIdx >= 0 : st.openAssetSlotIdx === idx) st.openAssetSlotIdx = -1;
        if (collapses ? st.mobilePickerSlotIdx >= 0 : st.mobilePickerSlotIdx === idx) st.mobilePickerSlotIdx = -1;
        if (!st.missingReqSlotKey || st.missingReqSlotKey === wkey) {
          st.easyFormWarn = "";
          st.missingReqSlotKey = "";
        }
        if (st.h3?.removeSlot?.(mw, clearSlotUploadedThumb)) return;
        clearSlotUploadedThumb(wkey);
        if (mw.kind === "audio") stopEasyAudio();
        setWidgetVal(mw, "", true);
        if (hy) renderOnDemandFetchUi();
      };
    });

    if (audioSpec) {
      const commitStart = (sec, play) => {
        const total = audioClip?.state === "ready" ? audioClip.duration : Infinity;
        const maxStart = Math.max(0, Math.floor(total - segLen));
        const s = Math.max(0, Math.min(maxStart, Math.round(sec)));
        writeAudioSegment(audioSpec, s, segLen, false);
        return s;
      };
      formEl.querySelectorAll("[data-seg-len]").forEach((pill) => {
        pill.onclick = () => {
          stopEasyAudio();
          writeAudioSegment(audioSpec, segStart, Number(pill.dataset.segLen) || 5, true);
        };
      });
      formEl.querySelectorAll("[data-seg-start]").forEach((inp) => {
        inp.onchange = () => {
          stopEasyAudio();
          commitStart(Number(inp.value) || 0);
          renderEasyControls();
        };
      });
      const wave = $("easy-audio-wave");
      const sel = $("easy-audio-sel");
      const canvas = $("easy-audio-canvas");
      if (audioClip?.state === "ready" && wave && sel && canvas) {
        const total = audioClip.duration;
        let liveStart = segStart;
        const paint = () => {
          sel.style.left = `${(liveStart / total) * 100}%`;
          const rng = $("easy-audio-range");
          if (rng) rng.textContent = `${fmtClock(liveStart)} – ${fmtClock(liveStart + segLen)}`;
          drawEasyWave(canvas, audioClip.peaks, total, liveStart, segLen);
        };
        const finish = () => {
          liveStart = commitStart(liveStart);
          paint();
          const adv = formEl.querySelector("[data-seg-start]");
          if (adv) adv.value = String(liveStart);
          playEasyAudio(audioClip, liveStart, liveStart + segLen, true);
        };
        paint();
        syncEasyAudioHead();
        let drag = null;
        let lastScrub = 0;
        sel.onpointerdown = (e) => {
          e.stopPropagation();
          drag = { x: e.clientX, s0: liveStart };
          sel.classList.add("drag");
          try { sel.setPointerCapture(e.pointerId); } catch (_) { /* ignore */ }
          playEasyAudio(audioClip, liveStart, liveStart + 0.18, false);
        };
        sel.onpointermove = (e) => {
          if (!drag) return;
          const w = wave.clientWidth || 1;
          const next = Math.max(0, Math.min(Math.max(0, total - segLen), drag.s0 + ((e.clientX - drag.x) / w) * total));
          if (Math.abs(next - liveStart) < 0.01) return;
          liveStart = next;
          paint();
          const now = performance.now();
          if (now - lastScrub >= 90) {
            lastScrub = now;
            playEasyAudio(audioClip, liveStart, liveStart + 0.18, false);
          }
        };
        const endDrag = () => {
          if (!drag) return;
          drag = null;
          sel.classList.remove("drag");
          finish();
        };
        sel.onpointerup = endDrag;
        sel.onpointercancel = endDrag;
        wave.onpointerdown = (e) => {
          if (e.target === sel) return;
          const r = wave.getBoundingClientRect();
          liveStart = ((e.clientX - r.left) / (r.width || 1)) * total - segLen / 2;
          finish();
        };
        const playBtn = $("easy-audio-play");
        if (playBtn) {
          playBtn.onclick = () => {
            if (easyPlayer.src && easyPlayer.showHead) stopEasyAudio();
            else playEasyAudio(audioClip, liveStart, liveStart + segLen, true);
          };
        }
      }
    }

    formEl.querySelectorAll("[data-ref-idx]").forEach((card) => {
      const idx = Number(card.dataset.refIdx);
      const mw = mediaWidgets[idx];
      if (!mw) return;
      card.onclick = (e) => {
        if (e.target.closest("button, input")) return;
        toggleAssetPickerForSlot(idx);
      };
      card.ondragover = (e) => {
        e.preventDefault();
        card.classList.add("drag-over");
      };
      card.ondragleave = () => card.classList.remove("drag-over");
      card.ondrop = async (e) => {
        e.preventDefault();
        card.classList.remove("drag-over");
        const f = e.dataTransfer?.files?.[0];
        if (f) await handleDirectFileUploadForSlot(mw, f);
      };
    });

    formEl.querySelectorAll("[data-open-library]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        toggleAssetPickerForSlot(Number(btn.dataset.openLibrary));
      };
    });

    if (st.openAssetSlotIdx >= 0 && desktopPopoversMap.has(st.openAssetSlotIdx)) {
      bindAssetLibraryEvents(formEl, mediaWidgets, st.openAssetSlotIdx, desktopPopoversMap.get(st.openAssetSlotIdx));
    } else {
      bindSlotFileInputs(formEl, mediaWidgets);
    }

    if (widthW && heightW) {
      const alignStep = hySpec ? 16 : Math.max(16, Number(widthW.options?.step) || 16, Number(heightW.options?.step) || 16);
      const applyDimPreset = (nextRatio, nextTier) => {
        const wfKey = curWf?.id || st.activeWorkflowId || "";
        if (hySpec) {
          hy.ratio = nextRatio;
          hy.custom = {};
        }
        if (nextRatio === "ref") {
          st.dimFollowRef[wfKey] = true;
          renderEasyControls();
          return;
        }
        if (nextRatio) st.dimFollowRef[wfKey] = false;
        const curW = Number(widthW.value ?? (isVideoWf ? 832 : 1024));
        const curH = Number(heightW.value ?? (isVideoWf ? 480 : 1024));
        const det = detectRatioAndClarity(curW, curH, isVideoWf, alignStep);
        const tiers = getDimensionClarityTiers(isVideoWf, alignStep, hySpec);
        const tId = hySpec ? (hySpec.resolution === "480p" ? "sd" : "hd")
          : nextTier || det.matchedTier || det.fallbackTier || tiers[0].id;
        const tierObj = tiers.find((t) => t.id === tId) || tiers[0];
        const refSlot = mediaWidgets.find((m) => m.kind === "image") || null;
        const followNow = !nextRatio && refSlot && !otherWidgets.some(isCustomSizeSwitchWidget) && st.dimFollowRef[wfKey] !== false;
        const refDims = followNow ? getRefImageDims(refSlot) : null;
        let pair;
        if (refDims) {
          pair = computeRefFollowDims(refDims, tierObj, alignStep, widthW, heightW, Boolean(hySpec));
        } else {
          const rId = nextRatio || det.matchedRatio || det.fallbackRatio || "16:9";
          pair = tierObj.dims[rId] || tierObj.dims["1:1"];
        }
        const wNext = snapDimToStep(pair[0], alignStep, widthW.options.min ?? 64, widthW.options.max ?? 8192);
        const hNext = snapDimToStep(pair[1], alignStep, heightW.options.min ?? 64, heightW.options.max ?? 8192);
        setWidgetVal(widthW, wNext, false);
        setWidgetVal(heightW, hNext, true);
      };
      formEl.querySelectorAll("[data-dim-ratio]").forEach((btn) => {
        btn.onclick = () => applyDimPreset(btn.dataset.dimRatio, "");
      });
      if (!hySpec) formEl.querySelectorAll("[data-dim-clarity]").forEach((btn) => {
        btn.onclick = () => applyDimPreset("", btn.dataset.dimClarity);
      });
    }

    formEl.querySelectorAll("[data-dur-key]").forEach((pill) => {
      pill.onclick = () => {
        const w = findByKey(pill.dataset.durKey);
        if (!w) return;
        const sec = Number(pill.dataset.durSec);
        if (!Number.isFinite(sec)) return;
        if (pill.dataset.durFrames === "1") {
          const fps = Number(pill.dataset.durFps) || 24;
          setWidgetVal(w, hySpec ? Math.round(sec * fps / 4) * 4 + 1 : secondsToAlignedFrames(sec, fps), true);
        } else {
          setWidgetVal(w, sec, true);
        }
      };
    });

    formEl.querySelectorAll("[data-unit-pill]").forEach((pill) => {
      pill.onclick = () => {
        const w = findByKey(pill.dataset.unitPill);
        if (!w) return;
        const v = Number(pill.dataset.unitVal);
        if (Number.isFinite(v)) setWidgetVal(w, v, true);
      };
    });

    formEl.querySelectorAll("[data-unit-slider]").forEach((rng) => {
      rng.oninput = () => {
        const w = findByKey(rng.dataset.unitSlider);
        if (!w) return;
        const pct = Number(rng.value);
        if (!Number.isFinite(pct)) return;
        const v = Number((pct / 100).toFixed(2));
        const k = cssEsc(rng.dataset.unitSlider);
        const ro = formEl.querySelector(`[data-unit-readout="${k}"]`);
        if (ro) ro.textContent = `${pct}%`;
        formEl.querySelectorAll(`[data-unit-pill="${k}"]`).forEach((p) => {
          p.classList.toggle("active", Math.abs(v - Number(p.dataset.unitVal)) <= 0.08);
        });
        setWidgetVal(w, v, false);
      };
    });

    formEl.querySelectorAll("[data-lora-slider]").forEach((rng) => {
      const syncLoraSlider = () => {
        const w = findByKey(rng.dataset.loraSlider);
        if (!w) return;
        const v = Number(rng.value);
        if (!Number.isFinite(v)) return;
        const stepStr = String(rng.step || "0.05");
        const dec = Math.min(6, Math.max(2, stepStr.includes(".") ? stepStr.split(".")[1].length : 2));
        const nextVal = Number(v.toFixed(dec));
        const fmtTxt = nextVal.toFixed(dec);
        const k = cssEsc(rng.dataset.loraSlider);
        const ro = formEl.querySelector(`[data-lora-readout="${k}"]`);
        if (w.value === nextVal && (!ro || ro.textContent === fmtTxt)) return;
        if (ro) ro.textContent = fmtTxt;
        setWidgetVal(w, nextVal, false);
      };
      rng.oninput = syncLoraSlider;
      rng.onchange = syncLoraSlider;
    });

    formEl.querySelectorAll("[data-mp-key]").forEach((pill) => {
      pill.onclick = () => {
        const w = findByKey(pill.dataset.mpKey);
        if (!w) return;
        const n = Number(pill.dataset.mpVal);
        if (!Number.isNaN(n)) setWidgetVal(w, n, true);
      };
    });

    formEl.querySelectorAll("[data-bool-key]").forEach((btn) => {
      btn.onclick = () => {
        const w = findByKey(btn.dataset.boolKey);
        if (w) setWidgetVal(w, !w.value, true);
      };
    });

    formEl.querySelectorAll("[data-bool-set-key]").forEach((btn) => {
      btn.onclick = () => {
        const w = findByKey(btn.dataset.boolSetKey);
        if (w) setWidgetVal(w, btn.dataset.boolVal === "1", true);
      };
    });

    formEl.querySelectorAll("[data-combo-key]").forEach((pill) => {
      pill.onclick = () => {
        const w = findByKey(pill.dataset.comboKey);
        if (w) setWidgetVal(w, pill.dataset.val, true);
      };
    });

    formEl.querySelectorAll("[data-select-key]").forEach((sel) => {
      sel.onchange = () => {
        const w = findByKey(sel.dataset.selectKey);
        if (w) setWidgetVal(w, sel.value, isVideoDecoderWidget(w) || sel.dataset.selectKey.endsWith(":stage_1"));
      };
    });

    formEl.querySelectorAll("[data-seed-lock]").forEach((chk) => {
      chk.onchange = () => {
        st.seedLocked[chk.dataset.seedLock] = !chk.checked;
        if (st.h3) {
          st.h3.setSeedMode(chk.checked ? "randomize" : "fixed");
          const bridge = getBridge();
          if (st.h3.canWrite(bridge, curWf.id)) {
            bridge.writeWidgetValue(findByKey(chk.dataset.seedLock).nodeId, "control_after_generate", st.h3.seedMode);
          }
        }
        if (hySpec) {
          hy.seedMode = chk.checked ? "randomize" : "fixed";
          const bridge = getBridge();
          if (hy15CanWrite(bridge, curWf.id)) {
            bridge.writeWidgetValue(findByKey(chk.dataset.seedLock).nodeId, "control_after_generate", hy.seedMode);
          }
        }
        renderEasyControls();
      };
    });

    formEl.querySelectorAll("[data-wkey]").forEach((inp) => {
      const syncMpUi = (rawVal) => {
        if (String(rawVal ?? "").trim() === "") return;
        const k = cssEsc(inp.dataset.wkey);
        const n = Number(rawVal);
        if (!Number.isFinite(n)) return;
        const ro = formEl.querySelector(`[data-mp-readout="${k}"]`);
        if (ro) ro.textContent = `${n} MP`;
        formEl.querySelectorAll(`[data-mp-key="${k}"]`).forEach((p) => {
          p.classList.toggle("active", Math.abs(n - Number(p.dataset.mpVal)) < 0.04);
        });
        const warnEl = formEl.querySelector(`[data-mp-warn="${k}"]`);
        if (warnEl) warnEl.hidden = !(n > 1.05);
      };
      if (inp.dataset.videoMp || formEl.querySelector(`[data-mp-readout="${cssEsc(inp.dataset.wkey)}"]`)) {
        inp.addEventListener("input", () => syncMpUi(inp.value));
      }
      inp.onchange = () => {
        const w = findByKey(inp.dataset.wkey);
        if (!w) return;
        const rawTrim = String(inp.value ?? "").trim();
        const n = Number(inp.value);
        const minAttr = inp.min !== "" && inp.min != null ? Number(inp.min) : -Infinity;
        const maxAttr = inp.max !== "" && inp.max != null ? Number(inp.max) : Infinity;
        const outOfRange = (Number.isFinite(minAttr) && n < minAttr - 1e-9) || (Number.isFinite(maxAttr) && n > maxAttr + 1e-9);
        const isTrimChild = inp.dataset.trimChild === "1";
        const isStartIdx = isTrimChild && String(w.requestedName || w.widgetName || "") === "start_index";
        const invalidVal = rawTrim === "" || !Number.isFinite(n) || outOfRange ||
          (isStartIdx && !Number.isInteger(n)) ||
          (!isTrimChild && inp.checkValidity && !inp.checkValidity());
        if ((hySpec || st.h3 || isTrimChild) && invalidVal) {
          inp.value = String(w.value ?? "");
          if (!isTrimChild) syncMpUi(w.value);
          return;
        }
        // Tradeoff note: plain workflows enforce declared min/max bounds (outOfRange) while omitting
        // browser stepMismatch (checkValidity) so coarse upstream widget step hints never block valid decimals.
        if (rawTrim === "" || !Number.isFinite(n) || outOfRange) {
          inp.value = String(w.value ?? "");
          syncMpUi(w.value);
          return;
        }
        syncMpUi(n);
        if (inp.dataset.dimCustom === "1") {
          st.dimFollowRef[curWf?.id || st.activeWorkflowId || ""] = false;
          if (hySpec) {
            hy.custom[hySpec.resolution] = [w === widthW ? n : widthW.value, w === heightW ? n : heightW.value];
          }
        }
        setWidgetVal(w, n, inp.dataset.rerenderChange === "1");
      };
    });

    formEl.querySelectorAll("[data-text-key]").forEach((inp) => {
      let composing = false;
      inp.addEventListener("compositionstart", () => { composing = true; });
      inp.addEventListener("compositionend", () => {
        composing = false;
        const w = findByKey(inp.dataset.textKey);
        if (w) setWidgetVal(w, inp.value, false, true);
      });
      inp.oninput = () => {
        const w = findByKey(inp.dataset.textKey);
        if (!w) return;
        w.value = inp.value;
        if (!composing) setWidgetVal(w, inp.value, false, true);
      };
    });

    syncMobileQuickBar();
  }

  function setSlotUploadedThumb(wkey, nextUrl) {
    if (!wkey) return;
    const prevUrl = st.uploadedThumbs[wkey];
    if (prevUrl && prevUrl !== nextUrl && typeof prevUrl === "string" && prevUrl.startsWith("blob:")) {
      try { URL.revokeObjectURL(prevUrl); } catch (_) { /* ignore */ }
    }
    if (nextUrl) {
      st.uploadedThumbs[wkey] = nextUrl;
    } else {
      delete st.uploadedThumbs[wkey];
    }
  }

  function clearSlotUploadedThumb(wkey) {
    setSlotUploadedThumb(wkey, "");
  }

  function revokeUploadedThumbBlobs() {
    for (const u of Object.values(st.uploadedThumbs || {})) {
      if (typeof u === "string" && u.startsWith("blob:")) {
        try { URL.revokeObjectURL(u); } catch (_) { /* ignore */ }
      }
    }
    st.uploadedThumbs = {};
  }

  async function handleDirectFileUploadForSlot(mw, file) {
    if (!mw || !file) return;
    if (st.h3) return st.h3.selectMedia(mw, { file });
    if (st.hy15) return setHy15Reference(mw, { file });
    const wkey = `${mw.nodeId}:${mw.widgetName}`;
    const project = currentActiveProjectId(), workflow = st.activeWorkflowId, previous = mw.value;
    const request = uploadFileToComfy(file, false).then(name => ({name}));
    mw._assetWorkflow = workflow;
    mw._assetRequest = request;
    const current = () => mw._assetRequest === request && project === currentActiveProjectId() &&
      workflow === st.activeWorkflowId && st.widgets.includes(mw) && mw.value === previous;
    try {
      const {name: uploadedName} = await request;
      if (!current()) return;
      const localUrl = URL.createObjectURL(file);
      setSlotUploadedThumb(wkey, localUrl);
      st.openAssetSlotIdx = -1;
      st.mobilePickerSlotIdx = -1;
      if ("easyFormWarn" in st) st.easyFormWarn = "";
      if ("missingReqSlotKey" in st) st.missingReqSlotKey = "";
      setWidgetVal(mw, uploadedName, true);
      refreshAssetLibrary();
    } catch (err) {
      if (current()) alert(err.message);
    } finally {
      if (mw._assetRequest === request) delete mw._assetRequest;
    }
  }

  function toggleAssetPickerForSlot(idx) {
    // On phones the picker is a child view. Its own Back button returns to the form.
    if (isMobileViewport()) {
      st.mobilePickerSlotIdx = idx;
      st.openAssetSlotIdx = -1;
    } else {
      st.openAssetSlotIdx = st.openAssetSlotIdx === idx ? -1 : idx;
      st.mobilePickerSlotIdx = -1;
    }
    refreshAssetLibrary();
    renderEasyControls();
  }

  function syncAssetPickerViewport() {
    const mobile = isMobileViewport();
    if ((!mobile && st.mobilePickerSlotIdx >= 0) || (mobile && st.openAssetSlotIdx >= 0)) {
      if (!mobile) st.mobilePickerSlotIdx = -1;
      else st.openAssetSlotIdx = -1;
      const s = currentStatus();
      if (s?.state === "ready" && !s?.private_task_gate?.locked && st.mode === "easy") {
        renderEasyControls();
      }
    }
  }

  function bindSlotFileInputs(container, mediaWidgets) {
    container.querySelectorAll("[data-trigger-upload]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const idx = Number(btn.dataset.triggerUpload);
        const inp = container.querySelector(`[data-ref-file="${idx}"]`);
        if (inp) inp.click();
      };
    });
    container.querySelectorAll("[data-ref-file]").forEach((fileInp) => {
      const idx = Number(fileInp.dataset.refFile);
      const mw = mediaWidgets[idx];
      if (!mw) return;
      fileInp.onchange = async () => {
        const f = fileInp.files && fileInp.files[0];
        if (f) await handleDirectFileUploadForSlot(mw, f);
      };
    });
  }

  function bindAssetLibraryEvents(container, mediaWidgets, slotIdx, filteredItems) {
    bindSlotFileInputs(container, mediaWidgets);
    const mw = mediaWidgets[slotIdx];
    const backBtn = container.querySelector("#easy-mob-picker-back");
    if (backBtn) {
      backBtn.onclick = () => {
        st.mobilePickerSlotIdx = -1;
        renderEasyControls();
      };
    }
    container.querySelectorAll("[data-close-asset-pop]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        st.openAssetSlotIdx = -1;
        renderEasyControls();
      };
    });
    container.querySelectorAll("[data-asset-filter]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        st.assetFilterSrc = b.dataset.assetFilter;
        renderEasyControls();
      };
    });
    container.querySelectorAll("[data-pick-slot]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const item = filteredItems[Number(b.dataset.pickIdx)];
        if (!item || !mw) return;
        if (st.h3) return st.h3.selectMedia(mw, { asset: item });
        if (st.hy15) return setHy15Reference(mw, { asset: item });
        if (item.src === "comfy") {
          clearSlotUploadedThumb(`${mw.nodeId}:${mw.widgetName}`);
          st.openAssetSlotIdx = -1;
          st.mobilePickerSlotIdx = -1;
          st.easyFormWarn = "";
          st.missingReqSlotKey = "";
          setWidgetVal(mw, item.filename, true);
        } else {
          applyArchivedAssetToWidget(mw, item);
        }
      };
    });
    const searchInp = container.querySelector("#easy-asset-search-inp");
    if (searchInp) {
      searchInp.oninput = () => {
        st.assetSearchQuery = searchInp.value;
        const pos = searchInp.selectionStart || 0;
        renderEasyControls();
        const nextInp = $("easy-asset-search-inp");
        if (nextInp) {
          nextInp.focus();
          try { nextInp.setSelectionRange(pos, pos); } catch (_) { /* ignore */ }
        }
      };
    }
  }

  function syncMobileQuickBar() {
    const mainPrompt = st.widgets.find(isPrimaryPromptWidget);
    const enhancerWidget = st.widgets.find(isEnhancerWidget);
    const mobInput = $("easy-mobile-prompt");
    if (mobInput) {
      mobInput.value = mainPrompt ? String(mainPrompt.value ?? "") : "";
      mobInput.placeholder = isZh() ? "点击编辑提示词与参数…" : "Tap to edit prompt & params…";
    }
    const mobEnhWrap = $("easy-mobile-enh-wrap");
    if (mobEnhWrap) {
      if (enhancerWidget) {
        mobEnhWrap.innerHTML = `
          <button type="button" class="easy-switch-btn" id="easy-mob-enh-btn">
            <span>${isZh() ? "自动润色" : "Auto-Polish"}</span>
            <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
          </button>
        `;
        const b = $("easy-mob-enh-btn");
        if (b) {
          b.onclick = () => {
            setWidgetVal(enhancerWidget, !enhancerWidget.value, true);
            syncMobileQuickBar();
            if (st.h3 && enhancerWidget.value) {
              st.mobileDrawerOpen = true;
              $("easy-studio")?.classList.add("drawer-open");
              $("h3-enhancement")?.scrollIntoView({ block: "nearest" });
            }
          };
        }
      } else {
        mobEnhWrap.innerHTML = "";
      }
    }
  }

  async function runEasyGeneration() {
    // Downloads have their own progress and disabled buttons. Only the
    // on-demand action needs to work before initial editing is enabled.
    if (st.submitting || currentWorkflowError() || isWorkflowLoading() || emptyEditorReady(getBridge())) return;
    const picking = st.widgets.filter(w => w._assetRequest);
    if (picking.length) {
      // Do not submit the old picture while the last selected one is being staged.
      st.submitting = true;
      try {
        const staged = await Promise.all(picking.map(w => w._assetRequest));
        if (picking.some((w,i) => !st.widgets.includes(w) || w._assetRequest || w.value !== staged[i]?.name)) return;
      } catch (_) {
        return; // The picker already displayed the staging error.
      } finally {
        st.submitting = false;
      }
    }
    const sNow = currentStatus();
    if (sNow?.shutdown?.restricted) return;
    const fetchingList = sNow?.models?.fetching || [];
    const onDemandList = sNow?.models?.on_demand || [];
    if (st.activeWorkflowId && fetchingList.includes(st.activeWorkflowId)) {
      if (typeof window.showToast === "function") {
        window.showToast(isZh() ? "该工作流所需补充模型正在下载中，完成后将自动解锁" : "Required models for this workflow are still downloading.");
      }
      return;
    }
    if (st.activeWorkflowId && onDemandList.includes(st.activeWorkflowId)) {
      await triggerOnDemandFetch(st.activeWorkflowId);
      return;
    }
    flushPendingBridgeWrites(true);
    // Re-render once so a reference-image size probe that finished while typing is applied before submit.
    if (st.mode === "easy") renderEasyControls();
    const profPre = activeProfileObj();
    const curWfPre = profPre?.workflows?.find((w) => w.id === st.activeWorkflowId) || profPre?.workflows?.[0] || null;
    const h = st.hy15;
    const h3 = st.h3;
    const bridge = getBridge();
    const project = currentActiveProjectId();
    const isCurrentWorkflow = () => h3 ? h3 === st.h3 && Boolean(curWfPre?.id) && h3.canWrite(bridge, curWfPre.id)
      : h ? h === st.hy15 && Boolean(curWfPre?.id) && hy15CanWrite(bridge, curWfPre.id) && bridge === getBridge()
      : bridge === getBridge() && bridge?.isReady() && !st.plainLoading && !st.plainError &&
        project === currentActiveProjectId() && Boolean(curWfPre?.id) && st.activeWorkflowId === curWfPre.id &&
        bridge.getActiveWorkflowId() === curWfPre.id;
    if (h3 && (!isCurrentWorkflow() || h3.issue())) {
      renderOnDemandFetchUi();
      window.showToast?.(h3.issue());
      return;
    }
    if (h && (!isCurrentWorkflow() || (h.imageRequest && h.spec.task === "i2v"))) {
      renderOnDemandFetchUi();
      return;
    }
    const mediaWidgetsPre = st.widgets.filter(isMediaWidget);
    for (let i = 0; i < mediaWidgetsPre.length; i += 1) {
      const mw = mediaWidgetsPre[i];
      if (!String(mw.value || "").trim() && !isOptionalMediaSlot(profPre, curWfPre, mediaWidgetsPre, mw)) {
        const slotTitle = getSlotDisplayTitle(mw, mediaWidgetsPre, i, false);
        st.missingReqSlotKey = `${mw.nodeId}:${mw.widgetName}`;
        st.easyFormWarn = isZh()
          ? `请先选择「${slotTitle}」后再运行`
          : `Please select "${slotTitle}" before running.`;
        renderEasyControls();
        if (typeof window.showToast === "function") window.showToast(st.easyFormWarn);
        return;
      }
    }
    const prompt = st.widgets.find(isPrimaryPromptWidget);
    const enhancingVideo = h3?.video() && st.widgets.find(isEnhancerWidget)?.value;
    if ((h || enhancingVideo) && prompt && !String(prompt.value || "").trim()) {
      st.easyFormWarn = isZh() ? "请先填写提示词，视频尚未生成。" : "Enter a prompt before generating the video.";
      syncEasyFormWarnBanner();
      window.showToast?.(st.easyFormWarn);
      return;
    }
    if (st.easyFormWarn || st.missingReqSlotKey) {
      st.easyFormWarn = "";
      st.missingReqSlotKey = "";
      syncEasyFormWarnBanner();
    }

    if (!isCurrentWorkflow()) {
      window.showToast?.(isZh() ? "工作流尚未准备好，未开始生成。" : "Waiting for the workflow. Nothing was submitted.");
      return;
    }
    st.submitting = true;
    const runBtn = $("easy-run-btn");
    const mobRun = $("easy-mobile-run");
    if (runBtn) { runBtn.disabled = true; runBtn.textContent = isZh() ? "提交中…" : "Queueing…"; }
    if (mobRun) { mobRun.disabled = true; mobRun.textContent = "…"; }
    try {
      const prof = activeProfileObj();
      const curWf = prof?.workflows?.find((w) => w.id === st.activeWorkflowId) || prof?.workflows?.[0] || null;
      const mediaWidgets = st.widgets.filter(isMediaWidget);
      const enhancerWidget = st.widgets.find(isEnhancerWidget) || null;
      const mainPrompt = st.widgets.find(isPrimaryPromptWidget) || null;
      const refTagSpec = resolveReferenceTagSpec(prof, curWf, mediaWidgets);
      const bypassNodeIds = mediaWidgets
        .filter((mw) => !String(mw.value || "").trim() && isOptionalMediaSlot(prof, curWf, mediaWidgets, mw))
        .map((mw) => mw.nodeId);
      const bypassNodeSet = new Set(bypassNodeIds.map((x) => String(x)));

      const seedTargets = st.widgets
        .filter((w) => w.kind === "seed" && !st.seedLocked[`${w.nodeId}:${w.widgetName}`])
        .map((w) => ({ nodeId: w.nodeId, widgetName: w.widgetName }));
      const unlockedSeedKeys = new Set(seedTargets.map((t) => `${t.nodeId}:${t.widgetName}`));

      const widgetValues = [];
      let sequencedSeed;
      for (const w of st.widgets) {
        const wkey = `${w.nodeId}:${w.widgetName}`;
        if (w.kind === "seed" && unlockedSeedKeys.has(wkey)) continue;
        const seedMode = (h || h3)?.seedMode;
        if (w.kind === "seed" && (seedMode === "increment" || seedMode === "decrement")) {
          sequencedSeed = { nodeId: w.nodeId, widgetName: w.widgetName, mode: seedMode };
          continue;
        }
        if (isMediaWidget(w) && bypassNodeSet.has(String(w.nodeId))) continue;
        let effectiveVal = w.value;
        let restoreVal;
        if (
          w === mainPrompt &&
          refTagSpec &&
          refTagSpec.autoBindOnEnhancerOff &&
          enhancerWidget &&
          !enhancerWidget.value
        ) {
          const rawTxt = String(w.value ?? "");
          if (rawTxt.trim() && !refTagSpec.hasTagRegex.test(rawTxt)) {
            effectiveVal = refTagSpec.formatAutoBound(rawTxt);
            restoreVal = rawTxt;
          }
        }
        widgetValues.push({
          nodeId: w.nodeId,
          widgetName: w.widgetName,
          requestedName: w.requestedName || w.widgetName,
          kind: w.kind,
          value: effectiveVal,
          restoreValue: restoreVal,
        });
      }

      const isEnhOff = Boolean(enhancerWidget && !enhancerWidget.value);
      const res = await bridge.compileAndSubmit({
        isCurrentWorkflow, sequencedSeed,
        widgetValues,
        bypassNodeIds,
        disableEnhancer: isEnhOff,
        randomizeSeeds: seedTargets.length > 0,
        randomizeEnhancerSeed: !isEnhOff,
        seedTargets,
      });
      if (!isCurrentWorkflow()) return;
      h3?.submitted(res?.compiled_prompt?.["115"]?.inputs?.aspect_ratio);
      if (res?.compiled_prompt && typeof res.compiled_prompt === "object") {
        const plan = buildPipelinePlanFromPrompt(res.compiled_prompt, {
          disableEnhancer: isEnhOff,
          profileId: prof?.id || "",
          workflowId: curWf?.id || st.activeWorkflowId || "",
          projectId: currentActiveProjectId(),
        });
        cacheJobPipelinePlan([res.job_id, res.prompt_id], plan);
      }
      if (Array.isArray(res?.applied_seeds) && res.applied_seeds.length > 0) {
        for (const s of res.applied_seeds) {
          const targetW = st.widgets.find(
            (w) => String(w.nodeId) === String(s.nodeId) && (w.widgetName === s.widgetName || w.requestedName === s.widgetName)
          );
          if (targetW) {
            if (h) h.values.seed = s.value;
            if (h3) h3.remember(targetW, s.value);
            targetW.value = s.value;
            const inp = document.querySelector(`[data-wkey="${targetW.nodeId}:${targetW.widgetName}"]`);
            if (inp) inp.value = String(s.value);
          }
        }
      }
      st.mobileDrawerOpen = false;
      st.mobilePickerSlotIdx = -1;
      st.openAssetSlotIdx = -1;
      const studioEl = $("easy-studio");
      if (studioEl) studioEl.classList.remove("drawer-open");
      if (res?.job_id || res?.prompt_id) st.selectedJobId = res.job_id || res.prompt_id;
      await refreshEasyJobs();
    } catch (err) {
      if (project !== currentActiveProjectId()) return;
      if (/已锁定|locked/i.test(err?.message || "") && window.kitProjects?.handleLockedError) {
        window.kitProjects.handleLockedError(project);
      } else {
        alert(err.message);
      }
    } finally {
      st.submitting = false;
      // Tradeoff note: intentionally restore default button label without extra state locking;
      // runEasyGeneration() guards fetching/on_demand on click and syncEasyRunButtonStatus() restores error/loading disablement.
      if (runBtn) { runBtn.disabled = false; runBtn.textContent = isZh() ? "运行" : "Run"; }
      if (mobRun) { mobRun.disabled = false; mobRun.textContent = isZh() ? "运行" : "Run"; }
      const curModels = currentStatus()?.models;
      if (
        typeof renderOnDemandFetchUi === "function" &&
        (st.hy15 || st.h3 || currentStatus()?.shutdown?.restricted ||
          curModels?.on_demand?.includes(st.activeWorkflowId) ||
          curModels?.fetching?.includes(st.activeWorkflowId))
      ) {
        renderOnDemandFetchUi();
      }
      if (typeof syncEasyRunButtonStatus === "function") syncEasyRunButtonStatus();
    }
  }

  // ── Easy Mode: Hero Preview Stage + Horizontal Output History Filmstrip ──
  async function refreshEasyJobs(invalidate = false, passive = false) {
    const projId = currentActiveProjectId();
    const reqSeq = (st._jobsReqSeq || 0) + 1;
    st._jobsReqSeq = reqSeq;
    try {
      const activePid = currentStatus()?.profile || "";
      const params = new URLSearchParams({ limit: "40", project_id: projId });
      if (passive) params.set("progress_sync", "1");
      if (activePid) params.set("profile", activePid);
      const res = await gateApi(`/_gate/jobs?${params.toString()}`);
      if (reqSeq !== st._jobsReqSeq || projId !== currentActiveProjectId() || currentStatus()?.private_task_gate?.locked) return;
      // A truncated response is not evidence of an empty queue.
      if (!Array.isArray(res.jobs)) throw new Error("Incomplete job list");
      st.jobs = res.jobs;
      st._missedJobUpdate = false;
      renderStageAndFilmstrip(false, passive);
    } catch (err) {
      if (reqSeq !== st._jobsReqSeq || projId !== currentActiveProjectId() || currentStatus()?.private_task_gate?.locked) return;
      if (err && [403, 404, 423].includes(err.status)) {
        st._missedJobUpdate = false;
        st.jobs = [];
        st.selectedJobId = "";
        st._filmstripSig = "";
        renderStageAndFilmstrip();
        window.kitProjects?.refreshProjects?.();
      } else if (invalidate) {
        // A hidden project's notification doesn't invalidate unrelated history.
        st._initialJobsFetched = false;
        window.showToast?.(isZh() ? "作品列表加载失败，请刷新。" : "Refresh to reload the media list.");
      } else {
        st._missedJobUpdate = true;
      }
    }
  }

  function isVideoMimeOrName(mime, fname) {
    return /^video\//i.test(mime || "") || /\.(mp4|webm|mov|mkv|avi|m4v)$/i.test(fname || "");
  }

  function canContinueVideo() {
    const s = currentStatus();
    return s?.state === "ready" && !s.private_task_gate?.locked && Boolean(activeProfileObj()?.workflows?.some((w) =>
      w.id === "h3-continue" && w.h3_enhancer && w.app_inputs?.some(([id, field]) => Number(id) === 27 && field === "file")));
  }

  async function useCurrentOutputAsReference(asset) {
    if (!asset || !asset.id) return;
    if (isWorkflowLoading()) {
      window.showToast?.(isZh() ? "工作流正在加载，请稍后再选择参考素材。" : "Wait for the workflow before choosing a reference.");
      return;
    }
    const previewUrl = asset.thumb_url || asset.url || `/_gate/archive/assets/${encodeURIComponent(asset.id)}`;
    const isVidAsset = isVideoMimeOrName(asset.mime, asset.filename);
    if (st.h3 || isVidAsset && canContinueVideo()) {
      if (st.mode !== "easy") setMode("easy");
      const kind = isVidAsset ? "video" : "image";
      const imageWorkflows = activeProfileObj().workflows.filter((wf) => wf.app_inputs?.some(([, name]) => name === "image"));
      const target = isVidAsset ? "h3-continue" : st.widgets.some((w) => w.kind === kind)
        ? st.activeWorkflowId : (imageWorkflows.find((wf) => wf.h3_enhancer) || imageWorkflows[0])?.id;
      if (isVidAsset && !canContinueVideo()) {
        window.showToast?.(isZh() ? "当前图片模型不支持视频输入，请切换到视频模型或选择图片素材。" : "This image model does not accept video references.");
        return;
      }
      if (!target) return;
      if (target !== st.activeWorkflowId) await selectEasyWorkflow(target);
      if (target !== st.activeWorkflowId) return;
      // User decision: Media Center "Use as reference" must never auto-append/expand hidden optional slots;
      // only slots currently visible (or manually added via + Add reference image) are eligible targets.
      const slots = st.widgets.filter((w) => w.kind === kind && (!isVidAsset || Number(w.nodeId) === 27) &&
        (!st.h3?.isSlotVisible || st.h3.isSlotVisible(w)));
      const slot = slots.find((w) => !String(w.value || "").trim()) || slots[0];
      if (!slot) return;
      if (isMobileViewport()) {
        st.mobileDrawerOpen = true;
        st.mobilePickerSlotIdx = -1;
        $("easy-studio")?.classList.add("drawer-open");
      }
      // Reveal the newly selected tab once the drawer is visible. Status
      // refreshes must leave subsequent manual horizontal scrolling alone.
      if (st.h3) requestAnimationFrame(() => {
        if (st.mode !== "easy" || st.activeWorkflowId !== target) return;
        $("easy-wf-tabs")?.querySelector(".easy-wf-tab.active")?.scrollIntoView({ block: "nearest", inline: "nearest" });
      });
      if (await applyArchivedAssetToWidget(slot, asset) !== false && !(isVidAsset && isMobileViewport())) {
        window.showToast?.(isVidAsset ? (isZh() ? "已选为续接视频" : "Video selected") : (isZh() ? "已设为参考图" : "Set as reference image"));
      }
      return;
    }
    if (st.hy15) {
      if (isVidAsset) {
        window.showToast?.(isZh() ? "请选择一张图片作为视频首帧。" : "Choose an image for the first frame.");
        return;
      }
      const { task, mode } = st.hy15.spec;
      if (task === "t2v") {
        await selectEasyWorkflow(hy15Workflow(activeProfileObj(), "i2v", ["lora", "native"].includes(mode) ? "fast" : mode).id);
      }
    }
    const wantKind = isVidAsset ? "video" : "image";
    const compatSlots = st.widgets.filter((w) => w.kind === wantKind || (!isVidAsset && w.kind === "video"));
    if (compatSlots.length > 0) {
      const mw = compatSlots.find((w) => !String(w.value || "").trim()) || compatSlots[0];
      if (await applyArchivedAssetToWidget(mw, asset) === false) return;
    } else {
      const prof = activeProfileObj();
      const editWf = (prof?.workflows || []).find((w) =>
        Array.isArray(w.app_inputs) && w.app_inputs.some((inp) => inp[1] === "image" || inp[1] === "file")
      );
      if (!editWf) {
        alert(isZh() ? "当前预设没有支持参考图的工作流" : "This profile has no reference-image workflow.");
        return;
      }
      // Wait only for the gateway's staging receipt. It transfers the image directly.
      const project = currentActiveProjectId(), workflow = st.activeWorkflowId;
      const ticket = Symbol();
      st._workflowPick = ticket;
      try {
        const staged = await gateApi(`/_gate/archive/assets/${encodeURIComponent(asset.id)}/stage_input`, { method: "POST" });
        if (!staged?.name || currentActiveProjectId() !== project || workflow !== st.activeWorkflowId || st._workflowPick !== ticket) return;
        const pending = { uploadedName: staged.name, previewUrl: staged.thumb_url || previewUrl };
        await selectEasyWorkflow(editWf.id, pending);
        if (st.pendingRefUpload === pending) st.pendingRefUpload = null;
        if (currentActiveProjectId() !== project || st.activeWorkflowId !== editWf.id ||
            !st.widgets.some(w => isMediaWidget(w) && w.value === staged.name)) return;
      } catch (err) {
        window.showToast?.(err.message);
        return;
      }
    }
    if (typeof window.showToast === "function") {
      window.showToast(isZh() ? "已设为参考图" : "Set as reference image");
    }
    if (isMobileViewport()) {
      st.mobileDrawerOpen = true;
      st.mobilePickerSlotIdx = -1;
      $("easy-studio")?.classList.add("drawer-open");
    }
  }

  function resolvePromptBool(promptDict, val, depth = 0) {
    if (depth > 8 || !promptDict) return null;
    if (typeof val === "boolean") return val;
    if (typeof val === "string") {
      const low = val.trim().toLowerCase();
      if (["true", "1", "yes", "on"].includes(low)) return true;
      if (["false", "0", "no", "off", ""].includes(low)) return false;
    }
    if (Array.isArray(val) && val.length >= 1) {
      const node = promptDict[String(val[0])];
      const inps = node && typeof node.inputs === "object" ? node.inputs : null;
      if (inps) {
        for (const k of ["value", "switch", "boolean", "bool"]) {
          if (k in inps) {
            const r = resolvePromptBool(promptDict, inps[k], depth + 1);
            if (r !== null) return r;
          }
        }
        if (String(node.class_type || "").toLowerCase() === "reroute") {
          for (const childVal of Object.values(inps)) {
            const r = resolvePromptBool(promptDict, childVal, depth + 1);
            if (r !== null) return r;
          }
        }
      }
    }
    return null;
  }

  function resolvePromptInt(promptDict, val, depth = 0) {
    if (depth > 8 || !promptDict) return null;
    if (typeof val === "number" && Number.isFinite(val)) return Math.round(val);
    if (typeof val === "string" && val.trim() !== "" && Number.isFinite(Number(val))) {
      return Math.round(Number(val));
    }
    if (Array.isArray(val) && val.length >= 1) {
      const node = promptDict[String(val[0])];
      if (!node || typeof node !== "object") return null;
      const ct = String(node.class_type || "");
      const inps = node.inputs && typeof node.inputs === "object" ? node.inputs : {};
      if (/switch/i.test(ct) && ("on_true" in inps || "on_false" in inps)) {
        // Tradeoff: `resolvePromptBool` is non-mutually-recursive with its own `depth > 8` cap, keeping a full boolean budget.
        const sw = resolvePromptBool(promptDict, inps.switch);
        if (sw === true) return resolvePromptInt(promptDict, inps.on_true, depth + 1);
        if (sw === false) return resolvePromptInt(promptDict, inps.on_false, depth + 1);
      }
      for (const k of ["value", "steps"]) {
        if (k in inps) {
          const r = resolvePromptInt(promptDict, inps[k], depth + 1);
          if (r !== null) return r;
        }
      }
    }
    return null;
  }

  // Tradeoff: substring boundary tokens mirror `queue.py:_NON_PROMPT_ENHANCER_BOUNDARY_RE` to catch custom encode/decode/sampler/latent variants.
  const NON_PROMPT_ENHANCER_BOUNDARY_RE =
    /sampler|textencode|conditioning|startloop|endloop|loadimage|loadvideo|vaeencode|vaedecode|interleavedecode|latent|loader|lora|saveimage|savevideo|createvideo|videocombine|numberconvert|mathexpression/i;

  function isStaticBoolSwitchSource(promptDict, swVal, depth = 0) {
    if (depth > 8 || !promptDict) return false;
    if (typeof swVal === "boolean") return true;
    if (typeof swVal === "string" && ["true", "false", "1", "0", "yes", "no", "on", "off"].includes(swVal.trim().toLowerCase())) {
      return true;
    }
    if (Array.isArray(swVal) && swVal.length >= 1) {
      const src = promptDict[String(swVal[0])];
      if (src && typeof src === "object") {
        const sct = String(src.class_type || "").toLowerCase();
        const sinps = src.inputs && typeof src.inputs === "object" ? src.inputs : {};
        if (["primitiveboolean", "boolean", "bool"].includes(sct) && Object.prototype.hasOwnProperty.call(sinps, "value")) {
          if (Object.entries(sinps).some(([k, v]) => k !== "value" && Array.isArray(v))) return false;
          return isStaticBoolSwitchSource(promptDict, sinps.value, depth + 1);
        }
        if (sct === "reroute") {
          const vals = Object.values(sinps);
          return vals.length > 0 && vals.some((v) => isStaticBoolSwitchSource(promptDict, v, depth + 1));
        }
      }
    }
    return false;
  }

  function promptInputTracesToEnhancer(promptDict, val) {
    if (!Array.isArray(val) || val.length < 1 || !promptDict) return false;
    const stack = [String(val[0])];
    const visited = new Set();
    while (stack.length > 0) {
      const nid = stack.pop();
      if (visited.has(nid)) continue;
      visited.add(nid);
      const node = promptDict[nid];
      if (!node || typeof node !== "object") continue;
      const ct = String(node.class_type || "");
      if (/textgenerate|jsonextract/i.test(ct)) return true;
      // Stop at non-prompt boundaries so loop/sampling switches (e.g. SenseNova Keep Sample) never misclassify as PE.
      if (NON_PROMPT_ENHANCER_BOUNDARY_RE.test(ct)) continue;
      const inps = node.inputs && typeof node.inputs === "object" ? node.inputs : {};
      const iterVals = /switch/i.test(ct)
        ? [inps.on_true, inps.on_false]
        : Object.values(inps);
      for (const childVal of iterVals) {
        if (Array.isArray(childVal) && childVal.length >= 1) {
          stack.push(String(childVal[0]));
        }
      }
    }
    return false;
  }

  function collectEnhancerSwitchIds(promptDict) {
    const candidates = new Set();
    if (!promptDict || typeof promptDict !== "object") return candidates;
    for (const [nid, node] of Object.entries(promptDict)) {
      if (!node || typeof node !== "object") continue;
      const ct = String(node.class_type || "");
      const inps = node.inputs && typeof node.inputs === "object" ? node.inputs : null;
      if (!/switch/i.test(ct) || !inps) continue;
      if (inps.on_true === undefined || inps.on_true === null || inps.on_false === undefined || inps.on_false === null) continue;
      if (!isStaticBoolSwitchSource(promptDict, inps.switch)) continue;
      if (!promptInputTracesToEnhancer(promptDict, inps.on_true)) continue;
      if (promptInputTracesToEnhancer(promptDict, inps.on_false)) continue;
      candidates.add(String(nid));
    }
    if (candidates.size <= 1) return candidates;
    // Tradeoff: valid ComfyUI pure-text subgraphs are acyclic DAGs (loops cross StartLoop/EndLoop boundaries)
    // and subordinate switches sit strictly inside their outer master switch's `on_true` subgraph.
    const nested = new Set();
    for (const outerId of candidates) {
      const start = promptDict[outerId]?.inputs?.on_true;
      const stack = Array.isArray(start) && start.length >= 1 ? [String(start[0])] : [];
      const visited = new Set();
      while (stack.length > 0) {
        const cur = stack.pop();
        if (visited.has(cur) || cur === outerId) continue;
        visited.add(cur);
        if (candidates.has(cur)) nested.add(cur);
        const curNode = promptDict[cur];
        if (!curNode || typeof curNode !== "object") continue;
        const curCt = String(curNode.class_type || "");
        if (NON_PROMPT_ENHANCER_BOUNDARY_RE.test(curCt)) continue;
        const curInps = curNode.inputs && typeof curNode.inputs === "object" ? curNode.inputs : {};
        const iterVals = /switch/i.test(curCt)
          ? [curInps.on_true, curInps.on_false]
          : Object.values(curInps);
        for (const cv of iterVals) {
          if (Array.isArray(cv) && cv.length >= 1) stack.push(String(cv[0]));
        }
      }
    }
    for (const id of nested) candidates.delete(id);
    return candidates;
  }

  function isActualSamplerClass(classType, inputs) {
    const ct = String(classType || "");
    if (!ct) return false;
    if (/select$|samplerer_sde|samplerdpmpp|samplereuler|samplerlms|samplerlcm|scheduler|guider|randomnoise|manualsigmas/i.test(ct)) {
      return false;
    }
    if (/^(KSampler|KSamplerAdvanced|SamplerCustom|SamplerCustomAdvanced|MiniMaxH3Extender|KitH3Continue)$/i.test(ct)) {
      return true;
    }
    const inps = inputs && typeof inputs === "object" ? inputs : {};
    return /sampler/i.test(ct) && ("latent_image" in inps || "samples" in inps || "guider" in inps);
  }

  function extractSamplerExpectedSteps(promptDict, samplerId) {
    const node = promptDict?.[String(samplerId)];
    const inps = node?.inputs && typeof node.inputs === "object" ? node.inputs : {};
    if ("steps" in inps) {
      const direct = resolvePromptInt(promptDict, inps.steps);
      if (direct && direct > 1) return direct;
    }
    if (Array.isArray(inps.sigmas) && inps.sigmas.length >= 1) {
      const sched = promptDict[String(inps.sigmas[0])];
      const sInps = sched?.inputs && typeof sched.inputs === "object" ? sched.inputs : {};
      if ("steps" in sInps) {
        const sSteps = resolvePromptInt(promptDict, sInps.steps);
        if (sSteps && sSteps > 1) return sSteps;
      }
      if (typeof sInps.sigmas === "string") {
        const nums = sInps.sigmas
          .split(/[\s,]+/)
          .map((x) => x.trim())
          .filter((x) => x !== "" && Number.isFinite(Number(x)));
        if (nums.length > 2) return nums.length - 1;
      }
    }
    return null;
  }

  function collectActivePromptNodes(promptDict, opts = {}) {
    const entries = Object.entries(promptDict || {}).filter(([, v]) => v && typeof v === "object");
    const allIds = entries.map(([k]) => String(k));
    const saveSinks = entries
      .filter(([, n]) => /^(SaveImage|SaveImageAdvanced|SaveVideo|SaveAnimatedWEBP|SaveAnimatedPNG|VHS_VideoCombine|MiniMaxH3MotionContextDiskFinalDecode|KitH3VideoOutput)$/i.test(String(n.class_type || "")))
      .map(([k]) => String(k));
    const previewSinks = entries
      .filter(([, n]) => /^(PreviewImage|PreviewAny|ImageCompare)$/i.test(String(n.class_type || "")))
      .map(([k]) => String(k));
    const seeds = saveSinks.length > 0 ? saveSinks : (previewSinks.length > 0 ? previewSinks : allIds);
    const enhancerSwitchIds = opts.disableEnhancer ? collectEnhancerSwitchIds(promptDict) : null;
    const active = new Set();
    const stack = [...seeds];
    while (stack.length > 0) {
      const nid = String(stack.pop());
      if (active.has(nid)) continue;
      const node = promptDict[nid];
      if (!node || typeof node !== "object") continue;
      active.add(nid);
      const ct = String(node.class_type || "");
      const inps = node.inputs && typeof node.inputs === "object" ? node.inputs : {};
      if (/switch/i.test(ct) && ("on_true" in inps || "on_false" in inps)) {
        let sw = resolvePromptBool(promptDict, inps.switch);
        if (enhancerSwitchIds && enhancerSwitchIds.has(nid)) {
          sw = false;
        }
        const keysToWalk = sw === true
          ? ["switch", "on_true"]
          : (sw === false ? ["switch", "on_false"] : Object.keys(inps));
        for (const k of keysToWalk) {
          const v = inps[k];
          if (Array.isArray(v) && v.length >= 1 && promptDict[String(v[0])]) {
            stack.push(String(v[0]));
          }
        }
        continue;
      }
      for (const v of Object.values(inps)) {
        if (Array.isArray(v) && v.length >= 1 && promptDict[String(v[0])]) {
          stack.push(String(v[0]));
        }
      }
    }
    return active.size > 0 ? active : new Set(allIds);
  }

  function collectUpstreamNodeIds(promptDict, seedIds, activeSet) {
    const visited = new Set();
    const q = [];
    for (const sid of seedIds || []) {
      const n = promptDict[String(sid)];
      for (const v of Object.values(n?.inputs || {})) {
        if (Array.isArray(v) && v.length >= 1) q.push(String(v[0]));
      }
    }
    while (q.length > 0) {
      const cur = q.pop();
      if (visited.has(cur) || !activeSet.has(cur)) continue;
      visited.add(cur);
      const n = promptDict[cur];
      for (const v of Object.values(n?.inputs || {})) {
        if (Array.isArray(v) && v.length >= 1) q.push(String(v[0]));
      }
    }
    return visited;
  }

  function partitionChainedSamplers(promptDict, samplerIds, activeSet) {
    if (samplerIds.length <= 1) return { pass1: samplerIds, pass2: [] };
    const sSet = new Set(samplerIds);
    const pass1 = [];
    const pass2 = [];
    for (const sid of samplerIds) {
      const ancestors = collectUpstreamNodeIds(promptDict, [sid], activeSet);
      let hasUp = false;
      for (const a of ancestors) {
        if (sSet.has(a)) {
          hasUp = true;
          break;
        }
      }
      if (hasUp) pass2.push(sid);
      else pass1.push(sid);
    }
    return pass1.length > 0 ? { pass1, pass2 } : { pass1: samplerIds, pass2: [] };
  }

  function buildPipelinePlanFromPrompt(promptDict, opts = {}) {
    if (!promptDict || typeof promptDict !== "object" || Object.keys(promptDict).length === 0) {
      return null;
    }
    const activeSet = collectActivePromptNodes(promptDict, opts);
    const samplerIds = [];
    for (const nid of activeSet) {
      const node = promptDict[nid];
      if (node && typeof node === "object" && isActualSamplerClass(node.class_type, node.inputs)) {
        samplerIds.push(nid);
      }
    }
    const { pass1, pass2 } = partitionChainedSamplers(promptDict, samplerIds, activeSet);
    const pass1Set = new Set(pass1);
    const upstreamOfPass2 = pass2.length > 0 ? collectUpstreamNodeIds(promptDict, pass2, activeSet) : new Set();

    const llmIds = [];
    const ctrlIds = [];
    const encodeIds = [];
    const interPassIds = [];
    const decodeIds = [];
    let hasVideo = /video|t2v|i2v|r2v|ltxv|wan2/i.test(`${opts.profileId || ""} ${opts.workflowId || ""}`);
    let hasAudio = false;
    let hasRefMedia = false;

    for (const nid of activeSet) {
      const node = promptDict[nid];
      if (!node || typeof node !== "object") continue;
      const ct = String(node.class_type || "");
      const inps = node.inputs && typeof node.inputs === "object" ? node.inputs : {};
      if (/SaveVideo|CreateVideo|VAEDecodeAudio|MiniMaxH3(Reference|Image)ToVideo|MiniMaxH3Extender|MiniMaxH3MotionContextDiskFinalDecode|Wan22ImageToVideoLatent|EmptyHunyuanLatentVideo|EmptyLTXVLatentVideo|LTXVImgToVideo|VHS_VideoCombine/i.test(ct)) {
        hasVideo = true;
      }
      if (/VAEDecodeAudio|MiniMaxH3MotionContextDiskFinalDecode/i.test(ct)) {
        hasAudio = true;
      }
      if (
        /^(LoadImage|LoadVideo|VAEEncode|VAEEncodeTiled|ReferenceLatent)$/i.test(ct) ||
        (/MiniMaxH3ImageToVideo/i.test(ct) && (Array.isArray(inps.first_frame) || Array.isArray(inps.last_frame))) ||
        (/MiniMaxH3ReferenceToVideo/i.test(ct) && Object.entries(inps).some(([k, v]) => k.startsWith("ref_images") && Array.isArray(v))) ||
        (/Wan22ImageToVideoLatent/i.test(ct) && Array.isArray(inps.start_image)) ||
        (/LTXVImgToVideo/i.test(ct) && Array.isArray(inps.image))
      ) {
        hasRefMedia = true;
      }

      if (isActualSamplerClass(ct, inps)) {
        continue;
      }
      // In 2-pass upscale workflows (Sampler 1 -> mid VAEDecode -> Upscale -> VAEEncode -> Sampler 2),
      // any decode/encode node sitting downstream of pass1 AND upstream of pass2 is an inter-pass bridge,
      // NOT final Stage decode (rank 40) and NOT initial Stage encode (rank 20).
      if (upstreamOfPass2.has(nid)) {
        const anc = collectUpstreamNodeIds(promptDict, [nid], activeSet);
        let afterPass1 = false;
        for (const p1 of pass1Set) {
          if (anc.has(p1)) {
            afterPass1 = true;
            break;
          }
        }
        if (afterPass1) {
          interPassIds.push(nid);
          continue;
        }
      }

      // Tradeoff: `KitH3Prompt` is registered with exact class name in `h3_prompt.py`; unresolved dynamic `enhance`
      // links conservatively omit pre-showing `prompt_llm` rather than guessing runtime expansion state.
      if (
        /textgenerate|jsonextract/i.test(ct) ||
        (ct === "KitH3Prompt" && !opts.disableEnhancer && resolvePromptBool(promptDict, inps.enhance))
      ) {
        llmIds.push(nid);
      } else if (/SDPose|RTDETR|DWPreprocessor|DepthAnything|Canny/i.test(ct)) {
        ctrlIds.push(nid);
      } else if (/^(VAEDecode|VAEDecodeTiled|VAEDecodeAudio|SenseNovaInterleaveDecode|CreateVideo|SaveVideo|SaveImage|SaveImageAdvanced|SaveAnimatedWEBP|SaveAnimatedPNG|VHS_VideoCombine|MiniMaxH3MotionContextDiskFinalDecode)$/i.test(ct)) {
        decodeIds.push(nid);
      } else if (/^(CLIPTextEncode|TextEncodeQwenImage21|MiniMaxH3ImageConditioning|MiniMaxH3ReferenceToVideo|MiniMaxH3ImageToVideo|MiniMaxH3FunControlNetApply|ControlNetApply|ControlNetApplyAdvanced|LTXVConditioning|LTXVImgToVideo|Wan22ImageToVideoLatent|VAEEncode|VAEEncodeTiled)$/i.test(ct)) {
        encodeIds.push(nid);
      }
    }

    const stages = [];
    const nodeStageMap = {};
    // Switched LLM branches are already pruned from `activeSet` when `opts.disableEnhancer` is true, and H3
    // `KitH3Prompt` checks `!opts.disableEnhancer` above; any unswitched active LLM node still runs and stays shown.
    if (llmIds.length > 0) {
      for (const id of llmIds) nodeStageMap[id] = "prompt_llm";
      stages.push({
        key: "prompt_llm",
        kind: "prompt_llm",
        orderRank: 10,
        labelZh: "提示词扩写推理",
        labelEn: "Prompt Expansion",
        detailZh: "正在扩展提示词视觉细节…",
        detailEn: "Expanding prompt details…",
        coreNodeIds: llmIds,
        expectedSteps: null,
      });
    }
    if (ctrlIds.length > 0) {
      for (const id of ctrlIds) nodeStageMap[id] = "control_extract";
      stages.push({
        key: "control_extract",
        kind: "control_extract",
        orderRank: 20,
        labelZh: "参考特征与姿态提取",
        labelEn: "Control Feature Extraction",
        detailZh: "正在提取控制素材与姿态特征…",
        detailEn: "Extracting control & pose features…",
        coreNodeIds: ctrlIds,
        expectedSteps: null,
      });
    }
    if (encodeIds.length > 0 || samplerIds.length > 0) {
      for (const id of encodeIds) nodeStageMap[id] = "encode";
      stages.push({
        key: "encode",
        kind: "encode",
        orderRank: 20,
        labelZh: hasRefMedia ? "提示词与参考素材编码" : "提示词语义编码",
        labelEn: hasRefMedia ? "Prompt & Reference Encoding" : "Prompt Encoding",
        detailZh: hasRefMedia ? "正在编码提示词语义与参考画面…" : "正在编码提示词语义特征…",
        detailEn: hasRefMedia ? "Encoding prompt & reference media…" : "Encoding prompt semantics…",
        coreNodeIds: encodeIds,
        expectedSteps: null,
      });
    }

    const maxStepsFor = (ids) => {
      let best = null;
      for (const id of ids) {
        const n = extractSamplerExpectedSteps(promptDict, id);
        if (n && (!best || n > best)) best = n;
      }
      return best;
    };
    if (pass2.length > 0) {
      for (const id of pass1) nodeStageMap[id] = "sampler_1";
      for (const id of [...interPassIds, ...pass2]) nodeStageMap[id] = "sampler_2";
      stages.push({
        key: "sampler_1",
        kind: "sampler",
        orderRank: 30,
        labelZh: hasVideo ? "基础视频潜空间采样" : "基础画面采样",
        labelEn: hasVideo ? "Base Video Sampling" : "Base Sampling",
        detailZh: "正在执行第一阶段潜空间采样…",
        detailEn: "Running first-pass latent sampling…",
        coreNodeIds: pass1,
        expectedSteps: maxStepsFor(pass1),
      });
      stages.push({
        key: "sampler_2",
        kind: "sampler",
        orderRank: 35,
        labelZh: hasVideo ? "二阶段高清视频超分采样" : "二阶段高清精修采样",
        labelEn: hasVideo ? "2nd-Pass Video Upscale Sampling" : "2nd-Pass Hi-Res Sampling",
        detailZh: "正在执行二阶段高清超分采样…",
        detailEn: "Running second-pass hi-res sampling…",
        coreNodeIds: pass2,
        expectedSteps: maxStepsFor(pass2),
      });
    } else if (pass1.length > 0) {
      for (const id of pass1) nodeStageMap[id] = "sampler";
      stages.push({
        key: "sampler",
        kind: "sampler",
        orderRank: 30,
        labelZh: hasVideo ? "视频画面采样" : "画面采样生成",
        labelEn: hasVideo ? "Video Sampling" : "Image Sampling",
        detailZh: "正在执行潜空间去噪采样…",
        detailEn: "Running latent denoising…",
        coreNodeIds: pass1,
        expectedSteps: maxStepsFor(pass1),
      });
    }

    if (decodeIds.length > 0 || samplerIds.length > 0) {
      for (const id of decodeIds) nodeStageMap[id] = "decode";
      stages.push({
        key: "decode",
        kind: "decode",
        orderRank: 40,
        labelZh: hasVideo ? (hasAudio ? "视频与双声道音频解码" : "视频画面解码与封装") : "画面高清解码",
        labelEn: hasVideo ? (hasAudio ? "Video & Stereo Audio Decode" : "Video Decode & Mux") : "High-Res Image Decode",
        detailZh: hasVideo
          ? (hasAudio ? "正在解码视频帧并合成双声道音频…" : "正在解码视频帧并封装视频…")
          : "正在高清解码输出图像…",
        detailEn: hasVideo
          ? (hasAudio ? "Decoding video frames & stereo audio…" : "Decoding & muxing video…")
          : "Decoding high-res output image…",
        coreNodeIds: decodeIds,
        expectedSteps: null,
      });
    }

    stages.push({
      key: "archive",
      kind: "archive",
      orderRank: 50,
      labelZh: "成品归档保存",
      labelEn: "Archiving Output",
      detailZh: "正在拉取高清成品并保存至当前项目…",
      detailEn: "Saving high-res output to project…",
      coreNodeIds: [],
      expectedSteps: null,
    });

    return {
      stages,
      nodeStageMap,
      hasVideo,
      hasAudio,
      fromPrompt: true,
      retries: typeof opts.retries === "number" ? opts.retries : null,
      comfyPid: String(opts.comfyPid || ""),
      startedAt: typeof opts.startedAt === "number" ? opts.startedAt : null,
    };
  }

  function clearLivePreviewBlob() {
    if (st.livePreviewUrl) {
      try { URL.revokeObjectURL(st.livePreviewUrl); } catch (_) { /* ignore */ }
    }
    st.livePreviewUrl = "";
    st.livePreviewPid = "";
  }

  function getLivePreviewUrlForJob(job) {
    if (!job || job.status !== "running" || !st.livePreviewUrl) return "";
    // Tradeoff note: Gate dispatches strictly 1-in-flight running job globally (and closes `/ws` with 423
    // when a private task locks the gate), while ComfyUI binary `b_preview` frames carry no `prompt_id`;
    // keeping the `!st.livePreviewPid` fallback preserves live preview immediately after a mid-run page refresh.
    if (!st.livePreviewPid) return st.livePreviewUrl;
    if (job.comfy_prompt_id) return st.livePreviewPid === job.comfy_prompt_id ? st.livePreviewUrl : "";
    if (
      (job.client_prompt_id && st.livePreviewPid === job.client_prompt_id) ||
      st.livePreviewPid === job.id
    ) {
      return st.livePreviewUrl;
    }
    return "";
  }

  function invalidateJobExecutionCache(jobOrId, extraJob = null) {
    const keys = new Set();
    const oldAttemptPids = new Set();
    const recordOldObj = (obj) => {
      if (!obj || typeof obj !== "object") return;
      if (obj.client_prompt_id) oldAttemptPids.add(String(obj.client_prompt_id));
      if (obj.comfy_prompt_id) oldAttemptPids.add(String(obj.comfy_prompt_id));
    };
    const collect = (item, isLatestSnapshot = false) => {
      if (!item) return;
      if (typeof item === "string") {
        keys.add(item);
        const found = st.jobs.find(
          (j) => j && (j.id === item || j.client_prompt_id === item || j.comfy_prompt_id === item)
        );
        if (found) {
          if (found.id) keys.add(String(found.id));
          if (found.client_prompt_id) keys.add(String(found.client_prompt_id));
          if (found.comfy_prompt_id) keys.add(String(found.comfy_prompt_id));
          if (!isLatestSnapshot) recordOldObj(found);
        }
      } else if (typeof item === "object") {
        if (item.id) keys.add(String(item.id));
        if (item.client_prompt_id) {
          keys.add(String(item.client_prompt_id));
          oldAttemptPids.add(String(item.client_prompt_id));
        }
        if (item.comfy_prompt_id) {
          keys.add(String(item.comfy_prompt_id));
          if (!isLatestSnapshot) oldAttemptPids.add(String(item.comfy_prompt_id));
        }
      }
    };
    collect(jobOrId, !extraJob);
    if (extraJob) collect(extraJob, true);
    for (const k of [...keys]) {
      const prevPlan = st.jobPipelines[k];
      if (prevPlan && prevPlan.comfyPid) {
        const oldPid = String(prevPlan.comfyPid);
        keys.add(oldPid);
        oldAttemptPids.add(oldPid);
      }
    }
    const newestObj = (extraJob && typeof extraJob === "object")
      ? extraJob
      : (typeof jobOrId === "object" ? jobOrId : null);
    const newestStatus = String(newestObj?.status || "");
    const candNewPid = String(newestObj?.comfy_prompt_id || "");
    // Preserve live WebSocket progress/preview that has already arrived for a newly rotated retry/recovery
    // `comfy_prompt_id`, while still clearing all cached pipeline plans so the updated prompt graph reloads.
    const preserveLivePid = (
      ["queued", "running", "archiving"].includes(newestStatus) &&
      candNewPid &&
      !oldAttemptPids.has(candNewPid)
    ) ? candNewPid : "";

    if (!st._jobPipelineSeq) st._jobPipelineSeq = {};
    for (const k of keys) {
      delete st.jobPipelines[k];
      st._jobPipelineSeq[k] = (st._jobPipelineSeq[k] || 0) + 1;
      st._fetchingJobPipelines.delete(k);
      if (k !== preserveLivePid) {
        delete st.liveExecByPid[k];
        if (st.latestExecPid === k) st.latestExecPid = "";
        if (st.livePreviewPid === k) clearLivePreviewBlob();
      }
    }
    if (!st.livePreviewPid && keys.size > 0 && !(preserveLivePid && st.liveExecByPid[preserveLivePid])) {
      clearLivePreviewBlob();
    }
  }

  function cacheJobPipelinePlan(keys, plan) {
    if (!plan || !Array.isArray(plan.stages) || !plan.stages.length) return;
    for (const k of keys || []) {
      if (k) st.jobPipelines[String(k)] = plan;
    }
  }

  function fallbackPipelinePlanForJob(job) {
    const profList = currentProfiles();
    const prof = profList.find((p) => p && p.id === job?.profile_id) || activeProfileObj();
    const wf = (prof?.workflows || []).find((w) => w && w.id === job?.workflow_id) || null;
    const isCurrentEasyWf = Boolean(wf && wf.id === st.activeWorkflowId);
    const isVideo = isVideoWorkflowContext(prof, wf, isCurrentEasyWf ? st.widgets : null);
    const isH3Video = /minimax[-_ ]?h3[-_ ]?video/i.test(`${job?.profile_id || ""} ${prof?.id || ""} ${prof?.family || ""}`);
    const hasRef = Array.isArray(wf?.app_inputs) && wf.app_inputs.some((x) => ["image", "file"].includes(String(x?.[1] || "")));
    const hasCtrl = /controlnet|pose/i.test(`${job?.workflow_id || ""} ${wf?.title || ""}`);
    const enhWidget = isCurrentEasyWf ? st.widgets.find(isEnhancerWidget) : null;
    const hasEnh = Boolean(enhWidget && enhWidget.value);

    const stages = [];
    if (hasEnh) {
      stages.push({
        key: "prompt_llm",
        kind: "prompt_llm",
        orderRank: 10,
        labelZh: "提示词扩写推理",
        labelEn: "Prompt Expansion",
        detailZh: "正在扩展提示词视觉细节…",
        detailEn: "Expanding prompt details…",
        coreNodeIds: [],
        expectedSteps: null,
      });
    }
    if (hasCtrl) {
      stages.push({
        key: "control_extract",
        kind: "control_extract",
        orderRank: 20,
        labelZh: "参考特征与姿态提取",
        labelEn: "Control Feature Extraction",
        detailZh: "正在提取控制素材与姿态特征…",
        detailEn: "Extracting control & pose features…",
        coreNodeIds: [],
        expectedSteps: null,
      });
    }
    stages.push({
      key: "encode",
      kind: "encode",
      orderRank: 20,
      labelZh: hasRef ? "提示词与参考素材编码" : "提示词语义编码",
      labelEn: hasRef ? "Prompt & Reference Encoding" : "Prompt Encoding",
      detailZh: hasRef ? "正在编码提示词语义与参考画面…" : "正在编码提示词语义特征…",
      detailEn: hasRef ? "Encoding prompt & reference media…" : "Encoding prompt semantics…",
      coreNodeIds: [],
      expectedSteps: null,
    });
    stages.push({
      key: "sampler",
      kind: "sampler",
      orderRank: 30,
      labelZh: isVideo ? "视频画面采样" : "画面采样生成",
      labelEn: isVideo ? "Video Sampling" : "Image Sampling",
      detailZh: "正在执行潜空间去噪采样…",
      detailEn: "Running latent denoising…",
      coreNodeIds: [],
      expectedSteps: isH3Video ? 8 : null,
    });
    stages.push({
      key: "decode",
      kind: "decode",
      orderRank: 40,
      labelZh: isVideo ? (isH3Video ? "视频与双声道音频解码" : "视频画面解码与封装") : "画面高清解码",
      labelEn: isVideo ? (isH3Video ? "Video & Stereo Audio Decode" : "Video Decode & Mux") : "High-Res Image Decode",
      detailZh: isVideo
        ? (isH3Video ? "正在解码视频帧并合成双声道音频…" : "正在解码视频帧并封装视频…")
        : "正在高清解码输出图像…",
      detailEn: isVideo
        ? (isH3Video ? "Decoding video frames & stereo audio…" : "Decoding & muxing video…")
        : "Decoding high-res output image…",
      coreNodeIds: [],
      expectedSteps: null,
    });
    stages.push({
      key: "archive",
      kind: "archive",
      orderRank: 50,
      labelZh: "成品归档保存",
      labelEn: "Archiving Output",
      detailZh: "正在拉取高清成品并保存至当前项目…",
      detailEn: "Saving high-res output to project…",
      coreNodeIds: [],
      expectedSteps: null,
    });
    return { stages, hasVideo: isVideo, hasAudio: isH3Video, fromPrompt: false };
  }

  function isCachedPlanFreshForJob(cached, job) {
    if (!cached || !cached.fromPrompt) return false;
    const jobRetries = typeof job?.retries === "number" ? job.retries : 0;
    if (typeof cached.retries === "number" && cached.retries !== jobRetries) {
      return false;
    }
    const jobStarted = typeof job?.started_at === "number" ? job.started_at : null;
    if (cached.startedAt != null && jobStarted != null && cached.startedAt !== jobStarted) {
      return false;
    }
    const jobComfyPid = String(job?.comfy_prompt_id || "");
    if (cached.comfyPid && jobComfyPid && cached.comfyPid !== jobComfyPid) {
      return false;
    }
    return true;
  }

  function ensureJobPipelinePlan(job) {
    if (!job || !job.id) return;
    const jobId = String(job.id);
    const cached =
      st.jobPipelines[jobId] ||
      (job.comfy_prompt_id && st.jobPipelines[job.comfy_prompt_id]) ||
      (job.client_prompt_id && st.jobPipelines[job.client_prompt_id]);
    if (cached && !isCachedPlanFreshForJob(cached, job)) {
      invalidateJobExecutionCache(job);
    } else if (cached && cached.fromPrompt) {
      if (cached.retries === null && typeof job.retries === "number") {
        cached.retries = job.retries;
      }
      if (cached.startedAt == null && typeof job.started_at === "number") {
        cached.startedAt = job.started_at;
      }
      if (!cached.comfyPid && job.comfy_prompt_id) {
        cached.comfyPid = String(job.comfy_prompt_id);
      }
      cacheJobPipelinePlan([jobId, job.client_prompt_id, job.comfy_prompt_id], cached);
      return;
    }
    if (st._fetchingJobPipelines.has(jobId)) return;
    if (!st._jobPipelineSeq) st._jobPipelineSeq = {};
    const reqEpoch = st._pipelineReqEpoch || 0;
    const reqSeq = (st._jobPipelineSeq[jobId] || 0) + 1;
    st._jobPipelineSeq[jobId] = reqSeq;
    st._fetchingJobPipelines.add(jobId);
    gateApi(`/_gate/jobs/${encodeURIComponent(jobId)}?progress_sync=1`)
      .then((full) => {
        if (
          reqEpoch !== (st._pipelineReqEpoch || 0) ||
          reqSeq !== st._jobPipelineSeq[jobId] ||
          currentStatus()?.private_task_gate?.locked
        ) {
          return;
        }
        const curSnap = st.jobs.find((j) => j && j.id === jobId);
        if (
          curSnap &&
          full?.comfy_prompt_id &&
          curSnap.comfy_prompt_id &&
          String(full.comfy_prompt_id) !== String(curSnap.comfy_prompt_id)
        ) {
          return;
        }
        if (full && full.prompt && typeof full.prompt === "object" && Object.keys(full.prompt).length > 0) {
          const plan = buildPipelinePlanFromPrompt(full.prompt, {
            profileId: full.profile_id || job.profile_id || "",
            workflowId: full.workflow_id || job.workflow_id || "",
            projectId: full.project_id || job.project_id || "",
            retries: typeof full.retries === "number" ? full.retries : (typeof job.retries === "number" ? job.retries : 0),
            comfyPid: full.comfy_prompt_id || job.comfy_prompt_id || "",
            startedAt: typeof full.started_at === "number" ? full.started_at : (typeof job.started_at === "number" ? job.started_at : null),
          });
          if (plan) {
            cacheJobPipelinePlan([jobId, job.client_prompt_id, job.comfy_prompt_id, full.client_prompt_id, full.comfy_prompt_id], plan);
            scheduleProgressRender();
          }
        }
      })
      .catch(() => { /* fallback plan remains active */ })
      .finally(() => {
        if (reqEpoch === (st._pipelineReqEpoch || 0) && reqSeq === st._jobPipelineSeq[jobId]) {
          st._fetchingJobPipelines.delete(jobId);
        }
      });
  }

  function resolveJobPipelinePlan(job) {
    if (!job) return fallbackPipelinePlanForJob(null);
    let cached =
      st.jobPipelines[job.id] ||
      (job.comfy_prompt_id && st.jobPipelines[job.comfy_prompt_id]) ||
      (job.client_prompt_id && st.jobPipelines[job.client_prompt_id]);
    if (cached && !isCachedPlanFreshForJob(cached, job)) {
      invalidateJobExecutionCache(job);
      cached = null;
    }
    if (cached && cached.fromPrompt) {
      if (cached.retries === null && typeof job.retries === "number") {
        cached.retries = job.retries;
      }
      if (cached.startedAt == null && typeof job.started_at === "number") {
        cached.startedAt = job.started_at;
      }
      if (!cached.comfyPid && job.comfy_prompt_id) {
        cached.comfyPid = String(job.comfy_prompt_id);
      }
      cacheJobPipelinePlan([job.id, job.client_prompt_id, job.comfy_prompt_id], cached);
      return cached;
    }
    ensureJobPipelinePlan(job);
    return cached || fallbackPipelinePlanForJob(job);
  }

  function ensureLiveExecBucket(promptId) {
    const key = String(promptId || st.latestExecPid || "_default");
    if (!st.liveExecByPid[key]) {
      st.liveExecByPid[key] = {
        promptId: key,
        runningNodeId: "",
        stageInfo: null,
        liveStep: null,
        finishedNodes: new Set(),
        doneStageKeys: new Set(),
        activeStageKey: "",
        stagePcts: {},
        stageSteps: {},
        allComputeDone: false,
      };
    }
    if (promptId) st.latestExecPid = String(promptId);
    return st.liveExecByPid[key];
  }

  function getLiveExecForJob(job) {
    if (!job || job.status !== "running") return null;
    if (job.comfy_prompt_id) {
      // On retry the stable handle can still point at a finished attempt.
      return st.liveExecByPid[job.comfy_prompt_id] || null;
    }
    if (job.client_prompt_id && st.liveExecByPid[job.client_prompt_id]) {
      return st.liveExecByPid[job.client_prompt_id];
    }
    if (st.liveExecByPid[job.id]) {
      return st.liveExecByPid[job.id];
    }
    // Never borrow a finished bucket or a bucket whose promptId conflicts with a known job prompt ID
    const knownJobPid = String(job.comfy_prompt_id || job.client_prompt_id || "");
    if (!knownJobPid && st.latestExecPid && st.liveExecByPid[st.latestExecPid]) {
      const cand = st.liveExecByPid[st.latestExecPid];
      const otherOwner = st.jobs.some(
        (j) => j && j.id !== job.id && (j.comfy_prompt_id === st.latestExecPid || j.client_prompt_id === st.latestExecPid)
      );
      if (!otherOwner && !cand.allComputeDone) return cand;
    }
    const defCand = st.liveExecByPid._default;
    if (!knownJobPid && defCand && !defCand.allComputeDone) return defCand;
    return null;
  }

  function mapExecToStageIndex(stages, exec, basePlan = null) {
    if (!exec || !Array.isArray(stages) || !stages.length) return -1;
    const rnid = String(exec.runningNodeId || "");
    if (rnid) {
      if (basePlan?.nodeStageMap && basePlan.nodeStageMap[rnid]) {
        const mappedKey = basePlan.nodeStageMap[rnid];
        const mapIdx = stages.findIndex((s) => s.key === mappedKey);
        if (mapIdx >= 0) return mapIdx;
      }
      const exactIdx = stages.findIndex((s) => Array.isArray(s.coreNodeIds) && s.coreNodeIds.includes(rnid));
      if (exactIdx >= 0) return exactIdx;
      // When the exact prompt graph is already loaded (`fromPrompt: true`), unmapped helper nodes
      // (e.g. LoadImage / Math / Guider) must NOT fall back to `overlay.js` `a.graph` stageKind,
      // because the user may have clicked another workflow tab in the UI while this job runs.
      if (basePlan?.fromPrompt) return -1;
    } else if (basePlan?.fromPrompt) {
      return -1;
    }
    const sk = exec.stageInfo?.stageKind || "";
    if (!sk || sk === "model_load" || sk === "sampler_prep" || sk === "preview" || sk === "running") return -1;
    if (sk === "prompt_llm") return stages.findIndex((s) => s.kind === "prompt_llm");
    if (sk === "control_extract") return stages.findIndex((s) => s.kind === "control_extract");
    if (sk === "text_encode" || sk === "vae_encode" || sk === "resize") {
      return stages.findIndex((s) => s.kind === "encode");
    }
    if (sk === "sampler") {
      const unfinSampler = stages.findIndex((s) => s.kind === "sampler" && !exec.doneStageKeys.has(s.key));
      return unfinSampler >= 0 ? unfinSampler : stages.findIndex((s) => s.kind === "sampler");
    }
    if (sk === "vae_decode" || sk === "save") {
      return stages.findIndex((s) => s.kind === "decode");
    }
    return -1;
  }

  function formatJobElapsedClock(job) {
    if (!job) return "";
    const baseTs = Number(
      job.status === "queued"
        ? (job.created_at || 0)
        : (job.started_at || job.created_at || 0)
    );
    if (!baseTs || !Number.isFinite(baseTs)) return "";
    const nowSec = (Date.now() / 1000) + _serverClockOffset;
    const sec = Math.max(0, Math.floor(nowSec - baseTs));
    const hrs = Math.floor(sec / 3600);
    const mins = Math.floor((sec % 3600) / 60);
    const rem = sec % 60;
    const clock = hrs > 0
      ? `${hrs}:${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`
      : `${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
    if (job.status === "queued") {
      return isZh() ? `已排队 ${clock}` : `Queued ${clock}`;
    }
    return isZh() ? `已用时 ${clock}` : `Elapsed ${clock}`;
  }

  function evaluateJobStagePipeline(curJob) {
    const zh = isZh();
    const basePlan = resolveJobPipelinePlan(curJob);
    const vaultMode = isVaultProject(curJob?.project_id);
    const exec = getLiveExecForJob(curJob);

    let rawStages = basePlan.stages.slice();
    if (
      !basePlan.fromPrompt &&
      exec?.stageInfo?.stageKind === "prompt_llm" &&
      !rawStages.some((s) => s.kind === "prompt_llm")
    ) {
      rawStages = [
        {
          key: "prompt_llm",
          kind: "prompt_llm",
          orderRank: 10,
          labelZh: "提示词扩写推理",
          labelEn: "Prompt Expansion",
          detailZh: "正在扩展提示词视觉细节…",
          detailEn: "Expanding prompt details…",
          coreNodeIds: [],
          expectedSteps: null,
        },
        ...rawStages,
      ];
    }

    const stages = rawStages.map((s) => {
      if (s.kind !== "archive") return s;
      return Object.assign({}, s, {
        labelZh: vaultMode ? "离线加密写入与归档" : "成品归档保存",
        labelEn: vaultMode ? "Encrypted Vault Archiving" : "Archiving Output",
        detailZh: vaultMode ? "正在分块加密写入当前离线加密项目…" : "正在拉取高清成品并保存至当前项目…",
        detailEn: vaultMode ? "Encrypting & saving to offline vault…" : "Saving high-res output to project…",
      });
    });
    const totalStages = stages.length;

    if (curJob?.status === "queued") {
      const rows = stages.map((s, idx) => ({
        key: s.key,
        index: idx,
        state: "pending",
        label: zh ? s.labelZh : s.labelEn,
        rightText: "0%",
        pct: 0,
        detail: "",
      }));
      return {
        rows,
        activeIdx: -1,
        totalStages,
        headerTitle: zh ? "正在排队等待执行…" : "Queued…",
        headerMeta: zh ? `共 ${totalStages} 个阶段` : `${totalStages} stages`,
        cardHeadTitle: zh ? `等待执行 (共 ${totalStages} 个阶段)` : `Queued (${totalStages} stages)`,
        elapsedText: formatJobElapsedClock(curJob),
        thumbTxt: zh ? "排队" : "Q",
        thumbBarPct: 0,
        liveOverlayText: zh ? `队列中有等待执行的任务` : "Job queued",
      };
    }

    if (curJob?.status === "archiving" || exec?.allComputeDone) {
      const archIdx = totalStages - 1;
      const archStage = stages[archIdx];
      const archDetail = zh ? archStage.detailZh : archStage.detailEn;
      const archLabel = zh ? archStage.labelZh : archStage.labelEn;
      const rows = stages.map((s, idx) => {
        if (idx < archIdx) {
          return {
            key: s.key,
            index: idx,
            state: "done",
            label: zh ? s.labelZh : s.labelEn,
            rightText: "100%",
            pct: 100,
            detail: "",
          };
        }
        return {
          key: s.key,
          index: idx,
          state: "active",
          label: archLabel,
          rightText: zh ? "进行中" : "Running",
          pct: null,
          detail: archDetail,
        };
      });
      const barPct = Math.min(99, Math.max(10, Math.round(((archIdx + 0.5) / totalStages) * 100)));
      return {
        rows,
        activeIdx: archIdx,
        totalStages,
        headerTitle: `${archLabel} · ${archDetail}`,
        headerMeta: `${zh ? `阶段 ${totalStages}/${totalStages}` : `Stage ${totalStages}/${totalStages}`}${curJob?.accelerator ? ` · ${curJob.accelerator}` : ""}`,
        cardHeadTitle: zh ? `执行阶段 (${totalStages} / ${totalStages})` : `Stage (${totalStages} / ${totalStages})`,
        elapsedText: formatJobElapsedClock(curJob),
        thumbTxt: `${totalStages}/${totalStages}`,
        thumbBarPct: barPct,
        liveOverlayText: zh ? `后台生成中 · 阶段 ${totalStages}/${totalStages} (${archLabel})` : `Running · ${totalStages}/${totalStages} (${archLabel})`,
      };
    }

    // Running on ComfyUI: latch completed stages by coreNodeIds completion AND strict rank barriers
    let mappedIdx = mapExecToStageIndex(stages, exec, basePlan);
    if (exec) {
      for (const s of stages) {
        if (s.kind === "archive") continue;
        if (Array.isArray(s.coreNodeIds) && s.coreNodeIds.length > 0) {
          if (s.coreNodeIds.every((nid) => exec.finishedNodes.has(String(nid)))) {
            exec.doneStageKeys.add(s.key);
          }
        }
      }
      if (mappedIdx >= 0) {
        const activeRank = stages[mappedIdx].orderRank;
        for (const s of stages) {
          if (s.orderRank < activeRank) {
            exec.doneStageKeys.add(s.key);
          }
        }
        exec.activeStageKey = stages[mappedIdx].key;
      }
      // Update monotonic stage percentage & step counts strictly from the active node's own liveStep
      const stepEvt = exec.liveStep;
      if (
        mappedIdx >= 0 &&
        stepEvt &&
        stepEvt.max > 1 &&
        (!stepEvt.nodeId || !exec.runningNodeId || stepEvt.nodeId === exec.runningNodeId)
      ) {
        const activeS = stages[mappedIdx];
        const rawPct = Math.min(100, Math.max(0, Math.round((stepEvt.value / stepEvt.max) * 100)));
        const prevPct = typeof exec.stagePcts[activeS.key] === "number" ? exec.stagePcts[activeS.key] : 0;
        if (rawPct >= prevPct) {
          exec.stagePcts[activeS.key] = rawPct;
          exec.stageSteps[activeS.key] = { value: stepEvt.value, max: stepEvt.max };
        }
      }
    }

    let activeIdx = mappedIdx;
    if (activeIdx < 0 && exec?.activeStageKey) {
      const prevIdx = stages.findIndex((s) => s.key === exec.activeStageKey && !exec.doneStageKeys.has(s.key));
      if (prevIdx >= 0) activeIdx = prevIdx;
    }
    if (activeIdx < 0 || (exec && exec.doneStageKeys.has(stages[activeIdx]?.key))) {
      activeIdx = stages.findIndex((s) => s.kind !== "archive" && !(exec && exec.doneStageKeys.has(s.key)));
      if (activeIdx < 0) activeIdx = Math.max(0, totalStages - 2);
    }

    const activeStage = stages[activeIdx];
    const stepRec = exec?.stageSteps?.[activeStage.key] || null;
    const latchedPct = exec && typeof exec.stagePcts[activeStage.key] === "number"
      ? exec.stagePcts[activeStage.key]
      : null;

    let activePct = null;
    let activeDetail = zh ? activeStage.detailZh : activeStage.detailEn;
    if (activeStage.kind === "sampler") {
      activePct = latchedPct != null ? latchedPct : 0;
      if (stepRec && stepRec.max > 1) {
        activeDetail = zh ? `第 ${stepRec.value} / ${stepRec.max} 步` : `Step ${stepRec.value} / ${stepRec.max}`;
      } else if (activeStage.expectedSteps && activeStage.expectedSteps > 1) {
        activeDetail = zh
          ? `正在装载模型权重，计算第 1 / ${activeStage.expectedSteps} 步…`
          : `Loading model weights & computing step 1 / ${activeStage.expectedSteps}…`;
      } else {
        activeDetail = zh ? "正在装载模型权重并准备首步采样…" : "Loading model weights & starting first step…";
      }
    } else if (latchedPct != null && stepRec && stepRec.max > 1) {
      activePct = latchedPct;
      if (activeStage.kind === "prompt_llm") {
        activeDetail = zh ? `推理进度 ${stepRec.value} / ${stepRec.max}` : `Tokens ${stepRec.value} / ${stepRec.max}`;
      } else if (activeStage.kind === "control_extract") {
        activeDetail = zh ? `特征提取 ${stepRec.value} / ${stepRec.max}` : `Frames ${stepRec.value} / ${stepRec.max}`;
      } else if (activeStage.kind === "decode") {
        activeDetail = zh ? `分块解码 ${stepRec.value} / ${stepRec.max}` : `Tiles ${stepRec.value} / ${stepRec.max}`;
      } else {
        activeDetail = `${stepRec.value} / ${stepRec.max}`;
      }
    }

    let doneCount = 0;
    const rows = stages.map((s, idx) => {
      const isDone = s.kind !== "archive" && (
        Boolean(exec && exec.doneStageKeys.has(s.key)) ||
        s.orderRank < activeStage.orderRank
      );
      if (isDone && idx !== activeIdx) {
        doneCount += 1;
        return {
          key: s.key,
          index: idx,
          state: "done",
          label: zh ? s.labelZh : s.labelEn,
          rightText: "100%",
          pct: 100,
          detail: "",
        };
      }
      if (idx === activeIdx) {
        return {
          key: s.key,
          index: idx,
          state: "active",
          label: zh ? s.labelZh : s.labelEn,
          rightText: typeof activePct === "number" ? `${activePct}%` : (zh ? "进行中" : "Running"),
          pct: activePct,
          detail: activeDetail,
        };
      }
      return {
        key: s.key,
        index: idx,
        state: "pending",
        label: zh ? s.labelZh : s.labelEn,
        rightText: "0%",
        pct: 0,
        detail: "",
      };
    });

    const activeLabel = zh ? activeStage.labelZh : activeStage.labelEn;
    const stageNum = activeIdx + 1;
    // Weight stages by realistic GPU wall-clock share so finishing lightweight setup/encode stages
    // never jumps the global bar to 50%-85% before the heavy sampling stage even starts.
    const samplerStagesCount = Math.max(1, stages.filter((s) => s.kind === "sampler").length);
    const weightOfStage = (s) => {
      if (s.kind === "sampler") return 66 / samplerStagesCount;
      if (s.kind === "decode") return basePlan.hasVideo ? 16 : 10;
      if (s.kind === "control_extract") return 8;
      if (s.kind === "prompt_llm") return 6;
      if (s.kind === "encode") return 6;
      return 4; // archive
    };
    let totalWeight = 0;
    let earnedWeight = 0;
    for (let i = 0; i < stages.length; i++) {
      const w = weightOfStage(stages[i]);
      totalWeight += w;
      const r = rows[i];
      if (r.state === "done") {
        earnedWeight += w;
      } else if (r.state === "active") {
        const frac = typeof r.pct === "number" ? (r.pct / 100) : 0.35;
        earnedWeight += w * frac;
      }
    }
    const monoBarPct = Math.min(98, Math.max(2, Math.round((earnedWeight / Math.max(1, totalWeight)) * 100)));
    const pctSuffix = typeof activePct === "number" ? ` (${activePct}%)` : "";

    return {
      rows,
      activeIdx,
      totalStages,
      headerTitle: `${activeLabel}${activeDetail ? ` · ${activeDetail}` : ""}${pctSuffix}`,
      headerMeta: `${zh ? `阶段 ${stageNum}/${totalStages}` : `Stage ${stageNum}/${totalStages}`}${curJob?.accelerator ? ` · ${curJob.accelerator}` : ""}`,
      cardHeadTitle: zh ? `执行阶段 (${stageNum} / ${totalStages})` : `Stage (${stageNum} / ${totalStages})`,
      elapsedText: formatJobElapsedClock(curJob),
      thumbTxt: `${stageNum}/${totalStages}`,
      thumbBarPct: monoBarPct,
      liveOverlayText: zh
        ? `后台生成中 · 阶段 ${stageNum}/${totalStages} (${activeLabel}${typeof activePct === "number" ? ` ${activePct}%` : ""})`
        : `Running · ${stageNum}/${totalStages} (${activeLabel}${typeof activePct === "number" ? ` ${activePct}%` : ""})`,
    };
  }

  function renderPipelineStageRowsHtml(rows) {
    return rows.map((r) => {
      if (r.state === "done") {
        return `
          <div class="easy-stage-row is-done">
            <div class="easy-stage-row-top">
              <span class="easy-stage-left">
                <span class="easy-stage-badge">✓</span>
                <span class="easy-stage-name" title="${esc(r.label)}">${esc(r.label)}</span>
              </span>
              <span class="easy-stage-pct">100%</span>
            </div>
          </div>
        `;
      }
      if (r.state === "active") {
        const isDet = typeof r.pct === "number";
        const barWidth = isDet ? Math.max(2, r.pct) : 38;
        return `
          <div class="easy-stage-row is-active">
            <div class="easy-stage-row-top">
              <span class="easy-stage-left">
                <span class="hunt-pulse"></span>
                <span class="easy-stage-name" title="${esc(r.label)}">${esc(r.label)}</span>
              </span>
              <span class="easy-stage-pct">${esc(r.rightText)}</span>
            </div>
            <div class="easy-progress-track" style="height:6px">
              <div class="easy-progress-fill ${isDet ? "" : "indeterminate"}" style="width:${barWidth}%"></div>
            </div>
            ${r.detail ? `<div class="easy-stage-detail" title="${esc(r.detail)}">${esc(r.detail)}</div>` : ""}
          </div>
        `;
      }
      return `
        <div class="easy-stage-row is-pending">
          <div class="easy-stage-row-top">
            <span class="easy-stage-left">
              <span class="easy-stage-badge">${r.index + 1}</span>
              <span class="easy-stage-name" title="${esc(r.label)}">${esc(r.label)}</span>
            </span>
            <span class="easy-stage-pct">0%</span>
          </div>
        </div>
      `;
    }).join("");
  }

  function isEnhancerRelatedFailure(job) {
    if (!job || job.status !== "failed") return false;
    const msg = String(job.error_message || "").toLowerCase();
    // Missing files, loader OSError, or GPU OOM are runtime/packaging errors, never prompt-enhancer refusals.
    if (/oserror|filenotfounderror|no such file|can't load|outofmemory|cuda out of memory/.test(msg)) {
      return false;
    }
    const sig = `${job.error_node || ""} ${msg}`.toLowerCase();
    return /jsonextract|textgenerate|kith3prompt|expanded_caption|jsondecodeerror|prompt.*enhanc/.test(sig);
  }

  function scheduleProgressRender() {
    if (st._progRaf) return;
    st._progRaf = requestAnimationFrame(() => {
      st._progRaf = 0;
      renderStageAndFilmstrip(true);
    });
  }

  function renderStageAndFilmstrip(progressOnly = false, passive = false) {
    const preview = url => passive ? window.previewSource(url, true) : url;
    const heroEl = $("easy-hero-viewport");
    const stripEl = $("easy-filmstrip");
    const fnameEl = $("easy-stage-fname");
    const metaEl = $("easy-stage-meta");
    const actsEl = $("easy-stage-actions");
    if (!heroEl || !stripEl) return;

    const activeJobs = st.jobs.filter((j) => ["running", "archiving", "queued"].includes(j.status));
    const historyJobs = st.jobs.filter((j) =>
      (j.status === "completed" && Array.isArray(j.outputs) && j.outputs.length > 0) ||
      j.status === "failed"
    );
    const allDisplay = [...activeJobs, ...historyJobs];

    const matchedSel = st.selectedJobId
      ? allDisplay.find((j) => j.id === st.selectedJobId || j.client_prompt_id === st.selectedJobId)
      : null;
    if (!matchedSel) {
      const preferred = activeJobs[0] || historyJobs.find((j) => j.status === "completed") || historyJobs[0] || null;
      st.selectedJobId = preferred ? preferred.id : "";
      st.selectedOutIdx = 0;
    } else if (st.selectedJobId !== matchedSel.id) {
      st.selectedJobId = matchedSel.id;
    }

    const curJob = allDisplay.find((j) => j.id === st.selectedJobId) || null;
    if (!progressOnly) metaEl?.classList.toggle("h3-result", curJob?.workflow_id === "h3-continue" && curJob.status === "completed");

    // Build structural signature for filmstrip so 40 <img> thumbnails are NOT destroyed 100x/sec during progress!
    const filmSig = allDisplay.map((j) => {
      const o0 = (j.outputs && j.outputs[0]) || null;
      return `${j.id}:${j.status}:${curJob?.id === j.id ? 1 : 0}:${o0 ? `${o0.id}:${o0.thumb_url || ""}` : ""}:${j.warning_message ? 1 : 0}`;
    }).join("|") + `|${isZh() ? "zh" : "en"}`;

    if (st._filmstripSig !== filmSig) {
      st._filmstripSig = filmSig;
      const filmParts = [];
      activeJobs.forEach((aj) => {
        const pView = evaluateJobStagePipeline(aj);
        const pctTxt = pView.thumbTxt;
        const barWidth = pView.thumbBarPct;
        const previewSrc = getLivePreviewUrlForJob(aj);
        filmParts.push(`
          <button type="button" class="easy-thumb-btn ${curJob?.id === aj.id ? "active" : ""}" data-job-id="${esc(aj.id)}" data-running-pill="${esc(aj.id)}" data-out-idx="0" title="${esc(aj.prompt_text || aj.id)}">
            <div class="easy-thumb-running">
              <img class="easy-thumb-latent" src="${previewSrc ? esc(previewSrc) : ""}" alt="" ${previewSrc ? "" : "hidden"}>
              <span class="easy-thumb-pct-txt">${esc(pctTxt)}</span>
              <div class="easy-thumb-pbar"><span class="easy-thumb-pbar-fill" style="width:${barWidth}%"></span></div>
            </div>
          </button>
        `);
      });
      if (activeJobs.length > 0 && historyJobs.length > 0) {
        filmParts.push('<div class="easy-film-divider"></div>');
      }
      historyJobs.forEach((hj) => {
        const isSel = curJob?.id === hj.id;
        if (hj.status === "failed") {
          filmParts.push(`
            <button type="button" class="easy-thumb-btn is-failed ${isSel ? "active" : ""}" data-job-id="${esc(hj.id)}" data-out-idx="0" title="${esc(hj.error_message || hj.prompt_text || hj.id)}">
              <div class="easy-thumb-failed"><span>${isZh() ? "失败" : "ERR"}</span></div>
            </button>
          `);
          return;
        }
        const outs = hj.outputs || [];
        const out0 = outs[0];
        if (!out0) return;
        const isVid = isVideoMimeOrName(out0.mime, out0.filename);
        const fullSrc = preview(out0.url || `/_gate/archive/assets/${encodeURIComponent(out0.id)}`);
        const thumbSrc = preview(out0.thumb_url || (isVid || out0.has_thumb ? `/_gate/archive/thumbs/${encodeURIComponent(out0.id)}` : "")) || fullSrc;
        filmParts.push(`
          <button type="button" class="easy-thumb-btn ${isSel ? "active" : ""}" data-job-id="${esc(hj.id)}" data-out-idx="0" title="${esc(out0.filename || "")}">
            ${isVid
              ? `<img src="${esc(thumbSrc)}" alt="" loading="lazy" decoding="async" onerror="this.remove()">`
              : `<img src="${esc(thumbSrc)}" data-fallback-src="${esc(fullSrc)}" onerror="if(this.dataset.fallbackSrc&&this.src!==new window.URL(this.dataset.fallbackSrc,location.origin).href)this.src=this.dataset.fallbackSrc" alt="" loading="lazy" decoding="async">`}
            ${isVid ? '<span class="easy-thumb-tag">▶</span>' : (outs.length > 1 ? `<span class="easy-thumb-tag">×${outs.length}</span>` : "")}
          </button>
        `);
      });
      stripEl.innerHTML = filmParts.join("");
      stripEl.querySelectorAll(".easy-thumb-btn").forEach((b) => {
        b.onclick = () => {
          st.selectedJobId = b.dataset.jobId;
          st.selectedOutIdx = Number(b.dataset.outIdx || 0);
          renderStageAndFilmstrip(false);
        };
      });
    } else if (activeJobs.length > 0) {
      // Update active running pill progress in-place without touching any historical <img> nodes!
      activeJobs.forEach((aj) => {
        const pill = stripEl.querySelector(`[data-running-pill="${cssEsc(aj.id)}"]`);
        if (!pill) return;
        const pView = evaluateJobStagePipeline(aj);
        const txtEl = pill.querySelector(".easy-thumb-pct-txt");
        if (txtEl && txtEl.textContent !== pView.thumbTxt) txtEl.textContent = pView.thumbTxt;
        const fillEl = pill.querySelector(".easy-thumb-pbar-fill");
        if (fillEl) fillEl.style.width = `${pView.thumbBarPct}%`;
        const latImg = pill.querySelector(".easy-thumb-latent");
        if (latImg) {
          const previewSrc = getLivePreviewUrlForJob(aj);
          if (previewSrc) {
            if (latImg.getAttribute("src") !== previewSrc) latImg.src = previewSrc;
            latImg.hidden = false;
          } else {
            latImg.hidden = true;
          }
        }
      });
    }

    // Render Hero Stage
    if (!curJob) {
      st._heroRunningJobId = "";
      if (fnameEl) fnameEl.textContent = isZh() ? "准备就绪" : "Ready";
      if (metaEl) metaEl.textContent = "";
      if (actsEl) actsEl.innerHTML = "";
      clearHeroZoomState(heroEl);
      heroEl.innerHTML = `<div class="easy-hero-empty"><span>${isZh() ? "在左侧输入提示词并点击「运行」，生成结果与历史缩略图将显示在这里" : "Enter a prompt and click Run to see outputs here."}</span></div>`;
      return;
    }

    if (["running", "archiving", "queued"].includes(curJob.status)) {
      const pView = evaluateJobStagePipeline(curJob);
      if (fnameEl && fnameEl.textContent !== pView.headerTitle) fnameEl.textContent = pView.headerTitle;
      if (metaEl && metaEl.textContent !== pView.headerMeta) metaEl.textContent = pView.headerMeta;
      const previewSrc = getLivePreviewUrlForJob(curJob);
      const showPreview = Boolean(previewSrc);
      const stagesSig = pView.rows.map((r) => `${r.key}:${r.label}:${r.state}:${r.rightText}:${r.pct ?? "i"}:${r.detail}`).join("|");

      // Fast path: update stage list & elapsed clock in-place without destroying Cancel button!
      if (st._heroRunningJobId === curJob.id && heroEl.querySelector(".easy-progress-stage")) {
        const cbBtn = $("easy-cancel-job-btn");
        const cancelTxt = isZh() ? "取消" : "Cancel";
        if (cbBtn && cbBtn.textContent !== cancelTxt) cbBtn.textContent = cancelTxt;
        const stageWrap = heroEl.querySelector(".easy-progress-stage");
        if (stageWrap) stageWrap.classList.toggle("has-preview", showPreview);
        const cardTitleEl = heroEl.querySelector("#easy-progress-card-title");
        if (cardTitleEl && cardTitleEl.textContent !== pView.cardHeadTitle) {
          cardTitleEl.textContent = pView.cardHeadTitle;
        }
        const elapsedEl = heroEl.querySelector("#easy-progress-elapsed");
        if (elapsedEl && elapsedEl.textContent !== pView.elapsedText) {
          elapsedEl.textContent = pView.elapsedText;
        }
        if (st._heroStagesSig !== stagesSig) {
          st._heroStagesSig = stagesSig;
          const listEl = heroEl.querySelector("#easy-stages-list");
          if (listEl) listEl.innerHTML = renderPipelineStageRowsHtml(pView.rows);
        }
        const heroLat = heroEl.querySelector(".easy-latent-preview");
        if (heroLat) {
          if (showPreview) {
            if (heroLat.getAttribute("src") !== previewSrc) heroLat.src = previewSrc;
            heroLat.hidden = false;
          } else {
            heroLat.hidden = true;
          }
        }
        return;
      }

      st._heroRunningJobId = curJob.id;
      st._heroStagesSig = stagesSig;
      if (actsEl) {
        actsEl.innerHTML = `<button type="button" class="arch-btn" id="easy-cancel-job-btn" style="color:var(--bad);border-color:rgba(255,107,74,.4)">${isZh() ? "取消" : "Cancel"}</button>`;
        const cb = $("easy-cancel-job-btn");
        if (cb) {
          cb.onclick = async () => {
            try {
              const canceled = await gateApi(`/_gate/jobs/${encodeURIComponent(curJob.id)}/cancel`, { method: "POST" });
              invalidateJobExecutionCache(curJob, canceled);
              await refreshEasyJobs();
            } catch (e) { alert(e.message); }
          };
        }
      }
      clearHeroZoomState(heroEl);
      heroEl.innerHTML = `
        <div class="easy-progress-stage ${showPreview ? "has-preview" : ""}">
          <img class="easy-latent-preview" src="${showPreview ? esc(previewSrc) : ""}" alt="实时采样预览" ${showPreview ? "" : "hidden"}>
          <div class="easy-progress-card">
            <div class="easy-progress-card-head">
              <span class="easy-progress-card-title" id="easy-progress-card-title">${esc(pView.cardHeadTitle)}</span>
              <span class="easy-progress-elapsed" id="easy-progress-elapsed">${esc(pView.elapsedText)}</span>
            </div>
            <div class="easy-stage-list" id="easy-stages-list">${renderPipelineStageRowsHtml(pView.rows)}</div>
          </div>
        </div>
      `;
      return;
    }

    st._heroRunningJobId = "";
    st._heroStagesSig = "";
    const primaryActiveJob = activeJobs.find((j) => j.status === "running" || j.status === "archiving") || activeJobs[0] || null;
    if (progressOnly) {
      const liveBannerSpan = heroEl.querySelector(".easy-live-overlay-txt");
      if (liveBannerSpan && primaryActiveJob) {
        liveBannerSpan.textContent = evaluateJobStagePipeline(primaryActiveJob).liveOverlayText;
      }
      return;
    }

    if (curJob.status === "failed") {
      const enhWidget = st.widgets.find(isEnhancerWidget) || null;
      const isEnhErr = isEnhancerRelatedFailure(curJob);
      const nodeInfo = curJob.error_node
        ? (isZh() ? ` · 节点 ${curJob.error_node}` : ` · Node ${curJob.error_node}`)
        : "";
      if (fnameEl) fnameEl.textContent = (isZh() ? "生成失败" : "Generation Failed") + nodeInfo;
      if (metaEl) {
        const mParts = [];
        if (curJob.accelerator) mParts.push(curJob.accelerator);
        if (curJob.elapsed_s != null) mParts.push(`${Number(curJob.elapsed_s).toFixed(1)}s`);
        metaEl.textContent = mParts.join(" · ");
      }
      if (actsEl) {
        actsEl.innerHTML = `<button type="button" class="arch-btn" id="easy-open-lb-btn">${isZh() ? "详情" : "Details"}</button>`;
        const lbBtn = $("easy-open-lb-btn");
        if (lbBtn) {
          lbBtn.onclick = () => {
            if (typeof window.openLightbox === "function") window.openLightbox(curJob.id, curJob);
          };
        }
      }
      const errTitle = isEnhErr && st.h3
        ? (isZh() ? "提示词润色未完成" : "Auto-Polish failed") : isEnhErr
        ? (isZh() ? "提示词增强模型未返回有效描述（可能触发了扩写模型的内容限制）" : "Prompt Enhancer failed to return valid caption (likely triggered LLM content limit)")
        : (isZh() ? `执行中断${curJob.error_node ? ` · ${curJob.error_node}` : ""}` : `Execution Error${curJob.error_node ? ` · ${curJob.error_node}` : ""}`);
      const isOom = /outofmemory|cuda out of memory/i.test(curJob.error_message || "");
      const errSub = isEnhErr && st.h3
        ? (isZh() ? "可重试，或关闭润色使用原文。" : "Retry or turn off Auto-Polish to use your original prompt.") : isEnhErr
        ? (isZh() ? "可点「直接重试」，或关闭提示词增强后再试。" : "Retry with a new enhancer seed, or turn off Prompt Enhancer to send your prompt straight to the image model.")
        : (isOom
          ? st.h3
            ? (isZh() ? `显存不足，请调低「${st.h3.video() ? "成片分辨率" : "画面清晰度"}」后点击「运行」。` : "Out of memory. Lower the resolution and click Run.")
            : (isZh() ? "当前分辨率超出显卡可用显存，建议在左侧调低「画面清晰度」后点击「运行」。" : "Current resolution exceeded VRAM; lower Megapixels on the left and click Run.")
          : "");
      const errDetail = curJob.error_message || (isZh() ? "节点运行异常，请点击右上角「详情」查看记录。" : "Execution failed.");

      clearHeroZoomState(heroEl);
      heroEl.innerHTML = `
        <div class="easy-error-stage">
          <div class="easy-error-card">
            <div class="easy-error-title">${esc(errTitle)}</div>
            ${errSub ? `<div class="easy-error-sub">${esc(errSub)}</div>` : ""}
            <div class="easy-error-detail">${esc(errDetail)}</div>
            <div class="easy-error-actions">
              ${isEnhErr ? `
                <button type="button" class="easy-err-primary-btn" id="easy-err-disable-retry">
                  ${isZh() ? "关闭提示词增强并重新运行" : "Disable Enhancer & Retry"}
                </button>
              ` : ""}
              <button type="button" class="${isEnhErr ? "arch-btn" : "easy-err-primary-btn"}" id="easy-err-plain-retry">
                ${isEnhErr ? (isZh() ? "直接重试" : "Retry As-Is") : (isZh() ? "按原参数重试" : "Re-run")}
              </button>
              <button type="button" class="arch-btn" id="easy-err-open-logs">
                ${isZh() ? "查看运行日志" : "Runtime Logs"}
              </button>
            </div>
          </div>
        </div>
      `;
      const openLogsBtn = $("easy-err-open-logs");
      if (openLogsBtn) {
        openLogsBtn.onclick = () => {
          const hasErrLogs = st.runtimeLogs.some((r) => r.lvl === "ERROR" || r.lvl === "WARN");
          openSessionPopoverLogs(hasErrLogs ? "err" : "all");
        };
      }
      const disRetryBtn = $("easy-err-disable-retry");
      if (disRetryBtn) {
        disRetryBtn.onclick = async () => {
          disRetryBtn.disabled = true;
          if (!st.h3?.video()) {
            st.enhancerPref = false;
            saveEnhancerPref(false);
          }
          if (enhWidget) {
            setWidgetVal(enhWidget, false, true);
            syncMobileQuickBar();
          }
          try {
            const retried = await gateApi(`/_gate/jobs/${encodeURIComponent(curJob.id)}/retry`, {
              method: "POST",
              body: JSON.stringify({ disable_enhancer: true }),
            });
            invalidateJobExecutionCache(curJob, retried);
            if (retried?.id) st.selectedJobId = retried.id;
            await refreshEasyJobs();
          } catch (e) {
            alert(e.message);
          } finally {
            disRetryBtn.disabled = false;
          }
        };
      }
      const plainRetryBtn = $("easy-err-plain-retry");
      if (plainRetryBtn) {
        plainRetryBtn.onclick = async () => {
          plainRetryBtn.disabled = true;
          try {
            const retried = await gateApi(`/_gate/jobs/${encodeURIComponent(curJob.id)}/retry`, {
              method: "POST",
              body: JSON.stringify({ disable_enhancer: false }),
            });
            invalidateJobExecutionCache(curJob, retried);
            if (retried?.id) st.selectedJobId = retried.id;
            await refreshEasyJobs();
          } catch (e) {
            alert(e.message);
          } finally {
            plainRetryBtn.disabled = false;
          }
        };
      }
      return;
    }

    const outs = curJob.outputs || [];
    const out = outs[Math.min(st.selectedOutIdx, outs.length - 1)] || outs[0];
    const assetUrl = `/_gate/archive/assets/${encodeURIComponent(out.id)}`;
    const isVid = isVideoMimeOrName(out.mime, out.filename);

    if (fnameEl) fnameEl.textContent = out.filename || curJob.id;
    if (metaEl) {
      const mParts = [];
      if (curJob.accelerator) mParts.push(curJob.accelerator);
      if (curJob.elapsed_s != null) mParts.push(`${Number(curJob.elapsed_s).toFixed(1)}s`);
      metaEl.textContent = mParts.join(" · ");
    }

    if (actsEl) {
      actsEl.innerHTML = `
        ${!isVid ? `<button type="button" class="arch-btn" id="easy-fs-btn">${isZh() ? "全屏" : "Fullscreen"}</button>` : ""}
        ${!isVid ? `<button type="button" class="arch-btn" id="easy-use-ref-btn">${isZh() ? "用作参考图" : "Use as Ref"}</button>` : ""}
        ${isVid && canContinueVideo() ? `<button type="button" class="arch-btn" id="easy-use-ref-btn">${isZh() ? "用此视频续接" : "Continue video"}</button>` : ""}
        <button type="button" class="arch-btn" id="easy-open-lb-btn">${isZh() ? "详情" : "Details"}</button>
        <a class="arch-btn primary" href="${esc(assetUrl)}?download=1" download="${esc(out.filename || "output")}">${isZh() ? "下载" : "Download"}</a>
      `;
      const fsBtn = $("easy-fs-btn");
      if (fsBtn) fsBtn.onclick = () => openEasyFullscreen(assetUrl, `${out.filename || "output"}${metaEl?.textContent ? ` · ${metaEl.textContent}` : ""}`);
      const refBtn = $("easy-use-ref-btn");
      if (refBtn) refBtn.onclick = () => useCurrentOutputAsReference(out);
      const lbBtn = $("easy-open-lb-btn");
      if (lbBtn) lbBtn.onclick = () => {
        if (typeof window.openLightbox === "function") window.openLightbox(curJob.id, curJob);
      };
    }

    const liveBanner = primaryActiveJob
      ? `<div class="easy-live-overlay"><span class="hunt-pulse"></span><span class="easy-live-overlay-txt">${esc(evaluateJobStagePipeline(primaryActiveJob).liveOverlayText)}</span></div>`
      : "";

    const warnBanner = curJob.warning_message
      ? `
        <div class="easy-warn-overlay">
          <div class="easy-warn-txt">${esc(curJob.warning_message)}</div>
        </div>
      `
      : "";

    const zoomBarHtml = !isVid
      ? `
        <div class="easy-zoom-bar" id="easy-inline-zbar">
          <button type="button" class="easy-zoom-btn" data-ez="out" title="${isZh() ? "缩小" : "Zoom out"}">−</button>
          <button type="button" class="easy-zoom-btn" data-ez="fit" id="easy-inline-zpct" title="${isZh() ? "恢复适配" : "Fit"}">${isZh() ? "适配" : "Fit"}</button>
          <button type="button" class="easy-zoom-btn" data-ez="in" title="${isZh() ? "放大" : "Zoom in"}">+</button>
          <span class="easy-zoom-sep"></span>
          <button type="button" class="easy-zoom-btn" data-ez="1to1" title="${isZh() ? "1:1 原图" : "1:1 Original"}">1:1</button>
          <button type="button" class="easy-zoom-btn" data-ez="fs" title="${isZh() ? "全屏查看" : "Fullscreen"}">${isZh() ? "全屏" : "Full"}</button>
        </div>
      `
      : "";

    const sameZoomAsset = !isVid && heroEl.dataset.zoomAssetUrl === assetUrl;
    heroEl.classList.toggle("has-zoom-img", !isVid);
    heroEl.classList.toggle("has-bottom-overlay", Boolean(curJob.warning_message || activeJobs.length > 0));
    heroEl.dataset.zoomAssetUrl = isVid ? "" : assetUrl;
    heroEl.dataset.zoomAssetTitle = `${out.filename || "output"}${metaEl?.textContent ? ` · ${metaEl.textContent}` : ""}`;

    const player = isVid && heroEl.querySelector("video");
    if (player && (player.getAttribute("src") === assetUrl || player.getAttribute("src") === assetUrl + "?progress_sync=1")) {
      // Refresh banners without restarting playback on every status update.
      heroEl.querySelectorAll(".easy-live-overlay,.easy-warn-overlay").forEach((el) => el.remove());
      if (warnBanner || liveBanner) heroEl.insertAdjacentHTML("beforeend", warnBanner + liveBanner);
    } else {
      heroEl.innerHTML = (isVid
        ? `<video src="${esc(preview(assetUrl))}" controls playsinline loop preload="${curJob.workflow_id === "h3-continue" ? "metadata" : "none"}" ${out.thumb_url ? `poster="${esc(preview(out.thumb_url))}"` : ""}></video>`
        : `<img class="easy-zoom-img" src="${esc(preview(assetUrl))}" alt="${esc(out.filename || "")}">`) + zoomBarHtml + warnBanner + liveBanner;
    }

    if (isVid && curJob.workflow_id === "h3-continue" && metaEl) {
      const video = heroEl.querySelector("video");
      const showDuration = () => {
        if (video !== heroEl.querySelector("video") || !video.videoWidth || !Number.isFinite(video.duration)) return;
        const duration = Number(video.duration.toFixed(2));
        metaEl.textContent = `${isZh() ? `成片 ${duration} 秒` : `${duration}s video`} · ${video.videoWidth} × ${video.videoHeight}`;
      };
      if (video?.readyState >= 1) showDuration();
      else if (video) video.onloadedmetadata = showDuration;
    }

    if (!isVid) {
      const zCtrl = ensureHeroZoomController(heroEl);
      if (!sameZoomAsset) zCtrl.reset();
      else zCtrl.apply();
    } else {
      clearHeroZoomState(heroEl);
    }

  }

  // ── Easy Mode Image Zoom, Pan & Fullscreen Viewer ────────────────────────
  function createPanZoomController(vpEl, getImgEl, getPctEl, onFullscreen) {
    const z = { scale: 1, tx: 0, ty: 0, dragging: false, sx: 0, sy: 0, stx: 0, sty: 0 };
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    function apply() {
      const imgEl = getImgEl();
      if (!imgEl) {
        vpEl.classList.remove("is-zoomed", "is-dragging");
        return;
      }
      imgEl.style.transform = `translate(${z.tx}px, ${z.ty}px) scale(${z.scale})`;
      vpEl.classList.toggle("is-zoomed", z.scale > 1.01);
      vpEl.classList.toggle("is-dragging", z.dragging);
      const pctEl = getPctEl();
      if (pctEl) {
        pctEl.textContent = Math.abs(z.scale - 1) < 0.02
          ? (isZh() ? "适配" : "Fit")
          : `${Math.round(z.scale * 100)}%`;
      }
    }
    function reset() {
      z.scale = 1;
      z.tx = 0;
      z.ty = 0;
      z.dragging = false;
      apply();
    }
    function zoomTo(nextScale, cx, cy) {
      if (!getImgEl()) return;
      const clamped = clamp(nextScale, 1, 8);
      if (clamped <= 1.01) {
        reset();
        return;
      }
      const rect = vpEl.getBoundingClientRect();
      const ox = (cx != null ? cx - rect.left : rect.width / 2) - rect.width / 2;
      const oy = (cy != null ? cy - rect.top : rect.height / 2) - rect.height / 2;
      const ratio = clamped / z.scale;
      z.tx = ox - (ox - z.tx) * ratio;
      z.ty = oy - (oy - z.ty) * ratio;
      z.scale = clamped;
      apply();
    }
    function zoom1to1() {
      const imgEl = getImgEl();
      if (!imgEl) return;
      const nw = imgEl.naturalWidth || 0;
      const rect = imgEl.getBoundingClientRect();
      const dispW = rect.width / z.scale;
      if (nw > 0 && dispW > 0 && nw > dispW) {
        zoomTo(Math.min(8, nw / dispW));
      } else {
        zoomTo(2);
      }
    }
    vpEl.addEventListener("wheel", (e) => {
      if (!getImgEl() || e.target.closest(".easy-zoom-bar, .easy-warn-overlay")) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.22 : 1 / 1.22;
      zoomTo(z.scale * factor, e.clientX, e.clientY);
    }, { passive: false });
    vpEl.addEventListener("dblclick", (e) => {
      if (!getImgEl() || e.target.closest(".easy-zoom-bar, .easy-warn-overlay, button, a")) return;
      if (z.scale > 1.05) reset();
      else zoomTo(2.2, e.clientX, e.clientY);
    });
    vpEl.addEventListener("pointerdown", (e) => {
      if (!getImgEl() || e.button !== 0 || z.scale <= 1.01 || e.target.closest(".easy-zoom-bar, .easy-warn-overlay, button, a")) return;
      z.dragging = true;
      z.sx = e.clientX;
      z.sy = e.clientY;
      z.stx = z.tx;
      z.sty = z.ty;
      try { vpEl.setPointerCapture(e.pointerId); } catch (_) { /* ignore */ }
      apply();
    });
    vpEl.addEventListener("pointermove", (e) => {
      if (!z.dragging) return;
      z.tx = z.stx + (e.clientX - z.sx);
      z.ty = z.sty + (e.clientY - z.sy);
      apply();
    });
    const endDrag = () => {
      if (!z.dragging) return;
      z.dragging = false;
      apply();
    };
    vpEl.addEventListener("pointerup", endDrag);
    vpEl.addEventListener("pointercancel", endDrag);
    vpEl.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-ez]");
      if (!btn) return;
      e.stopPropagation();
      const act = btn.dataset.ez;
      if (act === "in") zoomTo(z.scale * 1.35);
      else if (act === "out") zoomTo(z.scale / 1.35);
      else if (act === "fit") reset();
      else if (act === "1to1") zoom1to1();
      else if (act === "fs" && typeof onFullscreen === "function") onFullscreen();
    });
    return { apply, reset };
  }

  let _heroZoomCtrl = null;
  function clearHeroZoomState(heroEl) {
    if (!heroEl) return;
    heroEl.classList.remove("has-zoom-img", "has-bottom-overlay", "is-zoomed", "is-dragging");
    heroEl.dataset.zoomAssetUrl = "";
    heroEl.dataset.zoomAssetTitle = "";
    if (_heroZoomCtrl) _heroZoomCtrl.reset();
  }
  function ensureHeroZoomController(heroEl) {
    if (_heroZoomCtrl) return _heroZoomCtrl;
    _heroZoomCtrl = createPanZoomController(
      heroEl,
      () => heroEl.querySelector("img.easy-zoom-img"),
      () => $("easy-inline-zpct"),
      () => {
        if (heroEl.dataset.zoomAssetUrl) {
          openEasyFullscreen(heroEl.dataset.zoomAssetUrl, heroEl.dataset.zoomAssetTitle || "");
        }
      },
    );
    return _heroZoomCtrl;
  }

  let _fsZoomCtrl = null;
  function ensureEasyFullscreenModal() {
    let modal = $("easy-fs-modal");
    if (modal) return modal;
    modal = document.createElement("div");
    modal.id = "easy-fs-modal";
    modal.className = "easy-fs-modal";
    modal.hidden = true;
    modal.innerHTML = `
      <div class="easy-fs-head">
        <span class="easy-fs-title" id="easy-fs-title"></span>
        <button type="button" class="easy-fs-close" id="easy-fs-close"></button>
      </div>
      <div class="easy-fs-body" id="easy-fs-body">
        <img id="easy-fs-img" alt="fullscreen preview" />
        <div class="easy-zoom-bar" id="easy-fs-zbar">
          <button type="button" class="easy-zoom-btn" data-ez="out">−</button>
          <button type="button" class="easy-zoom-btn" data-ez="fit" id="easy-fs-zpct"></button>
          <button type="button" class="easy-zoom-btn" data-ez="in">+</button>
          <span class="easy-zoom-sep"></span>
          <button type="button" class="easy-zoom-btn" data-ez="1to1">1:1</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    const closeFn = () => {
      modal.hidden = true;
      window.dispatchEvent(new Event("kit-fullscreen-change"));
    };
    $("easy-fs-close").onclick = closeFn;
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !modal.hidden) closeFn();
    });
    _fsZoomCtrl = createPanZoomController(
      $("easy-fs-body"),
      () => $("easy-fs-img"),
      () => $("easy-fs-zpct"),
      null,
    );
    return modal;
  }

  function openEasyFullscreen(url, title) {
    if (!url) return;
    closeFloatingMenus();
    const modal = ensureEasyFullscreenModal();
    const titleEl = $("easy-fs-title");
    const closeBtn = $("easy-fs-close");
    const imgEl = $("easy-fs-img");
    if (titleEl) titleEl.textContent = title || "";
    if (closeBtn) closeBtn.textContent = isZh() ? "退出全屏 (Esc)" : "Close (Esc)";
    if (imgEl) imgEl.src = url;
    modal.hidden = false;
    window.dispatchEvent(new Event("kit-fullscreen-change"));
    if (_fsZoomCtrl) _fsZoomCtrl.reset();
  }

  // ── 10-Provider Notification Settings Modal ──────────────────────────────
  async function loadNotificationSettings() {
    try {
      const res = await gateApi("/_gate/notifications/settings");
      st.providers = Array.isArray(res.providers) ? res.providers : [];
      st.notifyPrefs = Object.assign({}, st.notifyPrefs, res.prefs || {});
      st.channels = Array.isArray(res.channels) ? res.channels : [];
      st.canManageNotify = res.can_manage !== false;
      st.notifyLoaded = true;
      renderNotifyModal();
    } catch (e) {
      setNotifyFeedback(false, e.message);
    }
  }

  function setNotifyFeedback(ok, msg) {
    const el = $("ntf-feedback");
    if (!el) return;
    if (!msg) {
      el.className = "ntf-msg";
      el.textContent = "";
      return;
    }
    el.className = "ntf-msg " + (ok ? "ok" : "err");
    el.textContent = msg;
  }

  function openChannelEditor(channel = null) {
    setNotifyFeedback(true, "");
    st.editorOpen = true;
    if (channel) {
      st.editingChannelId = channel.id;
      st.editorType = channel.type;
      st.editorName = channel.name;
      st.editorEnabled = channel.enabled !== false;
      st.editorConfig = JSON.parse(JSON.stringify(channel.config || {}));
    } else {
      st.editingChannelId = null;
      st.editorType = (st.providers[0] && st.providers[0].type) || "bark";
      st.editorName = "";
      st.editorEnabled = true;
      st.editorConfig = st.editorType === "custom-http"
        ? { method: "POST", url: "", bodyType: "json", bodyTemplate: "", parameters: [{ key: "title", value: "{{title}}" }, { key: "body", value: "{{body}}" }], queryParams: [], headers: [] }
        : (st.editorType === "ntfy" ? { serverUrl: "https://ntfy.sh" } : {});
    }
    renderNotifyModal();
  }

  function collectEditorPayload() {
    const name = ($("ntf-ed-name")?.value || "").trim();
    const type = $("ntf-ed-type")?.value || st.editorType;
    const enabled = Boolean($("ntf-ed-enabled")?.checked);
    const prov = st.providers.find((p) => p.type === type);
    const config = {};

    if (prov && prov.configMode === "custom-http") {
      config.method = $("ntf-http-method")?.value || "POST";
      config.url = ($("ntf-http-url")?.value || "").trim();
      config.bodyType = $("ntf-http-bodytype")?.value || "json";
      config.bodyTemplate = $("ntf-http-bodytpl")?.value || "";
      for (const sec of ["parameters", "queryParams", "headers"]) {
        const rows = [];
        document.querySelectorAll(`[data-http-sec="${sec}"]`).forEach((row) => {
          const k = (row.querySelector(".http-k")?.value || "").trim();
          const v = row.querySelector(".http-v")?.value ?? "";
          if (k) rows.push({ key: k, value: v });
        });
        config[sec] = rows;
      }
    } else if (prov) {
      for (const f of (prov.fields || [])) {
        const inp = document.querySelector(`[data-ntf-field="${f.key}"]`);
        if (inp) config[f.key] = inp.value;
      }
    }
    return { name, type, enabled, config };
  }

  function renderCustomHttpEditor() {
    const cfg = st.editorConfig || {};
    const renderPairs = (sec, title) => {
      const list = Array.isArray(cfg[sec]) ? cfg[sec] : [];
      const rows = list.map((p, idx) => `
        <div class="ntf-pair-row" data-http-sec="${sec}">
          <input type="text" class="easy-input http-k" placeholder="参数名" value="${esc(p.key || "")}">
          <input type="text" class="easy-input http-v" placeholder="支持 {{title}} {{body}}" value="${esc(p.value ?? "")}">
          <button type="button" class="arch-btn" data-del-pair="${sec}:${idx}">删除</button>
        </div>
      `).join("");
      return `
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${esc(title)}</span>
            <button type="button" class="arch-btn" data-add-pair="${sec}">+ 添加参数</button>
          </div>
          <div class="ntf-pairs-box">${rows}</div>
        </div>
      `;
    };

    return `
      <div class="ntf-grid-2">
        <div class="easy-field">
          <label class="easy-lbl">请求方法</label>
          <select id="ntf-http-method" class="easy-select">
            ${["POST", "GET", "PUT", "PATCH"].map((m) => `<option value="${m}" ${(cfg.method || "POST") === m ? "selected" : ""}>${m}</option>`).join("")}
          </select>
        </div>
        <div class="easy-field">
          <label class="easy-lbl">正文格式</label>
          <select id="ntf-http-bodytype" class="easy-select">
            ${[["json", "JSON"], ["form", "Form 表单"], ["text", "纯文本"], ["none", "无正文"]].map(([v, l]) => `<option value="${v}" ${(cfg.bodyType || "json") === v ? "selected" : ""}>${l}</option>`).join("")}
          </select>
        </div>
      </div>
      <div class="easy-field">
        <label class="easy-lbl">请求 URL *</label>
        <input type="url" id="ntf-http-url" class="easy-input" placeholder="https://example.com/webhook" value="${esc(cfg.url || "")}">
      </div>
      ${renderPairs("parameters", "请求参数")}
      ${renderPairs("headers", "请求头 (可选)")}
      ${renderPairs("queryParams", "URL 查询参数 (可选)")}
      <div class="easy-field">
        <label class="easy-lbl">自定义正文模板 (可选，留空则按上方请求参数自动生成)</label>
        <textarea id="ntf-http-bodytpl" class="easy-textarea" rows="2" placeholder='例如 {"title":"{{title}}","content":"{{body}}"}'>${esc(cfg.bodyTemplate || "")}</textarea>
      </div>
    `;
  }

  function renderProviderFields(prov) {
    if (!prov) return "";
    if (prov.configMode === "custom-http") return renderCustomHttpEditor();
    const cfg = st.editorConfig || {};
    return `<div class="ntf-grid-2">` + (prov.fields || []).map((f) => {
      const val = cfg[f.key] ?? "";
      const reqMark = f.required ? " *" : "";
      if (f.type === "select" || f.type === "bark-sound") {
        const opts = [`<option value="">${esc(f.placeholder || "默认")}</option>`]
          .concat((f.options || []).map((o) => `<option value="${esc(o.value)}" ${String(val) === String(o.value) ? "selected" : ""}>${esc(o.label)}</option>`))
          .join("");
        return `
          <div class="easy-field">
            <label class="easy-lbl">${esc(f.label + reqMark)}</label>
            <select class="easy-select" data-ntf-field="${esc(f.key)}">${opts}</select>
          </div>
        `;
      }
      const inpType = f.type === "password" ? "password" : (f.type === "url" ? "url" : "text");
      return `
        <div class="easy-field">
          <label class="easy-lbl">${esc(f.label + reqMark)}</label>
          <input type="${inpType}" class="easy-input" data-ntf-field="${esc(f.key)}" placeholder="${esc(f.placeholder || "")}" value="${esc(val)}">
        </div>
      `;
    }).join("") + `</div>`;
  }

  function renderNotifyModal() {
    const bodyEl = $("notify-modal-body");
    if (!bodyEl) return;
    const p = st.notifyPrefs;
    const curProv = st.providers.find((x) => x.type === st.editorType) || st.providers[0];
    const provMap = new Map(st.providers.map((x) => [x.type, x.name]));

    const editorHtml = st.editorOpen ? `
      <div class="ntf-editor">
        <div class="ntf-grid-2">
          <div class="easy-field">
            <label class="easy-lbl">渠道类型</label>
            <select id="ntf-ed-type" class="easy-select">
              ${st.providers.map((pr) => `<option value="${esc(pr.type)}" ${pr.type === st.editorType ? "selected" : ""}>${esc(pr.name)}</option>`).join("")}
            </select>
          </div>
          <div class="easy-field">
            <label class="easy-lbl">渠道名称 *</label>
            <input type="text" id="ntf-ed-name" class="easy-input" placeholder="例如：我的 iPhone" value="${esc(st.editorName)}">
          </div>
        </div>
        ${curProv?.description ? `<div style="font-size:12px;color:var(--muted)">${esc(curProv.description)}</div>` : ""}
        ${renderProviderFields(curProv)}
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding-top:4px">
          <label class="ntf-chk-lbl">
            <input type="checkbox" id="ntf-ed-enabled" ${st.editorEnabled ? "checked" : ""}>
            <span>启用此渠道</span>
          </label>
          <div style="display:flex;gap:8px">
            <button type="button" class="arch-btn" id="ntf-ed-test">测试连接</button>
            <button type="button" class="arch-btn primary" id="ntf-ed-save">保存渠道</button>
            <button type="button" class="arch-btn" id="ntf-ed-cancel">取消</button>
          </div>
        </div>
      </div>
    ` : "";

    const rowsHtml = st.channels.length ? `
      <div class="ntf-table-wrap">
        <table class="ntf-table">
          <thead>
            <tr><th>名称</th><th>类型</th><th>状态</th><th>操作</th></tr>
          </thead>
          <tbody>
            ${st.channels.map((ch) => `
              <tr>
                <td>
                  <div style="font-weight:600">${esc(ch.name)}</div>
                  ${ch.configError ? `<div style="color:var(--bad);font-size:11.5px">${esc(ch.configError)}</div>` : ""}
                </td>
                <td>${esc(provMap.get(ch.type) || ch.type)}</td>
                <td>
                  <label class="ntf-chk-lbl">
                    <input type="checkbox" data-ch-toggle="${ch.id}" ${ch.enabled ? "checked" : ""}>
                    <span>${ch.enabled ? "已启用" : "已停用"}</span>
                  </label>
                </td>
                <td style="white-space:nowrap">
                  <div style="display:inline-flex;gap:6px">
                    <button type="button" class="arch-btn" data-ch-test="${ch.id}">测试</button>
                    <button type="button" class="arch-btn" data-ch-edit="${ch.id}">编辑</button>
                    <button type="button" class="arch-btn" style="color:var(--bad)" data-ch-del="${ch.id}">删除</button>
                  </div>
                </td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    ` : `<div class="ntf-empty">尚未添加手机或群机器人推送渠道，点击右上角「添加渠道」即可接入 Bark、企业微信、Server酱、Telegram 等 10 种推送。</div>`;

    bodyEl.innerHTML = `
      <div class="ntf-prefs-bar">
        <div class="ntf-check-group">
          <label class="ntf-chk-lbl"><input type="checkbox" data-pref="sound_enabled" ${p.sound_enabled ? "checked" : ""}><span>声音提醒</span></label>
          <button type="button" class="arch-btn" id="ntf-test-chime-btn">试听</button>
          <label class="ntf-chk-lbl"><input type="checkbox" data-pref="browser_notify" ${p.browser_notify ? "checked" : ""}><span>浏览器通知</span></label>
        </div>
        <div class="ntf-check-group">
          <label class="ntf-chk-lbl"><input type="checkbox" data-pref="on_allocated" ${p.on_allocated ? "checked" : ""}><span>分配到 GPU</span></label>
          <label class="ntf-chk-lbl"><input type="checkbox" data-pref="on_ready" ${p.on_ready ? "checked" : ""}><span>启动就绪</span></label>
          <label class="ntf-chk-lbl"><input type="checkbox" data-pref="on_job_completed" ${p.on_job_completed ? "checked" : ""}><span>生成完成</span></label>
        </div>
      </div>

      <div id="ntf-feedback" class="ntf-msg"></div>

      <div class="ntf-sec-head">
        <b style="font-size:13.5px">推送渠道</b>
        <div style="display:flex;gap:8px">
          ${st.channels.some((c) => c.enabled) ? '<button type="button" class="arch-btn" id="ntf-test-all-btn">全部测试</button>' : ""}
          ${st.canManageNotify ? '<button type="button" class="arch-btn primary" id="ntf-add-btn">+ 添加渠道</button>' : ""}
        </div>
      </div>

      ${editorHtml}
      ${rowsHtml}
    `;

    const chimeBtn = $("ntf-test-chime-btn");
    if (chimeBtn) chimeBtn.onclick = () => playChime();

    bodyEl.querySelectorAll("[data-pref]").forEach((chk) => {
      chk.onchange = async () => {
        const k = chk.dataset.pref;
        if (k === "browser_notify" && chk.checked && "Notification" in window && Notification.permission === "default") {
          try { await Notification.requestPermission(); } catch (_) { /* ignore */ }
        }
        st.notifyPrefs[k] = chk.checked;
        try {
          await gateApi("/_gate/notifications/prefs", { method: "PUT", body: JSON.stringify({ [k]: chk.checked }) });
        } catch (e) {
          setNotifyFeedback(false, e.message);
        }
      };
    });

    const addBtn = $("ntf-add-btn");
    if (addBtn) addBtn.onclick = () => openChannelEditor(null);

    const testAllBtn = $("ntf-test-all-btn");
    if (testAllBtn) {
      testAllBtn.onclick = async () => {
        testAllBtn.disabled = true;
        try {
          const res = await gateApi("/_gate/notifications/test", { method: "POST", body: "{}" });
          const list = res.results || [];
          const okCnt = list.filter((x) => x.ok).length;
          const bad = list.find((x) => !x.ok);
          setNotifyFeedback(!bad, bad ? `${okCnt}/${list.length} 成功；${bad.name}: ${bad.error}` : `全部 ${okCnt} 个启用渠道测试成功`);
        } catch (e) {
          setNotifyFeedback(false, e.message);
        } finally {
          testAllBtn.disabled = false;
        }
      };
    }

    // Editor bindings
    const edType = $("ntf-ed-type");
    if (edType) {
      edType.onchange = () => {
        st.editorName = $("ntf-ed-name")?.value || st.editorName;
        st.editorType = edType.value;
        st.editorConfig = st.editorType === "custom-http"
          ? { method: "POST", url: "", bodyType: "json", bodyTemplate: "", parameters: [{ key: "title", value: "{{title}}" }, { key: "body", value: "{{body}}" }], queryParams: [], headers: [] }
          : (st.editorType === "ntfy" ? { serverUrl: "https://ntfy.sh" } : {});
        renderNotifyModal();
      };
    }

    bodyEl.querySelectorAll("[data-add-pair]").forEach((btn) => {
      btn.onclick = () => {
        const draft = collectEditorPayload();
        st.editorName = draft.name;
        st.editorEnabled = draft.enabled;
        st.editorConfig = draft.config;
        const sec = btn.dataset.addPair;
        st.editorConfig[sec] = [...(st.editorConfig[sec] || []), { key: "", value: "" }];
        renderNotifyModal();
      };
    });

    bodyEl.querySelectorAll("[data-del-pair]").forEach((btn) => {
      btn.onclick = () => {
        const draft = collectEditorPayload();
        st.editorName = draft.name;
        st.editorEnabled = draft.enabled;
        st.editorConfig = draft.config;
        const [sec, idxStr] = btn.dataset.delPair.split(":");
        st.editorConfig[sec].splice(Number(idxStr), 1);
        renderNotifyModal();
      };
    });

    const edCancel = $("ntf-ed-cancel");
    if (edCancel) edCancel.onclick = () => { st.editorOpen = false; renderNotifyModal(); };

    const edTest = $("ntf-ed-test");
    if (edTest) {
      edTest.onclick = async () => {
        const draft = collectEditorPayload();
        edTest.disabled = true;
        try {
          const res = await gateApi("/_gate/notifications/test", {
            method: "POST",
            body: JSON.stringify({ type: draft.type, config: draft.config }),
          });
          setNotifyFeedback(Boolean(res.ok), res.ok ? "测试推送已成功发送，请查看接收设备" : (res.error || "测试发送失败"));
        } catch (e) {
          setNotifyFeedback(false, e.message);
        } finally {
          edTest.disabled = false;
        }
      };
    }

    const edSave = $("ntf-ed-save");
    if (edSave) {
      edSave.onclick = async () => {
        const draft = collectEditorPayload();
        edSave.disabled = true;
        try {
          if (st.editingChannelId != null) {
            await gateApi(`/_gate/notifications/channels/${st.editingChannelId}`, {
              method: "PUT",
              body: JSON.stringify(draft),
            });
          } else {
            await gateApi("/_gate/notifications/channels", {
              method: "POST",
              body: JSON.stringify(draft),
            });
          }
          st.editorOpen = false;
          await loadNotificationSettings();
          setNotifyFeedback(true, "推送渠道已保存");
        } catch (e) {
          setNotifyFeedback(false, e.message);
        } finally {
          edSave.disabled = false;
        }
      };
    }

    bodyEl.querySelectorAll("[data-ch-toggle]").forEach((chk) => {
      chk.onchange = async () => {
        const id = Number(chk.dataset.chToggle);
        try {
          await gateApi(`/_gate/notifications/channels/${id}`, {
            method: "PUT",
            body: JSON.stringify({ enabled: chk.checked }),
          });
          await loadNotificationSettings();
        } catch (e) {
          setNotifyFeedback(false, e.message);
        }
      };
    });

    bodyEl.querySelectorAll("[data-ch-edit]").forEach((btn) => {
      btn.onclick = () => {
        const ch = st.channels.find((c) => c.id === Number(btn.dataset.chEdit));
        if (ch) openChannelEditor(ch);
      };
    });

    bodyEl.querySelectorAll("[data-ch-test]").forEach((btn) => {
      btn.onclick = async () => {
        const id = Number(btn.dataset.chTest);
        btn.disabled = true;
        try {
          const res = await gateApi(`/_gate/notifications/channels/${id}/test`, { method: "POST" });
          setNotifyFeedback(Boolean(res.ok), res.ok ? "测试通知发送成功" : (res.error || "测试发送失败"));
        } catch (e) {
          setNotifyFeedback(false, e.message);
        } finally {
          btn.disabled = false;
        }
      };
    });

    bodyEl.querySelectorAll("[data-ch-del]").forEach((btn) => {
      btn.onclick = async () => {
        const id = Number(btn.dataset.chDel);
        const ch = st.channels.find((c) => c.id === id);
        if (!confirm(`确认删除通知渠道「${ch ? ch.name : id}」吗？`)) return;
        try {
          await gateApi(`/_gate/notifications/channels/${id}`, { method: "DELETE" });
          await loadNotificationSettings();
        } catch (e) {
          setNotifyFeedback(false, e.message);
        }
      };
    });
  }

  // ── Initialization & Event Wiring ────────────────────────────────────────
  function initStudio() {
    initShutdown();
    const editorFrame = $("comfy-frame");
    editorFrame?.addEventListener("load", () => {
      if (currentStatus()?.state !== "ready" || currentStatus()?.private_task_gate?.locked ||
          !editorFrame.src.includes("embed=1")) return;
      // The deferred bridge is present by the frame's load event, including
      // when ComfyUI itself still needs time to initialise.
      st.frameError = !getBridge();
      checkStudioLoading();
    });
    const retryStudio = $("studio-retry");
    if (retryStudio) retryStudio.onclick = retryStudioLoading;
    const btnEasy = $("mode-easy-btn");
    const btnPro = $("mode-pro-btn");
    if (btnEasy) btnEasy.onclick = () => setMode("easy");
    if (btnPro) btnPro.onclick = () => setMode("pro");

    const hdrExt = $("hdr-ext-btn");
    if (hdrExt) {
      hdrExt.onclick = async () => {
        try { await gateApi("/_gate/extend", { method: "POST" }); }
        catch (e) { alert(e.message); }
      };
    }

    const hdrStop = $("hdr-stop-btn");
    if (hdrStop) {
      hdrStop.onclick = async () => {
        const s = currentStatus();
        if (hdrStop.disabled || (s && s.can_stop === false)) return;
        const msg = isZh() ? "确认关机并释放当前 GPU 实例吗？" : "Stop and release the GPU?";
        if (!confirm(msg)) return;
        try { await gateApi("/_gate/stop", { method: "POST" }); }
        catch (e) { alert(e.message); }
      };
    }

    const ntfBtn = $("notify-btn");
    const ntfModal = $("notify-modal");
    const ntfClose = $("notify-close-btn");
    if (ntfBtn && ntfModal) {
      ntfBtn.onclick = () => {
        if (typeof window.closeAllMenus === "function") window.closeAllMenus();
        else closeFloatingMenus();
        ntfModal.showModal();
        loadNotificationSettings();
      };
    }
    if (ntfClose && ntfModal) {
      ntfClose.onclick = () => ntfModal.close();
    }

    const runBtn = $("easy-run-btn");
    if (runBtn) runBtn.onclick = () => runEasyGeneration();
    const mobRun = $("easy-mobile-run");
    if (mobRun) mobRun.onclick = () => runEasyGeneration();

    const openDrawer = () => {
      st.mobileDrawerOpen = true;
      $("easy-studio")?.classList.add("drawer-open");
      // 波形画布在抽屉收起时宽度为 0，展开后需按真实尺寸重绘一次
      if (st.mode === "easy" && $("easy-audio-wave")) requestAnimationFrame(() => renderEasyControls());
    };
    const closeDrawer = () => {
      st.mobileDrawerOpen = false;
      $("easy-studio")?.classList.remove("drawer-open");
    };
    const mobParamBtn = $("easy-mobile-param-btn");
    if (mobParamBtn) mobParamBtn.onclick = openDrawer;
    const mobPrompt = $("easy-mobile-prompt");
    if (mobPrompt) mobPrompt.onclick = openDrawer;
    const sheetClose = $("easy-sheet-close");
    if (sheetClose) sheetClose.onclick = closeDrawer;

    const hGpuBtn = $("h-gpu");
    if (hGpuBtn) {
      hGpuBtn.onclick = (e) => {
        e.stopPropagation();
        const nextOpen = !st.sessOpen;
        if (typeof window.closeAllMenus === "function") window.closeAllMenus();
        st.sessOpen = nextOpen;
        if (st.sessOpen && st.sessTab === "logs") {
          st.unseenLogErrors = 0;
          pullLiveRuntimeLogs(false);
        }
        syncHeaderAndViewport();
      };
    }

    if (window.__INIT__ && Array.isArray(window.__INIT__.logs) && !st.runtimeLogs.length) {
      for (const l of window.__INIT__.logs) {
        appendRuntimeLogLine(l, false);
      }
    }

    const upgTrig = $("upg-trigger-btn");
    if (upgTrig) {
      upgTrig.onclick = (e) => {
        e.stopPropagation();
        const nextOpen = !st.upgOpen;
        if (typeof window.closeAllMenus === "function") window.closeAllMenus();
        st.upgOpen = nextOpen;
        syncHeaderAndViewport();
      };
    }

    window.addEventListener("message", (ev) => {
      if (ev.origin !== window.location.origin) return;
      const d = ev.data;
      if (!d || d.source !== "kit-comfy-bridge") return;
      if (d.type === "bridge_ready" || d.type === "workflow_loaded") {
        if (currentStatus()?.state !== "ready" || currentStatus()?.private_task_gate?.locked) return;
        // The awaited loader applies the selected workflow exactly once, including
        // when the default graph notification was queued behind a manual switch.
        if (d.type === "workflow_loaded" || !preparingStudio()) return;
        if (d.detail?.workflowId && !st.activeWorkflowId) {
          st.activeWorkflowId = d.detail.workflowId;
        }
        checkStudioLoading();
        refreshEasyJobs();
      } else if (d.type === "graph_workflow_opened") {
        const openedWf = String(d.detail?.workflowId || "").trim();
        if (st.h3?.isolating || st.hy15?.isolating) return;
        if (st.mode === "pro" && !st.hy15?.loading && getBridge()?.getActiveWorkflowId() === openedWf) {
          adoptHy15Workflow(openedWf);
        }
        const sNow = currentStatus();
        const onDemand = sNow?.models?.on_demand || [];
        const fetching = sNow?.models?.fetching || [];
        if (openedWf && onDemand.includes(openedWf) && !fetching.includes(openedWf)) {
          triggerOnDemandFetch(openedWf);
        }
      } else if (d.type === "comfy_preview_blob") {
        const blob = d.detail?.blob;
        if (blob instanceof Blob) {
          clearLivePreviewBlob();
          st.livePreviewUrl = URL.createObjectURL(blob);
          st.livePreviewPid = String(d.detail?.promptId || st.latestExecPid || "");
          if (d.detail?.stage) st.liveStage = d.detail.stage;
          scheduleProgressRender();
        }
      } else if (d.type === "comfy_event") {
        const { event, data } = d.detail || {};
        if (event === "execution_start") {
          const pid = String(data?.prompt_id || "");
          clearLivePreviewBlob();
          st.liveProgress = null;
          st.liveStage = null;
          const key = pid || "_default";
          st.liveExecByPid[key] = {
            promptId: key,
            runningNodeId: "",
            stageInfo: null,
            liveStep: null,
            finishedNodes: new Set(),
            doneStageKeys: new Set(),
            activeStageKey: "",
            stagePcts: {},
            stageSteps: {},
            allComputeDone: false,
          };
          if (pid) st.latestExecPid = pid;
          scheduleProgressRender();
        } else if (event === "executing" && data) {
          const exec = ensureLiveExecBucket(data.promptId);
          if (!data.nodeId) {
            // ComfyUI signals end-of-prompt by emitting `executing` with `node: null`
            exec.runningNodeId = "";
            exec.liveStep = null;
            exec.allComputeDone = true;
            st.liveProgress = null;
            st.liveStage = null;
            clearLivePreviewBlob();
            scheduleProgressRender();
            setTimeout(() => {
              refreshEasyJobs();
              refreshAssetLibrary();
            }, 350);
          } else {
            const nextNid = String(data.nodeId);
            if (exec.runningNodeId && exec.runningNodeId !== nextNid) {
              // Sequential ComfyUI executor moving from node A -> node B confirms node A completed
              exec.finishedNodes.add(exec.runningNodeId);
              exec.liveStep = null;
              st.liveProgress = null;
            }
            exec.runningNodeId = nextNid;
            exec.stageInfo = data.stage || null;
            st.liveStage = data.stage || null;
            scheduleProgressRender();
          }
        } else if (event === "progress" && data) {
          const exec = ensureLiveExecBucket(data.promptId);
          const nextNid = data.nodeId ? String(data.nodeId) : exec.runningNodeId;
          if (nextNid && exec.runningNodeId && exec.runningNodeId !== nextNid) {
            exec.liveStep = null;
            st.liveProgress = null;
          }
          if (nextNid) exec.runningNodeId = nextNid;
          if (data.stage) {
            exec.stageInfo = data.stage;
            st.liveStage = data.stage;
          }
          if (typeof data.max === "number" && data.max > 1) {
            exec.liveStep = {
              nodeId: exec.runningNodeId,
              value: typeof data.value === "number" ? data.value : 0,
              max: data.max,
            };
          } else {
            exec.liveStep = null;
          }
          scheduleProgressRender();
        } else if (event === "progress_state" && data) {
          const exec = ensureLiveExecBucket(data.promptId);
          if (Array.isArray(data.finishedNodeIds)) {
            for (const fnid of data.finishedNodeIds) {
              if (fnid) exec.finishedNodes.add(String(fnid));
            }
          }
          if (data.nodeId) {
            const nextNid = String(data.nodeId);
            if (exec.runningNodeId && exec.runningNodeId !== nextNid) {
              exec.liveStep = null;
              st.liveProgress = null;
            }
            exec.runningNodeId = nextNid;
            if (data.stage) {
              exec.stageInfo = data.stage;
              st.liveStage = data.stage;
            }
            if (typeof data.max === "number" && data.max > 1) {
              exec.liveStep = {
                nodeId: exec.runningNodeId,
                value: typeof data.value === "number" ? data.value : 0,
                max: data.max,
              };
            } else {
              exec.liveStep = null;
            }
          } else {
            exec.runningNodeId = "";
            exec.stageInfo = null;
            exec.liveStep = null;
          }
          scheduleProgressRender();
        } else if (event === "executed") {
          // `executed` fires per UI/output node (e.g. PreviewAny mid-workflow), NOT only at job end!
          const exec = ensureLiveExecBucket(data?.prompt_id);
          if (data?.node != null) {
            exec.finishedNodes.add(String(data.node));
          }
          scheduleProgressRender();
        } else if (event === "execution_error") {
          const errPid = String(data?.prompt_id || "");
          if (errPid) delete st.liveExecByPid[errPid];
          st.liveProgress = null;
          st.liveStage = null;
          clearLivePreviewBlob();
          setTimeout(() => {
            refreshEasyJobs();
            refreshAssetLibrary();
          }, 300);
        }
      }
    });

    document.addEventListener("pointerdown", (ev) => {
      if (st.cascadeCtx) {
        const l1 = $("kit-cascade-l1");
        const l2 = $("kit-cascade-l2");
        const anch = resolveCascadeAnchor(st.cascadeCtx);
        const profLbl = st.cascadeCtx.kind === "main" ? $("plabel-txt") : null;
        const inL1 = l1 && !l1.hidden && l1.contains(ev.target);
        const inL2 = l2 && !l2.hidden && l2.contains(ev.target);
        const inAnch = Boolean((anch && anch.contains(ev.target)) || (profLbl && profLbl.contains(ev.target)));
        if (!inL1 && !inL2 && !inAnch) {
          closeCascadeMenu();
        }
      }
      if (st.sessOpen) {
        const hGpu = $("h-gpu");
        const sPop = $("sess-popover");
        const l1 = $("kit-cascade-l1");
        const l2 = $("kit-cascade-l2");
        const inCascade = (l1 && !l1.hidden && l1.contains(ev.target)) || (l2 && !l2.hidden && l2.contains(ev.target));
        if (!inCascade && hGpu && !hGpu.contains(ev.target) && (!sPop || !sPop.contains(ev.target))) {
          resetSessionPopoverState({ closeOwnedCascade: false });
          notifyHostMenuBackdrop();
        }
      }
      if (st.upgOpen) {
        const upgWrap = $("upg-dropdown");
        const pop = $("upg-popover");
        const l1 = $("kit-cascade-l1");
        const l2 = $("kit-cascade-l2");
        const inCascade = (l1 && !l1.hidden && l1.contains(ev.target)) || (l2 && !l2.hidden && l2.contains(ev.target));
        const inOpenTrigger = Boolean(ev.target && ev.target.closest && ev.target.closest("#sess-open-upg-btn"));
        if (!inCascade && !inOpenTrigger && upgWrap && !upgWrap.contains(ev.target) && (!pop || !pop.contains(ev.target))) {
          resetUpgradePopoverState({ closeOwnedCascade: false });
          notifyHostMenuBackdrop();
        }
      }
      if (st.openAssetSlotIdx < 0) return;
      const wrap = document.querySelector(`[data-ref-slot-wrap="${st.openAssetSlotIdx}"]`);
      if (!wrap) {
        st.openAssetSlotIdx = -1;
        return;
      }
      if (!wrap.contains(ev.target)) {
        st.openAssetSlotIdx = -1;
        renderEasyControls();
      }
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (isHostAuthModalOpen()) return;
        if (st.cascadeCtx) {
          ev.stopPropagation?.();
          closeCascadeMenu();
          return;
        }
        if (st.sessOpen || st.upgOpen) {
          ev.stopPropagation?.();
          closeFloatingMenus();
          return;
        }
        const hostMenuOpen = Boolean(
          $("proj-popover")?.classList.contains("open")
          || $("user-popover")?.classList.contains("open")
        );
        if (hostMenuOpen) return;
        if (st.mode === "easy" && st.openAssetSlotIdx >= 0 && !isMobileViewport()) {
          ev.stopPropagation?.();
          const idx = st.openAssetSlotIdx;
          st.openAssetSlotIdx = -1;
          renderEasyControls();
          document.querySelector(`[data-open-library="${idx}"]`)?.focus();
          return;
        }
      }
    });

    document.addEventListener("paste", async (ev) => {
      const s = currentStatus();
      if (
        st.mode !== "easy" ||
        s?.state !== "ready" ||
        s.private_task_gate?.locked ||
        preparingStudio() ||
        isWorkflowLoading() ||
        currentWorkflowError()
      ) {
        return;
      }
      const activeTag = document.activeElement?.tagName;
      if (activeTag === "TEXTAREA" || activeTag === "INPUT") return;
      const allMedia = st.widgets.filter(isMediaWidget);
      const isVisibleImg = (w) => Boolean(w && w.kind === "image" && (!st.h3?.isSlotVisible || st.h3.isSlotVisible(w)));
      const openCandidate = st.openAssetSlotIdx >= 0 ? allMedia[st.openAssetSlotIdx] : null;
      const targetSlot = isVisibleImg(openCandidate) ? openCandidate : allMedia.find(isVisibleImg);
      if (!targetSlot) return;
      const items = ev.clipboardData?.items || [];
      for (const it of items) {
        if (it.kind === "file" && /^image\//i.test(it.type)) {
          const f = it.getAsFile();
          if (f) {
            ev.preventDefault();
            await handleDirectFileUploadForSlot(targetSlot, f);
            break;
          }
        }
      }
    });

    const syncOpenCascadeLayout = () => {
      if (!st.cascadeCtx || $("kit-cascade-l1")?.hidden) return;
      const anch = resolveCascadeAnchor(st.cascadeCtx);
      if (!isCascadeAnchorUsable(anch)) {
        closeCascadeMenu();
        return;
      }
      const nextUseDrill = shouldCascadeUseDrill(anch);
      if (Boolean(st.cascadeCtx.useDrill) !== nextUseDrill) {
        renderCascadeMenu();
        return;
      }
      positionCascadeL1(anch);
      if (!nextUseDrill && !$("kit-cascade-l2")?.hidden) {
        const l1 = $("kit-cascade-l1");
        const hov = l1?.querySelector(".kit-cas-fam-row.hovered") || l1?.querySelector(".kit-cas-fam-row.active");
        positionCascadeL2(hov || l1);
      }
    };
    const onViewportResize = () => {
      syncHeaderAndViewport();
      syncOpenCascadeLayout();
      syncAssetPickerViewport();
    };
    window.addEventListener("resize", onViewportResize);
    window.visualViewport?.addEventListener("resize", onViewportResize);
    window.visualViewport?.addEventListener("scroll", onViewportResize, { passive: true });
    const onCascadeContainerScroll = () => {
      syncOpenCascadeLayout();
    };
    $("gate-main")?.addEventListener("scroll", onCascadeContainerScroll, { capture: true, passive: true });
    $("sess-popover")?.addEventListener("scroll", onCascadeContainerScroll, { capture: true, passive: true });
    $("upg-popover")?.addEventListener("scroll", onCascadeContainerScroll, { capture: true, passive: true });
    const maybeAutoProbeOnFocus = () => {
      if (document.visibilityState && document.visibilityState !== "visible") return;
      if (!isSleepAdoptEligible()) return;
      if (Date.now() - (st._webGpuLastProbeAt || 0) < 3000) return;
      probeSleepWebGpu({ manual: false, fromFocus: true });
    };
    window.addEventListener("focus", maybeAutoProbeOnFocus);
    document.addEventListener("visibilitychange", maybeAutoProbeOnFocus);

    // Live 1s clock updater for session details, hunt timer, cooldown countdown, and upgrade hold timer
    setInterval(() => {
      const s = currentStatus();
      renderShutdown(s);
      if (s?.private_task_gate?.locked) return;
      if (s?.state === "ready") {
        checkStudioLoading();
        const hGpu = $("h-gpu");
        if (hGpu) updateSessionHeaderPill(hGpu, s);
        const sPop = $("sess-popover");
        if (st.sessOpen && sPop && !sPop.hidden) {
          renderSessionPopoverBody(sPop, s, false);
        }
        const elapsedEl = $("easy-progress-elapsed");
        if (elapsedEl && st._heroRunningJobId) {
          const runJob = st.jobs.find((j) => j && j.id === st._heroRunningJobId);
          if (runJob && ["running", "archiving", "queued"].includes(runJob.status)) {
            const nextClk = formatJobElapsedClock(runJob);
            if (elapsedEl.textContent !== nextClk) elapsedEl.textContent = nextClk;
          }
        }
      }
      if (s?.state === "ready" && s?.upgrade?.state === "ready") {
        const rem = calcUpgradeRemainHoldSec(s.upgrade);
        if (rem != null) {
          const trig = $("upg-trigger-btn");
          if (trig && trig.classList.contains("ready-switch")) {
            trig.innerHTML = formatUpgradeTriggerHtml(s.upgrade);
          }
          const hClk = $("upg-hold-clock");
          if (hClk) {
            hClk.textContent = isZh() ? `为你保留剩余 ${fmtWaitClock(rem)}` : `Hold ${fmtWaitClock(rem)}`;
          }
          const hBar = $("upg-hold-bar");
          if (hBar) {
            const totalHold = Math.max(60, ((s.upgrade.hold_minutes || 10) + (s.upgrade.extends_used || 0) * 10) * 60);
            const pctLeft = Math.min(100, Math.max(0, Math.round((rem / totalHold) * 100)));
            hBar.style.width = `${pctLeft}%`;
          }
        }
      }
      if (!isActivelyHunting() || !s?.hunt) return;
      const nowSec = (Date.now() / 1000) + _serverClockOffset;
      const clk = $("hunt-wait-clock");
      if (clk && s.hunt.started_at) {
        const waitSec = Math.max(0, nowSec - s.hunt.started_at);
        clk.textContent = isZh() ? `已等 ${fmtWaitClock(waitSec)}` : `Waited ${fmtWaitClock(waitSec)}`;
      }
      const titleEl = $("hunt-status-title-txt");
      if (titleEl) {
        titleEl.textContent = formatHuntLiveTitle(s, nowSec);
      }
    }, 1000);

    window.kitStudio.onRender();
  }

  function resetProfileStudioState() {
    (typeof getBridge === "function" ? getBridge() : null)?.clearCanvas?.();
    st._missedJobUpdate = false;
    st.preparedBridge = st.replacedBridge = st.plainLoading = null;
    st.formProject = "";
    st._canvasProject = "";
    st.plainProStart = "";
    st.plainIsolating = false;
    st.frameError = false;
    st.plainError = false;
    if (st.mobileDrawerOpen) {
      st.mobileDrawerOpen = false;
      $("easy-studio")?.classList.remove("drawer-open");
    }
    const loading = $("studio-loading");
    if (loading) loading.hidden = true;
    const hero = $("easy-hero-viewport");
    const video = hero?.querySelector("video");
    if (video) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    if (hero) hero.innerHTML = "";
    const strip = $("easy-filmstrip");
    if (strip) strip.innerHTML = "";
    for (const id of ["easy-stage-fname", "easy-stage-meta", "easy-stage-actions"]) {
      const node = $(id);
      if (node) node.textContent = "";
    }
    $("easy-fs-close")?.click();
    $("easy-fs-img")?.removeAttribute("src");
    st._workflowPick = null;
    cancelPendingBridgeWrites();
    st.hy15 = null;
    st.h3Session?.dispose();
    st.h3 = st.h3Session = null;
    st.dimFollowRef = {};
    st._jobsReqSeq = (st._jobsReqSeq || 0) + 1;
    st._libReqSeq = (st._libReqSeq || 0) + 1;
    st._pipelineReqEpoch = (st._pipelineReqEpoch || 0) + 1;
    st._jobPipelineSeq = {};
    if (st.livePreviewUrl) {
      try { URL.revokeObjectURL(st.livePreviewUrl); } catch (_) { /* ignore */ }
    }
    st.activeWorkflowId = "";
    st.widgets = [];
    st.preBridgeEdits = {};
    st.jobs = [];
    st.selectedJobId = "";
    st.selectedOutIdx = 0;
    st._filmstripSig = "";
    st._heroRunningJobId = "";
    st._heroStagesSig = "";
    revokeUploadedThumbBlobs();
    st.seedLocked = {};
    st.openAssetSlotIdx = -1;
    st.mobilePickerSlotIdx = -1;
    st.easyFormWarn = "";
    st.missingReqSlotKey = "";
    st.refDimsCache = {};
    st.audioClipCache = {};
    stopEasyAudio();
    st.pendingRefUpload = null;
    st.liveProgress = null;
    st.liveStage = null;
    clearLivePreviewBlob();
    st.jobPipelines = {};
    st.liveExecByPid = {};
    st.latestExecPid = "";
    st._fetchingJobPipelines.clear();
    st._initialJobsFetched = false;
    st._pendingLoadWfAfterFetch = "";
    st._activeFetchingWf = "";
    st._lastFailedFetchWf = "";
    st._dismissedFetchError = "";
    st.graphFetchMenuOpen = false;
    st.graphBannerDismissed = false;
  }

  window.kitStudio = {
    getEnabledAccelerators,
    getGpuProfilesForWake,
    formatProfileBadgesHtml,
    formatProfileSummaryLine,
    handlePrimaryWakeClick() {
      const s = currentStatus();
      if (!isSleepAdoptEligible(s)) return false;
      if (st.webGpuAdopting || st.webGpuManualProbeBusy) return true;
      if (st.webGpuDetected && st.webGpuDetected.accelerator && !st.webGpuProbing) {
        triggerSleepDirectAdopt({ fromDetectedPrimary: true });
        return true;
      }
      return false;
    },
    openMainProfileCascade(anchorEl) {
      openCascadeMenu({
        kind: "main",
        gpu: "",
        anchorEl,
        currentPid: currentSelectedProfileId(),
        hasOverride: true,
      });
    },
    onProfileChanged(newPid) {
      renderGpuQueueChecklist();
      if (isActivelyHunting()) {
        pushHotHuntUpdate(newPid);
      }
    },
    onRender(serverNow) {
      st._inHostOnRender = true;
      try {
        return this._onRenderImpl(serverNow);
      } finally {
        st._inHostOnRender = false;
      }
    },
    _onRenderImpl(serverNow) {
      const s = currentStatus();
      if (s?.private_task_gate?.locked) {
        renderShutdown(s);
        resetProfileStudioState();
        st.loadedProfileId = "";
        st.libraryAssets = [];
        st.runtimeLogs = [];
        st.unseenLogErrors = 0;
        const easySec = $("easy-studio");
        if (easySec) easySec.hidden = true;
        const frame = $("comfy-frame");
        if (frame) {
          frame.classList.remove("frame-mounted", "frame-visible", "frame-hidden");
          frame.style.display = "none";
        }
        const pBanner = $("pro-fetch-banner");
        if (pBanner) pBanner.hidden = true;
        const eCard = $("easy-fetch-card");
        if (eCard) eCard.hidden = true;
        closeFloatingMenus();
        return;
      }
      if (s?.state) {
        const prevSt = st._prevSessionState;
        if (s.state !== prevSt) {
          if (s.state === "sleeping") {
            st.unseenLogErrors = 0;
          } else if (prevSt === "sleeping" || prevSt === "failed") {
            st.runtimeLogs = [];
            st.unseenLogErrors = 0;
          } else if (s.state === "switching") {
            st.unseenLogErrors = 0;
          }
          st._prevSessionState = s.state;
        }
        if (s.session_started != null && st._prevSessionStarted != null && s.session_started !== st._prevSessionStarted) {
          st.unseenLogErrors = 0;
        }
        if (s.session_started != null || s.state === "sleeping") {
          st._prevSessionStarted = s.session_started ?? null;
        }
      }
      if (serverNow) {
        _serverClockOffset = serverNow - (Date.now() / 1000);
      } else if (s?.server_time) {
        _serverClockOffset = s.server_time - (Date.now() / 1000);
      }
      renderShutdown(s);
      renderGpuQueueChecklist();
      if (isSleepAdoptEligible(s)) {
        if (!st._webGpuInitialProbed) {
          st._webGpuInitialProbed = true;
          probeSleepWebGpu({ manual: false });
        }
      } else if (st._webGpuInitialProbed || st.webGpuDetected || st.webGpuProbing || st._webGpuSilentProbing || st.webGpuAdopting || st.webGpuManualProbeBusy) {
        ++st._webGpuProbeSeq;
        st._webGpuInitialProbed = false;
        st.webGpuDetected = null;
        st.webGpuProbing = false;
        st._webGpuSilentProbing = false;
        st.webGpuAdopting = false;
        st.webGpuManualProbeBusy = false;
        st.webGpuNotice = "";
        st.webGpuNoticeTone = "";
      }
      renderSleepWebAdoptUi();
      renderHuntPanel(serverNow);
      syncHeaderAndViewport();
      if (s && s.state === "ready") {
        if (!st._canvasProject) st._canvasProject = currentActiveProjectId();
        if (s.profile && st.loadedProfileId && s.profile !== st.loadedProfileId) {
          resetProfileStudioState();
          st._prevFetchingCount = 0;
          st._prevBgFilesDone = null;
        }
        st.loadedProfileId = s.profile || st.loadedProfileId;
        const curFetchingList = Array.isArray(s.models?.fetching) ? s.models.fetching : [];
        const curFetching = curFetchingList.length;
        if (curFetching > 0 && curFetchingList[0]) {
          st._activeFetchingWf = curFetchingList[0];
        }
        const fetchErr = String(s.models?.fetch_error || "").trim();
        const dlProg = s.progress?.download;
        const curBgDone = (dlProg && dlProg.files_total > 0 && dlProg.files_done >= dlProg.files_total) ? dlProg.files_done : null;
        const fetchJustEnded = st._prevFetchingCount > 0 && curFetching === 0;
        const onDemandSucceeded = fetchJustEnded && !fetchErr;
        const bgPrefetchFinished = curFetching === 0
          && st._prevFetchingCount === 0
          && st._prevBgFilesDone !== null
          && curBgDone !== null
          && curBgDone > st._prevBgFilesDone;
        const selectedNowReady = (st.hy15 || st.h3)?.waiting && !curFetchingList.includes(st.activeWorkflowId)
          && !s.models?.on_demand?.includes(st.activeWorkflowId);
        const modelsNewlyReady = onDemandSucceeded || bgPrefetchFinished || selectedNowReady;
        st._prevFetchingCount = curFetching;
        if (dlProg && typeof dlProg.files_done === "number") {
          st._prevBgFilesDone = dlProg.files_done;
        }
        if (fetchJustEnded && fetchErr) {
          st._lastFailedFetchWf = st._activeFetchingWf || st._pendingLoadWfAfterFetch || (!st.hy15 && st.activeWorkflowId) || "";
          st._activeFetchingWf = "";
          renderWorkflowTabs();
          renderOnDemandFetchUi();
          if (typeof window.showToast === "function" && st._lastFailedFetchWf !== window.kitH3?.fetchId && (!st.hy15 || st._lastFailedFetchWf === st.activeWorkflowId)) {
            window.showToast(isZh() ? `补充模型下载失败：${fetchErr}` : `Model download failed: ${fetchErr}`);
          }
        } else if (modelsNewlyReady) {
          st._lastFailedFetchWf = "";
          st._activeFetchingWf = "";
          const pendingWf = st._pendingLoadWfAfterFetch;
          const onDemandNow = Array.isArray(s.models?.on_demand) ? s.models.on_demand : [];
          if (pendingWf && !onDemandNow.includes(pendingWf)) {
            st._pendingLoadWfAfterFetch = "";
          }
          const bridge = getBridge();
          const h = st.hy15 || st.h3;
          if (selectedNowReady) {
            h.waiting = false;
            if (st.h3) h.reload = true;
          }
          const loadTarget = (st.mode === "easy" && st.activeWorkflowId && !onDemandNow.includes(st.activeWorkflowId))
            ? st.activeWorkflowId
            : "";
          (async () => {
            if (bridge && typeof bridge.refreshNodeDefs === "function") {
              await bridge.refreshNodeDefs().catch(() => {});
            }
            if (h) {
              if (h === (st.hy15 || st.h3) && st.mode === "easy" && loadTarget === st.activeWorkflowId && h.readyId !== loadTarget) {
                syncEasyFormFromBridge();
              }
              return;
            }
            if (loadTarget && st.mode === "easy" && st.activeWorkflowId === loadTarget && bridge === getBridge()) {
              st.plainError = false;
              syncEasyFormFromBridge();
            }
          })();
          renderWorkflowTabs();
          renderOnDemandFetchUi();
          if (!s.shutdown?.restricted && typeof window.showToast === "function" && (!h || selectedNowReady)) {
            window.showToast(h ? (isZh() ? (st.h3 ? "模型已下载，点击「运行」开始生成。" : "模型已下载，点击「运行」生成视频。") : "Model downloaded. Click Run to generate.")
              : (isZh() ? "补充模型已下载就绪，节点列表已自动刷新" : "Additional models ready; node list refreshed"));
          }
        }
        renderOnDemandFetchUi();
        if (st._missedJobUpdate) {
          st._missedJobUpdate = false;
          refreshEasyJobs(false, true);
        }
        if (st.mode === "easy") {
          if (!st.widgets.length && preparingStudio()) syncEasyFormFromBridge();
          else if (curFetching > 0 || fetchJustEnded || modelsNewlyReady) renderWorkflowTabs();
          if (!st.jobs.length && !st._initialJobsFetched) {
            st._initialJobsFetched = true;
            refreshEasyJobs();
            refreshAssetLibrary();
          }
        }
      } else {
        resetProfileStudioState();
        st.loadedProfileId = "";
        st._prevFetchingCount = 0;
        st._prevBgFilesDone = null;
        st._pendingLoadWfAfterFetch = "";
        st._lastFailedFetchWf = "";
        st.graphFetchMenuOpen = false;
        st.graphBannerDismissed = false;
        renderOnDemandFetchUi();
      }
    },
    useAssetAsReference: useCurrentOutputAsReference,
    canContinueVideo,
    openNotifyModal() {
      if (typeof window.closeAllMenus === "function") window.closeAllMenus();
      else closeFloatingMenus();
      const ntfModal = $("notify-modal");
      if (ntfModal) {
        if (!ntfModal.open) ntfModal.showModal();
        loadNotificationSettings();
      }
    },
    onProjectChanged() {
      st._missedJobUpdate = false;
      $("easy-fs-close")?.click();
      $("easy-fs-img")?.removeAttribute("src");
      st._workflowPick = null;
      // Tradeoff note: `st.jobPipelines` and `st.liveExecByPid` are keyed by globally unique job/prompt UUIDs
      // and intentionally kept across open-project switches so switching Project A -> B -> A mid-run preserves
      // irrecoverable WebSocket step progress (private-task gate locking wipes all state via resetProfileStudioState).
      clearLivePreviewBlob();
      revokeUploadedThumbBlobs();
      st._jobsReqSeq = (st._jobsReqSeq || 0) + 1;
      st._libReqSeq = (st._libReqSeq || 0) + 1;
      st.openAssetSlotIdx = -1;
      st.mobilePickerSlotIdx = -1;
      st.easyFormWarn = "";
      st.missingReqSlotKey = "";
      st.pendingRefUpload = null;
      st.jobs = [];
      st.selectedJobId = "";
      st.selectedOutIdx = 0;
      st._filmstripSig = "";
      st._heroRunningJobId = "";
      st._heroStagesSig = "";
      st.libraryAssets = [];
      if (!st.h3 && st.h3Session && st.h3Session.project !== currentActiveProjectId()) {
        st.h3Session.dispose();
        st.h3Session = null;
      }
      const nextProject = currentActiveProjectId();
      const previousProject = (st.hy15 || st.h3)?.project || st.formProject || st._canvasProject || "";
      st._canvasProject = nextProject;
      if (!previousProject || previousProject !== nextProject) {
        getBridge()?.clearCanvas?.();
        st.preparedBridge = null;
        st.frameError = false;
        st.plainLoading = null;
        st.plainIsolating = false;
        st.plainError = false;
        cancelPendingBridgeWrites();
        st.preBridgeEdits = {};
        st.seedLocked = {};
        st.refDimsCache = {};
        st.widgets = [];
        const form = $("easy-form-scroll");
        if (form) form.innerHTML = "";
        const prompt = $("easy-mobile-prompt");
        if (prompt) prompt.value = "";
        st.hy15 = null;
        st.h3Session?.dispose();
        st.h3 = st.h3Session = null;
        renderWorkflowTabs();
        if (st.hy15 || st.h3) {
          // Old project inputs must not remain accessible through the native
          // Run button while a replacement graph is loading, even in Pro.
          const session = st.hy15 || st.h3;
          session.isolating = true;
          session.reload = true;
        } else {
          st.plainIsolating = Boolean(st.activeWorkflowId);
        }
        const models = currentStatus()?.models;
        if (models?.on_demand?.includes(st.activeWorkflowId) || models?.fetching?.includes(st.activeWorkflowId)) {
          st.mode = "easy";
        }
        syncHeaderAndViewport();
        syncEasyFormFromBridge();
      } else {
        for (const w of st.widgets) {
          if (isMediaWidget(w)) {
            setWidgetVal(w, "", false);
          }
        }
        if (st.mode === "easy" && st.widgets.length) {
          renderEasyControls();
        }
      }
      renderStageAndFilmstrip(false);
      if (currentStatus()?.state === "ready") {
        refreshEasyJobs();
        refreshAssetLibrary();
      }
    },
    onJobEvent() {
      if (currentStatus()?.state === "ready" && !currentStatus()?.private_task_gate?.locked) {
        refreshEasyJobs(false, true);
      }
    },
    onNotifyEvent(payload) {
      triggerBrowserNotify(payload);
    },
    onLogLine(line, isLive = true) {
      appendRuntimeLogLine(line, isLive);
    },
    invalidateMedia(change) {
      st._libReqSeq = (st._libReqSeq || 0) + 1;
      // A deleted task ID is not an asset ID. Drop that listing until the next successful read.
      st.libraryAssets = change?.upload && change.id ? st.libraryAssets.filter(a => a.id !== change.id) : [];
      if (!change?.upload && (!change || change.event === "moved" || change.event === "queue_updated" ||
          change.id === st.selectedJobId)) {
        $("easy-fs-close")?.click();
        $("easy-fs-img")?.removeAttribute("src");
      }
      const sNow = currentStatus();
      const readyUnlocked = Boolean(sNow?.state === "ready" && !sNow.private_task_gate?.locked);
      const pickerOpen = st.openAssetSlotIdx >= 0 || st.mobilePickerSlotIdx >= 0;
      if (pickerOpen && readyUnlocked && st.mode === "easy") renderEasyControls();
      if (change?.event === "deleted" && !change.upload) {
        st.jobs = st.jobs.filter(j => j.id !== change.id);
        if (readyUnlocked) renderStageAndFilmstrip();
      }
      if (!change?.upload) st._refreshMovedJobs = true;
      clearTimeout(st._libraryRefreshTimer);
      st._libraryRefreshTimer = setTimeout(() => {
        if (currentStatus()?.private_task_gate?.locked) return;
        if (st.openAssetSlotIdx >= 0 || st.mobilePickerSlotIdx >= 0) refreshAssetLibrary();
        if (st._refreshMovedJobs && currentStatus()?.state === "ready") {
          st._refreshMovedJobs = false;
          refreshEasyJobs(true, true);
        }
      }, 200);
    },
    invalidateJobCache: invalidateJobExecutionCache,
    openSessionPopoverLogs,
    hasOpenFloatingMenu,
    closeFloatingMenus,
    setMode,
  };

  if (typeof window.renderCustomSelect === "function") {
    window.renderCustomSelect();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initStudio);
  } else {
    initStudio();
  }
})();
