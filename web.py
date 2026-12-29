#!/usr/bin/env python3
"""linemon web - a read-only status page for the linemon data.

  web.py [--data /var/lib/linemon] [--port 8080]

Serves / (the page) and /api/status (JSON). The page refreshes itself every
10 seconds; the JSON is worked out at most once per 10 seconds and data change,
however many pages are open. Uses the same outage logic as analyze.py.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analyze

TARGETS = ['link', 'gateway', 'isp_hop1', 'isp_hop2'] + analyze.INTERNET_HOSTS + ['dns_gateway', 'dns_1.1.1.1']
LABELS = {
    'link': 'Cable (link)', 'gateway': 'ISP router', 'isp_hop1': 'ISP hop 1', 'isp_hop2': 'ISP hop 2',
    'dns_gateway': 'DNS via router', 'dns_1.1.1.1': 'DNS 1.1.1.1',
}


def iso(t):
    return t.isoformat(timespec='seconds') if t else None


# The monitor's health.json, as the page may show it. The page has no login, so nothing the monitor wrote
# reaches it unchecked: only known fields, fixed wording for the reasons, and values that look like plain text.
HEALTH_REASONS = {
    'probe-stalled': 'a measurement thread stopped making progress',
    'probe-error': 'an error on the monitor itself while probing',
    'write-failing': 'data could not be written to disk',
    'clock': 'the clock is unreliable',
    'power': "the Pi's power supply is under-voltage",
    'disk': 'the disk is nearly full',
}
HEALTH_SIGNALS = [
    ('threads', 'Measurement threads'), ('probe_errors', 'Errors while probing'), ('writes', 'Writing data'),
    ('clock', 'Clock'), ('power', 'Power and temperature'), ('disk', 'Disk space'), ('router_capture', 'Router capture'),
]
HEALTH_STALE_S = 60  # health.json is rewritten every 15 s: older than this and the monitor isn't reporting
PLAIN_TEXT = re.compile(r'^[\w .,:+\-()]{0,120}$')  # no slashes, quotes, '=' or markup: no paths, no snippets of code or replies


def read_health(data_dir, now):
    """The monitor's view of its own health for the page, or None if it has never written one."""
    path = os.path.join(data_dir, 'health.json')
    nothing = {'state': 'unknown', 'reporting': False, 'time': None, 'age_s': None,
               'unhealthy_since': None, 'reasons': [], 'signals': []}
    try:
        if os.path.getsize(path) > 20000:
            return nothing
        with open(path) as f:
            doc = json.load(f)
        written, state = analyze.parse_time(doc['time']), doc['state']
    except FileNotFoundError:
        return None  # an older monitor, or one that hasn't sampled yet
    except (OSError, ValueError, KeyError, TypeError):
        return nothing
    if state not in ('healthy', 'degraded', 'unhealthy', 'stopped'):
        return nothing
    age = (now - written).total_seconds()
    reasons = doc.get('reasons') if isinstance(doc.get('reasons'), list) else []
    signals, raw = [], doc.get('signals') if isinstance(doc.get('signals'), dict) else {}
    for key, label in HEALTH_SIGNALS:
        sig = raw.get(key)
        if isinstance(sig, dict) and sig.get('state') in ('ok', 'degraded', 'unhealthy'):
            value = sig.get('value')
            signals.append({'name': label, 'state': sig['state'],
                            'value': value if isinstance(value, str) and PLAIN_TEXT.match(value) else ''})
    try:
        since = analyze.parse_time(doc['unhealthy_since']) if doc.get('unhealthy_since') else None
    except (ValueError, TypeError):
        since = None
    return {'state': state, 'reporting': state == 'stopped' or age <= HEALTH_STALE_S, 'time': iso(written),
            'age_s': round(age), 'unhealthy_since': iso(since),
            'reasons': [HEALTH_REASONS[r] for r in reasons if isinstance(r, str) and r in HEALTH_REASONS],
            'signals': signals}


def minute_series(data_dir, since):
    """Per minute: share of probes lost to the Livebox, ISP hop 1 and the internet.

    'internet' is the lowest loss of the three internet hosts, i.e. loss they
    all had at once.
    """
    by_minute = {}
    for r in analyze.minute_rows(data_dir, since):
        try:
            sent, lost = int(r['sent']), int(r['lost'])
        except (ValueError, TypeError):
            continue  # a line cut short by a power cut
        if sent:
            by_minute.setdefault(r['minute'], {})[r['target']] = lost / sent
    series = []
    for minute in sorted(by_minute):
        m = by_minute[minute]
        hosts = [m[h] for h in analyze.INTERNET_HOSTS if h in m]
        series.append({
            't': minute,
            'gateway': m.get('gateway'),
            'isp_hop1': m.get('isp_hop1'),
            'internet': min(hosts) if len(hosts) == len(analyze.INTERNET_HOSTS) else None,
        })
    return series


