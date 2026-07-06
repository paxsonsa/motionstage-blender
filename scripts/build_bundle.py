#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ADDON_ROOT_FILES = ("__init__.py", "blender_manifest.toml")
ADDON_PACKAGE_DIR = "motionstage_blender"
REQUIRED_SDK_PACKAGE_ENTRY = "vendor/site-packages/motionstage_sdk/__init__.py"
NATIVE_EXTENSION_PREFIX = "vendor/site-packages/motionstage_sdk_rust"
NATIVE_EXTENSION_SUFFIXES = (".so", ".pyd", ".dylib")


def _manifest_version(repo_root: Path) -> str:
    manifest_path = repo_root / "blender_manifest.toml"
    content = manifest_path.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', content)
    version = match.group(1).strip() if match else ""
    if not version:
        raise ValueError(f"Missing version in {manifest_path}")
    return version


def _wheel_tags(wheel_path: Path) -> tuple[str, str]:
    stem = wheel_path.stem
    parts = stem.split("-")
    if len(parts) < 5:
        raise ValueError(f"Unexpected wheel file name: {wheel_path.name}")
    python_tag = parts[-3]
    platform_tag = parts[-1]
    return python_tag, platform_tag


def _resolve_wheel_path(
    bindings_wheel: Path | None,
    bindings_wheel_dir: Path | None,
    python_tag: str | None,
) -> Path:
    if bindings_wheel and bindings_wheel_dir:
        raise ValueError("Use either --bindings-wheel or --bindings-wheel-dir, not both")
    if not bindings_wheel and not bindings_wheel_dir:
        raise ValueError("One of --bindings-wheel or --bindings-wheel-dir is required")

    if bindings_wheel:
        if not bindings_wheel.exists():
            raise FileNotFoundError(f"Bindings wheel not found: {bindings_wheel}")
        return bindings_wheel

    assert bindings_wheel_dir is not None
    if not bindings_wheel_dir.exists():
        raise FileNotFoundError(f"Bindings wheel directory not found: {bindings_wheel_dir}")

    wheel_candidates = sorted(bindings_wheel_dir.glob("*.whl"))
    if not wheel_candidates:
        raise FileNotFoundError(f"No wheels found in {bindings_wheel_dir}")

    if python_tag:
        tagged = [wheel for wheel in wheel_candidates if f"-{python_tag}-" in wheel.name]
        if len(tagged) == 1:
            return tagged[0]
        if len(tagged) > 1:
            names = ", ".join(path.name for path in tagged)
            raise ValueError(f"Multiple wheels matched python tag '{python_tag}': {names}")

    if len(wheel_candidates) == 1:
        return wheel_candidates[0]

    names = ", ".join(path.name for path in wheel_candidates)
    raise ValueError(
        f"Multiple wheels found in {bindings_wheel_dir}; pass --bindings-wheel explicitly. Candidates: {names}"
    )


def _copy_addon_payload(repo_root: Path, staging_root: Path) -> None:
    for file_name in ADDON_ROOT_FILES:
        source_path = repo_root / file_name
        if not source_path.exists():
            raise FileNotFoundError(f"Required add-on file missing: {source_path}")
        shutil.copy2(source_path, staging_root / file_name)

    package_source = repo_root / ADDON_PACKAGE_DIR
    package_target = staging_root / ADDON_PACKAGE_DIR
    if not package_source.exists():
        raise FileNotFoundError(f"Required add-on package missing: {package_source}")
    shutil.copytree(
        package_source,
        package_target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )


def _expand_bindings_wheel(wheel_path: Path, staging_root: Path) -> None:
    site_packages = staging_root / "vendor" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as archive:
        archive.extractall(site_packages)


def _copy_python_sdk(python_sdk_dir: Path, staging_root: Path) -> None:
    """Copy Python packages from sdk_dir into vendor/site-packages.

    Looks for any top-level package directories (containing __init__.py)
    and copies each one, so motionstage_sdk (and any siblings) are importable
    alongside the compiled Rust extension.
    """
    site_packages = staging_root / "vendor" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    for candidate in sorted(python_sdk_dir.iterdir()):
        if candidate.is_dir() and (candidate / "__init__.py").exists():
            dest = site_packages / candidate.name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(
                candidate,
                dest,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )


