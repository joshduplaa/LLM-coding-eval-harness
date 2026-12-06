# Published results

- [RESULTS.md](RESULTS.md): the table shown in the main README.
- [index.html](index.html): the same results with per-task detail (download it or open it
  through a static-file viewer; GitHub shows HTML as source).
- [runs/](runs/): the complete run records. Each one holds, per sample, the exact prompt and
  template version, the model's full response and extracted code, the test output, the result
  category, the task's content hash, and the model, harness and sandbox versions.

Only records in `runs/` are published; local runs (`runs/` and `results/` at the repo root) are
git-ignored. `scripts/publish_results.sh` copies a record here and rebuilds both files from the
published records alone.

## Reproducing a local result

```bash
make install sandbox-image humanevalplus
ollama pull qwen2.5-coder:7b            # the exact build is in the record (model digest)
uv run evalharness --tasks-dir benchmarks/humanevalplus run \
    --model local/qwen2.5-coder:7b --samples 1 --temperature 0 --seed 0
```

Measured on 2026-12-05: two greedy (temperature 0) runs of `qwen2.5-coder:7b` on the same RTX
3060 produced byte-identical code on 148 of 164 problems. GPU kernels aren't bit-for-bit
deterministic, so the other 16 differed. The pass/fail verdict was the same on all 164. Expect
small differences on other hardware. Every task's content hash in the record must match your
generated task.

## How to read the numbers

- **pass@1**: the HumanEval+ score, from the unbiased pass@k estimator averaged over tasks. A
  sample passes only if it is right on every original and every EvalPlus-added input.
- **95% CI (tasks)**: treats the 164 tasks as the independent units (DECISIONS.md D28).
- **HumanEval (base) pass@1**: the same samples scored on the original HumanEval inputs only.
  The gap to pass@1 is what EvalPlus's extra inputs catch.
- Failure columns count samples by category. `harness_error` samples (infrastructure failures)
  are never counted against a model.
- Local models cost nothing per token and show "—" in the cost column.
