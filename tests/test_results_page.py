"""The HTML results page: labels, escaping, incomplete runs, and no ranking."""

from fastapi.testclient import TestClient

from evalharness.api import create_app
from evalharness.cli import main
from evalharness.results_page import build_results_page
from evalharness.store import ResultsStore
from tests.fakes import make_run


def _real(run):
    run["is_mock"] = False
    run["notice"] = None
    run["model"] = {"id": "anthropic/claude-haiku-5-5", "is_mock": False, "params": {}}
    for s in run["samples"]:
        s["is_mock"] = False
        s["model_id"] = "anthropic/claude-haiku-5-5"
    run["totals"] = {"input_tokens": 4000, "output_tokens": 15000, "cost_usd": 0.0079}
    return run


def test_page_labels_mock_and_real_rows(tmp_path):
    store = ResultsStore(tmp_path / "r.sqlite")
    store.save_run(make_run("m1", {"rle_encode": ["passed", "wrong_answer"]}))
    store.save_run(_real(make_run("r1", {"rle_encode": ["passed", "refused", "harness_error"]})))
    page = build_results_page(store)
    assert "MOCK" in page and "not a measurement of any real model" in page
    assert "anthropic/claude-haiku-5-5" in page and ">real<" in page
    # 1 passed of 2 scored (the harness error is excluded); 1 refusal shown.
    assert "1/2" in page and "$0.0079" in page
    assert "does\nnot rank them" in page or "does not rank" in page.replace("\n", " ")


def test_page_escapes_everything_from_the_database(tmp_path):
    store = ResultsStore(tmp_path / "r.sqlite")
    run = make_run("x1", {"<img src=x onerror=alert(1)>": ["passed"]})
    run["model"]["id"] = "<script>alert(1)</script>"
    store.save_run(run)
    page = build_results_page(store)
    assert "<script>alert" not in page and "<img src=x" not in page
    assert "&lt;script&gt;" in page


def test_incomplete_runs_are_flagged(tmp_path):
    store = ResultsStore(tmp_path / "r.sqlite")
    run = _real(make_run("i1", {"rle_encode": ["passed"]}))
    run["incomplete"] = {"reason": "budget", "detail": "cap reached"}
    store.save_run(run)
    page = build_results_page(store)
    assert "INCOMPLETE" in page and "cap reached" in page and "partial" in page


def test_empty_store_and_cli_and_api(tmp_path, capsys):
    db = tmp_path / "r.sqlite"
    assert "No runs stored yet" in build_results_page(ResultsStore(db))
    out = tmp_path / "page" / "index.html"
    assert main(["--db", str(db), "results-page", "--out", str(out)]) == 0
    assert out.read_text().startswith("<!doctype html>")
    r = TestClient(create_app(db)).get("/results")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
