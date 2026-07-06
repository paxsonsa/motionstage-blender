#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
TAG_RE = re.compile(r"^(?:refs/tags/)?v?(\d+\.\d+\.\d+)$")


@dataclass(frozen=True)
class VersionState:
    manifest: str
    pyproject: str
    addon: str
    manifest_blender_min: str
    addon_blender: str

    def unique_versions(self) -> set[str]:
        return {self.manifest, self.pyproject, self.addon}

    def canonical(self) -> str:
        return self.manifest


def _require_semver(value: str) -> str:
    candidate = value.strip()
    if not SEMVER_RE.match(candidate):
        raise ValueError(f"Invalid version '{value}'. Expected semantic version like 0.2.0")
    return candidate


def _extract(content: str, pattern: re.Pattern[str], path: Path) -> str:
    match = pattern.search(content)
    if not match:
        raise ValueError(f"Could not find version in {path}")
    return match.group(1).strip()


def read_state(repo_root: Path) -> VersionState:
    manifest_path = repo_root / "blender_manifest.toml"
    pyproject_path = repo_root / "pyproject.toml"
    addon_init_path = repo_root / "motionstage_blender" / "__init__.py"

    manifest_content = manifest_path.read_text(encoding="utf-8")
    pyproject_content = pyproject_path.read_text(encoding="utf-8")
    addon_content = addon_init_path.read_text(encoding="utf-8")

    manifest_version = _extract(
        manifest_content,
        re.compile(r'(?m)^version\s*=\s*"([^"]+)"\s*$'),
        manifest_path,
    )
    pyproject_version = _extract(
        pyproject_content,
        re.compile(r'(?m)^version\s*=\s*"([^"]+)"\s*$'),
        pyproject_path,
    )
    addon_match = re.search(r'(?m)^(\s*"version"\s*:\s*)\((\d+),\s*(\d+),\s*(\d+)\),\s*$', addon_content)
    if not addon_match:
        raise ValueError(f"Could not find bl_info version tuple in {addon_init_path}")
    addon_version = ".".join((addon_match.group(2), addon_match.group(3), addon_match.group(4)))

    manifest_blender_min = _extract(
        manifest_content,
        re.compile(r'(?m)^blender_version_min\s*=\s*"([^"]+)"\s*$'),
        manifest_path,
    )
    addon_blender_match = re.search(
        r'(?m)^\s*"blender"\s*:\s*\((\d+),\s*(\d+),\s*(\d+)\),\s*$', addon_content
    )
    if not addon_blender_match:
        raise ValueError(f"Could not find bl_info blender tuple in {addon_init_path}")
    addon_blender = ".".join(addon_blender_match.groups())

    return VersionState(
        manifest=manifest_version,
        pyproject=pyproject_version,
        addon=addon_version,
        manifest_blender_min=manifest_blender_min,
        addon_blender=addon_blender,
    )


def _replace_one(content: str, pattern: re.Pattern[str], replacement: str, path: Path) -> str:
    updated, count = pattern.subn(replacement, content, count=1)
    if count != 1:
        raise ValueError(f"Expected one replacement in {path}, found {count}")
    return updated


def set_version(repo_root: Path, version: str) -> None:
    normalized = _require_semver(version)
    manifest_path = repo_root / "blender_manifest.toml"
    pyproject_path = repo_root / "pyproject.toml"
    addon_init_path = repo_root / "motionstage_blender" / "__init__.py"

    manifest_content = manifest_path.read_text(encoding="utf-8")
    pyproject_content = pyproject_path.read_text(encoding="utf-8")
    addon_content = addon_init_path.read_text(encoding="utf-8")

    manifest_updated = _replace_one(
        manifest_content,
        re.compile(r'(?m)^version\s*=\s*"[^"]+"\s*$'),
        f'version = "{normalized}"',
        manifest_path,
    )
    pyproject_updated = _replace_one(
        pyproject_content,
        re.compile(r'(?m)^version\s*=\s*"[^"]+"\s*$'),
        f'version = "{normalized}"',
        pyproject_path,
    )
    major, minor, patch = normalized.split(".")
    addon_updated = _replace_one(
        addon_content,
        re.compile(r'(?m)^(\s*"version"\s*:\s*)\(\d+,\s*\d+,\s*\d+\),\s*$'),
        f'\\1({major}, {minor}, {patch}),',
        addon_init_path,
    )

    manifest_path.write_text(manifest_updated, encoding="utf-8")
    pyproject_path.write_text(pyproject_updated, encoding="utf-8")
    addon_init_path.write_text(addon_updated, encoding="utf-8")


def check_versions(repo_root: Path, check_tag: str | None) -> VersionState:
    state = read_state(repo_root)
    if len(state.unique_versions()) != 1:
        raise ValueError(
            "Version mismatch detected: "
            f"blender_manifest.toml={state.manifest}, "
            f"pyproject.toml={state.pyproject}, "
            f"motionstage_blender/__init__.py={state.addon}"
        )

    if state.addon_blender != state.manifest_blender_min:
        raise ValueError(
            "Blender minimum version mismatch: "
            f"blender_manifest.toml blender_version_min={state.manifest_blender_min}, "
            f'motionstage_blender/__init__.py bl_info["blender"]={state.addon_blender}'
        )

    if check_tag:
        match = TAG_RE.match(check_tag.strip())
        if not match:
            raise ValueError(f"Invalid tag '{check_tag}'. Expected vX.Y.Z")
        tag_version = match.group(1)
        if tag_version != state.canonical():
            raise ValueError(
                f"Tag version '{tag_version}' does not match repository version '{state.canonical()}'"
            )
    return state


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage and validate MotionStage Blender add-on versions.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Path to repository root.",
    )
    parser.add_argument(
        "--set",
        dest="set_version_value",
        default="",
        help="Set version across versioned files (format: X.Y.Z).",
    )
    parser.add_argument(
        "--check-tag",
        default="",
        help="Validate that the provided tag (for example: v0.2.0) matches repo version.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    repo_root = args.repo_root.resolve()
    set_version_value = args.set_version_value.strip()
    check_tag = args.check_tag.strip() or None

    try:
        if set_version_value:
            set_version(repo_root, set_version_value)
        state = check_versions(repo_root, check_tag=check_tag)
    except Exception as err:
        print(str(err), file=sys.stderr)
        return 1

    if set_version_value:
        print(f"Updated version to {state.canonical()}")
    else:
        print(f"Version OK: {state.canonical()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
