"""Self-check for tides.py: month/year rollovers and fail-soft fallbacks. Offline (mocked fetch).
Run: python3 scripts/test_tides.py   -> prints OK or raises."""
import datetime as dt, json, os, sys, tempfile
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tides as T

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
        assert srcs[str(d)] in ("tides4fishing", "previous", "computed"), f"{d}: bad source {srcs[str(d)]}"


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


def main():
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
