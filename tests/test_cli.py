"""The CLI's help text renders for the top level and every subcommand.

argparse treats `%` in help strings as a format character, so an unescaped "95%" crashed
`evalharness --help` (found while checking the README quickstart in Milestone 6).
"""

import pytest

from evalharness import pricing
from evalharness.cli import build_parser, main

SUBCOMMANDS = [
    "list-tasks",
    "validate",
    "run",
    "runs",
    "report",
    "import",
    "results-page",
    "serve",
    "estimate",
    "fetch-humanevalplus",
]


@pytest.mark.parametrize("argv", [["--help"]] + [[c, "--help"] for c in SUBCOMMANDS])
def test_help_renders(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_every_subcommand_is_covered():
    sub = next(a for a in build_parser()._actions if a.dest == "cmd")
    assert sorted(sub.choices) == sorted(SUBCOMMANDS)


def test_estimate_prices_worst_case_without_any_client(monkeypatch, capsys):
    # Building a model would mean credentials; estimate must never need them.
    import evalharness.cli as cli

    def no_models(*a, **k):
        raise AssertionError("estimate must not create a model client")

    monkeypatch.setattr(cli, "make_model", no_models)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    argv = ["estimate", "--model", "claude-opus-5-5", "--task", "rle_encode", "--samples", "2"]
    assert main([*argv, "--max-tokens", "1000"]) == 0
    out = capsys.readouterr().out
    assert "1 tasks x 2 samples = 2 requests" in out
    # Worst case: 2 requests x 1000 output tokens at $20/M = $0.04, plus a little input.
    worst = float(out.split("claude-opus-5-5")[1].split("$")[1].split()[0])
    assert 0.04 <= worst <= 0.05  # printed to the cent
    assert pricing.PRICES_AS_OF in out


def test_estimate_rejects_unknown_models_before_printing(capsys):
    assert main(["estimate", "--model", "gpt-unknown"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no price on file" in captured.err
