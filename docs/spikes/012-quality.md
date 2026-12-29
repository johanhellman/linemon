# 012: Show line quality, not only outages

Issue: #12 · Time spent: about half of the 1 day box · Date: 2026-12-18

## Question

What can linemon show about latency, jitter and short packet loss (under 3 s), and what
would it cost to measure them properly?

## Answer

The per-minute data linemon already records is enough to show quality: typical and slow
round-trip times per layer (router, ISP, internet), spikes, and minutes with short loss.
Per-second data would cost about 50 times the storage and adds nothing the per-minute
figures don't already show. Build a **"Quality between outages"** card from the existing
data. Keep it apart from the outage figures, and add no new measurements.

## What we tried

A prototype, `docs/spikes/012-quality/quality.py`, reads `minute.csv` and `events.csv`
as they are today. It ran on seven weeks of real data from a line with frequent outages
(on a Mac; it takes about 3 s there, so a few times longer on a Pi). It also ran on a
synthetic year from `005-bench/gen.py`. The real figures are not in this note: they are
measurements of one household's line.

### What the per-minute data supports

Each row holds, per target and minute: probes sent, probes lost, average and maximum
round-trip time. From that:

| Measure | How | Reliable? |
|---|---|---|
| Typical latency | median of the minute averages | yes |
| Slow minutes | 95th percentile of the minute averages | yes |
| Spikes (a jitter proxy) | 95th percentile of max minus average | yes, but it is one probe's worst case, not true jitter |
| Short loss | minutes with lost probes and no outage of 3 s or more on that target | yes |
| Where a problem starts | the same figures for the router, the ISP's first hop and the internet hosts | yes: a rise that starts at the ISP hop is the ISP's side |
| True jitter (variation between consecutive probes) | not possible: the monitor keeps no per-probe times | needs a new column |

"Clean" minutes are the basis for all of these: a full minute of probes, no outage on
that target in the minute, and the monitor healthy. Otherwise an outage's lost probes and
timeouts would be counted twice, as an outage and as bad quality.

### What the real data showed

- **Between outages the line was clean**, even on the worst outage days. On every layer the
  slow minutes (95th percentile) were within about 1 ms of the typical round-trip time.
- **Quality did not get worse before outages.** In the 10 minutes before each internet
  outage, round-trip times looked the same as at any other time. Short loss on two or more
  hosts was more common before outages, but it was rare overall. On this line, quality
  figures would not warn of an outage. They would show whether the line is slow, which it
  wasn't.
- **Short loss is mostly one far-end host at a time,** which is internet noise. Loss on all
  three hosts in the same minute, with no outage, happened a handful of times in seven
  weeks. So the card should count line-level short loss (two or more hosts, or the ISP
  hop) separately from single-host loss.
- **DNS round-trip times are a different scale** (tens of ms, the resolver's work), so they
  don't belong in a latency figure for the line.
- **The router never lost a probe outside an outage,** so router figures on the card show
  at once whether a problem is inside the house.

### Cost of measuring more finely

Real `minute.csv`: about 0.6 MB a day, about 225 MB a year (9 targets, one row each a
minute), the same as the synthetic year.

| Option | Storage a year | Writes | Adds |
|---|---|---|---|
| Today's per-minute rows | ~225 MB | flush every 15 s | – |
| Two more columns a minute (95th percentile RTT, true jitter) | ~+20 %, ~45 MB | same | true jitter, a better slow-minute figure |
| Per-second rows | ~11 GB | about 60 times more lines | the exact second of each short loss |

Probing doesn't change in any option: the monitor already sends one probe a second to each
target. Only what is kept changes. Per-second rows would make a year of data too big for the
page and the analyzer to read on a Pi (see the 005 benchmark). Short losses are already
counted per minute, and outages of 3 s or more are already timed to the second in
`events.csv`.

### Draft of the card

What the prototype's section 5 prints, as the page would show it:

```
Quality between outages           last 24 h          last 7 days
Router        typical / slow     0.6 / 1.0 ms        0.6 / 1.1 ms
ISP hop 1     typical / slow     6.2 / 7.0 ms        6.0 / 7.4 ms
Internet      typical / slow     8.1 / 9.4 ms        8.0 / 9.9 ms
Short loss (line-level)          2 minutes           9 minutes
Figures leave out outages; see Internet outages for those.
```

(Made-up values.)

## Fit with the principles

- **No extra load on the line (5):** none. It only reads data already recorded.
- **Evidence people can read (2):** it uses the same files and adds only figures derived from
  them. Quality is labelled as such and never counted as an outage, as the issue requires.
- **Stock Pi, standard library only (6):** yes. The 24 h and 7 day windows need only the
  tail of `minute.csv`, read the way the page already reads it.

## Recommendation

- Follow-up issue: **#103 feat(web): a "Quality between outages" card**: typical and slow
  RTT per layer and line-level short loss, for 24 h and 7 days. It reads only the tail of
  `minute.csv`, and its clean-minute rule matches the prototype's. The report could add the
  same table later. *Built (#103), with one change: loss at the ISP hop alone has its own row,
  because on real data it was more than half of the short-loss minutes and can also mean the
  hop was slow to answer pings.*
- Parked: per-second data (cost far above value). Parked unless asked for: true jitter
  columns. Add them only if someone needs jitter figures for an ISP or a VoIP problem.

## Open questions

- **Would a congested or slow line show up?** This line was never slow, so the card has only
  been tried on a clean line. A line with bufferbloat or evening congestion would test it.
  The hour-of-day table in the prototype is where that would show.
- **Thresholds.** When should the card turn amber? A fixed millisecond figure doesn't suit
  every line. Comparing against the line's own 7-day baseline is likely better, but untested.
