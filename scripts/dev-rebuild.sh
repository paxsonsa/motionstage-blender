#!/usr/bin/env bash
#
# Tight rebuild loop for the MotionStage Blender add-on + in-process SDK server.
#
# Two kinds of change need different work:
#   * Python only (add-on code, or SDK python like service.py / server.py):
#       NO Rust rebuild. Just reload the add-on in Blender (see README "Tight Dev Loop").
#       Use --addon-only here if you only need to refresh the vendored python.
#   * Rust change (the PyO3 extension `motionstage_sdk_rust`):
#       rebuild the wheel, re-vendor it, then RESTART Blender -- a compiled
#       module cannot hot-reload.
#
# What this does: rebuilds the Rust SDK wheel, vendors it (compiled .so from the
# wheel + a symlink to the live SDK python) into vendor/site-packages so the live
# add-on repo picks it up, then runs a headless Blender smoke test.
#
# Usage:
#   scripts/dev-rebuild.sh              # rebuild Rust wheel + vendor + headless smoke
#   scripts/dev-rebuild.sh --addon-only # skip the Rust rebuild (reuse last wheel)
#   scripts/dev-rebuild.sh --no-smoke   # skip the headless Blender smoke test
#   scripts/dev-rebuild.sh --install    # also build + install the bundle zip into Blender
#   scripts/dev-rebuild.sh --link       # one-time: symlink this repo as a live Blender
#                                       #   extension so Python edits reload without reinstall
#
# Env overrides:
#   CINEMOTION_DIR   default: <repo>/../cinemotion             (the Rust runtime repo)
#   BLENDER          default: /Applications/Blender.app/Contents/MacOS/Blender
#   WHEEL_DIR        default: $CINEMOTION_DIR/target/wheels
#   PYTHON_TAG       default: cp311                            (Blender 4.5 = Python 3.11)
#   BLENDER_EXT_DIR  default: ~/Library/Application Support/Blender/4.5/extensions/user_default

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CINEMOTION_DIR="${CINEMOTION_DIR:-$REPO_ROOT/../cinemotion}"
BLENDER="${BLENDER:-/Applications/Blender.app/Contents/MacOS/Blender}"
WHEEL_DIR="${WHEEL_DIR:-$CINEMOTION_DIR/target/wheels}"
PYTHON_TAG="${PYTHON_TAG:-cp311}"
BLENDER_EXT_DIR="${BLENDER_EXT_DIR:-$HOME/Library/Application Support/Blender/4.5/extensions/user_default}"
VENDOR="$REPO_ROOT/vendor/site-packages"

ADDON_ONLY=0; RUN_SMOKE=1; DO_INSTALL=0; DO_LINK=0
for arg in "$@"; do
  case "$arg" in
    --addon-only) ADDON_ONLY=1 ;;
    --no-smoke)   RUN_SMOKE=0 ;;
    --install)    DO_INSTALL=1 ;;
    --link)       DO_LINK=1 ;;
    -h|--help)    sed -n '2,36p' "$0"; exit 0 ;;
    *) echo "unknown arg: $arg (try --help)" >&2; exit 2 ;;
  esac
done

echo ">> repo:       $REPO_ROOT"
echo ">> cinemotion: $CINEMOTION_DIR"

# ---- optional one-time: symlink the repo as a live Blender extension ----------
if [[ "$DO_LINK" -eq 1 ]]; then
  TARGET="$BLENDER_EXT_DIR/motionstage_blender"
  mkdir -p "$BLENDER_EXT_DIR"
  if [[ -e "$TARGET" && ! -L "$TARGET" ]]; then
    echo ">> backing up existing installed extension -> ${TARGET}.bak"
    rm -rf "${TARGET}.bak"; mv "$TARGET" "${TARGET}.bak"
  fi
  ln -sfn "$REPO_ROOT" "$TARGET"
  echo ">> linked live extension: $TARGET -> $REPO_ROOT"
  echo "   (restart Blender once; afterwards Python edits load via 'Reload Scripts')"
fi

# ---- 1. build the bindings wheel (Rust) ---------------------------------------
if [[ "$ADDON_ONLY" -eq 0 ]]; then
  echo ">> [1/3] building motionstage_sdk_rust wheel (maturin, --features extension-module)"
  rm -f "$WHEEL_DIR"/motionstage_sdk_python-*.whl 2>/dev/null || true
  maturin build \
    --manifest-path "$CINEMOTION_DIR/crates/motionstage-sdk-python/Cargo.toml" \
    --release --features extension-module \
    -o "$WHEEL_DIR"
else
  echo ">> [1/3] --addon-only: skipping Rust rebuild"
fi

# ---- 2. vendor the SDK into the live add-on repo ------------------------------
echo ">> [2/3] vendoring SDK into vendor/site-packages"
WHEEL="$(ls -t "$WHEEL_DIR"/motionstage_sdk_python-*.whl 2>/dev/null | head -1 || true)"
if [[ -z "$WHEEL" ]]; then
  echo "!! no SDK wheel in $WHEEL_DIR -- run once without --addon-only" >&2
  exit 1
fi
rm -rf "$VENDOR"
mkdir -p "$VENDOR"
unzip -q -o "$WHEEL" -d "$VENDOR"                                   # compiled .so + dist-info
ln -sfn "$CINEMOTION_DIR/python/motionstage_sdk" "$VENDOR/motionstage_sdk"  # live SDK python
echo "   wheel: $(basename "$WHEEL")"
echo "   so:    $(find "$VENDOR" -name 'motionstage_sdk_rust*.so' 2>/dev/null | head -1 | sed "s#$VENDOR/##" || echo MISSING)"

# ---- 3. headless smoke test ---------------------------------------------------
if [[ "$RUN_SMOKE" -eq 1 ]]; then
  if [[ -x "$BLENDER" ]]; then
    echo ">> [3/3] headless smoke (blender --background --factory-startup)"
    # --factory-startup: don't load the user's installed copy, so only the repo
    # under test registers (avoids duplicate-class warnings).
    "$BLENDER" --background --factory-startup --python "$REPO_ROOT/scripts/smoke_runtime.py"
  else
    echo ">> [3/3] Blender not found at $BLENDER -- skipping smoke (set BLENDER=...)" >&2
  fi
else
  echo ">> [3/3] --no-smoke: skipping headless smoke"
fi

# ---- optional: build + install the production bundle zip ----------------------
if [[ "$DO_INSTALL" -eq 1 ]]; then
  echo ">> building + installing bundle zip into Blender"
  PY="$(command -v python3 || command -v python)"
  ZIP="$("$PY" "$REPO_ROOT/scripts/build_bundle.py" \
    --bindings-wheel "$WHEEL" \
    --python-sdk-dir "$CINEMOTION_DIR/python" \
    --output-dir "$REPO_ROOT/dist" \
    --python-tag "$PYTHON_TAG")"
  "$BLENDER" --command extension install-file -r user_default -e "$ZIP"
  echo "   installed: $ZIP  (restart Blender to load it)"
fi

echo ">> done."
