// comfy-colab-kit headless bridge — injected by comfy-gate into ComfyUI's index.html.
// No floating bottom-right pill is mounted (all session controls live in the parent gate header).
// Exposes window.__kitBridge so same-origin Easy Mode can load workflows, inspect/update live
// ComfyUI widgets, and compile prompts natively via app.graphToPrompt() across any ComfyUI commit.
(() => {
  const comfy = () => window.app || window.comfyAPI?.app?.app;
  const comfyApi = () => window.api || window.comfyAPI?.api?.api || comfy()?.api;

  let activeWorkflowId = "";
  let activeHy15Id = "";
  let activeH3 = null;
  let defaultOpened = false;
  let workflowReady = false;
  let editorFailed = false;
  // Resource errors don't bubble. A slow but healthy startup should keep waiting.
  window.addEventListener?.("error", (event) => {
    if (event.target?.tagName === "SCRIPT" || event.error) editorFailed = true;
  }, true);
  let graphInstall = Promise.resolve();
  let apiBound = null;
  let currentExecNodeId = "";
  let currentPromptId = "";

  function notifyParent(type, detail) {
    try {
      if (window.self !== window.top && window.parent) {
        window.parent.postMessage({ source: "kit-comfy-bridge", type, detail }, window.location.origin);
      }
    } catch (_) { /* ignore */ }
  }

  function resolveNodeAnyDepth(rawNodeId) {
    const a = comfy();
    const g = a?.graph;
    if (!g || rawNodeId == null || rawNodeId === "") return null;
    const parts = String(rawNodeId).split(":");
    let curGraph = g;
    let found = null;
    for (let i = 0; i < parts.length; i += 1) {
      if (!curGraph) return null;
      found = findNode(curGraph, parts[i]);
      if (!found) return null;
      if (i + 1 < parts.length) {
        curGraph = found.subgraph || found.innerGraph || null;
      }
    }
    return found;
  }

  function describeNodeStage(rawNodeId) {
    if (!rawNodeId) return null;
    const node = resolveNodeAnyDepth(rawNodeId);
    const ntype = String(node?.type || node?.comfyClass || "");
    const ntitle = String(node?.title || "");
    const typeLow = ntype.toLowerCase();
    const sig = `${ntype} ${ntitle}`.toLowerCase();
    let stageKind = "running";
    if (/loader|checkpoint|modelpatchloader/.test(typeLow)) {
      stageKind = "model_load";
    } else if (/^preview|^imagecompare/.test(typeLow)) {
      stageKind = "preview";
    } else if (typeLow === "kith3prompt" ? findWidget(node, "enhance")?.value :
      /textgenerate|jsonextract/.test(typeLow) || (!/encode|loader/.test(typeLow) && /prompt.*enhanc|\bpe_/.test(sig))) {
      stageKind = "prompt_llm";
    } else if (/sdpose|rtdetr|controlnet|dwpreprocessor|depthanything|canny/.test(sig)) {
      stageKind = "control_extract";
    } else if (/cliptextencode|textencode|imageconditioning|referencetovideo|imagetovideo|imgtovideo|ltxvconditioning|latentvideo|qwenimage21cache/.test(typeLow)) {
      stageKind = "text_encode";
    } else if (/ksamplerselect|samplerer_sde|samplerdpmpp|samplereuler|samplerlms|samplerlcm|scheduler|guider|randomnoise|manualsigmas/.test(typeLow)) {
      stageKind = "sampler_prep";
    } else if (/ksampler|samplercustom|minimaxh3extender|kith3continue|\bsampler\b/.test(typeLow)) {
      stageKind = "sampler";
    } else if (/vaedecode|interleavedecode|createvideo|motioncontextdiskfinaldecode/.test(typeLow)) {
      stageKind = "vae_decode";
    } else if (/vaeencode|referencelatent/.test(typeLow)) {
      stageKind = "vae_encode";
    } else if (/resize|imagescale/.test(typeLow)) {
      stageKind = "resize";
    } else if (/^(saveimage|saveimageadvanced|savevideo|saveanimatedwebp|saveanimatedpng|vhs_videocombine|kith3videooutput)$/.test(typeLow)) {
      stageKind = "save";
    }
    return { nodeId: String(rawNodeId), nodeType: ntype, nodeTitle: ntitle, stageKind };
  }

  function bindApiEvents() {
    const api = comfyApi();
    if (!api || apiBound === api || typeof api.addEventListener !== "function") return;
    apiBound = api;
    for (const evName of ["progress", "progress_state", "executing", "executed", "execution_start", "execution_error", "status"]) {
      api.addEventListener(evName, (ev) => {
        if (api !== apiBound) return;
        const detail = ev?.detail ?? null;
        if (evName === "execution_start") {
          currentPromptId = typeof detail === "object" && detail !== null ? String(detail.prompt_id || "") : "";
          currentExecNodeId = "";
          notifyParent("comfy_event", { event: evName, data: detail });
          return;
        }
        if (evName === "executing") {
          // Tradeoff note: ComfyUI's Python WebSocket JSON protocol always serializes active node IDs
          // as non-empty strings (e.g. "14" or "105:14") and end-of-prompt as `null`; keep standard truthy string coercion.
          const nid = typeof detail === "object" && detail !== null ? (detail.node ?? detail.display_node ?? "") : (detail ?? "");
          const promptId = typeof detail === "object" && detail !== null ? String(detail.prompt_id || currentPromptId || "") : currentPromptId;
          if (promptId) currentPromptId = promptId;
          currentExecNodeId = nid ? String(nid) : "";
          notifyParent("comfy_event", {
            event: "executing",
            data: {
              raw: detail,
              promptId,
              nodeId: currentExecNodeId,
              stage: describeNodeStage(currentExecNodeId),
            },
          });
          return;
        }
        if (evName === "progress" && detail) {
          const nid = detail.node || detail.display_node || currentExecNodeId || "";
          const promptId = String(detail.prompt_id || currentPromptId || "");
          if (promptId) currentPromptId = promptId;
          if (nid) currentExecNodeId = String(nid);
          notifyParent("comfy_event", {
            event: "progress",
            data: {
              ...detail,
              promptId,
              nodeId: currentExecNodeId,
              isStepProgress: true,
              stage: describeNodeStage(currentExecNodeId),
            },
          });
          return;
        }
        if (evName === "progress_state" && detail && detail.nodes && typeof detail.nodes === "object") {
          const promptId = String(detail.prompt_id || currentPromptId || "");
          if (promptId) currentPromptId = promptId;
          const finishedNodeIds = [];
          const runningCandidates = [];
          for (const [k, ent] of Object.entries(detail.nodes)) {
            if (!ent) continue;
            const nidKey = String(ent.node_id || k);
            if (ent.state === "finished") {
              finishedNodeIds.push(nidKey);
            } else if (ent.state === "running") {
              runningCandidates.push({ key: nidKey, ent });
            }
          }
          // When ComfyUI reports both an outer subgraph wrapper ({value:0, max:1}) and an inner node
          // ({value:0, max:1} or {value:k, max:N}) as "running", prefer genuine multi-step progress (max > 1),
          // then deeper subgraph path depth (`"105:18"` over outer `"105"`, since `executing` sets
          // `currentExecNodeId` to `display_node`), then `currentExecNodeId` to break same-depth ties.
          let runningEntry = null;
          let runningKey = "";
          if (runningCandidates.length > 0) {
            runningCandidates.sort((a, b) => {
              const aMulti = typeof a.ent.max === "number" && a.ent.max > 1 ? 1 : 0;
              const bMulti = typeof b.ent.max === "number" && b.ent.max > 1 ? 1 : 0;
              if (aMulti !== bMulti) return bMulti - aMulti;
              const aDepth = a.key.split(":").length;
              const bDepth = b.key.split(":").length;
              if (aDepth !== bDepth) return bDepth - aDepth;
              const aCur = currentExecNodeId && a.key === currentExecNodeId ? 1 : 0;
              const bCur = currentExecNodeId && b.key === currentExecNodeId ? 1 : 0;
              return bCur - aCur;
            });
            runningEntry = runningCandidates[0].ent;
            runningKey = runningCandidates[0].key;
          }
          let stageInfo = null;
          let stepValue = null;
          let stepMax = null;
          if (runningEntry) {
            const nid = runningEntry.node_id || runningKey || runningEntry.display_node_id || "";
            currentExecNodeId = nid ? String(nid) : "";
            stageInfo = describeNodeStage(currentExecNodeId);
            // ComfyUI initializes every running node in progress_state with {value: 0, max: 1};
            // only treat max > 1 as genuine multi-step progress so 0/1 never masquerades as "Step 0 / 1".
            if (typeof runningEntry.max === "number" && runningEntry.max > 1) {
              stepValue = typeof runningEntry.value === "number" ? runningEntry.value : 0;
              stepMax = runningEntry.max;
            }
          } else {
            currentExecNodeId = "";
          }
          notifyParent("comfy_event", {
            event: "progress_state",
            data: {
              promptId,
              nodeId: currentExecNodeId,
              finishedNodeIds,
              value: stepValue,
              max: stepMax,
              stage: stageInfo,
            },
          });
          return;
        }
        notifyParent("comfy_event", { event: evName, data: detail });
      });
    }
    api.addEventListener("b_preview", (ev) => {
      if (api !== apiBound) return;
      const blob = ev?.detail;
      if (blob instanceof Blob) {
        notifyParent("comfy_preview_blob", {
          blob,
          promptId: currentPromptId,
          stage: describeNodeStage(currentExecNodeId),
        });
      }
    });
  }

  function linear() {
    if (document.querySelector('[data-testid="linear-workspace-column"], [data-testid="linear-mode"], .linear-mode')) return true;
    const activeSeg = document.querySelector('[data-testid="view-mode-toggle"] button[aria-haspopup="menu"]');
    if (activeSeg) {
      if (activeSeg.querySelector('[class*="panels-top-left"]')) return true;
      if (activeSeg.querySelector('[class*="comfy--workflow"]')) return false;
    }
    return false;
  }

  function findNativeModeButton(wantApp) {
    const inactiveSeg = document.querySelector('[data-testid="view-mode-toggle"] button:not([aria-haspopup])');
    if (inactiveSeg) return inactiveSeg;
    const targets = wantApp
      ? ["app", "应用", "linear", "enter app mode", "进入应用模式"]
      : ["graph", "图形", "enter node graph", "进入节点图", "exit app mode", "退出应用模式"];
    for (const el of document.querySelectorAll("button, [role='tab'], [role='menuitem'], [role='button']")) {
      if (el.closest("dialog, [role='dialog'], .p-dialog")) continue;
      const text = (el.textContent || "").trim().toLowerCase();
      const label = (el.getAttribute("aria-label") || el.getAttribute("title") || "").trim().toLowerCase();
      if (targets.includes(text) || targets.some((t) => label === t || (t.length > 3 && label.startsWith(t)))) return el;
    }
    return null;
  }

  async function setLinearMode(wantApp) {
    const a = comfy();
    try {
      if (wantApp !== linear()) {
        const cmd = a?.extensionManager?.command;
        const cmds = cmd?.commands;
        const hasToggle = !!(cmd && typeof cmd.execute === "function" && (
          (typeof cmd.getCommand === "function" && cmd.getCommand("Comfy.ToggleLinear")) ||
          (Array.isArray(cmds) && cmds.some((c) => c && c.id === "Comfy.ToggleLinear")) ||
          (cmds instanceof Map ? cmds.has("Comfy.ToggleLinear") : cmds && !Array.isArray(cmds) && "Comfy.ToggleLinear" in cmds)
        ));
        if (hasToggle) {
          await cmd.execute("Comfy.ToggleLinear");
        } else {
          findNativeModeButton(wantApp)?.click();
        }
      }
    } catch (e) {
      console.warn("[kit] setLinearMode", e);
    }
  }

  function findNode(graph, nodeId) {
    if (!graph) return null;
    if (typeof graph.getNodeById === "function") {
      const byNum = graph.getNodeById(Number(nodeId));
      if (byNum) return byNum;
      const byRaw = graph.getNodeById(nodeId);
      if (byRaw) return byRaw;
    }
    const list = graph._nodes || graph.nodes || [];
    return list.find((n) => n && String(n.id) === String(nodeId)) || null;
  }

  function findWidget(node, widgetName) {
    if (!node || !Array.isArray(node.widgets)) return null;
    let w = node.widgets.find((x) => x && x.name === widgetName);
    if (w) return w;
    const slot = Array.isArray(node.inputs)
      ? node.inputs.find((inp) => inp && (inp.name === widgetName || inp.widget?.name === widgetName))
      : null;
    if (slot?.widget?.name) {
      w = node.widgets.find((x) => x && x.name === slot.widget.name);
      if (w) return w;
    }
    if (widgetName === "megapixels" || String(widgetName).endsWith(".megapixels")) {
      w = node.widgets.find((x) => x && (
        x.name === "resize_type.megapixels" ||
        x.name === "megapixels" ||
        String(x.name || "").endsWith(".megapixels")
      ));
      if (w) return w;
    }
    return null;
  }

  function isWidgetSlotLinked(node, w, widgetName) {
    if (!node || !Array.isArray(node.inputs)) return false;
    const wActual = w?.name || widgetName;
    const slot = node.inputs.find(
      (inp) => inp && (inp.name === widgetName || inp.name === wActual || inp.widget?.name === wActual || inp.widget?.name === widgetName)
    );
    return Boolean(slot && slot.link != null);
  }

  function classifyWidget(node, w, widgetName, customLabel) {
    const ntype = String(node?.type || "");
    const wtype = String(w?.type || "").toLowerCase();
    const val = w ? w.value : undefined;
    const opts = w?.options || {};
    const comboValues = Array.isArray(opts.values)
      ? opts.values
      : (typeof opts.values === "function" ? (opts.values() || []) : null);

    let kind = "text";
    if (
      widgetName === "audio" ||
      ntype === "LoadAudio" ||
      (widgetName === "file" && /audio/i.test(ntype + " " + (customLabel || "")))
    ) {
      kind = "audio";
    } else if (
      widgetName === "image" ||
      ntype === "LoadImage" ||
      (widgetName === "file" && /video|image/i.test(ntype + " " + (customLabel || "")))
    ) {
      kind = /video/i.test(ntype + " " + (customLabel || "")) ? "video" : "image";
    } else if (typeof val === "boolean" || wtype === "toggle" || widgetName === "switch") {
      kind = "boolean";
    } else if (Array.isArray(comboValues) && kind !== "image" && kind !== "video" && kind !== "audio") {
      kind = "combo";
    } else if (
      typeof val === "number" ||
      wtype === "number" ||
      String(widgetName).endsWith(".megapixels") ||
      ["width", "height", "seed", "noise_seed", "steps", "denoise", "cfg", "megapixels", "resolution", "length", "batch_size", "strength", "fps", "frame_rate"].includes(widgetName)
    ) {
      const isSeedField =
        widgetName === "seed" ||
        widgetName === "noise_seed" ||
        /种子|画面编号|\bseed\b/i.test(`${customLabel || ""} ${w?.label || ""} ${node?.title || ""}`);
      kind = isSeedField ? "seed" : "number";
    } else if (wtype === "customtext" || ["prompt", "text", "replace", "value"].includes(widgetName)) {
      kind = "multiline";
    }

    const rawLabel = customLabel || w?.label || widgetName;
    const cleanLabel = String(rawLabel)
      .replace(/^正向提示词\s*(\([^)]*\))?$/i, "提示词")
      .replace(/^(负面|负向|反向)提示词\s*(\([^)]*\))?$/i, "不想出现的内容");

    return {
      nodeId: node.id,
      nodeType: ntype,
      widgetName: w ? w.name : widgetName,
      requestedName: widgetName,
      label: cleanLabel,
      kind,
      value: val,
      options: {
        values: Array.isArray(comboValues) ? comboValues.slice(0, 200) : undefined,
        min: typeof opts.min === "number" ? opts.min : undefined,
        max: typeof opts.max === "number" ? opts.max : undefined,
        step: typeof opts.step2 === "number" && Number.isFinite(opts.step2) && opts.step2 > 0
          ? opts.step2
          : (typeof opts.step === "number" && Number.isFinite(opts.step) && opts.step > 0
              ? opts.step
              : (Number.isInteger(opts.precision) && opts.precision > 0 && opts.precision <= 12
                  ? Number((10 ** -opts.precision).toFixed(opts.precision))
                  : undefined)),
        precision: typeof opts.precision === "number" ? opts.precision : undefined,
      },
    };
  }

  function getRegisteredNodeTypes(a) {
    return (
      window.LiteGraph?.registered_node_types ||
      window.comfyAPI?.litegraph?.LiteGraph?.registered_node_types ||
      a?.constructor?.registered_node_types ||
      null
    );
  }

  function workflowHasNodeType(wf, targetType) {
    if (!wf || typeof wf !== "object") return false;
    if (Array.isArray(wf.nodes) && wf.nodes.some((n) => n && n.type === targetType)) return true;
    const sgs = wf.definitions?.subgraphs;
    if (Array.isArray(sgs)) {
      for (const sg of sgs) {
        if (Array.isArray(sg?.nodes) && sg.nodes.some((n) => n && n.type === targetType)) return true;
      }
    }
    return false;
  }

  async function waitForFrontendNodesReady(a, wf, timeoutMs = 8000) {
    const needMarkdownNote = workflowHasNodeType(wf, "MarkdownNote");
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const reg = getRegisteredNodeTypes(a);
      if (reg && typeof reg === "object") {
        const count = Object.keys(reg).length;
        if (count > 0 && (!needMarkdownNote || Boolean(reg.MarkdownNote))) {
          return true;
        }
      } else if (a?.extensionManager && a?.graph && a?.canvas) {
        // Test/minimal environment without global LiteGraph exposure
        return true;
      }
      await new Promise((r) => setTimeout(r, 150));
    }
    return false;
  }

  function isIsolatedNoteNode(n) {
    if (!n || typeof n !== "object") return false;
    const hasLinkedIn = Array.isArray(n.inputs) && n.inputs.some((s) => s && s.link != null);
    const hasLinkedOut = Array.isArray(n.outputs) && n.outputs.some((s) => s && Array.isArray(s.links) && s.links.length > 0);
    return !hasLinkedIn && !hasLinkedOut;
  }

  function stripOrphanedNullClassNodes(compiledOut) {
    if (!compiledOut || typeof compiledOut !== "object") return 0;
    const referenced = new Set();
    for (const entry of Object.values(compiledOut)) {
      if (!entry || typeof entry !== "object" || !entry.inputs || typeof entry.inputs !== "object") continue;
      for (const val of Object.values(entry.inputs)) {
        if (Array.isArray(val) && val.length >= 1 && val[0] != null) {
          referenced.add(String(val[0]));
        }
      }
    }
    let removed = 0;
    for (const [nid, entry] of Object.entries(compiledOut)) {
      if (!entry || typeof entry !== "object") continue;
      const hasClass = typeof entry.class_type === "string" && entry.class_type.trim().length > 0;
      const inputsObj = entry.inputs && typeof entry.inputs === "object" ? entry.inputs : {};
      if (!hasClass && !referenced.has(String(nid)) && Object.keys(inputsObj).length === 0) {
        delete compiledOut[nid];
        removed += 1;
      }
    }
    if (removed > 0) removed += stripOrphanedNullClassNodes(compiledOut);
    return removed;
  }

  function pruneBypassedSourceNodes(compiledOut, bypassNodeIds, graph = null) {
    if (!compiledOut || typeof compiledOut !== "object" || !Array.isArray(bypassNodeIds) || bypassNodeIds.length === 0) {
      return 0;
    }
    const bypassSet = new Set(bypassNodeIds.map((x) => String(x)));
    const severedResizeIds = new Set();
    const isAdaptedEdit =
      compiledOut["115"]?.class_type === "KitH3Resolution" &&
      compiledOut["32"]?.class_type === "MiniMaxH3ImageConditioning" &&
      (typeof findNode !== "function" || !graph || findNode(graph, 115)?.type === "KitH3Resolution");
    if (isAdaptedEdit) {
      for (const [srcId, upId] of [[63, 67], [64, 69], [65, 71], [66, 73]]) {
        if (bypassSet.has(String(srcId))) severedResizeIds.add(String(upId));
      }
    }
    if (graph) {
      const gLinks = graph.links || graph._links;
      for (const [nid, entry] of Object.entries(compiledOut)) {
        if (entry?.class_type !== "ResizeImageMaskNode") continue;
        const gNode = findNode(graph, nid);
        const inpSlot = Array.isArray(gNode?.inputs) ? gNode.inputs.find((s) => s?.name === "input") : null;
        const lk = inpSlot?.link != null ? lookupSubgraphLink(gLinks, inpSlot.link) : null;
        if (lk && bypassSet.has(String(lk.origin_id))) severedResizeIds.add(String(nid));
      }
    }
    let pruned = 0;
    const scrubLinks = (obj, ownerId) => {
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) return;
      for (const [k, val] of Object.entries(obj)) {
        if (Array.isArray(val) && val.length === 2 && typeof val[1] === "number" && bypassSet.has(String(val[0]))) {
          delete obj[k];
          if (k === "input" && compiledOut[ownerId]?.class_type === "ResizeImageMaskNode") {
            severedResizeIds.add(String(ownerId));
          }
        } else if (val && typeof val === "object" && !Array.isArray(val)) {
          scrubLinks(val, ownerId);
        }
      }
    };
    while (true) {
      for (const nid of bypassSet) {
        if (Object.prototype.hasOwnProperty.call(compiledOut, nid)) {
          delete compiledOut[nid];
          pruned += 1;
        }
      }
      for (const [ownerId, entry] of Object.entries(compiledOut)) {
        if (entry && typeof entry === "object" && entry.inputs && typeof entry.inputs === "object") {
          scrubLinks(entry.inputs, ownerId);
        }
      }
      const orphanedTransforms = [];
      for (const nid of severedResizeIds) {
        const entry = compiledOut[nid];
        if (entry?.class_type === "ResizeImageMaskNode" && entry?.inputs?.input == null && !bypassSet.has(nid)) {
          orphanedTransforms.push(nid);
        }
      }
      if (!orphanedTransforms.length) break;
      for (const nid of orphanedTransforms) bypassSet.add(nid);
    }
    return pruned;
  }

  async function fetchWorkflowJson(fileOrId) {
    const fname = fileOrId.endsWith(".json") ? fileOrId : `${fileOrId}.json`;
    const urls = [
      `/kit/workflows/${encodeURIComponent(fname)}`,
      `/api/userdata/workflows/${encodeURIComponent(fname)}`,
      `/api/userdata/${encodeURIComponent("workflows/" + fname)}`,
    ];
    for (const u of urls) {
      try {
        const r = await fetch(u, { cache: "no-store" });
        if (r.ok) return await r.json();
      } catch (_) { /* try next */ }
    }
    return null;
  }

  function sanitizeWorkflowJson(wf) {
    if (!wf || typeof wf !== "object") return wf;
    const reg = getRegisteredNodeTypes(comfy());
    const regLoaded = Boolean(reg && typeof reg === "object" && Object.keys(reg).length > 0);
    const missingMarkdownNote = regLoaded && !reg.MarkdownNote;
    const hasPlainNote = regLoaded && Boolean(reg.Note);

    const fixNodes = (nodes) => {
      if (!Array.isArray(nodes)) return nodes;
      const kept = [];
      for (const n of nodes) {
        if (!n || typeof n !== "object") {
          kept.push(n);
          continue;
        }
        const ntype = String(n.type || "");
        if (ntype === "MarkdownNote" && missingMarkdownNote && isIsolatedNoteNode(n)) {
          if (hasPlainNote) {
            n.type = "Note";
          } else {
            continue;
          }
        }
        if (Array.isArray(n.inputs)) {
          const curType = String(n.type || "");
          const isLoadImage = curType === "LoadImage" || curType === "LoadImageMask" || curType === "LoadImageOutput";
          const expectedPrimitiveType =
            curType === "PrimitiveBoolean" ? "BOOLEAN"
              : curType === "PrimitiveInt" ? "INT"
              : curType === "PrimitiveFloat" ? "FLOAT"
              : "";
          for (const slot of n.inputs) {
            if (!slot || typeof slot !== "object") continue;
            if (expectedPrimitiveType && slot.link == null && slot.type !== expectedPrimitiveType) {
              slot.type = expectedPrimitiveType;
            } else if (isLoadImage && slot.link == null && slot.name === "image" && slot.type === "IMAGE") {
              slot.type = "COMBO";
            } else if (
              slot.link == null &&
              slot.type === "STRING" &&
              (slot.name === "value" || slot.name === "value_1") &&
              n.widgets_values_named &&
              typeof n.widgets_values_named === "object" &&
              typeof n.widgets_values_named[slot.name] === "boolean"
            ) {
              slot.type = "BOOLEAN";
            }
          }
        }
        kept.push(n);
      }
      return kept;
    };
    wf.nodes = fixNodes(wf.nodes);
    const sgs = wf.definitions?.subgraphs;
    if (Array.isArray(sgs)) {
      for (const sg of sgs) {
        if (sg && typeof sg === "object") sg.nodes = fixNodes(sg.nodes);
      }
    }
    return wf;
  }

  function hasCleanLoadedGraph(graph, wf) {
    if (!graph || !wf || !Array.isArray(wf.nodes) || wf.nodes.length === 0) return false;
    for (const wn of wf.nodes) {
      if (!wn || wn.id == null) continue;
      const live = findNode(graph, wn.id);
      if (!live) return false;
      if (wn.type && String(live.type || "") !== String(wn.type)) return false;
      const ltype = String(live.type || "");
      if ((ltype === "MarkdownNote" || ltype === "Note") && live.isVirtualNode !== true && !live.comfyClass) {
        return false;
      }
      const isLoadImage = ltype === "LoadImage" || ltype === "LoadImageMask" || ltype === "LoadImageOutput";
      const expectPrim =
        ltype === "PrimitiveBoolean" ? "BOOLEAN"
          : ltype === "PrimitiveInt" ? "INT"
          : ltype === "PrimitiveFloat" ? "FLOAT"
          : "";
      if (expectPrim && Array.isArray(live.inputs)) {
        if (live.inputs.some((inp) => inp && inp.link == null && inp.type !== expectPrim)) {
          return false;
        }
      } else if (isLoadImage && Array.isArray(live.inputs)) {
        if (live.inputs.some((inp) => inp && inp.link == null && inp.name === "image" && inp.type === "IMAGE")) {
          return false;
        }
      }
    }
    return true;
  }

  function coerceWidgetValue(node, w, rawVal) {
    const ntype = String(node?.type || "");
    const wtype = String(w?.type || "").toLowerCase();
    if (ntype === "PrimitiveBoolean" || typeof w?.value === "boolean" || wtype === "toggle") {
      if (typeof rawVal === "string") {
        const s = rawVal.trim().toLowerCase();
        if (s === "false" || s === "0" || s === "off" || s === "no" || s === "") return false;
        if (s === "true" || s === "1" || s === "on" || s === "yes") return true;
      }
      return Boolean(rawVal);
    }
    if (ntype === "PrimitiveInt" || ntype === "PrimitiveFloat" || typeof w?.value === "number" || wtype === "number") {
      const num = Number(rawVal);
      if (Number.isFinite(num)) {
        return ntype === "PrimitiveInt" ? Math.trunc(num) : num;
      }
    }
    return rawVal;
  }

  function applyDirectWidgetMutation(a, node, w, rawVal) {
    if (!node || !w) return undefined;
    const val = coerceWidgetValue(node, w, rawVal);
    let setViaMethod = false;
    if (typeof w.setValue === "function") {
      try {
        w.setValue(val, { node, canvas: a?.canvas });
        setViaMethod = true;
      } catch (_) {
        try {
          w.setValue(val);
          setViaMethod = true;
        } catch (_2) { /* fall back to direct assignment */ }
      }
    }
    w.value = val;
    if (!setViaMethod && typeof w.callback === "function") {
      try { w.callback(val, a?.canvas, node); } catch (_) { /* ignore */ }
    }
    if ("__kitPrevVal" in w) w.__kitPrevVal = val;
    if (node.widgets_values_named && typeof node.widgets_values_named === "object") {
      if (w.name) node.widgets_values_named[w.name] = val;
    }
    // Never index-write widgets_values on SubgraphNodes or nodes where linked/virtual slots shifted array length!
    const isSubgraphNode = Boolean(node.subgraph || node.innerGraph);
    if (
      !isSubgraphNode &&
      Array.isArray(node.widgets_values) &&
      Array.isArray(node.widgets) &&
      node.widgets.length === node.widgets_values.length
    ) {
      const idx = node.widgets.indexOf(w);
      if (idx >= 0) node.widgets_values[idx] = val;
    }
    return val;
  }

  function lookupSubgraphLink(sgLinks, linkId) {
    if (!sgLinks || linkId == null) return null;
    if (sgLinks instanceof Map) {
      return sgLinks.get(linkId) || sgLinks.get(Number(linkId)) || sgLinks.get(String(linkId)) || null;
    }
    if (Array.isArray(sgLinks)) {
      for (const entry of sgLinks) {
        if (!entry) continue;
        if (Array.isArray(entry) && String(entry[0]) === String(linkId)) {
          return {
            id: entry[0],
            origin_id: entry[1],
            origin_slot: entry[2],
            target_id: entry[3],
            target_slot: entry[4],
          };
        }
        if (typeof entry === "object" && String(entry.id) === String(linkId)) {
          return entry;
        }
      }
      return null;
    }
    if (typeof sgLinks === "object") {
      const direct = sgLinks[linkId] || sgLinks[String(linkId)];
      if (direct) return direct;
      for (const v of Object.values(sgLinks)) {
        if (v && typeof v === "object" && String(v.id) === String(linkId)) return v;
      }
    }
    return null;
  }

  function resolveSubgraphTargets(node, widgetName, actualWName, prefix = "") {
    const sg = node?.subgraph || node?.innerGraph;
    if (!sg || !Array.isArray(sg.inputs)) return [];
    const basePrefix = prefix ? `${prefix}:${node.id}` : String(node.id);
    const targets = [];
    for (const sgInp of sg.inputs) {
      if (!sgInp) continue;
      const matchesName =
        sgInp.name === widgetName ||
        (actualWName && sgInp.name === actualWName) ||
        sgInp.label === widgetName;
      if (!matchesName) continue;
      const backingW = sgInp._widget || sgInp.widget;
      if (backingW && typeof backingW === "object" && ("value" in backingW || typeof backingW.setValue === "function")) {
        targets.push({ kind: "backing", backingW, sgInp });
      }
      const linkIds = Array.isArray(sgInp.linkIds)
        ? sgInp.linkIds
        : (Array.isArray(sgInp.links) ? sgInp.links : []);
      for (const lid of linkIds) {
        const lk = lookupSubgraphLink(sg.links, lid);
        if (!lk || lk.target_id == null) continue;
        const innerNode = findNode(sg, lk.target_id);
        if (!innerNode) continue;
        const tSlot = Array.isArray(innerNode.inputs) ? innerNode.inputs[lk.target_slot] : null;
        const innerWName = tSlot?.widget?.name || tSlot?.name || sgInp.name || widgetName;
        const innerW = findWidget(innerNode, innerWName);
        targets.push({
          kind: "inner",
          sg,
          innerNode,
          innerW,
          innerFieldName: tSlot?.name || innerW?.name || innerWName,
          flatNodeId: `${basePrefix}:${innerNode.id}`,
        });
        if (innerNode.subgraph || innerNode.innerGraph) {
          targets.push(...resolveSubgraphTargets(innerNode, innerWName, innerW?.name, basePrefix));
        }
      }
    }
    return targets;
  }

  function enforceOverridesOnCompiledOutput(graph, compiledOut, overrides) {
    if (!graph || !compiledOut || typeof compiledOut !== "object" || !Array.isArray(overrides)) return;
    for (const ov of overrides) {
      if (!ov || ov.nodeId == null || !ov.widgetName || ov.value === undefined) continue;
      const node = findNode(graph, ov.nodeId);
      const w = node ? findWidget(node, ov.widgetName) : null;
      const coerced = coerceWidgetValue(node, w, ov.value);
      const topEntry = compiledOut[String(ov.nodeId)];
      if (topEntry && typeof topEntry === "object" && topEntry.inputs && typeof topEntry.inputs === "object") {
        const candKeys = [w?.name, ov.widgetName, ov.requestedName].filter(Boolean);
        let patchedKey = "";
        for (const k of candKeys) {
          if (k in topEntry.inputs && !Array.isArray(topEntry.inputs[k])) {
            topEntry.inputs[k] = coerced;
            patchedKey = k;
            break;
          }
        }
        if (!patchedKey && node && /^Primitive(Boolean|Int|Float|String|StringMultiline)$/i.test(String(node.type || ""))) {
          if (!Array.isArray(topEntry.inputs.value)) {
            topEntry.inputs.value = coerced;
          }
        }
      }
      if (node && (node.subgraph || node.innerGraph)) {
        const targets = resolveSubgraphTargets(node, ov.requestedName || ov.widgetName, w?.name);
        for (const tgt of targets) {
          if (tgt.kind !== "inner") continue;
          const subEntry = compiledOut[tgt.flatNodeId];
          if (!subEntry || typeof subEntry !== "object" || !subEntry.inputs || typeof subEntry.inputs !== "object") continue;
          const innerVal = coerceWidgetValue(tgt.innerNode, tgt.innerW, ov.value);
          const fKeys = [tgt.innerFieldName, tgt.innerW?.name].filter(Boolean);
          for (const fk of fKeys) {
            if (fk in subEntry.inputs) {
              const cur = subEntry.inputs[fk];
              if (!Array.isArray(cur)) {
                subEntry.inputs[fk] = innerVal;
              } else if (cur.length >= 1) {
                const upstream = compiledOut[String(cur[0])];
                const upClass = String(upstream?.class_type || "");
                if (upstream && /^Primitive(Boolean|Int|Float|String|StringMultiline)$/i.test(upClass) && upstream.inputs && !Array.isArray(upstream.inputs.value)) {
                  upstream.inputs.value = innerVal;
                }
              }
              break;
            }
          }
        }
      }
    }
  }

  function trackH3Graph(a, wf) {
    activeH3 = wf?.extra?.kit_h3 || null;
    if (!activeH3) return;
    // Native Run skips Easy's temporary muting. Strip only the designated,
    // empty optional source and its links, leaving the editable graph intact.
    if (!a.__kitH3Compile && typeof a.graphToPrompt === "function") {
      const compile = a.graphToPrompt.bind(a);
      a.graphToPrompt = async (...args) => {
        const adaptedEdit = activeH3?.id === "h3-edit" && findNode(a.graph, 115)?.type === "KitH3Resolution";
        const optional = {
          "h3-r2v": [139],
          "h3-controlnet": [718],
          "h3-edit": adaptedEdit ? [63, 64, 65, 66] : [],
        }[activeH3?.id] || [];
        const result = await compile(...args);
        const empty = optional.filter((id) => {
          const source = result?.output?.[id];
          return source?.class_type === "LoadImage" && !String(source.inputs?.image || "").trim();
        });
        if (empty.length) {
          pruneBypassedSourceNodes(result.output, empty, a.graph);
        }
        return result;
      };
      a.__kitH3Compile = true;
    }
    if (!["h3-r2v", "h3-edit"].includes(activeH3.id)) return;
    const selector = findNode(a.graph, 115);
    if (!selector || (activeH3.id === "h3-edit" && selector.type !== "KitH3Resolution")) return;
    const ratio = findWidget(selector, "aspect_ratio");
    if (!ratio) return;
    if (!ratio.__kitRatio) {
      // Native Run owns this hook. Compiling or failing to enqueue must keep
      // the selection available for retry, just as it does in the Easy form.
      const afterQueued = ratio.afterQueued;
      ratio.afterQueued = function (...args) {
        const result = afterQueued?.apply(this, args);
        if (/^original_[1-5]$/.test(ratio.value)) applyDirectWidgetMutation(a, selector, ratio, "original");
        return result;
      };
      ratio.__kitRatio = true;
    }
    const imageIds = activeH3.id === "h3-edit" ? [45, 63, 64, 65, 66] : [137, 139];
    for (const id of imageIds) {
      const source = findNode(a.graph, id);
      const image = source && findWidget(source, "image");
      if (!image || image.__kitRatio) continue;
      image.__kitPrevVal = image.value;
      const update = image.callback;
      image.callback = function (value, ...args) {
        if (image.__kitPrevVal !== value && /^original_[1-5]$/.test(ratio.value)) {
          applyDirectWidgetMutation(a, selector, ratio, "original");
        }
        image.__kitPrevVal = value;
        return update?.call(this, value, ...args);
      };
      image.__kitRatio = true;
    }
  }

  const bridge = {
    editorFailed() {
      if (bridge.hasEditor()) return false;
      // The entry bundle may have failed before this deferred script ran.
      if (!editorFailed && window.performance?.getEntriesByName) {
        for (const script of document.querySelectorAll("script[type=module][src]")) {
          if (window.performance.getEntriesByName(script.src).some(entry => entry.responseStatus >= 400)) {
            editorFailed = true;
            break;
          }
        }
      }
      return editorFailed;
    },
    hasEditor() {
      const a = comfy();
      return Boolean(a?.graph && a.canvas && typeof a.loadGraphData === "function");
    },
    canLoadWorkflow() {
      // A failed default file can leave a completely empty but usable editor.
      return workflowReady && bridge.hasEditor() && typeof comfy().graphToPrompt === "function";
    },
    isReady() {
      const a = comfy();
      bindApiEvents();
      const liveNodes = a?.graph?._nodes || a?.graph?.nodes || [];
      // An empty editor can load a file but has no live controls to edit.
      return bridge.canLoadWorkflow() && liveNodes.length > 0;
    },
    getActiveWorkflowId() {
      return activeWorkflowId;
    },
    getHy15WorkflowId() {
      return activeHy15Id;
    },
    getH3Workflow() {
      if (!activeH3) return null;
      if (!["h3-edit", "h3-t2i"].includes(activeH3.id)) {
        const node = findNode(comfy()?.graph, 9101);
        if (node?.type !== "KitH3Prompt" || findWidget(node, "enhancer")?.value !== activeH3.enhancer?.filename) return null;
      }
      return activeH3;
    },
    hasH3MultiEditAdapter() {
      const g = comfy()?.graph;
      if (!g || findNode(g, 115)?.type !== "KitH3Resolution") return false;
      return [45, 63, 64, 65, 66].every((id) => findNode(g, id)?.type === "LoadImage");
    },
    // Read a named pass, not every node of the same type (a graph can contain
    // duplicates, bypassed branches and disconnected copies). A wired socket
    // is controlled upstream. Its old widget value no longer describes the run.
    readActiveNodeWidgets(ids) {
      const graph = comfy()?.graph;
      const result = {};
      // A Pro edit may route the guider around an enabled cache or LoRA.
      // Follow only its MODEL input; bypassed nodes still pass that input on.
      const guider = findNode(graph, ids.CFGGuider);
      const modelSlot = (n) => n.inputs?.findIndex((s) => s?.name === "model" || s?.type === "MODEL") ?? -1;
      const chain = new Map();
      const trace = guider && modelSlot(guider) >= 0 && (guider.getInputNode || graph.links || graph._links);
      if (trace) {
        const seen = new Set();
        let current = guider;
        while (current && !seen.has(current.id)) {
          seen.add(current.id);
          const slot = modelSlot(current);
          if (slot < 0) break;
          const link = current.inputs[slot].link;
          current = current.getInputNode?.(slot) ||
            findNode(graph, lookupSubgraphLink(graph.links || graph._links, link)?.origin_id);
          if (!current || current.mode === 2) break;
          if (current.mode !== 4) chain.set(current.type, current);
        }
      }
      for (const [type, id] of Object.entries(ids)) {
        // Some minimal runtimes expose widgets without any link metadata.
        // In that case retain the declared first-pass node IDs.
        const modelNode = ["UNETLoader", "ModelSamplingSD3", "LoraLoaderModelOnly", "EasyCache"].includes(type);
        const n = trace && modelNode ? chain.get(type) : findNode(graph, id);
        if (!n || n.type !== type || n.mode === 2 || n.mode === 4) continue;
        result[type] = Object.fromEntries((n.widgets || []).filter((w) =>
          w && !isWidgetSlotLinked(n, w, w.name)).map((w) => [w.name, w.value]));
      }
      return result;
    },
    async setProGraphMode() {
      await setLinearMode(false);
    },
    clearCanvas() {
      canvasEpoch += 1;
      wipeGraphOnly(comfy());
      activeWorkflowId = "";
      activeHy15Id = "";
      activeH3 = null;
      window.__kitLoadedWf = "";
      try {
        sessionStorage.removeItem?.("kit.loaded_wf");
      } catch (_) { /* ignore */ }
    },
    async refreshNodeDefs() {
      const a = comfy();
      if (!a) return false;
      try {
        if (typeof a.refreshComboInNodes === "function") {
          await a.refreshComboInNodes();
          a.graph?.setDirtyCanvas?.(true, true);
          return true;
        }
        const cmd = a.extensionManager?.command;
        if (cmd && typeof cmd.execute === "function") {
          await cmd.execute("Comfy.RefreshNodeDefinitions");
          a.graph?.setDirtyCanvas?.(true, true);
          return true;
        }
      } catch (e) {
        console.warn("[kit] refreshNodeDefs", e);
      }
      return false;
    },
    async loadWorkflow(wfId, options = {}) {
      const reqEpoch = canvasEpoch;
      const isCurrent = () => reqEpoch === canvasEpoch && (!options.isCurrentWorkflow || options.isCurrentWorkflow());
      const a = comfy();
      if (!a || !a.loadGraphData) throw new Error("ComfyUI 引擎尚未初始化完成");
      bindApiEvents();
      let wf = await fetchWorkflowJson(wfId);
      if (!wf) throw new Error(`未找到工作流文件: ${wfId}`);
      // Older VM installers can save the unconfigured upstream file under the
      // new name. Check the installer marker, not user-editable sampling values.
      const missingMultiEdit = Boolean(
        options.requireH3MultiEdit && (
          !Array.isArray(wf.nodes) ||
          !wf.nodes.some((n) => Number(n?.id) === 115 && n?.type === "KitH3Resolution") ||
          ![45, 63, 64, 65, 66].every((id) => wf.nodes.some((n) => Number(n?.id) === id && n?.type === "LoadImage"))
        )
      );
      if ((options.requireHy15 && wf.extra?.kit_hy15 !== wfId) ||
          (options.requireH3 && (wf.extra?.kit_h3?.id !== wfId || wf.extra.kit_h3.enhancer?.filename !== options.requireH3)) ||
          missingMultiEdit) {
        const error = new Error("当前显卡会话尚未安装此模式，请重新启动显卡会话。");
        error.code = "not_installed";
        throw error;
      }
      await waitForFrontendNodesReady(a, wf);
      if (!isCurrent()) return false;
      wf = sanitizeWorkflowJson(wf);
      const fname = wfId.endsWith(".json") ? wfId : `${wfId}.json`;
      // Loads can overlap across a project/profile change. Serialize installation
      // on the shared canvas, and discard any stale load whose epoch or selection changed.
      const install = graphInstall.then(async () => {
        if (!isCurrent()) return false;
        nextLoadContext = { epoch: reqEpoch, isCurrent };
        try {
          await a.loadGraphData(wf, true, true, fname);
        } finally {
          nextLoadContext = null;
        }
        if (!isCurrent()) {
          if (reqEpoch !== canvasEpoch && !activeWorkflowId) wipeGraphOnly(comfy());
          return false;
        }
        activeWorkflowId = wfId.replace(/\.json$/i, "");
        activeHy15Id = wf.extra?.kit_hy15 || "";
        trackH3Graph(a, wf);
        workflowReady = true;
        window.__kitLoadedWf = fname;
        try {
          sessionStorage.setItem("kit.loaded_wf", fname);
        } catch (_) { /* ignore */ }
        return true;
      });
      graphInstall = install.catch(() => {}); // A failed load must not prevent retry.
      if (!await install) return false;
      notifyParent("workflow_loaded", { workflowId: activeWorkflowId });
      return true;
    },
    listComfyInputFiles() {
      const a = comfy();
      const nodes = a?.graph?._nodes || a?.graph?.nodes || [];
      const seen = new Set();
      const files = [];
      for (const n of nodes) {
        if (!n || !Array.isArray(n.widgets)) continue;
        const ntype = String(n.type || "");
        for (const w of n.widgets) {
          if (!w) continue;
          if (
            ntype === "LoadImage" ||
            ntype === "LoadAudio" ||
            w.name === "image" ||
            w.name === "audio" ||
            /loadvideo|loadimage|loadaudio/i.test(ntype)
          ) {
            const rawVals = w.options?.values;
            const vals = Array.isArray(rawVals) ? rawVals : (typeof rawVals === "function" ? (rawVals() || []) : []);
            for (const v of vals) {
              const s = String(v || "").trim();
              if (s && !seen.has(s)) {
                seen.add(s);
                files.push(s);
              }
            }
          }
        }
      }
      return files;
    },
    readPromotedInputs(appInputs, { explicitOnly = false } = {}) {
      const a = comfy();
      if (!a || !a.graph) return [];
      const items = Array.isArray(appInputs) ? appInputs : [];
      const result = [];
      const seenKeys = new Set();
      const pushIfValid = (node, w, reqName, lbl) => {
        if (!node || !w) return;
        if (isWidgetSlotLinked(node, w, reqName)) return;
        const key = `${node.id}:${w.name}`;
        if (seenKeys.has(key)) return;
        seenKeys.add(key);
        result.push(classifyWidget(node, w, reqName, lbl));
      };

      for (const spec of items) {
        if (!Array.isArray(spec) || spec.length < 2) continue;
        const [nid, wname, customLbl] = spec;
        const node = findNode(a.graph, nid);
        if (!node) continue;
        const w = findWidget(node, wname);
        if (!w) continue;
        pushIfValid(node, w, wname, customLbl);
      }

      const hasClarityOrSize = result.some((r) =>
        ["width", "height", "megapixels", "resize_type.megapixels", "aspect_ratio", "resolution"].includes(r.requestedName) ||
        ["width", "height", "megapixels", "resize_type.megapixels", "aspect_ratio", "resolution"].includes(r.widgetName) ||
        String(r.widgetName || "").endsWith(".megapixels")
      );

      if (!hasClarityOrSize && !explicitOnly) {
        const nodes = a.graph._nodes || a.graph.nodes || [];
        const resNode = nodes.find((n) => n && n.type === "ResolutionSelector" && Array.isArray(n.widgets));
        if (resNode) {
          pushIfValid(resNode, findWidget(resNode, "aspect_ratio"), "aspect_ratio", "画面比例");
          pushIfValid(resNode, findWidget(resNode, "megapixels"), "megapixels", "画面清晰度");
        } else {
          const mpResizeNode = nodes.find((n) => {
            if (!n || !Array.isArray(n.widgets)) return false;
            if (n.type === "ImageScaleToTotalPixels") return Boolean(findWidget(n, "megapixels"));
            if (n.type === "ResizeImageMaskNode") {
              const modeW = n.widgets[0];
              return (!modeW || String(modeW.value || "").includes("total pixels")) && Boolean(findWidget(n, "resize_type.megapixels"));
            }
            return false;
          });
          if (mpResizeNode) {
            const mpW = findWidget(mpResizeNode, "resize_type.megapixels") || findWidget(mpResizeNode, "megapixels");
            pushIfValid(mpResizeNode, mpW, mpW?.name || "megapixels", "画面清晰度");
          } else {
            const latentNode = nodes.find((n) => n && /Empty.*Latent/i.test(String(n.type || "")) && Array.isArray(n.widgets));
            if (latentNode) {
              pushIfValid(latentNode, findWidget(latentNode, "width"), "width", "图像宽度");
              pushIfValid(latentNode, findWidget(latentNode, "height"), "height", "图像高度");
            }
          }
        }
      }
      return result;
    },
    writeWidgetValue(nodeId, widgetName, newValue, skipRedraw = false) {
      const a = comfy();
      if (!a || !a.graph) return false;
      const node = findNode(a.graph, nodeId);
      if (!node) return false;
      // Tradeoff note: clearing a media slot never mutes the live node here; optional empty slots are muted only
      // for the duration of compileAndSubmit (bypassNodeIds) and restored afterwards, so the Pro graph stays intact.
      const w = findWidget(node, widgetName);
      let wroteAny = false;
      if (w) {
        applyDirectWidgetMutation(a, node, w, newValue);
        wroteAny = true;
      }
      if (node.subgraph || node.innerGraph) {
        const targets = resolveSubgraphTargets(node, widgetName, w?.name);
        for (const tgt of targets) {
          if (tgt.kind === "backing") {
            const coerced = coerceWidgetValue(node, w || tgt.backingW, newValue);
            if (typeof tgt.backingW.setValue === "function") {
              try { tgt.backingW.setValue(coerced); } catch (_) { tgt.backingW.value = coerced; }
            } else {
              tgt.backingW.value = coerced;
            }
            wroteAny = true;
          } else if (tgt.kind === "inner" && tgt.innerNode && tgt.innerW) {
            applyDirectWidgetMutation(a, tgt.innerNode, tgt.innerW, newValue);
            if (!skipRedraw) tgt.sg?.setDirtyCanvas?.(true, true);
            wroteAny = true;
          }
        }
      }
      if (!wroteAny) return false;
      if (!skipRedraw) a.graph.setDirtyCanvas?.(true, true);
      return true;
    },
    async compileAndSubmit(options = {}) {
      const a = comfy();
      if (!a || typeof a.graphToPrompt !== "function") {
        throw new Error("ComfyUI 引擎尚未就绪");
      }
      bindApiEvents();

      const effectiveOverrides = [];
      const postCompileRestores = [];
      if (Array.isArray(options.widgetValues)) {
        for (const item of options.widgetValues) {
          if (!item || item.nodeId == null || !item.widgetName || item.value === undefined) continue;
          bridge.writeWidgetValue(item.nodeId, item.widgetName, item.value);
          effectiveOverrides.push({
            nodeId: item.nodeId,
            widgetName: item.widgetName,
            requestedName: item.requestedName || item.widgetName,
            value: item.value,
          });
          if (item.restoreValue !== undefined && item.restoreValue !== item.value) {
            postCompileRestores.push({
              nodeId: item.nodeId,
              widgetName: item.widgetName,
              value: item.restoreValue,
            });
          }
        }
      }

      const COMFY_MAX_SEED = 1125899906842624; // 2^50 (15-16 digits, matching ComfyUI native seed range)
      const genSeed = (minOpt, maxOpt) => {
        const lo = (typeof minOpt === "number" && Number.isFinite(minOpt) && minOpt >= 0) ? Math.floor(minOpt) : 0;
        let hi = COMFY_MAX_SEED;
        if (typeof maxOpt === "number" && Number.isFinite(maxOpt) && maxOpt > lo) {
          hi = Math.min(COMFY_MAX_SEED, Math.floor(maxOpt));
        }
        const span = Math.max(1, hi - lo);
        if (window.crypto && typeof window.crypto.getRandomValues === "function") {
          const buf = new Uint32Array(2);
          window.crypto.getRandomValues(buf);
          const u53 = (buf[0] & 0x001fffff) * 4294967296 + buf[1];
          return lo + (u53 % span);
        }
        return lo + Math.floor(Math.random() * span);
      };
      const appliedSeeds = [];
      // Increment/decrement belong to ComfyUI's value control. Let it choose
      // before/after queue timing, including its first-queue behavior.
      const sequence = options.sequencedSeed;
      const seedNode = sequence && findNode(a.graph, sequence.nodeId);
      const control = seedNode && findWidget(seedNode, "control_after_generate");
      const seedWidget = seedNode && findWidget(seedNode, sequence.widgetName);
      if (seedWidget) control?.beforeQueued?.();
      if (options.randomizeSeeds !== false && Array.isArray(options.seedTargets)) {
        for (const t of options.seedTargets) {
          const node = findNode(a.graph, t.nodeId);
          const w = node ? findWidget(node, t.widgetName) : null;
          const nextSeed = genSeed(w?.options?.min, w?.options?.max);
          bridge.writeWidgetValue(t.nodeId, t.widgetName, nextSeed);
          appliedSeeds.push({
            nodeId: t.nodeId,
            widgetName: w ? w.name : t.widgetName,
            value: nextSeed,
          });
          effectiveOverrides.push({
            nodeId: t.nodeId,
            widgetName: w ? w.name : t.widgetName,
            requestedName: t.widgetName,
            value: nextSeed,
          });
        }
      }

      const extraEnhancerSeeds = [];
      const shouldRandomizeEnhancer =
        !options.disableEnhancer &&
        (options.randomizeEnhancerSeed !== undefined
          ? Boolean(options.randomizeEnhancerSeed)
          : options.randomizeSeeds !== false);
      if (shouldRandomizeEnhancer) {
        const overriddenFlatKeys = new Set();
        for (const ov of effectiveOverrides) {
          if (!ov || ov.nodeId == null || !ov.widgetName) continue;
          overriddenFlatKeys.add(`${ov.nodeId}:${ov.widgetName}`);
          if (ov.requestedName) overriddenFlatKeys.add(`${ov.nodeId}:${ov.requestedName}`);
          const topNode = findNode(a.graph, ov.nodeId);
          if (topNode && (topNode.subgraph || topNode.innerGraph)) {
            const topW = findWidget(topNode, ov.widgetName);
            const subTargets = resolveSubgraphTargets(topNode, ov.requestedName || ov.widgetName, topW?.name);
            for (const tgt of subTargets) {
              if (tgt.kind === "inner" && tgt.flatNodeId) {
                if (tgt.innerFieldName) overriddenFlatKeys.add(`${tgt.flatNodeId}:${tgt.innerFieldName}`);
                if (tgt.innerW?.name) overriddenFlatKeys.add(`${tgt.flatNodeId}:${tgt.innerW.name}`);
              }
            }
          }
        }
        const scanTextGenNodes = (graphObj, prefix = "") => {
          const gNodes = graphObj?._nodes || graphObj?.nodes || [];
          for (const gn of gNodes) {
            if (!gn) continue;
            const gType = String(gn.type || gn.comfyClass || "");
            const flatId = prefix ? `${prefix}:${gn.id}` : String(gn.id);
            if (/^TextGenerate/i.test(gType)) {
              const sw = findWidget(gn, "sampling_mode.seed") || findWidget(gn, "seed");
              if (
                sw &&
                !isWidgetSlotLinked(gn, sw, sw.name) &&
                !overriddenFlatKeys.has(`${flatId}:${sw.name}`)
              ) {
                const tgSeed = genSeed(1, COMFY_MAX_SEED);
                applyDirectWidgetMutation(a, gn, sw, tgSeed);
                extraEnhancerSeeds.push({ flatId, key: sw.name, value: tgSeed });
              }
            }
            const innerSg = gn.subgraph || gn.innerGraph;
            if (innerSg) scanTextGenNodes(innerSg, flatId);
          }
        };
        scanTextGenNodes(a.graph, "");
      }

      const bypassNodeIds = Array.isArray(options.bypassNodeIds) ? options.bypassNodeIds : [];
      const mutedRestores = [];
      for (const bId of bypassNodeIds) {
        const bNode = findNode(a.graph, bId);
        if (bNode && bNode.mode !== 2) {
          mutedRestores.push({ node: bNode, prevMode: bNode.mode ?? 0 });
          bNode.mode = 2;
        }
      }

      let compiled;
      try {
        compiled = await a.graphToPrompt();
      } finally {
        for (const m of mutedRestores) {
          m.node.mode = m.prevMode;
        }
        if (!options.isCurrentWorkflow || options.isCurrentWorkflow()) {
          for (const r of postCompileRestores) {
            bridge.writeWidgetValue(r.nodeId, r.widgetName, r.value);
          }
        }
      }
      if (options.isCurrentWorkflow && !options.isCurrentWorkflow()) {
        throw new Error("已切换工作流，未提交本次生成。");
      }
      enforceOverridesOnCompiledOutput(a.graph, compiled?.output, effectiveOverrides);
      pruneBypassedSourceNodes(compiled?.output, bypassNodeIds, a.graph);
      stripOrphanedNullClassNodes(compiled?.output);
      const motion = compiled?.output?.["9102"];
      if (motion?.class_type === "KitH3MotionPrompt") {
        // Only Easy owns the first clip's prompt. Keep the native editor's
        // timeline and any previously compiled prompt untouched.
        compiled = { ...compiled, output: { ...compiled.output,
          "9102": { ...motion, inputs: { ...motion.inputs, studio_submit: true } },
        } };
      }
      if (compiled?.output && extraEnhancerSeeds.length > 0) {
        for (const es of extraEnhancerSeeds) {
          const ent = compiled.output[es.flatId];
          if (ent && ent.inputs && typeof ent.inputs === "object") {
            if (es.key in ent.inputs && !Array.isArray(ent.inputs[es.key])) {
              ent.inputs[es.key] = es.value;
            } else if (ent.inputs.sampling_mode && typeof ent.inputs.sampling_mode === "object" && !Array.isArray(ent.inputs.sampling_mode.seed)) {
              ent.inputs.sampling_mode.seed = es.value;
            }
          }
        }
      }

      const api = comfyApi();
      const body = {
        // The parent event stream's id has no ComfyUI socket. Use only the
        // identity that the native editor actually supplied on /ws.
        client_id: api?.clientId || window.name || undefined,
        workflow_id: activeWorkflowId || undefined,
        disable_enhancer: Boolean(options.disableEnhancer) || undefined,
        prompt: compiled.output,
        extra_data: {
          extra_pnginfo: { workflow: compiled.workflow },
        },
      };
      const resp = await fetch("/prompt", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const msg = data?.error?.message || data?.message || (typeof data?.error === "string" ? data.error : "") || `提交失败 (${resp.status})`;
        throw new Error(msg);
      }
      if (seedWidget && options.isCurrentWorkflow?.()) {
        if (control?.beforeQueued || control?.afterQueued) {
          control.afterQueued?.();
        } else {
          // Legacy frontends without queue hooks still advance after success.
          const step = seedWidget.options?.step2 || 1;
          const next = Number(seedWidget.value) + (sequence.mode === "increment" ? step : -step);
          const max = Math.min(Number.MAX_SAFE_INTEGER, seedWidget.options?.max ?? Number.MAX_SAFE_INTEGER);
          bridge.writeWidgetValue(seedNode.id, sequence.widgetName, Math.min(max, Math.max(seedWidget.options?.min ?? 0, next)));
        }
        appliedSeeds.push({ nodeId: seedNode.id, widgetName: sequence.widgetName, value: seedWidget.value });
      }
      return { ...data, applied_seeds: appliedSeeds, compiled_prompt: compiled?.output || null };
    },
  };

  window.__kitBridge = bridge;
  bindApiEvents();

  // When the browser comes back online a half-open socket can still look
  // connected. Let ComfyUI recreate it without changing the graph or job.
  function resumeConnection() {
    bindApiEvents();
    const api = comfyApi();
    if (api?.socket?.readyState === 1 && typeof api.reconnectSocket === "function") {
      Promise.resolve(api.reconnectSocket()).catch(() => {}); // Native close handling still retries.
    }
  }
  window.addEventListener?.("online", resumeConnection);
  window.addEventListener?.("pageshow", e => { if (e.persisted) resumeConnection(); });

  let canvasEpoch = 0;
  let nextLoadContext = null;

  function wipeGraphOnly(a) {
    if (typeof a?.graph?.clear === "function") {
      a.graph.clear();
    } else if (a?.graph) {
      if (Array.isArray(a.graph._nodes)) a.graph._nodes.length = 0;
      if (Array.isArray(a.graph.nodes)) a.graph.nodes.length = 0;
      if (a.graph._nodes_by_id && typeof a.graph._nodes_by_id === "object") {
        for (const k of Object.keys(a.graph._nodes_by_id)) delete a.graph._nodes_by_id[k];
      }
      if (Array.isArray(a.graph.links)) a.graph.links.length = 0;
      else if (a.graph.links && typeof a.graph.links === "object") {
        if (typeof a.graph.links.clear === "function") a.graph.links.clear();
        else for (const k of Object.keys(a.graph.links)) delete a.graph.links[k];
      }
      if (a.graph._links && typeof a.graph._links.clear === "function") a.graph._links.clear();
      if (a.graph.extra && typeof a.graph.extra === "object") a.graph.extra = {};
    }
    a?.graph?.setDirtyCanvas?.(true, true);
  }

  function ensureWrappedLoadGraph(a) {
    if (a && typeof a.loadGraphData === "function" && !a.__kitWrappedLoadGraph) {
      const origLoad = a.loadGraphData.bind(a);
      a.__kitWrappedLoadGraph = true;
      a.loadGraphData = async function (...args) {
        // Consume `nextLoadContext` synchronously on entry so concurrent manual Pro loads
        // never inherit an earlier awaiting internal load's epoch.
        const ctx = nextLoadContext;
        nextLoadContext = null;
        const epochBefore = canvasEpoch;
        const wfArg = args[3];
        const rawName = typeof wfArg === "string"
          ? wfArg
          : (wfArg && typeof wfArg === "object"
            ? String(wfArg.filename || wfArg.path || wfArg.key || "")
            : "");
        // Wait for native widgets to be installed before the parent reads them.
        const installedId = args[0]?.extra?.kit_hy15 || "";
        const result = await origLoad(...args);
        const stale = ctx ? !ctx.isCurrent() : epochBefore !== canvasEpoch;
        if (stale) {
          if ((ctx ? ctx.epoch !== canvasEpoch : epochBefore !== canvasEpoch) && !activeWorkflowId) {
            wipeGraphOnly(a);
          }
          return result;
        }
        activeHy15Id = installedId;
        trackH3Graph(a, args[0]);
        if (rawName.trim()) {
          const baseId = rawName.trim().replace(/^.*[/\\]/, "").replace(/\.json$/i, "");
          if (baseId && (baseId !== activeWorkflowId || baseId.startsWith("hy15-"))) {
            activeWorkflowId = baseId;
            notifyParent("graph_workflow_opened", { workflowId: baseId });
          }
        }
        return result;
      };
    }
  }

  async function openDefault() {
    if (defaultOpened) return;
    const a = comfy();
    if (!a?.loadGraphData || !a?.graph || !a?.canvas) {
      setTimeout(openDefault, 400);
      return;
    }
    bindApiEvents();
    ensureWrappedLoadGraph(a);
    defaultOpened = true;
    const bootEpoch = canvasEpoch;
    try {
      // A reload may have missed the native socket's first progress_state.
      const sid = comfyApi()?.clientId || window.name;
      const headers = /^kit-ws-[a-f0-9]{32}$/.test(sid) ? { "X-Kit-Progress": sid } : {};
      const info = await (await fetch("/kit/info", { cache: "no-store", headers })).json();
      if (bootEpoch === canvasEpoch && info?.default_workflow) {
        const wfId = String(info.default_workflow).replace(/\.json$/i, "");
        let wf = await fetchWorkflowJson(info.default_workflow);
        if (!wf && bootEpoch === canvasEpoch) {
          for (const fallbackUrl of ["/kit/workflow", "/default_workflow"]) {
            try {
              const r = await fetch(fallbackUrl, { cache: "no-store" });
              if (r.ok) {
                wf = await r.json();
                break;
              }
            } catch (_) { /* ignore */ }
          }
        }
        if (wf && bootEpoch === canvasEpoch) {
          await waitForFrontendNodesReady(a, wf);
          if (bootEpoch === canvasEpoch) wf = sanitizeWorkflowJson(wf);
        }
        if (bootEpoch === canvasEpoch && wf) {
          const install = graphInstall.then(async () => {
            if (bootEpoch !== canvasEpoch || activeWorkflowId) return false;
            const alreadyLoadedByKitJs =
              window.__kitLoadedWf === info.default_workflow &&
              hasCleanLoadedGraph(a.graph, wf);
            if (!alreadyLoadedByKitJs) {
              nextLoadContext = { epoch: bootEpoch, isCurrent: () => bootEpoch === canvasEpoch && !activeWorkflowId };
              try {
                await a.loadGraphData(wf, true, true, info.default_workflow);
              } finally {
                nextLoadContext = null;
              }
              if (bootEpoch !== canvasEpoch) {
                if (!activeWorkflowId) wipeGraphOnly(a);
                return false;
              }
              window.__kitLoadedWf = info.default_workflow;
              try {
                sessionStorage.setItem("kit.loaded_wf", info.default_workflow);
              } catch (_) { /* ignore */ }
            } else {
              window.__kitLoadedWf = info.default_workflow;
            }
            activeWorkflowId = wfId;
            activeHy15Id = wf?.extra?.kit_hy15 || "";
            trackH3Graph(a, wf);
            return true;
          });
          graphInstall = install.catch(() => {});
          await install;
        }
      }
    } catch (e) {
      console.warn("[kit] default workflow", e);
    }
    workflowReady = true;
    ensureWrappedLoadGraph(a);
    notifyParent("bridge_ready", { workflowId: activeWorkflowId });
  }

  setTimeout(openDefault, 800);
})();
