"""Regression tests for dependency security pins and Chatterbox cleanup."""

from __future__ import annotations

from pathlib import Path
import re
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
RUNTIME_PROFILES_DIR = BACKEND_DIR / "runtime_profiles"


def _parse_version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for segment in str(version).split("."):
        match = re.match(r"(\d+)", segment)
        if not match:
            break
        parts.append(int(match.group(1)))
    return tuple(parts)


def _parse_constraints() -> dict[str, str]:
    pins: dict[str, str] = {}
    constraints_path = BACKEND_DIR / "constraints.txt"
    for raw_line in constraints_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^;\s]+)", line)
        if match:
            name = match.group(1).lower().replace("_", "-")
            pins[name] = match.group(2)
    return pins


def test_constraints_pins_patched_versions_and_excludes_orjson():
    pins = _parse_constraints()

    assert "orjson" not in pins
    assert _parse_version_tuple(pins["brotli"]) >= (1, 2, 1)
    assert _parse_version_tuple(pins["certifi"]) >= (2026, 10, 18)
    assert _parse_version_tuple(pins["pillow"]) >= (13, 0, 0)
    assert _parse_version_tuple(pins["gradio"]) >= (6, 32, 0)
    assert _parse_version_tuple(pins["meteorjson"]) >= (3, 13, 0)
    # CVE remediation pins (58-finding sweep)
    assert _parse_version_tuple(pins["accelerate"]) >= (1, 16, 0)
    assert _parse_version_tuple(pins["transformers"]) >= (5, 27, 1)
    # transformers 5.27.x requires huggingface-hub >= 2.4
    assert _parse_version_tuple(pins["huggingface-hub"]) >= (2, 4, 0)


def test_no_git_pinned_transformers_anywhere_in_backend():
    forbidden = "a530903e4e61784ca980bdbbca187f2b4db5ed59"
    candidates = [
        BACKEND_DIR / "constraints.txt",
        *sorted(BACKEND_DIR.glob("requirements*.txt")),
        *sorted(RUNTIME_PROFILES_DIR.glob("*/pyproject.toml")),
    ]
    for path in candidates:
        assert forbidden not in path.read_text(encoding="utf-8"), (
            f"{path} still pins the vulnerable transformers git commit"
        )


def test_dockerfile_restores_security_pins_and_uninstalls_orjson_after_chatterbox():
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    chatterbox_pos = dockerfile.find("requirements-chatterbox.txt")
    assert chatterbox_pos != -1
    after_chatterbox = dockerfile[chatterbox_pos:]

    restore_match = re.search(
        r"pip install[^\n]*(?:\\\n[^\n]*)*-c constraints\.txt[^\n]*(?:\\\n[^\n]*)*",
        after_chatterbox,
    )
    assert restore_match is not None
    # Verify all three patched pins are restored in a single pip install -c constraints.txt after chatterbox
    install_section = after_chatterbox[: after_chatterbox.find("pip uninstall")]
    assert "-c constraints.txt" in install_section
    assert "brotli==1.2.1" in install_section
    assert "certifi==2026.11.20" in install_section
    assert "pillow==13.0.0" in install_section

    uninstall_match = re.search(r"pip uninstall\s+-y([^\n\\]*)", after_chatterbox)
    assert uninstall_match is not None
    uninstalled = uninstall_match.group(1)
    assert re.search(r"\btorchcodec\b", uninstalled)
    assert re.search(r"\borjson\b", uninstalled)


def test_runtime_profile_locks_exclude_orjson_and_pin_patched_versions():
    for profile in ("chatterbox", "embedded-llm", "f5-tts", "kokoro"):
        lock_path = RUNTIME_PROFILES_DIR / profile / "uv.lock"
        raw_text = lock_path.read_text(encoding="utf-8")
        assert "+cpu" not in raw_text
        assert "/whl/cpu" not in raw_text

        data = tomllib.loads(raw_text)
        packages = {pkg["name"]: pkg for pkg in data.get("package", [])}

        assert "orjson" not in packages
        assert packages["torch"]["version"] == "2.11.0+cu128"
        # huggingface-hub 2.x (required by transformers 5.27.x) uses the
        # httpx2/truststore stack, so embedded-llm no longer pulls certifi.
        if "certifi" in packages:
            assert _parse_version_tuple(packages["certifi"]["version"]) >= (2026, 10, 18)

        # CVE remediation floors (58-finding sweep)
        assert _parse_version_tuple(packages["transformers"]["version"]) >= (5, 27, 1)
        assert _parse_version_tuple(packages["setuptools"]["version"]) >= (84, 1, 0)
        assert _parse_version_tuple(packages["filelock"]["version"]) >= (4, 7, 0)
        assert _parse_version_tuple(packages["safetensors"]["version"]) >= (0, 8, 0)
        if profile == "chatterbox":
            # CVE-2026-44513 / CVE-2026-45804 (trust_remote_code RCE bypass)
            assert _parse_version_tuple(packages["diffusers"]["version"]) >= (0, 43, 0)
        if profile in ("embedded-llm", "f5-tts"):
            # CVE-2026-69112
            assert _parse_version_tuple(packages["accelerate"]["version"]) >= (1, 16, 0)

        if profile in ("chatterbox", "f5-tts"):
            assert _parse_version_tuple(packages["brotli"]["version"]) >= (1, 2, 1)
            assert _parse_version_tuple(packages["pillow"]["version"]) >= (13, 0, 0)
            assert _parse_version_tuple(packages["gradio"]["version"]) >= (6, 32, 0)
            assert "meteorjson" in packages


def test_readme_manual_install_cleans_up_chatterbox_leftovers():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    chatterbox_pos = readme.find("requirements-chatterbox.txt")
    assert chatterbox_pos != -1
    after_chatterbox = readme[chatterbox_pos:]

    assert "brotli==1.2.1" in after_chatterbox
    assert "certifi==2026.11.20" in after_chatterbox
    assert "pillow==13.0.0" in after_chatterbox
    assert re.search(r"pip uninstall\s+-y\s+[^\n]*\borjson\b", after_chatterbox)
