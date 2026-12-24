"""Regression tests: container runtime-state paths must be writable.

The backend resolves LOG_DIR/RUNTIME_DIR (rotating logs, task snapshots, MCP
tokens, engine manifest) under NARRATIBLE_APP_DATA_DIR
(backend/app/runtime_state.py). The hardened images/chart/compose run as a
non-root user (UID 10001) with a read-only root filesystem, where the /app
fallback (/app/logs, /app/runtime) is unwritable — configure_logging() would
crash at import time with OSError (read-only FS) or PermissionError. These
tests pin the env wiring in backend/Dockerfile, the Helm chart, and
docker-compose.yml, and verify the override mechanism itself.
"""

from __future__ import annotations

import importlib
import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
CHART_DIR = REPO_ROOT / "charts" / "narratible"

APP_DATA_DIR_ENV = "NARRATIBLE_APP_DATA_DIR"
CONTAINER_APP_DATA_DIR = "/home/narratible/.narratible"


def _read(path: Path) -> str:
    """Read a repo file with normalized line endings (checkout may be CRLF)."""
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_app_data_dir_env_override_redirects_runtime_paths(monkeypatch, tmp_path):
    """NARRATIBLE_APP_DATA_DIR must redirect logs/runtime state and make
    configure_logging() succeed against it — the read-only-root-FS startup
    crash regression (OSError: [Errno 30] Read-only file system: '/app/logs').
    """
    from app import logging_config, runtime_state

    data_dir = tmp_path / "config-volume" / ".narratible"
    monkeypatch.setenv(APP_DATA_DIR_ENV, str(data_dir))
    try:
        # Re-import both modules so their module-level constants pick up the
        # override (logging_config binds LOG_DIR/LOG_FILE via from-import).
        state = importlib.reload(runtime_state)
        config = importlib.reload(logging_config)

        assert state.APP_DATA_DIR == data_dir
        assert data_dir.is_dir()  # _app_data_dir() mkdir(parents=True, ...)
        assert state.RUNTIME_DIR == data_dir / "runtime"
        assert state.LOG_DIR == data_dir / "logs"
        assert state.LOG_FILE == data_dir / "logs" / "narratible.log"
        assert state.TASKS_FILE == data_dir / "runtime" / "tasks.json"

        # Task snapshots must land under the override, never under /app.
        state.save_task_snapshot({"task-1": {"status": "running"}})
        assert (data_dir / "runtime" / "tasks.json").exists()
        assert state.load_task_snapshot()["tasks"]["task-1"]["status"] == "running"

        # configure_logging() is what crashed at startup in the hardened
        # containers: it must create LOG_DIR and write the rotating log file.
        root_logger = logging.getLogger()
        saved_handlers = list(root_logger.handlers)
        for handler in saved_handlers:
            root_logger.removeHandler(handler)
        try:
            config.configure_logging()
            root_logger.info("container-startup-probe")
            assert state.LOG_FILE.exists()
            assert "container-startup-probe" in state.LOG_FILE.read_text(encoding="utf-8")
        finally:
            for handler in list(root_logger.handlers):
                if handler not in saved_handlers:
                    root_logger.removeHandler(handler)
                    handler.close()  # release the tmp log file (Windows locks)
            for handler in saved_handlers:
                if handler not in root_logger.handlers:
                    root_logger.addHandler(handler)
    finally:
        # Restore module state for the rest of the session: drop the env var
        # first so the reloads re-resolve the defaults (order matters —
        # logging_config from-imports LOG_DIR/LOG_FILE from runtime_state).
        monkeypatch.delenv(APP_DATA_DIR_ENV, raising=False)
        importlib.reload(runtime_state)
        importlib.reload(logging_config)


def test_backend_dockerfile_redirects_app_data_dir_to_writable_home():
    dockerfile = _read(BACKEND_DIR / "Dockerfile")

    # The image must set the override so even a bare `docker run` (no
    # compose/Helm) keeps logs/runtime state off the root-owned /app tree.
    assert re.search(
        rf"^ENV {APP_DATA_DIR_ENV}={re.escape(CONTAINER_APP_DATA_DIR)}$",
        dockerfile,
        re.M,
    ), "backend image must set NARRATIBLE_APP_DATA_DIR under the writable home"
    # The directory must pre-exist and be owned by the runtime user so a
    # fresh named volume (docker-compose `config_data`) inherits 10001:10001
    # ownership instead of root.
    assert re.search(r"mkdir -p [^\n]*/home/narratible/\.narratible", dockerfile)
    assert re.search(r"chown -R 10001:10001 [^\n]*/home/narratible", dockerfile)
    assert re.search(r"^USER 10001:10001$", dockerfile, re.M)


def test_helm_backend_deployment_sets_app_data_dir_env():
    template = _read(CHART_DIR / "templates" / "backend-deployment.yaml")

    # The Deployment must point runtime state at the writable config PVC (the
    # same volume HOME uses) instead of the read-only /app fallback.
    assert re.search(
        r"- name: NARRATIBLE_APP_DATA_DIR\s*\n"
        r"\s*value: \{\{ printf \"%s/\.narratible\" "
        r"\.Values\.backend\.persistence\.config\.mountPath \| quote \}\}",
        template,
    ), (
        "backend Deployment must derive NARRATIBLE_APP_DATA_DIR from "
        "backend.persistence.config.mountPath"
    )
    # The default config mount must be the non-root home the image chowns,
    # so the derived path is writable under fsGroup 10001.
    values = _read(CHART_DIR / "values.yaml")
    assert "mountPath: /home/narratible" in values


def test_docker_compose_sets_app_data_dir_in_config_volume():
    compose = _read(REPO_ROOT / "docker-compose.yml")

    # Same path as the image default; must sit inside the writable named
    # volume mount (config_data:/home/narratible), not the root-owned /app.
    assert f"- {APP_DATA_DIR_ENV}={CONTAINER_APP_DATA_DIR}" in compose
    assert "config_data:/home/narratible" in compose