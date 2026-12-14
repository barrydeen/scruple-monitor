# Scruple Fleet Monitor

A self-hosted LAN dashboard and reporting agent for [Scruple](https://scruple.money)
miners. It gives one view of hashrate, best difficulty, shares, blocks found,
pool status, node health, CPU temperature and per-host liveness across all your
mining PCs.

![Scruple Fleet Monitor dashboard](docs/screenshot.png)

It supports **pool mining** and **solo mining**:

- **Pool miners** are identified through the pool's `scruple-pool-v1` REST API.
  The dashboard polls the pool account and worker list, and the agent on each PC
  reports its local process, journal telemetry and worker ID.
- **Solo miners** are read from the local `scruple mine` journal. The agent
  parses hashrate, total hashes, blocks found and best difficulty, and reports
  node/process health. Point the dashboard at your node's JSON-RPC to show chain
  height, peers and mempool health too.
- **Pool-only workers** are still shown from the pool API before the agent is
  installed on that PC. Install the agent to add host health, CPU, temperature
  and per-host history.

Everything runs on your LAN with the Python standard library. There is no cloud
service and no external Python dependency.

---

## Features

- Fleet summary: aggregate hashrate, active miners, blocks found, best
  difficulty, pool account blocks and alerts.
- Per-host table: status and reason, hashrate, best difficulty, blocks, accepted
  and rejected shares, last log/share time, pool/solo mode, worker name, thread
  count, memory mode, process uptime, CPU load and temperature, and a sparkline.
- 24-hour fleet hashrate chart from stored samples.
- Pool panel: pool hashrate, network share, active workers, effort, ETA, blocks,
  account best difficulty/blocks/shares, pending and paid grains, recent pool
  blocks, and the live worker table.
- Nodes panel: height, headers, peers, mempool, UTXO count and tip for each
  configured node.
- Network and solo odds panel: estimated network hashrate and difficulty from
  recent chain headers, your fleet's share of the network, expected time to a
  block, expected blocks and reward per day, and the chance of finding a block
  over 1 hour, 6 hours, 1 day, 3 days, 7 days and 30 days.
- Event log: host online/offline transitions, status changes, new best
  difficulties and blocks found.
- Health rules: missing heartbeat, missing miner process, stale journal, pool
  disconnect, zero hashrate, high rejected-share rate and high CPU temperature.
- Read-only browser UI. Agents authenticate with a shared token. An optional UI
  token adds a password gate.

---

## Requirements

- A Linux host for the dashboard with Python 3.10 or newer.
- Linux miner PCs running `scruple mine` under systemd (journald) or writing a
  log file the agent can read.
- Network access from miner PCs to the dashboard host on the configured port.
- The agent does not need root if its user can read the miner's journal
  (typically membership in `adm` or `systemd-journal`).

---

## Quick start: dashboard host

```bash
git clone https://github.com/barrydeen/scruple-monitor.git
cd scruple-monitor

# Creates ~/.config/scruple-monitor/config.json with a random agent token
# and starts the dashboard as a systemd user service.
./install-dashboard.sh

# Edit pool_targets / nodes for your setup.
$EDITOR ~/.config/scruple-monitor/config.json

systemctl --user restart scruple-monitor-dashboard.service
```

Open `http://<dashboard-host>:4096/`.

To print the agent token:

```bash
python3 dashboard.py --print-token
```

> **Firewall:** allow TCP 4096 on the dashboard host, for example
> `sudo ufw allow 4096/tcp`. If that port is unavailable, change `port` in the
> config and restart the service.

The dashboard is installed as a user service. `loginctl enable-linger "$USER"`
keeps it running while you are logged out.

---

## Install the agent on a miner PC

Copy the repo to the miner PC (or just `agent.py` and the systemd unit), then:

```bash
./install-agent.sh http://192.168.1.10:4096 "<AGENT_TOKEN>" "miner-pc-1"
```

The script installs the agent to `~/.local/bin/scruple-monitor-agent`, writes
`~/.config/scruple-monitor/agent.json`, and enables a user service. It prints a
one-shot test report.

Manual equivalent:

```bash
install -m 0755 agent.py ~/.local/bin/scruple-monitor-agent
mkdir -p ~/.config/scruple-monitor ~/.config/systemd/user
cp agent.example.json ~/.config/scruple-monitor/agent.json
$EDITOR ~/.config/scruple-monitor/agent.json   # set dashboard_url, token, hostname
cp systemd/scruple-monitor-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now scruple-monitor-agent.service
journalctl --user -u scruple-monitor-agent -f
```

Repeat for each miner PC with a unique hostname/display name. For pool mining,
also set a stable worker name on the miner itself:

```bash
scruple mine --pool wss://pool.example.com/ws --worker miner-pc-1 \
  --to xsl1...your-payout-address... --threads 8 --full-mem
```

Unique worker names make the fleet much easier to read.

---

## Optional: dedicated Proxmox LXC

For a monitor that stays up independently of a desktop, run it in a dedicated
unprivileged LXC on a Proxmox host. A small Ubuntu 24.04 container with 2 vCPU,
2 GB RAM and 6 GB disk is enough. Give it a static LAN address and allow TCP
4096.

On the Proxmox host:

```bash
pct create 311 local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst \
  --hostname scruple-monitor \
  --cores 2 --memory 2048 --swap 512 \
  --rootfs local-lvm:6 \
  --net0 name=eth0,bridge=vmbr0,ip=192.168.1.20/24,gw=192.168.1.1,type=veth \
  --nameserver 1.1.1.1 --unprivileged 1 --features nesting=1 --start 1

pct exec 311 -- bash -lc 'apt-get update && apt-get install -y python3 git curl ca-certificates'
pct exec 311 -- git clone https://github.com/barrydeen/scruple-monitor.git /opt/scruple-monitor
```

Create `/etc/scruple-monitor/config.json` (mode 0600) and a system service:

```ini
[Unit]
Description=Scruple Fleet Monitor dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/scruple-monitor
ExecStart=/usr/bin/python3 /opt/scruple-monitor/dashboard.py --config /etc/scruple-monitor/config.json
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now scruple-monitor-dashboard.service
```

The dashboard is then at `http://192.168.1.20:4096/`.

### Shared solo-mining node

You can run one Scruple full node in the same container and point every miner
at it. Start the node with a persistent RPC token so the token survives
restarts:

```bash
scruple node --network mainnet --data-dir /opt/scruple/data \
  --rpc 0.0.0.0:18332 --rpc-token /etc/scruple/rpc-token \
  --p2p 0.0.0.0:18333
```

Copy `/etc/scruple/rpc-token` to each miner (mode 0600) and run the solo miners
with:

```bash
scruple mine --continuous --rpc http://192.168.1.20:18332 \
  --cookie /etc/scruple/rpc-token \
  --to xsl1...your-payout-address... --threads 8 --full-mem
```

All miners can share one node; it only supplies block templates and accepts
submitted blocks. Give every agent a distinct `display_name` so the fleet is
easy to read.

---

## Solo mining

The agent reads the same journal lines that `scruple mine --continuous` prints:

```
[miner] height=... hashrate=... H/s total_hashes=... blocks_found=... best_diff=...
```

Run a solo miner against a node RPC:

```bash
scruple mine --continuous --rpc http://192.168.1.20:18332 \
  --cookie /etc/scruple/rpc-token \
  --to xsl1...your-payout-address... --threads 8 --full-mem
```

Stock Scruple binaries report hashrate, total hashes and blocks but not
`best_diff`. This repository includes a small patch that adds best-difficulty
tracking to solo mining:

```bash
cd /path/to/scruple
git apply /path/to/scruple-monitor/patches/scruple-best-diff.patch
cargo build --release --bin scruple
# install the resulting binary on each solo miner and restart the service
```

Without the patch the dashboard still shows solo hashrate and blocks; best
difficulty shows as 0.

For a solo node, add it to `nodes` in the dashboard config so the Nodes panel can
show chain and peer health:

```json
{
  "name": "solo-node",
  "rpc_url": "http://192.168.1.20:18332",
  "cookie": "~/.local/share/scruple/.cookie"
}
```

The RPC cookie rotates on node restart. Point `cookie` at the `.cookie` file so
the dashboard re-reads it each poll, or use a persistent `--rpc-token` file.

---

## Configuration

Dashboard (`~/.config/scruple-monitor/config.json`):

| Key | Meaning |
| --- | --- |
| `bind`, `port` | HTTP listen address. Use `0.0.0.0` for LAN access. |
| `agent_token` | Shared secret required by `/api/agent/report`. |
| `ui_token` | Optional browser password/token. Empty means open read-only. |
| `pool_targets` | Pool base URL plus payout address to poll. |
| `nodes` | Scruple node RPC URL and cookie/token file. |
| `offline_after_secs` | Heartbeat age before a host is marked offline. |
| `stale_log_after_secs` | Journal age before a miner is marked stale. |
| `high_temp_c` | CPU temperature warning threshold. |
| `rejected_warn_pct` | Rejected-share percentage warning threshold. |
| `retention_days` | History retention. |
| `verify_tls` | Verify HTTPS certificates for pool/RPC polling. |
| `block_time_secs` | Expected network block time, used for display only (default 300). |
| `network_window_blocks` | Recent headers used to estimate network hashrate (default 144). |
| `odds_windows_hours` | Time frames shown in the solo-odds table (default 1, 6, 24, 72, 168, 720). |

Agent (`~/.config/scruple-monitor/agent.json`):

| Key | Meaning |
| --- | --- |
| `dashboard_url` | Dashboard base URL. |
| `token` | Same value as the dashboard `agent_token`. |
| `hostname`, `display_name` | Identity shown in the dashboard. |
| `report_interval` | Seconds between reports (minimum 5). |
| `journal_units` | Optional explicit systemd units to read. Empty means auto-detect. |
| `journal_user` | Read the units from the agent user's journal (`journalctl --user`) instead of the system journal. Use this when the miner runs as a user service. |
| `log_files` | Optional miner log files when not using journald. |
| `stats_file` | Optional JSON stats file to prefer over journal parsing. |

Example files are provided as `config.example.json` and `agent.example.json`.

---

## How it works

The agent parses the miner's command line and journal for:

- pool URL, payout address, worker name, thread count and memory mode
- worker ID from the pool welcome message
- live hashrate, accepted/rejected shares, pending grains and blocks
- solo height, total hashes, blocks found and best difficulty
- process uptime, CPU, RSS, system load, memory and temperature

The dashboard polls the pool's `/api/v1/stats` and `/api/v1/miner/<address>`
endpoints and joins the live worker list to hosts by worker ID (or by a unique
worker name). It stores a short SQLite history and evaluates health rules.

For network and solo-odds figures it reads recent chain headers from a
configured node (`get_headers`) and estimates network hashrate as the summed
per-block work divided by the header timestamp span. The chance of finding at
least one block in a window `t` is `1 - exp(-fleet_hps * t / work_per_block)`,
which assumes a steady fleet hashrate and the current difficulty. Solo mining
is lumpy: the estimate is an average, not a schedule.

---

## API

- `GET /api/state` — current fleet, pool, node and event state, plus the
  `network` block (network hashrate, difficulty, fleet share, expected time to a
  block and solo odds) when a node is reachable.
- `GET /api/history?hours=24` — aggregated and per-host hashrate history.
- `GET /api/health` — liveness check.
- `POST /api/agent/report` — agent ingest, requires `X-Monitor-Token`.

---

## Security

- Keep the dashboard on your LAN. If you expose it, set `ui_token` and put it
  behind a reverse proxy with TLS.
- The agent token is a bearer secret. Use a long random value and keep the
  config files mode `0600`.
- The dashboard reads the node `.cookie` or token file itself; agents never need
  node RPC credentials unless you put them in the dashboard config.
- The agent only reads `/proc`, journald and the miner log. It does not touch the
  wallet.

---

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Host shows `no miner telemetry source` | The agent cannot read the journal. Add the user to `adm`/`systemd-journal`, or set `log_files`. |
| Host shows `scruple miner process not found` | The process name/cmdline is different, or the miner is stopped. |
| Best difficulty stays 0 for solo | Apply `patches/scruple-best-diff.patch`, rebuild and install `scruple`. |
| Pool worker not matched | Set a unique `--worker` name, or ensure the agent can read the `worker_id=` welcome line. |
| Node panel error | Check `rpc_url`, the cookie file path and that RPC is bound to the LAN interface. |
| Dashboard unreachable from miners | Bind `0.0.0.0`, open TCP 4096 on the dashboard host firewall, and verify the agent `dashboard_url`. |

---

## License

MIT. See [LICENSE](LICENSE).
