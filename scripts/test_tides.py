"""Self-check for tides.py: month/year rollovers and fail-soft fallbacks. Offline (mocked fetch).
Run: python3 scripts/test_tides.py   -> prints OK or raises."""
import datetime as dt, json, os, sys, tempfile
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tides as T
import linz_tides as L

TZ = ZoneInfo("Pacific/Auckland")
WD = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
NAMES = list(T.MONTHS)


def fake_page(y, m, last_day_override=None):
    """A minimal tides4fishing-shaped month table (31 rows like the real page would never have for Feb,
    plus a repeated section) so parsing must cope with bad day numbers."""
    rows = []
    for day in range(1, (last_day_override or 31) + 1):
        try: wd = WD[dt.date(y, m, day).weekday()]
        except ValueError: wd = "Mon"   # deliberately invalid date (e.g. 31 Nov) must be skipped, not raise
        rows.append(f"<td>{day}</td><td>{wd}</td><td>5:56</td><td>am</td><td>8:23</td><td>pm</td>"
                    f"<td>1:0{day % 10}</td><td>am</td><td>2.8</td><td>m</td><td>7:12</td><td>am</td><td>0.5</td><td>m</td>"
                    f"<td>1:31</td><td>pm</td><td>2.9</td><td>m</td><td>7:56</td><td>pm</td><td>0.6</td><td>m</td><td>55</td>")
    repeat = "<td>1</td><td>Mon</td><td>1:00</td><td>am</td>"
    return (f"<div>{NAMES[m - 1]}</div><div>{y}</div><div>{NAMES[m - 1]}, {y}</div><div>DAY</div>"
            f"<div>TIDES FOR MAHURANGI</div><div>SOLUNAR ACTIVITY</div>{''.join(rows)}{repeat}")


def make_fetch(current, fail=False):
    def fetch(url, data=None):
        if fail: raise RuntimeError("TLS reset (mock)")
        if data:
            y, m = int(data[6:10]), int(data[11:13])
            return fake_page(y, m)
        return fake_page(*current)
    return fetch


def valid(tides, srcs, dates):
    for d in dates:
        assert T.clean_day(tides.get(d)) == tides.get(d), f"{d}: invalid tides {tides.get(d)}"
        assert srcs[str(d)] in ("official", "tides4fishing", "previous", "computed"), f"{d}: bad source {srcs[str(d)]}"


def seed_cache(path, end):
    """45 days of realistic turns (M2-ish) ending the day before `end`, as a cache file."""
    t = dt.datetime.combine(end - dt.timedelta(days=45), dt.time(1, 4)); typ = "high"; days = {}
    while t.date() < end:
        days.setdefault(str(t.date()), []).append({"time": t.strftime("%H:%M"), "type": typ,
                                                    "heightM": 2.8 if typ == "high" else 0.6})
        t += T.HALF_TIDE; typ = "low" if typ == "high" else "high"
    json.dump({"days": days}, open(path, "w"))


def run(today, page_month, label):
    now = dt.datetime.combine(today, dt.time(1, 22), TZ)
    dates = [today + dt.timedelta(days=i) for i in range(4)]
    with tempfile.TemporaryDirectory() as tmp:
        cache, out = os.path.join(tmp, "tide_cache.json"), os.path.join(tmp, "forecast.json")
        # 1. site up, current page may still be last month (site clock) -> other months POSTed
        tides, log = T.get_tides(dates, "x", make_fetch(page_month), cache, out, now)
        valid(tides, log["bySource"], dates)
        assert all(v == "tides4fishing" for v in log["bySource"].values()), (label, log)
        # 2. site down, cache from run 1 -> 'previous'
        tides, log = T.get_tides(dates, "x", make_fetch(page_month, fail=True), cache, out, now)
        valid(tides, log["bySource"], dates)
        assert set(log["bySource"].values()) == {"previous"}, (label, log)
        # 3. site down, cache only up to yesterday -> harmonic 'computed'
        seed_cache(cache, today)
        tides, log = T.get_tides(dates, "x", make_fetch(page_month, fail=True), cache, out, now)
        valid(tides, log["bySource"], dates)
        assert set(log["bySource"].values()) == {"computed"}, (label, log)
        # 4. site down, no cache, previous forecast.json with all-computed days (the 1 Dec 2026 failure)
        os.remove(cache)
        json.dump({"days": [{"date": str(d), "tides": tides[d], "tidesSource": "computed"} for d in dates[:2]]}, open(out, "w"))
        tides, log = T.get_tides(dates, "x", make_fetch(page_month, fail=True), cache, out, now)
        valid(tides, log["bySource"], dates)
    print(f"ok  {label}")


