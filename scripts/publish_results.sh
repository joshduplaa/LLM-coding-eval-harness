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
uv run evalharness --db "$db" results-page --out "$DEST/index.html" --markdown "$DEST/RESULTS.md" \
  --svg "$DEST/pass_at_1.svg"
echo "rebuilt $DEST/index.html and $DEST/RESULTS.md from ${#records[@]} published run(s)"

# Put the same table into the README between its RESULTS markers, so the two can't drift apart.
uv run python - "$DEST/RESULTS.md" README.md <<'PY'
import sys
from pathlib import Path

table = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
readme = Path(sys.argv[2])
text = readme.read_text(encoding="utf-8")
start, end = "<!-- RESULTS:START -->", "<!-- RESULTS:END -->"
if start not in text or end not in text:
    sys.exit("README.md has no RESULTS markers")
head, rest = text.split(start, 1)
_, tail = rest.split(end, 1)
readme.write_text(f"{head}{start}\n{table}\n{end}{tail}", encoding="utf-8")
print("updated the Results table in README.md")
PY
