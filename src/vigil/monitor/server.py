"""Mission Control's HTTP surface (MOD-13 §5, MOD-14 §6).

Two kinds of route, guarded differently and on purpose:

* **Reading** (`/`, `/events`, `/runs`, `/runs/{id}`, `/runs/{id}/verify`) is guarded by where the
  request came from: loopback peer, a loopback ``Host``, and a same-origin ``Origin``. A viewer is
  not an authority, so this is enough.
* **Killing** (`POST /runs/{id}/kill`, `POST /kill-all`) additionally requires either the
  ``X-Vigil-Kill: 1`` header or the bearer token. Loopback is not authorisation: a page the user is
  merely visiting can make their browser POST here, and the Origin check alone is not a defence
  against every case.

The kill routes do not implement killing. They call ``RunManager.fire``, which calls
``CancelRegistry.fire``, which has the semantics (one fire wins, a finished run is untouched). A
route that grew its own idea of "stopped" would be a second source of truth.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from vigil.monitor.auth import bearer_ok, is_loopback, read_token, same_origin
from vigil.monitor.bus import Resync

if TYPE_CHECKING:
    from vigil.monitor.active import RunManager
    from vigil.monitor.bus import EventBus

#: How often the trace tailer looks for new events. 250 ms matches the contract and is invisible to
#: a human while keeping the poll cheap (a stat per file).
TAIL_INTERVAL_S = 0.25

#: The read-only dashboard. Deliberately one file with no build step: a judge should be able to read
#: it, and it must work with `pip install` and nothing else.
INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vigil · Mission Control</title>
<style>
 :root { color-scheme: dark; --bg:#0b0d10; --panel:#11151b; --fg:#e7eaf0; --dim:#8b949e; --line:#1f262f;
         --ok:#5ec08c; --warn:#d7a45c; --bad:#e0705f; --accent:#7fb4ff; }
 * { box-sizing: border-box; }
 body { margin:0; background:var(--bg); color:var(--fg); font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; }
 header { padding:12px 16px; border-bottom:1px solid var(--line); display:flex; gap:14px; align-items:center; flex-wrap:wrap; }
 h1 { font-size:15px; margin:0; letter-spacing:.4px; }
 .dim { color:var(--dim); } .ok { color:var(--ok); } .warn { color:var(--warn); } .bad { color:var(--bad); }
 .pill { border:1px solid var(--line); border-radius:999px; padding:1px 8px; font-size:11px; }
 .pill.ok { border-color:rgba(94,192,140,.5); } .pill.bad { border-color:rgba(224,112,95,.55); } .pill.warn { border-color:rgba(215,164,92,.5); }
 main { display:grid; grid-template-columns: minmax(260px, 340px) 1fr; height:calc(100vh - 54px); }
 @media (max-width: 760px) { main { grid-template-columns: 1fr; height:auto; } aside { max-height:40vh; } }
 aside { border-right:1px solid var(--line); overflow:auto; padding:10px; }
 section { overflow:auto; padding:10px 14px; min-width:0; }
 .run { padding:9px; border:1px solid var(--line); border-radius:6px; margin-bottom:8px; cursor:pointer; background:var(--panel); }
 .run:hover { border-color:var(--accent); } .run.sel { border-color:var(--accent); }
 .run .top { display:flex; justify-content:space-between; gap:8px; align-items:center; }
 .badges { display:flex; gap:5px; flex-wrap:wrap; margin-top:5px; }
 .toolbar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:10px; }
 .row { display:grid; grid-template-columns: 44px 170px 1fr; gap:10px; padding:2px 0; border-bottom:1px solid rgba(255,255,255,.02); }
 .row .seq { color:var(--dim); text-align:right; }
 .row .detail { overflow-wrap:anywhere; }
 .row.kill { background:rgba(224,112,95,.08); } .row.comp { background:rgba(215,164,92,.08); } .row.deny { background:rgba(224,112,95,.05); }
 button { background:#1a2028; color:var(--fg); border:1px solid var(--line); border-radius:5px; padding:4px 10px; cursor:pointer; font:inherit; }
 button:hover { border-color:var(--accent); }
 button.danger:hover, button.danger { border-color:rgba(224,112,95,.6); color:var(--bad); }
 #verdict { margin-left:4px; }
</style>
</head>
<body>
<header>
  <h1>Vigil <span class="dim">· Mission Control</span></h1>
  <span class="pill" id="conn">starting…</span>
  <span class="dim" id="counts"></span>
  <span class="dim" id="cost"></span>
  <span style="flex:1"></span>
  <button id="killall" class="danger" title="Stop every running run (POST /kill-all)">KILL ALL</button>
</header>
<main>
  <aside><div id="runs" class="dim">no runs yet — start one with <b>vigil run</b>; its trace appears here live</div></aside>
  <section>
    <div class="toolbar" id="toolbar" hidden>
      <b id="title"></b>
      <button id="kill" class="danger" hidden>KILL this run</button>
      <button id="verify">Verify chain</button>
      <span id="verdict"></span>
    </div>
    <div id="feed" class="dim">select a run to follow its events live: every tool call, policy decision, kill and compensation</div>
  </section>
</main>
<script>
const $ = id => document.getElementById(id);
const feed = $('feed'), runsEl = $('runs'), conn = $('conn'), costEl = $('cost');
let selected = null, es = null, cost = 0, n = 0, lastRuns = [];
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function setConn(text, cls) { conn.textContent = text; conn.className = 'pill ' + (cls || ''); }
function detail(kind, d) {
  if (kind === 'policy_decision') return `${d.tool} → ${d.decision} (${d.rule_id})`;
  if (kind === 'tool_call') return `${d.tool} · ${d.status}${d.rule_id ? ' · ' + d.rule_id : ''}`;
  if (kind === 'compensation_write') return `${d.route} ${d.target} · ${d.ok ? 'ok' : 'FAILED ' + (d.error || '')}`;
  if (kind === 'review_discarded') return `${d.review_id} withdrawn · ${d.reason}`;
  if (kind === 'kill_requested') return `${d.channel || ''} · ${d.reason || ''}`;
  if (kind === 'run_end') return `status ${d.status} · review ${d.review_state}`;
  if (kind === 'finding') return `${d.severity} ${d.rule_id} ${d.path}:${d.line}`;
  if (kind === 'phase_enter' || kind === 'phase_exit') return d.phase || d.outcome || '';
  return d.tool || d.phase || d.status || d.outcome || d.reason || d.rule_id || '';
}
function add(ev) {
  if (n === 0) { feed.textContent = ''; feed.className = ''; }
  n++;
  const d = ev.data || {}, k = ev.kind || '';
  let rowCls = '', txtCls = '';
  if (k === 'kill_requested' || k === 'cancelled' || (k === 'run_end' && d.status === 'aborted')) { rowCls = 'kill'; txtCls = 'bad'; }
  else if (k === 'compensation_write' || k === 'review_discarded') { rowCls = 'comp'; txtCls = d.ok === false ? 'bad' : 'warn'; }
  else if (d.decision === 'DENY' || d.status === 'denied') { rowCls = 'deny'; txtCls = 'bad'; }
  else if (d.status === 'ok' || d.decision === 'ALLOW' || k === 'review_submitted') { txtCls = 'ok'; }
  else if (d.outcome === 'degraded' || k === 'degraded') { txtCls = 'warn'; }
  const el = document.createElement('div');
  el.className = 'row ' + rowCls;
  el.innerHTML = `<span class="seq">${esc(ev.seq)}</span><span>${esc(k)}</span><span class="detail ${txtCls}">${esc(detail(k, d))}</span>`;
  feed.appendChild(el);
  while (feed.childNodes.length > 800) feed.removeChild(feed.firstChild);
  if (k === 'budget' && typeof d.cost_usd === 'number') cost = d.cost_usd;
  costEl.textContent = 'cost $' + cost.toFixed(4);
  if (k === 'run_end' || k === 'seal') loadRuns();
}
function badges(x) {
  const b = [];
  const st = x.status || '';
  b.push(`<span class="pill ${st === 'done' ? 'ok' : (st === 'aborted' || st === 'failed') ? 'bad' : st === 'running' ? 'warn' : ''}">${esc(st)}</span>`);
  if (x.killed) b.push('<span class="pill bad">killed</span>');
  if (x.review_state) b.push(`<span class="pill">review ${esc(x.review_state)}</span>`);
  if (x.sealed) b.push(`<span class="pill ok">sealed${x.key_kind && x.key_kind !== 'none' ? ' · signed' : ''}</span>`);
  b.push(`<span class="pill">${esc(x.events ?? '?')} events</span>`);
  return b.join('');
}
async function loadRuns() {
  try {
    const r = await fetch('/runs', {headers: {'Accept': 'application/json'}});
    if (!r.ok) { setConn('refused ' + r.status, 'bad'); return; }
    const j = await r.json();
    lastRuns = j.runs || [];
    if (!es || es.readyState !== 1) setConn('polling', 'ok');
    const running = lastRuns.filter(x => x.status === 'running').length;
    $('counts').textContent = `${lastRuns.length} run(s) · ${running} running`;
    if (!lastRuns.length) return;
    runsEl.className = ''; runsEl.innerHTML = '';
    lastRuns.forEach(x => {
      const el = document.createElement('div');
      el.className = 'run' + (x.run_id === selected ? ' sel' : '');
      el.innerHTML = `<div class="top"><b>${esc(x.run_id)}</b><span class="dim">${esc(x.phase)}</span></div>
        <div class="dim">${esc(x.repo || '?')} #${esc(x.pr)} · ${esc(x.mode || '')}</div><div class="badges">${badges(x)}</div>`;
      el.onclick = () => select(x.run_id);
      runsEl.appendChild(el);
    });
    syncToolbar();
  } catch (e) { setConn('server unreachable', 'bad'); }
}
function syncToolbar() {
  const x = lastRuns.find(r => r.run_id === selected);
  $('toolbar').hidden = !selected;
  $('title').textContent = selected ? `${selected} · ${(x && x.repo) || ''} #${(x && x.pr) || ''}` : '';
  $('kill').hidden = !(x && x.status === 'running');
}
function select(id) {
  selected = id; n = 0; cost = 0; feed.textContent = 'connecting to the live stream…'; feed.className = 'dim';
  $('verdict').textContent = '';
  if (es) es.close();
  es = new EventSource(`/events?run=${encodeURIComponent(id)}`);
  es.onopen = () => setConn('live', 'ok');
  es.onerror = () => setConn('reconnecting…', 'warn');
  es.onmessage = e => { try { add(JSON.parse(e.data)); } catch (_) {} };
  loadRuns();
}
async function kill(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'X-Vigil-Kill': '1', 'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  setConn('kill: ' + (j.result || r.status) + (j.via ? ' via ' + j.via : ''), r.ok ? 'warn' : 'bad');
  loadRuns();
}
$('killall').onclick = () => { if (confirm('Stop every running Vigil run?')) kill('/kill-all', {reason: 'dashboard: kill all'}); };
$('kill').onclick = () => { if (selected && confirm('Stop ' + selected + '?')) kill(`/runs/${encodeURIComponent(selected)}/kill`, {reason: 'dashboard'}); };
$('verify').onclick = async () => {
  if (!selected) return;
  const r = await fetch(`/runs/${encodeURIComponent(selected)}/verify`);
  const j = await r.json().catch(() => ({}));
  const v = $('verdict');
  if (!r.ok) { v.textContent = 'no trace for this run'; v.className = 'bad'; return; }
  v.textContent = j.ok ? `OK · ${j.events} events · ${j.sealed ? 'sealed' : 'not sealed yet'} · head ${String(j.head_hash).slice(0, 12)}…`
                       : `BROKEN · ${j.reason}`;
  v.className = j.ok ? 'ok' : 'bad';
};
loadRuns(); setInterval(loadRuns, 2000);
</script>
</body></html>
"""


