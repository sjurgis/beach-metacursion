"""Official tides for Mahurangi Harbour from the LINZ Auckland (standard port) tide tables.

LINZ publishes daily high/low water for Auckland as CSV:
  https://static.charts.linz.govt.nz/tide-tables/maj-ports/csv/Auckland%20{YEAR}.csv   (committed in data/linz/)
Mahurangi Harbour is a *secondary port* of Auckland. LINZ's method ("Method to Find Times or Heights of High and
Low Waters", NZ Nautical Almanac 2026-27, linz.govt.nz) is:
  time   = Auckland time of that high/low + the port's mean HW or LW time difference
  height = secondary MSL + range ratio x (Auckland height - Auckland MSL)
Constants below are from the Secondary Ports table (data/linz/NZNA_Secondary-ports-2026-27.csv, row 6398;
scripts/test_tides.py checks that they still match the committed table).

CSV rows: day, weekday, month, year, then up to four (HH:MM, height) pairs with no high/low label, in local
Standard/Daylight clock time (the day is 25 h long when daylight saving ends, so a row can hold 5 turns).
Highs and lows are told apart by comparing each turn's height with its neighbours (across day and year edges).
Nothing here may raise into the caller: load() returns what is valid and a list of problems.
"""
import csv, datetime as dt, glob, os, re
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Pacific/Auckland")
UTC = dt.timezone.utc

STD_MSL = 1.94                       # Auckland (6400) MSL, Secondary Ports table
PORT = {"hw_min": -10, "lw_min": 0,  # Mahurangi Harbour (6398) mean time differences, minutes
        "msl": 1.7, "ratio": 0.89,
        "mhws": 2.9, "mhwn": 2.4, "mlwn": 0.9, "mlws": 0.4}
MIN_GAP, MAX_GAP = dt.timedelta(hours=3), dt.timedelta(hours=9)   # sane spacing between successive turns
WARN_DAYS_LEFT = 90


class LinzError(ValueError):
    pass


def _local_to_utc(naive, prev_utc):
    """Local wall-clock -> UTC. In the repeated hour when daylight saving ends, pick the reading after prev_utc."""
    a = naive.replace(tzinfo=TZ, fold=0)
    if a.astimezone(UTC).astimezone(TZ).replace(tzinfo=None) != naive:
        raise LinzError(f"{naive}: not a real local time")      # skipped hour when daylight saving starts
    u = a.astimezone(UTC)
    if prev_utc is not None and u <= prev_utc:
        u = naive.replace(tzinfo=TZ, fold=1).astimezone(UTC)
    return u


