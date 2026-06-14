# MotionStage Blender Integration

Blender extension/add-on that adds a **MotionStage** panel in:

- `View3D > Sidebar > MotionStage`
- `Properties > Scene > MotionStage`

It supports:

- one-button runtime toggle (`Start Runtime` / `Stop Runtime`)
- scene sync on runtime start (DCC scene is authoritative; no synthetic default scene)
- one-button mode toggles (`Set Live` / `Set Stopped`, `Start Recording` / `Stop Recording`)
- automatic recording path resolution from the current `.blend` scene path
- create/remove attribute mappings with interactive selectors
- manual and auto-refresh client/attribute source lists when new clients advertise
- add unassigned mappings first, then bind/clear source attributes as clients join
- select target attributes from the chosen scene object (including custom properties)
- bulk-add mappings for all objects and all supported properties in the active scene
- explicit baseline controls:
  - reset scene to baseline
  - commit current scene values as baseline
  - commit current object values as baseline
- capture incoming attribute batches as animation-track samples
- take-numbered run naming with auto-increment
- save/load run files (`.msrun.json`)
- auto-apply loaded runs to Blender keyframes (optional toggle)
- video streaming panel with explicit server state indicator:
  - `Unavailable` (stream not configured/running)
  - `Configured` (stream configured but no active viewer+frame heartbeat)
  - `Streaming` (active viewers and fresh frame heartbeat)
- video stream parameters are derived from Blender scene settings:
  - source camera = selected `Source Camera` camera dropdown (or active scene camera fallback)
  - resolution = `Scene > Output > Resolution` (including percentage scale)
  - frame-rate = `Scene > Output > Frame Rate`

## Repo Initialization

This repository is initialized as a standalone git project.

## Architecture

- `motionstage_blender/service.py`: runtime orchestration, mapping lifecycle, run persistence, keyframe planning
- `motionstage_blender/delegate.py`: MotionStage delegate bridge that captures events/attribute batches
- `motionstage_blender/models.py`: immutable mapping/sample/run models
- `motionstage_blender/storage.py`: JSON save/load for run files
- `motionstage_blender/addon.py`: Blender panel, operators, UI list, and timer-driven scene updates
- `motionstage_blender/__init__.py`: add-on package entrypoint (`bl_info`, `register`, `unregister`)
- `__init__.py` + `blender_manifest.toml`: Blender Extension entrypoint/manifest

## Matrix Checklist

| Phase | Body of Work | Detailed Steps | Exit Criteria |
|---|---|---|---|
| P1 | Core Domain | Implement run/mapping/sample models and robust serialization. | Run data roundtrips without loss. |
| P2 | Runtime Service | Encapsulate MotionStage server lifecycle, mode transitions, and mapping CRUD behind one service abstraction. | UI does not call SDK directly outside service boundary. |
| P3 | Blender UX | Build sidebar panel + operators for connect/mode/mapping/save/load/apply workflow. | Full interaction available from Blender UI. |
| P4 | Validation | Add pytest coverage for service and delegate behavior, then execute tests. | Tests pass locally and behavior is reproducible. |

## Prerequisites

- Blender 4.x
- Python 3.10+
- MotionStage SDK access for runtime usage:
  - Use a bundled extension zip built with `scripts/build_bundle.py` (includes `motionstage_sdk`)
  - OR install/set a local SDK path via `MOTIONSTAGE_SDK_PATH` / panel field for dev workflows

## Local Dev

```bash
python -m pip install -e .[dev]
python -m pytest -q
```

## Tight Dev Loop

The add-on is Python; the in-process server is the Rust PyO3 extension
(`motionstage_sdk_rust`). They rebuild differently:

