"""Load test: concurrent chat-page + healthz requests, demo mode only.

python -m tools.load_test [--requests 200] [--concurrency 10]
                          [--base-url http://127.0.0.1:5000]

Without --base-url it boots a throwaway local instance (temp DB,
fake embedder, LLM keys stripped from the environment so no paid
API call is possible) on an ephemeral port and hammers that.
With --base-url it hammers an already-running instance instead —
point it at staging/local only, never production: even read-only
page loads are load, and production has real visitors to serve.

Each request alternates GET /healthz and GET / (the sales-host
anonymous chat page, the heaviest public page). Reports per-path
and overall p50/p95/p99 latency, error rate, and throughput.
Exit 0 if the error rate is zero, 1 otherwise.
"""

import argparse
import logging
import os
import statistics
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

SALES_HOST = "sales.40.160.149.104.nip.io"
PATHS = ("/healthz", "/")


def _fetch(base_url, path):
    request = urllib.request.Request(
        base_url + path, headers={"Host": SALES_HOST}
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception:
        status = 0
    return path, status, time.perf_counter() - started


def run_load(base_url, total_requests, concurrency):
    plan = [PATHS[i % len(PATHS)] for i in range(total_requests)]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda p: _fetch(base_url, p), plan))
    wall = time.perf_counter() - started
    return results, wall


def _percentile(sorted_values, pct):
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1,
                int(round(pct / 100 * len(sorted_values))) - 1)
    return sorted_values[max(0, index)]


def summarize(results, wall):
    lines = []
    groups = [("overall", results)] + [
        (path, [r for r in results if r[0] == path]) for path in PATHS
    ]
    for name, rows in groups:
        latencies = sorted(r[2] * 1000 for r in rows)
        errors = sum(1 for r in rows if r[1] != 200)
        lines.append(
            f"{name:9s} n={len(rows):4d} errors={errors} "
            f"({errors / len(rows):.1%}) "
            f"p50={_percentile(latencies, 50):7.1f}ms "
            f"p95={_percentile(latencies, 95):7.1f}ms "
            f"p99={_percentile(latencies, 99):7.1f}ms "
            f"max={latencies[-1]:7.1f}ms "
            f"mean={statistics.fmean(latencies):7.1f}ms"
        )
    lines.append(
        f"wall={wall:.2f}s throughput={len(results) / wall:.1f} req/s"
    )
    return lines


def _local_instance():
    """Boot the app in demo mode on an ephemeral port. Returns
    (base_url, shutdown). LLM keys are stripped BEFORE importing the
    app so a paid call is impossible, whatever the shell exports."""
    for key in ("DEEPSEEK_API_KEY", "GEMINI_API_KEY", "SENTRY_DSN"):
        os.environ.pop(key, None)
    os.environ["AGENT_EMBEDDER"] = "fake"
    os.environ["AGENT_SECRET"] = "load-test-only"
    from werkzeug.serving import make_server

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    import app as app_module

    tmp = tempfile.mkdtemp(prefix="agent-load-test-")
    flask_app = app_module.create_app(db_path=str(Path(tmp) / "load.db"))
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_port}", server.shutdown


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--base-url", default="",
                        help="hammer this instance instead of booting one")
    args = parser.parse_args(argv)

    shutdown = None
    base_url = args.base_url.rstrip("/")
    if not base_url:
        base_url, shutdown = _local_instance()
    print(f"load test: {args.requests} requests, "
          f"concurrency {args.concurrency}, target {base_url} "
          f"(paths {', '.join(PATHS)}, demo mode)")
    try:
        # Warm-up: first hit pays template/ingest costs; measuring it
        # would report boot time as page latency.
        for path in PATHS:
            _fetch(base_url, path)
        results, wall = run_load(base_url, args.requests, args.concurrency)
    finally:
        if shutdown:
            shutdown()
    for line in summarize(results, wall):
        print(line)
    errors = sum(1 for r in results if r[1] != 200)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
