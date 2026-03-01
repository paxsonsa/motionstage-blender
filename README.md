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
- MotionStage SDK available to Blender by one of:
  - Installed into Blender Python (recommended)
  - `MOTIONSTAGE_SDK_PATH=/path/to/cinemotion/python`
  - Panel field: **MotionStage SDK Path**

## Local Dev

```bash
python -m pip install -e .[dev]
python -m pytest -q
```

## Build + Install As Extension (Recommended)

1. Build the extension package:

```bash
mkdir -p dist
/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension build \
  --source-dir /Users/apaxson/work/projects/motionstage-blender \
  --output-dir /Users/apaxson/work/projects/motionstage-blender/dist
```

2. Install and enable from CLI (or install from Blender Extensions UI):

```bash
/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension install-file \
  -r user_default \
  -e /Users/apaxson/work/projects/motionstage-blender/dist/motionstage_blender-0.1.0.zip
```

3. Open either panel location listed above.
4. If `motionstage_sdk` is not already importable, set either:
   - env var `MOTIONSTAGE_SDK_PATH=/Users/apaxson/work/projects/cinemotion/python`, or
   - panel field **MotionStage SDK Path**
5. Click **Start Runtime**.
6. Optional console logging verbosity:
   - `MOTIONSTAGE_BLENDER_LOG_LEVEL=DEBUG` (default `INFO`)

## Debug/Test Workflow (Cinemotion + Blender Add-on)

Use this loop when iterating on the runtime, SDK bridge, or add-on behavior.

Repos:
- Core/runtime/CLI/Python SDK: `/Users/apaxson/work/projects/cinemotion`
- Blender add-on: `/Users/apaxson/work/projects/motionstage-blender`
- Optional convenience symlink:
  - `ln -s /Users/apaxson/work/projects/motionstage-blender /Users/apaxson/work/projects/cinemotion/motionstage-blender`

### 1) Rebuild Python SDK (Rust extension)

From `/Users/apaxson/work/projects/cinemotion`:

```bash
python3 -m maturin build \
  --manifest-path crates/motionstage-sdk-python/Cargo.toml \
  --features extension-module \
  -o target/wheels

python3 -m pip install --upgrade --force-reinstall \
  --target target/blender_pydeps \
  target/wheels/motionstage_sdk_python-0.1.0-cp310-abi3-macosx_11_0_arm64.whl
```

Why: installs SDK deps into a local target directory (`target/blender_pydeps`) instead of Blender's bundled site-packages.

### 2) Build + install Blender extension zip

From `/Users/apaxson/work/projects/motionstage-blender`:

```bash
/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension build \
  --source-dir /Users/apaxson/work/projects/motionstage-blender \
  --output-dir /Users/apaxson/work/projects/motionstage-blender/dist

/Applications/Blender.app/Contents/MacOS/Blender \
  --command extension install-file \
  -r user_default \
  -e /Users/apaxson/work/projects/motionstage-blender/dist/motionstage_blender-0.1.0.zip
```

### 3) Launch Blender with local SDK paths

```bash
PYTHONPATH=/Users/apaxson/work/projects/cinemotion/target/blender_pydeps:/Users/apaxson/work/projects/cinemotion/python \
MOTIONSTAGE_SDK_PATH=/Users/apaxson/work/projects/cinemotion/python \
MOTIONSTAGE_BLENDER_LOG_LEVEL=DEBUG \
/Applications/Blender.app/Contents/MacOS/Blender --python-use-system-env
```

### 4) Runtime use

In Blender panel:
- Click **Start Runtime** and copy endpoint (for example `127.0.0.1:<port>`).

From `cinemotion` repo:

```bash
cargo run -p motionstage-cli -- simulate --connect 127.0.0.1:<port> --output-attribute demo.position
```

In simulator:
- Run `start`.

### 5) Iteration loop (after code changes)

1. Rebuild SDK wheel and reinstall into `target/blender_pydeps`.
2. Rebuild/reinstall add-on extension zip.
3. Restart Blender (required to avoid stale add-on/runtime state).
4. Retest simulator connection and streaming.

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
