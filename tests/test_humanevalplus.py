"""HumanEval+ importer and the comparison logic of the tests it generates.

These use a small synthetic release file, so they need no network and no Docker. The generated
test files are run with the host's pytest against fixture code written here, never model output.
"""

from __future__ import annotations

import gzip
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from evalharness import humanevalplus as hep
from evalharness.errors import HarnessError
from evalharness.prompts import build_prompt, prompt_template_id
from evalharness.runner import task_files
from evalharness.tasks import load_task

HELPER_PROMPT = '''from typing import List


def is_palindrome(string: str) -> bool:
    """ Test if given string is a palindrome """
    return string == string[::-1]


def make_palindrome(string: str) -> str:
    """ Shortest palindrome that begins with `string`. """
'''

PROBLEMS = [
    {
        "task_id": "HumanEval/10",
        "prompt": HELPER_PROMPT,
        "entry_point": "make_palindrome",
        "canonical_solution": (
            "    if not string:\n        return ''\n    beginning_of_suffix = 0\n"
            "    while not is_palindrome(string[beginning_of_suffix:]):\n"
            "        beginning_of_suffix += 1\n"
            "    return string + string[:beginning_of_suffix][::-1]\n"
        ),
        "base_input": [[""], ["cat"]],
        "plus_input": [["jerry"], ["xyx"]],
        "atol": 0,
    },
    {
        "task_id": "HumanEval/2",
        "prompt": 'def truncate_number(number: float) -> float:\n    """ Decimal part. """\n',
        "entry_point": "truncate_number",
        "canonical_solution": "    return number % 1.0\n",
        "base_input": [[3.5]],
        "plus_input": [[1.33], [123.456]],
        "atol": 0,
    },
    {
        "task_id": "HumanEval/32",
        "prompt": (
            "import math\n\n\ndef poly(xs: list, x: float):\n"
            "    return sum([coeff * math.pow(x, i) for i, coeff in enumerate(xs)])\n\n\n"
            'def find_zero(xs: list):\n    """ A root of the polynomial. """\n'
        ),
        "entry_point": "find_zero",
        "canonical_solution": (
            "    begin, end = -1.0, 1.0\n"
            "    while poly(xs, begin) * poly(xs, end) > 0:\n"
            "        begin *= 2.0\n        end *= 2.0\n"
            "    while end - begin > 1e-10:\n"
            "        center = (begin + end) / 2.0\n"
            "        if poly(xs, center) * poly(xs, begin) > 0:\n"
            "            begin = center\n        else:\n            end = center\n"
            "    return begin\n"
        ),
        "base_input": [[[-6, 11, -6, 1]]],  # roots 1, 2, 3
        "plus_input": [],
        "atol": 1e-6,
    },
    {
        "task_id": "HumanEval/0",
        "prompt": 'def sort_copy(xs: list) -> list:\n    """ Sorted copy. """\n',
        "entry_point": "sort_copy",
        "canonical_solution": "    return sorted(xs)\n",
        "base_input": [[[3, 1, 2]]],
        "plus_input": [[[5, 4]]],
        "atol": 0,
    },
]


@pytest.fixture
def release(tmp_path: Path) -> Path:
    path = tmp_path / "release.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for p in PROBLEMS:
            f.write(json.dumps(p) + "\n")
    return path


@pytest.fixture
def tasks_dir(tmp_path: Path, release: Path) -> Path:
    out = tmp_path / "tasks"
    hep.import_humanevalplus(out, release=release, expected=len(PROBLEMS))
    return out


_RUN_IDS = itertools.count()


def run_generated_test(
    task_dir: Path, solution: str, tmp_path: Path
) -> subprocess.CompletedProcess:
    """Run one generated test file the way the sandbox lays it out (solution.py beside it).

    Every call gets a fresh directory and writes no bytecode, like a fresh sandbox: reusing a
    directory could import a stale .pyc of an earlier solution of the same size.
    """
    work = tmp_path / f"work-{task_dir.name}-{next(_RUN_IDS)}"
    work.mkdir()
    task = load_task(task_dir)
    for name, content in task_files(task, solution).items():
        (work / name).write_text(content, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(work)],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def test_import_writes_loadable_tasks(tasks_dir: Path):
    names = sorted(p.name for p in tasks_dir.iterdir() if p.is_dir())
    assert names == ["HumanEval_000", "HumanEval_002", "HumanEval_010", "HumanEval_032"]
    task = load_task(tasks_dir / "HumanEval_010")
    assert task.prompt_style == "complete"
    assert task.entry_point == "make_palindrome"
    assert task.signature == "def make_palindrome(string: str) -> str:"
    assert task.prelude == HELPER_PROMPT
    assert task.version == "0.1.10+format4"
    assert "incorrect_stub" in task.incorrect_solutions
    assert (tasks_dir / "SOURCE.md").read_text().count(hep.RELEASE_SHA256) == 1


def test_import_is_deterministic(tmp_path: Path, release: Path):
    a = hep.import_humanevalplus(tmp_path / "a", release=release, expected=len(PROBLEMS))
    b = hep.import_humanevalplus(tmp_path / "b", release=release, expected=len(PROBLEMS))
    assert [load_task(p).content_hash for p in a] == [load_task(p).content_hash for p in b]


def test_prompt_shows_the_original_code_and_names_the_template(tasks_dir: Path):
    task = load_task(tasks_dir / "HumanEval_010")
    prompt = build_prompt(task)
    assert "Complete the Python 3.12 function `make_palindrome`" in prompt
    assert "def is_palindrome(string: str) -> bool:" in prompt
    assert prompt_template_id(task) == "complete-1"


