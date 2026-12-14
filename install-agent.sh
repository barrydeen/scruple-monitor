#!/usr/bin/env bash
# Install the Scruple fleet agent as a user service on a miner PC.
#
# Usage:
#   ./install-agent.sh <dashboard-url> <agent-token> [hostname]
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "usage: $0 <dashboard-url> <agent-token> [hostname]" >&2
  exit 2
fi

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DASHBOARD_URL="$1"
TOKEN="$2"
HOSTNAME_ARG="${3:-$(hostname)}"
CONFIG_DIR="${HOME}/.config/scruple-monitor"
CONFIG="${CONFIG_DIR}/agent.json"
UNIT_DIR="${HOME}/.config/systemd/user"
BIN_DIR="${HOME}/.local/bin"

mkdir -p "${CONFIG_DIR}" "${UNIT_DIR}" "${BIN_DIR}"
install -m 0755 "${DIR}/agent.py" "${BIN_DIR}/scruple-monitor-agent"

python3 - "${CONFIG}" "${DASHBOARD_URL}" "${TOKEN}" "${HOSTNAME_ARG}" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
cfg = {
    "dashboard_url": sys.argv[2].rstrip("/"),
    "token": sys.argv[3],
    "hostname": sys.argv[4],
    "display_name": sys.argv[4],
    "report_interval": 10,
    "journal_units": [],
    "log_files": [],
    "stats_file": "",
}
p.write_text(json.dumps(cfg, indent=2))
PY
chmod 600 "${CONFIG}"

cp "${DIR}/systemd/scruple-monitor-agent.service" "${UNIT_DIR}/"
systemctl --user daemon-reload
systemctl --user enable --now scruple-monitor-agent.service

echo "Agent installed. One-shot test:"
"${BIN_DIR}/scruple-monitor-agent" --config "${CONFIG}" --once || true
echo
echo "Service status: systemctl --user status scruple-monitor-agent"
echo "Logs: journalctl --user -u scruple-monitor-agent -f"
echo "If the agent cannot read the miner journal, add this user to adm or systemd-journal."
