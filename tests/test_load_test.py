"""Load-test tool: percentile math + a small live local run."""

from tools import load_test


def test_percentile():
    values = [float(i) for i in range(1, 101)]
    assert load_test._percentile(values, 50) == 50.0
    assert load_test._percentile(values, 95) == 95.0
    assert load_test._percentile([], 95) == 0.0


def test_summarize_reports_errors():
    results = [("/healthz", 200, 0.01), ("/", 500, 0.02),
               ("/healthz", 200, 0.03), ("/", 200, 0.04)]
    lines = load_test.summarize(results, wall=1.0)
    assert "errors=1 (25.0%)" in lines[0]
    assert "throughput=4.0 req/s" in lines[-1]


def test_local_instance_serves_under_load():
    # Demo mode, fake embedder, temp DB: no paid API call possible.
    assert load_test.main(["--requests", "20", "--concurrency", "4"]) == 0
