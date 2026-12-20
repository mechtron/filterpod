#!/usr/bin/env bash
set -euo pipefail

# Build a Lambda deployment zip containing filterpod + dependencies.
# Usage:
#   ./scripts/build-lambda-package.sh
#   PYTHON=python3.12 ./scripts/build-lambda-package.sh

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_ROOT="${BUILD_ROOT:-$ROOT_DIR/build}"
BUILD_DIR="${BUILD_DIR:-$BUILD_ROOT/lambda}"
VENV_DIR="${VENV_DIR:-$BUILD_ROOT/package-venv}"
DIST_DIR="${DIST_DIR:-$ROOT_DIR/dist}"
ZIP_PATH="${ZIP_PATH:-$DIST_DIR/filterpod-lambda.zip}"
PYTHON_BIN="${PYTHON:-python3}"

mkdir -p "$DIST_DIR"
rm -rf "$BUILD_DIR" "$VENV_DIR"
mkdir -p "$BUILD_DIR"

echo "==> Creating build virtualenv ($PYTHON_BIN)"
"$PYTHON_BIN" -m venv "$VENV_DIR"
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "==> Installing dependencies into build dir"
python -m pip install --disable-pip-version-check --upgrade pip >/dev/null
python -m pip install --disable-pip-version-check -r "$ROOT_DIR/requirements.txt" -t "$BUILD_DIR"

echo "==> Copying source files"
cp "$ROOT_DIR/filterpod.py" "$ROOT_DIR/lambda_function.py" "$BUILD_DIR/"

# Clean common junk
find "$BUILD_DIR" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$BUILD_DIR" -type f -name '.DS_Store' -delete

echo "==> Creating zip: $ZIP_PATH"
rm -f "$ZIP_PATH"
(
  cd "$BUILD_DIR"
  zip -qr "$ZIP_PATH" .
)

# Remove temporary venv; keep build/lambda for inspection if desired.
rm -rf "$VENV_DIR"

echo "==> Done"
echo "Zip: $ZIP_PATH"
du -h "$ZIP_PATH" | awk '{print "Size: " $1}'
