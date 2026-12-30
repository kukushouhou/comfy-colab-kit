# FastPAN2 Video Profile

Native zero-custom-node profile under the **PAN2** family:

- **`pan2-video` (Accelerated INT8)**: FastPAN2 8-step block-sparse-attention I2V model (`fastpan2_int8_convrot.safetensors`, 25.58 GB) + Qwen3.5-9B INT8 + Qwen3.8-27B W4A8 video prompt rewriter + Wan 2.2 VAE. Recommended on Colab A100 / G4 / H100 (`high_mem: true`).

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `fastpan2-i2v` (default) | Image-to-Video | 8-step 24fps generation with built-in structured camera/scene caption rewriting |

The workflow is an unmodified official MIT template from `Comfy-Org/workflow_templates`; all weights are Apache-2.0 from `Comfy-Org/PAN2` and `Comfy-Org/Qwen3.8-27B`.
