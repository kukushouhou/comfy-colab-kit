# Profile: `minimax-h3-image`

MiniMax-H3-Image (Comfy-Org official templates & quantized models) on a Colab L4 (24 GB VRAM).
The default workflow is **`h3-t2i` (6-step T2I)**; the multi-reference image editing workflow **`h3-edit`** is also included.

- **Best Implementation for 24 GB L4**:
  - **DiT Backbone**: Uses `minimax_h3_image_pruned_w4a8.safetensors` (~11.69 GB), aliased automatically to replace `pruned_int8` at install time. This leaves 10+ GB VRAM for attention activation, guaranteeing zero CUDA OOM on Colab L4 during 2K~4K 6-step sampling.
  - **Text & Multimodal Encoder**: `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` (25.28 GB) loaded via ComfyUI with High-RAM system memory offload. Encoding runs once in ~3–5 seconds with 100% semantic fidelity, then offloads to make room for the DiT.
  - **Prompt enhancement** can be turned on or off. Image presets download their matching enhancer at startup.
  - **VAE**: `minimax_h3_image_vae_fp16.safetensors` (1.09 GB).
- **Workflows are never self-authored**: Each entry is an unmodified upstream official Comfy-Org template (MIT license), vendored under [`workflows/`](workflows/).
- The profile references weights on Hugging Face. The download URLs and SHA-256 hashes are in [profile.yaml](profile.yaml).
- **App Mode (Linear Mode)**: Fully decorated with bilingual input controls (positive prompt, prompt enhancer toggle, dimensions, image upload) and output image preview.

## Prompt enhancement

Both image workflows use the same enhancer. W4A8 presets use Qwen3.5 9B, and INT8, NVFP4 and BF16 presets
use Qwen3.8 27B. Heretic presets pair their visual encoder with the Heretic edition of the matching enhancer.
Switching to [H3 video](../minimax-h3-video/README.md) on the same instance can reuse the matching file.

## Workflows

| id — App menu title | Source | License | Shipped as | Tier | Default set |
|---|---|---|---|---|---|
| `h3-t2i` — Quality · MiniMax-H3-Image T2I (official) | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | MIT template; weights MiniMax H3 Image community license | vendored `workflows/official_minimax_h3_image_t2i.json` | TIER1 quality (6 steps, CFG 1) | ✅ default |
| `h3-edit` — Edit · MiniMax-H3-Image Multi-Ref Edit (official) | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | MIT template; weights MiniMax H3 Image community license | vendored `workflows/official_minimax_h3_image_edit.json` | TIER1 multi-reference edit | ✅ |

## Models

| id | Destination (`models/…`) | Repo | License | GB | Flags |
|---|---|---|---|---|---|
| `dit-w4a8` | `diffusion_models/minimax_h3_image_pruned_w4a8.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 11.69 | core |
| `dit-int8` | `diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 19.54 | optional |
| `q3vl-int8` | `text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 25.28 | core |
| `q3vl-nvfp4` | `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 14.61 | optional |
| `pe-gptq` | `text_encoders/qwen3.5_9b_w4a8_gptq.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | apache-2.0 | 6.84 | core |
| `h3-vae` | `vae/minimax_h3_image_vae_fp16.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 1.09 | core |
| `dit-nvfp4` | `diffusion_models/minimax_h3_image_pruned_nvfp4.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 11.68 | shelf — NVFP4 DiT (Blackwell/G4 only) |
| `dit-bf16` | `diffusion_models/minimax_h3_image_pruned_bf16.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 37.47 | shelf — unquantized pruned DiT (80G+ tiers) |
| `q3vl-bf16` | `text_encoders/qwen3vl_32b_minimax_h3_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 47.97 | shelf — stock encoder BF16 |
| `te-heretic-int8` | `text_encoders/qwen3vl_32b_h3_ultra_uncensored_heretic_int8_convrot.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 24.55 | shelf — uncensored encoder (drop-in) |
| `te-heretic-bf16` | `text_encoders/qwen3vl_32b_h3_ultra_uncensored_heretic_bf16.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 47.97 | shelf — uncensored encoder BF16 |
| `pe-2b` | `text_encoders/qwen3.5_2b_bf16.safetensors` | [Comfy-Org/Qwen3.5](https://huggingface.co/Comfy-Org/Qwen3.5) | apache-2.0 | 4.24 | shelf — lightest enhancer |
| `pe-4b` | `text_encoders/qwen3.5_4b_bf16.safetensors` | [Comfy-Org/Qwen3.5](https://huggingface.co/Comfy-Org/Qwen3.5) | apache-2.0 | 8.68 | shelf |
| `pe-9b-int8` | `text_encoders/qwen3.5_9b_int8_convrot.safetensors` | [Comfy-Org/Qwen3.5](https://huggingface.co/Comfy-Org/Qwen3.5) | apache-2.0 | 9.08 | shelf — 9B enhancer INT8 |
| `pe-9b-bf16` | `text_encoders/qwen3.5_9b_bf16.safetensors` | [Comfy-Org/Qwen3.5](https://huggingface.co/Comfy-Org/Qwen3.5) | apache-2.0 | 17.98 | shelf — 9B enhancer BF16 |
| `pe-27b` | `text_encoders/qwen3.8_27b_minimax_h3_image_pe_w4a8_gptq.safetensors` | [Comfy-Org/MiniMax-H3-Image](https://huggingface.co/Comfy-Org/MiniMax-H3-Image) | minimax-h3-image-community-license-agreement | 16.1 | shelf — official best-results enhancer |
| `pe-heretic-9b` | `text_encoders/qwen3.5_9b_heretic_v2_w4a8_gptq.safetensors` | [MidFR-CAI/Qwen3.5-9B-heretic-v2](https://huggingface.co/MidFR-CAI/Qwen3.5-9B-heretic-v2-ComfyUI-W4A8) | apache-2.0 | 6.84 | Heretic W4A8 |
| `pe-heretic-27b` | `text_encoders/qwen3.8_27b_uncensored_heretic_w4a8_convrot_v2.safetensors` | [DarkRomeo88/Qwen3.8-27B-uncensored-heretic](https://huggingface.co/DarkRomeo88/Qwen3.8-27B-uncensored-heretic-w4a8-ComfyUI) | apache-2.0 | 16.67 | Heretic INT8, NVFP4 and BF16 |
| `tail-heretic-bf16` | `text_encoders/qwen3vl_32b_h3_ultra_uncensored_heretic_generation_tail_50_63_bf16.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 14.16 | shelf — 32B generation tail |
| `tail-stock-int8` | `text_encoders/qwen3vl_32b_h3_generation_tail_50_63_int8_convrot.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 7.09 | shelf — 32B generation tail |
| `tail-instruct-bf16` | `text_encoders/qwen3vl_32b_h3_instruct_generation_tail_50_63_bf16.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 14.16 | shelf — 32B generation tail |
| `tail-instruct-int8` | `text_encoders/qwen3vl_32b_h3_instruct_generation_tail_50_63_int8_convrot.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 7.09 | shelf — 32B generation tail |
| `tail-instruct-nvfp4` | `text_encoders/qwen3vl_32b_h3_instruct_generation_tail_50_63_nvfp4_awq.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 5.03 | shelf — 32B generation tail |

