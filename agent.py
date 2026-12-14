#!/usr/bin/env python3
"""Scruple fleet monitor agent.

Install this on each miner PC.  It discovers the local scruple miner process,
reads its systemd journal (or a configured log file) for live hashrate, share,
block and best-difficulty telemetry, adds host/process/system health, and
reports to the central dashboard.  Works for both pool mining and solo mining.

Usage:
    python3 agent.py --config /etc/scruple-monitor/agent.json --once
    python3 agent.py --config /etc/scruple-monitor/agent.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_CONFIG = Path.home() / ".config" / "scruple-monitor" / "agent.json"
STATE_PATH = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "scruple-monitor-agent" / "state.json"

MINER_EXES = {"scruple", "scruple-gui"}

POOL_STAT = re.compile(
    r"\[pool-miner\]\s+conn=(true|false)\s+h=(\d+)\s+hashrate=(\d+)\s+H/s\s+"
    r"accepted=(\d+)\s+rejected=(\d+)\s+blocks=(\d+)\s+pending=(\d+)\s+gr"
    r"(?:\s+best_diff=(\d+))?"
)
POOL_WORKER = re.compile(r"\[pool-miner\]\s+connected to .*?worker_id=(\S+)")
POOL_SHARE = re.compile(r"\[pool-miner\]\s+submitting share diff[≈~](\d+)")
POOL_BLOCK = re.compile(r"\[pool-miner\]\s+BLOCK FOUND BY POOL")
SOLO_STAT = re.compile(
    r"\[miner\]\s+height=(\d+)\s+hashrate=([\d.]+)\s+H/s\s+total_hashes=(\d+)\s+"
    r"blocks_found=(\d+)(?:\s+best_diff=(\d+))?"
)
SOLO_INIT = re.compile(
    r"\[miner\]\s+initializing RandomX dataset\.\.\.\s+\(height=(\d+),\s*blocks_found=(\d+)"
    r"(?:,\s*best_diff=(\d+))?\)?"
)
SOLO_BLOCK = re.compile(r"\[miner\]\s+FOUND BLOCK!\s+height=(\d+)")
SOLO_START = re.compile(r"\[miner\]\s+starting continuous solo miner -> rpc=(\S+)\s+addr=(\S+)\s+threads=(\d+)")
POOL_START = re.compile(r"\[pool-miner\]\s+starting -> url=(\S+)\s+addr=(\S+)\s+worker=(\S+)\s+threads=(\d+)")
JOURNAL_LINE = re.compile(r"^(\d+(?:\.\d+)?)\s+\S+\s+\S+:\s+(.*)$")


def log(msg: str) -> None:
    print(f"[agent] {msg}", file=sys.stderr, flush=True)


def load_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, separators=(",", ":"))
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def parse_cmdline(argv: list[str]) -> dict:
    out: dict = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("--"):
            keyval = arg[2:]
            if "=" in keyval:
                key, val = keyval.split("=", 1)
                out[key] = val
            elif i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                out[keyval] = argv[i + 1]
                i += 1
            else:
                out[keyval] = True
        i += 1
    return out


def read_proc(pid: int) -> dict | None:
    base = Path("/proc") / str(pid)
    try:
        raw = (base / "cmdline").read_bytes()
    except OSError:
        return None
    argv = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
    if not argv:
        return None
    try:
        exe = os.path.basename(os.readlink(base / "exe"))
    except OSError:
        exe = os.path.basename(argv[0])
    if exe not in MINER_EXES and os.path.basename(argv[0]) not in MINER_EXES:
        return None
    args = parse_cmdline(argv[1:])
    sub = argv[1] if len(argv) > 1 else ""
    if exe == "scruple-gui":
        kind = "gui"
    elif sub == "mine":
        kind = "pool" if "pool" in args else "solo"
    elif "mine" in argv:
        kind = "pool" if "pool" in args else "solo"
    else:
        return None
    return {"pid": pid, "exe": exe, "argv": argv, "args": args, "kind": kind}


def find_miners() -> list[dict]:
    miners = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        proc = read_proc(int(entry.name))
        if proc:
            miners.append(proc)
    # Prefer a process actually mining over an idle node/GUI process.
    miners.sort(key=lambda m: (m["kind"] in ("pool", "solo"), m["kind"] == "solo"), reverse=True)
    return miners


def proc_cgroup_unit(pid: int) -> str | None:
    try:
        text = (Path("/proc") / str(pid) / "cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        for part in line.split(":", 2)[-1].split("/"):
            if part.endswith(".service") or part.endswith(".scope"):
                return part
    return None


def proc_stats(pid: int, prev: dict | None) -> dict:
    out = {"process_cpu_pct": 0.0, "machine_cpu_pct": 0.0, "rss_mb": 0.0, "uptime_secs": 0}
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
        after = stat.rsplit(")", 1)[1].strip().split()
        utime, stime = int(after[11]), int(after[12])
        starttime = int(after[19])
        hz = os.sysconf("SC_CLK_TCK")
        boot = 0
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                boot = int(line.split()[1])
                break
        out["uptime_secs"] = max(0, int(time.time() - boot - starttime / hz))
        now = time.time()
        if prev and prev.get("pid") == pid:
            dt = now - float(prev.get("ts") or now)
            if dt > 0.5:
                ticks = (utime + stime) - int(prev.get("ticks") or 0)
                raw = ticks / hz / dt * 100.0
                out["process_cpu_pct"] = round(raw, 1)
                out["machine_cpu_pct"] = round(raw / max(1, os.cpu_count() or 1), 1)
        out["_ticks"] = utime + stime
        out["_ts"] = now
    except (OSError, ValueError, IndexError):
        pass
    try:
        status = (Path("/proc") / str(pid) / "status").read_text(encoding="utf-8")
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                out["rss_mb"] = round(int(line.split()[1]) / 1024.0, 1)
                break
    except (OSError, ValueError):
        pass
    return out


def read_temp_c() -> float:
    temps = []
    for pattern in ("/sys/class/thermal/thermal_zone*/temp", "/sys/class/hwmon/hwmon*/temp*_input"):
        for path in Path("/").glob(pattern.lstrip("/")):
            try:
                val = int(path.read_text(encoding="utf-8").strip())
                c = val / 1000.0 if val > 1000 else float(val)
                if 0 < c < 150:
                    temps.append(c)
            except (OSError, ValueError):
                continue
    return round(max(temps), 1) if temps else 0.0


def system_stats() -> dict:
    out: dict = {
        "os": platform.platform(),
        "kernel": platform.release(),
        "cpu_count": os.cpu_count() or 1,
        "cpu_temp_c": read_temp_c(),
        "load1": 0.0,
        "load5": 0.0,
        "load15": 0.0,
        "mem_total_mb": 0.0,
        "mem_available_mb": 0.0,
        "uptime_secs": 0,
    }
    try:
        parts = Path("/proc/loadavg").read_text(encoding="utf-8").split()
        out["load1"], out["load5"], out["load15"] = map(float, parts[:3])
    except (OSError, ValueError):
        pass
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            mem[key] = int(rest.split()[0])
        out["mem_total_mb"] = round(mem.get("MemTotal", 0) / 1024.0, 1)
        out["mem_available_mb"] = round(mem.get("MemAvailable", 0) / 1024.0, 1)
    except (OSError, ValueError):
        pass
    try:
        out["uptime_secs"] = int(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError):
        pass
    return out


def local_ip(dashboard_url: str) -> str:
    try:
        host = urllib.parse.urlparse(dashboard_url).hostname or "8.8.8.8"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, 80))
            return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return ""


def journal_lines(unit: str, count: int = 600, user: bool = False) -> list[tuple[float, str]]:
    cmd = ["journalctl"]
    if user:
        cmd.append("--user")
    cmd += ["-u", unit, "-n", str(count), "-o", "short-unix", "--no-pager"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    lines = []
    for line in proc.stdout.splitlines():
        m = JOURNAL_LINE.match(line)
        if m:
            lines.append((float(m.group(1)), m.group(2)))
        elif line.strip():
            lines.append((time.time(), line))
    return lines


def journal_grep(unit: str, pattern: str, count: int = 5, user: bool = False) -> list[tuple[float, str]]:
    cmd = ["journalctl"]
    if user:
        cmd.append("--user")
    cmd += ["-u", unit, "-g", pattern, "-n", str(count), "-o", "short-unix", "--no-pager"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        m = JOURNAL_LINE.match(line)
        if m:
            out.append((float(m.group(1)), m.group(2)))
    return out


def file_lines(path: Path, max_bytes: int = 512 * 1024) -> list[tuple[float, str]]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
        mtime = path.stat().st_mtime
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        m = JOURNAL_LINE.match(line)
        if m:
            out.append((float(m.group(1)), m.group(2)))
        elif line.strip():
            out.append((mtime, line))
    return out


def parse_telemetry(lines: list[tuple[float, str]], kind: str) -> dict:
    tel = {
        "source": "none",
        "hashrate_hps": 0.0,
        "total_hashes": 0,
        "session_blocks": 0,
        "accepted_shares_session": 0,
        "rejected_shares_session": 0,
        "pending_grains": 0,
        "best_difficulty": 0,
        "connected": None,
        "height": 0,
        "worker_id": "",
        "initializing": False,
        "last_log_at": 0,
    }
    best = 0
    for ts, msg in lines:
        recognized = False
        m = POOL_STAT.search(msg)
        if m:
            recognized = True
            tel["initializing"] = False
            tel["connected"] = m.group(1) == "true"
            tel["height"] = int(m.group(2))
            tel["hashrate_hps"] = float(m.group(3))
            tel["accepted_shares_session"] = int(m.group(4))
            tel["rejected_shares_session"] = int(m.group(5))
            tel["session_blocks"] = int(m.group(6))
            tel["pending_grains"] = int(m.group(7))
            if m.group(8):
                best = max(best, int(m.group(8)))
        m = POOL_WORKER.search(msg)
        if m:
            recognized = True
            tel["worker_id"] = m.group(1)
        m = POOL_SHARE.search(msg)
        if m:
            recognized = True
            best = max(best, int(m.group(1)))
        if POOL_BLOCK.search(msg):
            recognized = True
        m = SOLO_STAT.search(msg)
        if m:
            recognized = True
            tel["initializing"] = False
            tel["height"] = int(m.group(1))
            tel["hashrate_hps"] = float(m.group(2))
            tel["total_hashes"] = int(m.group(3))
            tel["session_blocks"] = int(m.group(4))
            if m.group(5):
                best = max(best, int(m.group(5)))
        m = SOLO_INIT.search(msg)
        if m:
            recognized = True
            tel["initializing"] = True
            tel["height"] = int(m.group(1))
            tel["session_blocks"] = int(m.group(2))
            if m.group(3):
                best = max(best, int(m.group(3)))
        m = SOLO_BLOCK.search(msg)
        if m:
            recognized = True
            tel["height"] = int(m.group(1))
        if SOLO_START.search(msg) or POOL_START.search(msg):
            recognized = True
        if recognized:
            tel["last_log_at"] = int(ts)
    if kind == "pool":
        tel["source"] = "journal" if lines else "none"
    else:
        tel["source"] = "journal" if lines else "none"
    tel["best_difficulty"] = best
    return tel


def merge_stats_file(tel: dict, path: Path) -> dict:
    data = load_json(path, None)
    if not isinstance(data, dict):
        return tel
    updated = int(data.get("updated_at") or 0)
    if updated and time.time() - updated > 60:
        return tel
    mapping = {
        "hashrate_hps": "hashrate_hps",
        "total_hashes": "total_hashes",
        "session_blocks": "session_blocks",
        "blocks_found": "session_blocks",
        "accepted_shares": "accepted_shares_session",
        "rejected_shares": "rejected_shares_session",
        "pending_grains": "pending_grains",
        "best_difficulty": "best_difficulty",
        "connected": "connected",
        "height": "height",
        "worker_id": "worker_id",
        "initializing": "initializing",
    }
    for src, dst in mapping.items():
        if src in data and data[src] is not None:
            tel[dst] = data[src]
    tel["source"] = "stats_file"
    if updated:
        tel["last_log_at"] = updated
    return tel


def update_lifetime(state: dict, tel: dict) -> dict:
    session_blocks = int(tel.get("session_blocks") or 0)
    last_blocks = int(state.get("last_session_blocks") or 0)
    lifetime_blocks = int(state.get("lifetime_blocks") or 0)
    if session_blocks < last_blocks:
        lifetime_blocks += session_blocks
    else:
        lifetime_blocks += session_blocks - last_blocks
    state["last_session_blocks"] = session_blocks
    state["lifetime_blocks"] = lifetime_blocks

    accepted = int(tel.get("accepted_shares_session") or 0)
    last_accepted = int(state.get("last_accepted_session") or 0)
    lifetime_accepted = int(state.get("lifetime_accepted") or 0)
    if accepted < last_accepted:
        lifetime_accepted += accepted
    else:
        lifetime_accepted += accepted - last_accepted
    state["last_accepted_session"] = accepted
    state["lifetime_accepted"] = lifetime_accepted

    rejected = int(tel.get("rejected_shares_session") or 0)
    last_rejected = int(state.get("last_rejected_session") or 0)
    lifetime_rejected = int(state.get("lifetime_rejected") or 0)
    if rejected < last_rejected:
        lifetime_rejected += rejected
    else:
        lifetime_rejected += rejected - last_rejected
    state["last_rejected_session"] = rejected
    state["lifetime_rejected"] = lifetime_rejected

    best = max(int(state.get("best_difficulty") or 0), int(tel.get("best_difficulty") or 0))
    state["best_difficulty"] = best
    tel["lifetime_blocks"] = lifetime_blocks
    tel["lifetime_accepted_shares"] = lifetime_accepted
    tel["lifetime_rejected_shares"] = lifetime_rejected
    tel["best_difficulty"] = best
    return tel


def build_report(cfg: dict, state: dict) -> dict:
    miners = find_miners()
    miner = miners[0] if miners else None
    now = int(time.time())
    hostname = cfg.get("hostname") or socket.gethostname()
    display_name = cfg.get("display_name") or hostname
    dashboard_url = cfg.get("dashboard_url") or ""

    report = {
        "hostname": hostname,
        "display_name": display_name,
        "ip": local_ip(dashboard_url) if dashboard_url else "",
        "agent_version": VERSION,
        "timestamp": now,
        "miner": {"found": False},
        "telemetry": {"source": "none", "last_log_at": 0},
        "system": system_stats(),
    }
    if not miner:
        state["prev_proc"] = None
        return report

    args = miner["args"]
    unit = proc_cgroup_unit(miner["pid"])
    stats = proc_stats(miner["pid"], state.get("prev_proc"))
    state["prev_proc"] = {
        "pid": miner["pid"],
        "ticks": stats.pop("_ticks", 0),
        "ts": stats.pop("_ts", time.time()),
    }
    kind = miner["kind"]
    report["miner"] = {
        "found": True,
        "pid": miner["pid"],
        "kind": kind,
        "unit": unit or "",
        "cmdline": " ".join(miner["argv"])[:500],
        "exe": miner["exe"],
        "network": args.get("network") or "",
        "pool_url": args.get("pool") if isinstance(args.get("pool"), str) else "",
        "rpc": args.get("rpc") if isinstance(args.get("rpc"), str) else "",
        "data_dir": args.get("data-dir") if isinstance(args.get("data-dir"), str) else "",
        "payout": args.get("to") or args.get("address") or "",
        "wallet": args.get("wallet") if isinstance(args.get("wallet"), str) else "",
        "worker": args.get("worker") if isinstance(args.get("worker"), str) else "",
        "threads": int(args.get("threads") or 0) if str(args.get("threads") or "").isdigit() else 0,
        "full_mem": bool(args.get("full-mem")),
        "continuous": bool(args.get("continuous")),
        "uptime_secs": stats.get("uptime_secs", 0),
        "process_cpu_pct": stats.get("process_cpu_pct", 0.0),
        "machine_cpu_pct": stats.get("machine_cpu_pct", 0.0),
        "rss_mb": stats.get("rss_mb", 0.0),
    }

    journal_user = bool(cfg.get("journal_user"))
    lines: list[tuple[float, str]] = []
    units = cfg.get("journal_units") or []
    if unit and unit not in units:
        units = [unit] + list(units)
    for u in units:
        lines.extend(journal_lines(u, user=journal_user))
    for lf in cfg.get("log_files") or []:
        lines.extend(file_lines(Path(os.path.expanduser(lf))))
    lines.sort(key=lambda item: item[0])

    tel = parse_telemetry(lines, kind)
    if kind == "pool" and not tel.get("worker_id"):
        for u in units:
            for _ts, msg in journal_grep(u, "worker_id=", 5, user=journal_user):
                m = POOL_WORKER.search(msg)
                if m:
                    tel["worker_id"] = m.group(1)
                    break
            if tel.get("worker_id"):
                break
    stats_file = cfg.get("stats_file")
    if stats_file:
        tel = merge_stats_file(tel, Path(os.path.expanduser(stats_file)))
    if tel.get("source") == "none" and kind == "gui":
        tel["source"] = "process_only"
    tel = update_lifetime(state, tel)
    report["telemetry"] = tel
    return report


def post_report(cfg: dict, report: dict) -> None:
    url = cfg["dashboard_url"].rstrip("/") + "/api/agent/report"
    raw = json.dumps(report, separators=(",", ":")).encode()
    req = urllib.request.Request(
        url,
        data=raw,
        headers={
            "Content-Type": "application/json",
            "X-Monitor-Token": cfg.get("token") or "",
            "User-Agent": f"scruple-monitor-agent/{VERSION}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read(4096)
    obj = json.loads(body.decode("utf-8"))
    if not obj.get("ok"):
        raise RuntimeError(obj.get("error") or "dashboard rejected report")


def main() -> None:
    ap = argparse.ArgumentParser(description="Scruple fleet monitor agent")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--once", action="store_true", help="send one report and exit")
    ap.add_argument("--dashboard-url")
    ap.add_argument("--token")
    ap.add_argument("--hostname")
    args = ap.parse_args()

    cfg = load_json(Path(os.path.expanduser(args.config)), {})
    if args.dashboard_url:
        cfg["dashboard_url"] = args.dashboard_url
    if args.token:
        cfg["token"] = args.token
    if args.hostname:
        cfg["hostname"] = args.hostname
    if not cfg.get("dashboard_url") or not cfg.get("token"):
        raise SystemExit("agent config needs dashboard_url and token")

    state = load_json(STATE_PATH, {})
    interval = max(5, int(cfg.get("report_interval") or 10))
    log(f"starting; dashboard={cfg['dashboard_url']} hostname={cfg.get('hostname') or socket.gethostname()}")
    while True:
        try:
            report = build_report(cfg, state)
            save_json(STATE_PATH, state)
            post_report(cfg, report)
            tel = report.get("telemetry") or {}
            miner = report.get("miner") or {}
            log(
                f"reported {report['hostname']}: kind={miner.get('kind', 'none')} "
                f"hps={tel.get('hashrate_hps', 0)} best={tel.get('best_difficulty', 0)} "
                f"blocks={tel.get('lifetime_blocks', 0)} source={tel.get('source')}"
            )
        except Exception as exc:  # noqa: BLE001
            log(f"report failed: {exc}")
        if args.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
