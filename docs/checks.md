# How linemon checks the line

This describes exactly what `linemon.py` does, so you can judge what the results mean
and explain them to an ISP.

## The path being tested

```
monitor ──cable── ISP router ── (fibre / line) ── operator network ── internet
 [link]          [gateway]                       [isp_hop1] [isp_hop2]   [1.1.1.1, 8.8.8.8, 9.9.9.9]
```

Each target is tested in its own thread, about once a second. All probes are bound to
the wired interface (`--iface`, default `eth0`) with `SO_BINDTODEVICE` (via `ping -I`
for ICMP), so they can never leave through Wi-Fi or another interface.

## The checks

### `link`: the monitor's own cable

Reads `/sys/class/net/<iface>/carrier`. Up if it is `1`, meaning the port has an
Ethernet link. If this fails, the problem is the monitor's own cable or port, and the
other results for that period don't say anything about the line.

### `gateway`: the ISP router

```
ping -n -c 1 -W 1 -I eth0 <default gateway>
```

The default gateway is read from `ip -4 route show default dev eth0` at start and every
15 seconds. Up if the router answers within 1 second. Until a default gateway is known (the
monitor can start before DHCP has given the Pi an address) `gateway` and `dns_gateway` are not
probed at all, like an undiscovered hop: not knowing the router yet is not a router outage.

If the router answers but nothing beyond it does, the router and your cable are fine and
the problem is between the router and the operator.

### `isp_hop1` and `isp_hop2`: the first routers in the operator's network

Many operator routers don't answer normal pings, so these use the same trick as
`traceroute`: send a ping towards 1.1.1.1 with a limited time-to-live (TTL). Every
router decreases the TTL by one; the router where it reaches zero drops the packet and
replies "Time to live exceeded". That reply proves the monitor can reach that router.

```
ping -n -c 1 -W 1 -I eth0 -t <ttl> 1.1.1.1
```

**Discovery.** At start, after a router change and then hourly, linemon tries TTL 2 to 8
(up to 3 attempts each) and picks the first two TTLs that get a "Time to live exceeded"
reply from a router. Those become `isp_hop1` and `isp_hop2`. TTL 1 is skipped because it
is the ISP router itself. Hops that never answer are skipped too: operators often hide a
hop or two, so `isp_hop1` may be 3 or 4 hops out. The chosen TTLs and router addresses
are written to `path.log`. If discovery fails (for example during an outage), the
previous path is kept; if there is none yet, discovery is retried every 15 seconds and
these two targets are not probed until it succeeds.
The hourly check waits until every internet host is up and none has failed a probe for 5
minutes, and throws its result away if one fails while it runs. On a flapping line the nearest hops can stay
silent for a moment while farther ones answer, and an unguarded check would then move
`isp_hop1` and `isp_hop2` further out until the next hour.

**How each hop is probed.** Routers differ in what they answer reliably. Some throttle
the "Time to live exceeded" replies but answer ordinary pings every time; others never
answer ordinary pings. On 05/10/2026, for example, the first ISP hop answered 42 of 60
TTL-limited probes but 60 of 60 ordinary pings, and the next router the other way round
(60 of 60 and 0 of 60). Throttled replies look exactly like a router that has gone
away, so at discovery linemon sends each hop 5 ordinary pings: if it answers all of them,
it is probed with ordinary pings to its address from then on; otherwise with the
TTL-limited probe above. Retrying unanswered probes was considered and rejected: it adds
traffic exactly when a router is pushing back, and may hit the same limit again.

```
ping -n -c 1 -W 1 -I eth0 <hop address>          # hop that answers ordinary pings
ping -n -c 1 -W 1 -I eth0 -t <ttl> 1.1.1.1       # hop that doesn't
```

**Check.** Up if a reply comes back within 1 second. With the TTL-limited probe the reply
may come from whichever router is at that hop (the address may change if the operator
reroutes); with ordinary pings it is the router found at discovery, which is checked again
hourly.

If the ISP router answers but `isp_hop1` doesn't, the break is between your router and
the operator's first answering router: the fibre or line, the operator's first
equipment, or the service that gives your router its address and route. This is the
access network, and it is the operator's responsibility.

### `1.1.1.1`, `8.8.8.8`, `9.9.9.9`: the internet

```
ping -n -c 1 -W 1 -I eth0 <host>
```

