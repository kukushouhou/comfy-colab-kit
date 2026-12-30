# Krea-2 Turbo Profile

Three precision tiers under the **Krea-2** family (zero custom nodes, pure native ComfyUI):

- **`krea-2` (Standard INT8)**: Krea-2 Turbo INT8 ConvRot (12.57 GB) + Qwen3-VL 4B FP8 + Qwen Image VAE. Ideal for Colab L4 / A100.
- **`krea-2-nvfp4` (Low-VRAM NVFP4)**: Krea-2 Turbo NVFP4 (7.15 GB) + Qwen3-VL 4B INT8 for fast wake-up on Colab L4.
- **`krea-2-bf16` (Full-Precision BF16)**: Unquantized Krea-2 Turbo BF16 (24.48 GB) + Qwen3-VL 4B BF16 for maximum fidelity on A100 / G4 / H100.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `krea2-t2i` (default) | Text-to-Image | Built-in prompt enhancer and optional style LoRA toggle |
| `krea2-style-ref` | Style Reference | Transfers visual style from an input reference image |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; weights are referenced by URL from `Comfy-Org/Krea-2` (`krea-2-community-license` / Apache-2.0).