def with_down_durations(events, now):
    """Give each 'down' row the duration of its outage.

    events.csv writes a down row as soon as an outage starts (so it survives a
    crash) and only the matching up row carries the duration. Copy it back, or
    mark the outage as ongoing if the target hasn't come back yet.
    """
    rows = [dict(r) for r in events]
    open_down, skipped = {}, {}  # skipped: seconds of forward clock steps inside the open outage
    for r in rows:
        if r['target'] == 'monitor':
            if r['event'] in ('start', 'stop'):
                open_down.clear()  # outages open across a restart have no known end
            elif r['event'] == 'clock' and analyze.clock_jump(r) > 0:
                # the monitor restarted its open outages at the step, so the up row's duration is only
                # the part after it: measure from the down row instead, less the time the step skipped
                for target in open_down:
                    skipped[target] = skipped.get(target, 0) + analyze.clock_jump(r)
            continue
        if r['event'] == 'down':
            open_down[r['target']] = r
            skipped.pop(r['target'], None)
        elif r['event'] == 'up' and r['target'] in open_down:
            down = open_down.pop(r['target'])
            if r['target'] in skipped:
                gone = analyze.parse_time(r['time']) - analyze.parse_time(down['time'])
                down['duration_s'] = str(max(0, round(gone.total_seconds() - skipped.pop(r['target']))))
            else:
                down['duration_s'] = r['duration_s']
    last_start = max((i for i, r in enumerate(rows) if r['target'] == 'monitor' and r['event'] == 'start'), default=-1)
    for r in open_down.values():
        if rows.index(r) > last_start:  # still down in the current run
            r['ongoing'] = True
            gone = (now - analyze.parse_time(r['time'])).total_seconds() - skipped.get(r['target'], 0)
            r['duration_s'] = str(max(0, round(gone)))
    return rows


def speedtest_row(t):
    """A speed test for the page: analyze.load_speedtests has already kept only known, plain values."""
    out = {k: v for k, v in t.items() if k not in ('start', 'end')}
    out.update(start=iso(t['start']), end=iso(t['end']))
    return out


# The page's "Run a speed test now" button (optional, off by default). The page itself stays unprivileged: it
# only leaves a request file in its own runtime directory, and linemon-speedtest-page.path (a systemd unit,
# enabled by the user) starts the test. It is shown only when that unit is enabled.
SPEEDTEST_REQUEST = '/run/linemon-web/speedtest-request'
SPEEDTEST_BUTTON_UNIT = '/etc/systemd/system/paths.target.wants/linemon-speedtest-page.path'


def speedtest_button(tests, now):
    if not os.path.exists(SPEEDTEST_BUTTON_UNIT):
        return None
    last = analyze.speedtest_last_start(tests)
    running = any(t['event'] == 'running' for t in tests)
    next_at = last + dt.timedelta(seconds=analyze.SPEEDTEST_GAP_S) if last else None
    return {'requested': os.path.exists(SPEEDTEST_REQUEST), 'running': running,
            'next_allowed': iso(next_at) if next_at and next_at > now else None}


