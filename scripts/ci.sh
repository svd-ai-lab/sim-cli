#!/usr/bin/env bash
# Local CI for sim-cli (GitHub CI is retired): what the former test-<package>.yml workflows ran,
# for the packages a branch changes. Run it from the repository root:
#   bash scripts/ci.sh            # packages changed since the merge base with origin/main
#   bash scripts/ci.sh --all      # core and every plugin
#   bash scripts/ci.sh core fluent
# `bench ci` (and its pre-push hook) calls it with BENCH_CI_BASE set to the base commit.
# Per package: uv sync --locked, the public test suite, uv build; for core also the plugin index check.
# Needs uv 0.13 or later (`--package X --group dev` must resolve the workspace root's dev group);
# an older uv runs the pinned one through uvx. Python 3.12 is used as in the workflows.
# The first run on a host downloads uv and every package's wheels into the uv cache (minutes without a
# PyPI proxy or mirror on hosts in China); later runs use the cache and take under a minute for all packages.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export UV_PYTHON="${UV_PYTHON:-3.12}"
UV_PIN=0.13.13
uv_version=$(uv --version | awk '{print $2}')
if [ "$(printf '%s\n0.13.0\n' "$uv_version" | sort -V | head -1)" = 0.13.0 ]; then UV=(uv); else UV=(uvx "uv@$UV_PIN"); fi

all_packages() { echo core; for d in plugins/*/; do basename "$d"; done; }

if [ "${1:-}" = "--all" ]; then
  set -- $(all_packages)
elif [ $# -eq 0 ]; then
  base="${BENCH_CI_BASE:-$(git merge-base origin/main HEAD 2>/dev/null || true)}"
  if [ -z "$base" ]; then
    set -- $(all_packages)
  else
    changed="$(git diff --name-only "$base"...HEAD)"
    pkgs=""
    # Shared inputs re-test every package (the workflows' src/pyproject/uv.lock/scripts filters).
    if printf '%s\n' "$changed" | grep -qE '^(src/|pyproject\.toml$|uv\.lock$|scripts/)'; then
      pkgs="$(all_packages)"
    else
      if printf '%s\n' "$changed" | grep -qE '^(tests/|tools/|plugins/|plugin-index\.json$)'; then pkgs="core"; fi
      for d in plugins/*/; do
        p=$(basename "$d")
        if printf '%s\n' "$changed" | grep -q "^plugins/$p/"; then pkgs="$pkgs $p"; fi
      done
    fi
    set -- $pkgs
  fi
fi
if [ $# -eq 0 ]; then
  echo "sim-cli ci: no package changed"
  exit 0
fi

failed=()
for p in "$@"; do
  if [ "$p" = core ]; then dist=sim-cli-core; else dist="sim-plugin-$p"; fi
  echo "== $p ($dist)"
  if "${UV[@]}" sync --quiet --locked --package "$dist" --group dev \
      && "${UV[@]}" run --no-sync python scripts/workspace.py test --package "$p" \
      && "${UV[@]}" build --quiet --no-sources --package "$dist" --out-dir "$(mktemp -d)" \
      && { [ "$p" != core ] || "${UV[@]}" run --no-sync python scripts/workspace.py index --check; }; then
    echo "ok   $p"
  else
    echo "FAIL $p"
    failed+=("$p")
  fi
done
if [ ${#failed[@]} -gt 0 ]; then
  echo "sim-cli ci: failed: ${failed[*]}"
  exit 1
fi
echo "sim-cli ci: ok ($*)"
