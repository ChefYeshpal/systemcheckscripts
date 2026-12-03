# systemcheckscripts

Small scripts that watch how a Linux laptop/desktop behaves over time: battery life, power draw, CPU temperature and load, memory, disk. Monitoring is plain bash (reads `/proc` and `/sys`, almost no CPU or memory use); analysis and graphs are a separate Python script you run when you want to look at the data.

No data is sent anywhere. Everything is stored locally as CSV files.

## Layout

```
systemcheckscripts/
├── startup.sh          start/stop/status for all monitors at once
├── battery.sh          battery %, power draw (W), health, cycles, AC state
├── cpu.sh              CPU temperature, usage, frequency, load, fan speed
├── memory.sh           RAM and swap usage
├── disk.sh             disk space and read/write throughput
├── archive.sh          gzip old logs to save space (bash)
├── lib/common.sh       shared code (the start/stop/log machinery)
├── analyze/
│   ├── report.py       numbers + graphs for recent days
│   ├── trends.py       long-term trends, forecasts, usage heatmaps
│   └── requirements.txt
├── logs/               CSV logs, one folder per monitor (git-ignored)
│   └── rollup/         small daily/hourly/session summaries made by trends.py
└── reports/            generated graphs (git-ignored)
```

## Quick start

```bash
./startup.sh                  # start every monitor in the background
./startup.sh status           # see what's running
./startup.sh summary          # quick numbers from today's logs
./startup.sh report           # graph + numbers (needs python, see below)
./startup.sh trends           # long-term trends and forecasts (needs python, see below)
./startup.sh stop             # stop everything
```

Log for a fixed amount of time (a bare number means minutes):

```bash
./startup.sh start --for 2h
./battery.sh runfor 30        # just the battery, for 30 minutes
```

Every monitor can also be used on its own: `./battery.sh help`.

| Command | What it does |
| --- | --- |
| `start [--interval N] [--for D]` | start logging in the background |
| `runfor D` | same as `start --for D` |
| `stop` | stop the background logger |
| `status` / `runtime` | is it running, and for how long |
| `once` | take one reading and print it, without logging |
| `showlog` | print today's CSV |
| `summary` | quick numbers from today's CSV |

Intervals take seconds or a suffix: `--interval 30`, `--interval 5m`. Defaults: battery 60s, cpu 30s, memory 60s, disk 300s.

## What gets recorded

Each monitor writes `logs/<name>/YYYYMMDD_<name>.csv` (one file per local day, so a run that crosses midnight just continues in the next file). The first column is always `timestamp`.

| Monitor | Columns |
| --- | --- |
| battery | `percent, status, power_w, energy_wh, energy_full_wh, health_pct, cycle_count, voltage_v, ac_online` |
| cpu | `temp_c, usage_pct, freq_mhz, load1, fan_rpm` |
| memory | `mem_used_pct, mem_used_mb, mem_available_mb, swap_used_mb` |
| disk | `used_pct, used_gb, avail_gb, read_kbps, write_kbps` |

Anything your hardware doesn't report (for example fan speed) is left blank.

## Graphs and numbers (Python)

Python is only used for analysis, never for monitoring.

### How to use venv for python
1. Have python3 installed, and also remember to install python3-venv (on Ubuntu 24.04: `python3.12-venv`)
2. Create your venv "folder" with `python3 -m venv venv`
3. Activate your venv environment with `source venv/bin/activate`
4. Install what the report needs with `pip install -r analyze/requirements.txt`
5. Do your work.
6. To exit the environment, use `deactivate`

Then:

```bash
./startup.sh report                  # last 24 hours
./startup.sh report --days 7         # last week
./startup.sh report --all            # everything in logs/
./startup.sh report --show           # open the graph in a window too
```

(`startup.sh report` uses `venv/bin/python` automatically if it exists. You can also run `python analyze/report.py` directly.)

It prints a summary (battery drain rate in %/hour, average watts, discharge sessions, temperatures, memory, disk) and saves a multi-panel graph to `reports/`.

## Long-term trends (weeks and months)

`report.py` looks at the last day or so, minute by minute. `trends.py` zooms out to one point per day or week, so you can see how the machine is aging.

```bash
./startup.sh trends                  # refresh the summaries, print trends, save graphs
./startup.sh trends --days 90        # graph only the last 90 days
./startup.sh trends --no-plot        # numbers only
./startup.sh trends --rebuild        # rebuild the summaries from the raw logs
./startup.sh archive                 # gzip logs older than 30 days (--dry-run to preview)
```

What it reports (all in one summary, plus two graphs in `reports/`):

- **Battery health**, read only near full charge (the gauge is unreliable when the battery is low), with a straight-line trend and a rough "reaches 50% around ..." forecast.
- **Measured capacity:** the energy actually drawn (watts x time) per percent drained, per discharge session. It does not depend on the gauge's own estimate, so it separates battery wear from how hard you were working the laptop. Readings below 5% are ignored.
- **Cooling:** daily 95th-percentile CPU temperature, temperature at a comparable 20-60% CPU load, and the share of time above 90 °C. If the same load runs hotter month after month, suspect dust or dried paste.
- **Usage:** hours on battery vs plugged in, and weekday-by-hour heatmaps of CPU usage and power draw.
- **Disk:** free space trend and a rough "full in N days" estimate.
- **RAM and swap:** daily average and peak.

How it works: `trends.py` reads every raw log (including `.csv.gz`) and boils it down into three small files in `logs/rollup/` (`daily.csv`, `hourly.csv`, `sessions.csv`). Rows for days whose raw logs are gone are kept, so you can compress, move or delete old raw logs without losing the history. Trends use a robust fit (Theil-Sen), so one odd reading barely moves them. Forecasts need real data: about 4 weeks for battery health, a week for disk space, and the "first week" comparisons appear after 2 weeks.

Raw logs are roughly 0.3 MB per day (about 100 MB a year at the default intervals). `archive.sh` shrinks old ones about 4x without deleting anything; `report.py` and `trends.py` read the compressed files directly. After updating the scripts, run `./startup.sh trends --rebuild` once so the summaries are recomputed with the new code.

## Run at login

Logging only builds a useful history if it runs all the time. `startup.sh start` does nothing when the loggers are already running, so it is safe to call as often as you like.

- **bspwm** (or any window manager): add this line to `~/.config/bspwm/bspwmrc`, adjusting the path:
  ```bash
  ~/path/to/systemcheckscripts/startup.sh start >/dev/null 2>&1 &
  ```
- **GNOME / KDE:** add `/full/path/to/systemcheckscripts/startup.sh start` in **Startup Applications**.
- **Any desktop, via cron** (`crontab -e`): `@reboot /full/path/to/systemcheckscripts/startup.sh start`

Optionally archive old logs once a week: `0 4 * * 0 /full/path/to/systemcheckscripts/archive.sh` in your crontab.

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `SCS_LOG_DIR` | `./logs` | where the CSVs go |
| `SCS_RUN_DIR` | `./.run` | pid/state files |
| `SCS_BATTERY` | all `BAT*` | pin one battery, e.g. `BAT0` |
| `SCS_DISK_PATH` | `/` | which filesystem `disk.sh` measures |

## Notes

- Linux only (uses `/proc` and `/sys`). Needs bash 4.2+ (any current Ubuntu).
- `notify-send` is optional; if present you get a desktop notification when a timed run finishes.
- Adding a new monitor: copy `memory.sh`, change the name, header and `mon_sample`, and add it to `MONITORS` in `startup.sh`.
