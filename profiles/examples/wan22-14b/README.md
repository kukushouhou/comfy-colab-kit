# Wan 2.2 14B & Wan-Animate 2 Profile

Two high-capacity tiers under the **Wan & LTX-Video** family (alongside the lightweight 5B tier in `wan-ltx-video`):

- **`wan22-14b` (14B FP8 Accelerated)**: Dual high/low-noise Wan 2.2 A14B FP8 experts with LightX2V 4-step LoRAs enabled by default, plus Wan-Animate 2 Distilled INT8 ConvRot. Recommended on Colab A100/G4 with automatic L4 fallback.
- **`wan22-14b-fp16` (14B FP16 Full Precision)**: Unquantized FP16 dual experts, BF16 Wan-Animate 2 Distilled, and FP16 UMT5-XXL text encoder for maximum fidelity on A100/G4/H100.

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `wan22-14b-i2v` (default) | Image-to-Video | 4-step LightX2V LoRA enabled by default (toggleable in App Mode) |
| `wan22-14b-t2v` | Text-to-Video | 4-step LightX2V LoRA enabled by default (toggleable in App Mode) |
| `wan22-14b-flf2v` | First-Last-Frame to Video | Standard 20-step dual-expert interpolation |
| `wan-animate2` | Character Replacement & Motion Transfer | Wan-Animate 2 Distilled (zero custom nodes) |

All workflows are unmodified official MIT templates from `Comfy-Org/workflow_templates`; all weights are Apache-2.0 from `Comfy-Org/Wan-2.2` and `Comfy-Org/Wan-Animate-2`.