| You changed | Build step | Reload |
| --- | --- | --- |
| Add-on Python (`motionstage_blender/*.py`) | none | Blender → F3 → **Reload Scripts** |
| SDK Python (`../cinemotion/python/motionstage_sdk/*.py`) | none (vendored via symlink) | Blender → **Reload Scripts** |
| Rust (`../cinemotion/crates/...`, server, media) | `scripts/dev-rebuild.sh` | **restart Blender** (a compiled module can't hot-reload) |

One command rebuilds the Rust SDK, vendors it into `vendor/site-packages/` (the
add-on's auto-discovered SDK path: compiled extension from the wheel + a symlink
to the live SDK python), and runs a headless smoke test:

```bash
scripts/dev-rebuild.sh              # rebuild Rust + vendor + headless smoke (~20s)
scripts/dev-rebuild.sh --addon-only # skip the Rust build (Python-only changes)
```

The headless smoke (`scripts/smoke_runtime.py`, run via `blender --background
--factory-startup`) confirms the add-on registers, the compiled SDK imports, and
the in-process server starts and accepts the off-thread video-push path — without
opening the GUI. It exits non-zero on failure, so it gates the loop.

### One-time: load the add-on live from this repo

So Python edits reload without reinstalling, symlink the repo in as a live Blender
extension once:

```bash
scripts/dev-rebuild.sh --link   # symlink this repo into Blender's user extensions dir
```

Restart Blender once after linking. From then on: Python edits → **Reload Scripts**;
Rust edits → `scripts/dev-rebuild.sh` → restart Blender. Prefer a clean reinstall
each time instead? Use `scripts/dev-rebuild.sh --install`.

Env overrides (defaults): `CINEMOTION_DIR=../cinemotion`,
`BLENDER=/Applications/Blender.app/Contents/MacOS/Blender`, `PYTHON_TAG=cp311`,
`BLENDER_EXT_DIR=~/Library/Application Support/Blender/4.5/extensions/user_default`.

## Build Bundled Extension Zip (SDK Included)

> For day-to-day iteration use the **Tight Dev Loop** above. This section is the
> manual/CI bundle build that `scripts/dev-rebuild.sh` automates.

This repository includes a build script that combines:
- Blender add-on payload (`__init__.py`, `blender_manifest.toml`, `motionstage_blender/`)
- MotionStage Python bindings wheel contents under `vendor/site-packages/`

The add-on automatically checks `vendor/site-packages` as an SDK import path fallback.
Paths below are relative to this repo root; the Rust runtime lives in the sibling
`../cinemotion` checkout (the `motionstage` symlink points there).

1. Build the bindings wheel from the Rust runtime repo (`cinemotion`):

```bash
python -m maturin build \
  --manifest-path ../cinemotion/crates/motionstage-sdk-python/Cargo.toml \
  --release \
  --features extension-module \
  -o ../cinemotion/target/wheels
```

2. Build bundled add-on zip in this repository (pass the wheel explicitly — the
   wheels dir may contain older/renamed wheels that the `--bindings-wheel-dir`
   form refuses to disambiguate):

```bash
python scripts/build_bundle.py \
  --bindings-wheel ../cinemotion/target/wheels/motionstage_sdk_python-*.whl \
  --python-sdk-dir ../cinemotion/python \
  --output-dir dist \
  --python-tag cp311
```

3. Install the generated zip into Blender — GUI or CLI:

   - GUI: Blender → Edit → Preferences → Get Extensions → ▼ → **Install from Disk…**
     → pick `dist/<generated-bundle-zip>.zip`.
   - CLI:

```bash
/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension install-file \
  -r user_default \
  -e dist/<generated-bundle-zip>.zip
```

   Restart Blender after installing. (`scripts/dev-rebuild.sh --install` does
   steps 1–3 in one shot.)

4. Open either panel location listed above and click **Start Runtime**.
5. Optional console logging verbosity:
   - `MOTIONSTAGE_BLENDER_LOG_LEVEL=DEBUG` (default `INFO`)

## CI Bundle Builds (Linux/macOS/Windows, Python 3.11)

GitHub Actions workflow: `.github/workflows/build-bundle.yml`

- Matrix: `ubuntu-latest`, `macos-latest`, `windows-latest`
- Python: `3.11`
- Builds MotionStage bindings wheel from main repo (`paxsonsa/MotionStage` by default)
- Runs `pytest`
- Builds bundled add-on zip via `scripts/build_bundle.py`
- Uploads one bundle artifact per OS

Optional configuration:
- Repository variables:
  - `MOTIONSTAGE_BINDINGS_REPO`
  - `MOTIONSTAGE_BINDINGS_REF`
  - `MOTIONSTAGE_BINDINGS_MANIFEST_PATH`
  - `MOTIONSTAGE_BINDINGS_FEATURES` (default `extension-module`)
- Secret for private bindings repo:
  - `MOTIONSTAGE_REPO_TOKEN`

## Versioning + Tagged Releases

Version is intentionally kept in three places and must stay aligned:
- `blender_manifest.toml`
- `pyproject.toml`
- `motionstage_blender/__init__.py` (`bl_info["version"]`)

Helpers:

```bash
# validate all version sources are aligned
python scripts/version.py

# bump all version sources together
python scripts/version.py --set 0.2.0
```

Release flow:
1. Bump version with `python scripts/version.py --set X.Y.Z`.
2. Run tests and commit changes.
3. Create tag `vX.Y.Z` on that commit.
4. Push commit and tag.
5. Tag push triggers `.github/workflows/release.yml`, which:
   - validates tag/version match,
   - builds bundled artifacts on Linux/macOS/Windows (Python 3.11),
   - publishes/updates the GitHub Release and uploads all bundle zips.

## Debug/Test Workflow (MotionStage + Blender Add-on)

Use this loop when iterating on the runtime, SDK bridge, or add-on behavior.

Repos:
- Core/runtime/CLI/Python SDK: `/Users/apaxson/work/projects/MotionStage`
- Blender add-on: `/Users/apaxson/work/projects/motionstage-blender`
- Optional convenience symlink:
  - `ln -s /Users/apaxson/work/projects/motionstage-blender /Users/apaxson/work/projects/MotionStage/motionstage-blender`

### 1) Rebuild Python SDK (Rust extension)

From `/Users/apaxson/work/projects/MotionStage`:

```bash
python3 -m maturin build \
  --manifest-path crates/motionstage-sdk-python/Cargo.toml \
  --release \
  --features extension-module \
  -i python \
  -o target/wheels
```

Why: `scripts/build_bundle.py` consumes the built wheel and embeds it into the bundled extension zip.

### 2) Build bundled Blender extension zip

From `/Users/apaxson/work/projects/motionstage-blender`:

```bash
python scripts/build_bundle.py \
  --bindings-wheel-dir /Users/apaxson/work/projects/MotionStage/target/wheels \
  --python-sdk-dir /Users/apaxson/work/projects/MotionStage/python \
  --output-dir /Users/apaxson/work/projects/motionstage-blender/dist \
  --python-tag cp311

/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension install-file \
  -r user_default \
  -e /Users/apaxson/work/projects/motionstage-blender/dist/<generated-bundle-zip>.zip
```

### 3) Launch Blender

```bash
MOTIONSTAGE_BLENDER_LOG_LEVEL=DEBUG \
/Applications/Blender.app/Contents/MacOS/Blender
```

### 4) Runtime use

In Blender panel:
- Click **Start Runtime** and copy endpoint (for example `127.0.0.1:<port>`).

From `MotionStage` repo:

```bash
cargo run -p motionstage-cli -- simulate --connect 127.0.0.1:<port> --output-attribute demo.position
```

In simulator:
- Run `start`.

### 5) Iteration loop (after code changes)

1. Rebuild SDK wheel.
2. Rebuild/reinstall bundled add-on extension zip.
3. Restart Blender (required to avoid stale add-on/runtime state).
4. Retest simulator connection and streaming.

## Troubleshooting: `motionstage_sdk_rust` Native Extension Error

If you see:

`motionstage_sdk_rust native extension is required; install/rebuild the SDK in the current Python environment`

use this checklist:

1. Rebuild the bindings wheel and bundled extension zip.
2. Ensure bundle build includes `--python-sdk-dir /path/to/MotionStage/python`.
3. Reinstall the extension zip (`--command extension install-file ...`).
4. Launch Blender without `--python-use-system-env`.
5. Keep the panel `SDK Path` empty when using bundled vendor dependencies.
   - bundled `vendor/site-packages` is preferred before env-path fallbacks.
6. Unset overrides before launch:

```bash
unset MOTIONSTAGE_SDK_PATH CINEMOTION_PYTHON_PATH PYTHONPATH
```

Note: `-python-use-system-env` (single dash) is invalid; if needed, use `--python-use-system-env`.

## Legacy Install (Optional)

1. Zip this repo with `motionstage_blender/__init__.py` at zip root.
2. Use `Edit > Preferences > Add-ons > Install...`.
3. Blender will classify that install as **Legacy**.

## Usage Flow

1. Configure runtime settings and click **Start Runtime**.
   - this synchronizes the active Blender scene to the MotionStage server using stable scene/object UUIDs.
2. Use the mode toggles:
   - **Set Live** / **Set Stopped**
   - **Start Recording (take_###)** / **Stop Recording**
3. Use **Recording Path**:
   - `Auto (Scene)` stores under `<blend-dir>/recordings/<scene>/<take>.cmtrk`
   - `Custom` uses an explicit file path.
4. Use **Baseline** controls:
   - **Reset Scene Baseline** restores current values from baseline defaults scene-wide.
   - **Commit Scene Baseline** first syncs current Blender (DCC) values to runtime, then captures them as new defaults scene-wide.
   - **Commit Object Baseline** first syncs current Blender (DCC) values to runtime, then captures the selected object's values as defaults.
5. Add mappings:
   - choose **Source Mode**:
     - `Advertised`: client + attribute dropdowns from connected client advertisements
     - `Manual`: direct source-output text entry
   - use **Refresh Clients** for immediate UI refresh; lists also auto-refresh on new advertisements
   - choose target object via object search.
   - choose target attribute via selector (`Position`, `Rotation`, `Scale`, custom props) or manual mode.
   - custom properties are only included if they are mapping-safe types:
     bool/int/float or numeric vectors (length 1-4).
   - you can add a mapping with no source; it appears as `(unassigned)` until assigned.
   - select a mapping and use **Assign Source** or **Clear Source** to rebind as clients join.
   - use **Add All Scene Objects** to create mappings for every object and every supported property
     (position/rotation/scale + custom properties).
6. Save runs; take numbers auto-increment when enabled.
7. Load runs:
   - with **Auto Apply On Load** enabled, keyframes are applied immediately
   - otherwise click **Apply Loaded Run** manually.

## Notes

- Live sample application supports `position`, `rotation`/`rotation_quaternion`, and `scale` targets.
- Track files are JSON (`.msrun.json`) designed for deterministic roundtrip in tests.
- Mapping targets are stored by stable object UUID (`target_object_id`) plus display name.