Three large, independent anycast services: Cloudflare, Google and Quad9. Any one of
them can have a hiccup on its own, so an **internet outage** is only counted when all
three are down at the same time.

### `dns_gateway` and `dns_1.1.1.1`: name lookups

A DNS query (type A) over UDP port 53, sent to the ISP router and to 1.1.1.1. The name
is random every time (`lm<random hex>.google.com`), so no cache can answer it. Up if a
reply with the matching query ID arrives within 1 second with the answer code NOERROR or
NXDOMAIN. SERVFAIL, a malformed reply or no reply count as failure.

These show whether name lookups fail together with the rest, or on their own. **`dns_gateway`
being up doesn't prove that the line works:** some ISP routers answer lookups themselves while
their line is down. A round-trip time far below the usual one is a sign of that. Outages are
never decided by the DNS checks. The result of every lookup is counted in [`dns.csv`](#dnscsv),
where a private address points to an answer the router made up. NXDOMAIN alone doesn't show who
answered: a router can make that up too.

## From probes to outages

- **Down:** a target is down after **3 consecutive failed probes** (`--threshold`). This
  filters out single lost packets.
- **Start time:** the time of the **first** failed probe, so the start is accurate to
  about a second.
- **Up:** the first successful probe after that. The duration is from the first failed
  probe to the first successful one.
- **Saved immediately:** the `down` row is written to `events.csv` (and synced to disk)
  as soon as the target is declared down, so an outage is not lost if the monitor
  crashes or loses power. The duration is written on the matching `up` row.
- **Still in progress:** an outage that hasn't ended when the data ends (or, on the web
  page, now) is reported as *ongoing*. It is counted up to that moment, classified like any
  other, and in the analyzer's CSV has an empty `end` and `ongoing` set to `yes`.
- **When the monitor wasn't running:** that time is unknown, never counted as up. A run
  that ends with a `stop` row ended there. A run that is followed by a `start` with no `stop`
  (a crash or power cut) is taken to have ended when it was last seen: its last event or
  the end of its last `minute.csv` row, whichever is later. Only rows for minutes that were
  over before the restart count: the monitor writes a minute's row once the minute has ended,
  so a row for the minute of the restart was written by the new run. Outages still open then
  end there too, so the gap isn't counted as downtime either.
- **A fault on the Pi is not an outage.** If a probe raises an error on the monitor itself (out of
  file descriptors, a bug), that probe is skipped: it is not counted as a failure, and the error is
  logged to the journal (once a minute at most) and counted. It neither starts nor ends an outage.
- **A failed write isn't lost.** If `events.csv` or `minute.csv` can't be written (disk full, I/O
  error), the rows are kept in memory and written again by the next 15 second cycle, after
  reopening the file. A row can then appear twice, which the analyzer ignores. If `minute.csv`
  stays unwritable for about a week, the oldest per-minute rows are dropped to protect the
  memory. Event rows are kept for as long as the monitor runs, but only in memory: if the
  monitor is stopped or crashes while the disk is still unwritable, the rows still waiting are
  lost, and it says how many on stderr when it stops cleanly. The monitor's threads catch
  their own errors and are restarted if one ends anyway.
- **Cadence:** each target is probed every second. A probe that times out takes about a
  second itself, so during outages the cadence is about 1.1 seconds.

## Where the path broke

The analyzer and the web page find every period where all three internet hosts were
down at once. For each one, they check the layers in order and report the first one
that was already down when the outage began (see the rules below the table):

| Result | Meaning |
|---|---|
| monitor cable/port down | The monitor's own cable. Ignore this outage. |
| ISP router not responding | The ISP router stopped answering on your side: it crashed, rebooted or hung. |
| first ISP hop unreachable (access network) | The router answered, but the operator's first router didn't: fibre/line, access network or address assignment. |
| second ISP hop unreachable | The first operator router answered but the second didn't. |
| beyond the ISP hops | The router and both hops answered, but the internet hosts didn't: further into the operator's network or beyond. |

**The cable and the router** answer ordinary probes, so either one counts if it was **already
down when the outage began**, within 5 seconds (the targets aren't probed in the same instant,
and each is timed from its first failed probe). If one only goes down later, the outage had
already started for another reason. On 06/10/2026, for example, a 14-minute outage began with
the cable and the router fine and the fibre unregistered; near its end the router was restarted
and its link dropped. Blaming "any moment of the outage" put that outage on the cable.

