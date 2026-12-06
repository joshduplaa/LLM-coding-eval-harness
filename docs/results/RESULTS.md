| model | data | benchmark | pass@1 | 95% CI (tasks) | HumanEval (base) pass@1 | passed/scored | wrong answer | runtime error | syntax error | timeout | other | cost | run |
|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `local/qwen2.5-coder:1.5b` | real | HumanEval+ (164 tasks) | **66.5%** | 58.9% – 73.2% | 70.1% | 109/164 | 50 | 4 | 0 | 0 | 1 | — | `20261205T235424Z-0bb5d803` |
| `local/qwen2.5-coder:7b` | real | HumanEval+ (164 tasks) | **83.5%** | 77.1% – 88.4% | 87.2% | 137/164 | 23 | 3 | 0 | 1 | 0 | — | `20261205T234227Z-0a882dc6` |
