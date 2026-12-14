#!/usr/bin/env bash
# Install the Scruple fleet dashboard as a user service on this host.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${HOME}/.config/scruple-monitor"
CONFIG="${CONFIG_DIR}/config.json"
UNIT_DIR="${HOME}/.config/systemd/user"

mkdir -p "${CONFIG_DIR}" "${UNIT_DIR}" "${HOME}/.local/share/scruple-monitor"

if [[ ! -f "${CONFIG}" ]]; then
  cp "${DIR}/config.example.json" "${CONFIG}"
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  python3 - "${CONFIG}" "${TOKEN}" <<'PY'
import json, sys, pathlib
p = pathlib.Path(sys.argv[1])
cfg = json.loads(p.read_text())
cfg["agent_token"] = sys.argv[2]
p.write_text(json.dumps(cfg, indent=2))
PY
  chmod 600 "${CONFIG}"
  echo "Created ${CONFIG} with a new agent token."
else
  echo "Using existing ${CONFIG}."
fi

cat > "${UNIT_DIR}/scruple-monitor-dashboard.service" <<EOF
[Unit]
Description=Scruple Fleet Monitor dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${DIR}
ExecStart=/usr/bin/python3 ${DIR}/dashboard.py --config ${CONFIG}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now scruple-monitor-dashboard.service

PORT="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['port'])" "${CONFIG}")"
TOKEN="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['agent_token'])" "${CONFIG}")"
IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
if [[ -z "${IP}" ]]; then
  IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") print $(i + 1)}' || true)"
fi
echo
echo "Dashboard: http://${IP:-127.0.0.1}:${PORT}/"
echo "Agent token: ${TOKEN}"
echo
echo "Next: edit ${CONFIG} to add pool_targets/nodes, then install the agent"
echo "on each miner PC with install-agent.sh (same token)."
