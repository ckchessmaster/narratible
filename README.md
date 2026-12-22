# narratible

narritable is an end-to-end PDF-to-Ebook/Audiobook creation tool. It parses a PDF, cleans up the text (handling footnotes, margins, and parsing artifacts), organizes the text into chapters with an interactive editor, generates natural-sounding audiobook files (MP3) using local/cloud TTS engines, compiles the book into EPUB, and can optionally upload the results to Audiobookshelf.

## Architecture

The project consists of two main components:
- **Backend**: A Python FastAPI server that handles file processing, text extraction, LLM cleanup, TTS synthesis, and EPUB generation.
- **Frontend**: A React + Vite web application that provides a wizard-driven user interface for uploading, editing, and exporting projects.

---

## Windows Native App Installer (.exe)

For Windows users who want to run the app natively without Docker or starting separate server/frontend processes, narratible provides a seamless standalone installer.

1. Navigate to the **Releases** tab on GitHub.
2. Download the latest `narratible_Installer.exe`.
3. Run the installer and launch narratible from your Start Menu.
   - A background server will initialize quietly, and your default web browser will open to the app natively.
   - During the installation, FFmpeg is automatically downloaded via Windows Package Manager (`winget`) so that high-quality audio merging is fully enabled without triggering GPL distribution violations in the installer.
   - The installer keeps the base app small and offers a checked-by-default NVIDIA CUDA + Kokoro setup. CUDA PyTorch is downloaded from the official PyTorch index into an isolated, app-managed runtime rather than bundled inside `narratible_Installer.exe`.
   - CUDA setup progress is shown inside the installer. The helper process runs without a separate command window; leave Setup open while dependencies and the Kokoro model are verified.
   - If compatible NVIDIA hardware is unavailable, or the runtime download is skipped or interrupted, the base app still installs with Edge-TTS, cloud LLM, parsing, editing, and export support. Retry from **Settings > Local AI**.
   - F5-TTS, Chatterbox, Qwen3-TTS, and the embedded LLM are separate managed profiles. Profiles without a published lock are shown as unavailable instead of modifying the frozen application environment.
   - F5-TTS and Chatterbox can be installed independently from **Settings > Local AI**. Their setup, hardware detection, and persistent synthesis workers run without opening command windows. Qwen3-TTS remains labeled **Coming Soon** while generation stability work continues.

*Note: Projects and configuration are stored at `%APPDATA%\narratible`. Managed CUDA environments and their shared `uv` cache are stored at `%LOCALAPPDATA%\narratible-engine-runtime`.*

### Build the Windows executable locally

Local native builds require Windows, Python 3.12, and Node.js 24. The build
script creates a dedicated `.venv-build` environment and installs the locked
base backend, PyInstaller, private Python, and `uv` tooling automatically.
It does not modify or depend on the development environment in `backend\.venv`.

From the repository root:

```powershell
# Prepare frontend dependencies once.
cd frontend
npm install
cd ..

# Create/update .venv-build, then build the frontend and executable.
.\build_local.ps1
```

The first run stages a private Python 3.12 runtime for post-install local AI.
CUDA PyTorch and engine packages are not frozen into the executable; the
installed app downloads them only when local AI setup is selected.

Each local build gets an identifier such as
`0.0.0-dev-a1b2c3d-4e5f6a`, which is displayed in the application header and
embedded in the installer. To build a specific version instead:

```powershell
.\build_local.ps1 -Version 1.5.0
```

The executable and its bundled files are written to
`dist\narratible\narratible.exe`. Run it from that directory so its bundled
runtime files remain available.

Use `-SkipFrontend` to reuse an existing `frontend\dist` build:

```powershell
.\build_local.ps1 -SkipFrontend
```

For a faster iterative executable build, the packaged TTS import smoke test can
also be skipped. Run a verified build before distributing the result:

```powershell
.\build_local.ps1 -SkipFrontend -SkipPackageVerification
```

