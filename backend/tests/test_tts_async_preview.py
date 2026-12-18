"""Tests for async_mode voice previews and preview-audio retrieval (v1.9.1).

async_mode lets the preview endpoints return 202 immediately (so proxies like
Cloudflare never cut a request open across a cold model download) while the
synthesis runs as a background task; the browser then polls the task and
fetches the finished audio from /api/tts/preview-audio/{task_id}. The
synchronous FileResponse behavior remains the default for direct API callers.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks
from fastapi.responses import FileResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main, projects  # noqa: E402


def _project(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    return projects.create_project("Book", "Author").id


def _fake_synthesize(monkeypatch):
    async def fake(text, output_path, **kwargs):
        output_path.write_bytes(b"fake-audio")
        progress_cb = kwargs.get("progress_cb")
        if progress_cb:
            progress_cb("Synthesizing…", 42)

    monkeypatch.setattr(main, "synthesize_speech", fake)


def _isolate_state(monkeypatch):
    monkeypatch.setattr(main, "_tasks", {})
    monkeypatch.setattr(main, "_preview_audio_files", {})


def test_tts_preview_sync_mode_returns_audio_unchanged(tmp_path, monkeypatch):
    project_id = _project(tmp_path, monkeypatch)
    _fake_synthesize(monkeypatch)
    _isolate_state(monkeypatch)

    req = main.PreviewRequest(
        text="Hello.", engine="kokoro", voice="af_heart", async_mode=False
    )
    response = asyncio.run(main.tts_preview(project_id, req, BackgroundTasks()))

    assert isinstance(response, FileResponse)
    assert Path(response.path).read_bytes() == b"fake-audio"
    assert main._preview_audio_files == {}


def test_tts_preview_async_mode_returns_202_then_serves_audio(tmp_path, monkeypatch):
    project_id = _project(tmp_path, monkeypatch)
    _fake_synthesize(monkeypatch)
    _isolate_state(monkeypatch)

    req = main.PreviewRequest(
        text="Hello.", engine="kokoro", voice="af_heart", async_mode=True
    )
    bg = BackgroundTasks()
    response = asyncio.run(main.tts_preview(project_id, req, bg))

    assert response.status_code == 202
    payload = json.loads(response.body)
    task_id = payload["task_id"]
    assert payload["audio_url"] == f"/api/tts/preview-audio/{task_id}"
    assert main._tasks[task_id]["status"] == "running"
    assert main._preview_audio_files == {}

    asyncio.run(bg())
    assert main._tasks[task_id]["status"] == "done"
    assert main._tasks[task_id]["progress"] == 100
    assert task_id in main._preview_audio_files

    audio = asyncio.run(main.api_get_preview_audio(task_id))
    assert isinstance(audio, FileResponse)
    assert Path(audio.path).read_bytes() == b"fake-audio"
    # The registry entry survives until the response is sent (FileResponse
    # streams lazily), then background() consumes it and a repeat fetch 404s.
    assert task_id in main._preview_audio_files
    asyncio.run(audio.background())
    assert task_id not in main._preview_audio_files
    with pytest.raises(Exception) as exc_info:
        asyncio.run(main.api_get_preview_audio(task_id))
    assert exc_info.value.status_code == 404


def test_tts_preview_async_mode_marks_task_error_on_failure(tmp_path, monkeypatch):
    project_id = _project(tmp_path, monkeypatch)

    def failing(text, output_path, **kwargs):
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(main, "synthesize_speech", failing)
    _isolate_state(monkeypatch)

    req = main.PreviewRequest(
        text="Hello.", engine="kokoro", voice="af_heart", async_mode=True
    )
    bg = BackgroundTasks()
    response = asyncio.run(main.tts_preview(project_id, req, bg))
    task_id = json.loads(response.body)["task_id"]

    asyncio.run(bg())
    task = main._tasks[task_id]
    assert task["status"] == "error"
    assert "engine exploded" in task["message"]


def test_tts_preview_async_mode_validates_voices_synchronously(tmp_path, monkeypatch):
    project_id = _project(tmp_path, monkeypatch)
    _isolate_state(monkeypatch)

    def failing(text, output_path, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("synthesis should not start for an invalid voice")

    monkeypatch.setattr(main, "synthesize_speech", failing)
    monkeypatch.setattr(
        main,
        "get_library_voice",
        lambda voice_id: SimpleNamespace(
            id=voice_id,
            name="Other",
            engine="f5-tts",
            engine_configured=True,
            provider_voice_id="",
            reference_text=None,
            speed=1.0,
            temperature=0.7,
            exaggeration=0.5,
            cfg_weight=0.3,
        ),
    )

    req = main.PreviewRequest(
        text="Hello.", engine="kokoro", voice="lib-1", async_mode=True
    )
    with pytest.raises(Exception) as exc_info:
        asyncio.run(main.tts_preview(project_id, req, BackgroundTasks()))
    assert exc_info.value.status_code == 400
    assert main._tasks == {}


def test_test_draft_async_mode_cleans_temp_dir_after_fetch(monkeypatch):
    _fake_synthesize(monkeypatch)
    _isolate_state(monkeypatch)

    bg = BackgroundTasks()
    response = asyncio.run(
        main.api_test_voice_library_draft(
            bg,
            text="Hello.",
            reference_text="",
            engine="edge-tts",
            provider_voice_id="en-US-AriaNeural",
            speed=1.0,
            temperature=0.7,
            exaggeration=0.5,
            cfg_weight=0.3,
            preview_task_id="",
            async_mode=True,
            file=None,
        )
    )
    assert response.status_code == 202
    task_id = json.loads(response.body)["task_id"]

    asyncio.run(bg())
    assert main._tasks[task_id]["status"] == "done"

    audio = asyncio.run(main.api_get_preview_audio(task_id))
    assert audio.background is not None
    temp_dir = Path(audio.path).parent
    assert temp_dir.name.startswith("narratible_voice_test_")
    # Regression: the temp dir and audio file must still exist when the
    # FileResponse is returned — deleting before the response is streamed
    # truncated draft previews to nothing.
    assert temp_dir.exists()
    assert Path(audio.path).read_bytes() == b"fake-audio"
    assert task_id in main._preview_audio_files
    asyncio.run(audio.background())
    assert not temp_dir.exists()
    assert task_id not in main._preview_audio_files


def test_test_draft_async_mode_cleans_temp_dir_on_error(monkeypatch):
    def failing(text, output_path, **kwargs):
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(main, "synthesize_speech", failing)
    _isolate_state(monkeypatch)

    bg = BackgroundTasks()
    response = asyncio.run(
        main.api_test_voice_library_draft(
            bg,
            text="Hello.",
            reference_text="",
            engine="edge-tts",
            provider_voice_id="en-US-AriaNeural",
            speed=1.0,
            temperature=0.7,
            exaggeration=0.5,
            cfg_weight=0.3,
            preview_task_id="",
            async_mode=True,
            file=None,
        )
    )
    task_id = json.loads(response.body)["task_id"]
    asyncio.run(bg())

    assert main._tasks[task_id]["status"] == "error"
    assert main._preview_audio_files == {}


def test_test_draft_async_mode_validates_synchronously(monkeypatch):
    _isolate_state(monkeypatch)

    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            main.api_test_voice_library_draft(
                BackgroundTasks(),
                text="Hello.",
                reference_text="",
                engine="f5-tts",
                provider_voice_id="",
                speed=1.0,
                temperature=0.7,
                exaggeration=0.5,
                cfg_weight=0.3,
                preview_task_id="",
                async_mode=True,
                file=None,
            )
        )
    assert exc_info.value.status_code == 400
    assert main._tasks == {}


def test_library_voice_test_async_mode_returns_202_then_serves_audio(tmp_path, monkeypatch):
    _fake_synthesize(monkeypatch)
    _isolate_state(monkeypatch)
    preview_path = tmp_path / "library-preview.mp3"
    monkeypatch.setattr(main, "get_library_voice_preview_path", lambda voice_id: preview_path)
    monkeypatch.setattr(
        main,
        "get_library_voice",
        lambda voice_id: SimpleNamespace(
            id=voice_id,
            name="Narrator",
            engine="kokoro",
            engine_configured=True,
            provider_voice_id="af_heart",
            reference_text=None,
            speed=1.0,
            temperature=0.7,
            exaggeration=0.5,
            cfg_weight=0.3,
        ),
    )

    req = main.VoiceLibraryTestRequest(text="Hello.", async_mode=True)
    bg = BackgroundTasks()
    response = asyncio.run(main.api_test_voice_library_item("voice-1", req, bg))

    assert response.status_code == 202
    task_id = json.loads(response.body)["task_id"]
    asyncio.run(bg())
    assert main._tasks[task_id]["status"] == "done"

    audio = asyncio.run(main.api_get_preview_audio(task_id))
    assert Path(audio.path) == preview_path
    # Library previews persist on disk (no temp dir to clean), but the fetch
    # still consumes the registry entry after the response is sent.
    assert audio.background is not None
    assert task_id in main._preview_audio_files
    asyncio.run(audio.background())
    assert task_id not in main._preview_audio_files
    assert preview_path.exists()


def test_register_preview_audio_evicts_oldest_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_preview_audio_files", {})
    paths = []
    for index in range(main._PREVIEW_AUDIO_MAX_ENTRIES + 1):
        path = tmp_path / f"preview-{index}.mp3"
        path.write_bytes(b"x")
        paths.append(path)
        main._register_preview_audio(f"task-{index}", path)

    assert len(main._preview_audio_files) == main._PREVIEW_AUDIO_MAX_ENTRIES
    assert "task-0" not in main._preview_audio_files
    assert f"task-{main._PREVIEW_AUDIO_MAX_ENTRIES}" in main._preview_audio_files


def test_register_preview_audio_removes_temp_dirs_of_evicted_drafts(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_preview_audio_files", {})
    temp_dir = tmp_path / "draft"
    temp_dir.mkdir()
    preview_path = temp_dir / "voice-preview.mp3"
    preview_path.write_bytes(b"x")
    main._register_preview_audio("draft-task", preview_path, cleanup_dir=temp_dir)

    # Force eviction by filling the registry past its cap.
    for index in range(main._PREVIEW_AUDIO_MAX_ENTRIES):
        filler = tmp_path / f"filler-{index}.mp3"
        filler.write_bytes(b"x")
        main._register_preview_audio(f"filler-{index}", filler)

    assert "draft-task" not in main._preview_audio_files
    assert not temp_dir.exists()