"""Oversell test: send simultaneous purchase attempts at one drop and check that
exactly as many orders succeed as there were units.

Reset the database first (init_db.py) so drop 1 has all 50 units, then run:
    python3 tests/oversell_test.py http://YOUR-LOAD-BALANCER-DNS-NAME

Optional arguments: drop ID (default 1) and number of attempts (default 200).
Uses only the Python standard library.
"""
import json
import sys
import threading
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor


def request_json(url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"status": f"http_{e.code}"}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    base = sys.argv[1].rstrip("/")
    drop_id = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    attempts = int(sys.argv[3]) if len(sys.argv) > 3 else 200

    _, before = request_json(f"{base}/api/drops/{drop_id}")
    print(f"Before: {before['units_remaining']} of {before['total_units']} units left, {before['orders']} orders")

    start = threading.Barrier(attempts)  # releases every thread at the same moment

    def attempt(n):
        start.wait()
        try:
            _, body = request_json(f"{base}/api/buy", {"drop_id": drop_id, "email": f"tester{n}@example.com"})
            return body.get("status"), body.get("server")
        except Exception as e:  # network errors count as failures, not orders
            return f"error: {type(e).__name__}", None

    with ThreadPoolExecutor(max_workers=attempts) as pool:
        results = list(pool.map(attempt, range(attempts)))

    statuses = Counter(status for status, _ in results)
    servers = Counter(server for status, server in results if server)
    _, after = request_json(f"{base}/api/drops/{drop_id}")

    print(f"\n{attempts} simultaneous attempts:")
    for status, count in statuses.most_common():
        print(f"  {status}: {count}")
    print("\nRequests handled per server:")
    for server, count in servers.most_common():
        print(f"  {server}: {count}")
    print(f"\nAfter: {after['units_remaining']} units left, {after['orders']} orders in the database")

    successes = statuses.get("success", 0)
    passed = successes == before["units_remaining"] and after["orders"] == before["orders"] + successes and after["units_remaining"] == 0
    print("\nPASS: no overselling" if passed else "\nFAIL: check the numbers above")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