def request_speedtest(data_dir):
    """(HTTP status, fixed message) for a press of the button."""
    now = dt.datetime.now().astimezone()
    button = speedtest_button(analyze.load_speedtests(data_dir, now), now)
    if button is None:
        return 404, 'Speed tests from the page are not turned on.'
    if button['requested'] or button['running']:
        return 409, 'A speed test is already requested or running.'
    if button['next_allowed']:
        return 429, 'At most one test every 15 minutes from the page.'
    try:
        os.close(os.open(SPEEDTEST_REQUEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
    except FileExistsError:
        return 409, 'A speed test is already requested or running.'
    except OSError:
        traceback.print_exc()
        return 503, 'The request could not be made; see journalctl -u linemon-web.'
    return 202, 'Speed test requested: it starts within a few seconds, unless the line is down.'


_sessions_memo = {}


def sessions(data_dir, since, captures):
    """analyze.session_starts, kept until a new capture arrives (they come every few minutes)."""
    key = (data_dir, since, len(captures), captures[-1]['time'] if captures else None)
    if _sessions_memo.get('key') != key:
        _sessions_memo.update(key=key, value=analyze.session_starts(captures))
    return _sessions_memo['value']


OUTAGES_SHOWN = 200
QUALITY_MAX_AGE = 300  # seconds: figures over a day or a week hardly move, and a week takes a while to read on a Pi
_quality_memo = {}


def quality(data_dir, now, since):
    """analyze.quality, kept for QUALITY_MAX_AGE unless the monitoring began anew or minute.csv was replaced (trim.py)."""
    try:
        inode = os.stat(os.path.join(data_dir, 'minute.csv')).st_ino
    except FileNotFoundError:
        inode = None
    key = (data_dir, since, inode)
    if _quality_memo.get('key') != key or clock() - _quality_memo['at'] >= QUALITY_MAX_AGE:
        windows = analyze.quality(data_dir, now, since)
        for w in windows:
            for layer in w['layers']:
                layer['label'] = LABELS.get(layer['target'], f'Internet ({layer["target"]})')
        _quality_memo.update(key=key, at=clock(), value={'time': iso(now), 'windows': windows})
    return _quality_memo['value']


def status(data_dir):
    now = dt.datetime.now().astimezone()
    events = analyze.load_events(data_dir)
    outages, periods = analyze.load_outages(data_dir)
    last_data = analyze.last_minute_end(data_dir)

    targets = []
    for name in TARGETS:
        ivs = outages.get(name, [])
        current = next((s for s, e, _ in ivs if e is None), None)
        closed = [(s, e) for s, e, _ in ivs if e]
        targets.append({
            'name': name, 'label': LABELS.get(name, name),
            'down_since': iso(current),
            'outages': len(closed),
            'downtime_s': round(sum((e - s).total_seconds() for s, e in closed)),
        })

    since = periods[0][0] if periods else None
    stale = bool(last_data and (now - last_data).total_seconds() > 180)
    captures = analyze.captures_since(analyze.load_captures(data_dir), since) if since else []
    # Outages still in progress run until now, or until the last data if the monitor has stopped.
    open_end = last_data if stale else now
    internet = analyze.intersect_all([outages.get(h, []) for h in analyze.INTERNET_HOSTS], open_end=open_end)
    tests = analyze.load_speedtests(data_dir, now)
    internet_rows = []
    for s, e, ongoing in reversed(internet):
        r = {'start': iso(s), 'end': None if ongoing else iso(e), 'ongoing': ongoing,
             'duration_s': round((e - s).total_seconds())}
        if len(internet_rows) < OUTAGES_SHOWN:  # the rest only count towards the totals
            r.update(layer=analyze.classify(s, e, outages),
                     during=analyze.describe_during(analyze.during(s, e, outages)),
                     router=analyze.router_during(captures, s, e),
                     speedtest=bool(analyze.speedtest_during(tests, s, None if ongoing else e)))
        internet_rows.append(r)
    day_ago = now - dt.timedelta(hours=24)
    last_day = [r for r in internet_rows if analyze.parse_time(r['start']) >= day_ago]
    internet_down_since = next((r['start'] for r in internet_rows if r['ongoing']), None)

    recent = list(reversed(with_down_durations(events, now)))[:60]
    router_status = None
    if captures:
        latest = captures[-1]
        router_status = {
            'time': iso(latest['time']), 'reason': latest.get('reason'), 'ok': latest.get('ok'),
            'summary': latest.get('summary'), 'error': latest.get('error'),
            'sessions': [{'start': iso(s['start']), 'last_seen': iso(s['last_seen'])}
                         for s in sessions(data_dir, since, captures)[:-21:-1]],
        }
    return {
        'router_status': router_status,
        'now': iso(now),
        'version': analyze.version(),
        'monitoring_since': iso(periods[0][0]) if periods else None,
        'router': analyze.current_router(events),
        'last_data': iso(last_data),
        'stale': stale,
        'health': read_health(data_dir, now),
        'internet_down_since': internet_down_since,
        'targets': targets,
        'internet': {
            'total': len(internet_rows),
            'downtime_s': sum(r['duration_s'] for r in internet_rows),
            'last_24h': len(last_day),
            'downtime_24h_s': sum(r['duration_s'] for r in last_day),
            'outages': internet_rows[:OUTAGES_SHOWN],
        },
        'series': minute_series(data_dir, day_ago),
        'quality': quality(data_dir, now, since) if since else None,
        'speedtests': [speedtest_row(t) for t in reversed(tests)][:30],
        'speedtest_latest': next((speedtest_row(t) for t in reversed(tests) if t['event'] == 'result'), None),
        'speedtest_button': speedtest_button(tests, now),
        'events': recent,
    }


# /api/status is worked out at most once per CACHE_MAX_AGE seconds and data change, however many
# pages are open: anything newer would show nothing new, as the monitor writes every 15 s. It is never
# kept longer, because parts of it depend on the time (an ongoing outage's length, stale data, a
# health file that has stopped changing): a monitor that has stopped must show as stopped.
CACHE_MAX_AGE = 10
CACHE_FILES = ('events.csv', 'minute.csv', 'captures.jsonl', 'health.json', analyze.SPEEDTESTS)
_cache = {'key': None, 'at': None, 'body': None}
_cache_lock = threading.Lock()
clock = time.monotonic  # replaced by tests


def _signature(data_dir):
    sig = [data_dir]
    for name in CACHE_FILES:
        try:
            st = os.stat(os.path.join(data_dir, name))
            sig.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            sig.append(None)
    return tuple(sig)


def status_body(data_dir):
    """status() as JSON, shared by every request within CACHE_MAX_AGE while no data file changes.
    Requests that arrive while it is being worked out wait for that answer instead of repeating it."""
    with _cache_lock:
        key, t = _signature(data_dir), clock()
        if _cache['key'] == key and t - _cache['at'] < CACHE_MAX_AGE:
            return _cache['body']
        body = json.dumps(status(data_dir)).encode()  # an error is raised, not kept
        _cache.update(key=key, at=t, body=body)
        return body


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Line monitor</title>
<style>
:root { --bg:#f6f7f9; --card:#fff; --text:#1d2330; --muted:#6b7280; --line:#e5e7eb;
        --ok:#15803d; --ok-bg:#dcfce7; --bad:#b91c1c; --bad-bg:#fee2e2; --warn:#a16207; --warn-bg:#fef3c7;
        --gw:#2563eb; --hop:#9333ea; --inet:#dc2626; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0f1115; --card:#181b22; --text:#e5e7eb; --muted:#9ca3af; --line:#2a2f3a;
          --ok:#4ade80; --ok-bg:#12301d; --bad:#f87171; --bad-bg:#3b1515; --warn:#facc15; --warn-bg:#3a2f0b;
          --gw:#60a5fa; --hop:#c084fc; --inet:#f87171; }
}
* { box-sizing:border-box }
body { margin:0; font:14px/1.45 -apple-system, system-ui, sans-serif; background:var(--bg); color:var(--text) }
main { max-width:1100px; margin:0 auto; padding:16px }
h1 { font-size:20px; margin:4px 0 2px } h2 { font-size:15px; margin:0 0 10px }
.muted { color:var(--muted) } .small { font-size:12px }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px; margin:12px 0 }
.banner { font-size:22px; font-weight:600; padding:16px; border-radius:10px; margin:12px 0 }
.banner.sub { font-size:15px; padding:10px 14px; margin:-4px 0 12px }
.ok { background:var(--ok-bg); color:var(--ok) } .bad { background:var(--bad-bg); color:var(--bad) }
.warn { background:var(--warn-bg); color:var(--warn) }
.grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(150px, 1fr)); gap:8px }
.tile { border:1px solid var(--line); border-radius:8px; padding:8px 10px }
.tile b { display:block } .dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:6px }
.stats { display:flex; gap:28px; flex-wrap:wrap } .stats div b { display:block; font-size:22px }
table { width:100%; border-collapse:collapse } th, td { text-align:left; padding:5px 8px; border-bottom:1px solid var(--line) }
th { color:var(--muted); font-weight:500; font-size:12px }
th.num, td.num { text-align:right } td.num { font-variant-numeric:tabular-nums }
td.nw { white-space:nowrap } td.lines { white-space:pre-line } tr.ongoing td { color:var(--bad); font-weight:600 }
a { color:var(--gw) } .tile.stale { color:var(--muted) } .tile a { color:inherit }
button { font:inherit; padding:4px 12px; border-radius:6px; border:1px solid var(--line); background:var(--card); color:inherit; cursor:pointer }
button:disabled { opacity:.5; cursor:default }
.pill { display:inline-block; padding:1px 9px; border-radius:999px; font-size:12px; font-weight:600 }
[hidden] { display:none !important }
.scroll { max-height:420px; overflow:auto }
canvas { width:100%; height:150px; display:block }
.legend span { margin-right:14px }
</style>
</head>
<body>
<main>
  <h1>Line monitor</h1>
  <div class="muted small" id="meta">Loading…</div>
  <div class="banner" id="banner">…</div>
  <div class="banner sub" id="health-banner" hidden></div>

  <div class="card"><h2>Targets</h2><div class="grid" id="targets"></div></div>

  <div class="card"><h2>Internet outages</h2><div class="stats" id="stats"></div>
    <h3 class="small" style="margin:14px 0 6px">Lost probes, last 24 hours</h3>
    <canvas id="chart"></canvas>
    <div class="legend small muted">
      <span><i class="dot" style="background:var(--gw)"></i>ISP router</span>
      <span><i class="dot" style="background:var(--hop)"></i>ISP hop 1</span>
      <span><i class="dot" style="background:var(--inet)"></i>Internet (all three hosts)</span>
    </div>
  </div>

  <div class="card"><h2>Internet outages, newest first</h2>
    <div class="scroll"><table><thead><tr><th>Start</th><th>End</th><th class="num">Duration</th><th>Where it broke</th><th>Router said</th></tr></thead>
    <tbody id="outages"></tbody></table></div></div>

  <div class="card" id="quality-card" hidden>
    <h2>Quality between outages</h2>
    <div class="scroll"><table><thead><tr id="quality-head"></tr></thead><tbody id="quality"></tbody></table></div>
    <p class="small muted" style="margin:8px 0 0">Round-trip times are typical / slow: half of the minutes were faster than the first
      figure, and 95 % faster than the second. Minutes with an outage are left out; those are under Internet outages.</p>
    <p class="small muted" id="quality-meta" style="margin:4px 0 0"></p>
  </div>

  <div class="card" id="router-card" hidden>
    <h2>What the router reports</h2>
    <p><span class="pill" id="router-pill"></span> <span id="router-summary"></span></p>
    <p class="small muted" id="router-meta"></p>
    <h3 class="small" style="margin:14px 0 6px">Internet session (re)started at</h3>
    <p class="small muted" style="margin:0 0 6px">Worked out from the connection uptime the router reports. A new
      session means the operator's side dropped and re-established the connection.</p>
    <div class="scroll" style="max-height:200px"><table><tbody id="sessions"></tbody></table></div>
  </div>

  <div class="card" id="speed-card" hidden>
    <h2>Speed tests</h2>
    <p id="speed-latest"></p>
    <p id="speed-run-row" hidden><button id="speed-run" type="button">Run a speed test now</button>
      <span class="small muted" id="speed-run-msg"></span></p>
    <p class="small muted" style="margin:0 0 6px">Ookla speed tests over the monitor's cable, every 6 hours when the timer is
      on, plus any run by hand. Each loads the line for about 20 seconds: an outage that overlaps one is marked
      "during a speed test". No test is run while the line is already down.</p>
    <div class="scroll" style="max-height:260px"><table class="small"><thead><tr><th>Time</th><th class="num">Down</th><th class="num">Up</th>
      <th class="num">Ping</th><th class="num">Loaded (down / up)</th><th class="num">Jitter</th><th class="num">Loss</th><th>Server</th><th>Result</th></tr></thead>
    <tbody id="speedtests"></tbody></table></div>
  </div>

  <div class="card" id="health-card" hidden>
    <h2>Monitor health <span class="pill" id="health-pill"></span></h2>
    <p class="small muted" id="health-meta"></p>
    <table class="small"><tbody id="health-signals"></tbody></table>
  </div>

  <div class="card"><h2>Latest events</h2>
    <div class="scroll"><table><thead><tr><th>Time</th><th>Target</th><th>Event</th><th class="num">Duration</th><th>Detail</th></tr></thead>
    <tbody id="events"></tbody></table></div></div>

  <div class="card">
    <details>
      <summary><h2 style="display:inline">What is checked</h2> <span class="muted small">(click to expand)</span></summary>
      <p class="small muted">Every target is probed about once a second over the wired port only. A target counts as
        down after 3 failed probes in a row; the outage starts at the first failed probe.</p>
      <table class="small"><thead><tr><th>Target</th><th>What it is</th><th>Check</th><th>If only this layer and beyond fail</th></tr></thead><tbody>
        <tr><td class="nw">Cable (link)</td><td>The monitor's own network port</td><td>Carrier state of the port</td><td>The monitor's cable or port</td></tr>
        <tr><td class="nw">ISP router</td><td>The router it is plugged into (e.g. the Livebox)</td><td>Ping to the default gateway</td><td>The router itself, or the cable to it</td></tr>
        <tr><td class="nw">ISP hop 1</td><td>The first router beyond yours that answers, a few hops into the operator's network</td><td>An ordinary ping to that router if it answers them reliably; otherwise a ping towards 1.1.1.1 with a limited TTL, which the router must answer with "TTL exceeded"</td><td>The access network: fibre/line, or the operator's first equipment</td></tr>
        <tr><td class="nw">ISP hop 2</td><td>The next router after hop 1</td><td>Same, one hop further</td><td>Further into the operator's network</td></tr>
        <tr><td class="nw">1.1.1.1, 8.8.8.8, 9.9.9.9</td><td>Cloudflare, Google and Quad9</td><td>Ping each host</td><td>Internet outage when all three fail at once</td></tr>
        <tr><td class="nw">DNS via router / 1.1.1.1</td><td>Name lookups</td><td>Lookup of a random name (no cache can answer) via the router and directly</td><td>Name resolution</td></tr>
      </tbody></table>
      <p class="small muted">"Where it broke" names the first layer that was already down when an internet outage began: the cable or
        the ISP router if either was down at the start (within a few seconds); an ISP hop if it was down for at least half of the
        outage, since a hop's replies can be rate-limited and a few seconds of "down" proves nothing. If the cable or the router
        only went down later, the outage had already started for another reason: that is shown as "during the outage", with
        times, without guessing why (a restart, a power cut and a crash look the same). "Beyond the ISP hops" means the router
        and the first hops answered, but the internet hosts did not.</p>
      <p class="small muted">"Monitor health": every 15 seconds the monitor checks that it can trust its own
        measurements: its threads keep making progress, nothing fails on the Pi while probing, data can be written,
        the clock is steady and synchronised, the power supply is steady (on a Raspberry Pi) and the disk isn't
        full. When it can't, the page says so, the internet status is shown as uncertain, and that time counts as
        unknown in the availability figures, never as up.</p>
      <p class="small muted">"Router said" is the ISP router's own status, read from its admin pages when the
        outage starts, every 30 s during it and every 5 minutes otherwise (only if a router capture is set up).
        For fibre: the GPON state (O5 = operational), whether the optical signal is present, the received optical
        power (Rx, to the whole dBm) when the router reports it, and whether the router has an internet address.
        Each line is one state, in order, with the time since the outage began
        from when it was first seen until the next state was (about 30 s precise).</p>
      <p class="small muted">"Quality between outages" uses only clean minutes: a full minute of probes, no outage of that
        target in it, and the monitor healthy. Short loss is a minute in which probes were lost but too few in a row to count
        as an outage: on two or more of the three internet hosts (one host alone is usually that host), or on ISP hop 1 only,
        which can also mean that router was slow to answer pings while the line was fine. "Short loss judged on" says how many of the
        period's minutes were clean on all three hosts. The figures are worked out every 5 minutes.</p>
      <p class="small muted">"Speed tests" (only if set up): an Ookla speed test over the monitor's cable, every 6 hours
        and by hand. It loads the line for about 20 seconds and is never started while the line is already down. An
        outage that overlaps a test is marked "during a speed test" but still counted: the test may have caused it. If the
        button is turned on, it starts at most one test every 15 minutes, counting the timer's.</p>
    </details>
  </div>

  <p class="muted small" id="footer"></p>
