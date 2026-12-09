#!/usr/bin/env bash
# Build build/app.tar.gz for the link shortener instances, and
# build/locust.tar.gz for the Locust load generator.
#
# The instances are ARM (t4g), run Python 3.12, and have no internet access, so
# each bundle carries its code plus every dependency as an aarch64/cp312 wheel.
#
# The app source is ../app in this repo (the P1 shortener ported to DynamoDB);
# the load test is ../locust.
#
# Usage: ./build.sh
# Needs: git, and uv (installed into build/.tools if missing).
set -euo pipefail
cd "$(dirname "$0")"

APP_DIR="../app"
PY_VERSION="3.12"                       # must match the python3.12 installed by session.yaml
PLATFORM="manylinux2014_aarch64"        # t4g = Graviton (arm64)

BUILD=build
STAGE="$BUILD/app"
rm -rf "$STAGE" "$BUILD/app.tar.gz"
mkdir -p "$STAGE"

# ---------- uv (exports the lockfile, provides a Python 3.12 for pip) ----------
if command -v uv >/dev/null; then
  UV=uv
else
  if [ ! -x "$BUILD/.tools/bin/uv" ]; then
    echo "uv not found; installing it into $BUILD/.tools"
    python3 -m venv "$BUILD/.tools"
    "$BUILD/.tools/bin/pip" install --quiet uv
  fi
  UV="$BUILD/.tools/bin/uv"
fi

# ---------- App source ----------
# Record which commit the bundle came from, and flag uncommitted app changes.
COMMIT=$(git rev-parse --short HEAD)
git diff --quiet HEAD -- "$APP_DIR" || COMMIT="$COMMIT+uncommitted"

cp "$APP_DIR/app.py" "$STAGE/"
cp -r "$APP_DIR/static" "$STAGE/"
echo "$COMMIT" > "$STAGE/VERSION"

# ---------- Pinned requirements from uv.lock ----------
"$UV" export --project "$APP_DIR" --frozen --no-dev --no-hashes --no-emit-project \
  > "$STAGE/requirements.txt"

# ---------- Wheels for the instances ----------
# Run pip under Python 3.12 so the lockfile's python_version markers resolve
# the same way they will on the instance; --platform picks ARM Linux wheels.
"$UV" run --no-project --python "$PY_VERSION" --with pip -- \
  python -m pip download --quiet --no-deps \
    -r "$STAGE/requirements.txt" -d "$STAGE/wheels" \
    --platform "$PLATFORM" --python-version "$PY_VERSION" \
    --implementation cp --only-binary=:all:

tar czf "$BUILD/app.tar.gz" -C "$STAGE" .
echo "Built $BUILD/app.tar.gz from $COMMIT ($(ls "$STAGE/wheels" | wc -l) wheels)"

# ---------- Locust bundle ----------
# requirements.txt is already pinned for ARM/Python 3.12. gevent only ships
# manylinux_2_28 ARM wheels (fine on AL2023), and pip needs that tag listed.
LOCUST_DIR="../locust"
LSTAGE="$BUILD/locust"
rm -rf "$LSTAGE" "$BUILD/locust.tar.gz"
mkdir -p "$LSTAGE"

LOCUST_COMMIT=$(git rev-parse --short HEAD)
[ -z "$(git status --porcelain -- "$LOCUST_DIR")" ] || LOCUST_COMMIT="$LOCUST_COMMIT+uncommitted"
cp "$LOCUST_DIR/locustfile.py" "$LOCUST_DIR/requirements.txt" "$LSTAGE/"
echo "$LOCUST_COMMIT" > "$LSTAGE/VERSION"

"$UV" run --no-project --python "$PY_VERSION" --with pip -- \
  python -m pip download --quiet --no-deps \
    -r "$LSTAGE/requirements.txt" -d "$LSTAGE/wheels" \
    --platform manylinux2014_aarch64 --platform manylinux_2_28_aarch64 \
    --python-version "$PY_VERSION" --implementation cp --only-binary=:all:

tar czf "$BUILD/locust.tar.gz" -C "$LSTAGE" .
echo "Built $BUILD/locust.tar.gz from $LOCUST_COMMIT ($(ls "$LSTAGE/wheels" | wc -l) wheels)"
