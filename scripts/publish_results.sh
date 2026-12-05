#!/usr/bin/env bash
# Publish run records into docs/results/ (committed), then rebuild the results page and the
# Markdown table from the published records only, so unpublished or mock runs never leak in.
#
#   scripts/publish_results.sh runs/<run_id>.json [more.json ...]
#   scripts/publish_results.sh            # just rebuild from what is already published
set -euo pipefail
cd "$(dirname "$0")/.."

DEST=docs/results
mkdir -p "$DEST/runs"
for f in "$@"; do
  cp "$f" "$DEST/runs/"
  echo "published $(basename "$f")"
done

db="$(mktemp -d)/published.sqlite"
shopt -s nullglob
records=("$DEST"/runs/*.json)
if ((${#records[@]})); then
  uv run evalharness --db "$db" import "${records[@]}" >/dev/null
fi
uv run evalharness --db "$db" results-page --out "$DEST/index.html" --markdown "$DEST/RESULTS.md"
echo "rebuilt $DEST/index.html and $DEST/RESULTS.md from ${#records[@]} published run(s)"
