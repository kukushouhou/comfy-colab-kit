# Profile: `flux-klein-9b`

**FLUX.2 Klein 9B** (Base 20-step Text-to-Image, Distilled 4-step & Base 20-step Image Editing, and KV-Cache 4-step Multi-Image Editing) on Google Colab L4 (FP8, 24 GB VRAM) and A100/G4/H100 (BF16 full-precision variant).

- **Workflows are never self-authored.** Every entry in [`workflows/`](workflows/) is an unmodified official template from [`Comfy-Org/workflow_templates`](https://github.com/Comfy-Org/workflow_templates) (MIT license), verified against `upstream_sha256` by `tests/test_profiles.py`.
- **Models are never vendored.** Weights are downloaded directly at runtime from official [Black Forest Labs](https://huggingface.co/black-forest-labs), [Comfy-Org](https://huggingface.co/Comfy-Org), and [Unsloth](https://huggingface.co/unsloth) Hugging Face repositories into RAM-backed `tmpfs`.
- **FP8 tier (`flux-klein-9b`)** uses BFL's gated FP8 weights (accept the FLUX Non-Commercial License on Hugging Face and set `HF_TOKEN_FILE`), keeping default wake download at **17.29 GB** (Base 9B FP8 + Qwen3-8B FP8 + VAE).
- **BF16 tier (`flux-klein-9b-bf16`)** uses ungated full-precision BF16 diffusion weights + Qwen3-8B BF16 text encoder (**32.48 GB** default wake download, requires 40 GB+ VRAM).

## Workflows

| id — App menu title | Source | License | Shipped as | Default set |
|---|---|---|---|---|
| `flux2-klein-9b-t2i` — 文生图（90亿参数 9B · 20步高画质） | [Comfy-Org/Flux-2-Klein-9B](https://huggingface.co/Comfy-Org/Flux-2-Klein-9B) | MIT template; weights FLUX Non-Commercial | vendored `workflows/image_flux2_text_to_image_9b.json` | ✅ default |
| `flux2-klein-9b-edit-distilled` — 极速指令改图（4步蒸馏 Distilled 9B） | [black-forest-labs/FLUX.2-klein-9b-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-9b-fp8) | MIT template; weights FLUX Non-Commercial | vendored `workflows/image_flux2_klein_image_edit_9b_distilled.json` | ✅ |
| `flux2-klein-9b-edit-base` — 高画质指令改图（20步基础版 Base 9B） | [black-forest-labs/FLUX.2-klein-base-9b-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-base-9b-fp8) | MIT template; weights FLUX Non-Commercial | vendored `workflows/image_flux2_klein_image_edit_9b_base.json` | ✅ |
| `flux2-klein-9b-kv-edit` — KV-Cache 双图融合编辑（4步极速 9B KV） | [black-forest-labs/FLUX.2-klein-9b-kv-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-9b-kv-fp8) | MIT template; weights FLUX Non-Commercial | vendored `workflows/image_flux2_klein_9b_kv_image_edit.json` | optional |

## Models

| id | Destination (`models/…`) | Repo | License | GB | Flags |
|---|---|---|---|---|---|
| `flux2-klein-9b-fp8` | `diffusion_models/flux-2-klein-9b-fp8.safetensors` | [black-forest-labs/FLUX.2-klein-9b-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-9b-fp8) | FLUX Non-Commercial | 8.79 | core, gated |
| `flux2-klein-base-9b-fp8` | `diffusion_models/flux-2-klein-base-9b-fp8.safetensors` | [black-forest-labs/FLUX.2-klein-base-9b-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-base-9b-fp8) | FLUX Non-Commercial | 8.91 | core, gated |
| `qwen3-8b-fp8` | `text_encoders/qwen_3_8b_fp8mixed.safetensors` | [Comfy-Org/Flux-2-Klein-9B](https://huggingface.co/Comfy-Org/Flux-2-Klein-9B) | Apache-2.0 | 8.07 | core |
| `flux2-vae` | `vae/flux2-vae.safetensors` | [Comfy-Org/Flux-2-Klein-9B](https://huggingface.co/Comfy-Org/Flux-2-Klein-9B) | Apache-2.0 | 0.31 | core |
| `flux2-klein-9b-kv-fp8` | `diffusion_models/flux-2-klein-9b-kv-fp8.safetensors` | [black-forest-labs/FLUX.2-klein-9b-kv-fp8](https://huggingface.co/black-forest-labs/FLUX.2-klein-9b-kv-fp8) | FLUX Non-Commercial | 9.14 | optional |
| `flux2-klein-9b-bf16` | `diffusion_models/flux-2-klein-9b.safetensors` | [unsloth/FLUX.2-klein-9B](https://huggingface.co/unsloth/FLUX.2-klein-9B) | FLUX Non-Commercial | 16.91 | BF16 variant |
| `flux2-klein-base-9b-bf16` | `diffusion_models/flux-2-klein-base-9b.safetensors` | [unsloth/FLUX.2-klein-base-9B](https://huggingface.co/unsloth/FLUX.2-klein-base-9B) | FLUX Non-Commercial | 16.91 | BF16 variant |
| `qwen3-8b-bf16` | `text_encoders/qwen_3_8b.safetensors` | [Comfy-Org/Flux-2-Klein-9B](https://huggingface.co/Comfy-Org/Flux-2-Klein-9B) | Apache-2.0 | 15.26 | BF16 variant |