## Optional shelf: quant / encoder / enhancer switching

Everything marked `shelf` above is **declared but never downloaded by a plain wake** — the default
downloads (and this profile's sizes) stay exactly as listed in the core rows. To swap a slot, add a
per-GPU block to `model_aliases_by_gpu` in a copy of this profile under `profiles/custom/` (so git
updates never overwrite your pick); aliases resolve against the allocated GPU at plan time, so the
upstream profile and plain wakes stay untouched:

```yaml
model_aliases_by_gpu:
  L4:
    # encoder → Heretic uncensored INT8 (24.55 GB, vs stock 25.28 GB):
    qwen3vl_32b_minimax_h3_int8_convrot.safetensors: te-heretic-int8
    # Use the matching 9B Heretic prompt enhancer on L4.
    qwen3.5_9b_w4a8_gptq.safetensors: pe-heretic-9b
    # DiT → NVFP4 (11.68 GB, Blackwell only — put this line under a G4 block instead):
    minimax_h3_image_pruned_int8_convrot.safetensors: dit-nvfp4
```

- **Encoder matrix** (same `CLIPLoader` slot): stock `int8` (default) / `nvfp4` (`q3vl-nvfp4`, works on
  any GPU) / `bf16` / Heretic `int8`+`bf16`. The **Ultra-Heretic** build is an Apache-2.0 abliteration
  (Heretic ARA on `attn.o_proj` layers 31–40) of `llmfan46/Qwen3-VL-32B-Instruct-ultra-uncensored-heretic`
  ← `Qwen/Qwen3-VL-32B-Instruct`; upstream reports refusals 4/100 vs 99/100 stock (KL 0.0421, MMLU
  79.87). The same two files are mirrored at `eraiko/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI` (identical
  SHA-256 — do not download twice). GGUF variants of the same model are **not** integrable: the H3
  encoder slot is a truncated architecture and only loads ComfyUI-repackaged files.
- **Enhancer shelf**: 2B/4B/9B (w4a8 default / int8 / bf16) + official **27B** H3-PE (the card's
  recommended enhancer; the default 9B exists so it fits beside the DiT on one 24G GPU). Official
  system prompts live at [MiniMaxAI/MiniMax-H3-Image-PE](https://huggingface.co/MiniMaxAI/MiniMax-H3-Image-PE)
  (`prompt/`).
- **32B generation tails** (layers 50–63 + LM head) let the 32B encoder itself act as the enhancer —
  a bigger jump than any 9B/27B PE, but they need the `H3 Prompt Enhancer` node or
  [ethanfel/ComfyUI-H3-Qwen3VL-TextGen](https://github.com/ethanfel/ComfyUI-H3-Qwen3VL-TextGen)
  (license unspecified — link-only, never auto-installed). The vendored official templates use the
  separate small-PE route and cannot alias to tails; declared for manual Graph-Mode use only.

## ComfyUI settings in this profile

* **`--reserve-vram 1.5`**: Leaves 1.5 GB VRAM headroom for PyTorch allocation, preventing fragmentation crashes on L4.
* **`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`**: Critical for dynamic tensor resizing across 6 sampling steps.