LINZ_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "linz")


def day_of(days, y, m, d): return days[dt.date(y, m, d)]


def minutes(t): return int(t["time"][:2]) * 60 + int(t["time"][3:])


def test_linz():
    days, info = L.load(LINZ_DIR)
    assert info["years"] == [2026, 2027, 2028] and not info["problems"], info
    assert dt.date(2026, 12, 2) in days and dt.date(2028, 12, 30) in days
    for d, ts in days.items():                       # every day valid for the page, alternating, heights sane
        assert T.clean_day(ts) == ts, (d, ts)
    # constants must still equal the committed LINZ Secondary Ports table (row 6398 Mahurangi, 6400 Auckland)
    rows = {r[0]: r for r in __import__("csv").reader(open(os.path.join(LINZ_DIR, "NZNA_Secondary-ports-2026-27.csv"), encoding="latin-1"))}
    m, a = rows["6398"], rows["6400"]
    P = L.PORT
    assert (P["hw_min"], P["lw_min"]) == (-10, 0) and m[6] == "-0010" and m[8] == "0000", m
    assert [float(x) for x in m[10:15]] == [P["mhws"], P["mhwn"], P["mlwn"], P["mlws"], P["msl"]] and float(m[15]) == P["ratio"], m
    assert float(a[14]) == L.STD_MSL, a
    # worked example from the LINZ method (Auckland 2 Dec 2026: 0215 3.2 HW ... check against the raw CSV by hand)
    raw = [r for r in __import__("csv").reader(open(os.path.join(LINZ_DIR, "Auckland-2026.csv"), encoding="utf-8-sig")) if r and r[0] == "2" and r[2] == "12"][0]
    assert raw[4:6] == ["02:11", raw[5]]
    hw_h = float(raw[5]); sec = day_of(days, 2026, 12, 2)[0]
    assert sec["type"] == "high" and minutes(sec) == 2 * 60 + 11 - 10 and sec["heightM"] == round(1.7 + 0.89 * (hw_h - 1.94) + 1e-9, 1)
    # classification: lows are lower than their neighbouring highs across day boundaries
    flat = [(d, t) for d in sorted(days) for t in days[d]]
    for (d1, a_), (d2, b_) in zip(flat, flat[1:]):
        assert a_["type"] != b_["type"], (d1, a_, d2, b_)
        hi, lo = (a_, b_) if a_["type"] == "high" else (b_, a_)
        assert hi["heightM"] > lo["heightM"], (d1, a_, d2, b_)
    # daylight saving: wall-clock times, 25 h and 23 h days. 2026 ends Sun 5 Apr, starts Sun 27 Sep; 2027: 4 Apr / 26 Sep; 2028: 2 Apr / 24 Sep
    u = lambda y, mo, d, ts: [dt.datetime.combine(dt.date(y, mo, d), dt.time.fromisoformat(t["time"])).replace(tzinfo=TZ).astimezone(dt.timezone.utc) for t in ts]
    for (y, mo, d, n) in [(2026, 4, 5, None), (2027, 4, 4, 5), (2028, 4, 2, None), (2026, 9, 27, None), (2027, 9, 26, None), (2028, 9, 24, None)]:
        ts = day_of(days, y, mo, d)
        if n: assert len(ts) == n, (y, mo, d, ts)       # 25-hour day can hold five turns
        us = u(y, mo, d, ts)
        gaps = [(b - a).total_seconds() / 3600 for a, b in zip(us, us[1:])]
        assert all(5.2 <= g <= 7.3 for g in gaps), (y, mo, d, gaps)   # real elapsed gaps stay a half tide-cycle (clock jump would show 5.x or 7.x only if mis-applied)
    # the repeated hour: a turn at 02:30 on 4 Apr 2027 would be ambiguous; both readings must resolve in time order
    first = dt.datetime(2027, 4, 4, 2, 30)
    a1 = L._local_to_utc(first, None)
    a2 = L._local_to_utc(first, a1)
    assert (a2 - a1) == dt.timedelta(hours=1)
    try: L._local_to_utc(dt.datetime(2026, 9, 27, 2, 30), None); raise SystemExit("skipped hour accepted")
    except L.LinzError: pass
    # year boundary and leap day: heights and times continue without a gap
    nye = day_of(days, 2026, 12, 31) + day_of(days, 2027, 1, 1)
    assert len(day_of(days, 2026, 12, 31)) >= 3 and len(day_of(days, 2027, 1, 1)) >= 3
    ev = [dt.datetime.combine(d, dt.time.fromisoformat(t["time"])) for d in (dt.date(2026, 12, 31), dt.date(2027, 1, 1)) for t in days[d]]
    assert all(5 <= (b - a).total_seconds() / 3600 <= 7.5 for a, b in zip(ev, ev[1:])), ev
    assert dt.date(2028, 2, 29) in days and len(day_of(days, 2028, 2, 29)) >= 3 and len([d for d in days if d.year == 2028]) == 365
    ev = [dt.datetime.combine(d, dt.time.fromisoformat(t["time"])) for d in (dt.date(2028, 2, 28), dt.date(2028, 2, 29), dt.date(2028, 3, 1)) for t in days[d]]
    assert all(5 <= (b - a).total_seconds() / 3600 <= 7.5 for a, b in zip(ev, ev[1:])), ev
    # a turn shifted across midnight lands on the previous day (HW -10 min): synthetic Auckland high at 00:05
    syn = [(dt.datetime(2027, 6, 2, 18, 0, tzinfo=TZ).astimezone(dt.timezone.utc), 1.0),
           (dt.datetime(2027, 6, 3, 0, 5, tzinfo=TZ).astimezone(dt.timezone.utc), 3.2),
           (dt.datetime(2027, 6, 3, 6, 15, tzinfo=TZ).astimezone(dt.timezone.utc), 0.9)]
    g = L.group_days(L.to_secondary(L.classify(syn)))
    assert g[dt.date(2027, 6, 2)][-1] == {"time": "23:55", "type": "high", "heightM": round(1.7 + 0.89 * (3.2 - 1.94), 1)}, g
    # classification errors are refused, not guessed
    try: L.classify([syn[0], (syn[1][0], 1.0), syn[2]]); raise SystemExit("ambiguous turns accepted")
    except L.LinzError: pass
    # damaged / missing year -> the others still load; nothing raises
    with tempfile.TemporaryDirectory() as tmp:
        import shutil
        for y in (2026, 2027): shutil.copy(os.path.join(LINZ_DIR, f"Auckland-{y}.csv"), tmp)
        open(os.path.join(tmp, "Auckland-2028.csv"), "w").write("garbage\n1,Sa,1,2028,xx:yy,3\n")
        d2, i2 = L.load(tmp)
        assert i2["years"] == [2026, 2027] and i2["problems"] and max(d2) == dt.date(2027, 12, 30), (i2, max(d2))
        assert L.load(os.path.join(tmp, "nope")) == ({}, {"years": [], "problems": []})
    print("ok  LINZ parse / classify / secondary port / DST / year + leap boundaries")


