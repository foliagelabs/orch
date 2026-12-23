"""Local, read-only Agents & Swarms web board grouped by Operator -> Host."""

from __future__ import annotations

from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from typing import Any
from urllib.parse import urlparse

from . import __version__, hosts
from .config import ConfigError, board_title
from .store import Store

_TITLE_TOKEN = "__ORCH_BOARD_TITLE__"
_VERSION_TOKEN = "__ORCH_VERSION__"

BOARD_HTML = """<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__ORCH_BOARD_TITLE__</title>
<style>
  :root {
    --bg: #0d0f12; --surface: #13161b; --card: #171a20; --line: #262a33;
    --ink: #e6e8ec; --ink-2: #b3b9c4; --muted: #868f9e;
    --accent: #9ab8ff; --accent-bg: rgba(154,184,255,.12);
    --green: #4ade80; --green-bg: rgba(74,222,128,.12);
    --amber: #f5b13d; --amber-bg: rgba(245,177,61,.13);
    --red: #f87171; --red-bg: rgba(248,113,113,.13);
    --blue: #60a5fa; --blue-bg: rgba(96,165,250,.13);
    --purple: #c084fc; --purple-bg: rgba(192,132,252,.13);
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  [data-theme="light"] {
    --bg: #f6f7f9; --surface: #ffffff; --card: #ffffff; --line: #dde1e7;
    --ink: #15181d; --ink-2: #3b4350; --muted: #667085;
    --accent: #2f5bd3; --accent-bg: #e7eeff;
    --green: #15803d; --green-bg: #dcfce7;
    --amber: #b45309; --amber-bg: #fef3c7;
    --red: #b91c1c; --red-bg: #fee2e2;
    --blue: #1d4ed8; --blue-bg: #dbeafe;
    --purple: #7e22ce; --purple-bg: #f3e8ff;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--ink); font: 14.5px/1.48 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { position: sticky; top: 0; z-index: 10; background: var(--surface); border-bottom: 1px solid var(--line); }
  .wrap { max-width: 1260px; margin: 0 auto; padding: 0 20px; }
  .bar { display: flex; align-items: center; justify-content: space-between; gap: 16px; min-height: 60px; flex-wrap: wrap; }
  .brand { display: flex; align-items: baseline; gap: 10px; }
  .brand strong { font-size: 16px; letter-spacing: -.01em; }
  .brand span { font-family: var(--mono); font-size: 12px; color: var(--muted); }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  button.chip { border: 1px solid var(--line); background: transparent; color: var(--ink-2); border-radius: 999px; padding: 5px 12px; font-size: 13px; cursor: pointer; }
  button.chip.active { background: var(--accent-bg); border-color: var(--accent); color: var(--accent); font-weight: 600; }
  main { padding: 24px 0 48px; }
  .summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 24px; }
  .stat { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 14px 16px; }
  .stat b { display: block; font-size: 26px; font-variant-numeric: tabular-nums; line-height: 1.15; }
  .stat small { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .05em; }
  .group { margin-bottom: 28px; }
  .group-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 2px 12px; border-bottom: 1px solid var(--line); margin-bottom: 14px; }
  .who { display: flex; align-items: center; gap: 10px; font-size: 16px; font-weight: 600; }
  .who .host { font-family: var(--mono); font-size: 13px; font-weight: 500; color: var(--muted); padding: 2px 8px; border-radius: 6px; border: 1px solid var(--line); }
  .who .you { font-size: 11px; font-family: var(--mono); color: var(--accent); background: var(--accent-bg); padding: 2px 7px; border-radius: 999px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(370px, 1fr)); gap: 16px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
  .card.running, .card.starting { border-color: rgba(74,222,128,.45); }
  .card.failed, .card.stale, .card.deadline { border-color: rgba(248,113,113,.45); }
  .card-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
  .title { font-weight: 600; font-size: 15.5px; line-height: 1.3; }
  .badges { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  .pill { font-family: var(--mono); font-size: 11.5px; padding: 2px 8px; border-radius: 999px; white-space: nowrap; }
  .pill.running, .pill.starting { color: var(--green); background: var(--green-bg); }
  .pill.done { color: var(--blue); background: var(--blue-bg); }
  .pill.failed, .pill.deadline, .pill.stale { color: var(--red); background: var(--red-bg); }
  .pill.cancelled { color: var(--muted); background: rgba(134,143,158,.15); }
  .pill.swarm { color: var(--purple); background: var(--purple-bg); }
  .pill.solo { color: var(--ink-2); background: rgba(134,143,158,.14); }
  .pill.provider { color: var(--amber); background: var(--amber-bg); }
  .meta { font-family: var(--mono); font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 10px; }
  .step { font-size: 13.5px; color: var(--ink-2); background: rgba(127,127,127,.07); border-radius: 8px; padding: 8px 10px; overflow-wrap: anywhere; }
  .subagents { border-top: 1px solid var(--line); padding-top: 8px; display: flex; flex-direction: column; gap: 6px; }
  .sub-title { font-size: 11.5px; font-family: var(--mono); color: var(--muted); text-transform: uppercase; letter-spacing: .05em; }
  .sub { display: grid; grid-template-columns: auto auto 1fr; gap: 8px; align-items: baseline; font-size: 13px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; background: var(--muted); }
  .dot.running { background: var(--green); }
  .dot.done { background: var(--blue); }
  .dot.failed, .dot.cancelled { background: var(--red); }
  .sub .sname { font-weight: 600; color: var(--ink); }
  .sub .sstep { color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .foot { margin-top: auto; border-top: 1px solid var(--line); padding-top: 10px; display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }
  .drill { display: inline-flex; align-items: center; gap: 6px; font-family: var(--mono); font-size: 11.5px; color: var(--ink-2); background: rgba(127,127,127,.1); border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; cursor: pointer; text-decoration: none; }
  .drill:hover { border-color: var(--accent); color: var(--accent); }
  .empty { text-align: center; padding: 56px 20px; border: 1px dashed var(--line); border-radius: 12px; color: var(--muted); }
  .toast { position: fixed; bottom: 18px; right: 18px; background: var(--surface); border: 1px solid var(--accent); color: var(--ink); padding: 8px 14px; border-radius: 8px; font-size: 13px; display: none; }
</style>
</head>
<body>
<header>
  <div class="wrap bar">
    <div class="brand">
      <strong>__ORCH_BOARD_TITLE__</strong>
      <span>local board · v__ORCH_VERSION__</span>
    </div>
    <div class="controls">
      <button class="chip active" data-filter="all">All</button>
      <button class="chip" data-filter="active">Active</button>
      <button class="chip" data-filter="swarm">Swarms</button>
      <button class="chip" data-filter="failed">Needs attention</button>
      <button class="chip" id="themeBtn">Theme</button>
    </div>
  </div>
</header>
<main class="wrap">
  <section class="summary" id="summary"></section>
  <div id="groups"></div>
</main>
<div class="toast" id="toast"></div>
<script>
let filter = 'all';
let latest = null;
const toastEl = document.getElementById('toast');
function showToast(msg) {
  toastEl.textContent = msg;
  toastEl.style.display = 'block';
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { toastEl.style.display = 'none'; }, 1800);
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtSec(sec) {
  sec = Math.round(Number(sec || 0));
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? `${m}m ${s}s` : `${s}s`;
}
function matches(r) {
  if (filter === 'active') return r.status === 'running' || r.status === 'starting';
  if (filter === 'swarm') return r.mode === 'swarm';
  if (filter === 'failed') return r.status === 'failed' || r.status === 'stale' || r.status === 'deadline' || (r.gate && r.gate.status === 'fail');
  return true;
}
function render() {
  if (!latest) return;
  const t = latest.totals || {runs:0, active:0, swarms:0, hosts:0};
  document.getElementById('summary').innerHTML = `
    <div class="stat"><b>${t.active}</b><small>Active now</small></div>
    <div class="stat"><b>${t.swarms}</b><small>Swarms</small></div>
    <div class="stat"><b>${t.runs}</b><small>Total runs</small></div>
    <div class="stat"><b>${t.hosts}</b><small>Operators · Hosts</small></div>
  `;
  const container = document.getElementById('groups');
  const groups = (latest.groups || []).map(g => ({...g, runs: g.runs.filter(matches)})).filter(g => g.runs.length);
  if (!groups.length) {
    container.innerHTML = `<div class="empty">No matching agent or swarm runs yet. Dispatch one with <code>orch dispatch</code> or the <code>orch_dispatch</code> MCP tool.</div>`;
    return;
  }
  container.innerHTML = groups.map(g => {
    const isLocal = g.operator === latest.localOperator && g.host === latest.localHost;
    return `
      <section class="group">
        <div class="group-head">
          <div class="who">
            <span>@${esc(g.operator)}</span>
            <span class="host">${esc(g.host)}</span>
            ${isLocal ? '<span class="you">this machine</span>' : ''}
            ${machineNote(g.machine)}
          </div>
          <div class="meta">${g.activeCount} active · ${g.runs.length} shown</div>
        </div>
        <div class="cards">${g.runs.map(r => renderCard(r, isLocal)).join('')}</div>
      </section>
    `;
  }).join('');
  container.querySelectorAll('[data-copy]').forEach(btn => {
    btn.addEventListener('click', () => {
      const cmd = btn.getAttribute('data-copy');
      if (navigator.clipboard) navigator.clipboard.writeText(cmd).catch(() => {});
      showToast(`Copied: ${cmd}`);
    });
  });
}
function ago(iso) {
  if (!iso) return 'never';
  const s = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000));
  return s >= 86400 ? `${Math.floor(s / 86400)}d ago` : s >= 3600 ? `${Math.floor(s / 3600)}h ago` : s >= 60 ? `${Math.floor(s / 60)}m ago` : `${s}s ago`;
}
function machineNote(m) {
  if (!m) return '';
  return m.reachable === false
    ? `<span class="pill failed" title="${esc(m.error)}">unreachable · last contact ${ago(m.lastContact)}</span>`
    : `<span class="pill solo">last contact ${ago(m.lastContact)}</span>`;
}
function machinePill(r) {
  const m = r.machine;
  if (!m) return '';
  const active = r.status === 'running' || r.status === 'starting';
  const text = active ? (m.reachable === false ? 'last known state' : m.confirmed ? '' : 'not confirmed yet') : (m.pulled ? 'pulled' : 'not pulled yet');
  return `<span class="pill solo" title="${esc(m.pullError || m.error || '')}">on ${esc(m.name)}${text ? ` · ${text}` : ''}</span>`;
}
function renderSubagents(subs) {
  if (!subs.length) return '';
  return `
    <div class="subagents">
      <div class="sub-title">Subagents</div>
      ${subs.map(s => `
        <div class="sub">
          <span class="dot ${esc(s.state)}"></span>
          <span class="sname">${esc(s.name || 'worker')}</span>
          <span class="sstep">${esc(s.step || s.state || '')}</span>
        </div>`).join('')}
    </div>`;
}
function renderCard(r, isLocal) {
  const subs = Array.isArray(r.subagents) ? r.subagents : [];
  const m = r.metrics || {};
  const gate = r.gate && r.gate.status ? `<span class="pill ${r.gate.status === 'pass' ? 'done' : r.gate.status === 'fail' ? 'failed' : 'running'}">gate:${esc(r.gate.status)}</span>` : '';
  const drill = r.drillIn || {};
  const safeUrl = /^https?:\\/\\//i.test(drill.url || '') ? drill.url : '';
  const drillEl = isLocal && safeUrl
    ? `<a class="drill" href="${esc(safeUrl)}" target="_blank" rel="noreferrer">Open ${esc(drill.label || 'UI')} ↗</a>`
    : (drill.command ? `<button class="drill" type="button" data-copy="${esc(drill.command)}">Drill-in: ${esc(drill.command)}</button>` : '');
  const promptHtml = r.prompt ? `
    <div class="subagents">
      <div class="sub-title">Prompt</div>
      <div class="step">${esc(r.prompt)}</div>
    </div>` : '';
  return `
    <article class="card ${esc(r.status)}">
      <div class="card-top">
        <div class="title">${esc(r.title)}</div>
        <div class="badges">
          <span class="pill provider">${esc(r.provider)}</span>
          <span class="pill ${esc(r.mode)}">${esc(r.mode)}${subs.length ? ` · ${subs.length}` : ''}</span>
          <span class="pill ${esc(r.status)}">${esc(r.status)}</span>
          ${gate}
          ${machinePill(r)}
        </div>
      </div>
      <div class="meta">
        <span>${esc(r.repo)}</span>
        <span>${esc(r.branch)}</span>
        <span>${esc(r.model)} (${esc(r.effort)})</span>
        ${r.dispatchedBy ? `<span>via ${esc(r.dispatchedBy)}</span>` : ''}
      </div>
      ${promptHtml}
      <div class="step">${esc(r.error || r.currentStep || r.summary || 'Idle')}</div>
      ${renderSubagents(subs)}
      <div class="foot">
        <span>${fmtSec(m.elapsedSec)}${m.memMax ? ` · cap ${esc(m.memMax)}` : ''}${m.outputTokens ? ` · ${esc(m.outputTokens)} out tok` : ''}</span>
        ${drillEl}
      </div>
    </article>
  `;
}
async function poll() {
  if (document.hidden) return;
  try {
    const res = await fetch('/api/agents', {cache: 'no-store'});
    if (res.ok) { latest = await res.json(); render(); }
  } catch {}
}
document.querySelectorAll('button.chip[data-filter]').forEach(b => {
  b.addEventListener('click', () => {
    filter = b.getAttribute('data-filter');
    document.querySelectorAll('button.chip[data-filter]').forEach(x => x.classList.toggle('active', x === b));
    render();
  });
});
document.getElementById('themeBtn').addEventListener('click', () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === 'light' ? 'dark' : 'light';
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
poll();
setInterval(poll, 2000);
</script>
</body>
</html>
"""

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