Such later events aren't hidden: they are listed as **during the outage**, with times (e.g.
`ISP router not responding 08:11:50-08:12:57; cable link down 08:11:51-08:12:57`), in the
analyzer's output, its CSV (`during` column) and the web page. They say what was measured, not
why: a restart, a power cut and a crash look the same. Keep a note of manual restarts if you want
to explain them later.

**The two ISP hops** count only if they were **down for at least half of the outage**. A hop that
doesn't answer ordinary pings reliably is probed with TTL-limited pings, and routers often
rate-limit those replies, so it can show a few seconds of "down" on its own, many times a day. On
one real line hop 1 showed 828 such blips in 65 hours (median 3 s, longest 8 s), while during all
41 internet outages it was down for 88 to 100 % of the outage, so the two are easy to tell apart.

## Configuration

Settings are read at start from `/etc/linemon/linemon.conf` (an INI file; see
`linemon.conf.example` for every setting and its default), then overridden by
command-line arguments, which include `LINEMON_ARGS` from `/etc/default/linemon`.
The settings are `[monitor]` `iface`, `data`, `interval` and `threshold`, `[hook]`
`command`, `during`, `interval` and `timeout`, and `[health]` `stall`, `clock_step`,
`ntp_grace`, `disk_warn` and `disk_critical`: the same as the `--iface`, `--data`,
`--interval`, `--threshold`, `--hook`, `--hook-during`, `--hook-interval`, `--hook-timeout`
and `--health-*` arguments.

- **Strict.** An unknown setting, a value of the wrong type or out of range (for example a
  `threshold` below 1), a file that can't be parsed, or an unknown argument is an error.
  The monitor prints it to stderr (the systemd journal) and exits with status 78, which
  the service is set not to restart on.
- **No secrets.** `linemon.conf` never holds credentials. Secrets live in their own
  root-only files, such as `router.conf`, read only by the extra that needs them. If such
  a file can be read by group or others, the extra warns on stderr (the journal, never the
  web page or `captures.jsonl`), and `install.sh` lists it. Neither refuses to work or
  changes the file's permissions.
- **`--check-config`** validates the file and `LINEMON_ARGS` together, as the service
  would use them, and exits 0 or 78. **`--migrate`** prints a `linemon.conf` equivalent to
  `LINEMON_ARGS` and changes nothing.
- A value in the file is read literally: `%` needs no escaping.

## Availability, MTBF and MTTR

`analyze.py` prints these for a period (`--from` and `--to`; by default this calendar month
in local time, up to now). They are worked out over **observed time only**. Time linemon
couldn't see is unknown, and is reported next to every figure, never counted as up.

| Term | Meaning |
|---|---|
| Period | The time asked about, up to now at most |
| Monitored | When the monitor was running: the minutes with a `link` row in `minute.csv`, within the runs in `events.csv` (from each `start` to its `stop`, or to where a crashed run was last seen), so the minute in which the monitor stopped or came back counts only for the seconds it ran. If there is no `minute.csv`, the runs alone are used. |
| Observed | Monitored time minus the time the monitor's own cable was down (`link`) and the time it said it was unhealthy ([health](#the-monitors-own-health)), because nothing it measures then can be trusted |
| Unknown | Period minus observed: the monitor wasn't running, its own cable was down, or it was unhealthy |
| Downtime | Internet outages (all three hosts down at once) that fall in observed time. An outage in progress counts up to the end of the data. |
| Availability | (observed − downtime) ÷ observed |
| MTTR | The mean length of the completed outages. Outages still in progress are left out, and the report says how many. |
| MTBF | (observed − downtime) ÷ number of outages. With no outages it says so instead of giving a number. |

- **Outages that cross the edge of the period** count their downtime inside the period, but are
  counted (for MTTR and MTBF) in the period where they started.
