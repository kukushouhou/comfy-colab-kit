# Ming-Image Profile

Two precision tiers under the **Ming-Image** family (zero custom nodes, pure native ComfyUI):

- **`ming-image` (Design Standard INT8)**: Ming-Image 0.2 Design INT8 ConvRot (5.75 GB) + Ling-Mini 2.0 INT8 text encoder + Qwen3.8-27B W4A8 prompt enhancer. Runs on Colab L4 / A100.
- **`ming-image-bf16` (Design High-Precision BF16)**: Unquantized Ming-Image 0.2 Design BF16 diffusion model (11.46 GB) for maximum typography and graphic-design fidelity on A100 / G4 / H100.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `ming-design-t2i` (default) | Graphic Design Text-to-Image | Poster, UI, and layout generation with optional prompt enhancement |
| `ming-design-edit` | Graphic Design Image Edit | Structured design editing via Ideogram JSON captioning |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; weights are MIT (`Comfy-Org/Ming-Image`) and Apache-2.0 (`Comfy-Org/Qwen3.8-27B`).