def render_board_html(title: str) -> str:
    return BOARD_HTML.replace(_TITLE_TOKEN, escape(title, quote=True)).replace(_VERSION_TOKEN, escape(__version__))


def is_loopback_host(host: str) -> bool:
    """True for localhost names and loopback IPs. An empty bind address means *all* interfaces."""
    name = host.strip().lower()
    if name.startswith("[") and "]" in name:
        name = name[1 : name.index("]")]
    if not name:
        return False
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _host_header_name(value: str) -> str:
    value = value.strip()
    if value.startswith("["):
        return value  # bracketed IPv6 literal (port, if any, follows the bracket)
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def make_handler(store: Store, *, title: str | None = None, loopback_only: bool = True) -> type[BaseHTTPRequestHandler]:
    page = render_board_html(title or board_title()).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = f"orch-board/{__version__}"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_allowed(self) -> bool:
            # DNS-rebinding guard: a loopback-bound board only answers to loopback Host names.
            host = (self.headers.get("Host") or "").strip()
            return not loopback_only or not host or is_loopback_host(_host_header_name(host))

        def do_GET(self) -> None:
            if not self._host_allowed():
                self._send(HTTPStatus.FORBIDDEN, b'{"error":"forbidden host"}', "application/json; charset=utf-8")
                return
            path = urlparse(self.path).path
            if path in ("/", "/agents", "/index.html"):
                self._send(HTTPStatus.OK, page, "text/html; charset=utf-8")
                return
            if path == "/api/agents":
                try:
                    hosts.refresh(store)  # starts missing followers; never waits for a network
                except (ConfigError, OSError):
                    pass
                payload = json.dumps(store.grouped_snapshot(), indent=2).encode("utf-8")
                self._send(HTTPStatus.OK, payload, "application/json; charset=utf-8")
                return
            if path == "/api/dashboard-batch":
                docs = store.grouped_snapshot()["docs"]
                self._send(HTTPStatus.OK, json.dumps(docs, indent=2).encode("utf-8"), "application/json; charset=utf-8")
                return
            if path.startswith("/api/agents/") and path.endswith("/events"):
                run_id = path[len("/api/agents/") : -len("/events")].strip("/")
                events = store.list_events(run_id)
                self._send(HTTPStatus.OK, json.dumps(events).encode("utf-8"), "application/json; charset=utf-8")
                return
            self._send(HTTPStatus.NOT_FOUND, b'{"error":"not found"}', "application/json; charset=utf-8")

    return Handler


def create_server(store: Store, host: str = "127.0.0.1", port: int = 4410, *, title: str | None = None) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(store, title=title, loopback_only=is_loopback_host(host)))
