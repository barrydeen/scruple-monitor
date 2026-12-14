#!/usr/bin/env python3
"""Scruple fleet monitor — central dashboard and ingest server.

Runs with only the Python standard library.  It receives reports from
`agent.py` on each miner PC, polls configured scruple-pool REST endpoints and
scruple node JSON-RPC endpoints, stores a short history in SQLite, and serves a
small dark dashboard plus JSON APIs.

Usage:
    python3 dashboard.py --config ~/.config/scruple-monitor/config.json
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import secrets
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
SCRIPT_DIR = Path(__file__).resolve().parent
STATIC_DIR = SCRIPT_DIR / "static"

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "scruple-monitor" / "config.json"
DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "scruple-monitor" / "monitor.db"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def expand_path(value: str | None, default: Path | None = None) -> Path | None:
    if not value:
        return default
    p = Path(os.path.expanduser(value))
    return p if p.is_absolute() else (SCRIPT_DIR / p)


def load_config(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(
            f"config not found: {path}\n"
            f"copy config.example.json to {path} and edit it first."
        )
    with path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.setdefault("bind", "0.0.0.0")
    cfg.setdefault("port", 4096)
    cfg.setdefault("db_path", str(DEFAULT_DB_PATH))
    cfg.setdefault("agent_token", "")
    cfg.setdefault("ui_token", "")
    cfg.setdefault("poll_interval", 15)
    cfg.setdefault("offline_after_secs", 45)
    cfg.setdefault("stale_log_after_secs", 120)
    cfg.setdefault("high_temp_c", 85)
    cfg.setdefault("rejected_warn_pct", 2.0)
    cfg.setdefault("retention_days", 30)
    cfg.setdefault("pool_targets", [])
    cfg.setdefault("nodes", [])
    cfg.setdefault("verify_tls", True)
    cfg.setdefault("block_time_secs", 300)
    cfg.setdefault("network_window_blocks", 144)
    cfg.setdefault("odds_windows_hours", [1, 6, 24, 72, 168, 720])
    if not cfg["agent_token"]:
        cfg["agent_token"] = secrets.token_urlsafe(32)
    cfg["db_path"] = str(expand_path(cfg["db_path"], DEFAULT_DB_PATH))
    return cfg


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosts (
    hostname TEXT PRIMARY KEY,
    display_name TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unknown',
    status_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    hostname TEXT NOT NULL,
    hashrate REAL NOT NULL DEFAULT 0,
    best_diff INTEGER NOT NULL DEFAULT 0,
    accepted INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    blocks INTEGER NOT NULL DEFAULT 0,
    lifetime_blocks INTEGER NOT NULL DEFAULT 0,
    cpu_pct REAL NOT NULL DEFAULT 0,
    mem_used_pct REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unknown'
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS idx_samples_host_ts ON samples(hostname, ts);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS pool_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    label TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pool_samples_ts ON pool_samples(ts);
CREATE TABLE IF NOT EXISTS node_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    name TEXT NOT NULL,
    json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_node_samples_ts ON node_samples(ts);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        with self.lock, self._connect() as db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=30000")
        return db

    def upsert_host(self, report: dict, status: str, reason: str) -> None:
        now = int(time.time())
        hostname = report["hostname"]
        with self.lock, self._connect() as db:
            row = db.execute(
                "SELECT first_seen, report_json, status, status_reason FROM hosts WHERE hostname=?",
                (hostname,),
            ).fetchone()
            is_new = row is None
            if is_new:
                db.execute(
                    "INSERT INTO hosts(hostname, display_name, first_seen, last_seen, report_json, status, status_reason) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        hostname,
                        report.get("display_name") or hostname,
                        now,
                        now,
                        json.dumps(report, separators=(",", ":")),
                        status,
                        reason,
                    ),
                )
                self._event(db, hostname, "host_seen", "info", f"{hostname} joined the fleet")
            else:
                # Keep the evaluated status; the health loop owns it and avoids churn
                # between an agent report and the next evaluation pass.
                db.execute(
                    "UPDATE hosts SET display_name=?, last_seen=?, report_json=? WHERE hostname=?",
                    (
                        report.get("display_name") or hostname,
                        now,
                        json.dumps(report, separators=(",", ":")),
                        hostname,
                    ),
                )
            # Sample row
            tel = report.get("telemetry") or {}
            sysinfo = report.get("system") or {}
            miner = report.get("miner") or {}
            mem_total = float(sysinfo.get("mem_total_mb") or 0)
            mem_avail = float(sysinfo.get("mem_available_mb") or 0)
            mem_pct = ((mem_total - mem_avail) / mem_total * 100.0) if mem_total > 0 else 0.0
            db.execute(
                "INSERT INTO samples(ts, hostname, hashrate, best_diff, accepted, rejected, blocks, "
                "lifetime_blocks, cpu_pct, mem_used_pct, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    hostname,
                    float(tel.get("hashrate_hps") or 0),
                    int(tel.get("best_difficulty") or 0),
                    int(tel.get("accepted_shares_session") or 0),
                    int(tel.get("rejected_shares_session") or 0),
                    int(tel.get("session_blocks") or 0),
                    int(tel.get("lifetime_blocks") or 0),
                    float(miner.get("process_cpu_pct") or 0),
                    mem_pct,
                    status,
                ),
            )
            prev = json.loads(row["report_json"]) if row else None
            if prev:
                self._detect_counters(db, hostname, prev, report)

    def insert_sample(self, hostname: str, tel: dict, miner: dict, sysinfo: dict, status: str) -> None:
        mem_total = float(sysinfo.get("mem_total_mb") or 0)
        mem_avail = float(sysinfo.get("mem_available_mb") or 0)
        mem_pct = ((mem_total - mem_avail) / mem_total * 100.0) if mem_total > 0 else 0.0
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT INTO samples(ts, hostname, hashrate, best_diff, accepted, rejected, blocks, "
                "lifetime_blocks, cpu_pct, mem_used_pct, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    int(time.time()),
                    hostname,
                    float(tel.get("hashrate_hps") or 0),
                    int(tel.get("best_difficulty") or 0),
                    int(tel.get("accepted_shares_session") or 0),
                    int(tel.get("rejected_shares_session") or 0),
                    int(tel.get("session_blocks") or 0),
                    int(tel.get("lifetime_blocks") or 0),
                    float(miner.get("process_cpu_pct") or 0),
                    mem_pct,
                    status,
                ),
            )

    def _detect_counters(self, db, hostname: str, prev: dict, cur: dict) -> None:
        p = (prev.get("telemetry") or {})
        c = (cur.get("telemetry") or {})
        if int(c.get("lifetime_blocks") or 0) > int(p.get("lifetime_blocks") or 0):
            delta = int(c.get("lifetime_blocks") or 0) - int(p.get("lifetime_blocks") or 0)
            height = c.get("height")
            msg = f"{hostname} found {delta} block(s)"
            if height:
                msg += f" at height {height}"
            self._event(db, hostname, "block_found", "success", msg)
        if int(c.get("best_difficulty") or 0) > int(p.get("best_difficulty") or 0):
            self._event(
                db,
                hostname,
                "best_difficulty",
                "info",
                f"{hostname} new best difficulty {int(c.get('best_difficulty') or 0):,}",
            )

    def _event(self, db, hostname: str, kind: str, severity: str, message: str) -> None:
        db.execute(
            "INSERT INTO events(ts, hostname, kind, severity, message) VALUES(?,?,?,?,?)",
            (int(time.time()), hostname, kind, severity, message[:500]),
        )

    def event(self, hostname: str, kind: str, severity: str, message: str) -> None:
        with self.lock, self._connect() as db:
            self._event(db, hostname, kind, severity, message)

    def update_status(self, hostname: str, status: str, reason: str) -> None:
        with self.lock, self._connect() as db:
            row = db.execute(
                "SELECT status FROM hosts WHERE hostname=?", (hostname,)
            ).fetchone()
            if not row:
                return
            if row["status"] != status:
                self._event(
                    db,
                    hostname,
                    "status_change",
                    "warning" if status in ("warning", "critical", "offline") else "info",
                    f"{hostname}: {row['status']} -> {status} ({reason})",
                )
            db.execute(
                "UPDATE hosts SET status=?, status_reason=? WHERE hostname=?",
                (status, reason, hostname),
            )

    def hosts(self) -> list[dict]:
        with self.lock, self._connect() as db:
            rows = db.execute("SELECT * FROM hosts ORDER BY hostname").fetchall()
        out = []
        for row in rows:
            try:
                report = json.loads(row["report_json"])
            except Exception:
                report = {}
            out.append(
                {
                    "hostname": row["hostname"],
                    "display_name": row["display_name"],
                    "first_seen": row["first_seen"],
                    "last_seen": row["last_seen"],
                    "status": row["status"],
                    "status_reason": row["status_reason"],
                    "report": report,
                }
            )
        return out

    def events(self, limit: int = 100) -> list[dict]:
        with self.lock, self._connect() as db:
            rows = db.execute(
                "SELECT ts, hostname, kind, severity, message FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def insert_pool_sample(self, label: str, address: str, payload: dict) -> None:
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT INTO pool_samples(ts, label, address, json) VALUES(?,?,?,?)",
                (int(time.time()), label, address, json.dumps(payload, separators=(",", ":"))),
            )

    def insert_node_sample(self, name: str, payload: dict) -> None:
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT INTO node_samples(ts, name, json) VALUES(?,?,?)",
                (int(time.time()), name, json.dumps(payload, separators=(",", ":"))),
            )

    def prune(self, retention_days: int) -> None:
        cutoff = int(time.time()) - retention_days * 86400
        with self.lock, self._connect() as db:
            db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            db.execute("DELETE FROM pool_samples WHERE ts < ?", (cutoff,))
            db.execute("DELETE FROM node_samples WHERE ts < ?", (cutoff,))
            db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))

    def history(self, hours: int, bucket_secs: int = 300) -> dict:
        since = int(time.time()) - hours * 3600
        with self.lock, self._connect() as db:
            rows = db.execute(
                "SELECT ts, hostname, hashrate, best_diff, lifetime_blocks, status FROM samples "
                "WHERE ts >= ? ORDER BY ts",
                (since,),
            ).fetchall()
        per_host: dict[str, dict[int, dict]] = defaultdict(dict)
        for row in rows:
            ts = row["ts"]
            b = ts - (ts % bucket_secs)
            hb = per_host[row["hostname"]].setdefault(
                b, {"ts": b, "hashrate": 0.0, "best_diff": 0, "blocks": 0}
            )
            hb["hashrate"] = max(hb["hashrate"], float(row["hashrate"] or 0))
            hb["best_diff"] = max(hb["best_diff"], int(row["best_diff"] or 0))
            hb["blocks"] = max(hb["blocks"], int(row["lifetime_blocks"] or 0))
        # Fleet aggregate for a bucket is the sum of each host's peak in that bucket,
        # not the sum of every sample (which would multiply by report frequency).
        agg_map: dict[int, dict] = {}
        for host, buckets_for_host in per_host.items():
            for b, hb in buckets_for_host.items():
                agg = agg_map.setdefault(b, {"ts": b, "hashrate": 0.0, "miners": 0})
                if hb["hashrate"] > 0:
                    agg["hashrate"] += hb["hashrate"]
                    agg["miners"] += 1
        return {
            "aggregate": [agg_map[k] for k in sorted(agg_map)],
            "hosts": {
                host: [vals[k] for k in sorted(vals)]
                for host, vals in per_host.items()
            },
        }


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def http_get_json(url: str, timeout: float = 10.0, verify_tls: bool = True) -> dict:
    ctx = None
    if url.startswith("https://") and not verify_tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": f"scruple-monitor/{VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read(4 * 1024 * 1024)
    return json.loads(raw.decode("utf-8"))


def normalize_pool_base(url: str) -> str:
    u = url.strip().rstrip("/")
    for suffix in ("/ws", "/api/v1"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
    return u


def rpc_call(url: str, method: str, params: dict | None, token: str | None, verify_tls: bool) -> dict:
    payload = json.dumps({"method": method, "params": params or {}}).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Scruple-Cookie"] = token.strip()
    ctx = None
    if url.startswith("https://") and not verify_tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        raw = resp.read(16 * 1024 * 1024)
    obj = json.loads(raw.decode("utf-8"))
    if not obj.get("ok"):
        raise RuntimeError(obj.get("error") or "RPC error")
    return obj.get("result") or {}


def parse_compact_bits(value) -> int | None:
    """Parse a compact (nBits) target from an int or a '0x...' hex string."""
    try:
        bits = int(value, 16) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        return None
    return bits if bits > 0 else None


def bits_to_target(bits: int) -> int:
    """Decode Bitcoin-style compact target bits into a 256-bit target."""
    exponent = bits >> 24
    mantissa = bits & 0xFFFFFF
    if exponent <= 3:
        return mantissa >> (8 * (3 - exponent))
    return mantissa << (8 * (exponent - 3))


def work_from_bits(bits: int) -> int:
    """Expected hashes to solve a block at `bits`: floor(2^256 / (target + 1))."""
    target = bits_to_target(bits)
    if target <= 0:
        return 1
    return ((1 << 256) - 1 - target) // (target + 1) + 1


def read_cookie(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip()
    if v.startswith("/") or v.startswith("~"):
        p = Path(os.path.expanduser(v))
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return v


# ---------------------------------------------------------------------------
# Pollers and health evaluation
# ---------------------------------------------------------------------------

class Monitor:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.store = Store(cfg["db_path"])
        self.pool_state: dict[str, dict] = {}
        self.node_state: dict[str, dict] = {}
        self.state_lock = threading.Lock()
        self.pool_sample_times: dict[str, int] = {}
        self.stop = threading.Event()
        self.started_at = int(time.time())

    # -- pool ---------------------------------------------------------------
    def poll_pool_target(self, target: dict) -> None:
        label = str(target.get("label") or target.get("address") or "pool")
        address = str(target.get("address") or "")
        base = normalize_pool_base(str(target.get("pool_url") or ""))
        out = {
            "label": label,
            "address": address,
            "pool_url": base,
            "fetched_at": int(time.time()),
            "error": None,
            "stats": {},
            "miner": {},
            "blocks": [],
            "payouts": [],
        }
        errors = []
        for key, path in (
            ("stats", "/api/v1/stats"),
            ("blocks", "/api/v1/blocks"),
            ("payouts", "/api/v1/payouts"),
        ):
            if not base:
                continue
            try:
                out[key] = http_get_json(f"{base}{path}", verify_tls=self.cfg["verify_tls"])
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{path}: {exc}")
        if base and address:
            try:
                out["miner"] = http_get_json(
                    f"{base}/api/v1/miner/{urllib.parse.quote(address, safe='')}",
                    verify_tls=self.cfg["verify_tls"],
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"/api/v1/miner: {exc}")
        if errors:
            out["error"] = "; ".join(errors)
        with self.state_lock:
            self.pool_state[label] = out
        try:
            self.store.insert_pool_sample(
                label, address, {"stats": out["stats"], "miner": out["miner"]}
            )
        except Exception:
            pass

    def pool_loop(self) -> None:
        while not self.stop.is_set():
            targets = self.cfg.get("pool_targets") or []
            if targets:
                threads = [
                    threading.Thread(target=self.poll_pool_target, args=(t,), daemon=True)
                    for t in targets
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20)
            self.stop.wait(max(5, int(self.cfg["poll_interval"])))

    # -- node ---------------------------------------------------------------
    def network_stats(self, url: str, token: str | None, info: dict) -> dict:
        """Estimate network hashrate and difficulty from recent chain headers.

        Network hashrate is the sum of per-block work divided by the timestamp
        span of those blocks, which is the standard estimate used by pool
        dashboards. The next-block target is reported separately so the UI can
        show the difficulty miners are currently up against.
        """
        window = max(2, min(2000, int(self.cfg["network_window_blocks"])))
        block_time = max(1, int(self.cfg["block_time_secs"]))
        bits = parse_compact_bits(info.get("next_target_bits"))
        out: dict = {
            "sampled_at": int(time.time()),
            "block_time_secs": block_time,
            "next_difficulty_work": work_from_bits(bits) if bits else 0,
            "network_hashrate_hps": 0.0,
            "avg_work_per_block": 0.0,
            "observed_block_secs": 0.0,
            "window_blocks": 0,
            "error": None,
        }
        try:
            res = rpc_call(url, "get_headers", {"count": window}, token, self.cfg["verify_tls"])
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
            return out
        headers = sorted(
            (h for h in (res.get("headers") or []) if h.get("height") is not None),
            key=lambda h: int(h.get("height") or 0),
        )
        works: list[int] = []
        stamps: list[int] = []
        for h in headers:
            hb = parse_compact_bits(h.get("target_bits"))
            ts = int(h.get("timestamp") or 0)
            if not hb or ts <= 0:
                continue
            works.append(work_from_bits(hb))
            stamps.append(ts)
        if len(stamps) < 2 or stamps[-1] <= stamps[0]:
            return out
        span = stamps[-1] - stamps[0]
        out["window_blocks"] = len(stamps)
        out["avg_work_per_block"] = sum(works) / len(works)
        out["observed_block_secs"] = span / (len(works) - 1)
        out["network_hashrate_hps"] = sum(works) / span
        return out

    def poll_node(self, node: dict) -> None:
        name = str(node.get("name") or node.get("rpc_url") or "node")
        url = str(node.get("rpc_url") or "")
        token = read_cookie(node.get("cookie"))
        out = {"name": name, "rpc_url": url, "fetched_at": int(time.time()), "error": None, "info": {}, "network": None}
        try:
            out["info"] = rpc_call(url, "info", {}, token, self.cfg["verify_tls"])
            out["network"] = self.network_stats(url, token, out["info"])
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
        with self.state_lock:
            self.node_state[name] = out
        try:
            self.store.insert_node_sample(
                name, {"info": out["info"], "network": out["network"], "error": out["error"]}
            )
        except Exception:
            pass

    def node_loop(self) -> None:
        while not self.stop.is_set():
            nodes = self.cfg.get("nodes") or []
            if nodes:
                threads = [
                    threading.Thread(target=self.poll_node, args=(n,), daemon=True)
                    for n in nodes
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20)
            self.stop.wait(max(5, int(self.cfg["poll_interval"])))

    # -- health -------------------------------------------------------------
    def evaluate_host(self, host: dict, now: int) -> tuple[str, str]:
        report = host.get("report") or {}
        miner = report.get("miner") or {}
        tel = report.get("telemetry") or {}
        sysinfo = report.get("system") or {}
        age = now - int(host.get("last_seen") or 0)
        offline_after = int(self.cfg["offline_after_secs"])
        stale_after = int(self.cfg["stale_log_after_secs"])
        if age > offline_after:
            return "offline", f"no heartbeat for {age}s"
        if not miner.get("found"):
            return "critical", "scruple miner process not found"
        if tel.get("initializing"):
            return "starting", "initializing RandomX dataset"
        last_log = int(tel.get("last_log_at") or 0)
        if tel.get("source") in (None, "none"):
            return "warning", "no miner telemetry source (journal/stats file)"
        if last_log and now - last_log > stale_after:
            return "warning", f"miner log is stale ({now - last_log}s)"
        if miner.get("kind") == "pool" and tel.get("connected") is False:
            return "warning", "pool connection is down"
        hps = float(tel.get("hashrate_hps") or 0)
        if hps <= 0:
            return "warning", "hashrate is zero"
        rejected = int(tel.get("rejected_shares_session") or 0)
        accepted = int(tel.get("accepted_shares_session") or 0)
        if accepted + rejected > 20:
            pct = rejected / (accepted + rejected) * 100.0
            if pct > float(self.cfg["rejected_warn_pct"]):
                return "warning", f"rejected share rate {pct:.1f}%"
        temp = float(sysinfo.get("cpu_temp_c") or 0)
        if temp and temp > float(self.cfg["high_temp_c"]):
            return "warning", f"CPU temperature {temp:.0f}°C"
        return "healthy", "mining"

    def health_loop(self) -> None:
        while not self.stop.is_set():
            now = int(time.time())
            for host in self.store.hosts():
                status, reason = self.evaluate_host(host, now)
                if status != host["status"] or reason != host["status_reason"]:
                    self.store.update_status(host["hostname"], status, reason)
            self.stop.wait(5)

    def prune_loop(self) -> None:
        while not self.stop.is_set():
            try:
                self.store.prune(int(self.cfg["retention_days"]))
            except Exception:
                pass
            self.stop.wait(3600)

    def start(self) -> None:
        for fn in (self.pool_loop, self.node_loop, self.health_loop, self.prune_loop):
            threading.Thread(target=fn, daemon=True).start()

    # -- aggregation --------------------------------------------------------
    def match_pool_worker(self, host: dict) -> dict | None:
        report = host.get("report") or {}
        miner = report.get("miner") or {}
        tel = report.get("telemetry") or {}
        if miner.get("kind") != "pool":
            return None
        worker_id = str(tel.get("worker_id") or "")
        worker_name = str(miner.get("worker") or "")
        payout = str(miner.get("payout") or "")
        with self.state_lock:
            targets = list(self.pool_state.values())
        for target in targets:
            address = target.get("address") or ""
            if payout and address and payout != address:
                continue
            miner_data = target.get("miner") or {}
            workers = miner_data.get("active_workers") or []
            if worker_id:
                for w in workers:
                    if str(w.get("worker_id") or "") == worker_id:
                        return {"target": target, "worker": w, "account": miner_data.get("account") or {}}
            if worker_name:
                matches = [w for w in workers if str(w.get("worker_name") or "") == worker_name]
                if len(matches) == 1:
                    return {"target": target, "worker": matches[0], "account": miner_data.get("account") or {}}
        return None

    def network_summary(self, fleet_hps: float, nodes: list[dict]) -> dict | None:
        """Network hashrate, fleet share and solo-mining odds.

        Odds are the chance of finding at least one block in a window:
        1 - exp(-fleet_hps * t / work_per_block). This assumes a constant fleet
        hashrate and the current network difficulty; it is an estimate, not a
        promise, and variance is high for small fleets.
        """
        net = None
        source = None
        info: dict = {}
        for n in nodes:
            candidate = n.get("network") or {}
            if candidate.get("network_hashrate_hps"):
                net = candidate
                source = n.get("name")
                info = n.get("info") or {}
                break
        if not net:
            return None
        network_hps = float(net.get("network_hashrate_hps") or 0)
        work = float(net.get("avg_work_per_block") or 0)
        if network_hps <= 0 or work <= 0:
            return None
        share = fleet_hps / network_hps
        expected_secs = (work / fleet_hps) if fleet_hps > 0 else None
        blocks_per_day = (fleet_hps * 86400.0 / work) if fleet_hps > 0 else 0.0
        reward = int(info.get("block_reward") or 0)
        odds = []
        for hours in self.cfg.get("odds_windows_hours") or []:
            try:
                h = float(hours)
            except (TypeError, ValueError):
                continue
            if h <= 0:
                continue
            prob = 0.0
            if fleet_hps > 0:
                prob = 1.0 - math.exp(-(fleet_hps * h * 3600.0) / work)
            odds.append({"hours": h, "probability": prob})
        return {
            "source_node": source,
            "network_hashrate_hps": network_hps,
            "next_difficulty_work": float(net.get("next_difficulty_work") or 0),
            "avg_work_per_block": work,
            "block_time_secs": int(net.get("block_time_secs") or self.cfg["block_time_secs"]),
            "observed_block_secs": float(net.get("observed_block_secs") or 0),
            "window_blocks": int(net.get("window_blocks") or 0),
            "sampled_at": int(net.get("sampled_at") or 0),
            "fleet_hashrate_hps": fleet_hps,
            "share_pct": share * 100.0,
            "expected_block_secs": expected_secs,
            "expected_blocks_per_day": blocks_per_day,
            "expected_reward_grains_per_day": blocks_per_day * reward if reward else None,
            "odds": odds,
        }

    def build_state(self) -> dict:
        now = int(time.time())
        hosts = self.store.hosts()
        with self.state_lock:
            pools = list(self.pool_state.values())
            nodes = list(self.node_state.values())
        out_hosts = []
        matched_pool_ids: set[str] = set()
        fleet_hps = 0.0
        active = 0
        fleet_blocks = 0
        fleet_best = 0
        alerts = 0
        for host in hosts:
            report = host.get("report") or {}
            miner = report.get("miner") or {}
            tel = report.get("telemetry") or {}
            sysinfo = report.get("system") or {}
            status = host["status"]
            if status in ("warning", "critical", "offline"):
                alerts += 1
            hps = float(tel.get("hashrate_hps") or 0)
            if status not in ("offline", "critical") and now - int(host["last_seen"]) <= int(self.cfg["offline_after_secs"]):
                fleet_hps += hps
                if hps > 0:
                    active += 1
            fleet_blocks += int(tel.get("lifetime_blocks") or 0)
            fleet_best = max(fleet_best, int(tel.get("best_difficulty") or 0))
            pool_match = self.match_pool_worker(host)
            if pool_match:
                w = pool_match["worker"]
                matched_pool_ids.add(str(w.get("worker_id") or ""))
                tel = dict(tel)
                tel["pool_worker_id"] = w.get("worker_id")
                tel["pool_worker_name"] = w.get("worker_name")
                tel["pool_reported_hps"] = w.get("reported_hps")
                tel["pool_best_difficulty"] = w.get("best_difficulty")
                tel["pool_connected_secs"] = w.get("connected_secs")
                fleet_best = max(fleet_best, int(w.get("best_difficulty") or 0))
            out_hosts.append(
                {
                    "hostname": host["hostname"],
                    "display_name": host["display_name"],
                    "first_seen": host["first_seen"],
                    "last_seen": host["last_seen"],
                    "status": status,
                    "status_reason": host["status_reason"],
                    "miner": miner,
                    "telemetry": tel,
                    "system": sysinfo,
                    "pool": pool_match,
                }
            )
        # Pool workers without an agent are still visible from the pool REST API.
        # This makes the fleet view useful before every PC has the agent installed.
        stale_after = int(self.cfg["stale_log_after_secs"])
        for p in pools:
            miner_data = p.get("miner") or {}
            account = miner_data.get("account") or {}
            totals = {
                str(w.get("worker_name") or ""): w
                for w in (miner_data.get("worker_totals") or [])
            }
            name_counts: dict[str, int] = {}
            for w in miner_data.get("active_workers") or []:
                n = str(w.get("worker_name") or "default")
                name_counts[n] = name_counts.get(n, 0) + 1
            for w in miner_data.get("active_workers") or []:
                wid = str(w.get("worker_id") or "")
                if wid in matched_pool_ids:
                    continue
                name = str(w.get("worker_name") or "default")
                ambiguous = name_counts.get(name, 0) > 1
                total = totals.get(name) or {}
                last_share = int(total.get("last_share_at") or 0)
                online = bool(total.get("online", True))
                if not online:
                    status, reason = "offline", "pool worker offline"
                elif last_share and now - last_share > stale_after:
                    status, reason = "warning", f"no pool share for {now - last_share}s"
                else:
                    status, reason = "healthy", "pool worker active"
                if status in ("warning", "critical", "offline"):
                    alerts += 1
                hps = float(w.get("reported_hps") or 0)
                if status != "offline":
                    fleet_hps += hps
                    if hps > 0:
                        active += 1
                fleet_best = max(fleet_best, int(w.get("best_difficulty") or 0))
                synthetic_name = f"pool-worker:{wid or name}"
                out_hosts.append(
                    {
                        "hostname": synthetic_name,
                        "display_name": f"{name} · {wid[-8:] or 'pool'}",
                        "first_seen": p.get("fetched_at") or now,
                        "last_seen": last_share or p.get("fetched_at") or now,
                        "status": status,
                        "status_reason": reason,
                        "miner": {
                            "found": True,
                            "kind": "pool",
                            "worker": name,
                            "payout": p.get("address") or "",
                            "pool_url": p.get("pool_url") or "",
                            "threads": 0,
                            "full_mem": False,
                            "uptime_secs": int(w.get("connected_secs") or 0),
                        },
                        "telemetry": {
                            "source": "pool_api",
                            "hashrate_hps": hps,
                            "best_difficulty": int(w.get("best_difficulty") or 0),
                            "accepted_shares_session": 0 if ambiguous else int(total.get("accepted_shares") or 0),
                            "rejected_shares_session": 0 if ambiguous else int(total.get("rejected_shares") or 0),
                            "shares_ambiguous": ambiguous,
                            "session_blocks": 0,
                            "lifetime_blocks": 0,
                            "connected": True,
                            "height": int((p.get("stats") or {}).get("height") or 0),
                            "last_log_at": last_share,
                            "worker_id": wid,
                            "pool_worker_id": wid,
                            "pool_worker_name": name,
                            "pool_reported_hps": hps,
                            "pool_best_difficulty": int(w.get("best_difficulty") or 0),
                            "pool_connected_secs": int(w.get("connected_secs") or 0),
                            "initializing": False,
                        },
                        "system": {},
                        "pool": {"target": p, "worker": w, "account": account},
                    }
                )
                if now - self.pool_sample_times.get(synthetic_name, 0) >= 60:
                    self.pool_sample_times[synthetic_name] = now
                    last = out_hosts[-1]
                    self.store.insert_sample(
                        synthetic_name, last["telemetry"], last["miner"], {}, status
                    )
        pool_out = []
        pool_accounts = []
        for p in pools:
            stats = p.get("stats") or {}
            miner_data = p.get("miner") or {}
            account = miner_data.get("account") or {}
            pool_out.append(
                {
                    "label": p.get("label"),
                    "pool_url": p.get("pool_url"),
                    "address": p.get("address"),
                    "fetched_at": p.get("fetched_at"),
                    "error": p.get("error"),
                    "stats": stats,
                    "account": account,
                    "active_workers": miner_data.get("active_workers") or [],
                    "worker_totals": miner_data.get("worker_totals") or [],
                    "blocks": p.get("blocks") or [],
                    "payouts": p.get("payouts") or [],
                }
            )
            if account:
                pool_accounts.append(account)
                fleet_best = max(fleet_best, int(account.get("best_difficulty") or 0))
        pool_blocks = max((int(a.get("blocks_found") or 0) for a in pool_accounts), default=0)
        node_out = []
        for n in nodes:
            node_out.append(
                {
                    "name": n.get("name"),
                    "rpc_url": n.get("rpc_url"),
                    "fetched_at": n.get("fetched_at"),
                    "error": n.get("error"),
                    "info": n.get("info") or {},
                    "network": n.get("network"),
                }
            )
        network_out = self.network_summary(fleet_hps, nodes)
        return {
            "version": VERSION,
            "now": now,
            "started_at": self.started_at,
            "summary": {
                "fleet_hashrate_hps": fleet_hps,
                "active_miners": active,
                "hosts_total": len(out_hosts),
                "alerts": alerts,
                "fleet_blocks": fleet_blocks,
                "pool_blocks": pool_blocks,
                "best_difficulty": fleet_best,
            },
            "hosts": out_hosts,
            "pools": pool_out,
            "nodes": node_out,
            "network": network_out,
            "events": self.store.events(100),
            "thresholds": {
                "offline_after_secs": self.cfg["offline_after_secs"],
                "stale_log_after_secs": self.cfg["stale_log_after_secs"],
                "high_temp_c": self.cfg["high_temp_c"],
                "rejected_warn_pct": self.cfg["rejected_warn_pct"],
            },
        }


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    monitor: Monitor
    server_version = f"ScrupleMonitor/{VERSION}"

    def log_message(self, fmt, *args):  # quieter access logs
        if self.path.startswith("/api/"):
            return
        super().log_message(fmt, *args)

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, path: Path, content_type: str):
        try:
            raw = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def _check_ui_auth(self) -> bool:
        token = self.monitor.cfg.get("ui_token") or ""
        if not token:
            return True
        supplied = ""
        header = self.headers.get("Authorization") or ""
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode()
                supplied = decoded.split(":", 1)[-1]
            except Exception:
                supplied = ""
        if not supplied:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            supplied = (q.get("token") or [""])[0]
        return supplied == token

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/") and not self._check_ui_auth():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Scruple Monitor"')
            self.end_headers()
            return
        if path == "/api/state":
            self._send_json(self.monitor.build_state())
        elif path == "/api/history":
            q = urllib.parse.parse_qs(parsed.query)
            try:
                hours = max(1, min(720, int((q.get("hours") or ["24"])[0])))
            except ValueError:
                hours = 24
            self._send_json(self.monitor.store.history(hours))
        elif path == "/api/health":
            self._send_json({"ok": True, "version": VERSION, "now": int(time.time())})
        elif path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        elif path == "/style.css":
            self._send_file(STATIC_DIR / "style.css", "text/css; charset=utf-8")
        elif path == "/app.js":
            self._send_file(STATIC_DIR / "app.js", "application/javascript; charset=utf-8")
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/agent/report":
            self.send_error(404)
            return
        token = self.monitor.cfg.get("agent_token") or ""
        supplied = self.headers.get("X-Monitor-Token") or ""
        if token and not secrets.compare_digest(supplied, token):
            self._send_json({"ok": False, "error": "unauthorized"}, 401)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 512 * 1024:
                raise ValueError("bad Content-Length")
            raw = self.rfile.read(length)
            report = json.loads(raw.decode("utf-8"))
            if not isinstance(report, dict) or not report.get("hostname"):
                raise ValueError("missing hostname")
        except Exception as exc:  # noqa: BLE001
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        # Initial status is refined by the health loop on its next pass.
        self.monitor.store.upsert_host(report, "unknown", "awaiting evaluation")
        self._send_json(
            {
                "ok": True,
                "now": int(time.time()),
                "offline_after_secs": self.monitor.cfg["offline_after_secs"],
            }
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Scruple fleet monitor dashboard")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    ap.add_argument("--print-token", action="store_true", help="print the agent token and exit")
    args = ap.parse_args()
    cfg = load_config(Path(os.path.expanduser(args.config)))
    if args.print_token:
        print(cfg["agent_token"])
        return
    monitor = Monitor(cfg)
    monitor.start()
    Handler.monitor = monitor
    server = ThreadingHTTPServer((cfg["bind"], int(cfg["port"])), Handler)
    print(
        f"scruple-monitor {VERSION} listening on http://{cfg['bind']}:{cfg['port']} "
        f"(db: {cfg['db_path']})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
