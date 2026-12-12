# Models, fonts and image attribution

The app explicitly selects a model for background removal; it never uses rembg's default
model selection. No generative image model is used. Models are downloaded on demand,
not embedded in installers. The exact files, sizes and published hashes live in
`core/src/badshop/engine/manifest.py`. The original four rembg SHA-256 values were independently measured
on November 7, 2026 from bytes matching the existing upstream MD5 and exact-size pins. They are
BadShop's recorded integrity pins, not newly published upstream signatures. Both hashes are checked.

The lightweight u2netp and compact silueta checkpoints are U²-Net derivatives under Apache-2.0.
Their SHA-256 pins were measured on 2026-12-11 against the MD5 and byte sizes of the
[rembg v0.0.0 release assets](https://github.com/danielgatis/rembg/releases/tag/v0.0.0).

| Asset | Upstream terms/source | Distribution in badshop |
|---|---|---|
| u2net, u2net_human_seg | [U²-Net Apache-2.0 license](https://github.com/xuebinqin/U-2-Net/blob/master/LICENSE) and [upstream checkpoints](https://github.com/xuebinqin/U-2-Net) | Explicit ONNX conversions linked by [rembg](https://github.com/danielgatis/rembg#models), pinned MD5 and size |
| isnet-anime | [SkyTNT anime-segmentation Apache-2.0 license](https://github.com/SkyTNT/anime-segmentation/blob/main/LICENSE) | Explicit rembg ONNX conversion, pinned MD5 and size |
| birefnet-general | [BiRefNet MIT license](https://github.com/ZhengPeng7/BiRefNet/blob/main/LICENSE); [official model card](https://huggingface.co/ZhengPeng7/BiRefNet) also declares MIT | Explicit general epoch-244 ONNX conversion, pinned MD5 and size |
| YuNet | [OpenCV Zoo model license](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) | Pinned detector file and SHA-256 |
| Anton, Comic Neue | [Google Fonts Anton](https://github.com/google/fonts/tree/main/ofl/anton), [Comic Neue](https://github.com/google/fonts/tree/main/ofl/comicneue), SIL OFL 1.1 | Pinned font files and SHA-256 |
| Press Start 2P | [Google Fonts Press Start 2P](https://github.com/google/fonts/tree/main/ofl/pressstart2p), SIL OFL 1.1 | Bundled UI font (`app/public/fonts/PressStart2P-OFL.txt`); not used to render artwork |
| Qwen3.5-0.8B-Q4_K_M & mmproj | [Qwen3.5-0.8B Apache-2.0 license](https://huggingface.co/Qwen/Qwen3.5-0.8B); [GGUF conversions](https://huggingface.co/bartowski/Qwen_Qwen3.5-0.8B-GGUF) | Optional On-device AI download (`local-vision`), pinned size and SHA-256; selects deterministic tool parameters only |
| llama.cpp runtime (`b12189`) | [ggml-org/llama.cpp MIT license](https://github.com/ggml-org/llama.cpp/blob/master/LICENSE) | Optional On-device AI runtime archive in `vision_packages.py`, pinned size and SHA-256 |
| NVIDIA CUDA 12.8 runtime (`cudart`, Linux x64 optional) | [NVIDIA CUDA Toolkit EULA](https://docs.nvidia.com/cuda/eula/index.html) (proprietary redistributable runtime libraries) | Optional user-initiated Linux GPU runtime download (`local-vision-gpu`), never bundled in installers |
| Twemoji graphics | [CC-BY 4.0 artwork license](https://github.com/jdecked/twemoji/blob/main/LICENSE-GRAPHICS) | Per-image attribution in source metadata |

`bria-rmbg` is not offered. Model licensing is separate from the MIT license of rembg itself.
Retain the applicable upstream license and notices when redistributing downloaded files.

Retrieved photos keep their page, URL, creator and available license metadata in the
project. Unknown metadata is shown as unknown; a missing label is not a permission grant.
Wikipedia image attribution is queried from the file metadata API when a file name is
available. User imports retain provenance but do not imply ownership or licensing.

The installer includes `THIRD_PARTY_NOTICES.md`, Python distribution metadata/license files,
`dependencies.json`, and a `legal/` dependency inventory with collected notices and explicit coverage
gaps. Source lockfiles identify JS and Rust versions but do not replace their license texts.
The original geometric pigeon in `app/public/samples/` is CC0-1.0; the source generator is
`scripts/build_starter_samples.py`. Source credits follow it into projects and optional export sidecars.
