# Third-party notices

`video-service` (this repository) is licensed under **GPL-3.0-only** (see `LICENSE`).
It includes and/or depends on the third-party software listed below. Full license texts
ship with each dependency or live in the locations noted.

## Vendored source code

| Component | License | Location |
|---|---|---|
| kukkiri (censor detector / restoration) | GPL-3.0-only, plus the NVIDIA libraries exception | `vendor/kukkiri/` — its own `LICENSE`, `LICENSE-EXCEPTION.md`, `NOTICE.md`, and `licenses/` (Apache-2.0 text for the OpenMMLab MMagic-derived modules) |

`vendor/kukkiri` is a verbatim copy of the upstream project. Its `NOTICE.md` lists the
further vendored code (OpenMMLab MMagic v1.2.0, Apache-2.0) and the libraries it uses.
Do not remove `vendor/kukkiri/LICENSE`, `LICENSE-EXCEPTION.md`, `NOTICE.md`, or `licenses/`.

`videosvc/kukkiri.py` imports kukkiri modules in-process when the detector is enabled, so
the combined work is distributed under GPL-3.0-only.

## Python dependencies

Runtime (`pyproject.toml` dependencies) and the versions installed in the development venv:

| Package | Version | License |
|---|---|---|
| annotated-doc | 0.0.7 | MIT |
| annotated-types | 0.8.0 | MIT |
| anyio | 4.16.0 | MIT |
| certifi | 2026.11.20 | MPL-2.0 |
| click | 8.5.1 | BSD-3-Clause |
| fastapi | 0.168.0 | MIT |
| h11 | 0.16.0 | MIT |
| httpcore | 1.0.9 | BSD-3-Clause |
| httpx | 0.29.0 | BSD-3-Clause |
| idna | 3.22 | BSD-3-Clause |
| iniconfig | 2.3.1 | MIT |
| opentelemetry-api | 1.46.1 | Apache-2.0 |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| pluggy | 1.7.0 | MIT |
| psycopg | 3.3.10 | LGPL-3.0-only |
| psycopg-binary | 3.3.10 | LGPL-3.0-only |
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| Pygments | 2.21.0 | BSD-2-Clause |
| pytest | 9.2.0 | MIT |
| starlette | 1.10.0 | BSD-3-Clause |
| typing_extensions | 4.16.0 | PSF-2.0 |
| typing-inspection | 0.4.5 | MIT |
| uvicorn | 0.57.0 | BSD-3-Clause |

Build backend: `setuptools` (MIT). `psycopg`/`psycopg-binary` are used unmodified as an
LGPL-3.0 library; `certifi` is MPL-2.0.

## Frontend dependencies (npm, `frontend/app/package-lock.json`)

| Package | Version | License |
|---|---|---|
| vue | 3.5.47 | MIT |
| vite | 7.3.8 | MIT |
| @vitejs/plugin-vue | 6.1.1 | MIT |
| @babel/parser, @babel/types, @babel/helper-*, @vue/* | 7.29.x / 3.5.47 | MIT |
| rollup, @rollup/rollup-linux-x64-gnu | 4.71.1 | MIT |
| esbuild, @esbuild/linux-x64 | 0.28.2 | MIT |
| postcss, magic-string, nanoid, picomatch, fdir, tinyglobby, estree-walker, @jridgewell/sourcemap-codec, @rolldown/pluginutils, @types/estree, csstype, picocolors, source-map-js, entities | — | MIT (picocolors ISC; entities BSD-2-Clause; source-map-js BSD-3-Clause) |

`frontend/app/node_modules/` is not committed (see `.gitignore`); install with `npm ci` to
reproduce the lockfile.

## Software used at runtime but not redistributed here

These run as separate processes or are installed on the host and are **not** part of this
repository:

| Component | License |
|---|---|
| FFmpeg / ffprobe | LGPL-2.1+ or GPL (depends on the build) |
| PostgreSQL | PostgreSQL License |
| TensorRT, CUDA runtime, cuDNN | NVIDIA licenses |
| PyNvVideoCodec | MIT (over the NVIDIA Video Codec SDK license) |
| RF-DETR | Apache-2.0 |
| PyTorch, torchvision | BSD-3-Clause |
| NumPy | BSD-3-Clause |
| OpenCV | Apache-2.0 |
| ONNX / onnxconverter-common | Apache-2.0 / MIT |
| safetensors | Apache-2.0 |
| Torch-TensorRT | BSD-3-Clause |
| Vue (browser runtime, bundled at build time from npm) | MIT |

Model weights (e.g. the kukkiri v4 detector checkpoint) are downloaded separately and are
not redistributed in this repository; check the upstream project's terms before use.