- **Only outages of 3 seconds or more** are recorded (see [From probes to
  outages](#from-probes-to-outages)), so availability is an upper bound by a few seconds per
  real outage.
- **Outages while unhealthy.** An internet outage the monitor measured while it was unhealthy isn't
  counted: the time inside the unhealthy period is taken out of both downtime and observed time,
  and the report says how many outages were affected and for how long, so they are listed, not
  dropped. An outage that straddles the edge is split: the part measured while healthy counts.
- **Before monitoring began.** If the period starts before the first monitoring (for example
  "this month" when monitoring began on the 5th), that time is shown on its own line and not
  counted: it isn't unknown time of a monitor that was down, and it doesn't affect the
  confidence check. A period entirely before monitoring has no figures.
- **Low confidence.** If more than 1 % of the counted period is unknown, the report says so.
- **Planned maintenance** can't be known to linemon, so nothing is excluded. Operators often
  state availability per month at their own network edge, excluding planned work, so their
  figure and this one can legitimately differ.
- The crash and power-cut rule in [From probes to outages](#from-probes-to-outages) is what
  keeps time with no monitor out of "monitored".

The reasoning is in [docs/spikes/008-availability.md](spikes/008-availability.md).

## Quality between outages

The web page's "Quality between outages" card shows, for the last 24 hours and 7 days, how the
line did when it was up. It is worked out from `minute.csv` and is never counted as an outage.

Only **clean minutes** count, judged per target: at least 55 probes sent, no outage of that target
touching the minute, and the monitor healthy. Otherwise an outage's lost probes would count
twice. As everywhere else, only data since the last move to another router is used.

| Figure | Meaning |
|---|---|
| Typical round-trip time | The median of the minutes' averages, for the ISP router, ISP hop 1 and 1.1.1.1 |
| Slow round-trip time | The 95th percentile of the same averages: 5 % of the minutes were slower |
| Short loss, internet | Minutes in which two or more of the three internet hosts lost a probe. Loss on one host alone is usually that host, not the line, and isn't shown. |
| Short loss, ISP hop 1 only | Other minutes in which ISP hop 1 lost a probe. It is kept apart because it can also mean that router was slow to answer pings while the line was fine. |
| Short loss judged on | The minutes clean on all three internet hosts, out of all minutes in the period. The rest had an outage or weren't measured. The round-trip times use each target's own clean minutes, so they can rest on more. |

- **"Not measured" is not zero.** It is shown when no clean minute has the figure, for example the
  round-trip time of a hop checked with a limited TTL, which has none (see [`minute.csv`](#minutecsv)).
- **Speed tests are not left out.** They load the line for about 20 seconds, so they can make a
  minute look slower. At four a day that hardly moves the figures, unless there are few clean minutes
  (just after the monitoring began, or on a day of long outages).
- The figures are worked out at most every 5 minutes; the card says when.

The reasoning is in [docs/spikes/012-quality.md](spikes/012-quality.md).

## The monitor's own health

A monitor that quietly measures wrongly is worse than none, so every 15 seconds linemon checks
whether it can trust its own measurements. Each signal is *ok*, *degraded* (worth knowing) or
*unhealthy* (the measurements can't be trusted). The thresholds are in `linemon.conf` under
`[health]`.

| Signal | Unhealthy when | Degraded when |
|---|---|---|
| `threads` | A probe thread or the maintenance thread has made no progress for `stall` seconds (30, or more if `interval` is large) | |
| `probe_errors` | A probe raised an error on the Pi in the last minute (see [From probes to outages](#from-probes-to-outages)) | |
| `writes` | Rows for `events.csv` or `minute.csv` are waiting because a write failed | |
| `clock` | The wall clock jumped by more than `clock_step` seconds against the monotonic clock, for a minute after; NTP says *not synchronised* and hasn't said *synchronised* since the monitor started; or, after that, *not synchronised* for longer than `ntp_grace` seconds | NTP lost synchronisation within `ntp_grace`, or its state can't be read |
| `power` | `vcgencmd get_throttled` reports under-voltage now | Throttled, frequency-capped or temperature-limited now. Under-voltage that *has occurred* since boot is shown but doesn't change the state. Not present off a Raspberry Pi. |
| `disk` | Under `disk_critical` MB free where the data is written | Under `disk_warn` MB, or under 10 % of the disk |
| `router_capture` | | The capture thread has stopped, or 3 captures in a row reported an error. Only with a capture hook. |

The monitor's own cable has its own check (`link`), so it isn't repeated here.

**State.** The state turns *unhealthy* after 2 bad samples in a row (30 s) and back to *healthy*
after 4 good ones in a row (60 s), so one odd sample can't flap it.

**The clock after boot.** A Raspberry Pi has no hardware clock: after boot it starts from the last
saved time, which can be minutes or hours behind, until NTP sets it. So:

- If the clock is behind the last row of `events.csv` and NTP hasn't synchronised it, the monitor
  waits up to 60 seconds for NTP before it starts, rather than write rows that go back in time.
- If NTP still says *not synchronised* at the start, the monitor is *unhealthy* from its `start`
  row on, without waiting for a second sample, until NTP has synchronised and 4 good samples
  followed. The time before the clock was set is unknown in the analyzer.
- When the clock steps by more than `clock_step` seconds, at any time, the monitor writes
  `monitor,clock,,stepped by <seconds> s` before any row stamped with the new time, and restarts
  the outages that are open, so no duration includes the jump. The analyzer splits an outage open
  across the step there, and counts the time a forward step skipped as unknown.

**What is recorded.** Changes to and from *unhealthy* are written to `events.csv` and fsynced like
outages: `monitor,unhealthy,,,<reasons>` with the time of the first bad sample, and
`monitor,healthy,<seconds>,,` with the time of the first good sample of the recovery and how long
it lasted. The reasons are `probe-stalled`, `probe-error`, `write-failing`, `clock`, `power`, `disk`,
separated by `;`. *Degraded* is not written there; it shows only in `health.json`. A restart while
unhealthy leaves the interval open, the same as an outage: the new `start` ends it. Time when the
monitor was unhealthy is unknown, not up, in the same way as time it wasn't running: the analyzer
takes it out of the availability figures ([Availability](#availability-mtbf-and-mttr)).

**If the monitor hangs.** A stalled thread is reported as unhealthy, but a monitor that is stuck
can't be trusted to recover by itself, and if its main thread hangs nothing is reported at all.
So linemon runs under systemd's watchdog (`Type=notify`, `WatchdogSec=90` in `linemon.service`):
it tells systemd when it has started probing, and then every 5 seconds that every probe thread and
the maintenance thread has made progress within `stall` seconds. If those messages stop for 90
seconds, systemd kills the monitor and starts it again. The run that was killed has a `start` row
and no `stop` row, so the analyzer counts the time from its last data to the new `start` as not
observed, like any crash. The router capture thread is left out of this: it is an extra, and
restarting the monitor for it would cost a gap in the measurements; a stopped capture thread is
*degraded* and restarted inside the monitor.

**On the web page** a banner says when the monitor is unhealthy, since when and why, in fixed
sentences; the main status then reads "Internet status uncertain" instead of OK or DOWN, because
it can't be trusted either way. A health card lists every signal. If `health.json` is more than
60 seconds old the page says the monitor isn't reporting, and a cleanly stopped monitor shows
"stopped". The page reads `health.json` through a filter: only the known fields, the reasons
as fixed sentences, and values that are plain text without paths or markup.

**`health.json`** in the data directory is rewritten atomically every 15 seconds and can be read
by the web page's unprivileged user. It holds no secrets or paths:

```json
{"time": "2026-10-02T12:00:45.000+02:00", "state": "unhealthy", "unhealthy_since": "2026-10-02T12:00:30.000+02:00",
 "reasons": ["probe-stalled"],
 "signals": {"threads": {"state": "unhealthy", "value": "no progress for 30 s: gateway"}, "disk": {"state": "ok", "value": "20,000 MB free"}}}
```

`state` is `healthy`, `degraded`, `unhealthy` or, once the monitor has stopped cleanly, `stopped`.
A `health.json` that is more than a minute old means the monitor isn't running.

## Router captures

The probes show *where* the path broke from the outside. A router capture adds what the
ISP router *itself* says, which is often what an ISP will accept as proof.

### When captures run

With `--hook <command>`, a separate thread checks once a second whether all three
internet hosts are down, and runs the command:

| Reason | When |
|---|---|
| `outage-start` | As soon as all three internet hosts are down (about 3 s into an outage) |
| `outage-ongoing` | Every `--hook-during` seconds (default 30) while they stay down |
| `outage-end` | Once when they come back |
| `periodic` | Every `--hook-interval` seconds (default 300) while the line is up. `0` turns this off. |

Captures run one at a time. A capture that takes longer than `--hook-timeout` (default
30 s) is abandoned and logged as an error.

### The hook contract

The command gets these environment variables:

| Variable | Contents |
|---|---|
| `LINEMON_REASON` | One of the reasons above |
| `LINEMON_TIME` | When the capture started (ISO 8601) |
| `LINEMON_DATA` | The data directory |
| `LINEMON_CAPTURE_DIR` | A fresh, empty directory for raw files. It is removed if left empty. |

It must print one JSON object on its last line of output. linemon understands:

| Key | Meaning |
|---|---|
| `ok` | `true` if the router reports everything healthy |
| `summary` | One line of text for people, shown as "Router said". For each outage the page, the CSV and the report show the summaries as a timeline: one line per state, in order, with the time since the outage began when it was first seen and until the next state was seen, e.g. `0:35–45:33 fibre O5 operational · no LOS · no IP`. The times are as precise as the captures (about 30 s apart); failed captures are left out unless all of them failed. |
| `uptime_s` | Seconds since the router's internet connection was established, if it has one |
| `error` | Set instead of the above when the capture failed. Shown on the web page, which has no login: use a short fixed message such as `router not reachable`, never the router's reply, exception text or a file path. |

Write details for troubleshooting to stderr: linemon passes them to the systemd journal
(`journalctl -u linemon`), never to `captures.jsonl`. Anything else (e.g. `details`) is
stored as is. linemon adds `time`, `reason` and,
if raw files were saved, `files` (a hook can't set these), and appends the line to
`captures.jsonl`.

Because the page has no login, linemon doesn't rely on a hook following this. Wherever a capture
is shown (the web page and the analyzer, including its CSV), `error` is cut at the first `: ` or
`. ` (what follows is usually exception text or a path) and what is left is kept only if it is at
most 100 characters of letters, digits, spaces and `, . ; : ( ) ' ? + -`; anything else is shown
as `capture failed; see journalctl -u linemon`. `summary` must be text: it is shown as one line of
at most 200 characters, and anything that isn't text is left out. `captures.jsonl` keeps what the
hook gave, for the owner of the Pi. Lines written by older versions are shown the same way (e.g.
`router not reachable: <urlopen error ...>` as `router not reachable`).

### Session starts

Each capture with `uptime_s` dates when the router's current internet session began:
capture time minus uptime. Captures that agree within 30 seconds belong to the same
session; a new start time means the session was dropped and re-established. Periodic
captures every 5 minutes are enough to catch every reconnection, including ones
during outages too short to capture while they last.

### ZTE Livebox 6s (`routers/zte_livebox.py`)

For the ZTE-made Livebox 6s (ZXHN F6640P) used in Spain. It does what the router's own
web pages do:

1. **Log in.** `GET /?_type=loginData&_tag=login_entry` returns a session token;
   `GET /?_type=loginData&_tag=login_token` returns a one-time token; then
   `POST /?_type=loginData&_tag=login_entry` with `action=login`, `Username`,
   `Password = sha256(password + one-time token)` and the session token. The password
   itself is never sent.
2. **Read** `/?_type=menuData&_tag=osp_led_status_orange_lua.lua` (the LED page) and
   `/?_type=menuData&_tag=wan_internetstatus_lua.lua&TypeUplink=2&pageType=1`
   (the internet connection), then `/?_type=menuData&_tag=osp_poninfo_status_lua.lua`
   (the *Parámetros del sistema > FIBRA* page, opened with `menuView&_tag=ospPoninfolStatus`)
   for the optical readings. That last page is optional: if it fails or the router is too
   slow for it, the capture keeps the rest and the journal says `optical power not read`.
   The LED page names its objects `OBJ_GPONREGSTATUS_ID` and `OBJ_LOS_INFO_ID`, or, since a
   firmware update in December 2026, `OBJ_GPONREGSTATUS_LED_ID` and `OBJ_LOS_LED_INFO_ID`; either
   is read. If neither is there the capture fails with `unexpected response` rather than guess.
3. **Log out** with `POST /?_type=loginData&_tag=logout_entry`.

From the responses it reports:

| Field | Source | Meaning |
|---|---|---|
| GPON state | `RegStatus` | The fibre registration state from ITU-T G.984.3: 5 = O5 operational; 1–4 = not (yet) registered; 6–7 = fault states |
| Signal | `LosInfo` | Loss of optical signal: anything but 0 means the fibre is not receiving light. The summary says `no LOS` or `NO SIGNAL (LOS)`: light arrives, which says nothing about its level (see optical power). Captures before 2026-11 say `signal OK` for the same thing |
| Optical power | `RxPower`, `TxPower` (dBm) | What the ONT receives from and sends to the fibre, from the FIBRA page. The summary shows it to the whole dB (`Rx -20 dBm`), so an outage's timeline only splits on a real change; `details` has `rx_power_dbm` and `tx_power_dbm` to 0.001 dB. GPON class B+ receivers work from about −8 to −27 dBm. Captures before 2026-11 have none |
| ONT health | `Temp`, `Volt` (mV), `Current` | `details.onu_temp_c`, `onu_voltage_v`, `onu_bias_ma` (laser bias current). On the Livebox seen so far these readings did not change for at least 30 minutes, so a value may be the router's last measurement rather than a live one; compare captures over time before reading much into a single one |
| Internet | `ConnStatus`, `IPAddress`, `ConnError` | Whether the internet connection (VLAN 20 on this ISP) is connected and has an address |
| Uptime | `UpTime` | Seconds since the internet connection was established |

`ok` is true only when the fibre is operational, there is no loss of signal and the
router has an address; the optical readings don't change `ok`. The raw XML responses
(`led_status.xml`, `wan_status.xml`, `pon_status.xml`) are saved for outage captures, not for
periodic ones. After a rejected login it does not try again for 30 minutes.

A failed capture reports one of these fixed errors, with the details (the exception, the
settings file's path) only in the journal:

| Error | Meaning |
|---|---|
| `no router settings` | The settings file is missing or has no `[router]` section |
| `login rejected` | The router refused the username or password |
| `login rejected; the router has locked the login` | The router has locked logins after failed attempts |
| `login failed recently; not retrying until HH:MM` | A login failed less than 30 minutes ago |
| `router not reachable` | Logging in failed: no answer, a timeout or an unexpected reply |
| `reading status failed` | Logged in, but reading the status pages failed |
| `unexpected response` | The status pages could not be understood |

While the router re-registers on the fibre, its web pages can be slow, which is exactly when a
capture matters. Each request may take up to 20 seconds, and the whole capture gives up after
25, so it reports its own error before linemon's `--hook-timeout` (30 s) would stop it. A request
that fails is logged to the journal with how long it waited, never with the password or tokens.

## Data files

All in `/var/lib/linemon`. Times are ISO 8601 in local time with the UTC offset, e.g.
`2026-10-01T16:33:05.256+02:00`.

A power cut can leave the last line of `events.csv`, `minute.csv` or `dns.csv` half written. When
the monitor starts it ends such a line, so the next row isn't glued on to it; the half
row stays in the file and the analyzer and web page skip it, because it has no usable
time or target.

### `events.csv`

| Column | Meaning |
|---|---|
| `time` | For `down`: the first failed probe. For `up`: the first successful probe. Otherwise when it happened. |
| `target` | `link`, `gateway`, `isp_hop1`, `isp_hop2`, `1.1.1.1`, `8.8.8.8`, `9.9.9.9`, `dns_gateway`, `dns_1.1.1.1`, or `monitor` |
| `event` | `down` or `up` for targets. `start`, `stop`, `gateway` (router changed), `unhealthy`, `healthy` or `clock` (the clock stepped) for `monitor`. |
| `duration_s` | On `up` rows: seconds since the first failed probe |
| `detail` | On `down`: the last address that answered. On `up`: the address that answered. On `monitor` rows: the interface and router, and on `start` (since 0.1.0) the linemon version that started, e.g. `iface=eth0 gateway=192.0.2.1 version=0.1.0-3-gabc1234`; for `unhealthy` the reasons ([health](#the-monitors-own-health)); for `clock` the step, e.g. `stepped by +2640 s`. An outage `trim.py` kept across its cut-off has a `down` (or `unhealthy`) row at the cut-off whose detail ends `began <ISO time> before the trim`, plus `, behind the previous router` if it began before a move to another router: the analyzer starts the outage at that time (and leaves the second kind out unless asked for all data), counting only its time since the monitoring began; a later trim keeps the original time. |

### `minute.csv`

One row per target and minute: `minute`, `target`, `sent`, `lost`, `rtt_avg_ms`,
`rtt_max_ms`. Round-trip times are empty for the hop targets (a "Time to live exceeded"
reply carries no round-trip time in `ping`'s output) and the cable check.

### `dns.csv`

What every DNS lookup got, up or down: one row per minute, DNS target and kind of answer, as
`minute`, `target`, `answer`, `count`, e.g. `2026-10-01T16:33:00+02:00,dns_gateway,NXDOMAIN,60`.
A lookup is counted in the minute it ended. The address itself is not kept.

| `answer` | Meaning |
|---|---|
| `NXDOMAIN` | The name doesn't exist: what a random name normally gives |
| `NOERROR/public` | An address on the internet |
| `NOERROR/private` | An address that isn't on the internet, such as the router's own: not a real answer |
| `NOERROR/no-address`, `NOERROR/unreadable` | A reply without an IPv4 address, or one that couldn't be read |
| `SERVFAIL`, `REFUSED`, `RCODE<n>` | An error code; the lookup counts as failed |
| `no-reply` | No reply within 1 second, or the query couldn't be sent; the lookup counts as failed |

### `health.json`

The monitor's current view of its own health, described under [the monitor's own
health](#the-monitors-own-health). Not a history: the history is the `monitor,unhealthy` and
`monitor,healthy` rows in `events.csv`.

### `path.log`

One line at start, after each router change, and hourly: the router, the discovered
hops with how each is probed (`isp_hop1=ttl2:10.20.30.1/echo` for ordinary pings,
`/ttl` for TTL-limited probes), whether NTP is synchronised, and on a Raspberry Pi
the `vcgencmd get_throttled` value (`0x0` means the power supply has been fine).

### `captures.jsonl`

One JSON object per line, as described under [the hook contract](#the-hook-contract),
for example:

```json
{"time": "2026-10-01T17:06:04.120+02:00", "reason": "outage-start", "ok": false,
 "summary": "fibre O5 operational · no LOS · no IP", "uptime_s": null,
 "details": {"gpon_state": 5, "los": false, "conn_status": "Connecting", ...},
 "files": "captures/20261001T170604-outage-start"}
```

### `speedtests.jsonl`

Written by `speedtest.py`, the optional speed test ([README](../README.md#speed-tests-optional)).
One JSON object per line. A `start` line is written and fsynced before a test loads the line,
then a `result` or `error` line when it ends, so a test cut short by a power cut still marks
its window (up to 150 s from its start, reported as *no result*). A test that wasn't run has
one `skipped` line.

```json
{"time":"2026-01-01T12:00:00+01:00","event":"start","trigger":"timer"}
{"time":"2026-01-01T12:00:25+01:00","trigger":"timer","event":"result","start":"2026-01-01T12:00:00+01:00",
 "down_mbps":500.0,"up_mbps":400.0,"ping_ms":3.0,"jitter_ms":0.5,"loaded_down_ms":12.0,"loaded_up_ms":6.0,
 "loss_pct":0.0,"server_id":12345,"server":"Example ISP, Madrid","url":"https://www.speedtest.net/result/c/…"}
{"time":"…","event":"skipped","trigger":"timer","reason":"internet down"}
```

`trigger` is `timer` (the systemd timer), `page` (the page's button) or `manual` (run by hand). A press of the button within 15 minutes of the last test's start (`SPEEDTEST_GAP_S`) runs nothing and records nothing. Speeds are Mbit/s from
Ookla's bytes per second; `ping_ms` is idle latency, `loaded_*_ms` the interquartile mean of
latency while downloading and uploading; `loss_pct` is null when the server couldn't measure
it. `reason` is one of `monitor not reporting`, `monitor cable down`, `ISP router not responding`,
`internet down`; `error` one of `speed test failed`, `speed test timed out`, `unexpected reply`
(details in `journalctl -u linemon-speedtest`).

An internet outage that overlaps a test window (5 s either side) is marked "during a speed test"
on the page and in the report. It still counts like any other outage: the mark says the test
may have caused it, it doesn't decide that it did.

## Limitations

- **One second resolution.** Outages shorter than about 3 seconds are not counted.
- **Hop rate limits.** Routers may rate-limit "Time to live exceeded" replies. A hop
  can then look briefly down on its own, which is why the classification only blames a hop
  that was down for at least half of an internet outage ([Where the path
  broke](#where-the-path-broke)). The hop targets themselves still show those blips, and
  their outage counts are not a measure of the line.
- **Hidden hops.** If the operator hides the hops right after your router, `isp_hop1`
  is further out, and "access network" covers everything up to it.
- **Same building, same power.** The monitor and the ISP router share the same mains.
  A power cut shows up as the monitor stopping, not as an outage.
- **IPv4 only.** IPv6 is not tested.