</main>
<script>
const fmtTime = s => s ? new Date(s).toLocaleString([], {day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit'}) : '';
function fmtDur(s) {
  s = Math.round(s); if (s < 60) return s + ' s';
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
  return h ? `${h} h ${m} min` : `${m} min ${r} s`;
}
// classes: per-column class names, e.g. ['nw', 'nw', 'num nw', '']
function row(cells, classes = []) {
  const tr = document.createElement('tr');
  cells.forEach((c, i) => { const td = document.createElement('td'); td.textContent = c ?? '';
    td.className = classes[i] || ''; tr.appendChild(td); });
  return tr;
}
function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

function drawChart(series) {
  const c = document.getElementById('chart'), dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth, h = c.clientHeight; c.width = w * dpr; c.height = h * dpr;
  const g = c.getContext('2d'); g.scale(dpr, dpr); g.clearRect(0, 0, w, h);
  const end = Date.now(), start = end - 24 * 3600e3, x = t => (t - start) / (end - start) * w;
  const lanes = [['gateway', '--gw', 'ISP router'], ['isp_hop1', '--hop', 'ISP hop 1'], ['internet', '--inet', 'Internet']];
  const lh = (h - 18) / 3;
  g.strokeStyle = css('--line'); g.fillStyle = css('--muted'); g.font = '11px system-ui';
  for (let hr = 0; hr <= 24; hr += 3) {   // hour grid
    const t = new Date(end - hr * 3600e3); t.setMinutes(0, 0, 0); const px = x(t.getTime());
    if (px < 0 || px > w - 34) continue;  // label would be cut off at the edge
    g.beginPath(); g.moveTo(px, 0); g.lineTo(px, h - 16); g.stroke();
    g.fillText(t.getHours().toString().padStart(2, '0') + ':00', px + 2, h - 4);
  }
  const bw = Math.max(1, w / 1440);
  lanes.forEach(([key, color, label], i) => {
    const top = i * lh;
    g.fillStyle = css('--muted'); g.fillText(label, 4, top + 12);
    g.strokeStyle = css('--line'); g.beginPath(); g.moveTo(0, top + lh - 1.5); g.lineTo(w, top + lh - 1.5); g.stroke();
    g.fillStyle = css(color);
    for (const p of series) {
      const v = p[key]; if (v == null || v === 0) continue;
      const bh = Math.max(2, v * (lh - 4)); g.fillRect(x(new Date(p.t).getTime()), top + lh - bh - 2, bw, bh);
    }
  });
}

async function refresh() {
  let d;
  try { d = await (await fetch('api/status', {cache: 'no-store'})).json(); }
  catch (e) { document.getElementById('meta').textContent = 'Cannot reach the monitor: ' + e; return; }

  document.getElementById('meta').textContent =
    `Monitoring since ${fmtTime(d.monitoring_since)} · router ${d.router || '?'} · last data ${fmtTime(d.last_data)} · updated ${fmtTime(d.now)}`;
  document.getElementById('footer').textContent = `linemon ${d.version || '?'}`;
  const b = document.getElementById('banner'), h = d.health;
  if (d.stale) { b.className = 'banner warn'; b.textContent = 'No new measurements for over 3 minutes: is the monitor running?'; }
  else if (h && h.reporting && h.state === 'unhealthy') {
    b.className = 'banner warn'; b.textContent = "Internet status uncertain: the monitor can't trust its own measurements right now";
  }
  else if (d.internet_down_since) { b.className = 'banner bad'; b.textContent = 'Internet DOWN since ' + fmtTime(d.internet_down_since); }
  else { b.className = 'banner ok'; b.textContent = 'Internet OK'; }

  const hb = document.getElementById('health-banner'), hc = document.getElementById('health-card');
  hb.hidden = true; hc.hidden = !h;
  if (h) {
    let text = '', cls = 'warn';
    if (h.state === 'stopped') text = 'linemon stopped at ' + fmtTime(h.time) + '.';
    else if (!h.reporting) text = 'The monitor is not reporting its health' + (h.time ? ' (last at ' + fmtTime(h.time) + ')' : '') + '.';
    else if (h.state === 'unhealthy') {
      cls = 'bad';
      text = 'Measurements may be unreliable since ' + fmtTime(h.unhealthy_since) + (h.reasons.length ? ': ' + h.reasons.join('; ') : '') + '.';
    } else if (h.state === 'degraded') {
      text = 'Worth a look: ' + h.signals.filter(x => x.state === 'degraded').map(x => x.name + (x.value ? ' (' + x.value + ')' : '')).join('; ') + '.';
    }
    if (text) { hb.hidden = false; hb.className = 'banner sub ' + cls; hb.textContent = text; }
    const pill = document.getElementById('health-pill');
    pill.textContent = h.reporting ? h.state : (h.state === 'stopped' ? 'stopped' : 'not reporting');
    pill.className = 'pill ' + (h.reporting && h.state === 'healthy' ? 'ok' : (h.state === 'unhealthy' ? 'bad' : 'warn'));
    document.getElementById('health-meta').textContent = h.time ? 'Last checked ' + fmtTime(h.time) + '.' : 'No readable health report.';
    const hs = document.createDocumentFragment();
    h.signals.forEach(x => {
      const tr = row([x.name, x.value], ['nw', '']);
      const dot = document.createElement('i'); dot.className = 'dot';
      dot.style.background = css(x.state === 'ok' ? '--ok' : (x.state === 'degraded' ? '--warn' : '--bad'));
      tr.firstChild.prepend(dot); hs.appendChild(tr);
    });
    document.getElementById('health-signals').replaceChildren(hs);
  }

  // Each section is built off-screen and swapped in whole, so a refresh never
  // empties the page for a moment (which made it jump when scrolled down).
  const s = d.internet;
  const st = document.createDocumentFragment();
  [['Last 24 h', s.last_24h], ['Downtime 24 h', fmtDur(s.downtime_24h_s)], ['Total', s.total], ['Total downtime', fmtDur(s.downtime_s)]]
    .forEach(([k, v]) => { const el = document.createElement('div'); el.innerHTML = '<b></b><span class="muted small"></span>';
      el.querySelector('b').textContent = v; el.querySelector('span').textContent = k; st.appendChild(el); });
  document.getElementById('stats').replaceChildren(st);

  const tg = document.createDocumentFragment();
  d.targets.forEach(t => {
    const el = document.createElement('div'); el.className = 'tile ' + (t.down_since ? 'bad' : '');
    el.innerHTML = '<b><i class="dot"></i><span></span></b><span class="small muted"></span>';
    el.querySelector('.dot').style.background = t.down_since ? css('--bad') : css('--ok');
    el.querySelector('b span').textContent = t.label;
    el.querySelector('.small').textContent = t.down_since ? 'down since ' + fmtTime(t.down_since)
      : `${t.outages} outages · ${fmtDur(t.downtime_s)}`;
    tg.appendChild(el);
  });
  const latest = d.speedtest_latest, lastTry = (d.speedtests || [])[0];
  if (latest || lastTry) {
    const el = document.createElement('div');
    const ageH = latest ? (new Date(d.now) - new Date(latest.start)) / 3600000 : null;
    const failed = lastTry && (lastTry.event === 'skipped' || lastTry.event === 'error');
    const stale = !latest || ageH > 7 || failed;
    el.className = 'tile' + (stale ? ' stale' : '');
    el.innerHTML = '<b><i class="dot"></i><span></span></b><span class="small muted"></span>';
    el.querySelector('.dot').style.background = stale ? css('--muted') : css('--ok');
    el.querySelector('b span').textContent = 'Speed test';
    const ago = ageH == null ? '' : ageH < 1 ? Math.round(ageH * 60) + ' min ago' : Math.round(ageH) + ' h ago';
    const small = el.querySelector('.small');
    small.textContent = (latest ? `${Math.round(latest.down_mbps)}↓ / ${Math.round(latest.up_mbps)}↑ Mbit/s · ${latest.ping_ms} ms · `
      + `${latest.loss_pct == null ? 'loss n/a' : latest.loss_pct + ' % loss'} · ${ago}` : 'no result yet')
      + (failed ? ' · last try ' + (lastTry.event === 'skipped' ? 'skipped: ' + lastTry.reason : lastTry.error) : '');
    if (latest && latest.url) { const a = document.createElement('a'); a.href = latest.url; a.rel = 'noopener noreferrer';
      a.target = '_blank'; a.textContent = ' ↗'; small.appendChild(a); }
    tg.appendChild(el);
  }
  document.getElementById('targets').replaceChildren(tg);

  const ob = document.createDocumentFragment();
  if (!s.outages.length) ob.appendChild(row(['No internet outages yet.']));
  s.outages.forEach(o => {
    const tr = row([fmtTime(o.start), o.ongoing ? 'ongoing' : fmtTime(o.end), fmtDur(o.duration_s),
      (o.ongoing ? 'in progress: ' + o.layer : o.layer) + (o.during ? ' (during the outage: ' + o.during + ')' : '')
        + (o.speedtest ? ' (during a speed test)' : ''),
      o.router], ['nw', 'nw', 'num nw', '', 'lines']);
    if (o.ongoing) tr.className = 'ongoing';
    ob.appendChild(tr);
  });

  const rc = document.getElementById('router-card');
  rc.hidden = !d.router_status;
  if (d.router_status) {
    const r = d.router_status, pill = document.getElementById('router-pill');
    pill.textContent = r.error ? 'capture failed' : (r.ok ? 'OK' : 'PROBLEM');
    pill.className = 'pill ' + (r.error ? 'warn' : (r.ok ? 'ok' : 'bad'));
    document.getElementById('router-summary').textContent = r.error || r.summary || '';
    document.getElementById('router-meta').textContent = `Last capture ${fmtTime(r.time)} (${r.reason})`;
    const sb = document.createDocumentFragment();
    if (!r.sessions.length) sb.appendChild(row(['No connection uptime reported yet.']));
    r.sessions.forEach(x => sb.appendChild(row([fmtTime(x.start), 'last seen ' + fmtTime(x.last_seen)], ['nw', 'muted'])));
    document.getElementById('sessions').replaceChildren(sb);
  }
  document.getElementById('outages').replaceChildren(ob);

  const q = d.quality, qc = document.getElementById('quality-card');
  qc.hidden = !q || !q.windows.some(w => w.minutes || w.layers.some(l => l.typical_ms != null));
  if (!qc.hidden) {
    const num = q.windows.map(() => 'num nw'), n = v => v.toLocaleString();
    const mins = v => v == null ? 'not measured' : v + (v === 1 ? ' minute' : ' minutes');
    const qh = document.createDocumentFragment(), qb = document.createDocumentFragment();
    ['', ...q.windows.map(w => 'Last ' + w.window)].forEach((t, i) => {
      const th = document.createElement('th'); th.textContent = t; if (i) th.className = 'num'; qh.appendChild(th); });
    q.windows[0].layers.forEach((l, i) => qb.appendChild(row([l.label, ...q.windows.map(w => w.layers[i]).map(x =>
      x.typical_ms == null ? 'not measured' : `${x.typical_ms.toFixed(1)} / ${x.slow_ms.toFixed(1)} ms`)], ['', ...num])));
    qb.appendChild(row(['Short loss, internet', ...q.windows.map(w => mins(w.loss_internet))], ['', ...num]));
    qb.appendChild(row(['Short loss, ISP hop 1 only', ...q.windows.map(w => mins(w.loss_hop_only))], ['', ...num]));
    qb.appendChild(row(['Short loss judged on', ...q.windows.map(w => `${n(w.minutes)} of ${n(w.of)} min`)], ['muted', ...num.map(c => c + ' muted')]));
    document.getElementById('quality-head').replaceChildren(qh);
    document.getElementById('quality').replaceChildren(qb);
    document.getElementById('quality-meta').textContent = 'Worked out at ' + fmtTime(q.time) + '.';
  }

  const sc = document.getElementById('speed-card'), tests = d.speedtests || [], btn = d.speedtest_button;
  sc.hidden = !tests.length && !btn;
  const runRow = document.getElementById('speed-run-row'), run = document.getElementById('speed-run');
  runRow.hidden = !btn;
  if (btn) {
    run.disabled = btn.requested || btn.running || !!btn.next_allowed;
    run.textContent = btn.running ? 'Running…' : btn.requested ? 'Starting…' : 'Run a speed test now';
    if (btn.next_allowed) document.getElementById('speed-run-msg').textContent = 'Next possible at ' + fmtTime(btn.next_allowed) + ' (at most one every 15 minutes).';
  }
  if (tests.length) {
    const ms = v => v == null ? '' : v + ' ms', mb = v => v == null ? '' : v + ' Mbit/s';
    const last = d.speedtest_latest;
    document.getElementById('speed-latest').textContent = last
      ? `Latest: ${mb(last.down_mbps)} down, ${mb(last.up_mbps)} up, ping ${ms(last.ping_ms)}, loss ${last.loss_pct == null ? 'not measured' : last.loss_pct + ' %'} (${fmtTime(last.start)})`
      : 'No completed test yet.';
    const tb = document.createDocumentFragment();
    tests.forEach(x => {
      const when = fmtTime(x.start) + (x.trigger === 'manual' ? ' (by hand)' : x.trigger === 'page' ? ' (from this page)' : '');
      let tr;
      if (x.event === 'result') {
        tr = row([when, mb(x.down_mbps), mb(x.up_mbps), ms(x.ping_ms), `${ms(x.loaded_down_ms)} / ${ms(x.loaded_up_ms)}`,
          ms(x.jitter_ms), x.loss_pct == null ? '' : x.loss_pct + ' %', x.server || '', ''],
          ['nw', 'num nw', 'num nw', 'num nw', 'num nw', 'num nw', 'num nw', '', '']);
        if (x.url) { const a = document.createElement('a'); a.href = x.url; a.rel = 'noopener noreferrer'; a.target = '_blank';
          a.textContent = 'speedtest.net'; tr.lastChild.appendChild(a); }
      } else {
        const what = {skipped: 'skipped: ' + x.reason, error: x.error, running: 'running…', abandoned: 'no result (interrupted)'}[x.event] || x.event;
        tr = row([when, what], ['nw', 'muted']); tr.lastChild.colSpan = 8;
      }
      tb.appendChild(tr);
    });
    document.getElementById('speedtests').replaceChildren(tb);
  }

  const eb = document.createDocumentFragment();
  d.events.forEach(e => {
    const dur = e.duration_s ? (e.ongoing ? 'ongoing ' : '') + fmtDur(e.duration_s) : '';
    const tr = row([fmtTime(e.time), e.target, e.event, dur, e.detail], ['nw', 'nw', '', 'num nw', '']);
    if (e.ongoing) tr.className = 'ongoing';
    eb.appendChild(tr);
  });
  document.getElementById('events').replaceChildren(eb);

  drawChart(d.series);
}
document.getElementById('speed-run').addEventListener('click', async ev => {
  ev.target.disabled = true;
  const msg = document.getElementById('speed-run-msg');
  try {
    const r = await fetch('api/speedtest', {method: 'POST', headers: {'X-Linemon': 'speedtest'}});
    msg.textContent = (await r.json()).message;
  } catch (e) { msg.textContent = 'Cannot reach the monitor.'; }
  refresh();
});
refresh(); setInterval(refresh, 10000); addEventListener('resize', refresh);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    data_dir = '/var/lib/linemon'

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/':
            self.send(200, 'text/html; charset=utf-8', PAGE.encode())
        elif path == '/api/status':
            try:
                self.send(200, 'application/json', status_body(self.data_dir))
            except FileNotFoundError:
                self.send(503, 'application/json', json.dumps({'error': 'no data yet'}).encode())
            except Exception:
                # The page has no login: exception text (paths, data) goes to the journal only.
                traceback.print_exc()
                self.send(500, 'application/json',
                          json.dumps({'error': 'status unavailable; see journalctl -u linemon-web'}).encode())
        else:
            self.send(404, 'text/plain', b'Not found')

    def do_POST(self):
        if self.path.split('?')[0] != '/api/speedtest':
            return self.send(404, 'text/plain', b'Not found')
        # Only the page's own script: another site can't add this header without a CORS preflight, which
        # this server never answers, and a browser that sends Origin must be on this host.
        origin = self.headers.get('Origin')
        if self.headers.get('X-Linemon') != 'speedtest' or (origin and origin.split('//')[-1] != self.headers.get('Host')):
            return self.send(403, 'application/json', json.dumps({'message': 'Not allowed.'}).encode())
        code, message = request_speedtest(self.data_dir)
        _cache['key'] = None  # the next /api/status shows the request
        self.send(code, 'application/json', json.dumps({'message': message}).encode())

    def send(self, code, ctype, body):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep the journal quiet


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--data', default='/var/lib/linemon')
    p.add_argument('--port', type=int, default=8080)
    args = p.parse_args()
    Handler.data_dir = args.data
    ThreadingHTTPServer(('0.0.0.0', args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
