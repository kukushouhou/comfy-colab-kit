# Profiles & Model Configurations

A profile is a self-contained directory with a `profile.yaml`, a `README.md`, and a `workflows/` directory. The gate dynamically loads every profile declared in `PROFILES` (comma-separated); the Wake card lets viewers select their desired model setup, with `DEFAULT_PROFILE` preselected.

JSON Schema validation specification: [`packages/schemas/profile.schema.json`](../packages/schemas/profile.schema.json).

---

## 1. Built-in Community Profiles

| Profile | Default App Workflow | Download Size | Architecture Highlights |
|---|---|---|---|
| [`moss-image`](../profiles/examples/moss-image/) *(Primary)* | `matlowai-presets` | ~25 GB core / ~57 GB full | SFT bf16 + DeBand LoRAs default, 4-step turbo graphs, official quality/layout; DeBand int8 merged, split-qkv rapid, chinoll edit (opt-in). Shared base / text encoder / VAE |
| [`flux-klein`](../profiles/examples/flux-klein/) | `flux2-klein-t2i` | ~15.4 GB core / ~27.6 GB | FLUX.2 Klein 4B Distilled (4-step Apache-2.0) & Base (20-step) T2I + `ReferenceLatent` instruction image editing, plus FLUX.1 Schnell fp8 (optional) |
| [`wan-ltx-video`](../profiles/examples/wan-ltx-video/) | `wan22-ti2v-5b` | ~16.9 GB core / ~19.8 GB | Wan 2.2 5B Text/Image-to-Video (TI2V) and Wan 2.1 1.3B T2V (`prefetch: true`) |
| [`ltx-video`](../profiles/examples/ltx-video/) | `ltx23-t2v` | ~40.0 GB core (FP8) / ~69.8 GB (BF16) | Lightricks LTX-2.3 22B native audio-video (T2V, I2V, optional FLF2V & IA2V audio-driven) + distilled LoRA + 2x spatial upscaler + Gemma 3 12B (`heretic` & `bf16` variants), plus optional LTX-Video 2B lightweight silent workflows |
| [`ltx25-video`](../profiles/examples/ltx25-video/) | `ltx25-t2v` | ~41.8 GB core (INT8) / ~39.2 GB (NVFP4) / ~71.1 GB (BF16) | Lightricks LTX-2.5 22B native audio-video + Gemma 4 12B encoder + 2x spatial upscaler (T2V, I2V, FLF2V; `heretic` uncensored INT8, `nvfp4` G4, and `bf16` full-precision variants) |
| [`hunyuan-video`](../profiles/examples/hunyuan-video/) | `hy15-720p-t2v` | ~27.0 GB core (FP16) / ~19.3 GB (FP8) | HunyuanVideo 1.5 8.3B with 480p previews and 720p fast and fine modes for text-to-video and first-frame image-to-video. The default workflow retains automatic L4 fallback and the `hunyuan-video-fp8` variant. |
| [`sd-latest`](../profiles/examples/sd-latest/) | `sd35-large` | ~15 GB core / ~22 GB | SD 3.5 Large fp8, TurboX 8-step acceleration, SD 3.5 Medium turbo (gated, optional) |
| [`qwen-image`](../profiles/examples/qwen-image/) | `qwen21-turbo-t2i` | ~27 GB core / ~43 GB | Qwen-Image 2.1 Turbo T2I, full text-to-image, and Turbo / full image editing; optional shelf: W4A8 enhancer/encoder builds & BF16 encoder (alias-switchable) |
| [`minimax-h3-image`](../profiles/examples/minimax-h3-image/) | `h3-t2i` | ~44.9 GB for both default workflows | Text-to-image generation and multi-reference editing share the same weights. W4A8 presets load a 9B prompt enhancer at startup. Higher-memory presets load 27B. Heretic editions use the matching Heretic enhancer. |
| [`minimax-h3-video`](../profiles/examples/minimax-h3-video/) | `h3-r2v` | ~42.98 GB core (~34.61 GB on L4), ~49.11 GB with ControlNet on A100 | Seven workflows cover subject references, first-frame generation, text-to-video, new shots from a still frame (`h3-extend`), video continuation (`h3-continue`), motion reference (`h3-extender-latent`) and ControlNet. The optional prompt enhancer shares the matching image weights and downloads separately on request. W4A8 and L4 use 9B, other tiers use 27B. |
| [`longcat-avatar`](../profiles/examples/longcat-avatar/) | `longcat-avatar-16` | ~21.90 GB core | Meituan LongCat-Video-Avatar 1.6 (13.6B INT8 ConvRot DiT + 8-step DMD/OPSD dual LoRAs + Whisper-large-v3 + Kim_Vocal_2) audio-driven talking-head & digital-human video (`A100` 80G `--high-mem` → `G4` 96G → `L4` 24G auto-fallback with 4-block async streaming prefetch) |

