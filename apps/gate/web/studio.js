// Comfy Colab Kit — Dual-Mode Studio, Dynamic GPU Queue Hunting & 10-Channel Notification UI
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  const HEAVY_PROFILES = new Set(["minimax-h3-image", "minimax-h3-video", "qwen-image", "moss-image"]);
  const DEFAULT_GPUS = [
    { id: "L4", name: "L4", vram: "24 GB", eligible: true },
    { id: "G4", name: "G4", vram: "96 GB", eligible: true },
    { id: "A100", name: "A100", vram: "80 GB", eligible: true },
    { id: "H100", name: "H100", vram: "80 GB", eligible: true },
    { id: "T4", name: "T4", vram: "16 GB", eligible: true },
  ];

  const st = {
    mode: localStorage.getItem("kit.view_mode") === "pro" ? "pro" : "easy",
    gpuQueuesByProfile: {},
    activeWorkflowId: "",
    widgets: [],
    seedLocked: {},
    uploadedThumbs: {},
    pendingRefUpload: null,
    jobs: [],
    selectedJobId: "",
    selectedOutIdx: 0,
    liveProgress: null, // { value, max, overallPct, doneNodes, totalNodes, stage }
    liveStage: null,
    livePreviewUrl: "",
    openAssetSlotIdx: -1,
    mobilePickerSlotIdx: -1,
    assetFilterSrc: "all", // 'all' | 'comfy' | 'archive'
    assetSearchQuery: "",
    libraryAssets: [],
    libraryLoading: false,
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
  };

  function isZh() {
    return (typeof lang !== "undefined" ? lang : "zh") === "zh";
  }

  function currentStatus() {
    return typeof S !== "undefined" ? S : null;
  }

  function currentProfiles() {
    return typeof profiles !== "undefined" && Array.isArray(profiles) ? profiles : [];
  }

  function currentSelectedProfileId() {
    return typeof selectedProfileId !== "undefined" ? selectedProfileId : "";
  }

  async function gateApi(path, opts = {}) {
    const r = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
    const j = await r.json().catch(() => ({}));
    if (r.status === 401 && (j.error === "login_required" || j.error === "setup_required")) {
      window.location.replace("/login?next=" + encodeURIComponent(window.location.pathname + window.location.search));
      throw new Error(j.message || "请先登录");
    }
    if (!r.ok) throw new Error(j.message || j.error || `HTTP ${r.status}`);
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

  async function pushHotHuntUpdate(pid) {
    if (!isActivelyHunting()) return;
    const accels = getEnabledAccelerators(pid);
    if (!accels.length) return;
    try {
      await gateApi("/_gate/wake/queue", {
        method: "POST",
        body: JSON.stringify({ profile: pid, accelerators: accels }),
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
    const pid = (isActivelyHunting() && s?.profile) ? s.profile : (currentSelectedProfileId() || s?.profile || "default");
    const queue = getQueueForProfile(pid);
    const catalogMap = new Map(serverGpus().map((g) => [g.id, g]));

    const titleEl = $("gpu-queue-title");
    if (titleEl) titleEl.textContent = isZh() ? "候选显卡与顺序" : "Candidate GPUs & Order";

    const cuEl = $("gpu-cu-pill");
    if (cuEl) {
      const bal = s?.cu?.balance;
      cuEl.textContent = bal != null ? (isZh() ? `余额 ${Number(bal).toFixed(1)} CU` : `${Number(bal).toFixed(1)} CU`) : "";
    }

    let orderRank = 0;
    box.innerHTML = queue.map((item, idx) => {
      const meta = catalogMap.get(item.id) || { id: item.id, name: item.id, vram: "" };
      const rank = item.enabled ? (++orderRank) : "—";
      return `
        <div class="gpu-q-row ${item.enabled ? "enabled" : "disabled"}" data-gpu="${esc(item.id)}">
          <label class="gpu-q-lbl">
            <input type="checkbox" class="gpu-q-chk" data-idx="${idx}" ${item.enabled ? "checked" : ""}>
            <span class="gpu-q-rank">${rank}</span>
            <span class="gpu-q-name">${esc(meta.name || item.id)}</span>
            ${meta.vram ? `<span class="gpu-q-vram">${esc(meta.vram)}</span>` : ""}
          </label>
          <div class="gpu-q-moves">
            <button type="button" class="gpu-move-btn" data-dir="-1" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} aria-label="上移">↑</button>
            <button type="button" class="gpu-move-btn" data-dir="1" data-idx="${idx}" ${idx === queue.length - 1 ? "disabled" : ""} aria-label="下移">↓</button>
          </div>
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

  function huntStateBadge(state) {
    if (isZh()) {
      return {
        trying: "申请中",
        full: "无空闲",
        timeout: "请求超时",
        network: "网络波动",
        rate_limited: "限流退避",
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
      loop: "Looping to head",
      skipped: "Skipped",
      allocated: "Allocated",
      error: "Fatal error",
    }[state] || state;
  }

  let _serverClockOffset = 0;

  function formatHuntLiveTitle(s, nowSec) {
    const hunt = s?.hunt || {};
    const roundNo = hunt.round || 1;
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
    const show = isActivelyHunting() || (s?.state === "failed" && hist.length > 0);

    panel.hidden = !show;
    cardEl.classList.toggle("hunting-wide", show);
    gridEl.classList.toggle("hunting-active", show);
    if (!show) return;

    const pid = s?.profile || currentSelectedProfileId();
    const cands = (Array.isArray(hunt.candidates) && hunt.candidates.length)
      ? hunt.candidates
      : getEnabledAccelerators(pid);
    const curGpu = hunt.current_gpu || "";
    const curIdx = cands.indexOf(curGpu);
    if (serverNow) {
      _serverClockOffset = serverNow - (Date.now() / 1000);
    } else if (s?.server_time) {
      _serverClockOffset = s.server_time - (Date.now() / 1000);
    }
    const nowSec = (Date.now() / 1000) + _serverClockOffset;
    const waitSec = hunt.started_at ? Math.max(0, nowSec - hunt.started_at) : 0;

    const statusTitle = formatHuntLiveTitle(s, nowSec);

    const pillsHtml = cands.map((g, idx) => {
      let cls = "hunt-step-pill";
      let sub = "";
      if (isActivelyHunting()) {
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

    const totalTries = hist.filter((r) => r.gpu !== "LOOP").length;
    const rowsHtml = hist.map((r) => {
      const isLoop = r.gpu === "LOOP";
      const gpuTxt = isLoop ? (isZh() ? "循环" : "Loop") : r.gpu;
      const attTxt = isLoop ? r.attempt : `(${r.attempt})`;
      return `
        <div class="hunt-h-row">
          <div class="hunt-h-left">
            <span>${esc(fmtTimeOfDay(r.ts))}</span>
            <span>${isZh() ? `第${r.round}轮` : `R${r.round}`}</span>
            <span class="hunt-h-gpu">${esc(gpuTxt)}</span>
            <span>${esc(attTxt)}</span>
          </div>
          <span class="hunt-h-st ${esc(r.state)}">${esc(huntStateBadge(r.state))}</span>
        </div>
      `;
    }).join("");

    panel.innerHTML = `
      <div class="hunt-status-card">
        <div class="hunt-status-top">
          <div class="hunt-status-title">
            ${isActivelyHunting() ? '<span class="hunt-pulse"></span>' : ""}
            <span id="hunt-status-title-txt">${esc(statusTitle)}</span>
          </div>
          <span class="hunt-wait-txt" id="hunt-wait-clock">${isZh() ? `已等 ${fmtWaitClock(waitSec)}` : `Waited ${fmtWaitClock(waitSec)}`}</span>
        </div>
        <div class="hunt-stepper">${pillsHtml}</div>
      </div>
      <div class="hunt-history-card">
        <div class="hunt-history-head">
          <b>${isZh() ? "抢卡记录" : "Hunt History"}</b>
          <span>${isZh() ? `共 ${totalTries} 次尝试` : `${totalTries} attempts`}</span>
        </div>
        <div class="hunt-history-list">
          ${rowsHtml || `<div class="ntf-empty">${isZh() ? "正在发起首次申请…" : "Starting first request…"}</div>`}
        </div>
      </div>
    `;
  }

  // ── Header Mode Switch, Timer & Stop Controls ────────────────────────────
  function setMode(nextMode) {
    st.mode = nextMode === "pro" ? "pro" : "easy";
    try { localStorage.setItem("kit.view_mode", st.mode); } catch (_) { /* ignore */ }
    syncHeaderAndViewport();
    if (st.mode === "easy") {
      syncEasyFormFromBridge();
      refreshEasyJobs();
    } else {
      const bridge = getBridge();
      if (bridge) bridge.setProGraphMode();
    }
  }

  function syncHeaderAndViewport() {
    const s = currentStatus();
    const isReady = Boolean(s && s.state === "ready");
    const modeSeg = $("mode-seg");
    const btnEasy = $("mode-easy-btn");
    const btnPro = $("mode-pro-btn");
    const studioEl = $("easy-studio");
    const frame = $("comfy-frame");
    const hdrStop = $("hdr-stop-btn");
    const hdrExt = $("hdr-ext-btn");
    const notifyBtnLbl = $("notify-btn-lbl");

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
      const showExt = Boolean(isReady && s.warn && s.can_extend && s.you?.owner);
      hdrExt.hidden = !showExt;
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

    // Format header GPU + remaining minutes
    const hGpu = $("h-gpu");
    if (hGpu && isReady) {
      const compactMobile = window.innerWidth <= 640;
      const parts = [];
      if (s.accelerator) parts.push(s.accelerator);
      if (!compactMobile && s.cu && s.cu.per_hour != null) {
        parts.push(`${Number(s.cu.per_hour).toFixed(2).replace(/\.?0+$/, "")} CU/h`);
      }
      if (s.remaining_s != null) {
        const mins = Math.max(0, Math.floor(s.remaining_s / 60));
        parts.push(compactMobile ? `${mins}m` : (isZh() ? `剩余 ${mins}m` : `${mins}m left`));
      }
      if (parts.length) {
        hGpu.textContent = parts.join(" · ");
        hGpu.style.display = "inline-flex";
      }
    }

    if (isReady) {
      if (frame) {
        frame.classList.add("frame-mounted");
        frame.classList.toggle("frame-visible", st.mode === "pro");
        frame.classList.toggle("frame-hidden", st.mode === "easy");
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

  // ── Easy Mode: Bridge & Workflow Form ────────────────────────────────────
  function getBridge() {
    const frame = $("comfy-frame");
    try {
      return frame?.contentWindow?.__kitBridge || null;
    } catch (_) {
      return null;
    }
  }

  function activeProfileObj() {
    const s = currentStatus();
    const pid = s?.profile || currentSelectedProfileId();
    return currentProfiles().find((p) => p.id === pid) || currentProfiles()[0] || null;
  }

  function fallbackInputsFromProfile(wf) {
    const raw = Array.isArray(wf?.app_inputs) ? wf.app_inputs : [];
    return raw.map((spec) => {
      const [nodeId, widgetName, customLbl] = spec;
      const isMp = widgetName === "megapixels" || String(widgetName || "").endsWith(".megapixels");
      let kind = "text";
      let defaultVal = "";
      let options = {};
      if (widgetName === "image") kind = "image";
      else if (widgetName === "file") kind = "video";
      else if (widgetName === "switch" || widgetName === "switch_1" || /增强|enhancer|自定义/i.test(customLbl || "")) {
        kind = "boolean";
        defaultVal = widgetName !== "switch" || /增强|enhancer/i.test(customLbl || "");
      } else if (widgetName === "aspect_ratio") {
        kind = "combo";
        defaultVal = "1:1 (Square)";
        options = { values: ["1:1 (Square)", "16:9 (Widescreen)", "9:16 (Vertical)", "4:3 (Standard)", "3:4 (Portrait)", "3:2 (Photo)", "2:3 (Classic Portrait)"] };
      } else if (isMp) {
        kind = "number";
        defaultVal = 4;
        options = { min: 1, max: 16, step: 1 };
      } else if (["width", "height", "denoise", "steps", "length", "batch_size", "strength", "resolution"].includes(widgetName)) {
        kind = "number";
        defaultVal = (widgetName === "width" || widgetName === "height") ? 1024 : 1;
      } else if (widgetName === "seed" || widgetName === "noise_seed") {
        kind = "seed";
        defaultVal = 573390858548243;
      } else if (["prompt", "text", "replace", "value"].includes(widgetName)) {
        kind = "multiline";
      }
      const label = String(customLbl || widgetName)
        .replace(/^正向提示词\s*(\([^)]*\))?$/i, "提示词")
        .replace(/^负面提示词\s*(\([^)]*\))?$/i, "反向提示词");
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

  function renderWorkflowTabs() {
    const tabsEl = $("easy-wf-tabs");
    if (!tabsEl) return;
    const prof = activeProfileObj();
    if (!prof || !Array.isArray(prof.workflows)) {
      tabsEl.innerHTML = "";
      return;
    }
    const onDemand = new Set(currentStatus()?.models?.on_demand || []);
    const wfs = prof.workflows.filter((w) => !w.optional || !onDemand.has(w.id));
    if (!st.activeWorkflowId || !wfs.some((w) => w.id === st.activeWorkflowId)) {
      st.activeWorkflowId = (wfs[0] && wfs[0].id) || "";
    }
    tabsEl.innerHTML = wfs.map((w) => {
      const shortTitle = String(w.title || w.id).split("（")[0].split("(")[0].trim();
      const needFetch = onDemand.has(w.id);
      return `<button type="button" class="easy-wf-tab ${w.id === st.activeWorkflowId ? "active" : ""}" data-wf="${esc(w.id)}" title="${esc(w.title || w.id)}">${esc(shortTitle)}${needFetch ? " ⬇" : ""}</button>`;
    }).join("");

    tabsEl.querySelectorAll(".easy-wf-tab").forEach((btn) => {
      btn.onclick = () => selectEasyWorkflow(btn.dataset.wf);
    });

    const mobWf = $("easy-mobile-wf");
    if (mobWf) {
      const curWf = wfs.find((w) => w.id === st.activeWorkflowId);
      mobWf.textContent = curWf ? (curWf.title || curWf.id) : "";
    }
  }

  async function selectEasyWorkflow(wfId, pendingUpload = null) {
    if (!wfId) return;
    st.activeWorkflowId = wfId;
    if (pendingUpload) st.pendingRefUpload = pendingUpload;
    renderWorkflowTabs();

    const s = currentStatus();
    const onDemand = s?.models?.on_demand || [];
    if (onDemand.includes(wfId)) {
      try {
        await gateApi("/_gate/fetch", { method: "POST", body: JSON.stringify({ workflows: [wfId] }) });
      } catch (e) {
        alert(e.message);
      }
    }

    const bridge = getBridge();
    if (bridge && bridge.isReady()) {
      try {
        await bridge.loadWorkflow(wfId);
      } catch (e) {
        console.warn("[studio] loadWorkflow:", e);
      }
    }
    syncEasyFormFromBridge();
  }

  function syncEasyFormFromBridge() {
    renderWorkflowTabs();
    const prof = activeProfileObj();
    const wf = prof?.workflows?.find((w) => w.id === st.activeWorkflowId) || prof?.workflows?.[0];
    if (!wf) return;

    const bridge = getBridge();
    if (bridge && bridge.isReady()) {
      const bridgeWf = bridge.getActiveWorkflowId();
      if (bridgeWf && bridgeWf !== wf.id) {
        bridge.loadWorkflow(wf.id).then(() => syncEasyFormFromBridge()).catch(() => {});
        return;
      }
      const liveInputs = bridge.readPromotedInputs(wf.app_inputs);
      st.widgets = liveInputs.length ? liveInputs : fallbackInputsFromProfile(wf);
    } else {
      st.widgets = fallbackInputsFromProfile(wf);
    }

    // Apply pending reference image (e.g. from clicking "用作参考图" on a T2I output!)
    if (st.pendingRefUpload) {
      const firstMedia = st.widgets.find((w) => w.kind === "image" || w.kind === "video");
      if (firstMedia) {
        const { uploadedName, previewUrl } = st.pendingRefUpload;
        st.pendingRefUpload = null;
        firstMedia.value = uploadedName;
        st.uploadedThumbs[`${firstMedia.nodeId}:${firstMedia.widgetName}`] = previewUrl;
        if (bridge && bridge.isReady()) {
          bridge.writeWidgetValue(firstMedia.nodeId, firstMedia.widgetName, uploadedName);
        }
      }
    }

    renderEasyControls();
  }

  function setWidgetVal(w, val, rerender = false) {
    w.value = val;
    const bridge = getBridge();
    if (bridge && bridge.isReady()) {
      bridge.writeWidgetValue(w.nodeId, w.widgetName, val);
    }
    const mobInput = $("easy-mobile-prompt");
    if (mobInput && isPrimaryPromptWidget(w)) {
      mobInput.value = String(val || "");
    }
    if (rerender) renderEasyControls();
  }

  function isEnhancerWidget(w) {
    return w.kind === "boolean" && (/增强|enhancer|pe\b/i.test(w.label) || w.requestedName === "switch");
  }

  function isPrimaryPromptWidget(w) {
    return w.kind === "multiline" && !/反向|负面|negative/i.test(w.label);
  }

  async function uploadFileToComfy(file) {
    const fd = new FormData();
    fd.append("image", file, file.name);
    fd.append("overwrite", "true");
    const r = await fetch("/upload/image", { method: "POST", body: fd });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.message || j.error || `上传失败 (${r.status})`);
    return j.name || file.name;
  }

  function isMobileViewport() {
    return window.innerWidth <= 860;
  }

  async function refreshAssetLibrary() {
    if (st.libraryLoading) return;
    st.libraryLoading = true;
    try {
      const res = await gateApi("/_gate/archive/library?limit=80");
      st.libraryAssets = Array.isArray(res.assets) ? res.assets : [];
      if (st.openAssetSlotIdx >= 0 || st.mobilePickerSlotIdx >= 0) {
        renderEasyControls();
      }
    } catch (_) {
      /* ignore transient */
    } finally {
      st.libraryLoading = false;
    }
  }

  function collectUnifiedAssetItems(mw) {
    const items = [];
    const seenComfy = new Set();
    const bridge = getBridge();
    const optVals = Array.isArray(mw?.options?.values) ? mw.options.values : [];
    const bridgeVals = (bridge && typeof bridge.listComfyInputFiles === "function") ? bridge.listComfyInputFiles() : [];
    for (const raw of [...optVals, ...bridgeVals]) {
      const fname = String(raw || "").trim();
      if (!fname || seenComfy.has(fname)) continue;
      if (mw?.kind === "image" && /\.(mp4|webm|mov|mkv|wav|mp3)$/i.test(fname)) continue;
      seenComfy.add(fname);
      items.push({
        key: `comfy:${fname}`,
        src: "comfy",
        filename: fname,
        thumbUrl: `/view?filename=${encodeURIComponent(fname)}&type=input`,
        assetId: "",
      });
    }
    for (const a of st.libraryAssets) {
      if (!a || !a.id) continue;
      const isVid = isVideoMimeOrName(a.mime, a.filename);
      if (mw?.kind === "image" && isVid) continue;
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
    if (asset.kind === "input") return rawName;
    const sha10 = String(asset.sha256 || "").slice(0, 10);
    return sha10 ? `ref_${sha10}_${rawName}` : `ref_${rawName}`;
  }

  async function applyArchivedAssetToWidget(mw, asset) {
    if (!mw || !asset) return;
    const wkey = `${mw.nodeId}:${mw.widgetName}`;
    const previewUrl = asset.thumb_url || asset.thumbUrl || asset.url || asset.assetUrl || `/_gate/archive/assets/${encodeURIComponent(asset.id || asset.assetId)}`;
    const optimisticName = computeOptimisticStagedName(asset);

    // 0ms instant optimistic UI update (zero browser download/upload)
    st.uploadedThumbs[wkey] = previewUrl;
    st.openAssetSlotIdx = -1;
    st.mobilePickerSlotIdx = -1;
    setWidgetVal(mw, optimisticName, true);

    const aid = asset.id || asset.assetId;
    if (!aid) return;
    try {
      const res = await gateApi(`/_gate/archive/assets/${encodeURIComponent(aid)}/stage_input`, { method: "POST" });
      if (res?.name && res.name !== optimisticName) {
        st.uploadedThumbs[wkey] = res.thumb_url || previewUrl;
        setWidgetVal(mw, res.name, true);
      }
    } catch (err) {
      if (typeof window.showToast === "function") window.showToast(err.message);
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

    const gridHtml = filtered.length > 0
      ? filtered.map((it, i) => {
          const isAct = curVal === it.filename || (it.sha256 && curVal.includes(it.sha256.slice(0, 10)));
          return `
            <button type="button" class="easy-asset-item ${isAct ? "active" : ""}" data-pick-slot="${slotIdx}" data-pick-idx="${i}" title="${esc(it.filename)}">
              <div class="easy-asset-thumb-box">
                <img src="${esc(it.thumbUrl)}" alt="" loading="lazy">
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
          <button type="button" class="easy-asset-upload-btn" data-trigger-upload="${slotIdx}">${isZh() ? "+ 上传本地图" : "+ Upload"}</button>
        </div>
        <div class="easy-asset-filters">
          <div class="easy-asset-pills">
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "all" ? "active" : ""}" data-asset-filter="all">${isZh() ? "全部" : "All"} (${allItems.length})</button>
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "comfy" ? "active" : ""}" data-asset-filter="comfy">${isZh() ? "实例 input" : "VM input"}</button>
            <button type="button" class="easy-asset-pill ${st.assetFilterSrc === "archive" ? "active" : ""}" data-asset-filter="archive">${isZh() ? "历史归档" : "Archive"}</button>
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

  function renderEasyControls() {
    const formEl = $("easy-form-scroll");
    if (!formEl) return;

    const mediaWidgets = st.widgets.filter((w) => w.kind === "image" || w.kind === "video");
    const enhancerWidget = st.widgets.find(isEnhancerWidget) || null;
    const mainPrompt = st.widgets.find(isPrimaryPromptWidget) || null;
    const otherWidgets = st.widgets.filter(
      (w) => w !== enhancerWidget && w !== mainPrompt && w.kind !== "image" && w.kind !== "video"
    );

    // Mobile Page-Jump Sub-View for Asset Picker (when mobilePickerSlotIdx >= 0)
    if (isMobileViewport() && st.mobilePickerSlotIdx >= 0 && mediaWidgets[st.mobilePickerSlotIdx]) {
      const slotIdx = st.mobilePickerSlotIdx;
      const mw = mediaWidgets[slotIdx];
      const slotLbl = mediaWidgets.length > 1 ? `${isZh() ? "参考图" : "Ref"} ${slotIdx + 1}` : (mw.label || (isZh() ? "参考图" : "Reference"));
      const pickerData = renderAssetLibraryBodyHtml(mw, slotIdx);
      formEl.innerHTML = `
        <div class="easy-field easy-mobile-picker-view">
          <div class="easy-mobile-picker-head">
            <button type="button" class="easy-mobile-back-btn" id="easy-mob-picker-back">${isZh() ? "← 返回参数" : "← Back"}</button>
            <span class="easy-lbl">${esc(isZh() ? `选择${slotLbl}` : `Select ${slotLbl}`)}</span>
          </div>
          ${pickerData.html}
          <input type="file" accept="${mw.kind === "video" ? "video/*,image/*" : "image/*"}" hidden data-ref-file="${slotIdx}">
        </div>
      `;
      bindAssetLibraryEvents(formEl, mediaWidgets, slotIdx, pickerData.filtered);
      return;
    }

    const htmlParts = [];
    const desktopPopoversMap = new Map();

    // 1. Reference Image / Video Slots (Desktop: DropZone + Anchored Floating Dropdown; Mobile: Jump to Sub-Page)
    if (mediaWidgets.length > 0) {
      const slotsHtml = mediaWidgets.map((mw, idx) => {
        const key = `${mw.nodeId}:${mw.widgetName}`;
        const curName = String(mw.value || "");
        const thumbUrl = st.uploadedThumbs[key] || (curName ? `/view?filename=${encodeURIComponent(curName)}&type=input` : "");
        const hasVal = Boolean(curName);
        const slotLbl = mediaWidgets.length > 1 ? `${isZh() ? "参考图" : "Ref"} ${idx + 1}` : (mw.label || (isZh() ? "参考图" : "Reference"));
        const isOpen = !isMobileViewport() && st.openAssetSlotIdx === idx;
        let popoverHtml = "";
        if (isOpen) {
          const pData = renderAssetLibraryBodyHtml(mw, idx);
          desktopPopoversMap.set(idx, pData.filtered);
          popoverHtml = `
            <div class="easy-ref-popover" data-ref-popover="${idx}">
              <div class="easy-asset-head">
                <span>${isZh() ? "选择参考素材" : "Select Reference Asset"}</span>
                <button type="button" class="easy-asset-close" data-close-asset-pop="1" aria-label="关闭">✕</button>
              </div>
              ${pData.html}
            </div>
          `;
        }
        return `
          <div class="easy-ref-slot" data-ref-slot-wrap="${idx}">
            <div class="easy-ref-card ${hasVal ? "filled" : ""} ${isOpen ? "open" : ""}" data-ref-idx="${idx}">
              ${thumbUrl
                ? `<img class="easy-ref-thumb" src="${esc(thumbUrl)}" alt="" onerror="this.style.display='none'">`
                : `<div class="easy-ref-thumb">+</div>`}
              <div class="easy-ref-meta">
                <div class="easy-ref-name" title="${esc(curName || slotLbl)}">${esc(hasVal ? curName : slotLbl)}</div>
                <div class="easy-ref-actions">
                  <button type="button" class="easy-ref-link" data-open-library="${idx}">
                    ${isMobileViewport()
                      ? (isZh() ? "打开素材库 →" : "Asset Library →")
                      : (isOpen ? (isZh() ? "收起素材库 ▲" : "Hide Library ▲") : (isZh() ? "从素材库选择 ▾" : "Choose Asset ▾"))}
                  </button>
                  <span style="color:var(--muted)">·</span>
                  <button type="button" class="easy-ref-link muted" data-trigger-upload="${idx}">${isZh() ? "上传本地" : "Upload"}</button>
                </div>
              </div>
              <input type="file" accept="${mw.kind === "video" ? "video/*,image/*" : "image/*"}" hidden data-ref-file="${idx}">
            </div>
            ${popoverHtml}
          </div>
        `;
      }).join("");
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${isZh() ? (mediaWidgets[0].kind === "video" ? "参考媒体" : "参考图") : "Reference"}</span>
            <span style="font-size:11px;color:var(--muted)">${isMobileViewport() ? "" : (isZh() ? "支持拖放图片" : "Drag & drop")}</span>
          </div>
          <div class="easy-ref-list">${slotsHtml}</div>
        </div>
      `);
    }

    // 2. Main Prompt ("提示词") + Optional Prompt Enhancer Switch
    if (mainPrompt) {
      const enhHtml = enhancerWidget ? `
        <button type="button" class="easy-switch-btn" id="easy-enh-btn" role="switch" aria-checked="${Boolean(enhancerWidget.value)}">
          <span>${isZh() ? "提示词增强" : "Prompt Enhancer"}</span>
          <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
        </button>
      ` : "";
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <label class="easy-lbl" for="easy-main-prompt">${esc(mainPrompt.label || "提示词")}</label>
            ${enhHtml}
          </div>
          <textarea id="easy-main-prompt" class="easy-textarea" rows="4" placeholder="${isZh() ? "输入画面描述…" : "Describe what to generate…"}">${esc(mainPrompt.value ?? "")}</textarea>
        </div>
      `);
    } else if (enhancerWidget) {
      htmlParts.push(`
        <div class="easy-field">
          <div class="easy-field-head">
            <span class="easy-lbl">${isZh() ? "提示词增强" : "Prompt Enhancer"}</span>
            <button type="button" class="easy-switch-btn" id="easy-enh-btn" role="switch" aria-checked="${Boolean(enhancerWidget.value)}">
              <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
            </button>
          </div>
        </div>
      `);
    }

    // 3. Remaining Controls (group width & height side-by-side cleanly)
    const widthW = otherWidgets.find((w) => w.requestedName === "width" || w.widgetName === "width");
    const heightW = otherWidgets.find((w) => w.requestedName === "height" || w.widgetName === "height");
    const pairedSet = (widthW && heightW) ? new Set([widthW, heightW]) : new Set();
    let pairRendered = false;

    for (const w of otherWidgets) {
      if (pairedSet.has(w)) {
        if (pairRendered) continue;
        pairRendered = true;
        htmlParts.push(`
          <div class="easy-num-pair">
            <div class="easy-field">
              <label class="easy-lbl">${esc(widthW.label || "宽度")}</label>
              <input type="number" class="easy-input" data-wkey="${widthW.nodeId}:${esc(widthW.widgetName)}" value="${esc(widthW.value ?? 1024)}" step="${widthW.options.step || 16}" min="${widthW.options.min ?? 64}" max="${widthW.options.max ?? 8192}">
            </div>
            <div class="easy-field">
              <label class="easy-lbl">${esc(heightW.label || "高度")}</label>
              <input type="number" class="easy-input" data-wkey="${heightW.nodeId}:${esc(heightW.widgetName)}" value="${esc(heightW.value ?? 1024)}" step="${heightW.options.step || 16}" min="${heightW.options.min ?? 64}" max="${heightW.options.max ?? 8192}">
            </div>
          </div>
        `);
        continue;
      }

      const wkey = `${w.nodeId}:${w.widgetName}`;
      if (w.kind === "boolean") {
        htmlParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <span class="easy-lbl">${esc(w.label)}</span>
              <button type="button" class="easy-switch-btn" data-bool-key="${esc(wkey)}" role="switch" aria-checked="${Boolean(w.value)}">
                <span class="easy-switch-track ${w.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
              </button>
            </div>
          </div>
        `);
      } else if (w.kind === "combo" && Array.isArray(w.options.values)) {
        const vals = w.options.values;
        const shortPills = vals.length <= 7 && vals.every((v) => String(v).length <= 16);
        if (shortPills) {
          const pills = vals.map((v) => {
            const disp = String(v).replace(/\s*\([^)]*\)\s*$/, "");
            return `<button type="button" class="easy-choice-pill ${String(w.value) === String(v) ? "active" : ""}" data-combo-key="${esc(wkey)}" data-val="${esc(v)}">${esc(disp)}</button>`;
          }).join("");
          htmlParts.push(`
            <div class="easy-field">
              <span class="easy-lbl">${esc(w.label)}</span>
              <div class="easy-pill-choices">${pills}</div>
            </div>
          `);
        } else {
          const opts = vals.map((v) => `<option value="${esc(v)}" ${String(w.value) === String(v) ? "selected" : ""}>${esc(v)}</option>`).join("");
          htmlParts.push(`
            <div class="easy-field">
              <label class="easy-lbl">${esc(w.label)}</label>
              <select class="easy-select" data-select-key="${esc(wkey)}">${opts}</select>
            </div>
          `);
        }
      } else if (w.kind === "seed") {
        const locked = Boolean(st.seedLocked[wkey]);
        htmlParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <label class="easy-lbl">${esc(w.label || "随机种子")}</label>
              <label class="ntf-chk-lbl" style="font-size:12px">
                <input type="checkbox" data-seed-lock="${esc(wkey)}" ${locked ? "" : "checked"}>
                <span>${isZh() ? "每次随机" : "Randomize"}</span>
              </label>
            </div>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" value="${esc(w.value ?? 1)}" ${locked ? "" : "disabled"}>
          </div>
        `);
      } else if (isMegapixelWidget(w)) {
        const curMp = Number(w.value ?? 1);
        const minMp = typeof w.options.min === "number" ? w.options.min : 0.25;
        const maxMp = typeof w.options.max === "number" ? w.options.max : 16;
        const candidates = [0.5, 1, 2, 4, 8, 16].filter((v) => v >= minMp - 1e-6 && v <= maxMp + 1e-6);
        const pillsHtml = candidates.map((v) =>
          `<button type="button" class="easy-choice-pill ${Math.abs(curMp - v) < 0.02 ? "active" : ""}" data-mp-key="${esc(wkey)}" data-mp-val="${v}">${v} MP</button>`
        ).join("");
        htmlParts.push(`
          <div class="easy-field">
            <div class="easy-field-head">
              <label class="easy-lbl">${esc(w.label)}</label>
              <span style="font:600 11.5px var(--mono);color:var(--y)">${Number.isFinite(curMp) ? curMp : 1} MP</span>
            </div>
            <div class="easy-pill-choices">${pillsHtml}</div>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" value="${esc(w.value ?? 1)}" step="${w.options.step || 0.5}" min="${minMp}" max="${maxMp}">
          </div>
        `);
      } else if (w.kind === "number") {
        const isFloat = !Number.isInteger(Number(w.value)) || ["denoise", "cfg", "megapixels", "strength"].includes(w.requestedName);
        htmlParts.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(w.label)}</label>
            <input type="number" class="easy-input" data-wkey="${esc(wkey)}" value="${esc(w.value ?? 0)}" step="${w.options.step || (isFloat ? 0.05 : 1)}" ${w.options.min != null ? `min="${w.options.min}"` : ""} ${w.options.max != null ? `max="${w.options.max}"` : ""}>
          </div>
        `);
      } else if (w.kind === "multiline") {
        htmlParts.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(w.label)}</label>
            <textarea class="easy-textarea" rows="2" data-text-key="${esc(wkey)}">${esc(w.value ?? "")}</textarea>
          </div>
        `);
      } else {
        htmlParts.push(`
          <div class="easy-field">
            <label class="easy-lbl">${esc(w.label)}</label>
            <input type="text" class="easy-input" data-text-key="${esc(wkey)}" value="${esc(w.value ?? "")}">
          </div>
        `);
      }
    }

    formEl.innerHTML = htmlParts.join("");

    // Bind events
    const findByKey = (k) => st.widgets.find((w) => `${w.nodeId}:${w.widgetName}` === k);

    const mainTa = $("easy-main-prompt");
    if (mainTa && mainPrompt) {
      mainTa.oninput = () => setWidgetVal(mainPrompt, mainTa.value, false);
    }

    const enhBtn = $("easy-enh-btn");
    if (enhBtn && enhancerWidget) {
      enhBtn.onclick = () => {
        setWidgetVal(enhancerWidget, !enhancerWidget.value, true);
        syncMobileQuickBar();
      };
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

    formEl.querySelectorAll("[data-combo-key]").forEach((pill) => {
      pill.onclick = () => {
        const w = findByKey(pill.dataset.comboKey);
        if (w) setWidgetVal(w, pill.dataset.val, true);
      };
    });

    formEl.querySelectorAll("[data-select-key]").forEach((sel) => {
      sel.onchange = () => {
        const w = findByKey(sel.dataset.selectKey);
        if (w) setWidgetVal(w, sel.value, false);
      };
    });

    formEl.querySelectorAll("[data-seed-lock]").forEach((chk) => {
      chk.onchange = () => {
        st.seedLocked[chk.dataset.seedLock] = !chk.checked;
        renderEasyControls();
      };
    });

    formEl.querySelectorAll("[data-wkey]").forEach((inp) => {
      inp.onchange = () => {
        const w = findByKey(inp.dataset.wkey);
        if (!w) return;
        const n = Number(inp.value);
        if (!Number.isNaN(n)) setWidgetVal(w, n, false);
      };
    });

    formEl.querySelectorAll("[data-text-key]").forEach((inp) => {
      inp.oninput = () => {
        const w = findByKey(inp.dataset.textKey);
        if (w) setWidgetVal(w, inp.value, false);
      };
    });

    syncMobileQuickBar();
  }

  async function handleDirectFileUploadForSlot(mw, file) {
    if (!mw || !file) return;
    const localUrl = URL.createObjectURL(file);
    const wkey = `${mw.nodeId}:${mw.widgetName}`;
    st.uploadedThumbs[wkey] = localUrl;
    st.openAssetSlotIdx = -1;
    st.mobilePickerSlotIdx = -1;
    try {
      const uploadedName = await uploadFileToComfy(file);
      setWidgetVal(mw, uploadedName, true);
      refreshAssetLibrary();
    } catch (err) {
      alert(err.message);
    }
  }

  function toggleAssetPickerForSlot(idx) {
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
        if (item.src === "comfy") {
          delete st.uploadedThumbs[`${mw.nodeId}:${mw.widgetName}`];
          st.openAssetSlotIdx = -1;
          st.mobilePickerSlotIdx = -1;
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
            <span>${isZh() ? "提示词增强" : "Enhancer"}</span>
            <span class="easy-switch-track ${enhancerWidget.value ? "on" : ""}"><span class="easy-switch-thumb"></span></span>
          </button>
        `;
        const b = $("easy-mob-enh-btn");
        if (b) {
          b.onclick = () => {
            setWidgetVal(enhancerWidget, !enhancerWidget.value, true);
          };
        }
      } else {
        mobEnhWrap.innerHTML = "";
      }
    }
  }

  async function runEasyGeneration() {
    if (st.submitting) return;
    const bridge = getBridge();
    if (!bridge || !bridge.isReady()) {
      alert(isZh() ? "ComfyUI 引擎正在完成初始化，请稍候 1~2 秒再试" : "ComfyUI engine is still initializing, please retry in a moment.");
      return;
    }
    st.submitting = true;
    const runBtn = $("easy-run-btn");
    const mobRun = $("easy-mobile-run");
    if (runBtn) { runBtn.disabled = true; runBtn.textContent = isZh() ? "提交中…" : "Queueing…"; }
    if (mobRun) { mobRun.disabled = true; mobRun.textContent = "…"; }
    try {
      const seedTargets = st.widgets
        .filter((w) => w.kind === "seed" && !st.seedLocked[`${w.nodeId}:${w.widgetName}`])
        .map((w) => ({ nodeId: w.nodeId, widgetName: w.widgetName }));
      const res = await bridge.compileAndSubmit({ randomizeSeeds: seedTargets.length > 0, seedTargets });
      if (Array.isArray(res?.applied_seeds) && res.applied_seeds.length > 0) {
        for (const s of res.applied_seeds) {
          const targetW = st.widgets.find(
            (w) => String(w.nodeId) === String(s.nodeId) && (w.widgetName === s.widgetName || w.requestedName === s.widgetName)
          );
          if (targetW) {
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
      alert(err.message);
    } finally {
      st.submitting = false;
      if (runBtn) { runBtn.disabled = false; runBtn.textContent = isZh() ? "运行" : "Run"; }
      if (mobRun) { mobRun.disabled = false; mobRun.textContent = isZh() ? "运行" : "Run"; }
    }
  }

  // ── Easy Mode: Hero Preview Stage + Horizontal Output History Filmstrip ──
  async function refreshEasyJobs() {
    try {
      const res = await gateApi("/_gate/jobs?limit=40");
      st.jobs = Array.isArray(res.jobs) ? res.jobs : [];
      renderStageAndFilmstrip();
    } catch (_) { /* transient */ }
  }

  function isVideoMimeOrName(mime, fname) {
    return /^video\//i.test(mime || "") || /\.(mp4|webm|mov|mkv)$/i.test(fname || "");
  }

  async function useCurrentOutputAsReference(asset) {
    if (!asset || !asset.id) return;
    const previewUrl = asset.thumb_url || asset.url || `/_gate/archive/assets/${encodeURIComponent(asset.id)}`;
    const optimisticName = computeOptimisticStagedName(asset);

    const hasMediaSlot = st.widgets.some((w) => w.kind === "image" || w.kind === "video");
    if (hasMediaSlot) {
      const mw = st.widgets.find((w) => w.kind === "image" || w.kind === "video");
      await applyArchivedAssetToWidget(mw, asset);
    } else {
      const prof = activeProfileObj();
      const editWf = (prof?.workflows || []).find((w) =>
        Array.isArray(w.app_inputs) && w.app_inputs.some((inp) => inp[1] === "image" || inp[1] === "file")
      );
      if (!editWf) {
        alert(isZh() ? "当前预设没有支持参考图的工作流" : "This profile has no reference-image workflow.");
        return;
      }
      // Switch workflow immediately with optimistic name & preview, while server stages asset in parallel
      const stagePromise = gateApi(`/_gate/archive/assets/${encodeURIComponent(asset.id)}/stage_input`, { method: "POST" }).catch(() => null);
      await selectEasyWorkflow(editWf.id, { uploadedName: optimisticName, previewUrl });
      const staged = await stagePromise;
      if (staged?.name && staged.name !== optimisticName) {
        const mw = st.widgets.find((w) => w.kind === "image" || w.kind === "video");
        if (mw) {
          st.uploadedThumbs[`${mw.nodeId}:${mw.widgetName}`] = staged.thumb_url || previewUrl;
          setWidgetVal(mw, staged.name, true);
        }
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

  function formatStageProgress(curJob) {
    const lp = st.liveProgress;
    const stageInfo = lp?.stage || st.liveStage || null;
    const sk = stageInfo?.stageKind || "";
    const hasSteps = Boolean(lp && lp.max > 0);
    const stepPct = hasSteps ? Math.min(100, Math.max(0, Math.round((lp.value / lp.max) * 100))) : null;
    const overallPct = (typeof lp?.overallPct === "number") ? lp.overallPct : stepPct;

    let stageLabel = isZh() ? "正在生成画面…" : "Generating…";
    let detailLabel = "";
    if (curJob?.status === "queued") {
      stageLabel = isZh() ? "正在排队等待执行…" : "Queued…";
    } else if (curJob?.status === "archiving") {
      stageLabel = isZh() ? "正在归档保存高清成品…" : "Archiving output…";
    } else if (sk === "prompt_llm" || (hasSteps && lp.max >= 512)) {
      stageLabel = isZh() ? "提示词增强与视觉推理中…" : "Enhancing prompt…";
      if (hasSteps) detailLabel = isZh() ? `推理进度 ${lp.value} / ${lp.max}` : `${lp.value}/${lp.max}`;
    } else if (sk === "text_encode") {
      stageLabel = isZh() ? "正在编码提示词语义…" : "Encoding prompt…";
    } else if (sk === "model_load") {
      stageLabel = isZh() ? "正在装载模型权重到显存…" : "Loading model weights…";
    } else if (sk === "resize") {
      stageLabel = isZh() ? "正在按目标清晰度缩放画面…" : "Scaling target clarity…";
    } else if (sk === "vae_encode") {
      stageLabel = isZh() ? "正在编码参考图特征…" : "Encoding reference image…";
    } else if (sk === "vae_decode") {
      stageLabel = isZh() ? "正在高清解码输出图像…" : "Decoding high-res output…";
    } else if (sk === "sampler" || hasSteps) {
      stageLabel = isZh() ? "正在采样生成画面…" : "Sampling image…";
      if (hasSteps) detailLabel = isZh() ? `第 ${lp.value} / ${lp.max} 步` : `Step ${lp.value} / ${lp.max}`;
    }
    if (!detailLabel && lp?.totalNodes > 0) {
      detailLabel = isZh() ? `节点 ${lp.doneNodes || 0} / ${lp.totalNodes}` : `Nodes ${lp.doneNodes || 0}/${lp.totalNodes}`;
    }
    return { stageLabel, detailLabel, stepPct, overallPct };
  }

  function renderStageAndFilmstrip() {
    const heroEl = $("easy-hero-viewport");
    const stripEl = $("easy-filmstrip");
    const fnameEl = $("easy-stage-fname");
    const metaEl = $("easy-stage-meta");
    const actsEl = $("easy-stage-actions");
    if (!heroEl || !stripEl) return;

    const activeJobs = st.jobs.filter((j) => ["running", "archiving", "queued"].includes(j.status));
    const completedJobs = st.jobs.filter((j) => j.status === "completed" && Array.isArray(j.outputs) && j.outputs.length > 0);
    const allDisplay = [...activeJobs, ...completedJobs];

    const matchedSel = st.selectedJobId
      ? allDisplay.find((j) => j.id === st.selectedJobId || j.client_prompt_id === st.selectedJobId)
      : null;
    if (!matchedSel) {
      const preferred = activeJobs[0] || completedJobs[0] || null;
      st.selectedJobId = preferred ? preferred.id : "";
      st.selectedOutIdx = 0;
    } else if (st.selectedJobId !== matchedSel.id) {
      st.selectedJobId = matchedSel.id;
    }

    const curJob = allDisplay.find((j) => j.id === st.selectedJobId) || null;

    // Render Filmstrip
    const filmParts = [];
    activeJobs.forEach((aj) => {
      const pInfo = aj.status === "running" ? formatStageProgress(aj) : null;
      const pctNum = pInfo && typeof pInfo.stepPct === "number" ? pInfo.stepPct : (pInfo && typeof pInfo.overallPct === "number" ? pInfo.overallPct : null);
      const pctTxt = pctNum != null
        ? `${pctNum}%`
        : (aj.status === "queued" ? (isZh() ? "排队" : "Q") : "…");
      const barWidth = pctNum != null ? pctNum : (aj.status === "running" ? 28 : 0);
      filmParts.push(`
        <button type="button" class="easy-thumb-btn ${curJob?.id === aj.id ? "active" : ""}" data-job-id="${esc(aj.id)}" data-out-idx="0" title="${esc(aj.prompt_text || aj.id)}">
          <div class="easy-thumb-running">
            ${aj.status === "running" && st.livePreviewUrl ? `<img class="easy-thumb-latent" src="${esc(st.livePreviewUrl)}" alt="">` : ""}
            <span>${esc(pctTxt)}</span>
            <div class="easy-thumb-pbar"><span style="width:${barWidth}%"></span></div>
          </div>
        </button>
      `);
    });
    if (activeJobs.length > 0 && completedJobs.length > 0) {
      filmParts.push('<div class="easy-film-divider"></div>');
    }
    completedJobs.forEach((cj) => {
      const outs = cj.outputs || [];
      const out0 = outs[0];
      if (!out0) return;
      const isVid = isVideoMimeOrName(out0.mime, out0.filename);
      const thumbSrc = out0.thumb_url || (out0.has_thumb ? `/_gate/archive/thumbs/${encodeURIComponent(out0.id)}` : `/_gate/archive/assets/${encodeURIComponent(out0.id)}`);
      const isSel = curJob?.id === cj.id;
      filmParts.push(`
        <button type="button" class="easy-thumb-btn ${isSel ? "active" : ""}" data-job-id="${esc(cj.id)}" data-out-idx="0" title="${esc(out0.filename || "")}">
          ${isVid && !out0.has_thumb
            ? `<video src="${esc(thumbSrc)}" muted preload="metadata"></video>`
            : `<img src="${esc(thumbSrc)}" alt="" loading="lazy">`}
          ${isVid ? '<span class="easy-thumb-tag">▶</span>' : (outs.length > 1 ? `<span class="easy-thumb-tag">×${outs.length}</span>` : "")}
        </button>
      `);
    });
    stripEl.innerHTML = filmParts.join("");
    stripEl.querySelectorAll(".easy-thumb-btn").forEach((b) => {
      b.onclick = () => {
        st.selectedJobId = b.dataset.jobId;
        st.selectedOutIdx = Number(b.dataset.outIdx || 0);
        renderStageAndFilmstrip();
      };
    });

    // Render Hero Stage
    if (!curJob) {
      if (fnameEl) fnameEl.textContent = isZh() ? "准备就绪" : "Ready";
      if (metaEl) metaEl.textContent = "";
      if (actsEl) actsEl.innerHTML = "";
      heroEl.innerHTML = `<div class="easy-hero-empty"><span>${isZh() ? "在左侧输入提示词并点击「运行」，生成结果与历史缩略图将显示在这里" : "Enter a prompt and click Run to see outputs here."}</span></div>`;
      return;
    }

    if (["running", "archiving", "queued"].includes(curJob.status)) {
      const pInfo = formatStageProgress(curJob);
      const pctVal = typeof pInfo.stepPct === "number" ? pInfo.stepPct : (typeof pInfo.overallPct === "number" ? pInfo.overallPct : null);
      const overallVal = typeof pInfo.overallPct === "number" ? pInfo.overallPct : (pctVal ?? 0);
      const headerTxt = pctVal != null
        ? `${pInfo.stageLabel}${pInfo.detailLabel ? ` · ${pInfo.detailLabel}` : ""} (${pctVal}%)`
        : pInfo.stageLabel;
      if (fnameEl) fnameEl.textContent = headerTxt;
      if (metaEl) metaEl.textContent = curJob.accelerator || "";
      if (actsEl) {
        actsEl.innerHTML = `<button type="button" class="arch-btn" id="easy-cancel-job-btn" style="color:var(--bad);border-color:rgba(255,107,74,.4)">${isZh() ? "取消" : "Cancel"}</button>`;
        const cb = $("easy-cancel-job-btn");
        if (cb) {
          cb.onclick = async () => {
            try {
              await gateApi(`/_gate/jobs/${encodeURIComponent(curJob.id)}/cancel`, { method: "POST" });
              await refreshEasyJobs();
            } catch (e) { alert(e.message); }
          };
        }
      }
      const isIndet = pctVal == null;
      heroEl.innerHTML = `
        <div class="easy-top-progress">
          <div class="overall-fill" style="width:${overallVal}%"></div>
          <div class="stage-fill ${isIndet ? "indeterminate" : ""}" style="width:${pctVal ?? 35}%"></div>
        </div>
        <div class="easy-progress-stage">
          ${curJob.status === "running" && st.livePreviewUrl
            ? `<img class="easy-latent-preview" src="${esc(st.livePreviewUrl)}" alt="实时采样预览">`
            : ""}
          <div class="easy-progress-card">
            <div class="easy-progress-head">
              <span class="easy-progress-title"><span class="hunt-pulse"></span><span>${esc(pInfo.stageLabel)}</span></span>
              <span class="easy-progress-pct">${pctVal != null ? `${pctVal}%` : "…"}</span>
            </div>
            <div class="easy-progress-track">
              <div class="easy-progress-fill ${isIndet ? "indeterminate" : ""}" style="width:${pctVal ?? 38}%"></div>
            </div>
            <div class="easy-progress-sub">
              <span>${esc(pInfo.detailLabel || (curJob.accelerator ? `实例 ${curJob.accelerator}` : ""))}</span>
              <span>${typeof pInfo.overallPct === "number" ? (isZh() ? `总进度 ${pInfo.overallPct}%` : `Total ${pInfo.overallPct}%`) : ""}</span>
            </div>
          </div>
        </div>
      `;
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
        ${!isVid ? `<button type="button" class="arch-btn" id="easy-use-ref-btn">${isZh() ? "用作参考图" : "Use as Ref"}</button>` : ""}
        <button type="button" class="arch-btn" id="easy-open-lb-btn">${isZh() ? "详情" : "Details"}</button>
        <a class="arch-btn primary" href="${esc(assetUrl)}?download=1" download="${esc(out.filename || "output")}">${isZh() ? "下载" : "Download"}</a>
      `;
      const refBtn = $("easy-use-ref-btn");
      if (refBtn) refBtn.onclick = () => useCurrentOutputAsReference(out);
      const lbBtn = $("easy-open-lb-btn");
      if (lbBtn) lbBtn.onclick = () => {
        if (typeof window.openLightbox === "function") window.openLightbox(curJob.id, curJob);
      };
    }

    const liveBanner = activeJobs.length > 0
      ? `<div class="easy-live-overlay"><span class="hunt-pulse"></span><span>${
          st.liveProgress && st.liveProgress.max > 0
            ? (isZh() ? `后台生成中 ${Math.round((st.liveProgress.value / st.liveProgress.max) * 100)}%` : `Running ${Math.round((st.liveProgress.value / st.liveProgress.max) * 100)}%`)
            : (isZh() ? `队列中有 ${activeJobs.length} 个任务` : `${activeJobs.length} active`)
        }</span></div>`
      : "";

    heroEl.innerHTML = (isVid
      ? `<video src="${esc(assetUrl)}" controls playsinline loop></video>`
      : `<img src="${esc(assetUrl)}" alt="${esc(out.filename || "")}">`) + liveBanner;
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

    window.addEventListener("message", (ev) => {
      if (ev.origin !== window.location.origin) return;
      const d = ev.data;
      if (!d || d.source !== "kit-comfy-bridge") return;
      if (d.type === "bridge_ready" || d.type === "workflow_loaded") {
        if (d.detail?.workflowId && !st.activeWorkflowId) {
          st.activeWorkflowId = d.detail.workflowId;
        }
        syncEasyFormFromBridge();
        refreshEasyJobs();
      } else if (d.type === "comfy_preview_blob") {
        const blob = d.detail?.blob;
        if (blob instanceof Blob) {
          if (st.livePreviewUrl) {
            try { URL.revokeObjectURL(st.livePreviewUrl); } catch (_) { /* ignore */ }
          }
          st.livePreviewUrl = URL.createObjectURL(blob);
          if (d.detail?.stage) st.liveStage = d.detail.stage;
          renderStageAndFilmstrip();
        }
      } else if (d.type === "comfy_event") {
        const { event, data } = d.detail || {};
        if (event === "execution_start") {
          if (st.livePreviewUrl) {
            try { URL.revokeObjectURL(st.livePreviewUrl); } catch (_) { /* ignore */ }
          }
          st.livePreviewUrl = "";
          st.liveProgress = { value: 0, max: 0, overallPct: 0 };
          renderStageAndFilmstrip();
        } else if (event === "executing" && data) {
          st.liveStage = data.stage || null;
          renderStageAndFilmstrip();
        } else if (event === "progress" && data) {
          st.liveProgress = Object.assign({}, st.liveProgress || {}, {
            value: data.value || 0,
            max: data.max || 0,
            stage: data.stage || st.liveStage || null,
          });
          renderStageAndFilmstrip();
        } else if (event === "progress_state" && data) {
          if (data.stage) st.liveStage = data.stage;
          st.liveProgress = Object.assign({}, st.liveProgress || {}, {
            overallPct: typeof data.overallPct === "number" ? data.overallPct : st.liveProgress?.overallPct,
            doneNodes: data.doneNodes || 0,
            totalNodes: data.totalNodes || 0,
            value: data.value != null ? data.value : (st.liveProgress?.value || 0),
            max: data.max != null ? data.max : (st.liveProgress?.max || 0),
            stage: data.stage || st.liveStage || null,
          });
          renderStageAndFilmstrip();
        } else if (event === "executed" || event === "execution_error") {
          st.liveProgress = null;
          st.liveStage = null;
          if (st.livePreviewUrl) {
            try { URL.revokeObjectURL(st.livePreviewUrl); } catch (_) { /* ignore */ }
            st.livePreviewUrl = "";
          }
          setTimeout(() => {
            refreshEasyJobs();
            refreshAssetLibrary();
          }, 400);
        }
      }
    });

    document.addEventListener("pointerdown", (ev) => {
      if (st.openAssetSlotIdx < 0) return;
      const wrap = document.querySelector(`[data-ref-slot-wrap="${st.openAssetSlotIdx}"]`);
      if (wrap && !wrap.contains(ev.target)) {
        st.openAssetSlotIdx = -1;
        renderEasyControls();
      }
    });

    document.addEventListener("paste", async (ev) => {
      if (st.mode !== "easy" || currentStatus()?.state !== "ready") return;
      const activeTag = document.activeElement?.tagName;
      if (activeTag === "TEXTAREA" || activeTag === "INPUT") return;
      const mediaWidgets = st.widgets.filter((w) => w.kind === "image" || w.kind === "video");
      if (!mediaWidgets.length) return;
      const items = ev.clipboardData?.items || [];
      for (const it of items) {
        if (it.kind === "file" && /^image\//i.test(it.type)) {
          const f = it.getAsFile();
          if (f) {
            ev.preventDefault();
            const targetIdx = st.openAssetSlotIdx >= 0 ? st.openAssetSlotIdx : 0;
            await handleDirectFileUploadForSlot(mediaWidgets[targetIdx] || mediaWidgets[0], f);
            break;
          }
        }
      }
    });

    window.addEventListener("resize", () => syncHeaderAndViewport());

    // Live 1s clock updater for hunt timer and cooldown countdown without re-rendering checkboxes
    setInterval(() => {
      const s = currentStatus();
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

  window.kitStudio = {
    getEnabledAccelerators,
    onProfileChanged(newPid) {
      renderGpuQueueChecklist();
      if (isActivelyHunting()) {
        pushHotHuntUpdate(newPid);
      }
    },
    onRender(serverNow) {
      renderGpuQueueChecklist();
      renderHuntPanel(serverNow);
      syncHeaderAndViewport();
      const s = currentStatus();
      if (s && s.state === "ready" && st.mode === "easy") {
        if (!st.widgets.length) syncEasyFormFromBridge();
        if (!st.jobs.length && !st._initialJobsFetched) {
          st._initialJobsFetched = true;
          refreshEasyJobs();
          refreshAssetLibrary();
        }
      } else if (!s || s.state !== "ready") {
        st._initialJobsFetched = false;
      }
    },
    useAssetAsReference: useCurrentOutputAsReference,
    onJobEvent() {
      if (currentStatus()?.state === "ready") {
        refreshEasyJobs();
      }
    },
    onNotifyEvent(payload) {
      triggerBrowserNotify(payload);
    },
    setMode,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initStudio);
  } else {
    initStudio();
  }
})();