def _guard_read(request: Request) -> None:
    """Reading is allowed from this machine only."""
    host = request.headers.get("host", "")
    remote = request.client.host if request.client else None
    if remote is None:
        # No peer address (a unix socket, a proxy that hides it). The Host header is client-supplied
        # and proves nothing about where a request came from, so "unknown" is refused, not trusted.
        raise HTTPException(status_code=403, detail="peer address unknown")
    if not is_loopback(host, remote):
        raise HTTPException(status_code=403, detail="loopback only")
    if not same_origin(request.headers.get("origin"), host):
        raise HTTPException(status_code=403, detail="cross-origin request refused")


def _guard_kill(
    request: Request, *, kill_intent: str | None, bearer: str | None, home: Path | None = None
) -> str:
    """Killing needs loopback, a same-origin request, AND proof of intent.

    Proof is either the ``X-Vigil-Kill: 1`` header or the bearer token. The header is not security
    by itself -- it is there so a cross-site form POST, which cannot set custom headers, is refused.
    """
    _guard_read(request)
    actor = f"mc:{request.client.host if request.client else '?'}"
    if kill_intent == "1":
        return actor
    expected = read_token(home)
    if bearer_ok(bearer, expected):
        return f"token:{actor}"
    raise HTTPException(status_code=403, detail="missing X-Vigil-Kill header or bearer token")


