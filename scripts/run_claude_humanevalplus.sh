#!/usr/bin/env bash
# Paid HumanEval+ runs on three Claude tiers (DECISIONS.md D30). Costs real money.
#
#   ant auth login                 # or: export ANTHROPIC_API_KEY=...   (never commit it)
#   scripts/run_claude_humanevalplus.sh            # asks before spending
#   scripts/run_claude_humanevalplus.sh --yes      # no prompt
#
# Each run's --max-cost-usd sits just above its worst case (every response using all of
# max_tokens), so no run stops early for budget and the total cap is $45 of the $60 approved.
# Set a spend limit in the Anthropic console too: it is the backstop if the harness has a bug.
set -euo pipefail
cd "$(dirname "$0")/.."

TASKS_DIR=benchmarks/humanevalplus
EFFORT=medium
# model            samples  cap (USD)
PLAN=(
  "claude-haiku-5-5  5  4"
  "claude-sonnet-5-5 1  14"
  "claude-opus-5-5   1  27"
)

if [[ -z "${ANTHROPIC_API_KEY:-}" ]] && ! (command -v ant >/dev/null && ant auth status 2>/dev/null | grep -q "(active)"); then
  echo "No Claude credentials: run 'ant auth login' or export ANTHROPIC_API_KEY first." >&2
  exit 2
fi

[[ -d "$TASKS_DIR" ]] || uv run evalharness fetch-humanevalplus

echo "== Cost estimate (no API calls) =="
for row in "${PLAN[@]}"; do
  read -r model samples cap <<<"$row"
  uv run evalharness --tasks-dir "$TASKS_DIR" estimate --model "$model" --samples "$samples" | sed -n '3p'
  echo "    cap for this run: \$$cap"
done

if [[ "${1:-}" != "--yes" ]]; then
  read -r -p "Spend up to \$45 on these three runs? [y/N] " answer
  [[ "$answer" == [yY] ]] || { echo "Nothing spent."; exit 0; }
fi

for row in "${PLAN[@]}"; do
  read -r model samples cap <<<"$row"
  echo "== $model: $samples sample(s) per task, cap \$$cap =="
  uv run evalharness --tasks-dir "$TASKS_DIR" run --model "$model" --samples "$samples" \
    --effort "$EFFORT" --max-cost-usd "$cap"
done

uv run evalharness results-page
echo "Done. Publish with: scripts/publish_results.sh (see docs/results/README.md)"
