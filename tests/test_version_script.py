from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _write_fixture_repo(
    repo_root: Path,
    version: str = "0.1.0",
    manifest_blender_min: str = "4.2.0",
    addon_blender: str = "4.2.0",
) -> None:
    (repo_root / "motionstage_blender").mkdir(parents=True, exist_ok=True)
    (repo_root / "blender_manifest.toml").write_text(
        f'schema_version = "1.0.0"\nversion = "{version}"\n'
        f'blender_version_min = "{manifest_blender_min}"\n',
        encoding="utf-8",
    )
    (repo_root / "pyproject.toml").write_text(
        "[project]\n"
        f'version = "{version}"\n',
        encoding="utf-8",
    )
    (repo_root / "motionstage_blender" / "__init__.py").write_text(
        "bl_info = {\n"
        f'    "version": ({version.replace(".", ", ")}),\n'
        f'    "blender": ({addon_blender.replace(".", ", ")}),\n'
        "}\n",
        encoding="utf-8",
    )


def test_version_script_updates_all_version_sources(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _write_fixture_repo(repo_root, version="0.1.0")

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "version.py"
    subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--repo-root",
            str(repo_root),
            "--set",
            "0.2.0",
        ],
        check=True,
    )

    assert 'version = "0.2.0"' in (repo_root / "blender_manifest.toml").read_text(encoding="utf-8")
    assert 'version = "0.2.0"' in (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert '"version": (0, 2, 0),' in (repo_root / "motionstage_blender" / "__init__.py").read_text(
        encoding="utf-8"
    )


def test_version_script_rejects_mismatched_tag(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _write_fixture_repo(repo_root, version="0.1.0")

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "version.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--repo-root",
            str(repo_root),
            "--check-tag",
            "v0.1.1",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "does not match repository version" in result.stderr


def test_version_script_rejects_blender_min_version_mismatch(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _write_fixture_repo(
        repo_root,
        version="0.1.0",
        manifest_blender_min="4.2.0",
        addon_blender="4.0.0",
    )

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "version.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--repo-root",
            str(repo_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "Blender minimum version mismatch" in result.stderr


def test_version_script_accepts_matching_blender_min_version(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _write_fixture_repo(repo_root, version="0.1.0")

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "version.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--repo-root",
            str(repo_root),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "Version OK" in result.stdout