def _write_bundle_zip(staging_root: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for source_path in sorted(staging_root.rglob("*")):
            if source_path.is_dir():
                continue
            relative_path = source_path.relative_to(staging_root).as_posix()
            if relative_path.endswith(".pyc") or "/__pycache__/" in f"/{relative_path}":
                continue
            archive.write(source_path, arcname=relative_path)


def build_bundle(
    repo_root: Path,
    wheel_path: Path,
    output_dir: Path,
    python_tag: str | None,
    python_sdk_dir: Path | None = None,
) -> Path:
    addon_version = _manifest_version(repo_root)
    wheel_python_tag, wheel_platform_tag = _wheel_tags(wheel_path)
    resolved_python_tag = python_tag or wheel_python_tag
    bundle_name = f"motionstage_blender-{addon_version}-{wheel_platform_tag}-{resolved_python_tag}.zip"
    bundle_path = output_dir / bundle_name

    with tempfile.TemporaryDirectory(prefix="motionstage-bundle-") as temp_dir:
        staging_root = Path(temp_dir) / "staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        _copy_addon_payload(repo_root, staging_root)
        _expand_bindings_wheel(wheel_path, staging_root)
        if python_sdk_dir is not None:
            _copy_python_sdk(python_sdk_dir, staging_root)
        _write_bundle_zip(staging_root, bundle_path)

    return bundle_path


def verify_bundle(bundle_path: Path) -> list[str]:
    """Return a list of problems with the bundle (empty when the bundle is complete).

    Checks that the pure-Python motionstage_sdk package and the native
    motionstage_sdk_rust extension are both vendored into the bundle.
    """
    if not bundle_path.exists():
        return [f"Bundle not found: {bundle_path}"]

    with zipfile.ZipFile(bundle_path) as archive:
        members = set(archive.namelist())

    problems: list[str] = []
    if REQUIRED_SDK_PACKAGE_ENTRY not in members:
        problems.append(f"missing {REQUIRED_SDK_PACKAGE_ENTRY}")
    native_extensions = [
        name
        for name in members
        if name.startswith(NATIVE_EXTENSION_PREFIX) and name.endswith(NATIVE_EXTENSION_SUFFIXES)
    ]
    if not native_extensions:
        problems.append(
            f"missing native extension {NATIVE_EXTENSION_PREFIX}*"
            f"{{{', '.join(NATIVE_EXTENSION_SUFFIXES)}}}"
        )
    return problems


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a distributable bundle zip that includes the Blender add-on and MotionStage Python bindings."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Path to the motionstage-blender repository root.",
    )
    parser.add_argument(
        "--bindings-wheel",
        type=Path,
        help="Path to a MotionStage bindings wheel (.whl).",
    )
    parser.add_argument(
        "--bindings-wheel-dir",
        type=Path,
        help="Directory containing MotionStage bindings wheel(s).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="Directory where the bundled zip is written.",
    )
    parser.add_argument(
        "--python-tag",
        default="",
        help="Optional python tag to embed in output name (for example: cp311).",
    )
    parser.add_argument(
        "--python-sdk-dir",
        type=Path,
        help="Directory containing the Python SDK source (e.g. python/). "
             "Top-level packages found here (directories with __init__.py) are "
             "copied into vendor/site-packages alongside the compiled extension.",
    )
    parser.add_argument(
        "--verify-bundle",
        type=Path,
        help="Verify that an existing bundle zip vendors the motionstage_sdk "
             "package and the native motionstage_sdk_rust extension, then exit.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()

    if args.verify_bundle:
        bundle_path = args.verify_bundle.resolve()
        problems = verify_bundle(bundle_path)
        if problems:
            print(f"Bundle verification failed for {bundle_path}:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        print(f"Bundle verification OK: {bundle_path}")
        return 0

    python_tag = args.python_tag.strip() or None
    wheel_path = _resolve_wheel_path(
        bindings_wheel=args.bindings_wheel,
        bindings_wheel_dir=args.bindings_wheel_dir,
        python_tag=python_tag,
    )
    python_sdk_dir = args.python_sdk_dir.resolve() if args.python_sdk_dir else None
    bundle_path = build_bundle(
        repo_root=args.repo_root.resolve(),
        wheel_path=wheel_path.resolve(),
        output_dir=args.output_dir.resolve(),
        python_tag=python_tag,
        python_sdk_dir=python_sdk_dir,
    )
    print(str(bundle_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