### HunyuanVideo 1.5 modes

Both profiles expose the same modes. Replace `<task>` with `t2v` for text or `i2v` for a first frame.
The default clip is 121 frames at 24 fps. All modes use Euler sampling with the simple scheduler.

| Workflow | Default size | Steps | CFG | Shift | Weights and acceleration |
|---|---|---:|---:|---:|---|
| `hy15-480p-t2v-fast` | 848 × 480 | 4 | 1 | 5 | FP8 CFG-distilled model and LightX2V LoRA |
| `hy15-480p-i2v-fast` | 848 × 480 | 8 | 1 | 7 | FP8 step-distilled model |
| `hy15-720p-<task>-fast` | 1280 × 720 | 20 | 6 | 7 | FP16 with caching |
| `hy15-720p-<task>-fine` | 1280 × 720 | 50 | 6 | 9 for text, 7 for a first frame | FP16 without caching |
| `hy15-720p-<task>-lora` | 1280 × 720 | 4 | 1 | 5 | Experimental FP16 and LightX2V LoRA, opt-in only |

The three LoRA workflows fetch their [community graphs](https://github.com/kyuz0/amd-strix-halo-comfyui-toolboxes/tree/7e77f04c2926153fdb7265752192a1029503149f/workflows) by URL on request.
Both experimental HD graphs specify the 480p text-to-video LoRA. HD quality and compatibility need separate GPU verification.
Choosing 720p fast or fine keeps the FP16 model even on an L4. Allow enough memory and disk space for it.
These two modes share the same weights for a given task. A plain wake downloads only the original default model, two text encoders and VAE. Image-to-video also needs SigCLIP.

The original `hy15-720p-t2v` and `hy15-720p-i2v` IDs keep their previous model selection.
On FP16 they use 20 steps at CFG 6 without caching. On L4 or with `hunyuan-video-fp8` they use 50 steps at CFG 1 with the distilled checkpoint, at 480p for text and 720p for a first frame.
The negative prompt is hidden whenever CFG is 1.

---

## 2. Workflow Policy & Licensing Rules

1. **Never author original workflows**: Only community-published or official workflows are used, preserved in their authentic state.
2. **Vendor only with permissive OSI licenses**: If a workflow is Apache-2.0 or MIT, place the JSON file in `workflows/`, reference it via `file:`, and record `upstream_url` + `upstream_sha256`.
3. **Reference by URL otherwise**: If a workflow lacks a license, has GPL dependencies, or is from a gated repo, reference it via `url:`; it is downloaded directly from the author during Colab setup.
4. **Weights are strictly URL-only**: Model checkpoints and LoRAs are never stored in git. They are fetched on-demand using public URLs (`hf://owner/repo[@rev]/path` or `https://`), verified by SHA-256.

---

## 3. Weight Sharing via `model_aliases`

Different community workflows frequently reference identical model checkpoints under disparate filenames (for example, one workflow loads `moss_image_sft_int8_convrot.safetensors`, while an official template references `moss_image_sft_bf16.safetensors`).

To prevent wasting network bandwidth and disk space downloading duplicate weights, Comfy Colab Kit uses in-memory JSON widget rewriting via `model_aliases`:

```yaml
model_aliases:
  moss_image_sft_int8_convrot.safetensors: sft-bf16
  qwen3.5_9b_w4a8_gptq.safetensors: te-int8
  flux2-vae_small.safetensors: vae
```

```
Community Workflow JSON ──► setup.py parses all loader nodes ──► Matches "moss_image_sft_int8_convrot.safetensors"
                                                                         │
                                                                         ▼
                                                       Rewrites loader widget to use:
                                                       "moss_image_sft_bf16.safetensors" (sft-bf16)
```

- Upstream workflow files remain completely unmodified in git.
- During Colab bootstrap (`packages/colab/setup.py`), the loader widget values in node graphs and subgraph definitions are dynamically rewritten to reference the shared local model file.
- Result: You download the high-precision base weights once, and all compatible community workflows share them seamlessly.

### Multi-GPU Fallback & Per-GPU Overrides (`fallback_accelerators`, `high_mem`, `model_aliases_by_gpu`, `overrides_by_gpu`)

Profiles can declare resilient multi-GPU allocation, tier-specific weight substitution, and per-GPU workflow widget overrides:

```yaml
accelerator: A100
high_mem: true
fallback_accelerators: [G4, L4]
model_aliases_by_gpu:
  L4:
    Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors: dit-triprism-tiny
    minimax_h3_video_vae_fp16.safetensors: video-vae-int8
workflows:
  - id: h3-r2v
    overrides_by_gpu:
      L4: [{node: 115, widget_index: 1, value: 0.4}]
      A100: [{node: 115, widget_index: 1, value: 0.8}]
      G4: [{node: 115, widget_index: 1, value: 0.9}]
```

- **`fallback_accelerators`**: Ordered fallback GPU tiers (`L4`, `A100`, `G4`, `T4`, `H100`). When Colab returns `503` or capacity errors, `comfy-gate` reconciles active sessions, retries with jittered backoff, and falls back down the chain (overridable per wake via `POST /_gate/wake` `accelerator`).
- **`high_mem`**: Boolean (default `false`); passes `--high-mem` to `colab new` for `A100` (80 GB VRAM, `2,039 GB/s`, `~7.2 CU/h`), `T4`, or `CPU` and enables `high_mem`-aware CU accounting.
- **Model `gated`**: Boolean (default `false`) on items in `models:`; marks Hugging Face repositories that require accepting an upstream license agreement and configuring `HF_TOKEN_FILE`. When `gated: true`, HTTP `401`/`403` responses fail fast with explicit license-acceptance guidance instead of falling back to anonymous public-repo probing or transient `403` retries.
- **`model_aliases_by_gpu`**: Maps GPU tier → `{upstream_filename: model_id}` (merged over `model_aliases` inside `build_plan(..., actual_accelerator=...)` once allocation succeeds), so a 24 GB `L4` fallback downloads only its compatible smaller checkpoint (`core: true`) instead of an 80 GB/96 GB tier model.
- **Workflow `fixed_models`** defaults to `false`. Set it to `true` when a workflow requires specific weights on every GPU. Its declared model dependencies bypass variant `models_map` substitutions and GPU overrides. Its loader filenames bypass profile-wide aliases. Per-workflow widget overrides still apply.
- **Workflow `overrides_by_gpu`**: Optional per-workflow map of GPU tier → `[{node, widget_index, value}]`, merged over `overrides` inside `build_plan(..., actual_accelerator=...)` (matching keys `(node, widget_index)` overwrite base overrides). Ideal for scaling default `megapixels` or step counts automatically based on the GPU actually allocated.
- **First-class Precision & Edition Tiers (`variants`), Creator Badge (`vendor`), Hugging Face Publish Date (`release_date`) & Optional Style Tags (`tags`)**: A single `profile.yaml` can declare a `variants:` list of derived profiles (e.g. `INT8`, `NVFP4`, `BF16`, or `Heretic` uncensored editions) that share the base directory's workflows and model catalog while swapping weights via `models_map`. `load_all()` expands every variant into a first-class selectable profile sharing the same `family`, automatically populating the two-level cascading model selector on the Wake page, per-GPU queue picker, and Background Upgrade modal without duplicating workflow JSON files. Profiles (and individual variants, which inherit the base value by default) may also set an optional `vendor:` string (e.g. `MiniMax`, `Black Forest Labs`, `阿里巴巴 · 通义`) shown in the cascading selector header, an optional `release_date:` (`YYYY-MM-DD`, accepting quoted ISO strings or unquoted YAML dates to record the initial publish date of the primary backbone weight repository uploaded on Hugging Face — rendered as the family's earliest `YYYY-MM` on Level 1, full `YYYY-MM-DD` on each Level 2 tier card and the sleeping Wake card summary line with a green fresh highlight for releases within 30 days, sortable via the `默认 / 最新` header toggle where Level 1 sorts by family earliest date descending and Level 2 sorts by tier full date descending with undated items last, and clearable on a variant with `release_date: ''`), as well as an optional `tags:` list (e.g. `["偏写实"]`, `["卡通/二次元"]`) displayed alongside modality badges (`图片`, `视频`, `有声`, `3D`).