def parse_year(path):
    """[(utc datetime, height)] from one LINZ CSV, validated. Raises LinzError."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    ev, last_date, year, prev_utc = [], None, None, None
    for r in rows:
        if len(r) < 4 or not r[0].strip().isdigit() or not r[3].strip().isdigit(): continue   # header lines
        day, mon, yr = int(r[0]), int(r[2]), int(r[3])
        try: date = dt.date(yr, mon, day)
        except ValueError as e: raise LinzError(f"{path}: bad date {r[:4]}: {e}")
        if year is None: year = yr
        if yr != year: raise LinzError(f"{path}: mixed years {year}/{yr}")
        if last_date is None and date != dt.date(yr, 1, 1): raise LinzError(f"{path}: does not start on 1 Jan")
        if last_date is not None and (date - last_date).days != 1: raise LinzError(f"{path}: gap before {date}")
        last_date = date
        cells, n = r[4:], 0
        for i in range(0, len(cells) - 1, 2):
            tm, h = cells[i].strip(), cells[i + 1].strip()
            if not tm and not h: continue
            m = re.fullmatch(r"(\d{2}):(\d{2})", tm)
            if not m: raise LinzError(f"{path}: {date}: bad time {tm!r}")
            try: hv = float(h)
            except ValueError: raise LinzError(f"{path}: {date}: bad height {h!r}")
            if not -1 <= hv <= 6: raise LinzError(f"{path}: {date}: height {hv} out of range")
            naive = dt.datetime.combine(date, dt.time(int(m.group(1)), int(m.group(2))))
            u = _local_to_utc(naive, prev_utc)
            if prev_utc is not None and not MIN_GAP <= u - prev_utc <= MAX_GAP:
                raise LinzError(f"{path}: {date} {tm}: odd gap {u - prev_utc} after previous turn")
            ev.append((u, hv)); prev_utc = u; n += 1
        if n < 3: raise LinzError(f"{path}: {date}: only {n} turns")
    if year is None or last_date != dt.date(year, 12, 31): raise LinzError(f"{path}: does not end on 31 Dec")
    return year, ev


def classify(ev):
    """[(utc, height, 'high'|'low')] by comparing each turn with its neighbours; must alternate."""
    out = []
    for i, (u, h) in enumerate(ev):
        nb = [ev[j][1] for j in (i - 1, i + 1) if 0 <= j < len(ev) and abs(ev[j][0] - u) <= MAX_GAP]
        if not nb: raise LinzError(f"{u}: isolated turn")
        if all(h > x for x in nb): typ = "high"
        elif all(h < x for x in nb): typ = "low"
        else: raise LinzError(f"{u.astimezone(TZ)}: cannot tell high from low (h={h}, neighbours {nb})")
        if out and out[-1][2] == typ and u - out[-1][0] <= MAX_GAP: raise LinzError(f"{u.astimezone(TZ)}: two {typ}s in a row")
        out.append((u, h, typ))
    return out


def to_secondary(turns, port=PORT, std_msl=STD_MSL):
    """Apply the LINZ secondary-port method. -> [(utc, height, type)] (heights to 0.1 m, like the source)."""
    out = []
    for u, h, typ in turns:
        off = port["hw_min"] if typ == "high" else port["lw_min"]
        hh = port["msl"] + port["ratio"] * (h - std_msl)
        out.append((u + dt.timedelta(minutes=off), round(hh + 1e-9, 1), typ))
    return out


def group_days(turns):
    """{date: [{'time','type','heightM'}]} by local date of the (already shifted) turns."""
    days = {}
    for u, h, typ in turns:
        l = u.astimezone(TZ)
        days.setdefault(l.date(), []).append({"time": l.strftime("%H:%M"), "type": typ, "heightM": h})
    return days


def load(directory):
    """-> (days {date: turns}, info). Never raises. `days` only holds dates whose neighbours are also in the data
    (so a shifted turn can't be missing from the first/last day of a run of years)."""
    info = {"years": [], "problems": []}
    years = {}
    for p in sorted(glob.glob(os.path.join(directory or "", "Auckland-*.csv"))):
        try:
            y, ev = parse_year(p); years[y] = ev
        except Exception as e:  # noqa: BLE001
            info["problems"].append(f"{os.path.basename(p)}: {e}"[:200])
    if not years: return {}, info
    days = {}
    ys = sorted(years)
    runs, cur = [], [ys[0]]
    for y in ys[1:]:
        if y == cur[-1] + 1: cur.append(y)
        else: runs.append(cur); cur = [y]
    runs.append(cur)
    for run in runs:
        try:
            chain = classify([e for y in run for e in years[y]])
            g = group_days(to_secondary(chain))
        except Exception as e:  # noqa: BLE001
            info["problems"].append(f"years {run[0]}-{run[-1]}: {e}"[:200]); continue
        lo, hi = dt.date(run[0], 1, 1) + dt.timedelta(days=1), dt.date(run[-1], 12, 31) - dt.timedelta(days=1)
        for d, ts in g.items():
            if lo <= d <= hi: days[d] = ts
        info["years"] += run
    info["through"] = max(days).isoformat() if days else None
    return days, info


def cross_check(official, other, limit_min=30):
    """Compare official turns with another source on shared dates. Each official turn is matched to the nearest
    turn of the same type within 3 h (on that day or the neighbouring days). -> stats dict, plus a list of
    (date, type, official_time, other_time, minutes) beyond limit_min."""
    flat = sorted((dt.datetime.combine(d, dt.time.fromisoformat(t["time"])), t["type"], t["heightM"])
                  for d, ts in other.items() for t in ts)
    dm, dh, big, unmatched = [], [], [], 0
    for d in sorted(set(official) & set(other)):
        for t in official[d]:
            when = dt.datetime.combine(d, dt.time.fromisoformat(t["time"]))
            near = [(abs((w - when).total_seconds()) / 60, w, h) for w, typ, h in flat
                    if typ == t["type"] and abs((w - when).total_seconds()) <= 3 * 3600]
            if not near: unmatched += 1; continue
            _, w, h = min(near)
            diff = (w - when).total_seconds() / 60            # other minus official; + = other is later
            dm.append(diff); dh.append(h - t["heightM"])
            if abs(diff) > limit_min: big.append((str(d), t["type"], t["time"], w.strftime("%H:%M"), round(diff)))
    stats = {"days": len(set(official) & set(other)), "turns": len(dm), "unmatched": unmatched}
    if dm:
        stats.update({"meanMinDiff": round(sum(dm) / len(dm), 1), "meanAbsMinDiff": round(sum(map(abs, dm)) / len(dm), 1),
                      "maxAbsMinDiff": round(max(map(abs, dm))), "meanHeightDiffM": round(sum(dh) / len(dh), 2),
                      "meanAbsHeightDiffM": round(sum(map(abs, dh)) / len(dh), 2),
                      "maxAbsHeightDiffM": round(max(map(abs, dh)), 2)})
    return stats, big