def test_official_primary():
    """LINZ wins over a working scrape; falls back (with scrape or cache) outside the stored years or if files vanish."""
    today = dt.date(2026, 12, 31)
    now = dt.datetime.combine(today, dt.time(1, 22), TZ)
    dates = [today + dt.timedelta(days=i) for i in range(4)]
    with tempfile.TemporaryDirectory() as tmp:
        cache, out = os.path.join(tmp, "tide_cache.json"), os.path.join(tmp, "forecast.json")
        tides, log = T.get_tides(dates, "x", make_fetch((2026, 12)), cache, out, now, linz_dir=LINZ_DIR)
        assert set(log["bySource"].values()) == {"official"} and "fallback" not in log, log
        assert log["linz"]["ok"] and log["linz"]["daysLeft"] > 90 and "warning" not in log["linz"], log["linz"]
        assert "crossCheck" in log["linz"], log["linz"]            # compared against the (fake) scrape; not a failure
        tides, log = T.get_tides(dates, "x", make_fetch((2026, 12), fail=True), cache, out, now, linz_dir=LINZ_DIR)
        assert set(log["bySource"].values()) == {"official"} and not log["ok"], log      # site down: still official
        tides, log = T.get_tides(dates, "x", make_fetch((2026, 12), fail=True), cache, out, now, linz_dir=os.path.join(tmp, "missing"))
        assert set(log["bySource"].values()) == {"previous"} and not log["linz"]["ok"], log   # no LINZ files: old chain
        # outside the stored years -> old chain; and the <90 days warning fires near the end of the data
        late = dt.date(2029, 1, 3); now2 = dt.datetime.combine(late, dt.time(1, 22), TZ)
        tides, log = T.get_tides([late], "x", make_fetch((2029, 1)), cache, out, now2, linz_dir=LINZ_DIR)
        assert log["bySource"][str(late)] == "tides4fishing" and "fallback" in log, log
        near = dt.date(2028, 12, 1); now3 = dt.datetime.combine(near, dt.time(1, 22), TZ)
        tides, log = T.get_tides([near], "x", make_fetch((2028, 12), fail=True), cache, out, now3, linz_dir=LINZ_DIR)
        assert log["bySource"][str(near)] == "official" and "add the next year" in log["linz"]["warning"], log["linz"]
        # a scrape that disagrees by >30 min is a warning only: official still published
        bad = {dt.date.fromisoformat(k): [dict(t, time=f"{(minutes(t) + 50) // 60 % 24:02d}:{(minutes(t) + 50) % 60:02d}") for t in v]
               for k, v in {str(d): L.load(LINZ_DIR)[0][d] for d in dates}.items()}
        T.save_cache(cache, bad, today)
        tides, log = T.get_tides(dates, "x", make_fetch((2026, 12), fail=True), cache, out, now, linz_dir=LINZ_DIR)
        assert set(log["bySource"].values()) == {"official"} and log["linz"]["crossCheck"].get("over30min", 0) > 0, log["linz"]
    print("ok  official primary, fallbacks, <90-day warning, cross-check warning only")


def main():
    test_linz()
    test_official_primary()
    # parse never raises on an impossible day number and reads month from the heading, not the caller
    p = T.parse_tides(fake_page(2026, 11), 2026, 12)
    assert min(p) == dt.date(2026, 11, 1) and max(p) == dt.date(2026, 11, 30), (min(p), max(p))
    p = T.parse_tides(fake_page(2027, 2))
    assert max(p) == dt.date(2027, 2, 28)
    p = T.parse_tides(fake_page(2028, 2))
    assert max(p) == dt.date(2028, 2, 29)
    run(dt.date(2027, 2, 28), (2027, 2), "28 Feb -> 1-3 Mar 2027")
    run(dt.date(2028, 2, 28), (2028, 2), "28 Feb leap year 2028")
    run(dt.date(2026, 11, 30), (2026, 11), "30 Nov -> 1 Dec 2026")
    run(dt.date(2026, 12, 1), (2026, 11), "1 Dec 2026, site still on November")
    run(dt.date(2026, 12, 31), (2026, 12), "31 Dec 2026 -> 1 Jan 2027")
    run(dt.date(2027, 1, 1), (2026, 12), "1 Jan 2027, site still on December")
    print("OK")


if __name__ == "__main__":
    main()
