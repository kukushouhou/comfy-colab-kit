// MiniMax H3 controls. Values always go through the same live widgets as Pro.
(() => {
  const RATIOS = [
    "1:1 (Square)", "2:3 (Portrait Photo)", "3:2 (Photo)", "3:4 (Portrait Standard)",
    "4:3 (Standard)", "9:16 (Portrait Widescreen)", "16:9 (Widescreen)", "21:9 (Ultrawide)",
  ];
  const EDIT_EXTRA_IDS = [63, 64, 65, 66];
  const VIDEO_OPTIONAL_IMAGE_IDS = [139, 718];
  const FPS = 24;
  const fetchId = "@h3-enhancer";
  const key = (w) => `${w.nodeId}:${w.requestedName || w.widgetName}`;
  const fmt = (s) => Number(s.toFixed(2));
  const pixels = ({ w, h }) => `${w} × ${h}`;
  const originalAllowed = (v) => v && [v.w, v.h].every((n) => n >= 32 && n <= 4096 && n % 16 === 0);

  function ratioText({ w, h }) {
    let a = w, b = h;
    while (b) [a, b] = [b, a % b];
    return `${w / a}:${h / a}`;
  }

  function frameCount(seconds, continuing) {
    if (continuing) return 17 * Math.max(1, Math.round(seconds * FPS / 17));
    // Match the Python duration node's round-to-even for half frames.
    const raw = seconds * FPS, rounded = Math.round(raw);
    const n = Math.max(5, rounded - (rounded - raw === 0.5 ? rounded % 2 : 0));
    return n + ((5 - n % 17 + 17) % 17);
  }

  function size(mp, ratio, continuing) {
    const total = mp * 1024 * 1024;
    const w = Math.sqrt(total * ratio), h = Math.sqrt(total / ratio);
    const scale = continuing ? Math.min(1, 4096 / Math.max(w, h)) : 1;
    const snap = continuing ? Math.floor : Math.round;
    const align = (n) => Math.max(32, snap(n * scale / 32) * 32);
    return { w: align(w), h: align(h) };
  }

  function readVideo(url) {
    return new Promise((resolve) => {
      const v = document.createElement("video");
      v.preload = "metadata";
      v.muted = true;
      const done = (info) => {
        clearTimeout(timer);
        v.onerror = v.onloadedmetadata = null;
        v.removeAttribute("src");
        v.load();
        resolve(info);
      };
      const timer = setTimeout(() => done(null), 20000);
      v.onerror = () => done(null);
      v.onloadedmetadata = () => {
        // Most Chromium builds do not expose audioTracks. Zero decoded bytes at
        // the metadata stage cannot establish that the source is silent.
        const sound = v.audioTracks ? v.audioTracks.length > 0 : v.mozHasAudio ?? null;
        // videoWidth/videoHeight already include the phone's display rotation.
        done(v.videoWidth && v.videoHeight && Number.isFinite(v.duration) && v.duration > 0
          ? { w: v.videoWidth, h: v.videoHeight, duration: v.duration, sound } : null);
      };
      v.src = url;
    });
  }

  function create({ st, $, esc, isZh, currentStatus, activeProfileObj, currentActiveProjectId, getBridge,
    syncEasyFormFromBridge, fallbackInputsFromProfile, renderEasyControls, renderOnDemandFetchUi, setWidgetVal,
    isEnhancerWidget, isMediaWidget, readImageSize, gateApi, uploadFileToComfy, refreshAssetLibrary,
    triggerOnDemandFetch, computeFetchProgress, isTypingInEasyForm }) {
    const t = (zh, en) => isZh() ? zh : en;
    const drafts = new Map();
    const project = currentActiveProjectId();
    const current = () => st.h3 === api && project === currentActiveProjectId();
    const byName = (name) => st.widgets.find((w) => (w.requestedName || w.widgetName) === name);
    const recommended = () => {
      const s = currentStatus();
      const gpu = String(s?.accelerator || s?.gpu || activeProfileObj()?.accelerator || "").toUpperCase();
      return gpu === "L4" ? 0.4 : ["G4", "H100"].includes(gpu) ? 0.9 : 0.8;
    };
    const video = () => wf?.app_inputs?.some(([id, field]) => Number(id) === 9101 && field === "text");
    const multiEdit = () => wf?.id === "h3-edit" && Boolean(
      wf?.app_inputs?.some(([id, field]) => Number(id) === 115 && field === "aspect_ratio")
    );
    const continuing = () => wf?.id === "h3-continue";
    const isOriginal = (value) => /^original(?:_[1-5])?$/.test(value);
    const isPickedOriginal = (value) => /^original_[1-5]$/.test(value);
    const release = (ref) => {
      if (ref?.url?.startsWith("blob:")) URL.revokeObjectURL(ref.url);
      if (ref?.previous) release(ref.previous);
    };
    let wf, draft, canvas, videoEnhance = false;

    // A file may exist on a reused VM with the original upstream nodes. Both
    // its marker and the model paired with the allocated GPU must agree.
    function matches(bridge) {
      const marker = bridge?.getH3Workflow?.();
      if (marker?.id !== wf.id || marker.enhancer?.filename !== wf.h3_enhancer.filename ||
          bridge.getActiveWorkflowId() !== wf.id) {
        return false;
      }
      if (multiEdit() && bridge?.hasH3MultiEditAdapter && !bridge.hasH3MultiEditAdapter()) {
        return false;
      }
      return true;
    }

    function canWrite(bridge, id) {
      const s = currentStatus();
      return current() && wf?.id === id && st.activeWorkflowId === id && api.readyId === id && !api.loading &&
        bridge === getBridge() && bridge?.isReady() && matches(bridge) && s?.state === "ready" &&
        !s.private_task_gate?.locked && !s.models?.on_demand?.includes(id) && !s.models?.fetching?.includes(id);
    }

    function load(bridge, id) {
      api.loading = id;
      api.loadingBridge = bridge;
      const selected = () => current() && st.activeWorkflowId === id && bridge === getBridge();
      bridge.loadWorkflow(id, {
        requireH3: wf.h3_enhancer.filename,
        requireH3MultiEdit: multiEdit(),
        isCurrentWorkflow: selected,
      }).then((loaded) => {
        if (!selected()) return;
        api.loadError = !loaded || !bridge.isReady() || !matches(bridge);
        // A same-name graph from the previous project is not proof of a successful load.
        if (!api.loadError) api.reload = false;
      }).catch((err) => {
        if (selected()) api.loadError = err?.code === "not_installed" ? "not_installed" : true;
      }).finally(() => {
        if (api.loadingBridge !== bridge) return;
        api.loading = "";
        api.loadingBridge = null;
        if (selected()) api.isolating = false;
        if (current()) syncEasyFormFromBridge();
      });
    }

    function sync(next, bridge, waiting) {
      wf = next;
      if (!drafts.has(wf.id)) {
        drafts.set(wf.id, { values: new Map(), refs: new Map(), pending: new Map(), expanded: new Set() });
      }
      draft = drafts.get(wf.id);
      const connected = (bridge?.canLoadWorkflow?.() ?? bridge?.isReady()) && !waiting && !api.loading;
      const live = connected && !api.reload && !api.loadError && bridge.isReady() && matches(bridge);
      const readBack = live && (api.readyId === wf.id || api.fromPro) && canvas === bridge;
      api.waiting = waiting;
      if (waiting) api.isolating = false;
      api.readyId = live ? wf.id : "";
      // Tradeoff note: selectEasyWorkflow clears api.loadError before re-entering sync(), and project
      // switches recreate the H3 session, so api.isolating is never left active under api.loadError.
      if (connected && !live && !api.loadError) {
        if (bridge.getH3Workflow) load(bridge, wf.id);
        else {
          api.loadError = true;
          api.isolating = false;
        }
      }
      const inputs = live ? bridge.readPromotedInputs(wf.app_inputs, { explicitOnly: true }) : fallbackInputsFromProfile(wf);
      if (live) {
        canvas = bridge;
        api.isolating = api.fromPro = api.loadError = false;
      }
      draft.imageKeys = inputs.filter((w) => w.kind === "image").map(key);
      for (const w of inputs) {
        const k = key(w);
        if (!readBack) {
          if (draft.values.has(k)) w.value = draft.values.get(k);
          if (isEnhancerWidget(w)) w.value = video() ? videoEnhance : st.enhancerPref ?? w.value;
          if (live && (draft.values.has(k) || isEnhancerWidget(w))) {
            st.preBridgeEdits[`${wf.id}:${k}`] = w.value;
          }
        } else if (video() && isEnhancerWidget(w)) {
          videoEnhance = Boolean(w.value);
        }
        if (live) draft.values.set(k, w.value);
        if (isMediaWidget(w)) syncMedia(w, draft);
      }
      if (live) {
        const seed = inputs.find((w) => w.kind === "seed");
        const control = seed && bridge.readPromotedInputs([[seed.nodeId, "control_after_generate"]], { explicitOnly: true })[0];
        if (control) {
          api.seedMode = readBack ? control.value : draft.seedMode || control.value;
          if (api.seedMode !== control.value) bridge.writeWidgetValue(seed.nodeId, control.widgetName, api.seedMode);
          st.seedLocked[`${seed.nodeId}:${seed.widgetName}`] = api.seedMode !== "randomize";
          draft.seedMode = api.seedMode;
        } else api.seedMode = "";
      }
      return { live, inputs };
    }

    function leave(nextId) {
      if (!wf || wf.id === nextId) return;
      // Restore creative inputs on return, but a multi-image ratio choice is for this run only.
      if (isPickedOriginal(draft.values.get("115:aspect_ratio"))) draft.values.set("115:aspect_ratio", "original");
      api.readyId = "";
      api.waiting = false;
      const summary = $("h3-length");
      if (summary) summary.hidden = true;
    }

    function submitted(value) {
      const ratio = byName("aspect_ratio");
      if ((wf.id === "h3-r2v" || multiEdit()) && isPickedOriginal(value) && value === ratio?.value) {
        setWidgetVal(ratio, "original");
        refreshAfterMedia(draft);
      }
    }

    function remember(w, value) {
      draft.values.set(key(w), value);
      if (video() && isEnhancerWidget(w)) videoEnhance = Boolean(value);
      if (w.kind === "image" && (video() || multiEdit())) {
        const ratio = byName("aspect_ratio");
        if (ratio && isPickedOriginal(ratio.value)) setWidgetVal(ratio, "original");
      }
      if (isMediaWidget(w) && !value) {
        const k = key(w);
        draft.pending.delete(k);
        release(draft.refs.get(k));
        draft.refs.delete(k);
      }
    }

    function isSlotVisible(w) {
      if (!multiEdit() || !w || w.kind !== "image") return true;
      const nid = Number(w.nodeId);
      if (!EDIT_EXTRA_IDS.includes(nid)) return true;
      return Boolean(String(w.value || "").trim()) || Boolean(draft?.expanded?.has(nid));
    }

    function canCollapseSlot(w) {
      // Tradeoff note: empty manually-expanded optional slots intentionally keep a collapse (✕) button
      // so users who clicked "+ Add reference image" by mistake are never trapped into uploading a dummy file first.
      return Boolean(multiEdit() && w?.kind === "image" && EDIT_EXTRA_IDS.includes(Number(w.nodeId)) && isSlotVisible(w));
    }

    function hiddenExtraImageSlots() {
      if (!multiEdit()) return [];
      return st.widgets.filter((w) => w.kind === "image" && EDIT_EXTRA_IDS.includes(Number(w.nodeId)) && !isSlotVisible(w));
    }

    function canAddSlot() {
      return hiddenExtraImageSlots().length > 0;
    }

    function addSlotLabel() {
      // Tradeoff note: denominator 5 matches the fixed KitH3Resolution.MAX_IMAGES = 5 adapter contract.
      const shown = st.widgets.filter((w) => w.kind === "image" && isSlotVisible(w)).length;
      return t(`+ 添加参考图（已展开 ${shown}/5）`, `+ Add reference image (${shown}/5 shown)`);
    }

    function addSlot() {
      const next = hiddenExtraImageSlots()[0];
      if (!next || !draft) return false;
      draft.expanded.add(Number(next.nodeId));
      renderEasyControls();
      return true;
    }

    function compactExtraSlots(d, removeIdx = -1, clearThumb = null) {
      if (!multiEdit() || d !== draft) return false;
      const extras = st.widgets.filter((item) => item.kind === "image" && EDIT_EXTRA_IDS.includes(Number(item.nodeId)));
      if (!extras.length) return false;
      const kept = extras
        .filter((item, idx) => idx !== removeIdx && (removeIdx >= 0 ? isSlotVisible(item) : Boolean(String(item.value || "").trim()) || d.expanded.has(Number(item.nodeId))))
        .map((item) => ({
          value: String(item.value || ""),
          ref: d.refs.get(key(item)),
          thumb: st.uploadedThumbs?.[`${item.nodeId}:${item.widgetName}`] || "",
        }));
      const movedRefs = new Set(kept.map((item) => item.ref).filter(Boolean));
      const keptThumbs = new Set(kept.map((item) => item.thumb).filter(Boolean));
      for (const item of extras) {
        const oldRef = d.refs.get(key(item));
        if (oldRef && !movedRefs.has(oldRef)) release(oldRef);
        const oldThumbKey = `${item.nodeId}:${item.widgetName}`;
        const oldThumb = st.uploadedThumbs?.[oldThumbKey] || "";
        if (oldThumb && !keptThumbs.has(oldThumb)) {
          clearThumb?.(oldThumbKey);
        } else if (st.uploadedThumbs) {
          delete st.uploadedThumbs[oldThumbKey];
        }
      }
      extras.forEach((target, idx) => {
        const tKey = key(target);
        const thumbKey = `${target.nodeId}:${target.widgetName}`;
        if (idx < kept.length) {
          const entry = kept[idx];
          d.expanded.add(Number(target.nodeId));
          if (entry.ref) d.refs.set(tKey, entry.ref);
          else d.refs.delete(tKey);
          if (entry.thumb && st.uploadedThumbs) st.uploadedThumbs[thumbKey] = entry.thumb;
          setWidgetVal(target, entry.value, false);
          // Re-bind ref after setWidgetVal("", false) cleared empty slots
          if (entry.value && entry.ref) d.refs.set(tKey, entry.ref);
        } else {
          d.expanded.delete(Number(target.nodeId));
          d.refs.delete(tKey);
          setWidgetVal(target, "", false);
        }
      });
      const ratio = byName("aspect_ratio");
      if (ratio && isPickedOriginal(ratio.value)) setWidgetVal(ratio, "original", false);
      return true;
    }

    function removeSlot(w, clearThumb) {
      const nid = Number(w?.nodeId);
      if (!multiEdit() || w?.kind !== "image" || !EDIT_EXTRA_IDS.includes(nid) || !draft) return false;
      const extras = st.widgets.filter((item) => item.kind === "image" && EDIT_EXTRA_IDS.includes(Number(item.nodeId)));
      const removeIdx = extras.indexOf(w);
      if (removeIdx < 0) return false;
      const otherExtraPending = extras.some((item) => item !== w && draft.pending.has(key(item)));
      if (otherExtraPending) {
        // Tradeoff note: defer left-compaction until the other extra slot's upload finishes because
        // selectMedia() binds its completion target by nodeId key; compactExtraSlots() closes any gap in finally.
        clearThumb?.(`${w.nodeId}:${w.widgetName}`);
        draft.expanded.delete(nid);
        draft.needsCompact = true;
        draft.clearThumb = clearThumb;
        setWidgetVal(w, "", true);
        return true;
      }
      compactExtraSlots(draft, removeIdx, clearThumb);
      renderEasyControls();
      return true;
    }

    function refreshAfterMedia(d) {
      if (!current() || draft !== d || st.mode !== "easy") return;
      syncOriginalSize();
      if (!isTypingInEasyForm()) return renderEasyControls();
      // Rebuilding the form during IME composition loses the current selection.
      // Refresh the run state now and wait for text entry to finish before repainting.
      update();
      const field = document.activeElement;
      if (d.editing === field) return;
      d.editing = field;
      field.addEventListener("blur", () => {
        d.editing = null;
        setTimeout(() => refreshAfterMedia(d), 0);
      }, { once: true });
    }

    function inputUrl(name) {
      // The loader keeps the relative path. ComfyUI's view route takes a
      // basename and a separate subfolder, including for the WebP fallback.
      const parts = String(name).split(/[\\/]/);
      const filename = parts.pop();
      const folder = parts.join("/");
      return `/view?type=input&filename=${encodeURIComponent(filename)}` +
        (folder ? `&subfolder=${encodeURIComponent(folder)}` : "");
    }

    async function inspectMedia(w, url, stage) {
      const video = w.kind === "video";
      const info = await (video ? readVideo(url) : readImageSize(url));
      // Staging normally returns immediately. Only the fallback probes need to
      // wait for the VM's actual input filename and completed copy.
      const name = await stage(!info);
      if (!name || info) return { name, url, info };
      if (!video) {
        const thumb = inputUrl(name) + "&preview=webp";
        return { name, url, thumb, info: await readImageSize(thumb) };
      }
      // The VM returns display dimensions with phone rotation already applied.
      const result = await gateApi("/kit/h3/video-probe", {
        method: "POST", body: JSON.stringify({ file: name }),
      }).catch(() => null);
      const v = result?.ok && result.video;
      const duration = Number(v?.duration) || Number(v?.frame_count) / Number(v?.fps);
      const wPx = Number(v?.width), hPx = Number(v?.height);
      const vmInfo = wPx > 0 && hPx > 0 && Number.isFinite(duration) && duration > 0
        ? { w: wPx, h: hPx, duration, sound: v.has_audio ?? null } : null;
      return { name, url, info: vmInfo, noPreview: true };
    }

    function requiresMetadata(w, d) {
      // Fixed ratios, non-selected reference slots and motion controls can use
      // VM-decodable inputs even when browser and optional preview routes cannot decode them.
      if (w.kind === "video") return d === drafts.get("h3-continue");
      const ratioVal = String(d.values.get("115:aspect_ratio") ?? (d === draft ? byName("aspect_ratio")?.value : "") ?? "");
      if (!isOriginal(ratioVal)) return false;
      const k = key(w);
      const keys = d.imageKeys || [k];
      const order = keys.indexOf(k) + 1;
      if (isPickedOriginal(ratioVal)) return order > 0 && ratioVal === `original_${order}`;
      const otherHasInfo = keys.some((ik) => ik !== k && Boolean(d.values.get(ik)) && Boolean(d.refs.get(ik)?.info));
      return !otherHasInfo;
    }

    function syncMedia(w, d) {
      const k = key(w);
      const old = d.refs.get(k);
      if (!w.value) {
        release(old);
        d.refs.delete(k);
        return;
      }
      if (old?.name === w.value && (old.info || old.loading)) return;
      const name = w.value;
      const fresh = { name, url: inputUrl(name), loading: true, previous: old?.loading ? old.previous : old };
      d.refs.set(k, fresh);
      const findLiveKey = () => {
        if (d.refs.get(k) === fresh) return k;
        for (const [rk, rv] of d.refs.entries()) {
          if (rv === fresh) return rk;
        }
        return "";
      };
      inspectMedia(w, fresh.url, () => current() && Boolean(findLiveKey()) && name).then((ref) => {
        const liveKey = findLiveKey();
        if (!liveKey) return;
        if (!ref.name) {
          fresh.loading = false;
          return;
        }
        const liveSlot = current() && draft === d ? st.widgets.find((item) => key(item) === liveKey) : null;
        if (!ref.info && fresh.previous?.info && requiresMetadata(liveSlot || w, d)) {
          d.refs.set(liveKey, fresh.previous);
          d.values.set(liveKey, fresh.previous.name);
          if (current() && draft === d) {
            if (liveSlot) setWidgetVal(liveSlot, fresh.previous.name);
            window.showToast?.(t("无法读取新素材，已保留之前的选择。", "Could not read this file. Your previous selection was kept."));
          }
        } else {
          release(fresh.previous);
          d.refs.set(liveKey, ref);
        }
        refreshAfterMedia(d);
      });
    }

    function syncOriginalSize() {
      if (!continuing()) return;
      const keep = byName("original_size"), file = byName("file");
      if (!keep?.value || !file) return;
      const ref = draft.refs.get(key(file));
      // Preserve a valid original-size choice while the replacement is still being read.
      if (ref?.loading || originalAllowed(ref?.info)) return;
      setWidgetVal(keep, false);
      const mp = byName("megapixels");
      if (mp) setWidgetVal(mp, recommended());
    }

    async function selectMedia(w, { file, asset }) {
      const d = draft, k = key(w), ticket = {};
      d.pending.set(k, ticket);
      const latest = () => current() && d.pending.get(k) === ticket;
      renderOnDemandFetchUi();
      let local;
      try {
        if (file?.type && /^(image|video)\//.test(file.type) && !file.type.startsWith(w.kind + "/")) {
          throw new Error(w.kind === "video" ? t("请选择一段视频。", "Choose a video.") : t("请选择一张图片。", "Choose an image."));
        }
        const id = asset?.id || asset?.assetId;
        const fromVM = asset?.src === "comfy";
        const url = file ? (local = URL.createObjectURL(file))
          : fromVM ? asset.thumbUrl : asset.url || asset.assetUrl || `/_gate/archive/assets/${encodeURIComponent(id)}`;
        const ref = await inspectMedia(w, url, async (wait) => {
          if (!latest()) return "";
          if (file) return uploadFileToComfy(file, false);
          if (fromVM) return asset.filename;
          const path = `/_gate/archive/assets/${encodeURIComponent(id)}/stage_input`;
          return (await gateApi(path + (wait ? "?wait_ready=1" : ""), { method: "POST" })).name;
        });
        if (!latest()) return false;
        const { name, info } = ref;
        if (!name) throw new Error(t("未能添加素材，请重试。", "Could not add the file. Try again."));
        if (!info && requiresMetadata(w, d)) {
          throw new Error(w.kind === "image" ? t("图片无法打开，请换一张再试。", "Choose a readable image.")
            : t("无法读取视频，请更换视频。", "Choose a readable video."));
        }
        release(d.refs.get(k));
        ref.thumb ||= asset?.thumb_url || asset?.thumbUrl;
        d.refs.set(k, ref);
        local = "";
        d.values.set(k, name);
        if (w.kind === "image") {
          for (const [slot, v] of d.values) {
            if (slot.endsWith(":aspect_ratio") && isPickedOriginal(v)) d.values.set(slot, "original");
          }
        }
        if (draft === d) {
          const slot = st.widgets.find((item) => key(item) === k);
          if (!slot) return false;
          st.openAssetSlotIdx = st.mobilePickerSlotIdx = -1;
          st.easyFormWarn = st.missingReqSlotKey = "";
          setWidgetVal(slot, name);
          refreshAfterMedia(d);
        }
        if (file) refreshAssetLibrary();
        return draft === d;
      } catch (err) {
        if (latest() && draft === d) window.showToast?.(err.message);
        return false;
      } finally {
        if (local) URL.revokeObjectURL(local);
        if (d.pending.get(k) === ticket) {
          d.pending.delete(k);
          if (d.needsCompact && !EDIT_EXTRA_IDS.some((id) => d.pending.has(`${id}:image`))) {
            d.needsCompact = false;
            if (current() && draft === d && compactExtraSlots(d, -1, d.clearThumb)) {
              refreshAfterMedia(d);
            }
          }
          if (current() && draft === d) renderOnDemandFetchUi();
        }
      }
    }

    function aspect(w, refs, v) {
      if (!w) return { ratio: v && v.w / v.h };
      if (!isOriginal(w.value)) {
        const [width, height] = String(w.value).split(" ")[0].split(":").map(Number);
        return { ratio: width / height };
      }
      if (!refs.length) return { reason: t("请先添加参考图", "Choose an image first") };
      if (refs.some((ref) => ref?.loading)) return { reason: t("正在读取图片尺寸", "Reading image size…") };
      if (refs.length === 1 && !refs[0]?.info) return { reason: t("无法读取，请更换图片", "Choose another image") };
      if (refs.every((ref) => !ref?.info)) return { reason: t("无法读取，请更换图片", "Choose another image") };
      const first = refs[0]?.info;
      const choose = refs.length > 1 && (
        refs.some((ref) => !ref?.info) ||
        refs.some((ref) => first.w * ref.info.h !== first.h * ref.info.w)
      );
      const pickedOrder = choose ? Number(w.value.split("_")[1]) : refs[0].order;
      const selected = choose ? refs.find((ref) => ref.order === pickedOrder) : refs[0];
      if (!selected) return { choose, reason: t("待选择", "Select a reference") };
      if (!selected.info) return { choose, reason: t("无法读取，请更换图片", "Choose another image") };
      const label = refs.length > 1 && !choose ? t("相同比例", "Same ratio") : t(`图 ${selected.order}`, `Image ${selected.order}`);
      return { choose, ratio: selected.info.w / selected.info.h, label };
    }

    function getParams() {
      const videos = video();
      const editMulti = multiEdit();
      const cont = continuing();
      const mp = (videos || editMulti) && byName("megapixels");
      const ratio = (videos || editMulti) && byName("aspect_ratio");
      const keep = cont && byName("original_size");
      const mpMin = cont ? 0.01 : 0.1;
      const mpVal = mp ? Number(mp.value) : NaN;
      const mpError = mp && !keep?.value && (!Number.isFinite(mpVal) || mpVal < mpMin || mpVal > 16)
        ? t(`请填写 ${mpMin} 至 16 之间的画面清晰度。`, `Enter megapixels between ${mpMin} and 16.`)
        : "";
      const context = cont && byName("context_length");
      const seconds = videos && st.widgets.find((w) =>
        ["132:value", "140:value_1", "105:value_1", "1:seconds"].includes(key(w)));
      // Tradeoff note: order i + 1 matches the fixed [45, 63, 64, 65, 66] / [137, 139] -> image_1..image_5 adapter wiring.
      const refs = st.widgets.filter((w) => w.kind === "image").map((w, i) =>
        w.value && { ...draft.refs.get(key(w)), order: i + 1 }).filter(Boolean);
      const file = byName("file");
      const source = file && draft.refs.get(key(file));
      const v = source?.info;
      const geometry = aspect(ratio, refs, v);
      // The container can end a few ms after the last frame (audio padding).
      const sourceFrames = v && Math.round(v.duration * FPS);
      const longEnough = !cont || !v || !context || sourceFrames >= context.value;
      const duration = Number(seconds?.value);
      const frames = frameCount(duration, cont);
      const valid = Number.isFinite(duration) && duration > 0 && (!cont || Number.isInteger(duration));
      let durationError = "";
      if (seconds && !valid) durationError = cont ? t("请填写大于零的整数秒数。", "Enter a positive whole number of seconds.")
        : t("请填写大于零的时长。", "Enter a duration greater than zero.");
      else if (seconds && frames + Number(context?.value || 0) > 3600) {
        durationError = t("时长过长，请缩短后再运行。", "Shorten the duration before running.");
      }
      const media = st.widgets.filter(isMediaWidget);
      const busy = draft.pending.size > 0 || source?.loading;
      const optionalIds = editMulti ? [...VIDEO_OPTIONAL_IMAGE_IDS, ...EDIT_EXTRA_IDS] : VIDEO_OPTIONAL_IMAGE_IDS;
      const missing = media.some((w) => !w.value && !optionalIds.includes(Number(w.nodeId)));
      const enhancer = st.widgets.find(isEnhancerWidget);
      const models = currentStatus()?.models;
      const pendingOrFetching = Boolean(
        models?.on_demand?.includes(wf.id) || models?.fetching?.includes(wf.id)
      );
      const needsDownload = videos && enhancer?.value && (!Array.isArray(models?.on_demand) ||
        models.on_demand.includes(fetchId) || models.fetching?.includes(fetchId) || api.fetchRequest === fetchId);
      const unavailable = !canWrite(getBridge(), wf.id);
      const reason = (!pendingOrFetching && !api.waiting && api.loadError === "not_installed")
        ? t("当前显卡上没有匹配的工作流，请重新启动显卡会话。", "The installed workflow does not match. Restart the GPU session.")
        : (!pendingOrFetching && !api.waiting && (st.frameError || api.loadError))
          ? t("工作流未能打开，请切换工作流或在高级视图检查。", "The workflow could not open. Switch workflows or inspect in Pro view.")
        : unavailable ? t("正在准备工作流…", "Preparing workflow…")
        : busy ? t("正在读取素材…", "Reading media…")
        : missing ? (cont ? t("请先选择要续接的视频", "Choose a video to continue") : t("请先选择必填素材", "Choose the required media"))
        : geometry.reason || mpError || (cont && !v ? t("无法读取视频，请更换视频。", "Choose another video.")
        : !longEnough ? t("当前片尾参考长度超过原片时长", "The selected reference exceeds the video length.")
        : keep?.value && !originalAllowed(v) ? t("原视频尺寸不受支持，请选择其他分辨率。", "Choose another resolution.")
        : needsDownload ? t("请先下载润色模型，或关闭润色。", "Download the prompt model or turn off Auto-Polish.")
        : durationError);
      return { mp, mpError, ratio, keep, context, seconds, duration, frames, durationError, refs, file, source, v,
        geometry, longEnough, missing, busy, enhancer, needsDownload, reason, cont, unavailable };
    }

    function aspectHtml({ ratio, geometry, refs, mp, mpError }) {
      if (!ratio) return "";
      const fixed = (ratio.options?.values || RATIOS).filter((val) => /^\d+:\d+/.test(val));
      const withImage = wf.id !== "h3-t2v";
      const values = withImage ? ["original", ...fixed] : fixed;
      const cards = values.map((val) => {
        const orig = val === "original";
        const active = orig ? isOriginal(ratio.value) : ratio.value === val;
        const label = orig ? t("原图比例", "Image ratio") : val.split(" ")[0];
        const [w, h] = orig ? [1, 1] : label.split(":").map(Number);
        const unit = (w === h ? 14 : 18) / Math.max(w, h);
        return `<button type="button" class="easy-ratio-btn ${active ? "active" : ""}" data-h3-ratio="${esc(val)}" aria-pressed="${active}">
          <span class="easy-ratio-shape" style="width:${w * unit}px;height:${h * unit}px;${orig ? "border-style:dashed" : ""}"></span>
          <span class="easy-ratio-name">${esc(label)}</span></button>`;
      }).join("");
      const sourceCards = !geometry.choose ? "" : `<div class="h3-source">
        <span class="easy-lbl">${t("选择要跟随的参考图", "Choose an image to match")}</span>
        <div class="easy-clarity-grid">${refs.map(({ order, info, thumb, url }) => {
          const active = ratio.value === `original_${order}`;
          const ratioLbl = info ? `${t("比例", "Ratio")} ${ratioText(info)}` : t("尺寸未知", "Size unknown");
          const mediaHtml = (thumb || url) && info
            ? `<img src="${esc(thumb || url)}" alt="">`
            : `<span class="easy-ref-thumb" aria-hidden="true">✓</span>`;
          const disabled = !info;
          return `<button type="button" class="easy-clarity-card ${active ? "active" : ""}" data-h3-ratio="original_${order}" aria-pressed="${active}" ${disabled ? "disabled" : ""}>
            ${mediaHtml}<span>${t("参考图", "Image")} ${order}<br>${esc(ratioLbl)}</span></button>`;
        }).join("")}</div></div>`;
      const dims = geometry.ratio && mp && !mpError ? pixels(size(Number(mp.value), geometry.ratio, false)) : "";
      const value = geometry.reason || mpError || (dims && (geometry.label ? `${dims} (${geometry.label})` : dims));
      return `<div class="easy-field"><div class="easy-field-head"><span class="easy-lbl">${t("画面比例", "Aspect ratio")}</span>
        <span class="h3-note">${esc(value)}</span></div>
        <div class="easy-ratio-grid ${withImage ? "h3-nine" : ""}">${cards}</div>${sourceCards}</div>`;
    }

    function resolutionHtml({ mp, mpError, keep, geometry, v, cont, source }) {
      if (!mp) return "";
      const rec = recommended();
      const choice = keep?.value ? (originalAllowed(v) ? "original" : null) : Number(mp.value);
      const tiers = [
        [0.4, t("省显存", "Low VRAM"), t("画面较小，显存占用较少，适合先看动作。", "Smaller frames use less memory. Preview motion first.")],
        [0.6, t("标准", "Standard"), t("比省显存档多保留一些细节。", "Retains more detail than Low VRAM.")],
        [0.8, t("均衡", "Balanced"), t("兼顾画面细节和显存占用。", "Balances detail and memory use.")],
        [0.9, t("细节优先", "More detail"), t("比均衡档保留更多细节，也更占显存。", "Keeps more detail and uses more memory.")],
        [1, t("精细", "Fine"), t("画面尺寸最大，显存占用也最高。", "Largest frame and highest memory use.")],
        ["original", t("原视频尺寸", "Original size"), t("保留原片宽高，大尺寸视频更占显存。", "Keeps the original size. Large frames use more memory.")],
      ].filter(([val]) => cont ? [0.4, 0.8, 0.9, "original"].includes(val) && (val !== "original" || keep)
        : val !== "original" && (val !== 0.9 || choice === 0.9 || rec === 0.9));
      const needVideo = cont || wf.id === "h3-extender-latent";
      const dims = (val) => val === "original" ? v : size(val, geometry.ratio, cont);
      const cards = tiers.map(([val, title]) => {
        const disabled = val === "original" && !originalAllowed(v);
        const detail = !geometry.ratio ? (source?.loading ? t("读取中…", "Reading…")
          : needVideo ? t("待选视频", "Choose video") : t("待选比例", "Choose ratio"))
          : disabled ? t("暂不支持", "Unavailable") : pixels(dims(val));
        return `<button type="button" class="easy-clarity-card ${choice === val ? "active" : ""}" data-h3-size="${val}" aria-pressed="${choice === val}" ${disabled ? "disabled" : ""}>
          <span class="easy-card-title">${title}${rec === val ? ` <small>${t("推荐", "Best")}</small>` : ""}</span>
          <span>${detail}</span></button>`;
      }).join("");
      let note = tiers.find(([val]) => val === choice)?.[2] || "";
      if (mpError) {
        note = mpError;
      } else if (!geometry.ratio) {
        note = needVideo ? t("选好视频后，这里会显示每个选项的成片尺寸。", "Choose a video to see the output sizes.")
          : geometry.choose ? t("两张图比例不同。请先指定跟随哪张图，再查看成片尺寸。", "The images have different ratios. Pick one to see output sizes.") : "";
      } else if (!note) {
        note = t(`自定义尺寸 ${pixels(dims(choice))}。`, `Custom size ${pixels(dims(choice))}. `);
      }
      if (cont && v && !mpError) {
        const result = dims(choice);
        const label = pixels(result);
        note += result.w === v.w && result.h === v.h ? t(`整段保持 ${label}。`, ` The whole video stays at ${label}.`)
          : t(`原片和新增画面都会按 ${label} 输出。`, ` Both the original and new footage will use ${label}.`);
        if (!originalAllowed(v)) note += t(" 原视频尺寸暂不支持，宽高都需要在 32 至 4096 像素之间，且是 16 的倍数。", " Original size requires both sides to be multiples of 16 from 32 to 4096 pixels.");
      }
      return `<div class="easy-field"><div class="easy-field-head"><span class="easy-lbl">${t("成片分辨率", "Output resolution")}</span>
        <span class="h3-note">${t("宽 × 高（像素）", "Width × height (px)")}</span></div>
        <div class="easy-clarity-grid h3-sizes">${cards}</div>${note ? `<div class="h3-note">${note}</div>` : ""}</div>`;
    }

    function durationHtml({ cont, seconds, duration, frames, durationError }) {
      if (!seconds) return "";
      const label = cont ? t("新增时长", "Added duration") : t("视频时长", "Video duration");
      const active = Number.isFinite(duration) && duration > 0;
      const pills = [3, 5, 8, 10, 15].map((n) =>
        `<button type="button" class="easy-choice-pill ${duration === n ? "active" : ""}" data-h3-seconds="${n}" aria-pressed="${duration === n}">${t(`${n} 秒`, `${n}s`)}${n === 5 ? `<span>${t("推荐", "Best")}</span>` : ""}</button>`).join("");
      const estimate = !durationError ? t(`预计${cont ? "新增" : ""} ${fmt(frames / FPS)} 秒 · ${frames} 帧 · 每秒 24 帧`,
        `~${fmt(frames / FPS)}s${cont ? " added" : ""} · ${frames} frames · 24 fps`) : durationError;
      return `<div class="easy-field" id="h3-duration">
        <div class="easy-field-head"><span class="easy-lbl">${label}</span><strong>${active ? t(`${duration} 秒`, `${duration}s`) : t("未设置", "Not set")}</strong></div>
        <div class="h3-durations">${pills}</div><div class="h3-note">${estimate}</div>
        ${!durationError && duration > 15 ? `<div class="h3-note">${t("单段超过 15 秒，画面可能不稳定，也更占显存。", "Beyond 15 seconds, motion may be less stable and memory use increases.")}</div>` : ""}</div>`;
    }

    function advancedHtml({ cont, seconds, context }) {
      const duration = seconds ? `<label class="easy-field"><span class="easy-lbl">${cont ? t("自定义新增秒数", "Custom added seconds") : t("自定义视频时长（秒）", "Custom duration (s)")}</span>
        <input type="number" class="easy-input" id="h3-seconds" value="${esc(seconds.value)}" min="${cont ? 1 : 0}" step="${cont ? 1 : "any"}"></label>` : "";
      const contextLength = context ? `<label class="easy-field"><span class="easy-lbl">${t("片尾参考长度", "End reference")}</span>
        <select class="easy-select" id="h3-context">${[5, 22, 39, 56].map((n) =>
          `<option value="${n}" ${n === Number(context.value) ? "selected" : ""}>${t(`${n} 帧 · ${fmt(n / FPS)} 秒`, `${n} frames · ${fmt(n / FPS)}s`)}${n === 22 ? t("（默认）", " (default)") : ""}</option>`).join("")}</select></label>` : "";
      return duration + contextLength;
    }

    function enhancementHtml({ enhancer, needsDownload, refs, unavailable }) {
      if (!enhancer) return "";
      if (!enhancer.value) return t("直接使用你填写的提示词。", "Uses your prompt as written.");
      const model = wf.h3_enhancer;
      const title = `<div class="h3-model">${esc(model.label)} <span>W4A8</span>${model.heretic ? `<small>${t("低审查", "Less filtered")}</small>` : ""}</div>`;
      if (unavailable) return title;
      if (!needsDownload) {
        const desc = video() ? (refs.length === 2
          ? t("运行时结合两张参考图补充动作、镜头和声音。原文会保留。", "Uses both images to refine motion, camera and sound. Keeps your original prompt.")
          : t("运行时补充动作、镜头和声音。原文会保留。", "Refines motion, camera and sound. Keeps your original prompt."))
          : (refs.length > 1
            ? t("运行时结合已选参考图补充构图和画面细节。原文会保留。", "Uses the selected images to refine composition and details. Keeps your original prompt.")
            : t("运行时补充构图和画面细节。原文会保留。", "Refines the composition and details. Keeps your original prompt."));
        return title + desc;
      }
      const s = currentStatus();
      if (!Array.isArray(s.models?.on_demand)) return t("润色模型状态未知，可关闭润色使用原文。", "Model status unknown. Turn off Auto-Polish to use your prompt.");
      if (s.models.fetching?.includes(fetchId) || api.fetchRequest === fetchId) {
        const pct = api.fetchRequest === fetchId ? 0 : computeFetchProgress(s, model).pct;
        return `${title}<div class="h3-download"><div class="easy-field-head"><b>${t("正在下载润色模型", "Downloading prompt model")}</b>${pct}%</div>
          <div class="kit-fetch-prog-track"><div class="kit-fetch-prog-fill" style="width:${pct}%"></div></div></div>`;
      }
      const failed = api.fetchFailed === fetchId || s.models.fetch_error && st._lastFailedFetchWf === fetchId;
      const label = failed ? t("模型下载失败", "Download failed") : t("润色前需要下载模型", "Download the prompt model first");
      const hint = failed ? t("尚未运行。可重试或关闭润色。", "Nothing has run. Retry or turn off Auto-Polish.")
        : t(`${model.size_gb} GiB · 可关闭润色直接使用原文`, `${model.size_gb} GiB · Turn off Auto-Polish to use your prompt.`);
      return `${title}<div class="h3-download easy-field-head"><div><b>${label}</b><br>${esc(hint)}</div>
        <button type="button" class="kit-fetch-btn" id="h3-download">${failed ? t("重试", "Retry") : t("立即下载", "Download")}</button></div>`;
    }

    function update() {
      if (!wf || wf.id !== st.activeWorkflowId) return;
      const p = getParams();
      const s = currentStatus();
      const restricted = s?.shutdown?.restricted;
      const pendingOrFetching = Boolean(
        s?.models?.on_demand?.includes(wf.id) || s?.models?.fetching?.includes(wf.id)
      );
      const download = $("h3-enhancement");
      if (download) {
        const html = enhancementHtml(p);
        if (download.dataset.content !== html) {
          download.innerHTML = html;
          download.dataset.content = html;
          const button = $("h3-download");
          if (button) button.onclick = () => triggerOnDemandFetch(fetchId);
        }
      }
      const fetchButton = $("h3-download");
      if (fetchButton) fetchButton.disabled = Boolean(restricted);
      const wfErr = Boolean(!pendingOrFetching && !api.waiting && (st.frameError || api.loadError));
      const summary = $("h3-length");
      if (summary) {
        const ready = !wfErr && p.cont && p.v && p.longEnough && !p.busy && !p.durationError;
        const showReason = wfErr || (!wfErr && p.unavailable && !api.waiting && !pendingOrFetching) || p.busy || (p.cont && !ready && !wfErr);
        summary.hidden = !ready && !showReason;
        summary.classList?.toggle?.("h3-error", wfErr);
        if (showReason) summary.textContent = p.reason;
        else if (ready) {
          const original = fmt(p.v.duration), added = fmt(p.frames / FPS), total = fmt(p.v.duration + p.frames / FPS);
          summary.innerHTML = t(`原片 ${original} 秒 ＋ 新增约 ${added} 秒<br><strong>成片约 ${total} 秒</strong>`,
            `Original ${original}s + ~${added}s<br><strong>Total ~${total}s</strong>`);
        }
      }
      if (st.submitting || st.mode !== "easy") return;
      for (const id of ["easy-run-btn", "easy-mobile-run"]) {
        const btn = $(id);
        if (!btn) continue;
        if (api.waiting || pendingOrFetching) continue;
        btn.disabled = Boolean(restricted || wfErr || p.reason);
        btn.title = p.reason || "";
        btn.textContent = wfErr ? t("工作流出错", "Workflow error") : t("运行", "Run");
      }
    }

    function mediaLabel(w) {
      if (Number(w.nodeId) === 137 || (Number(w.nodeId) === 45 && multiEdit())) {
        return t("参考图 1（必填）", "Image 1 (required)");
      }
      if (Number(w.nodeId) === 139) return t("参考图 2（可选）", "Image 2 (optional)");
      // Tradeoff: EDIT_EXTRA_IDS (63..66) are reserved adapter slots emitted only on multiEdit() graphs.
      if (multiEdit() && EDIT_EXTRA_IDS.includes(Number(w.nodeId))) {
        const n = EDIT_EXTRA_IDS.indexOf(Number(w.nodeId)) + 2;
        return t(`参考图 ${n}（可选）`, `Image ${n} (optional)`);
      }
      if (Number(w.nodeId) === 718) return t("参考图（可选）", "Image (optional)");
      if (Number(w.nodeId) === 114) return wf.id === "h3-extend" ? t("末帧图", "Last frame") : t("首帧图", "First frame");
      if (w.kind === "video") return continuing() ? t("要续接的视频", "Video to continue") : t("动作参考视频", "Motion reference");
      return t("参考图", "Reference image");
    }

    function mediaInfo(w) {
      const ref = draft.refs.get(key(w));
      const v = ref?.info;
      const label = mediaLabel(w);
      const sound = v?.sound == null ? "" : v.sound ? t(" · 有声", " · Audio") : t(" · 无声", " · Silent");
      const details = !v ? (ref?.loading ? t("读取中…", "Reading…") : "") : w.kind === "image" ? ratioText(v)
        : t(`${fmt(v.duration)} 秒 · ${pixels(v)}${sound}`, `${fmt(v.duration)}s · ${pixels(v)}${sound}`);
      const title = w.kind === "image" ? `${label}${details ? " · " + details : ""}` : details;
      const url = ref?.thumb || ref?.url;
      const thumb = !url ? "" : !v && !ref.loading ? '<span class="easy-ref-thumb" aria-hidden="true">✓</span>'
        : w.kind !== "video" || ref.thumb && ref.thumb !== ref.url
        ? `<img class="easy-ref-thumb" src="${esc(url)}" alt="">`
        : ref.noPreview ? '<span class="easy-ref-thumb" aria-hidden="true">▶</span>'
        : `<video class="easy-ref-thumb" preload="metadata" muted playsinline src="${esc(url)}"></video>`;
      return { label, title, thumb };
    }

    function layout() {
      syncOriginalSize();
      const p = getParams();
      const { cont, v, context, longEnough, mp, ratio, seconds, keep } = p;
      const isVid = video();
      const duration = durationHtml(p);
      const dimensions = aspectHtml(p) + (isVid ? resolutionHtml(p) : "");
      let reference = "";
      if (cont && v && context) {
        const length = Number(context.value);
        const sec = (length / FPS).toFixed(2);
        const text = !longEnough ? t(`视频只有 ${fmt(v.duration)} 秒，请在“更多设置”中调短片尾参考长度，或更换视频。`,
          `The video is only ${fmt(v.duration)}s. Shorten the end reference in More Settings or choose another video.`)
          : v.sound == null ? t(`参考片尾 ${length} 帧（约 ${sec} 秒）。原片有声音时，也会参考这段声音。`,
            `Uses the last ${length} frames (~${sec}s), including audio if present.`)
          : t(`参考片尾 ${length} 帧（约 ${sec} 秒）的${v.sound ? "画面和声音" : "画面"}。`,
            `Uses the last ${length} frames (~${sec}s) of ${v.sound ? "video and audio" : "video"}.`);
        reference = `<div class="h3-note ${longEnough ? "" : "h3-error"}">${text}</div>`;
      }
      return { cont, reference, skip: new Set([isVid && mp, ratio, seconds, context, keep]),
        controls: cont ? duration + dimensions : dimensions + duration, more: advancedHtml(p) };
    }

    function bind(form) {
      const p = getParams();
      form.querySelectorAll("[data-h3-ratio]").forEach((btn) => {
        btn.onclick = () => {
          const next = btn.dataset.h3Ratio;
          if (next === "original" && isOriginal(p.ratio.value)) return;
          setWidgetVal(p.ratio, next, true);
        };
      });
      form.querySelectorAll("[data-h3-size]").forEach((btn) => {
        btn.onclick = () => {
          const next = btn.dataset.h3Size;
          if (p.keep) setWidgetVal(p.keep, next === "original");
          if (next !== "original") setWidgetVal(p.mp, Number(next));
          renderEasyControls();
        };
      });
      const context = $("h3-context");
      if (context) context.onchange = () => setWidgetVal(p.context, Number(context.value), true);
      const binds = () => form.querySelectorAll("[data-h3-seconds]").forEach((btn) => {
        btn.onclick = () => setWidgetVal(p.seconds, Number(btn.dataset.h3Seconds), true);
      });
      binds();
      const input = $("h3-seconds");
      if (input) input.oninput = () => {
        // Keep the focused input (including a temporarily blank value) intact.
        p.seconds.value = input.value === "" ? "" : Number(input.value);
        const params = getParams();
        if (!params.durationError) setWidgetVal(p.seconds, p.seconds.value);
        else draft.values.set(key(p.seconds), p.seconds.value);
        $("h3-duration").outerHTML = durationHtml(params);
        binds();
        update();
      };
      update();
    }

    const api = {
      project, sync, leave, submitted, canWrite, remember, selectMedia, inputUrl, video, multiEdit, continuing,
      isSlotVisible, canCollapseSlot, canAddSlot, addSlotLabel, addSlot, removeSlot, recommended,
      layout, bind, update, mediaInfo, issue: () => getParams().reason,
      setSeedMode(mode) { draft.seedMode = api.seedMode = mode; },
      dispose() {
        const summary = $("h3-length");
        if (summary) summary.hidden = true;
        for (const d of drafts.values()) for (const ref of d.refs.values()) release(ref);
      },
    };
    return api;
  }

  window.kitH3 = { create, RATIOS, frameCount, size, originalAllowed, fetchId };
})();
