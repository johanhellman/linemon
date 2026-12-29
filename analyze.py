#!/usr/bin/env python3
"""Summarise linemon outages and compare them with a UniFi (UDM) support export.

  analyze.py DATA_DIR                       summary of what the monitor saw
  analyze.py DATA_DIR --udm EXPORT_DIR ...  also match against the UDM's WAN log
  analyze.py DATA_DIR --csv out.csv         write the internet outages as CSV

An internet outage is a period where all of 1.1.1.1, 8.8.8.8 and 9.9.9.9 were
down at once. Each one is classified by the first layer that also failed:
link (cable), gateway (ISP router), isp_hop1, isp_hop2, or beyond.

Availability, MTBF and MTTR are worked out over the time the monitor was actually
observing (default: this month); time it wasn't running is reported as unknown.

If the monitor runs with a router capture hook, each outage also gets what the
router itself reported during it, and the router's reported connection uptime
shows every time its internet session was (re)established.
"""
import argparse
import bisect
import csv
import datetime as dt
import functools
import io
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import threading
from collections import defaultdict

INTERNET_HOSTS = ['1.1.1.1', '8.8.8.8', '9.9.9.9']
LAYERS = [
    ('link', 'monitor cable/port down'),
    ('gateway', 'ISP router not responding'),
    ('isp_hop1', 'first ISP hop unreachable (access network)'),
    ('isp_hop2', 'second ISP hop unreachable'),
]
UDM_RE = re.compile(r'^(\S+) .*wan-failover-group-base: wf-group-1-single is (up|down)')


def parse_time(s):
    return dt.datetime.fromisoformat(s)


