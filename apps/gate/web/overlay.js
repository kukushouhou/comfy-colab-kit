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

  function notifyParent(type, detail) {
    try {
      if (window.self !== window.top && window.parent) {
        window.parent.postMessage({ source: "kit-comfy-bridge", type, detail }, window.location.origin);
      }
    } catch (_) { /* ignore */ }
  }

  function bindApiEvents() {
    if (apiBound) return;
    const api = comfyApi();
    if (!api || typeof api.addEventListener !== "function") return;
    apiBound = true;
    for (const evName of ["progress", "executing", "executed", "execution_start", "execution_error", "status"]) {
      api.addEventListener(evName, (ev) => {
        notifyParent("comfy_event", { event: evName, data: ev?.detail ?? null });
      });
    }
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
    return null;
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
    } else if (typeof val === "number" || wtype === "number" || ["width", "height", "seed", "noise_seed", "steps", "denoise", "cfg", "megapixels", "length", "batch_size", "strength", "fps", "frame_rate"].includes(widgetName)) {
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
    readPromotedInputs(appInputs) {
      const a = comfy();
      if (!a || !a.graph) return [];
      const items = Array.isArray(appInputs) ? appInputs : [];
      const result = [];
      for (const spec of items) {
        if (!Array.isArray(spec) || spec.length < 2) continue;
        const [nid, wname, customLbl] = spec;
        const node = findNode(a.graph, nid);
        if (!node) continue;
        const w = findWidget(node, wname);
        if (!w) continue;
        result.push(classifyWidget(node, w, wname, customLbl));
      }
      // Also surface ResolutionSelector if present on the graph and linked to width/height
      const hasResNode = items.some((s) => {
        const n = findNode(a.graph, s[0]);
        return n && n.type === "ResolutionSelector";
      });
      if (!hasResNode) {
        const nodes = a.graph._nodes || a.graph.nodes || [];
        const resNode = nodes.find((n) => n && n.type === "ResolutionSelector" && Array.isArray(n.widgets));
        if (resNode) {
          for (const rwName of ["aspect_ratio", "megapixels"]) {
            const rw = findWidget(resNode, rwName);
            if (rw) {
              result.push(classifyWidget(
                resNode,
                rw,
                rwName,
                rwName === "aspect_ratio" ? "画幅比例" : "画面像素规模 (MP)"
              ));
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
      if (options.randomizeSeeds !== false && Array.isArray(options.seedTargets)) {
        for (const t of options.seedTargets) {
          const nextSeed = Math.floor(Math.random() * 4294967294) + 1;
          bridge.writeWidgetValue(t.nodeId, t.widgetName, nextSeed);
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
      return data;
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
