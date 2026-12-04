"""Scaling test: send sustained traffic through the load balancer and show, every 10
seconds, the request rate, response times, errors, and which servers are answering.
As Auto Scaling adds servers, new hostnames appear in the "servers" column.

    export SELLER_KEY='the seller key'        # keeps the key off the screen during the demo
    python3 tests/load_test.py http://YOUR-LOAD-BALANCER-DNS-NAME --minutes 15

Each request asks a server to do --ms milliseconds of CPU work (GET /api/work), which
lets one laptop push the servers past the Auto Scaling CPU target. Without a seller
key, use --mode browse to load the store's front page instead (lighter, also hits the
database).

Options:
    --users N        simultaneous simulated shoppers (default 20)
    --minutes M      how long to send traffic (default 15)
    --ms MS          CPU work per request, 1 to 500 (default 100)
    --ramp S         seconds to ramp up from 1 user to N users (default 60)
    --watch-after M  after the load stops, keep sending one light request every
                     second for M minutes, to watch scale-in (default 0)
    --csv FILE       also write one row per 10-second interval, for a report chart

Uses only the Python standard library. Press Ctrl+C to stop early; the summary still prints.
"""
import argparse
import csv
import http.client
import os
import re
import statistics
import sys
import threading
import time
from collections import Counter
from urllib.parse import urlsplit

INTERVAL = 10  # seconds between progress lines
SERVED_BY = re.compile(r"Served by ([^<\s]+)")


