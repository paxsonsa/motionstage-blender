from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path


def _create_fake_bindings_wheel(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("motionstage_sdk/__init__.py", "__version__ = '0.1.0'\n")
        archive.writestr(
            "motionstage_sdk_python-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: motionstage-sdk-python\nVersion: 0.1.0\n",
        )
        archive.writestr(
            "motionstage_sdk_python-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: false\nTag: cp311-abi3-manylinux_2_17_x86_64\n",
        )


def test_build_bundle_script_includes_addon_and_bindings(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "scripts" / "build_bundle.py"
    output_dir = tmp_path / "dist"
    wheel_path = (
        tmp_path
        / "wheels"
        / "motionstage_sdk_python-0.1.0-cp311-abi3-manylinux_2_17_x86_64.whl"
    )
    _create_fake_bindings_wheel(wheel_path)

    result = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--repo-root",
            str(repo_root),
            "--bindings-wheel",
            str(wheel_path),
            "--output-dir",
            str(output_dir),
            "--python-tag",
            "cp311",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    bundle_path = Path(result.stdout.strip())
    assert bundle_path.exists()

    with zipfile.ZipFile(bundle_path) as archive:
        members = set(archive.namelist())

    assert "__init__.py" in members
    assert "blender_manifest.toml" in members
    assert "motionstage_blender/__init__.py" in members
    assert "vendor/site-packages/motionstage_sdk/__init__.py" in members
    assert all(not name.endswith(".pyc") for name in members)
    assert all("__pycache__/" not in name for name in members)
