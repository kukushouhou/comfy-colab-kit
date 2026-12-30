# SenseNova-U1 Profile

Two precision tiers under the **SenseNova-U1** family (zero custom nodes, pure native ComfyUI):

- **`sensenova-u1` (Accelerated INT8)**: SenseNova-U1.6 8B MoT INT8 ConvRot (16.42 GB) with 8-step Turbo LoRA enabled by default (toggleable in App Mode) and built-in prompt enhancement. Runs on Colab L4 / A100.
- **`sensenova-u1-bf16` (Full-Precision BF16)**: Unquantized SenseNova-U1.6 8B MoT BF16 (32.66 GB) for A100 / G4 / H100.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `sensenova-u16-t2i` (default) | Text-to-Image | Supports 8-step Turbo mode, prompt enhancement, and iterative self-correction |
| `sensenova-u16-edit` | Image Editing | Instruction-driven image editing with self-correction refinement |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; weights are referenced by URL from `Comfy-Org/SenseNova-U1` (Apache-2.0) and `Comfy-Org/Qwen-Image-2.1` (I2I prompt enhancer, `qwen-research`).