@functools.lru_cache(maxsize=None)
def version(directory=os.path.dirname(os.path.abspath(__file__))):
    """The linemon version that is running, as evidence states it: `git describe` in a checkout, or
    the VERSION file that install.sh writes next to the installed scripts (e.g. 0.1.0, or
    0.1.0-3-gabc1234 for an install between releases). Never guessed: 'unknown' if neither is there."""
    text = ''
    if os.path.isdir(os.path.join(directory, '.git')):
        try:
            text = subprocess.run(['git', '-C', directory, 'describe', '--tags', '--always', '--dirty'],
                                  capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not text:
        try:
            with open(os.path.join(directory, 'VERSION')) as f:
                text = f.read().strip()
        except OSError:
            pass
    text = re.sub(r'[^A-Za-z0-9.+-]', '', text.removeprefix('v'))[:40]  # shown on a page with no login
    return text or 'unknown'


def fmt_dur(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f'{seconds} s'
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f'{h} h {m} min {s} s' if h else f'{m} min {s} s'


_captures_cache = {}  # path -> {'ino', 'offset', 'items'}; guarded by _captures_lock
_captures_lock = threading.Lock()


# A capture's `error` and `summary` reach the page, which has no login, and the CSV. Hooks are asked
# for short fixed messages (docs/checks.md#the-hook-contract), but one may not follow that and lines
# written before #75 don't, so everything read from captures.jsonl is cut back to a plain message.
# The full text stays in captures.jsonl and the journal for the owner.
CAPTURE_FAILED = 'capture failed; see journalctl -u linemon'
PLAIN_MESSAGE = re.compile(r"[\w ,.;:()'?+-]{1,100}")
SUMMARY_MAX = 200


def plain_error(text):
    """A capture error as it may be shown: the part before the first ': ' or '. ', if that is a
    short plain message (e.g. 'router not reachable: <urlopen error ...>' -> 'router not reachable');
    else None."""
    if not isinstance(text, str):
        return None
    text = re.split(r': |\. ', text, maxsplit=1)[0].strip()
    return text if PLAIN_MESSAGE.fullmatch(text) else None


def plain_summary(text):
    """A capture summary as it may be shown: one line of text, cut to SUMMARY_MAX; else None."""
    if not isinstance(text, str):
        return None
    text = ' '.join(text.split())
    return (text if len(text) <= SUMMARY_MAX else text[:SUMMARY_MAX - 1] + '\u2026') or None


def _parse_captures(data):
    captures = []
    for line in data.splitlines():
        try:
            c = json.loads(line)
            c['time'] = parse_time(c['time'])
            if 'error' in c:
                c['error'] = plain_error(c['error']) or CAPTURE_FAILED
            if 'summary' in c:
                c['summary'] = plain_summary(c['summary'])
            captures.append(c)
        except (ValueError, KeyError, TypeError):
            continue  # e.g. a line cut short by a power cut
    return captures


def load_captures(data_dir):
    """Router captures from captures.jsonl, oldest first, with 'time' parsed.

    The web page asks every few seconds and the file only grows at the end, so the
    parsed captures are kept and only the new complete lines are parsed. The file is
    expected to be appended to or replaced by a new file (as trim.py does); the cache is
    dropped if it is replaced or gets shorter. Rewriting it in place at the same size
    isn't noticed. The result is a copy of the list; don't modify the capture dicts in it.
    """
    path = os.path.join(data_dir, 'captures.jsonl')
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return []
    with _captures_lock:
        entry = _captures_cache.get(path)
        if entry is None or entry['ino'] != st.st_ino or st.st_size < entry['offset']:
            entry = _captures_cache[path] = {'ino': st.st_ino, 'offset': 0, 'items': []}
        if st.st_size > entry['offset']:
            with open(path, 'rb') as f:
                f.seek(entry['offset'])
                data = f.read(st.st_size - entry['offset'])
            whole = data[:data.rfind(b'\n') + 1]  # a line still being written waits for its newline
            new = _parse_captures(whole.decode(errors='replace'))
            items = entry['items']
            out_of_order = bool(new and items and min(c['time'] for c in new) < items[-1]['time'])
            items.extend(new)
            if out_of_order or any(a['time'] > b['time'] for a, b in zip(new, new[1:])):
                items.sort(key=lambda c: c['time'])
            entry['offset'] += len(whole)
        return list(entry['items'])


def captures_since(captures, since):
    """The captures at or after `since`, from a list sorted by time."""
    return captures[bisect.bisect_left(captures, since, key=lambda c: c['time']):]


# Speed tests (speedtest.py, an optional extra). A test loads the line for about 20 seconds, so
# outages and loss during one may be the test's own doing: they are flagged, never hidden.
SPEEDTESTS = 'speedtests.jsonl'
SPEEDTEST_MAX_S = 150  # the longest a test can hold the line: speedtest.py abandons it 30 s before
SPEEDTEST_SLACK_S = 5  # probes are timed from their first failure, so allow a little either side
SPEEDTEST_URL = re.compile(r'^https://www\.speedtest\.net/result/c/[0-9a-f-]{36}$')
SPEEDTEST_PLAIN = re.compile(r"^[\w .,()'&-]{1,80}$")
SPEEDTEST_REASONS = ('monitor not reporting', 'monitor cable down', 'ISP router not responding', 'internet down')
SPEEDTEST_ERRORS = ('speed test failed', 'speed test timed out', 'unexpected reply')
SPEEDTEST_GAP_S = 15 * 60  # the page's button may start a test at most this often
SPEEDTEST_NUMBERS = ('down_mbps', 'up_mbps', 'ping_ms', 'jitter_ms', 'loaded_down_ms', 'loaded_up_ms', 'loss_pct')


def load_speedtests(data_dir, now=None):
    """Speed tests from speedtests.jsonl, oldest first: {'start', 'end', 'event', 'trigger', ...}.

    'event' is 'result' (with the figures), 'error', 'skipped' (no test was run; start == end),
    'running', or 'abandoned' (a start with no end, e.g. a power cut: its window is the longest a
    test can take). Only known fields and plain values are kept, so the page can show them as they are.
    """
    now = now or dt.datetime.now().astimezone()
    try:
        with open(os.path.join(data_dir, SPEEDTESTS), errors='replace') as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    started, tests = {}, []
    for line in lines:
        try:
            r = json.loads(line)
            t, event = parse_time(r['time']), r['event']
            trigger = r.get('trigger') if r.get('trigger') in ('manual', 'timer', 'page') else 'manual'
            if event == 'start':
                started[r['time']] = {'start': t, 'end': None, 'event': 'running', 'trigger': trigger}
            elif event == 'skipped':
                reason = r.get('reason') if r.get('reason') in SPEEDTEST_REASONS else 'unknown'
                tests.append({'start': t, 'end': t, 'event': 'skipped', 'trigger': trigger, 'reason': reason})
            elif event in ('result', 'error'):
                test = started.pop(r['start'], None) or {'start': parse_time(r['start']), 'trigger': trigger}
                test.update(end=t, event=event)
                if event == 'error':
                    test['error'] = r.get('error') if r.get('error') in SPEEDTEST_ERRORS else 'speed test failed'
                else:
                    for k in SPEEDTEST_NUMBERS:
                        v = r.get(k)
                        test[k] = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
                    test['server_id'] = r['server_id'] if isinstance(r.get('server_id'), int) else None
                    test['server'] = r['server'] if isinstance(r.get('server'), str) and SPEEDTEST_PLAIN.match(r['server']) else None
                    test['url'] = r['url'] if isinstance(r.get('url'), str) and SPEEDTEST_URL.match(r['url']) else None
                tests.append(test)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # e.g. a line cut short by a power cut
    for test in started.values():
        if (now - test['start']).total_seconds() > SPEEDTEST_MAX_S:
            test.update(event='abandoned', end=test['start'] + dt.timedelta(seconds=SPEEDTEST_MAX_S))
        tests.append(test)
    return sorted(tests, key=lambda x: x['start'])


def speedtest_last_start(tests):
    """When the latest test that actually loaded the line started (not skipped ones), or None."""
    return next((t['start'] for t in reversed(tests) if t['event'] != 'skipped'), None)


def speedtest_during(tests, start, end):
    """The speed tests (not skipped ones) that overlap [start, end]; end None means still going."""
    slack = dt.timedelta(seconds=SPEEDTEST_SLACK_S)
    return [t for t in tests if t['event'] != 'skipped'
            and (end is None or t['start'] <= end + slack)
            and (t['end'] is None or start <= t['end'] + slack)]


def session_starts(captures, tolerance=30):
    """When the router's internet session (re)started, from its reported uptime.

    Every capture with uptime_s dates the current session's start (capture time
    minus uptime). Starts within `tolerance` seconds are the same session.
    """
    sessions = []
    for c in captures:
        if c.get('uptime_s') is None:
            continue
        start = c['time'] - dt.timedelta(seconds=c['uptime_s'])
        if sessions and abs((start - sessions[-1]['start']).total_seconds()) <= tolerance:
            sessions[-1]['last_seen'] = c['time']
        else:
            sessions.append({'start': start, 'first_seen': c['time'], 'last_seen': c['time']})
    return sessions


def _offset(seconds):
    """Time since an outage began: '0:05', '12:20', '1:02:03'."""
    m, s = divmod(max(0, int(round(seconds))), 60)
    h, m = divmod(m, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def router_states(captures, start, end, slack=5):
    """What the router reported during an outage (`captures` sorted by time), as a timeline:
    [(summary, first seen, until)]. A state is taken to last until the next one was first seen (or
    the outage ended), so the times are as precise as the captures, about 30 s apart. Failed
    captures say nothing about the state and are left out. Also returns the errors of the failed
    captures, for when there is no state at all."""
    lo, hi = start - dt.timedelta(seconds=slack), end + dt.timedelta(seconds=slack)
    first = bisect.bisect_left(captures, lo, key=lambda c: c['time'])
    last = bisect.bisect_right(captures, hi, key=lambda c: c['time'])
    found = [c for c in captures[first:last] if c.get('reason') in ('outage-start', 'outage-ongoing')]
    runs = []  # [summary, first seen]
    for c in found:
        if c.get('summary') and (not runs or runs[-1][0] != c['summary']):
            runs.append([c['summary'], min(max(c['time'], start), end)])  # captures in the slack count at the edges
    states = [(summary, seen, runs[i + 1][1] if i + 1 < len(runs) else end) for i, (summary, seen) in enumerate(runs)]
    errors = list(dict.fromkeys(c['error'] for c in found if c.get('error')))
    return states, errors


def router_during(captures, start, end, slack=5, sep='\n'):
    """router_states() as text: one line per state with the time since the outage began, e.g.
    '0:05–40:10 fibre O2 standby · no LOS · no IP', or the failures if no capture succeeded."""
    states, errors = router_states(captures, start, end, slack)
    if not states:
        return sep.join(f'capture failed: {e}' for e in errors)
    return sep.join(f'{_offset((seen - start).total_seconds())}–{_offset((until - start).total_seconds())} {summary}'
                    for summary, seen, until in states)


MINUTE_FIELDS = ['minute', 'target', 'sent', 'lost', 'rtt_avg_ms', 'rtt_max_ms']
TAIL_BYTES = 4096


def last_minute_end(data_dir):
    """End of the most recent minute in minute.csv, or None. Reads only the end of the file."""
    try:
        with open(os.path.join(data_dir, 'minute.csv'), 'rb') as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - TAIL_BYTES))
            lines = f.read().decode(errors='replace').splitlines()
    except FileNotFoundError:
        return None
    # The very last line can be cut short by a power cut: fall back to the one before.
    for line in reversed(lines):
        try:
            return parse_time(line.split(',', 1)[0]) + dt.timedelta(minutes=1)
        except ValueError:
            continue  # the header, a partial line, or a line cut short
    return None


def _minute_offset(f, size, t, window=8192):
    """A byte offset in minute.csv, at the start of a line, from which reading forward
    reaches every row at or after `t`.

    The file only grows at the end, so its rows are in time order and a bisection finds
    the place. It compares parsed times, not text: the UTC offset changes at daylight
    saving time, so local ISO strings don't sort by instant across the change.
    """
    lo, hi = 0, size
    while hi - lo > window:
        mid = (lo + hi) // 2
        f.seek(mid)
        f.readline()  # we probably landed inside a line: skip the rest of it
        try:
            row_time = parse_time(f.readline().decode(errors='replace').split(',', 1)[0])
        except ValueError:
            hi = mid  # unreadable (e.g. cut short): look earlier
            continue
        if row_time < t:
            lo = mid
        else:
            hi = mid
    if lo:
        f.seek(lo)
        f.readline()
        return f.tell()
    return 0


def minute_rows(data_dir, since):
    """Rows of minute.csv at or after `since`, as dicts, without reading the whole file."""
    try:
        f = open(os.path.join(data_dir, 'minute.csv'), 'rb')
    except FileNotFoundError:
        return
    with f:
        size = f.seek(0, os.SEEK_END)
        f.seek(_minute_offset(f, size, since))
        text = io.TextIOWrapper(f, newline='', errors='replace')
        last, wanted = None, False
        for row in csv.reader(text):  # not DictReader: the page reads a day of rows for every refresh
            if len(row) != len(MINUTE_FIELDS):
                continue  # a line cut short
            if row[0] != last:  # a minute's rows come together: parse its time once
                last = row[0]
                try:
                    wanted = parse_time(last) >= since
                except ValueError:
                    wanted = False  # the header
            if wanted:
                yield dict(zip(MINUTE_FIELDS, row))
        text.detach()  # f is closed by the with


def last_minute_before(data_dir, t):
    """Start of the last minute in minute.csv that began before `t`, or None."""
    try:
        f = open(os.path.join(data_dir, 'minute.csv'), 'rb')
    except FileNotFoundError:
        return None
    last = None
    with f:
        size = f.seek(0, os.SEEK_END)
        f.seek(_minute_offset(f, size, t))
        text = io.TextIOWrapper(f, newline='', errors='replace')
        for row in csv.DictReader(text, fieldnames=MINUTE_FIELDS):
            try:
                minute = parse_time(row['minute'])
            except (ValueError, TypeError):
                continue  # the header, or a line cut short
            if minute >= t:
                break
            last = minute
        text.detach()
    return last


def crash_end(data_dir, started, last_seen, restart):
    """When a run that ended in a restart with no 'stop' row (a crash or power cut) was last
    known to be running: its latest event or minute row, never before it started or
    after the restart. The time in between is not monitored, so it is not up.

    A running monitor writes a minute's row only once that minute is over, so a row whose minute
    hasn't ended by the restart was written by the next run, not this one."""
    minute = last_minute_before(data_dir, restart - dt.timedelta(minutes=1))
    evidence = [last_seen or started]
    if minute:
        evidence.append(minute + dt.timedelta(minutes=1))
    return max(started, min(restart, max(evidence)))


def clock_jump(row):
    """Seconds a monitor,clock row says the clock stepped (+ forward), or 0 if it can't be read."""
    found = re.search(r'stepped by ([+-]?\d+) s', row.get('detail') or '')
    return int(found.group(1)) if found else 0


def readable_event(row):
    """False for a line cut short by a power cut, which has no usable time or event."""
    try:
        parse_time(row['time'])
    except (ValueError, TypeError):
        return False
    return bool(row['target'] and row['event'])


_events_cache = {}  # path -> (file identity, rows); guarded by _events_lock
_events_lock = threading.Lock()


def load_events(data_dir):
    """events.csv's readable rows in time order.

    The page asks every few seconds and calls this more than once per request, so the parsed rows
    are kept until the file changes (identity, size or modification time). The result is a copy of
    the list; don't modify the row dicts in it.
    """
    path = os.path.join(data_dir, 'events.csv')
    st = os.stat(path)
    ident = (st.st_ino, st.st_size, st.st_mtime_ns)
    with _events_lock:
        cached = _events_cache.get(path)
        if cached and cached[0] == ident:
            return list(cached[1])
    with open(path, newline='') as f:
        rows = [r for r in csv.DictReader(f) if readable_event(r)]
    rows.sort(key=lambda r: parse_time(r['time']))
    with _events_lock:
        _events_cache[path] = (ident, rows)
    return list(rows)


def gateways(rows):
    """(row, router address) for each 'monitor' event that names the router it found."""
    for r in rows:
        if r['target'] != 'monitor':
            continue
        if r['event'] == 'start':
            found = re.search(r'\bgateway=(\S+)', r['detail'])
            if found and found.group(1) != 'None':
                yield r, found.group(1)
        elif r['event'] == 'gateway':
            yield r, r['detail'].rpartition(' -> ')[2]


def router_change(rows):
    """The last 'monitor,gateway' event that moved to a different router, or None.

    A monitor that starts before the network is up (e.g. right after the Pi reboots) logs
    'None -> 192.168.1.1' once it finds the router; that is the same router as before, not a move.
    """
    known, change = None, None
    for r, gateway in gateways(rows):
        if r['event'] == 'gateway' and known is not None and gateway != known:
            change = r
        known = gateway
    return change


def current_router(rows):
    """The address of the router the monitor last found, or None if it never found one."""
    found = [gateway for _, gateway in gateways(rows) if gateway != 'None']
    return found[-1] if found else None


TRIM_NOTE = re.compile(r'(?:; )?began (\S+) before the trim(, behind the previous router)?')


def trimmed_start(row):
    """When an outage that trim.py opened again at its cut-off really began, or None."""
    found = TRIM_NOTE.search(row.get('detail') or '')
    try:
        return parse_time(found.group(1)) if found else None
    except ValueError:
        return None


def load_outages(data_dir, include_all=False):
    """Return ({target: [(start, end, truncated)]}, monitoring periods).

    Besides the probe targets, 'unhealthy' holds the periods the monitor said it couldn't trust its
    own measurements (monitor,unhealthy ... monitor,healthy); an open one ends where the run ended.

    Unless include_all is set, only data since the last router change counts:
    anything before was measured somewhere else (e.g. behind the UDM during install).
    """
    rows = load_events(data_dir)
    change = router_change(rows)
    if change and not include_all:
        rows = [dict(change, event='start')] + rows[rows.index(change) + 1:]
    outages = defaultdict(list)
    open_down = {}
    periods, started, last_seen = [], None, None
    for r in rows:
        t, target, kind = parse_time(r['time']), r['target'], r['event']
        if target == 'monitor':
            if kind == 'unhealthy':  # the monitor couldn't trust its own measurements: tracked like an outage
                open_down['unhealthy'] = min(t, trimmed_start(r) or t)
                last_seen = t
                continue
            if kind == 'healthy':
                if 'unhealthy' in open_down:
                    outages['unhealthy'].append((open_down.pop('unhealthy'), t, False))
                last_seen = t
                continue
            if kind == 'clock':
                # The clock stepped forward (NTP setting a Pi's clock after boot): rows before this were
                # stamped with the old time. An outage open across the step is split there, so it isn't
                # stretched by the jump, and the time the step skipped is unknown. A backward step isn't
                # split: rows are in time order here, so its row can land inside an outage already over.
                jump = clock_jump(r)
                if jump > 0:
                    before = t - dt.timedelta(seconds=jump)
                    for tgt in [k for k in open_down if k != 'unhealthy']:
                        outages[tgt].append((open_down[tgt], max(open_down[tgt], before), True))
                        open_down[tgt] = t
                    if 'unhealthy' not in open_down:
                        outages['unhealthy'].append((before, t, False))
                last_seen = t
                continue
            if kind not in ('start', 'stop'):
                last_seen = t
                continue
            # A start with no 'stop' before it means the run crashed or lost power: it ended
            # when it was last seen, not when the monitor came back.
            run_end = crash_end(data_dir, started, last_seen, t) if kind == 'start' and started else t
            # a restart ends every outage that was still open
            for tgt, start in open_down.items():
                outages[tgt].append((start, run_end, True))
            open_down.clear()
            if kind == 'start':
                if started:
                    periods.append((started, run_end))
                started = t
            elif started:
                periods.append((started, run_end))
                started = None
        elif kind == 'down':
            # trim.py opens an outage again at its cut-off and notes when it really began: start it
            # there, so it is still counted in the period it began in. Time before the cut-off is
            # outside every monitoring period: availability clips it, and the summary totals count
            # only the time since the monitoring began. One that began behind an
            # earlier router is left out, as it would be untrimmed, unless all data is asked for.
            if not include_all and 'behind the previous router' in (r.get('detail') or ''):
                last_seen = t
                continue
            open_down[target] = min(t, trimmed_start(r) or t)
        elif kind == 'up' and target in open_down:
            outages[target].append((open_down.pop(target), t, False))
        last_seen = t
    # While the line is stable no events are written, so the latest per-minute
    # measurement is the best evidence of how long the monitor has been running.
    end = parse_time(rows[-1]['time']) if rows else None
    last_minute = last_minute_end(data_dir)
    if end and last_minute and last_minute > end:
        end = last_minute
    for tgt, start in open_down.items():
        outages[tgt].append((start, None, True))  # still down at end of data
    if started:
        periods.append((started, end))
    return outages, periods


def intersect_all(interval_lists, open_end=None):
    """Periods where every list has an interval covering the time: [(start, end, ongoing)].

    Intervals still open (end None) run until `open_end`, e.g. the end of the data
    or now; a period where every list is still open is returned as ongoing, with
    `open_end` as its provisional end. Without `open_end`, open intervals are skipped.
    """
    points = []
    for intervals in interval_lists:
        for s, e, _ in intervals:
            if e is None:
                if open_end is None or open_end <= s:
                    continue
                e = open_end
            points.append((s, 1))
            points.append((e, -1))
    points.sort(key=lambda p: (p[0], p[1]))
    need, level, start, result = len(interval_lists), 0, None, []
    for t, d in points:
        level += d
        if level == need and start is None:
            start = t
        elif level < need and start is not None:
            if t > start:
                result.append((start, t))
            start = None

    def still_open(s):
        return all(any(e is None and st <= s for st, e, _ in intervals) for intervals in interval_lists)
    return [(s, e, open_end is not None and e == open_end and still_open(s)) for s, e in result]


def overlaps(a_start, a_end, b_start, b_end, tolerance=0):
    tol = dt.timedelta(seconds=tolerance)
    return a_start <= b_end + tol and b_start <= a_end + tol


RATE_LIMITED = ('isp_hop1', 'isp_hop2')
HOP_SHARE = 0.5  # of an outage a hop must be down to be blamed for it
START_TOLERANCE_S = 5  # targets aren't probed in the same instant; each is timed from its first failed probe
DURING_LABELS = {'link': 'cable link down', 'gateway': 'ISP router not responding'}


FAR_FUTURE = dt.datetime.max.replace(tzinfo=dt.timezone.utc)


def _overlapping(items, lo, hi):
    """One target's outages [(start, end, truncated)] that overlap [lo, hi], as (start, end or hi).

    Found by bisection, not by a scan: classify() runs once per internet outage, and a hop can have
    thousands of short outages (4,700 on one line in five days), which made the page take seconds.
    A target's outages follow one another, in time order and never overlapping (see load_outages),
    so both their starts and their ends are sorted.
    """
    i = bisect.bisect_left(items, lo, key=lambda x: x[1] or FAR_FUTURE)  # first that hasn't ended before lo
    j = bisect.bisect_right(items, hi, key=lambda x: x[0])                # last that started by hi
    return [(s, e or hi) for s, e, _ in items[i:j]]


def _started_by(intervals, start, end):
    """Intervals that overlap the outage and began no later than START_TOLERANCE_S after it."""
    latest = start + dt.timedelta(seconds=START_TOLERANCE_S)
    return [(s, e) for s, e in intervals if overlaps(start, end, s, e) and s <= latest]


def classify(start, end, outages):
    """The layer an internet outage is blamed on: the first in LAYERS that was down when it began.

    The cable and the ISP router answer ordinary probes, so either is blamed if it was already down
    when the outage began (within START_TOLERANCE_S). If one goes down later, the outage had already
    started for another reason: on 06/10/2026 a 14-minute outage was blamed on the cable because the
    router was restarted near its end. Such later events are listed by during() instead.

    The two ISP hops are blamed only if they were down for at least HOP_SHARE of the outage. A hop that
    doesn't answer ordinary pings reliably is probed with TTL-limited pings, which routers often
    rate-limit, so it can blip for a few seconds on its own (on a real line, hundreds of times a day).
    """
    length = (end - start).total_seconds()
    for target, label in LAYERS:
        intervals = _overlapping(outages.get(target, []), start, end)
        if target in RATE_LIMITED:
            if length > 0 and _total(_clip(intervals, start, end)) >= HOP_SHARE * length:
                return label
        elif _started_by(intervals, start, end):
            return label
    return 'beyond the ISP hops (router and first hops answered)'


def during(start, end, outages):
    """Cable and ISP router outages that began during an internet outage, after it had started.

    Only what was measured: a restart, a power cut and a crash look the same, so no cause is given.
    Returns [(label, start, end or None if still down)], in time order.
    """
    latest = start + dt.timedelta(seconds=START_TOLERANCE_S)
    found = []
    for target, label in DURING_LABELS.items():
        items = outages.get(target, [])  # in time order (see _overlapping), so bisect on the starts
        i = bisect.bisect_right(items, latest, key=lambda x: x[0])
        j = bisect.bisect_right(items, end, key=lambda x: x[0])
        found += [(label, s, e) for s, e, _ in items[i:j]]
    return sorted(found, key=lambda x: x[1])


def describe_during(events):
    """during() as one line, e.g. 'ISP router not responding 08:11:50-08:12:57'."""
    return '; '.join(f"{label} {s:%H:%M:%S}-{f'{e:%H:%M:%S}' if e else 'still down'}" for label, s, e in events)


def load_udm(paths, window_start, window_end):
    events = set()
    for path in paths:
        files = [path] if os.path.isfile(path) else [
            os.path.join(d, f) for d, _, fs in os.walk(path) for f in fs if re.fullmatch(r'messages(\.\d+)?(\.zst)?', f)]
        for fp in files:
            if fp.endswith('.zst'):
                if not shutil.which('zstd'):
                    continue
                text = subprocess.run(['zstd', '-dc', fp], capture_output=True, text=True, errors='ignore').stdout
            else:
                with open(fp, errors='ignore') as f:
                    text = f.read()
            for line in text.splitlines():
                m = UDM_RE.match(line)
                if m:
                    events.add((parse_time(m.group(1)), m.group(2)))
    events = sorted(events)
    result = []
    for (t1, k1), (t2, k2) in zip(events, events[1:]):
        if k1 == 'down' and k2 == 'up' and window_start <= t1 <= window_end:
            result.append((t1, t2))
    return result


# ---- availability, MTBF and MTTR (definitions: docs/checks.md#availability-mtbf-and-mttr) ----

LOW_CONFIDENCE = 0.01  # more than this share of the period unknown


def _clip(intervals, lo, hi):
    return [(max(s, lo), min(e, hi)) for s, e in intervals if min(e, hi) > max(s, lo)]


def _total(intervals):
    return sum((e - s).total_seconds() for s, e in intervals)


def _subtract(intervals, cuts):
    """`intervals` with the time covered by `cuts` taken out."""
    out = []
    for s, e in intervals:
        parts = [(s, e)]
        for cs, ce in cuts:
            nxt = []
            for ps, pe in parts:
                if ce <= ps or cs >= pe:
                    nxt.append((ps, pe))
                    continue
                if cs > ps:
                    nxt.append((ps, cs))
                if ce < pe:
                    nxt.append((ce, pe))
            parts = nxt
        out += parts
    return out


def _intersect(a, b):
    out = []
    for s1, e1 in a:
        for s2, e2 in b:
            s, e = max(s1, s2), min(e1, e2)
            if e > s:
                out.append((s, e))
    return out


def monitored_minutes(data_dir, lo, hi):
    """The time in [lo, hi) the monitor was running, as intervals: the minutes that have a
    'link' row in minute.csv (written for every minute the monitor ran, whether the cable
    was up or not). None if there is no minute.csv to go by."""
    try:
        f = open(os.path.join(data_dir, 'minute.csv'), 'rb')
    except FileNotFoundError:
        return None
    minutes = []
    with f:
        size = f.seek(0, os.SEEK_END)
        f.seek(_minute_offset(f, size, lo - dt.timedelta(minutes=1)))
        for raw in f:
            parts = raw.split(b',', 2)
            if len(parts) < 3 or parts[1] != b'link':
                continue
            try:
                minute = parse_time(parts[0].decode(errors='replace'))
            except ValueError:
                continue  # the header, or a line cut short
            if minute >= hi:
                break
            minutes.append(minute)
    intervals = []
    for minute in sorted(set(minutes)):
        end = minute + dt.timedelta(minutes=1)
        if intervals and intervals[-1][1] == minute:
            intervals[-1] = (intervals[-1][0], end)
        else:
            intervals.append((minute, end))
    return _clip(intervals, lo, hi)


def availability(data_dir, lo, hi, now, include_all=False):
    """Availability, MTBF and MTTR of the internet for [lo, hi), over observed time only.

    Observed time is when the monitor was running and its own cable was up; the rest of
    the period is unknown, never counted as up. An internet outage is all three hosts
    down at once. Returns None if there is no monitoring data.
    """
    outages, periods = load_outages(data_dir, include_all)
    if not periods:
        return None
    data_end = periods[-1][1]
    hi = min(hi, now)
    if hi <= lo:
        return None
    open_end = min(hi, data_end)  # what is down at the end of the data is counted up to there
    # The runs in events.csv are exact to the second; minute.csv shows which minutes really have data.
    # A minute row alone would count the whole minute in which the monitor stopped or came back.
    runs = _clip([(s, e or data_end) for s, e in periods], lo, hi)
    minutes = monitored_minutes(data_dir, lo, hi)
    monitored = runs if minutes is None else _intersect(minutes, runs)
    link_down = [(s, e or open_end) for s, e, _ in outages.get('link', [])]
    unhealthy = [(s, e or open_end) for s, e, _ in outages.get('unhealthy', [])]
    # when the cable was down, or the monitor said it couldn't trust itself, nothing it measured counts
    cuts = link_down + unhealthy
    observed = _subtract(monitored, cuts)

    # Time before the first monitoring began isn't "the monitor was down": it is reported apart and not counted.
    begun = max(lo, periods[0][0])
    before = max(0.0, (min(hi, begun) - lo).total_seconds())
    period = max(0.0, (hi - begun).total_seconds())
    downtime, completed, count, ongoing, unreliable, unreliable_s = 0.0, [], 0, 0, 0, 0.0
    for s, e, is_ongoing in intersect_all([outages.get(h, []) for h in INTERNET_HOSTS], open_end=open_end):
        pieces = _subtract([(s, e)], cuts)
        inside = _total(_intersect(_clip([(s, e)], lo, hi), _intersect(monitored, unhealthy)))
        if inside:  # measured, but while the monitor couldn't trust itself: reported apart, not counted
            unreliable += 1  # unlike MTTR and MTBF, this counts what was affected during the period
            unreliable_s += inside
        downtime += _total(_intersect(_clip(pieces, lo, hi), observed))
        if lo <= s < hi and pieces:  # an outage belongs to the period it started in
            count += 1
            if is_ongoing:
                ongoing += 1
            else:
                completed.append(_total(pieces))
    seen = _total(observed)
    up = seen - downtime
    result = {
        'from': lo, 'to': hi, 'period_s': period, 'before_s': before, 'monitored_s': _total(monitored), 'observed_s': seen,
        'unknown_s': period - seen, 'downtime_s': downtime, 'outages': count, 'ongoing': ongoing,
        'unhealthy_s': _total(_subtract(_intersect(monitored, unhealthy), link_down)),
        'unreliable_outages': unreliable, 'unreliable_s': unreliable_s,
        'completed': len(completed),
        'availability': up / seen if seen else None,
        'mttr_s': sum(completed) / len(completed) if completed else None,
        'mtbf_s': up / count if count else None,
    }
    result['low_confidence'] = period > 0 and (period - seen) / period > LOW_CONFIDENCE
    return result


# ---- line quality between outages (definitions: docs/checks.md#quality-between-outages) ----

QUALITY_LAYERS = ['gateway', 'isp_hop1', '1.1.1.1']
QUALITY_WINDOWS = [('24 h', dt.timedelta(hours=24)), ('7 days', dt.timedelta(days=7))]
FULL_MINUTE = 55  # probes: fewer means the monitor started, stopped or stalled in that minute


def _busy_minutes(intervals, lo, hi):
    """The minutes (numbered from the epoch) that any of the intervals touches within [lo, hi)."""
    busy = set()
    for s, e, _ in intervals:
        s, e = max(s, lo), min(e or hi, hi)
        if s < e:
            busy.update(range(int(s.timestamp() // 60), math.ceil(e.timestamp() / 60)))
    return busy


def quality(data_dir, now, since):
    """Round-trip times and short loss between outages, for each of QUALITY_WINDOWS up to `now`.

    Only clean minutes count, per target: a full minute of probes, no outage of that target in the
    minute, and the monitor healthy. `since` is when the monitoring began (load_outages).
    """
    lo = max(since, now - QUALITY_WINDOWS[-1][1])
    # All data, so that what was already down (or unhealthy) when the router changed is left out until it ends.
    outages, _ = load_outages(data_dir, include_all=True)
    targets = ['gateway', 'isp_hop1'] + INTERNET_HOSTS
    unhealthy = _busy_minutes(outages.get('unhealthy', []), lo, now)
    busy = {t: unhealthy | _busy_minutes(outages.get(t, []), lo, now) for t in targets}
    # target: {minute: (lost, average round-trip time or None)}, minutes numbered from the epoch. Numbers and
    # bytes, not datetimes and csv.DictReader: a week is 90,000 rows, and the page on a Pi waits for this.
    clean = {t: {} for t in targets}
    by_name = {t.encode(): (clean[t], busy[t]) for t in targets}
    first, end = math.ceil(lo.timestamp() / 60), now.timestamp() / 60
    try:
        f = open(os.path.join(data_dir, 'minute.csv'), 'rb')
    except FileNotFoundError:
        f = io.BytesIO()
    with f:
        size = f.seek(0, os.SEEK_END)
        f.seek(_minute_offset(f, size, lo))
        text, minute = None, None
        for raw in f:
            parts = raw.split(b',')
            if len(parts) != len(MINUTE_FIELDS) or parts[1] not in by_name:
                continue
            try:
                if parts[0] != text:  # a minute's rows come together: parse its time once
                    minute, text = int(parse_time(parts[0].decode(errors='replace')).timestamp() // 60), parts[0]
                sent, lost, rtt = int(parts[2]), int(parts[3]), float(parts[4]) if parts[4] else None
            except ValueError:
                continue  # the header, or a line cut short
            kept, skip = by_name[parts[1]]
            if first <= minute < end and sent >= FULL_MINUTE and minute not in skip:
                kept[minute] = (lost, rtt)

    # Short loss is judged only in minutes clean on all three hosts, so an outage's own lost probes never count.
    judged = set.intersection(*(set(clean[h]) for h in INTERNET_HOSTS))
    lossy = {t: {m for m, (lost, _) in clean[t].items() if lost} & judged for t in targets}
    internet = {m for m in set().union(*(lossy[h] for h in INTERNET_HOSTS)) if sum(m in lossy[h] for h in INTERNET_HOSTS) >= 2}
    hop_only, hop_judged = lossy['isp_hop1'] - internet, judged & set(clean['isp_hop1'])

    result = []
    for name, span in QUALITY_WINDOWS:
        start = (now - span).timestamp() / 60

        def count(minutes):
            return sum(m >= start for m in minutes)
        layers = []
        for target in QUALITY_LAYERS:
            rtts = [rtt for m, (_, rtt) in clean[target].items() if m >= start and rtt is not None]
            slow = statistics.quantiles(rtts, n=100)[94] if len(rtts) > 1 else rtts[0] if rtts else None
            layers.append({
                'target': target,
                'typical_ms': round(statistics.median(rtts), 1) if rtts else None,
                'slow_ms': round(min(slow, max(rtts)), 1) if rtts else None,  # with few minutes it extrapolates
            })
        used = count(judged)
        result.append({'window': name, 'minutes': used, 'of': round(span.total_seconds() / 60), 'layers': layers,
                       'loss_internet': count(internet) if used else None,
                       'loss_hop_only': count(hop_only) if count(hop_judged) else None})
    return result


def month_window(now):
    """The calendar month `now` is in, in local time: (start, start of next month)."""
    first = dt.datetime(now.year, now.month, 1)
    nxt = dt.datetime(now.year + (now.month == 12), now.month % 12 + 1, 1)
    return first.astimezone(), nxt.astimezone()


def local_time(text):
    """A date or time typed on the command line, read as local time unless it has an offset."""
    t = parse_time(text)
    return t if t.tzinfo else t.astimezone()


def print_availability(a):
    print(f'\nAvailability, {a["from"]:%d/%m/%Y %H:%M} to {a["to"]:%d/%m/%Y %H:%M}:')
    if a['before_s']:
        print(f'  Before monitoring began: {fmt_dur(a["before_s"])} (not counted)')
    if not a['period_s']:
        print('  Monitoring had not started in this period, so there are no figures.')
        return
    pct = lambda part: f'{100 * part / a["period_s"]:.2f} %'
    print(f'  Counted period: {fmt_dur(a["period_s"])}')
    print(f'  Observed (monitor running, its own cable up): {fmt_dur(a["observed_s"])}, {pct(a["observed_s"])} of the period')
    print(f'  Unknown (monitor not running, its own cable down, or it could not trust its measurements): '
          f'{fmt_dur(a["unknown_s"])}, {pct(a["unknown_s"])}')
    if a['unhealthy_s']:
        print(f'    of which the monitor was unhealthy: {fmt_dur(a["unhealthy_s"])}')
    if not a['observed_s']:
        print('  Nothing was observed in this period, so there are no figures.')
        return
    print(f'  Internet outages (3 s or more): {a["outages"]}'
          + (f' ({a["ongoing"]} still in progress)' if a['ongoing'] else '') + f', {fmt_dur(a["downtime_s"])} down')
    if a['unreliable_outages']:
        print(f'  {a["unreliable_outages"]} outage(s) were measured while the monitor was unhealthy '
              f'({fmt_dur(a["unreliable_s"])} in all): that time is not counted above')
    print(f'  Availability: {100 * a["availability"]:.4f} % of observed time')
    if a['mttr_s'] is None:
        print('  MTTR: no completed outages')
    else:
        left_out = a['outages'] - a['completed']
        print(f'  MTTR: {fmt_dur(a["mttr_s"])} (mean of {a["completed"]} completed outage(s)'
              + (f'; {left_out} still in progress left out' if left_out else '') + ')')
    if a['mtbf_s'] is None:
        print(f'  MTBF: no outages in {fmt_dur(a["observed_s"])} of observation')
    else:
        print(f'  MTBF: {fmt_dur(a["mtbf_s"])} (observed up time per outage)')
    if a['low_confidence']:
        print(f'  Low confidence: more than {100 * LOW_CONFIDENCE:.0f} % of the period is unknown.')


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('data', help='linemon data directory (with events.csv)')
    p.add_argument('--version', action='version', version=f'linemon {version()}')
    p.add_argument('--udm', nargs='+', default=[], help='UniFi support export folder(s) or messages files')
    p.add_argument('--tolerance', type=int, default=15, help='seconds of slack when matching UDM outages')
    p.add_argument('--csv', help='write internet outages to this CSV file')
    p.add_argument('--all', action='store_true', help='include data from before the last router change')
    p.add_argument('--from', dest='from_', type=local_time, metavar='TIME',
                   help='start of the availability period (default: the start of this month, local time)')
    p.add_argument('--to', type=local_time, metavar='TIME',
                   help='end of the availability period (default: the start of next month, or now if earlier)')
    args = p.parse_args()

    print(f'linemon {version()}')
    change = router_change(load_events(args.data))
    if change and not args.all:
        print(f"Using data since the router changed at {parse_time(change['time']):%d/%m %H:%M} "
              f"({change['detail']}). Use --all to include earlier data.")
    outages, periods = load_outages(args.data, args.all)
    if not periods:
        print('No monitoring data yet.')
        return
    first, last = periods[0][0], periods[-1][1]
    monitored = sum(((e or last) - s).total_seconds() for s, e in periods)
    print(f'Monitoring: {first:%d/%m %H:%M} to {last:%d/%m %H:%M} '
          f'({fmt_dur(monitored)} in {len(periods)} run(s))\n')

    # Outages still in progress count up to the end of the data, and are marked as such. An outage
    # trim.py opened again keeps its real start, but only its time since the monitoring began counts.
    def since_first(s, e):
        return max(0.0, (e - max(s, first)).total_seconds())

    print('Per target (outages of at least 3 s; ongoing ones counted up to the end of the data):')
    names = ['link', 'gateway', 'isp_hop1', 'isp_hop2'] + INTERNET_HOSTS + ['dns_gateway', 'dns_1.1.1.1']
    for name in names:
        ivs = [(s, e or last) for s, e, _ in outages.get(name, []) if (e or last) > s]
        ongoing = sum(1 for _, e, _ in outages.get(name, []) if e is None)
        total = sum(since_first(s, e) for s, e in ivs)
        longest = max((since_first(s, e) for s, e in ivs), default=0)
        print(f'  {name:<12} {len(ivs):>4} outages  {fmt_dur(total):>16} total  longest {fmt_dur(longest)}'
              + ('  (still down)' if ongoing else ''))

    internet = intersect_all([outages.get(h, []) for h in INTERNET_HOSTS], open_end=last)
    total = sum(since_first(s, e) for s, e, _ in internet)
    still = sum(1 for *_, ongoing in internet if ongoing)
    print(f'\nInternet outages (all three hosts down): {len(internet)}, {fmt_dur(total)} in total'
          + (f' ({still} still in progress at the end of the data)' if still else ''))

    now = dt.datetime.now().astimezone()
    month_start, month_end = month_window(now)
    avail = availability(args.data, args.from_ or month_start, args.to or month_end, now, args.all)
    if avail:
        print_availability(avail)

    captures = captures_since(load_captures(args.data), first)
    rows = []
    by_layer = defaultdict(lambda: [0, 0.0])
    by_day = defaultdict(lambda: [0, 0.0])
    for s, e, ongoing in internet:
        layer = classify(s, e, outages)
        secs = since_first(s, e)
        by_layer[layer][0] += 1
        by_layer[layer][1] += secs
        by_day[s.strftime('%d/%m')][0] += 1
        by_day[s.strftime('%d/%m')][1] += secs
        rows.append({'start': s.isoformat(timespec='seconds'),
                     'end': '' if ongoing else e.isoformat(timespec='seconds'),
                     'duration_s': round(secs), 'ongoing': 'yes' if ongoing else '',
                     'layer': layer, 'during': describe_during(during(s, e, outages)),
                     'router': router_during(captures, s, e, sep='; '), 'udm_match': ''})
    if internet:
        print('\n  Where the path broke:')
        for layer, (n, secs) in sorted(by_layer.items(), key=lambda x: -x[1][0]):
            print(f'    {n:>4} x  {fmt_dur(secs):>16}  {layer}')
        print('\n  Per day:')
        for day, (n, secs) in by_day.items():
            print(f'    {day}  {n:>4} outages  {fmt_dur(secs)}')
        print('\n  Longest:')
        for r in sorted(rows, key=lambda r: -r['duration_s'])[:5]:
            print(f"    {r['start'][:19].replace('T', ' ')}  {fmt_dur(r['duration_s']):>14}  {r['layer']}"
                  + ('  (still in progress)' if r['ongoing'] else ''))
            if r['during']:
                print(f"    {'':19}  {'':>14}  during the outage: {r['during']}")
            if r['router']:
                print(f"    {'':19}  {'':>14}  router said: {r['router']}")

    if captures:
        failed = [c for c in captures if c.get('error')]
        outage_captures = [c for c in captures if c.get('reason') in ('outage-start', 'outage-ongoing')]
        print(f'\nRouter captures: {len(captures)} ({len(outage_captures)} during outages, {len(failed)} failed)')
        if failed:
            print(f"  Last failure: {failed[-1]['time']:%d/%m %H:%M:%S}  {failed[-1]['error']}")
        sessions = session_starts(captures)
        if sessions:
            print('  Internet session (re)started at, according to the router:')
            for s in sessions:
                print(f"    {s['start']:%d/%m %H:%M:%S}  (seen until {s['last_seen']:%d/%m %H:%M})")

    if args.udm:
        udm = load_udm(args.udm, first, last)
        tol = args.tolerance
        udm_matched = [u for u in udm if any(overlaps(u[0], u[1], s, e, tol) for s, e, _ in internet)]
        for r, (s, e, _) in zip(rows, internet):
            r['udm_match'] = 'yes' if any(overlaps(s, e, u[0], u[1], tol) for u in udm) else 'no'
        pi_matched = sum(r['udm_match'] == 'yes' for r in rows)
        print(f'\nUDM comparison (same period, {tol} s tolerance):')
        print(f'  UDM outages: {len(udm)}, also seen by the monitor: {len(udm_matched)}')
        print(f'  Monitor internet outages: {len(internet)}, also seen by the UDM: {pi_matched}')
        missed = [u for u in udm if u not in udm_matched]
        if missed:
            print('  UDM outages the monitor did NOT see:')
            for s, e in missed:
                print(f'    {s:%d/%m %H:%M:%S}  {fmt_dur((e - s).total_seconds())}')
        print('  (The monitor needs 3 s and the UDM about 5 s to call an outage, so it'
              ' normally sees extra short ones.)')

    if args.csv:
        with open(args.csv, 'w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=['start', 'end', 'duration_s', 'ongoing', 'layer', 'during', 'router', 'udm_match'])
            w.writeheader()
            w.writerows(rows)
        print(f'\nWrote {len(rows)} outages to {args.csv}')


if __name__ == '__main__':
    main()
