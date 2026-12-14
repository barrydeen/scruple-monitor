/* Scruple Fleet Monitor UI */
(() => {
  const $ = (id) => document.getElementById(id);
  const fmtInt = new Intl.NumberFormat("en-US");
  let history = { aggregate: [], hosts: {} };
  let state = null;
  let timer = null;
  let historyTimer = null;

  function apiUrl(path) {
    const token = new URLSearchParams(location.search).get("token");
    if (!token) return path;
    return path + (path.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(token);
  }

  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  function hps(v) {
    v = Number(v) || 0;
    if (v >= 1e9) return (v / 1e9).toFixed(2) + " GH/s";
    if (v >= 1e6) return (v / 1e6).toFixed(2) + " MH/s";
    if (v >= 1e3) return (v / 1e3).toFixed(2) + " kH/s";
    return v.toFixed(0) + " H/s";
  }

  function diff(v) {
    v = Number(v) || 0;
    if (v >= 1e12) return (v / 1e12).toFixed(2) + " T";
    if (v >= 1e9) return (v / 1e9).toFixed(2) + " B";
    if (v >= 1e6) return (v / 1e6).toFixed(2) + " M";
    if (v >= 1e3) return (v / 1e3).toFixed(1) + " k";
    return fmtInt.format(v);
  }

  function grains(v) {
    v = Number(v) || 0;
    return (v / 1e8).toFixed(4) + " ℈";
  }

  function xsl(v) {
    v = Number(v) || 0;
    if (!v) return "—";
    if (v < 0.01) return v.toFixed(4) + " XSL";
    return v.toFixed(2) + " XSL";
  }

  function ago(ts) {
    if (!ts) return "—";
    const s = Math.max(0, Math.floor(Date.now() / 1000 - Number(ts)));
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m ago";
    return Math.floor(s / 86400) + "d ago";
  }

  function dur(sec) {
    sec = Number(sec) || 0;
    if (!sec) return "—";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d) return d + "d " + h + "h";
    if (h) return h + "h " + m + "m";
    return m + "m";
  }

  function pill(status) {
    const s = ["healthy", "starting", "warning", "critical", "offline", "unknown"].includes(status) ? status : "unknown";
    return `<span class="pill ${s}">${esc(s)}</span>`;
  }

  function setConn(ok, text) {
    $("conn-dot").className = "dot" + (ok ? " ok" : "");
    $("conn-text").textContent = text;
  }

  function renderSummary(s) {
    $("s-hashrate").textContent = hps(s.fleet_hashrate_hps);
    $("s-hashrate-sub").textContent = s.active_miners + " active of " + s.hosts_total + " hosts";
    $("s-active").textContent = s.active_miners + " / " + s.hosts_total;
    $("s-active-sub").textContent = s.hosts_total ? "reporting hosts" : "no hosts yet";
    $("s-blocks").textContent = fmtInt.format(s.fleet_blocks);
    $("s-blocks-sub").textContent = s.fleet_blocks ? "reported by miner processes" : "no blocks yet";
    $("s-best").textContent = diff(s.best_difficulty);
    $("s-pool-blocks").textContent = fmtInt.format(s.pool_blocks);
    $("s-alerts").textContent = fmtInt.format(s.alerts);
    $("alerts-card").className = "card" + (s.alerts ? " warn" : "");
    $("version").textContent = "v" + (state?.version || "");
    $("last-update").textContent = "updated " + new Date().toLocaleTimeString();
    $("fleet-hint").textContent = s.hosts_total ? s.hosts_total + " host(s)" : "";
  }

  function renderAlerts(hosts) {
    const bad = hosts.filter((h) => ["warning", "critical", "offline"].includes(h.status));
    const banner = $("alert-banner");
    if (!bad.length) {
      banner.className = "alert-banner";
      banner.textContent = "";
      return;
    }
    banner.className = "alert-banner show";
    banner.innerHTML = bad.map((h) =>
      `<div><strong>${esc(h.display_name || h.hostname)}</strong>: ${esc(h.status)} — ${esc(h.status_reason)}</div>`
    ).join("");
  }

  function sparkline(canvas, points) {
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 90;
    const hgt = canvas.clientHeight || 24;
    canvas.width = w * dpr;
    canvas.height = hgt * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, hgt);
    if (!points || points.length < 2) return;
    const vals = points.map((p) => Number(p.hashrate) || 0);
    const max = Math.max(...vals, 1);
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = (i / (vals.length - 1)) * (w - 2) + 1;
      const y = hgt - 2 - (v / max) * (hgt - 4);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#8fd3a8";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.lineTo(w - 1, hgt - 1);
    ctx.lineTo(1, hgt - 1);
    ctx.closePath();
    ctx.fillStyle = "rgba(143, 211, 168, .08)";
    ctx.fill();
  }

  function renderFleet(hosts) {
    const body = $("fleet-body");
    const empty = $("fleet-empty");
    if (!hosts.length) {
      body.innerHTML = "";
      empty.style.display = "block";
      return;
    }
    empty.style.display = "none";
    body.innerHTML = hosts.map((host) => {
      const tel = host.telemetry || {};
      const miner = host.miner || {};
      const sys = host.system || {};
      const pool = host.pool || null;
      const best = Math.max(Number(tel.best_difficulty) || 0, Number(tel.pool_best_difficulty) || 0);
      const shares = tel.shares_ambiguous
        ? '<span class="dim">—</span>'
        : `${fmtInt.format(tel.accepted_shares_session || 0)} / ${fmtInt.format(tel.rejected_shares_session || 0)}`;
      const mode = miner.kind === "pool" ? `pool · ${esc(miner.worker || "default")}` :
        miner.kind === "solo" ? "solo" : (miner.kind || "—");
      const threads = miner.threads ? `${miner.threads}t` : "";
      const mem = miner.full_mem ? "full-mem" : "light";
      const last = tel.last_log_at || (pool?.worker?.connected_secs ? Date.now() / 1000 - pool.worker.connected_secs : 0);
      const worker = pool?.worker;
      const workerLine = worker ? `pool ${esc(worker.worker_id)}` : (miner.payout ? esc(miner.payout.slice(0, 18)) + "…" : "");
      return `<tr>
        <td>
          <div class="host-name">${esc(host.display_name || host.hostname)}</div>
          <div class="host-meta">${esc(host.ip || "")} ${workerLine ? " · " + workerLine : ""}</div>
        </td>
        <td>${pill(host.status)}<div class="host-meta">${esc(host.status_reason)}</div></td>
        <td class="right mono">${hps(tel.hashrate_hps)}${worker ? `<div class="host-meta">pool ${hps(worker.reported_hps)}</div>` : ""}</td>
        <td class="right mono" title="${fmtInt.format(best)}">${diff(best)}</td>
        <td class="right mono">${fmtInt.format(tel.lifetime_blocks || 0)}</td>
        <td class="right mono">${shares}</td>
        <td class="mono">${ago(last)}</td>
        <td>${mode}<div class="host-meta">${threads} ${mem}</div></td>
        <td class="mono">${dur(miner.uptime_secs)}</td>
        <td class="right mono hide-sm">${sys.load1 !== undefined ? (Number(sys.load1) || 0).toFixed(1) + ' load<div class="host-meta">' + (Number(miner.machine_cpu_pct) || 0).toFixed(0) + '%</div>' : '<span class="dim">—</span>'}</td>
        <td class="right mono hide-sm">${sys.cpu_temp_c ? Number(sys.cpu_temp_c).toFixed(0) + "°C" : '<span class="dim">—</span>'}</td>
        <td><canvas class="spark" data-host="${esc(host.hostname)}"></canvas></td>
      </tr>`;
    }).join("");
    document.querySelectorAll("canvas.spark").forEach((c) => {
      sparkline(c, (history.hosts || {})[c.dataset.host] || []);
    });
  }

  function renderPool(pools) {
    const body = $("pool-body");
    if (!pools.length) {
      body.innerHTML = '<div class="empty">No pool targets configured.</div>';
      return;
    }
    body.innerHTML = pools.map((p) => {
      const s = p.stats || {};
      const a = p.account || {};
      const workers = p.active_workers || [];
      const err = p.error ? `<span class="tag red">error</span>` : "";
      const workerRows = workers.map((w) => `<tr>
        <td class="mono">${esc(w.worker_id)}</td>
        <td>${esc(w.worker_name)}</td>
        <td class="right mono">${hps(w.reported_hps)}</td>
        <td class="right mono">${diff(w.best_difficulty)}</td>
        <td class="right mono">${dur(w.connected_secs)}</td>
      </tr>`).join("");
      const blocks = (p.blocks || []).slice(0, 6).map((b) => `<tr>
        <td class="mono">${esc(b.height)}</td>
        <td class="mono">${esc((b.hash_hex || "").slice(0, 12))}…</td>
        <td>${esc(b.status)}</td>
        <td class="right mono">${(Number(b.effort_pct) || 0).toFixed(1)}%</td>
        <td class="mono">${ago(b.timestamp)}</td>
      </tr>`).join("");
      return `<div class="pool-card">
        <h3>${esc(p.label)} ${err}<span class="tag blue">${esc(s.network || "")}</span></h3>
        <div class="kv">
          <span class="k">Pool hashrate</span><span class="v">${hps(s.pool_hashrate_hps)}</span>
          <span class="k">Network share</span><span class="v">${(Number(s.pool_network_share_pct) || 0).toFixed(2)}%</span>
          <span class="k">Active workers / miners</span><span class="v">${fmtInt.format(s.active_workers || 0)} / ${fmtInt.format(s.unique_miners_connected || 0)}</span>
          <span class="k">Chain height</span><span class="v">${fmtInt.format(s.height || 0)}</span>
          <span class="k">Effort / ETA</span><span class="v">${(Number(s.current_effort_pct) || 0).toFixed(1)}% · ${dur(s.expected_block_eta_secs)}</span>
          <span class="k">Pool blocks</span><span class="v">${fmtInt.format(s.blocks_found || 0)} found · ${fmtInt.format(s.blocks_confirmed || 0)} confirmed</span>
          <span class="k">Account best difficulty</span><span class="v">${diff(a.best_difficulty)}</span>
          <span class="k">Account blocks</span><span class="v">${fmtInt.format(a.blocks_found || 0)}</span>
          <span class="k">Account shares</span><span class="v">${fmtInt.format(a.accepted_shares || 0)} accepted · ${fmtInt.format(a.rejected_shares || 0)} rejected</span>
          <span class="k">Pending / paid</span><span class="v">${grains(a.pending_grains)} / ${grains(a.paid_grains)}</span>
          <span class="k">Last seen</span><span class="v">${ago(a.last_seen)}</span>
        </div>
        ${workerRows ? `<table style="margin-top:10px"><thead><tr><th>Worker</th><th>Name</th><th class="right">H/s</th><th class="right">Best diff</th><th class="right">Connected</th></tr></thead><tbody>${workerRows}</tbody></table>` : ""}
        ${blocks ? `<table style="margin-top:10px"><thead><tr><th>Block</th><th>Hash</th><th>Status</th><th class="right">Effort</th><th>Time</th></tr></thead><tbody>${blocks}</tbody></table>` : ""}
      </div>`;
    }).join("");
  }

  function renderNodes(nodes) {
    const body = $("node-body");
    if (!nodes.length) {
      body.innerHTML = '<div class="empty">No nodes configured.</div>';
      return;
    }
    body.innerHTML = nodes.map((n) => {
      const info = n.info || {};
      const err = n.error ? `<span class="tag red">${esc(n.error)}</span>` : "";
      return `<div class="node-card">
        <h3>${esc(n.name)} ${err}</h3>
        <div class="kv">
          <span class="k">Height / headers</span><span class="v">${fmtInt.format(info.height || 0)} / ${fmtInt.format(info.header_height || 0)}</span>
          <span class="k">Peers</span><span class="v">${fmtInt.format(info.connected_peers || 0)} / ${fmtInt.format((info.peers || []).length)}</span>
          <span class="k">Mempool</span><span class="v">${fmtInt.format(info.mempool_len || 0)} tx · ${fmtInt.format(info.mempool_bytes || 0)} B</span>
          <span class="k">UTXOs</span><span class="v">${fmtInt.format(info.utxo_count || 0)}</span>
          <span class="k">Network</span><span class="v">${esc(info.network || "")}</span>
          <span class="k">Next target bits</span><span class="v">${esc(info.next_target_bits || "")}</span>
          <span class="k">Tip</span><span class="v mono">${esc((info.tip_hash || "").slice(0, 16))}…</span>
        </div>
      </div>`;
    }).join("");
  }

  function pct(v) {
    v = Number(v) || 0;
    if (v >= 0.99995) return ">99.99%";
    if (v < 0.00005) return "<0.01%";
    const p = v * 100;
    if (p >= 10) return p.toFixed(1) + "%";
    if (p >= 1) return p.toFixed(2) + "%";
    return p.toFixed(3) + "%";
  }

  function windowLabel(hours) {
    const h = Number(hours) || 0;
    if (h < 24) return h === 1 ? "1 hour" : h + " hours";
    const d = h / 24;
    return (Number.isInteger(d) ? d : d.toFixed(1)) + (d === 1 ? " day" : " days");
  }

  function sharePct(v) {
    v = Number(v) || 0;
    if (v < 0.01) return v.toFixed(4) + "%";
    if (v < 1) return v.toFixed(3) + "%";
    return v.toFixed(2) + "%";
  }

  function renderNetwork(net, best) {
    const body = $("network-body");
    $("net-source").textContent = net?.source_node ? "node " + net.source_node : "";
    if (!net) {
      body.innerHTML = '<div class="empty">Waiting for node data — network hashrate and odds need a reachable scruple node.</div>';
      return;
    }
    const rows = (net.odds || []).map((o) => {
      const expected = (Number(net.fleet_hashrate_hps) || 0) * (Number(o.hours) || 0) * 3600 / (Number(net.avg_work_per_block) || 1);
      return `<tr>
        <td>${esc(windowLabel(o.hours))}</td>
        <td class="right mono">${pct(o.probability)}</td>
        <td class="right mono">${expected.toFixed(2)}</td>
      </tr>`;
    }).join("");
    const eta = net.expected_block_secs ? dur(net.expected_block_secs) : "—";
    const reward = net.expected_reward_grains_per_day ? xsl(net.expected_reward_grains_per_day / 1e8) : "—";
    const idle = (Number(net.fleet_hashrate_hps) || 0) <= 0;
    body.innerHTML = `<div class="odds-grid">
      <div class="node-card">
        <h3>Network <span class="tag blue">${esc(net.block_time_secs ? "target " + dur(net.block_time_secs) + "/block" : "")}</span></h3>
        <div class="kv">
          <span class="k">Network hashrate</span><span class="v">${hps(net.network_hashrate_hps)}</span>
          <span class="k">Network difficulty</span><span class="v" title="${fmtInt.format(Math.round(net.avg_work_per_block || 0))} hashes/block">${diff(net.avg_work_per_block)}</span>
          <span class="k">Next block difficulty</span><span class="v" title="${fmtInt.format(Math.round(net.next_difficulty_work || 0))} hashes/block">${diff(net.next_difficulty_work)}</span>
          <span class="k">Your fleet hashrate</span><span class="v">${hps(net.fleet_hashrate_hps)}</span>
          <span class="k">Your share of network</span><span class="v">${sharePct(net.share_pct)}</span>
          <span class="k">Expected time to a block</span><span class="v">${idle ? '<span class="dim">fleet idle</span>' : eta}</span>
          <span class="k">Expected blocks / day</span><span class="v">${(Number(net.expected_blocks_per_day) || 0).toFixed(2)}</span>
          <span class="k">Expected reward / day</span><span class="v">${idle ? '<span class="dim">—</span>' : reward}</span>
          <span class="k">Observed block time</span><span class="v">${dur(net.observed_block_secs)}</span>
          <span class="k">Estimate window</span><span class="v">${fmtInt.format(net.window_blocks || 0)} blocks · ${ago(net.sampled_at)}</span>
          <span class="k">Best hash seen</span><span class="v" title="${fmtInt.format(Math.round(best || 0))}">${diff(best)}</span>
          <span class="k">Closest hit vs target</span><span class="v">${net.avg_work_per_block ? ((Number(best) || 0) / Number(net.avg_work_per_block) * 100).toFixed(2) + "%" : '<span class="dim">—</span>'}</span>
        </div>
      </div>
      <div class="node-card">
        <h3>Chance of finding a block</h3>
        <table>
          <thead><tr><th>Time frame</th><th class="right">Chance</th><th class="right">Expected blocks</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="3" class="dim">no odds available</td></tr>'}</tbody>
        </table>
        <div class="hint" style="margin-top:10px">Odds assume a steady fleet hashrate and today's difficulty. Solo mining is lumpy — a block can arrive in minutes or take several times longer than the estimate.</div>
      </div>
    </div>`;
  }

  function renderEvents(events) {
    const body = $("event-body");
    if (!events.length) {
      body.innerHTML = '<div class="empty">No events yet.</div>';
      return;
    }
    body.innerHTML = events.map((e) => `<div class="event ${esc(e.severity)}">
      <span class="time">${new Date(e.ts * 1000).toLocaleString()}</span>
      <span class="msg">${esc(e.message)}</span>
    </div>`).join("");
  }

  function drawChart() {
    const canvas = $("hashrate-chart");
    const points = history.aggregate || [];
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 800;
    const hgt = canvas.clientHeight || 280;
    canvas.width = w * dpr;
    canvas.height = hgt * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, hgt);
    const pad = { l: 76, r: 14, t: 16, b: 28 };
    const cw = w - pad.l - pad.r;
    const ch = hgt - pad.t - pad.b;
    ctx.strokeStyle = "rgba(30,44,63,.9)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = pad.t + (ch / 4) * i;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
    }
    if (points.length < 2) {
      ctx.fillStyle = "#4d5d73";
      ctx.font = "12px system-ui";
      ctx.textAlign = "center";
      ctx.fillText("collecting history… first samples are stored every 5 minutes", w / 2, hgt / 2);
      if (points.length === 1) {
        const v = Number(points[0].hashrate) || 0;
        ctx.fillStyle = "#8fd3a8";
        ctx.beginPath();
        ctx.arc(w / 2, hgt / 2 + 18, 3, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#7c8ca3";
        ctx.font = "10px ui-monospace, monospace";
        ctx.fillText(hps(v), w / 2, hgt / 2 + 34);
      }
      $("chart-peak").textContent = "";
      return;
    }
    const max = Math.max(...points.map((p) => Number(p.hashrate) || 0), 1);
    const xFor = (i) => pad.l + (i / (points.length - 1)) * cw;
    const yFor = (v) => pad.t + ch - (v / max) * ch;
    // Area
    const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + ch);
    grad.addColorStop(0, "rgba(143,211,168,.25)");
    grad.addColorStop(1, "rgba(143,211,168,0)");
    ctx.beginPath();
    points.forEach((p, i) => {
      const x = xFor(i), y = yFor(Number(p.hashrate) || 0);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.lineTo(xFor(points.length - 1), pad.t + ch);
    ctx.lineTo(xFor(0), pad.t + ch);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();
    // Line
    ctx.beginPath();
    points.forEach((p, i) => {
      const x = xFor(i), y = yFor(Number(p.hashrate) || 0);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#8fd3a8";
    ctx.lineWidth = 2;
    ctx.stroke();
    // Y labels
    ctx.fillStyle = "#7c8ca3";
    ctx.font = "10px ui-monospace, monospace";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const v = max - (max / 4) * i;
      ctx.fillText(hps(v), pad.l - 8, pad.t + (ch / 4) * i + 3);
    }
    // X labels
    ctx.textAlign = "center";
    const steps = Math.min(6, points.length);
    for (let i = 0; i < steps; i++) {
      const idx = Math.floor((points.length - 1) * (i / (steps - 1 || 1)));
      const d = new Date(points[idx].ts * 1000);
      ctx.fillText(d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }), xFor(idx), hgt - 8);
    }
    $("chart-peak").textContent = "peak " + hps(max);
    $("chart-range").textContent = points.length + " buckets";
  }

  function render() {
    if (!state) return;
    renderSummary(state.summary);
    renderAlerts(state.hosts);
    renderFleet(state.hosts);
    renderNetwork(state.network, state.summary.best_difficulty);
    renderPool(state.pools);
    renderNodes(state.nodes);
    renderEvents(state.events);
    drawChart();
  }

  async function fetchState() {
    try {
      const res = await fetch(apiUrl("/api/state"), { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      state = await res.json();
      setConn(true, "live · " + new Date().toLocaleTimeString());
      render();
    } catch (err) {
      setConn(false, "disconnected");
      console.error(err);
    }
  }

  async function fetchHistory() {
    try {
      const res = await fetch(apiUrl("/api/history?hours=24"), { cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      history = await res.json();
      drawChart();
      renderFleet(state?.hosts || []);
    } catch (err) {
      console.error(err);
    }
  }

  $("refresh-btn").addEventListener("click", () => {
    fetchState();
    fetchHistory();
  });

  fetchState();
  fetchHistory();
  timer = setInterval(fetchState, 5000);
  historyTimer = setInterval(fetchHistory, 60000);
})();
