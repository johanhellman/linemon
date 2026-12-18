#!/usr/bin/env python3
"""Spike #12 prototype (not product code): line quality from the per-minute data.

  python3 docs/spikes/012-quality/quality.py /var/lib/linemon

Reads minute.csv and events.csv as they are today, with no new measurements, and prints:

1. Round-trip times per target on "clean" minutes: no outage of 3 s or more on that
   target in the minute, and a full minute of probes.
2. Short loss: lost probes in clean minutes, which are too short to be outages.
3. Whether quality gets worse in the 10 minutes before internet outages.
4. Quality by hour of day.
5. The figures a "quality between outages" card would show, for 24 h and 7 days.

Output is about the data directory you give it: keep it out of public places.
"""
import collections
import csv
import datetime as dt
import os
import statistics as st
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..'))
import analyze  # noqa: E402

HOSTS = ['1.1.1.1', '8.8.8.8', '9.9.9.9']
LAYERS = [('gateway', 'Router'), ('isp_hop1', 'ISP hop 1'), ('1.1.1.1', 'Internet (1.1.1.1)')]
MINUTE = dt.timedelta(minutes=1)


def num(x):
    return float(x) if x not in ('', None) else None


def pct(values, p):
    return st.quantiles(values, n=100)[p - 1] if len(values) > 1 else (values[0] if values else None)


def main():
    d = sys.argv[1]
    outages, _ = analyze.load_outages(d)
    end = analyze.last_minute_end(d)
    internet = [(s, e) for s, e, _ in analyze.intersect_all([outages[h] for h in HOSTS], open_end=end)]

    # Minutes in which each target (or the monitor's own health) had an outage.
    busy = collections.defaultdict(set)
    for tg, ivs in outages.items():
        for s, e, _ in ivs:
            m = s.replace(second=0, microsecond=0)
            while m < (e or end):
                busy[tg].add(m)
                m += MINUTE

    by_minute = collections.defaultdict(dict)
    with open(os.path.join(d, 'minute.csv'), newline='') as f:
        for r in csv.DictReader(f):
            by_minute[analyze.parse_time(r['minute'])][r['target']] = r
    minutes = sorted(by_minute)

    def clean(tg):
        return [(t, by_minute[t][tg]) for t in minutes
                if tg in by_minute[t] and int(by_minute[t][tg]['sent']) >= 55
                and t not in busy[tg] and t not in busy['unhealthy']]
    C = {tg: clean(tg) for tg in ['gateway', 'isp_hop1', 'isp_hop2', 'dns_gateway', 'dns_1.1.1.1'] + HOSTS}
    print(f'{len(minutes)} minutes, {len(internet)} internet outages')

    print('\n1. Round-trip time on clean minutes (ms): average per minute, and max minus average')
    p95 = {}
    for tg, cl in C.items():
        avg = [num(r['rtt_avg_ms']) for _, r in cl if num(r['rtt_avg_ms']) is not None]
        spread = [num(r['rtt_max_ms']) - num(r['rtt_avg_ms']) for _, r in cl if num(r['rtt_avg_ms']) is not None]
        if not avg:
            print(f'  {tg:<12} {len(cl):6} minutes, no round-trip times')
            continue
        p95[tg] = pct(avg, 95)
        print(f'  {tg:<12} {len(avg):6} min  avg p50 {pct(avg, 50):6.1f}  p95 {pct(avg, 95):6.1f}  p99 {pct(avg, 99):6.1f}'
              f'  | max-avg p50 {pct(spread, 50):6.1f}  p95 {pct(spread, 95):6.1f}  p99 {pct(spread, 99):6.1f}')

    print('\n2. Short loss: clean minutes with lost probes (no outage of 3 s or more)')
    for tg in ['gateway', 'isp_hop1'] + HOSTS:
        lossy = [r for _, r in C[tg] if int(r['lost']) > 0]
        print(f'  {tg:<12} {len(lossy):6} of {len(C[tg])} minutes ({100 * len(lossy) / max(1, len(C[tg])):.2f} %)')
    host_rows = {h: dict(C[h]) for h in HOSTS}
    common = [t for t in host_rows[HOSTS[0]] if all(t in host_rows[h] for h in HOSTS)]
    line_loss = [t for t in common if all(int(host_rows[h][t]['lost']) > 0 for h in HOSTS)]
    print(f'  all three internet hosts in the same minute: {len(line_loss)} of {len(common)} minutes')

    def bad(t):
        r = by_minute[t]
        slow = sum(1 for h in HOSTS if h in r and num(r[h]['rtt_avg_ms']) is not None
                   and num(r[h]['rtt_avg_ms']) > p95[h]) >= 2
        loss = sum(1 for h in HOSTS if h in r and int(r[h]['lost']) > 0) >= 2
        return slow, loss

    print('\n3. The 10 minutes before each internet outage, against all clean minutes')
    common_set = set(common)
    base = [bad(t) for t in common]
    before = []
    for s, _ in internet:
        m0 = s.replace(second=0, microsecond=0)
        for k in range(2, 12):  # leave out the start minute and the one before it
            t = m0 - k * MINUTE
            if t in common_set:
                before.append(bad(t))
    for i, label in enumerate(['RTT above p95 on 2+ hosts', 'lost probes on 2+ hosts']):
        b = sum(x[i] for x in base) / max(1, len(base))
        p = sum(x[i] for x in before) / max(1, len(before))
        print(f'  {label:<26} before outages {100 * p:5.2f} %   baseline {100 * b:5.2f} %   ({len(before)} minutes)')

    print('\n4. By hour of day (clean minutes on 1.1.1.1): median RTT, minutes with lost probes, outage starts')
    by_hour = collections.defaultdict(list)
    for t, r in C['1.1.1.1']:
        by_hour[t.hour].append(r)
    starts = collections.Counter(s.hour for s, _ in internet)
    for h in range(24):
        rs = by_hour[h]
        rtt = [num(r['rtt_avg_ms']) for r in rs if num(r['rtt_avg_ms']) is not None]
        if rs:
            print(f'  {h:02}  {st.median(rtt) if rtt else 0:6.1f} ms  {100 * sum(int(r["lost"]) > 0 for r in rs) / len(rs):5.2f} %'
                  f'  {starts[h]:4}')

    print('\n5. The card: quality between outages')
    for span, name in ((dt.timedelta(hours=24), '24 hours'), (dt.timedelta(days=7), '7 days')):
        lo = end - span
        print(f'  last {name}:')
        for tg, label in LAYERS:
            rows = [r for t, r in C[tg] if t >= lo]
            rtt = [num(r['rtt_avg_ms']) for r in rows if num(r['rtt_avg_ms']) is not None]
            spread = [num(r['rtt_max_ms']) - num(r['rtt_avg_ms']) for r in rows if num(r['rtt_avg_ms']) is not None]
            if rtt:
                print(f'    {label:<20} typical {pct(rtt, 50):5.1f} ms, slow minutes {pct(rtt, 95):5.1f} ms,'
                      f' spikes {pct(spread, 95):5.1f} ms, minutes with lost probes {sum(int(r["lost"]) > 0 for r in rows)}')


if __name__ == '__main__':
    main()