def test_prelude_goes_before_the_solution(tasks_dir: Path):
    task = load_task(tasks_dir / "HumanEval_010")
    files = task_files(task, "def make_palindrome(string):\n    return string\n")
    sol = files["solution.py"]
    assert sol.index("def is_palindrome") < sol.index("# --- model solution ---")
    assert sol.rstrip().endswith("return string")


def test_reference_passes_and_stub_fails(tasks_dir: Path, tmp_path: Path):
    for d in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
        task = load_task(d)
        ok = run_generated_test(d, task.reference_solution, tmp_path)
        assert ok.returncode == 0, ok.stdout
        bad = run_generated_test(d, task.incorrect_solutions["incorrect_stub"], tmp_path)
        assert bad.returncode == 1, bad.stdout


def test_solution_may_rely_on_prelude_helpers(tasks_dir: Path, tmp_path: Path):
    # The model returns only make_palindrome; is_palindrome comes from the prompt's prelude.
    code = (
        "def make_palindrome(string):\n"
        "    for i in range(len(string) + 1):\n"
        "        if is_palindrome(string[i:]):\n"
        "            return string + string[:i][::-1]\n"
    )
    assert run_generated_test(tasks_dir / "HumanEval_010", code, tmp_path).returncode == 0


def test_floats_use_tolerance_but_not_too_much(tasks_dir: Path, tmp_path: Path):
    d = tasks_dir / "HumanEval_002"
    close = "def truncate_number(number):\n    return number - int(number) + 1e-9\n"
    assert run_generated_test(d, close, tmp_path).returncode == 0
    far = "def truncate_number(number):\n    return round(number - int(number), 1)\n"
    result = run_generated_test(d, far, tmp_path)
    assert result.returncode == 1
    assert "plus input #1" in result.stdout  # 1.33 -> 0.3: caught by an EvalPlus input


def test_find_zero_accepts_any_root(tasks_dir: Path, tmp_path: Path):
    d = tasks_dir / "HumanEval_032"
    assert run_generated_test(d, "def find_zero(xs):\n    return 3.0\n", tmp_path).returncode == 0
    assert run_generated_test(d, "def find_zero(xs):\n    return 2.5\n", tmp_path).returncode == 1
    # A negative poly value is not a root (EvalPlus's signed check would accept it).
    assert run_generated_test(d, "def find_zero(xs):\n    return 0.0\n", tmp_path).returncode == 1


def test_mutating_the_input_does_not_change_expected_outputs(tasks_dir: Path, tmp_path: Path):
    d = tasks_dir / "HumanEval_000"
    sneaky = "def sort_copy(xs):\n    xs.sort()\n    return xs\n"  # right values, mutates input
    assert run_generated_test(d, sneaky, tmp_path).returncode == 0
    wrong = "def sort_copy(xs):\n    xs.clear()\n    return xs\n"
    assert run_generated_test(d, wrong, tmp_path).returncode == 1


def test_bool_is_not_accepted_for_a_float(tasks_dir: Path, tmp_path: Path):
    d = tasks_dir / "HumanEval_002"
    assert run_generated_test(d, "def truncate_number(n):\n    return True\n", tmp_path).returncode


def test_wrong_problem_count_is_rejected(release: Path):
    with pytest.raises(HarnessError, match="expected 164 problems"):
        hep.read_problems(release)


def test_checksum_mismatch_is_rejected(tmp_path: Path):
    cache = tmp_path / "release.jsonl.gz"
    cache.write_bytes(b"not the release")
    with pytest.raises(HarnessError, match="does not match the pinned"):
        hep.fetch_release(cache)


def test_unknown_prompt_style_is_rejected(tasks_dir: Path):
    toml = tasks_dir / "HumanEval_000" / "task.toml"
    toml.write_text(toml.read_text().replace('"complete"', '"chat"'))
    with pytest.raises(HarnessError, match="prompt_style"):
        load_task(tasks_dir / "HumanEval_000")


def test_per_test_outcomes_reads_the_sandbox_report():
    from evalharness.runner import per_test_outcomes

    report = {
        "results": [
            {"nodeid": "test_x.py::test_base_inputs", "when": "call", "outcome": "passed"},
            {"nodeid": "test_x.py::test_plus_inputs", "when": "call", "outcome": "passed"},
            {"nodeid": "test_x.py::test_plus_inputs", "when": "teardown", "outcome": "failed"},
        ]
    }
    assert per_test_outcomes({"report": report}) == {
        "test_base_inputs": "passed",
        "test_plus_inputs": "failed",  # a failed teardown wins over a passed call
    }
    assert per_test_outcomes({}) == {}
    assert per_test_outcomes({"report": None}) == {}
    assert per_test_outcomes(None) == {}  # refused or failed calls never reach the sandbox


def test_base_and_plus_inputs_are_separate_tests(tasks_dir: Path, tmp_path: Path):
    # Right on the original inputs (3.5), wrong on EvalPlus's (1.33, 123.456).
    code = "def truncate_number(n):\n    return 0.5\n"
    result = run_generated_test(tasks_dir / "HumanEval_002", code, tmp_path)
    assert result.returncode == 1
    assert "1 failed, 1 passed" in result.stdout
    assert "test_plus_inputs" in result.stdout and "plus input #1" in result.stdout
