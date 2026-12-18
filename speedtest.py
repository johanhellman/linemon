#!/usr/bin/env python3
"""linemon speed test - an optional extra: one Ookla speed test over the monitor's own cable.

  speedtest.py [--data /var/lib/linemon] [--server 12345] [--iface eth0]

Off by default. It needs Ookla's own command-line tool (proprietary, not part of linemon) and
the user's acceptance of Ookla's licence and privacy terms; see "Speed tests" in the README.
The timer linemon-speedtest.timer runs it every 6 hours once the user enables it.

A test loads the line for about 20 seconds, so linemon marks its window: speedtests.jsonl gets a
'start' line, fsynced before the test begins, and a 'result' or 'error' line when it ends. The
analyzer and the page flag outages that overlap a test instead of hiding them. No test is run
while linemon already sees the line down or isn't reporting: that is logged as 'skipped'.

Only the figures are kept: speeds, latency, jitter, loss, the server and Ookla's result link.
Ookla's full reply, which holds the public and local IP addresses, is never written.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys

import analyze

DEFAULT_TOOL = '/opt/linemon/ookla/speedtest'
TIMEOUT_S = analyze.SPEEDTEST_MAX_S - 30  # a test takes 20-40 s; anything past this is abandoned
STALE_S = 180  # the same as the page: no per-minute data for longer and the monitor isn't reporting


def now():
    return dt.datetime.now().astimezone()


def iso(t):
    return t.isoformat(timespec='seconds')


def append(data_dir, record):
    """Add one line to speedtests.jsonl and make sure it is on disk before going on.

    A power cut can leave the last line half written: it is ended first (and kept, as the monitor
    does with its CSV files), so the new line isn't glued on to it and lost with it.
    """
    data = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
    fd = os.open(os.path.join(data_dir, analyze.SPEEDTESTS), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b'\n':
            data = b'\n' + data
        while data:  # os.write may write less than asked without raising
            data = data[os.write(fd, data):]
        os.fsync(fd)
    finally:
        os.close(fd)


def why_not(data_dir, t):
    """The reason not to test now, or None. A test during an outage would only measure the outage."""
    last = analyze.last_minute_end(data_dir)
    if not last or (t - last).total_seconds() > STALE_S:
        return 'monitor not reporting'
    runs = [r['event'] for r in analyze.load_events(data_dir) if r['target'] == 'monitor' and r['event'] in ('start', 'stop')]
    if not runs or runs[-1] == 'stop':  # stopped cleanly: its last minutes are fresh, but nothing is watching now
        return 'monitor not reporting'
    outages, _ = analyze.load_outages(data_dir)
    down = lambda target: any(end is None for _, end, _ in outages.get(target, []))
    if down('link'):
        return 'monitor cable down'
    if down('gateway'):
        return 'ISP router not responding'
    if all(down(h) for h in analyze.INTERNET_HOSTS):
        return 'internet down'
    return None


def figures(doc):
    """The figures worth keeping from Ookla's JSON reply; raises KeyError/TypeError/ValueError if it isn't one."""
    mbps = lambda part: round(part['bandwidth'] * 8 / 1e6, 1)
    ms = lambda v: round(float(v), 1)
    down, up, ping, server = doc['download'], doc['upload'], doc['ping'], doc['server']
    loss = doc.get('packetLoss')  # absent when the server can't measure it
    name = f"{server['name']}, {server['location']}"
    url = doc['result']['url']
    return {
        'down_mbps': mbps(down), 'up_mbps': mbps(up),
        'ping_ms': ms(ping['latency']), 'jitter_ms': ms(ping['jitter']),
        'loaded_down_ms': ms(down['latency']['iqm']), 'loaded_up_ms': ms(up['latency']['iqm']),
        'loss_pct': round(float(loss), 1) if isinstance(loss, (int, float)) else None,
        'server_id': int(server['id']),
        'server': name if analyze.SPEEDTEST_PLAIN.match(name) else None,
        'url': url if isinstance(url, str) and analyze.SPEEDTEST_URL.match(url) else None,
    }


def run(args):
    start = now()
    if args.trigger == 'page':  # the page's button: anyone on the network can press it, so the limit is kept here too
        last = analyze.speedtest_last_start(analyze.load_speedtests(args.data, start))
        if last and (start - last).total_seconds() < analyze.SPEEDTEST_GAP_S:
            print('Not run: the last test was less than 15 minutes ago')
            return 0
    reason = why_not(args.data, start)
    if reason:
        append(args.data, {'time': iso(start), 'event': 'skipped', 'trigger': args.trigger, 'reason': reason})
        print(f'Skipped: {reason}')
        return 0
    if not os.access(args.tool, os.X_OK):
        print(f'Ookla speedtest not found at {args.tool}; see "Speed tests" in the README', file=sys.stderr)
        return 1
    append(args.data, {'time': iso(start), 'event': 'start', 'trigger': args.trigger})
    cmd = [args.tool, '--accept-license', '--accept-gdpr', '--format=json', '--progress=no', f'--interface={args.iface}']
    if args.server:
        cmd.append(f'--server-id={args.server}')
    record = {'event': 'error', 'start': iso(start)}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
        if p.returncode:
            print(p.stderr.strip() or p.stdout.strip(), file=sys.stderr)  # to the journal, never to the page
            record['error'] = 'speed test failed'
        else:
            record = dict(figures(json.loads(p.stdout.strip().splitlines()[-1])), event='result', start=iso(start))
    except subprocess.TimeoutExpired:
        record['error'] = 'speed test timed out'
    except (ValueError, KeyError, TypeError, IndexError) as e:
        print(f'unexpected reply from speedtest: {type(e).__name__}', file=sys.stderr)
        record['error'] = 'unexpected reply'
    append(args.data, dict(time=iso(now()), trigger=args.trigger, **record))
    if record['event'] == 'result':
        print(f"{record['down_mbps']} down / {record['up_mbps']} up Mbit/s, ping {record['ping_ms']} ms, "
              f"loss {record['loss_pct']} %, {record['url']}")
        return 0
    print(record['error'], file=sys.stderr)
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--data', default='/var/lib/linemon')
    ap.add_argument('--server', type=int, help="Ookla server id (from 'speedtest -L'); default: Ookla picks one")
    ap.add_argument('--iface', default='eth0', help='wired interface the test must use (default eth0)')
    ap.add_argument('--tool', default=DEFAULT_TOOL, help=f'path to Ookla speedtest (default {DEFAULT_TOOL})')
    ap.add_argument('--trigger', default='manual', choices=['manual', 'timer', 'page'], help=argparse.SUPPRESS)
    args = ap.parse_args()
    # One test at a time: a second one would measure the first.
    with open(os.path.join(args.data, '.speedtest.lock'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another speed test is running', file=sys.stderr)
            return 1
        return run(args)


if __name__ == '__main__':
    sys.exit(main())
