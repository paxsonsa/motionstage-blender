from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path


def _create_fake_bindings_wheel(path: Path, include_native: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("motionstage_sdk/__init__.py", "__version__ = '0.1.0'\n")
        if include_native:
            archive.writestr("motionstage_sdk_rust.abi3.so", b"\x7fELF-fake-native-extension")
        archive.writestr(
            "motionstage_sdk_python-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: motionstage-sdk-python\nVersion: 0.1.0\n",
        )
        archive.writestr(
            "motionstage_sdk_python-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: false\nTag: cp311-abi3-manylinux_2_17_x86_64\n",
        )


def _create_python_sdk_dir(base_dir: Path) -> Path:
    sdk_dir = base_dir / "python"
    package_dir = sdk_dir / "motionstage_sdk"
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    (package_dir / "server.py").write_text("class MotionStageServer:\n    pass\n", encoding="utf-8")
    return sdk_dir


def _run_build_bundle(args: list[str]) -> subprocess.CompletedProcess[str]:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "build_bundle.py"
    return subprocess.run(
        [sys.executable, str(script_path), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_build_bundle_script_includes_addon_and_bindings(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = tmp_path / "dist"
    wheel_path = (
        tmp_path
        / "wheels"
        / "motionstage_sdk_python-0.1.0-cp311-abi3-manylinux_2_17_x86_64.whl"
    )
    _create_fake_bindings_wheel(wheel_path)

    result = _run_build_bundle(
        [
            "--repo-root",
            str(repo_root),
            "--bindings-wheel",
            str(wheel_path),
            "--output-dir",
            str(output_dir),
            "--python-tag",
            "cp311",
        ]
    )
    assert result.returncode == 0, result.stderr
    bundle_path = Path(result.stdout.strip())
    assert bundle_path.exists()

    with zipfile.ZipFile(bundle_path) as archive:
        members = set(archive.namelist())

    assert "__init__.py" in members
    assert "blender_manifest.toml" in members
    assert "motionstage_blender/__init__.py" in members
    assert "vendor/site-packages/motionstage_sdk/__init__.py" in members
    assert "vendor/site-packages/motionstage_sdk_rust.abi3.so" in members
    assert all(not name.endswith(".pyc") for name in members)
    assert all("__pycache__/" not in name for name in members)


def test_build_bundle_script_vendors_python_sdk_dir(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = tmp_path / "dist"
    wheel_path = (
        tmp_path
        / "wheels"
        / "motionstage_sdk_python-0.1.0-cp311-abi3-manylinux_2_17_x86_64.whl"
    )
    # Simulate the real wheel: native extension only, no pure-Python package.
    wheel_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("motionstage_sdk_rust.abi3.so", b"\x7fELF-fake-native-extension")
        archive.writestr(
            "motionstage_sdk_python-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: motionstage-sdk-python\nVersion: 0.1.0\n",
        )
    sdk_dir = _create_python_sdk_dir(tmp_path)

    result = _run_build_bundle(
        [
            "--repo-root",
            str(repo_root),
            "--bindings-wheel",
            str(wheel_path),
            "--output-dir",
            str(output_dir),
            "--python-tag",
            "cp311",
            "--python-sdk-dir",
            str(sdk_dir),
        ]
    )
    assert result.returncode == 0, result.stderr
    bundle_path = Path(result.stdout.strip())

    with zipfile.ZipFile(bundle_path) as archive:
        members = set(archive.namelist())

    assert "vendor/site-packages/motionstage_sdk/__init__.py" in members
    assert "vendor/site-packages/motionstage_sdk/server.py" in members
    assert "vendor/site-packages/motionstage_sdk_rust.abi3.so" in members


def test_verify_bundle_accepts_complete_bundle(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = tmp_path / "dist"
    wheel_path = (
        tmp_path
        / "wheels"
        / "motionstage_sdk_python-0.1.0-cp311-abi3-manylinux_2_17_x86_64.whl"
    )
    _create_fake_bindings_wheel(wheel_path)

    build_result = _run_build_bundle(
        [
            "--repo-root",
            str(repo_root),
            "--bindings-wheel",
            str(wheel_path),
            "--output-dir",
            str(output_dir),
            "--python-tag",
            "cp311",
        ]
    )
    assert build_result.returncode == 0, build_result.stderr
    bundle_path = Path(build_result.stdout.strip())

    verify_result = _run_build_bundle(["--verify-bundle", str(bundle_path)])
    assert verify_result.returncode == 0, verify_result.stderr
    assert "Bundle verification OK" in verify_result.stdout


def test_verify_bundle_rejects_bundle_missing_python_sdk(tmp_path: Path):
    bundle_path = tmp_path / "incomplete-bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__init__.py", "")
        archive.writestr("vendor/site-packages/motionstage_sdk_rust.abi3.so", b"fake")

    result = _run_build_bundle(["--verify-bundle", str(bundle_path)])
    assert result.returncode == 1
    assert "vendor/site-packages/motionstage_sdk/__init__.py" in result.stderr


def test_verify_bundle_rejects_bundle_missing_native_extension(tmp_path: Path):
    bundle_path = tmp_path / "incomplete-bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__init__.py", "")
        archive.writestr("vendor/site-packages/motionstage_sdk/__init__.py", "")

    result = _run_build_bundle(["--verify-bundle", str(bundle_path)])
    assert result.returncode == 1
    assert "motionstage_sdk_rust" in result.stderr
