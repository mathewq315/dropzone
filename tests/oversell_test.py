"""Oversell test: send simultaneous purchase attempts at one drop through the load
balancer, then check that exactly as many orders went through as there were units,
that stock never went negative, and that no email got two orders.

With the seller key, the test creates its own fresh drop first, so there's nothing to reset:

    export SELLER_KEY='the seller key'
    python3 tests/oversell_test.py http://YOUR-LOAD-BALANCER-DNS-NAME

Without the key, point it at an existing drop that you reset with init_db.py first:

    python3 tests/oversell_test.py http://YOUR-LOAD-BALANCER-DNS-NAME --drop 1

Options:
    --units N        units in the new drop (default 50)
    --attempts N     simultaneous purchase attempts (default 200)
    --duplicates N   make N of the attempts reuse an email that's also in the rush,
                     to test the one-per-email rule under the same load (default 0)

Uses only the Python standard library. Exits with code 0 on PASS and 1 on FAIL.
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor


def request_json(url, payload=None, key=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-Seller-Key"] = key
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"status": f"http_{e.code}"}


def percentile(values, pct):
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(pct / 100 * (len(values) - 1))))]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base_url")
    parser.add_argument("--key", default=os.environ.get("SELLER_KEY"), help="seller key (default: $SELLER_KEY)")
    parser.add_argument("--drop", type=int, help="use this existing drop instead of creating one")
    parser.add_argument("--units", type=int, default=50)
    parser.add_argument("--attempts", type=int, default=200)
    parser.add_argument("--duplicates", type=int, default=0)
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    if args.duplicates < 0 or args.duplicates > args.attempts // 2:
        sys.exit("--duplicates must be between 0 and half of --attempts.")
    run_id = time.strftime("%H%M%S")

    # 1. Seller side: create a fresh drop (or use the one given).
    if args.drop is None:
        if not args.key:
            sys.exit("Set SELLER_KEY (or pass --key) so the test can create its own drop, or pass --drop ID.")
        status, drop = request_json(f"{base}/api/seller/drops", {
            "name": f"Oversell test {run_id}", "description": "Created by tests/oversell_test.py",
            "units": args.units, "price_cents": 0, "opens_in_minutes": 0,
        }, key=args.key)
        if status != 201:
            sys.exit(f"Couldn't create the test drop (HTTP {status}): {drop}")
        drop_id = drop["id"]
        print(f"Seller created drop {drop_id}, '{drop['name']}', with {drop['total_units']} units.")
    else:
        drop_id = args.drop

    status, before = request_json(f"{base}/api/drops/{drop_id}")
    if status != 200:
        sys.exit(f"Couldn't read drop {drop_id} (HTTP {status}): {before}")
    print(f"Before: {before['units_remaining']} of {before['total_units']} units left, {before['orders']} orders")

    # 2. Buyer side: every attempt waits at a barrier, then they all fire at once.
    unique = args.attempts - args.duplicates
    emails = [f"buyer{n}-{run_id}@example.com" for n in range(unique)]
    emails += emails[: args.duplicates]  # these emails appear twice in the same rush
    start = threading.Barrier(len(emails))

    def attempt(email):
        start.wait()
        t0 = time.perf_counter()
        try:
            _, body = request_json(f"{base}/api/buy", {"drop_id": drop_id, "email": email})
            return body.get("status"), body.get("server"), (time.perf_counter() - t0) * 1000
        except Exception as e:  # a network error counts as a failure, never as an order
            return f"error: {type(e).__name__}", None, (time.perf_counter() - t0) * 1000

    print(f"\nSending {len(emails)} simultaneous purchase attempts"
          + (f" ({args.duplicates} of them reuse an email)" if args.duplicates else "") + " ...")
    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(emails)) as pool:
        results = list(pool.map(attempt, emails))
    took = time.perf_counter() - t_start

    statuses = Counter(status for status, _, _ in results)
    servers = Counter(server for _, server, _ in results if server)
    latencies = [ms for _, _, ms in results]

    print(f"\nResults ({took:.1f} s, p50 {percentile(latencies, 50):.0f} ms, p95 {percentile(latencies, 95):.0f} ms):")
    for status, count in statuses.most_common():
        print(f"  {status}: {count}")
    print("\nRequests handled per server:")
    for server, count in servers.most_common():
        print(f"  {server}: {count}")

    # 3. Check the database's own numbers.
    _, after = request_json(f"{base}/api/drops/{drop_id}")
    new_orders = after["orders"] - before["orders"]
    print(f"\nAfter: {after['units_remaining']} units left, {after['orders']} orders in the database")

    summary = None
    if args.key:
        code, summary = request_json(f"{base}/api/seller/drops/{drop_id}/orders", key=args.key)
        if code == 200:
            print("Orders by server (from the database):")
            for server, count in sorted(summary["by_server"].items(), key=lambda kv: -kv[1]):
                print(f"  {server}: {count}")
        else:
            summary = None

    expected = min(before["units_remaining"], unique)
    successes = statuses.get("success", 0)
    errors = sum(c for s, c in statuses.items() if s and s.startswith("error")) + statuses.get("db_unavailable", 0)
    checks = [
        (f"orders created = units available ({new_orders} = {expected})", new_orders == expected),
        (f"units left = units before - orders ({after['units_remaining']} = "
         f"{before['units_remaining']} - {new_orders})", after["units_remaining"] == before["units_remaining"] - new_orders),
        (f"stock never negative ({after['units_remaining']} >= 0)", after["units_remaining"] >= 0),
        (f"buyers told 'success' = orders created ({successes} = {new_orders})", successes == new_orders),
    ]
    if summary is not None:
        label = f"one order per email ({summary['orders']} orders, {summary['unique_emails']} emails"
        if args.duplicates:
            label += f", {statuses.get('duplicate', 0)} repeat attempts rejected"
        checks.append((label + ")", summary["orders"] == summary["unique_emails"]))

    print("\nChecks:")
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    if errors:
        print(f"  note: {errors} attempts got a network or database error, so a 'success' may not have reached the buyer")

    passed = all(ok for _, ok in checks)
    print("\nPASS: no overselling" if passed else "\nFAIL: check the numbers above")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