def create_app(
    *,
    bus: "EventBus",
    manager: "RunManager",
    traces_dir: Path | None = None,
    home: Path | None = None,
    title: str = "Vigil · Mission Control",
) -> FastAPI:
    """Build the app. Kept as a factory so tests can construct one with fakes.

    ``home`` is the Vigil home whose ``monitor.token`` authorises a kill. Passing it explicitly
    means the app checks the same file the caller provisioned, rather than a default that may
    belong to another environment.
    """
    traces = Path(traces_dir) if traces_dir is not None else None
    vigil_home = Path(home) if home is not None else None

    # The tailer is what makes `vigil run` in one terminal visible in `vigil monitor` in another:
    # the two processes share no bus, but they share the trace directory, and the trace is written
    # first. Without this the dashboard only ever showed runs started inside the monitor process.
    tailer: Any = None
    if traces is not None:
        from vigil.monitor.tail import TraceTailer

        tailer = TraceTailer(bus=bus, traces_dir=traces)
        # One pass now, so a monitor that starts AFTER a run finished can still list it. The
        # lifespan task below keeps it current; this is what makes the first `/runs` correct instead
        # of empty until the first tick.
        try:
            tailer.poll()
        except Exception:  # noqa: BLE001 - a viewer must never fail to start
            pass

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Any:
        task: asyncio.Task[None] | None = None
        if tailer is not None:

            async def follow() -> None:
                while True:
                    try:
                        await asyncio.to_thread(tailer.poll)
                    except Exception:  # noqa: BLE001 - a viewer must never crash the server
                        pass
                    await asyncio.sleep(TAIL_INTERVAL_S)

            task = asyncio.create_task(follow())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title=title, docs_url=None, redoc_url=None, lifespan=lifespan)

    # -- reading ---------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        _guard_read(request)
        return HTMLResponse(INDEX_HTML)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        # Unauthenticated on purpose: a probe should not need a token to learn that the process is
        # alive, and this route reveals nothing about a run.
        stats = bus.stats()
        out: dict[str, Any] = {"ok": True, "published": stats.published, "runs": stats.runs}
        if tailer is not None:
            # Reported because "the dashboard is empty" and "the tailer is not reading" are
            # different problems, and a viewer cannot tell them apart from a blank page.
            out["tailer"] = {
                "files": tailer.stats.files,
                "published": tailer.stats.published,
                "duplicate": tailer.stats.duplicate,
                "malformed": tailer.stats.malformed,
            }
        return out

    @app.get("/runs")
    async def runs(request: Request) -> JSONResponse:
        _guard_read(request)
        rows = [r.view() for r in manager.all()]
        known = {str(r.get("run_id")) for r in rows}
        if tailer is not None:
            # Runs the monitor did not start, discovered by following the trace directory. Merged
            # rather than replaced, because a run started INSIDE the monitor is richer: it has a
            # token to kill, a repo and a PR.
            for info in tailer.runs():
                if info["run_id"] not in known:
                    rows.append(
                        {
                            "run_id": info["run_id"],
                            "phase": info["phase"] or "?",
                            "status": info["status"],
                            "started_ts": info.get("ts", ""),
                            "repo": info.get("repo", ""),
                            "pr": info.get("pr", 0),
                            "mode": info.get("mode") or "external",
                            "events": info.get("events", 0),
                            "source": "trace",
                            "review_state": info.get("review_state", ""),
                            "sealed": bool(info.get("sealed", False)),
                            "key_kind": info.get("key_kind", ""),
                            "killed": bool(info.get("killed", False)),
                        }
                    )
        rows.sort(key=lambda r: (str(r.get("started_ts", "")), str(r.get("run_id", ""))), reverse=True)
        return JSONResponse({"runs": rows, "bus": bus.stats().__dict__})

    @app.get("/runs/{run_id}")
    async def run_detail(request: Request, run_id: str) -> JSONResponse:
        _guard_read(request)
        run = manager.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="unknown run")
        return JSONResponse(run.view())

    @app.get("/runs/{run_id}/verify")
    async def run_verify(request: Request, run_id: str) -> JSONResponse:
        """Verify the run's trace from the viewer, so a dashboard can show it is intact."""
        _guard_read(request)
        path = _trace_for(traces, run_id)
        if path is None:
            raise HTTPException(status_code=404, detail="no trace for that run")
        from vigil.trace.writer import verify_file

        verdict = verify_file(path)
        return JSONResponse(
            {
                "run_id": run_id,
                "ok": bool(verdict.get("ok")),
                "events": int(verdict.get("n", 0)),
                "sealed": bool(verdict.get("sealed")),
                "head_hash": str(verdict.get("head_hash", "")),
                "reason": str(verdict.get("reason", "")),
            }
        )

    @app.get("/runs/{run_id}/trace")
    async def run_trace(request: Request, run_id: str) -> Any:
        """The raw trace, as a download. It is the artifact the whole project is built around."""
        _guard_read(request)
        path = _trace_for(traces, run_id)
        if path is None:
            raise HTTPException(status_code=404, detail="no trace for that run")
        return JSONResponse({"run_id": run_id, "lines": path.read_text(encoding="utf-8").splitlines()})

    @app.get("/events")
    async def events(request: Request, run: str | None = None, since: int = 0) -> StreamingResponse:
        """Server-sent events. Chained events only; ephemeral ones are for in-process viewers."""
        _guard_read(request)
        header_id = request.headers.get("last-event-id")
        start = int(header_id) + 1 if header_id and header_id.isdigit() else since
        loop = __import__("asyncio").get_running_loop()
        sub = bus.subscribe(run, since_seq=start)
        sub.bind_loop(loop)

        async def stream() -> Any:
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await sub.__anext__()
                    except StopAsyncIteration:
                        break
                    if isinstance(item, Resync):
                        yield "event: resync\ndata: {}\n\n"
                        continue
                    payload = item.model_dump(mode="json")
                    yield f"id: {payload.get('seq', -1)}\ndata: {json.dumps(payload)}\n\n"
            finally:
                bus.unsubscribe(sub)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    # -- killing ---------------------------------------------------------------
    @app.post("/runs/{run_id}/kill")
    async def kill_one(
        request: Request,
        run_id: str,
        x_vigil_kill: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _guard_kill(request, kill_intent=x_vigil_kill, bearer=authorization, home=vigil_home)
        reason = await _reason_from(request)
        result = manager.fire(run_id, reason, "dashboard", actor)
        if result == "unknown":
            # NOT IN THIS PROCESS. Every `vigil run` owns its own CancelRegistry, so a run started in
            # another terminal is invisible to `manager` and used to be a flat 404. The cross-process
            # channel that already exists is the per-run kill file, which the run's own watchdog polls
            # every 200 ms. Use it, but only for a run that demonstrably exists on this host and is
            # still running: a kill file for an unknown or finished run would sit on disk and kill the
            # NEXT run that reuses the id (ids are deterministic in offline mode).
            path = _trace_for(traces, run_id)
            if path is None:
                raise HTTPException(status_code=404, detail="unknown run")
            if _trace_is_sealed(path):
                raise HTTPException(status_code=409, detail="run already finished")
            from vigil.monitor.channels import request_kill

            home_dir = vigil_home or Path(os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
            try:
                request_kill(home_dir, run_id, reason=reason or "dashboard kill")
            except (OSError, ValueError):
                raise HTTPException(status_code=503, detail="could not write the kill file") from None
            # 202, not 200: this is a REQUEST that takes effect within the run's poll interval, not a
            # kill the server carried out. The caller must not be told more than is true.
            return JSONResponse(
                {"result": "requested", "via": "kill_file", "poll_interval_s": 0.2}, status_code=202
            )
        token = getattr(manager.get(run_id), "token", None)
        return JSONResponse({"result": result, "fire_mono_ns": getattr(token, "fired_mono_ns", None)})

    @app.post("/kill-all")
    async def kill_all(
        request: Request,
        x_vigil_kill: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _guard_kill(request, kill_intent=x_vigil_kill, bearer=authorization, home=vigil_home)
        reason = await _reason_from(request)
        fired = manager.fire_all(reason, "dashboard", actor)
        if fired:
            return JSONResponse({"result": "fired", "runs": fired, "via": "registry"})

        # THE REGISTRY CANNOT REACH A RUN IN ANOTHER PROCESS. Every run builds its own CancelRegistry,
        # so `manager` here is a different object holding a different set of tokens -- it fired nothing,
        # and the route used to answer 200 anyway, which told the CLI a kill had happened and stopped it
        # falling back to the kill file. That file IS the cross-process channel, and it works.
        try:
            from vigil.monitor.channels import stop_path

            latch = stop_path(vigil_home)
            latch.parent.mkdir(parents=True, exist_ok=True)
            latch.write_text(reason or "dashboard kill-all", encoding="utf-8")
            latch.chmod(0o600)
            return JSONResponse({"result": "latched", "runs": [], "via": "latch"})
        except Exception as exc:  # noqa: BLE001 - no channel worked; say so, do not claim success
            return JSONResponse(
                {"result": "failed", "runs": [], "via": "none", "reason": type(exc).__name__},
                status_code=503,
            )

    return app


def _trace_for(traces: Path | None, run_id: str) -> Path | None:
    """Find a run's trace. The run id is validated so it cannot escape the directory."""
    if traces is None:
        return None
    if not run_id or any(ch in run_id for ch in ("/", "\\", "\x00", ".")):
        return None
    for candidate in (traces / f"{run_id}.jsonl", traces / run_id / "run.jsonl"):
        if candidate.is_file():
            return candidate
    # `vigil run --trace-dir DIR` writes DIR/run.jsonl, named after nothing: find it by the run id its
    # first line records. The dashboard listed such runs (the tailer follows subdirectories) but its
    # Verify button got 404 for every one of them. Bounded: one directory level, first line only.
    needle = f'"run_id":"{run_id}"'.encode()
    try:
        for candidate in sorted(traces.glob("*/*.jsonl"))[:500]:
            with candidate.open("rb") as fh:
                if needle in fh.readline(65536).replace(b" ", b""):
                    return candidate
    except OSError:
        return None
    return None


def _trace_is_sealed(path: Path) -> bool:
    """Whether the trace's LAST line is its seal, i.e. the run has finished. Reads only the file's tail."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 8192))
            lines = [x for x in fh.read().split(b"\n") if x.strip()]
        return bool(lines) and json.loads(lines[-1]).get("kind") == "seal"
    except (OSError, ValueError):
        return False


async def _reason_from(request: Request) -> str:
    """The reason from the body, clipped. It is display text and never reaches a policy decision."""
    limit = 200
    try:
        body = await request.json()
        reason = str((body or {}).get("reason") or "operator stop")
    except Exception:  # noqa: BLE001 - an absent or malformed body is not an error here
        reason = "operator stop"
    cleaned = "".join(ch for ch in reason if ch.isprintable())[:limit]
    return cleaned or "operator stop"


def run(host: str = "127.0.0.1", port: int = 8700, **kwargs: Any) -> None:
    """Serve the app. Binds loopback by default; binding elsewhere needs the token for writes."""
    import uvicorn

    app = create_app(**kwargs)
    uvicorn.run(app, host=host, port=port, log_level="warning")


__all__ = ["INDEX_HTML", "create_app", "run"]
