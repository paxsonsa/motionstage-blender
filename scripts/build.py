#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Andrew Paxson
# SPDX-License-Identifier: GPL-3.0-or-later
"""Put the add-on and a MotionStage Python package together into a Blender extension.

    scripts/build.py [--install] [motionstage-3.0.0-py3-none-macosx_11_0_arm64.whl ...]

The package has the client and the hub inside, so you do not need Rust. Name more than one and you get
an add-on for each system. Without a name it takes the newest one from a MotionStage checkout next to this one.

Writes dist/motionstage_blender/ (unpacked) and dist/motionstage-blender-<version>-<system>.zip.
"""
import argparse
import pathlib
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
SYSTEMS = {r"macosx_.*_arm64": "macos-arm64", r"macosx_.*_x86_64": "macos-x64", r"win_amd64": "windows-x64", r"win_arm64": "windows-arm64",
           r"manylinux.*_x86_64": "linux-x64", r"manylinux.*_aarch64": "linux-arm64"}


def newest():
    found = [w for name in ("motionstage-next", "MotionStage") for w in (ROOT.parent / name / "dist").glob("motionstage-*.whl")]
    if not found:
        sys.exit("Name a MotionStage package. They are at https://github.com/paxsonsa/MotionStage/releases, "
                 "or build one with scripts/build_sdk.py in a MotionStage checkout")
    return max(found, key=lambda w: w.stat().st_mtime)


def build(wheel):
    system = next((s for r, s in SYSTEMS.items() if re.search("-%s\\.whl$" % r, wheel.name)), None)
    if system is None:
        sys.exit("%s is for a system Blender does not have" % wheel.name)
    parts = DIST / "motionstage"  # the tests use the client from here
    out = DIST / "motionstage_blender"
    for old in (parts, out):
        if old.exists():
            shutil.rmtree(old)
    with zipfile.ZipFile(wheel) as z:
        z.extractall(parts)
    client, info = parts / "motionstage", next(parts.glob("*.dist-info"))
    shutil.copytree(ROOT / "motionstage_blender", out, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(client, out / "motionstage", ignore=shutil.ignore_patterns("__pycache__", "bin", "device.py", "quic.py", "check.py"))
    shutil.copytree(client / "bin", out / "bin")
    for hub in (out / "bin").iterdir():
        hub.chmod(0o755)
    shutil.copy2(ROOT / "LICENSE", out)
    for text in (info / "licenses").iterdir():  # the client and the hub are Apache
        shutil.copy2(text, out / ("LICENSE-APACHE" if text.name == "LICENSE" else text.name))
    manifest = out / "blender_manifest.toml"
    text = manifest.read_text()
    manifest.write_text(text.replace("\n[permissions]", '\nplatforms = ["%s"]\n\n[permissions]' % system))
    version = re.search(r'^version = "(.+)"', text, re.M).group(1)
    return shutil.make_archive(str(DIST / ("motionstage-blender-%s-%s" % (version, system))), "zip", out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("package", nargs="*", type=pathlib.Path)
    ap.add_argument("--install", action="store_true", help="install into your Blender and enable it")
    ap.add_argument("--blender", default="/Applications/Blender.app/Contents/MacOS/Blender" if sys.platform == "darwin" else "blender")
    a = ap.parse_args()
    for wheel in a.package or [newest()]:
        archive = build(wheel)
        print("%s, with %s" % (archive, wheel.name))
    if a.install:
        subprocess.run([a.blender, "--command", "extension", "install-file", "-r", "user_default", "-e", archive], check=True)


if __name__ == "__main__":
    main()
