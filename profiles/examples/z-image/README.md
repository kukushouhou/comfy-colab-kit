# Z-Image Profile

Two precision tiers under the **Z-Image** family (zero custom nodes, pure native ComfyUI):

- **`z-image` (Turbo INT8)**: Z-Image Turbo 6B INT8 ConvRot (5.78 GB) + Qwen3-4B FP8 + FLUX AE. Fast wake-up and inference on Colab L4.
- **`z-image-bf16` (High-Precision BF16)**: Unquantized Z-Image Turbo & Base BF16 (11.46 GB) + lossless Qwen3-4B (7.49 GB) on L4 / A100 / G4.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `z-image-turbo-t2i` (default) | Fast Text-to-Image | Z-Image Turbo 6B distilled generation |
| `z-image-base-t2i` | Standard Text-to-Image | Z-Image Base 6B with positive/negative prompts and CFG |
| `z-image-controlnet` | ControlNet Composition | Native `ModelPatchLoader` + Canny edge guidance via Fun ControlNet Union |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; all weights are Apache-2.0 from `Comfy-Org/z_image_turbo`, `Comfy-Org/z_image`, and `alibaba-pai/Z-Image-Turbo-Fun-Controlnet-Union`.
