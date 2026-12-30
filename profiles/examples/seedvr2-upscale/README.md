# SeedVR2 Upscale Profile

Three precision/capacity tiers under the **SeedVR2** family (zero custom nodes, pure native ComfyUI):

- **`seedvr2-upscale` (3B Fast INT8)**: SeedVR2 3B INT8 ConvRot (3.22 GB) + EMA VAE FP16 (0.47 GB). Ultra-fast wake-up and single-step video/image restoration on Colab L4.
- **`seedvr2-upscale-7b` (7B High-Quality INT8)**: Upgrades both video and image upscale workflows to SeedVR2 7B INT8 ConvRot (7.76 GB) via `models_map` on L4 / A100 / G4.
- **`seedvr2-upscale-7b-fp16` (7B Lossless FP16)**: Unquantized SeedVR2 7B FP16 (15.35 GB) for maximum restoration detail on A100 / G4 / H100.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `seedvr2-3b-video` (default) | Video Upscale | Supports video trimming, scale multiplier, temporal chunking, and color correction (uses 7B automatically in 7B variants) |
| `seedvr2-3b-image` | Image Upscale (3B) | Single-step diffusion image restoration |
| `seedvr2-7b-image` | Image Upscale (7B) | High-detail 7B image restoration |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; all weights are Apache-2.0 from `Comfy-Org/SeedVR2`.