class Stats:
    """Counts for the current interval, plus when each server was first and last seen."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()
        self.first_seen = {}
        self.last_seen = {}
        self.total = 0
        self.total_errors = Counter()

    def reset(self):
        self.count = 0
        self.errors = Counter()
        self.latencies = []
        self.servers = Counter()

    def record(self, latency_ms, server=None, error=None):
        now = time.monotonic()
        with self.lock:
            self.count += 1
            self.total += 1
            if error:
                self.errors[error] += 1
                self.total_errors[error] += 1
                return
            self.latencies.append(latency_ms)
            if server:
                self.servers[server] += 1
                self.first_seen.setdefault(server, now)
                self.last_seen[server] = now

    def take(self):
        with self.lock:
            snapshot = (self.count, self.errors, self.latencies, self.servers)
            self.reset()
            return snapshot


def percentile(values, pct):
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(pct / 100 * (len(values) - 1))))]


def make_worker(args, url, stats, stop, key, path, light=False):
    def connect():
        cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        return cls(url.hostname, url.port, timeout=30)

    def run():
        conn = connect()
        headers = {"X-Seller-Key": key} if key else {}
        while not stop.is_set():
            started = time.perf_counter()
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", "replace")
                latency = (time.perf_counter() - started) * 1000
                if resp.status != 200:
                    stats.record(latency, error=f"HTTP {resp.status}")
                else:
                    if args.mode == "browse":
                        m = SERVED_BY.search(body)
                        server = m.group(1) if m else None
                    else:
                        m = re.search(r'"server"\s*:\s*"([^"]+)"', body)
                        server = m.group(1) if m else None
                    stats.record(latency, server=server)
                if resp.getheader("Connection", "").lower() == "close":
                    conn.close()
                    conn = connect()
            except Exception as e:  # count network errors, reconnect, keep going
                stats.record((time.perf_counter() - started) * 1000, error=type(e).__name__)
                conn.close()
                conn = connect()
                stop.wait(0.5)
            if light:
                stop.wait(1.0)
        conn.close()

    return run


def fmt_elapsed(seconds):
    return f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base_url", help="the load balancer address, e.g. http://dropzone-alb-123.us-east-1.elb.amazonaws.com")
    parser.add_argument("--key", default=os.environ.get("SELLER_KEY"), help="seller key (default: $SELLER_KEY)")
    parser.add_argument("--mode", choices=["work", "browse"], default=None)
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--minutes", type=float, default=15)
    parser.add_argument("--ms", type=int, default=100)
    parser.add_argument("--ramp", type=float, default=60)
    parser.add_argument("--watch-after", type=float, default=0)
    parser.add_argument("--csv")
    args = parser.parse_args()

    if args.mode is None:
        args.mode = "work" if args.key else "browse"
    if args.mode == "work" and not args.key:
        sys.exit("--mode work needs the seller key: set SELLER_KEY or pass --key (or use --mode browse).")
    url = urlsplit(args.base_url.rstrip("/"))
    if url.scheme not in ("http", "https") or not url.hostname:
        sys.exit("Give the full address, starting with http://")
    ms = min(max(args.ms, 1), 500)
    path = f"/api/work?ms={ms}" if args.mode == "work" else "/"
    key = args.key if args.mode == "work" else None

    print(f"Load test: {args.users} users, {args.minutes:g} minutes, "
          + (f"{ms} ms of CPU work per request" if args.mode == "work" else "loading the store front page")
          + f", against {url.scheme}://{url.netloc}")
    print("Watch CloudWatch (CPU and in-service instances) and the EC2 console while this runs.\n")
    print(f"{'time':>5}  {'users':>5}  {'req/s':>6}  {'errors':>6}  {'p50 ms':>6}  {'p95 ms':>6}  servers")

    stats = Stats()
    stop = threading.Event()
    threads = []
    started = time.monotonic()
    rows = []
    known_servers = set()

    def add_user(light=False):
        t = threading.Thread(target=make_worker(args, url, stats, stop, key,
                                                "/api/work?ms=1" if light and args.mode == "work" else path,
                                                light=light), daemon=True)
        t.start()
        threads.append(t)

    last = {"t": started, "names": set(), "phase": "load"}

    def report(phase_users):
        count, errors, latencies, servers = stats.take()
        now = time.monotonic()
        span = max(now - last["t"], 0.001)
        last["t"] = now
        elapsed = now - started
        names = sorted(servers)
        joined = [s for s in names if s not in known_servers]
        left = sorted(last["names"] - set(names))
        known_servers.update(names)
        last["names"] = set(names)
        line = (f"{fmt_elapsed(elapsed):>5}  {phase_users:>5}  {count / span:>6.1f}  {sum(errors.values()):>6}  "
                f"{percentile(latencies, 50):>6.0f}  {percentile(latencies, 95):>6.0f}  {len(names)}  {', '.join(names)}")
        if joined and rows:  # don't announce the servers seen in the very first interval
            line += f"   <- joined: {', '.join(joined)}"
        if left:
            line += f"   <- stopped answering: {', '.join(left)}"
        if errors:
            line += "   errors: " + ", ".join(f"{k} x{v}" for k, v in errors.most_common(3))
        print(line, flush=True)
        rows.append({
            "elapsed_s": round(elapsed), "phase": last["phase"], "users": phase_users, "req_per_s": round(count / span, 1),
            "errors": sum(errors.values()), "p50_ms": round(percentile(latencies, 50)),
            "p95_ms": round(percentile(latencies, 95)), "servers": len(names), "server_names": " ".join(names),
        })

    load_end = started + args.minutes * 60
    next_report = started + INTERVAL
    users = 0
    try:
        # Load phase: ramp up, then hold.
        while time.monotonic() < load_end:
            elapsed = time.monotonic() - started
            target = args.users if args.ramp <= 0 else max(1, min(args.users, int(1 + (args.users - 1) * elapsed / args.ramp)))
            while users < target:
                add_user()
                users += 1
            if time.monotonic() >= next_report:
                report(users)
                next_report += INTERVAL
            time.sleep(0.2)

        # Optional watch phase: one light request per second, to see servers leave.
        stop.set()
        for t in threads:
            t.join(timeout=35)
        threads.clear()
        if time.monotonic() - last["t"] > 1:
            report(users)  # the last, partial interval of the load phase
        if args.watch_after > 0:
            print(f"\nLoad stopped. Watching for {args.watch_after:g} minutes with one light request per second "
                  "(scale-in usually takes about 15 minutes).")
            stop.clear()
            stats.take()
            last["t"] = time.monotonic()
            last["phase"] = "watch"
            add_user(light=True)
            watch_end = time.monotonic() + args.watch_after * 60
            next_report = time.monotonic() + INTERVAL
            while time.monotonic() < watch_end:
                if time.monotonic() >= next_report:
                    report(1)
                    next_report += INTERVAL
                time.sleep(0.2)
            stop.set()
            if time.monotonic() - last["t"] > 1:
                report(1)
    except KeyboardInterrupt:
        print("\nStopping early.")
    finally:
        stop.set()

    # Summary
    print("\nSummary")
    print(f"  requests: {stats.total:,}, errors: {sum(stats.total_errors.values()):,}"
          + (" (" + ", ".join(f"{k} x{v}" for k, v in stats.total_errors.most_common()) + ")" if stats.total_errors else ""))
    if rows:
        peak = max(rows, key=lambda r: r["servers"])
        print(f"  servers answering: started at {rows[0]['servers']}, peaked at {peak['servers']} "
              f"(first at {fmt_elapsed(peak['elapsed_s'])}), ended at {rows[-1]['servers']}")
        busy = [r["p95_ms"] for r in rows if r["phase"] == "load" and r["req_per_s"] > 0]
        if busy:
            print(f"  p95 response time under load: median {statistics.median(busy):.0f} ms across intervals, "
                  f"worst {max(busy)} ms")
    print("  when each server was first and last seen:")
    for server in sorted(stats.first_seen, key=stats.first_seen.get):
        print(f"    {server}: {fmt_elapsed(stats.first_seen[server] - started)} to {fmt_elapsed(stats.last_seen[server] - started)}")
    if args.csv and rows:
        with open(args.csv, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        print(f"  wrote {len(rows)} rows to {args.csv}")


if __name__ == "__main__":
    main()