---

## 4. Step-by-Step: Authoring a Custom Profile

> [!TIP]
> **Let an AI Agent Scaffold Your Profile (or Adapt a Fork for Other Colab Workloads)**:
> Instead of writing `profile.yaml` by hand, you can give your AI coding agent (Claude Code, Cursor, Codex, OpenClaw) a Hugging Face model/workflow URL and point it at [**`docs/AGENT_SCAFFOLDING.md`**](AGENT_SCAFFOLDING.md). That guide also explains how to fork this repository and let an AI agent reuse the gateway architecture for *any* Google Colab GPU service (vLLM, Ollama, Forge, Gradio, etc.).

To create your own model profile (e.g. for a custom Flux or SDXL setup):

1. **Create the profile directory**:
   ```bash
   mkdir -p profiles/custom/my-model/workflows
   ```
2. **Download an official or community workflow JSON**:
   Place the workflow file in `profiles/custom/my-model/workflows/default.json`. Verify that its license is Apache-2.0 or MIT.
3. **Draft `profiles/custom/my-model/profile.yaml`**:
   ```yaml
   id: my-model
   family: My Model
   vendor: My Studio
   title: My Custom Model Setup
   quant: FP8
   release_date: '2026-12-19'
   description: 4-step fast text-to-image and instruction editing
   accelerator: L4
   comfyui:
     repo: https://github.com/comfyanonymous/ComfyUI
     commit: bc5f880
     args:
       - --preview-method
       - auto
       - --highvram
       - --reserve-vram
       - '0.2'
     env:
       PYTORCH_CUDA_ALLOC_CONF: expandable_segments:True
       CUDA_MODULE_LOADING: LAZY
       TORCH_CUDNN_V8_API: '1'
       TORCH_ALLOW_TF32_CUBLAS_OVERRIDE: '1'
   frontend:
     package: comfyui-frontend-package==1.57.1
   models:
     - id: base-checkpoint
       dest: checkpoints/my_model.safetensors
       url: https://huggingface.co/owner/repo/resolve/main/my_model.safetensors
       license: mit
       size_gb: 12.5
       core: true
       gated: false
   workflows:
     - id: default-gen
       title: Default Generation
       source: https://huggingface.co/owner/repo
       license: MIT
       file: workflows/default.json
       upstream_url: https://huggingface.co/owner/repo/raw/main/workflow.json
       upstream_sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
       models: [base-checkpoint]
       app:
         inputs:
           - [3, text, "正向提示词 (Positive Prompt)"]  # [node_id, widget_name, optional_label]
         outputs: [9]
   app_default: default-gen
   ```
  > [!TIP]
  > `app.inputs` supports either 2-tuples `[node_id, widget_name]` (automatic label inference) or 3-tuples `[node_id, widget_name, custom_label]`. For full App Mode serialization invariants and schema rules, see [`docs/APP_MODE.md`](APP_MODE.md).

