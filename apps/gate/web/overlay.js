// comfy-colab-kit headless bridge — injected by comfy-gate into ComfyUI's index.html.
// No floating bottom-right pill is mounted (all session controls live in the parent gate header).
// Exposes window.__kitBridge so same-origin Easy Mode can load workflows, inspect/update live
// ComfyUI widgets, and compile prompts natively via app.graphToPrompt() across any ComfyUI commit.
(() => {
  const comfy = () => window.app || window.comfyAPI?.app?.app;
  const comfyApi = () => window.api || window.comfyAPI?.api?.api || comfy()?.api;

  let activeWorkflowId = "";
  let defaultOpened = false;
  let apiBound = false;
  let currentExecNodeId = "";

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
    for (const pid of parts) {
      if (!curGraph) break;
      found = findNode(curGraph, pid);
      if (!found) break;
      curGraph = found.subgraph || found.innerGraph || null;
    }
    return found || findNode(g, parts[0]);
  }

  function describeNodeStage(rawNodeId) {
    if (!rawNodeId) return null;
    const node = resolveNodeAnyDepth(rawNodeId);
    const ntype = String(node?.type || node?.comfyClass || "");
    const ntitle = String(node?.title || "");
    const sig = `${ntype} ${ntitle}`.toLowerCase();
    let stageKind = "running";
    if (/textgenerate|qwen3\.?5|prompt.*enhanc|pe_|refine|thinking/.test(sig)) {
      stageKind = "prompt_llm";
    } else if (/cliptextencode|textencode/.test(sig)) {
      stageKind = "text_encode";
    } else if (/ksampler|sampler/.test(sig)) {
      stageKind = "sampler";
    } else if (/vaedecode/.test(sig)) {
      stageKind = "vae_decode";
    } else if (/vaeencode/.test(sig)) {
      stageKind = "vae_encode";
    } else if (/resize|imagescale/.test(sig)) {
      stageKind = "resize";
    } else if (/loader|checkpoint|unet|cliploader|vaeloader/.test(sig)) {
      stageKind = "model_load";
    } else if (/saveimage|savevideo|vhs_videocombine|preview/.test(sig)) {
      stageKind = "save";
    }
    return { nodeId: String(rawNodeId), nodeType: ntype, nodeTitle: ntitle, stageKind };
  }

  function bindApiEvents() {
    if (apiBound) return;
    const api = comfyApi();
    if (!api || typeof api.addEventListener !== "function") return;
    apiBound = true;
    for (const evName of ["progress", "progress_state", "executing", "executed", "execution_start", "execution_error", "status"]) {
      api.addEventListener(evName, (ev) => {
        const detail = ev?.detail ?? null;
        if (evName === "executing") {
          const nid = typeof detail === "object" && detail !== null ? (detail.node ?? detail.display_node ?? "") : (detail ?? "");
          currentExecNodeId = nid ? String(nid) : "";
          notifyParent("comfy_event", {
            event: "executing",
            data: { raw: detail, stage: describeNodeStage(currentExecNodeId) },
          });
          return;
        }
        if (evName === "progress" && detail) {
          const nid = detail.node || detail.display_node || currentExecNodeId || "";
          if (nid) currentExecNodeId = String(nid);
          notifyParent("comfy_event", {
            event: "progress",
            data: { ...detail, stage: describeNodeStage(currentExecNodeId) },
          });
          return;
        }
        if (evName === "progress_state" && detail && detail.nodes && typeof detail.nodes === "object") {
          const entries = Object.values(detail.nodes);
          const totalNodes = entries.length;
          let doneNodes = 0;
          let runningEntry = null;
          for (const ent of entries) {
            if (!ent) continue;
            if (ent.state === "finished") doneNodes += 1;
            else if (ent.state === "running") runningEntry = ent;
          }
          let activeFrac = 0;
          let stageInfo = null;
          if (runningEntry) {
            const nid = runningEntry.display_node_id || runningEntry.node_id || currentExecNodeId || "";
            if (nid) currentExecNodeId = String(nid);
            stageInfo = describeNodeStage(currentExecNodeId);
            if (runningEntry.max > 0) activeFrac = Math.min(1, Math.max(0, (runningEntry.value || 0) / runningEntry.max));
          }
          const overallPct = totalNodes > 0 ? Math.min(100, Math.round(((doneNodes + activeFrac) / totalNodes) * 100)) : null;
          notifyParent("comfy_event", {
            event: "progress_state",
            data: {
              overallPct,
              doneNodes,
              totalNodes,
              value: runningEntry?.value ?? null,
              max: runningEntry?.max ?? null,
              stage: stageInfo,
            },
          });
          return;
        }
        notifyParent("comfy_event", { event: evName, data: detail });
      });
    }
    api.addEventListener("b_preview", (ev) => {
      const blob = ev?.detail;
      if (blob instanceof Blob) {
        notifyParent("comfy_preview_blob", {
          blob,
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
      widgetName === "image" ||
      ntype === "LoadImage" ||
      (widgetName === "file" && /video|audio|image/i.test(ntype + " " + (customLabel || "")))
    ) {
      kind = /video/i.test(ntype + " " + (customLabel || "")) ? "video" : "image";
    } else if (typeof val === "boolean" || wtype === "toggle" || widgetName === "switch") {
      kind = "boolean";
    } else if (Array.isArray(comboValues) && kind !== "image" && kind !== "video") {
      kind = "combo";
    } else if (
      typeof val === "number" ||
      wtype === "number" ||
      String(widgetName).endsWith(".megapixels") ||
      ["width", "height", "seed", "noise_seed", "steps", "denoise", "cfg", "megapixels", "resolution", "length", "batch_size", "strength", "fps", "frame_rate"].includes(widgetName)
    ) {
      kind = (widgetName === "seed" || widgetName === "noise_seed") ? "seed" : "number";
    } else if (wtype === "customtext" || ["prompt", "text", "replace", "value"].includes(widgetName)) {
      kind = "multiline";
    }

    const rawLabel = customLabel || w?.label || widgetName;
    const cleanLabel = String(rawLabel)
      .replace(/^正向提示词\s*(\([^)]*\))?$/i, "提示词")
      .replace(/^负面提示词\s*(\([^)]*\))?$/i, "反向提示词");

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
        step: typeof opts.step === "number" ? opts.step : undefined,
        precision: typeof opts.precision === "number" ? opts.precision : undefined,
      },
    };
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

  const bridge = {
    isReady() {
      const a = comfy();
      bindApiEvents();
      return Boolean(a && typeof a.loadGraphData === "function" && a.graph && typeof a.graphToPrompt === "function");
    },
    getActiveWorkflowId() {
      return activeWorkflowId;
    },
    async setProGraphMode() {
      await setLinearMode(false);
    },
    async loadWorkflow(wfId) {
      const a = comfy();
      if (!a || !a.loadGraphData) throw new Error("ComfyUI 引擎尚未初始化完成");
      bindApiEvents();
      const wf = await fetchWorkflowJson(wfId);
      if (!wf) throw new Error(`未找到工作流文件: ${wfId}`);
      const fname = wfId.endsWith(".json") ? wfId : `${wfId}.json`;
      await a.loadGraphData(wf, true, true, fname);
      activeWorkflowId = wfId.replace(/\.json$/i, "");
      sessionStorage.setItem("kit.loaded_wf", fname);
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
          if (ntype === "LoadImage" || w.name === "image" || /loadvideo|loadimage/i.test(ntype)) {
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
    readPromotedInputs(appInputs) {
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

      if (!hasClarityOrSize) {
        const nodes = a.graph._nodes || a.graph.nodes || [];
        const resNode = nodes.find((n) => n && n.type === "ResolutionSelector" && Array.isArray(n.widgets));
        if (resNode) {
          pushIfValid(resNode, findWidget(resNode, "aspect_ratio"), "aspect_ratio", "画幅比例");
          pushIfValid(resNode, findWidget(resNode, "megapixels"), "megapixels", "画面清晰度 (百万像素 MP)");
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
            pushIfValid(mpResizeNode, mpW, mpW?.name || "megapixels", "画面清晰度 (百万像素 MP)");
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
    writeWidgetValue(nodeId, widgetName, newValue) {
      const a = comfy();
      if (!a || !a.graph) return false;
      const node = findNode(a.graph, nodeId);
      if (!node) return false;
      const w = findWidget(node, widgetName);
      if (!w) return false;
      w.value = newValue;
      if (typeof w.callback === "function") {
        try { w.callback(newValue, a.canvas, node); } catch (_) { /* ignore */ }
      }
      if (Array.isArray(node.widgets_values)) {
        const idx = node.widgets.indexOf(w);
        if (idx >= 0 && idx < node.widgets_values.length) {
          node.widgets_values[idx] = newValue;
        }
      }
      a.graph.setDirtyCanvas?.(true, true);
      return true;
    },
    async compileAndSubmit(options = {}) {
      const a = comfy();
      if (!a || typeof a.graphToPrompt !== "function") {
        throw new Error("ComfyUI 引擎尚未就绪");
      }
      bindApiEvents();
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
        }
      }
      const compiled = await a.graphToPrompt();
      const api = comfyApi();
      const body = {
        client_id: api?.clientId || sessionStorage.getItem("kit.client_id") || undefined,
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
      return { ...data, applied_seeds: appliedSeeds };
    },
  };

  window.__kitBridge = bridge;

  async function openDefault() {
    if (defaultOpened) return;
    const a = comfy();
    if (!a?.loadGraphData || !a?.graph || !a?.canvas) {
      setTimeout(openDefault, 400);
      return;
    }
    bindApiEvents();
    defaultOpened = true;
    try {
      const info = await (await fetch("/kit/info", { cache: "no-store" })).json();
      if (info?.default_workflow) {
        const wfId = String(info.default_workflow).replace(/\.json$/i, "");
        if (sessionStorage.getItem("kit.loaded_wf") !== info.default_workflow) {
          let res = await fetch("/kit/workflow", { cache: "no-store" });
          if (!res.ok) res = await fetch("/kit/workflows/" + encodeURIComponent(info.default_workflow), { cache: "no-store" });
          if (!res.ok) res = await fetch("/default_workflow", { cache: "no-store" });
          if (!res.ok) res = await fetch("/api/userdata/workflows/" + encodeURIComponent(info.default_workflow), { cache: "no-store" });
          if (res.ok) {
            const wf = await res.json();
            await a.loadGraphData(wf, true, true, info.default_workflow);
            sessionStorage.setItem("kit.loaded_wf", info.default_workflow);
          }
        }
        activeWorkflowId = wfId;
      }
    } catch (e) {
      console.warn("[kit] default workflow", e);
    }
    notifyParent("bridge_ready", { workflowId: activeWorkflowId });
  }

  setTimeout(openDefault, 800);
})();