Prepare or verify the build environment without compiling the application:

```powershell
.\build_local.ps1 -SetupOnly
```

If the environment becomes damaged or package installation was interrupted,
recreate it before building:

```powershell
.\build_local.ps1 -RecreateBuildEnv
```

To also create `packaging\Output\narratible_Installer.exe`, install
[Inno Setup 6](https://jrsoftware.org/isdl.php) at its default location and run:

```powershell
.\build_local.ps1 -Full
```

The installer always shows the destination-directory page so the install
location can be changed. Installer compression is tuned for faster local and
CI builds, with a modest installer-size tradeoff.

---

## Quick Start (Local Dev)

You need two terminals — one for the backend, one for the frontend.

### 1. Backend

```powershell
cd backend
.venv\Scripts\Activate.ps1     # activate the virtual environment
python run.py                   # starts FastAPI on http://localhost:8000
```

> **First time only** — create the venv using the `narratible` conda env (Python 3.12):
> ```powershell
> conda run -n narratible python -m venv .venv
> .venv\Scripts\pip install "pip==26.2.1" "setuptools==70.2.0"
> .venv\Scripts\pip install -c constraints.txt "torch==2.11.0" "torchaudio==2.11.0" --index-url https://download.pytorch.org/whl/cu128
> .venv\Scripts\pip install -r requirements.txt
> .venv\Scripts\pip install -r requirements-embedded-llm.txt  # optional local LLM
> .venv\Scripts\pip install -r requirements-gpu.txt
> .venv\Scripts\pip install -r requirements-chatterbox.txt  # optional
> .venv\Scripts\pip install -r requirements-qwen3-tts.txt   # optional support packages
> .venv\Scripts\pip install --no-deps -c constraints.txt "qwen-tts==0.1.1"
> .venv\Scripts\pip install --upgrade -c constraints.txt "brotli==1.2.1" "certifi==2026.11.20" "pillow==13.0.0"
> .venv\Scripts\pip uninstall -y orjson
> .venv\Scripts\pip install --force-reinstall -c constraints.txt "torch==2.11.0" "torchaudio==2.11.0" --index-url https://download.pytorch.org/whl/cu128
> ```

Python dependencies are locked through `backend/constraints.txt`. Update the
constraints and the matching requirements files together when intentionally
upgrading packages.

### 2. Frontend

```powershell
cd frontend
npm install       # first time only
npm run dev       # starts Vite dev server on http://localhost:5173
```

Then open **http://localhost:5173** in your browser.

### MCP server for agents

The application exposes a Model Context Protocol (MCP) server for local AI agents (Claude Desktop, Cursor, VS Code, etc.):

- **Toggle & Security**: Disabled by default. Enable it under **Settings → MCP Server**.
- **Authentication**: HTTP requests require a Personal Access Token (`Authorization: Bearer ntb_...`), generated in Settings.
- **Endpoints & Transports**:
  - Streamable HTTP: `http://localhost:8000/mcp`
  - Stdio (Development): `cd backend && .venv\Scripts\python.exe -m app.mcp_server`
  - Stdio (Packaged Desktop App): `narratible.exe --mcp-stdio`
- **Capabilities**:
  - **Full Control Tools**: Cancel background tasks (`cancel_task`), update project settings (`update_project_metadata`), edit chapter text/titles (`update_chapter_content`), clean chapter OCR text (`clean_chapter_text`), export EPUB (`export_project_epub`), delete projects (`delete_narratible_project`), and discover voices/runtimes (`list_available_voices`, `get_runtime_status`).
  - **Log Monitoring**: `tail_logs`, `watch_logs`, `get_log_cursor`.
  - **MCP Resources**: `narratible://logs/latest`, `narratible://projects`, `narratible://projects/{id}`, `narratible://projects/{id}/chapters/{id}`, `narratible://runtime/status`.
  - **MCP Prompts**: `diagnose_pipeline_error`, `audit_chapter_cleaning`.
  - **One-Click Config**: The Settings UI includes ready-to-paste JSON configuration generators for Claude Desktop, Cursor, and VS Code.

---

## Docker

Requires [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) and Docker Desktop with GPU enabled.

```powershell
docker compose up --build
```
Open **http://localhost**.

> First build is ~6 GB (PyTorch CUDA + kokoro + f5-tts). Subsequent builds use the cache.

### Docker log and polling controls

You can control request-log verbosity and task polling via environment variables in a root `.env` file.

1. Copy `.env.example` to `.env`.
2. Set values as needed:
   - `UVICORN_ACCESS_LOG=0` (backend request logs off, set to `1` to enable)
   - `NGINX_ACCESS_LOG=0` (frontend nginx access logs off, set to `1` to enable)
   - `VITE_TASK_POLL_INTERVAL_MS=2000` (frontend task polling interval in ms)

Apply notes:
- `UVICORN_ACCESS_LOG` and `NGINX_ACCESS_LOG` are runtime settings.
- `VITE_TASK_POLL_INTERVAL_MS` is a frontend build-time setting and requires rebuilding the frontend image.

Recommended after changing values:

```powershell
docker compose up --build -d
```

Project files, config, and the Voice Library persist in Docker named volumes (`projects_data`, `config_data`).  
The API is also available directly at **http://localhost:8000/docs** (Swagger UI).

---

## Kubernetes (Helm)

Deploy **narratible** on Kubernetes using the Helm chart published to GHCR OCI:

```bash
helm upgrade --install narratible oci://ghcr.io/ckchessmaster/charts/narratible \
  --namespace narratible --create-namespace
```

See [charts/narratible/README.md](charts/narratible/README.md) for GPU node prerequisites (including GTX 1080 Ti / Pascal `sm_61` 3.5 GB vGPU notes), node taints/tolerations, Longhorn PVC configuration, and ingress examples.

---



| Engine | Quality | Speed | Requires |
|---|---|---|---|
| Edge-TTS | Good | Instant | Internet |
| Kokoro-82M | Great | Fast (GPU) | Verified managed CUDA profile |
| F5-TTS Clone | Excellent | Moderate (GPU) | Optional managed profile and `.wav` sample |
| Chatterbox Clone | Excellent | Moderate (GPU) | Optional managed profile and voice sample |
| Qwen3-TTS Clone | Coming soon | Experimental | Disabled in the UI pending generation stabilization |

Local engines use narratible's audio-only text preparation layer before
synthesis. This expands high-confidence speech forms such as scripture ranges
(`Matthew 10:14-15` -> `Matthew 10, verses 14 through 15`), common
abbreviations (`etc.` -> `et cetera`), and units (`55 mph` -> `55 miles per
hour`) while preserving the original chapter text and EPUB output. Kokoro,
F5-TTS, Chatterbox, and Qwen3-TTS also receive shorter speech segments with explicit pauses between
sentences and paragraphs to improve long-form pacing.

Edge-TTS may still pronounce unusual domain text more naturally because the
hosted service has a larger proprietary text-normalization and prosody front
end. Kokoro has a lighter local pipeline, while F5-TTS, Chatterbox, and Qwen3-TTS prioritize
voice cloning, so narratible adds these deterministic speech cues locally.

### Voice Library with clone engines
1. Record a clean 10-15 second `.wav` clip of the voice you want to clone.
2. Open **Voice Library**, create a reusable voice, and test it before saving or using it.
3. Install the engine profile from **Settings > Local AI** when it becomes available.
4. Choose F5-TTS or Chatterbox and select the saved voice in Step 3. Dependency
   and model downloads remain outside the frozen app and can be repaired or removed independently.

The Qwen3-TTS backend integration is experimental and currently disabled in the
UI while generation stability is improved. Its optional runtime dependencies
remain available for development and compatibility work.

Chatterbox uses narration-tuned defaults (`cfg_weight=0.3`,
`exaggeration=0.5`), removes generated dead air at segment boundaries, and
applies the existing speed control with pitch-preserving time stretching. A
speed around `0.90x` to `0.95x` is a useful starting point for a fast reference
speaker. Its model (~3 GB) downloads into the standard Hugging Face cache on
first use.

Chatterbox is optional because its pinned ML dependencies may not match every
PyTorch installation. Install it separately after the core requirements:

```bash
python -m pip install -r backend/requirements-chatterbox.txt
```

Then install the PyTorch build recommended by the
[official selector](https://pytorch.org/get-started/locally/) for the target
machine. This is especially important for newer NVIDIA GPU generations.
Source checkouts use the selected CUDA device when available. The packaged
Windows app does not install CPU PyTorch as a fallback; unsupported systems keep
Edge-TTS and cloud functionality. These manual pip steps are only for source checkouts.

Qwen3-TTS is also installed separately because its package pins older shared ML
libraries than narratible. Install its support packages first, then install the
engine without dependencies:

```bash
python -m pip install -r backend/requirements-qwen3-tts.txt
python -m pip install --no-deps -c backend/constraints.txt "qwen-tts==0.1.1"
```

#### Optional AI reference cleanup

The Voice Library can create a denoised, bandwidth-restored copy of its active
reference clip with [Resemble Enhance](https://github.com/resemble-ai/resemble-enhance).
The source recording is always retained so you can compare the two or switch
back. This does not upload the recording to a service, but the model is
downloaded on first use and enhancement can take several minutes on CPU.

Resemble Enhance currently pins an older PyTorch release, which may conflict
with the PyTorch build used by F5-TTS. Install it in its own environment:

```bash
python3 -m venv .venv-voice-enhance
.venv-voice-enhance/bin/python -m pip install -r backend/requirements-voice-enhancement.txt
export NARRATIBLE_VOICE_ENHANCER_PYTHON="$PWD/.venv-voice-enhance/bin/python"
```

On Windows PowerShell, use `.venv-voice-enhance\Scripts\python.exe` for both
the install command and `NARRATIBLE_VOICE_ENHANCER_PYTHON`. Keep that variable
set in the environment that starts narratible. For a recent NVIDIA GPU, install
the compatible CUDA build of PyTorch in this enhancement environment using the
[official PyTorch selector](https://pytorch.org/get-started/locally/) after the
requirements step.

Resemble Enhance stays in this sidecar environment even in the packaged
Windows app because its pinned PyTorch version conflicts with the newer build
used by the bundled cloning engines. The installer includes the enhancement
worker and requirements file under
`%LOCALAPPDATA%\narratible\_internal\optional_runtime`; point the environment
variable at the sidecar environment's `python.exe`, never at
`narratible.exe`. Without that variable, the packaged app reports enhancement
as unavailable instead of accidentally relaunching itself.

The enhancement control supports **Auto**, **CUDA**, **Apple Metal (MPS)**, and
**CPU**. Auto tries narratible's selected CUDA device, then MPS, then CPU. If an
accelerator is detected but an operation is unsupported, Auto retries on CPU;
an explicitly selected device reports the error instead. CPU is the most
portable option. Resemble Enhance is optional: without this environment, all
existing Voice Library and cloning features continue to work unchanged.

Saved voices persist in the app data directory (`~/.narratible/voice_library` for local and Docker runs, `%APPDATA%\narratible\voice_library` for packaged Windows builds).

### Optional: LLM Text Cleanup
For better text extraction from complex PDFs, add an API key in **⚙ Settings**:
- [Gemini API key](https://aistudio.google.com/app/apikey) (free tier available)
- OpenAI API key (paid)

### Optional: Audiobookshelf Upload
Configure your server URL and API token in **⚙ Settings** to upload finished books directly.