4. **Validate the profile**:
   ```bash
   python scripts/validate-profile.py profiles/custom/my-model/
   ```
   *Expected output*: `ok  my-model       1 workflows, wake download ~12.50 GB`

---

## 🌟 Upstream Credits & Model Acknowledgments

We celebrate the creators and open-source communities behind the profiles supported in this repository:
- **MOSS-Image**: Created by [OpenLMLab](https://openlmlab.org/) and [MATLOWAI](https://huggingface.co/MATLOWAI). DeBand LoRAs and int8 quantization workflows provide exceptional visual fidelity on Colab L4 GPUs.
- **FLUX.2 Klein 4B & FLUX.1 Schnell**: Created by [Black Forest Labs](https://blackforestlabs.ai/). Open Apache-2.0 4-step distilled and 20-step base diffusion checkpoints and official ComfyUI templates for fast text-to-image and instruction editing.
- **Wan 2.2 5B TI2V & Wan 2.1 1.3B**: Created by the [Alibaba Wan Team (Tongyi Lab)](https://github.com/Wan-Video/Wan2.2). Cutting-edge Apache-2.0 open-weight video models enabling text-to-video and first-frame image-to-video directly on consumer and cloud GPUs.
- **Lightricks LTX-Video 2B**: Created by [Lightricks](https://github.com/Lightricks/LTX-Video). Lightweight high-frame-rate DiT video model for text/image-to-video synthesis.
- **Stable Diffusion 3.5**: Created by [Stability AI](https://stability.ai/). High-performance FP8 and TurboX community acceleration graphs.
- **Qwen-Image**: Developed by the [Qwen Team](https://github.com/QwenLM) at Alibaba Cloud. Fast visual synthesis and multimodal generation.
- **MiniMax-H3-Image**: Created by [MiniMax](https://github.com/MiniMax-AI/MiniMax-H3-Image) and repackaged by [Comfy-Org](https://huggingface.co/Comfy-Org/MiniMax-H3-Image). 33.1B single-stream DiT architecture delivering native 16 MP image generation and multi-reference editing in 6 distilled sampling steps.
- **MiniMax-H3-Video (TriPRISM)**: Built on [MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) and [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates), powered by the TriPRISM TurboFusion 8-step realism merges (`Sulphur-3` + `10Eros-Max` + `Singularity V2`) by **OliviaRossi**, **TenStrip**, **SulphurAI**, and **WarmBloodAban**, **Alibaba PAI VideoX-Fun** (`MiniMax-H3-Fun-Controlnet-Union` depth/pose/canny video-to-video), and **tritant** ([ComfyUI_MiniMax_H3_Extender](https://github.com/tritant/ComfyUI_MiniMax_H3_Extender), Apache-2.0 continuation extender).
- **LongCat-Video-Avatar 1.6**: Created by [Meituan LongCat Team](https://huggingface.co/meituan-longcat/LongCat-Video-Avatar-1.6) (MIT), repackaged by [Comfy-Org](https://huggingface.co/Comfy-Org/LongCat-Video-Avatar), and integrated into ComfyUI via [rookiestar28/ComfyUI-LongCat-Avatar](https://github.com/rookiestar28/ComfyUI-LongCat-Avatar) (MIT).
- **Community Custom Nodes**: We thank **Kijai** and the broad ComfyUI node contributor ecosystem for publishing optimized sampling nodes and adapters.
