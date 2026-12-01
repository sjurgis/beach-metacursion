"""Mahurangi Harbour tides that can never block a refresh.

Order per day:
  0. LINZ official Auckland tables (data/linz/*.csv) with LINZ's Mahurangi secondary-port offsets -> "official"
     (see linz_tides.py). Needs no network. Everything below is fallback + cross-check only.
  1. tides4fishing monthly tables (current month page + POSTed other months)           -> "tides4fishing"
  2. data/tide_cache.json - every day ever scraped (real table values)                 -> "previous"
  3. harmonic prediction fitted to the cached table (M2 S2 N2 K2 K1 O1 P1 M4 MS4)      -> "computed"
  4. previous forecast.json for that day (keeps its own source)
  5. half-cycle carry-forward of the last known turns -> "computed"
The scrape still runs every time: it keeps the cache (fallback + harmonic-fit input) fresh and is compared with the
official turns (warning only, never a failure).
Every candidate goes through clean_day(); a day is only accepted when it is valid for validate.py.
"""
import datetime as dt, html, json, math, os, re, sys, time
import linz_tides

MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August",
                                       "September", "October", "November", "December"], 1)}
WD = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
HALF_TIDE = dt.timedelta(hours=6, minutes=12, seconds=37)   # mean semidiurnal half-cycle (M2 / 2)
CACHE_KEEP_DAYS = 120                                       # history kept for the harmonic fit
# constituent speeds, degrees per hour (standard astronomical values)
SPEEDS = {"M2": 28.9841042, "S2": 30.0, "N2": 28.4397295, "K2": 30.0821373, "K1": 15.0410686,
          "O1": 13.9430356, "P1": 14.9589314, "M4": 57.9682084, "MS4": 58.9841042}
EPOCH = dt.datetime(2026, 1, 1)


# ---------- validation ----------
def clean_day(ts):
    """Return a validate.py-safe list of turns, or None."""
    if not isinstance(ts, list): return None
    out, last_m, last_type = [], -1, None
    for t in ts:
        try:
            h, m = (int(x) for x in str(t["time"]).split(":"))
            typ, hm = t["type"], float(t["heightM"])
        except Exception:  # noqa: BLE001
            return None
        mins = h * 60 + m
        if not (0 <= h < 24 and 0 <= m < 60) or typ not in ("high", "low") or not -1 <= hm <= 5: return None
        if mins <= last_m or typ == last_type: return None
        out.append({"time": f"{h:02d}:{m:02d}", "type": typ, "heightM": round(hm, 2)})
        last_m, last_type = mins, typ
    if len(out) < 2 or not any(t["type"] == "high" for t in out): return None
    return out


# ---------- tides4fishing ----------
def parse_tides(page, year=None, month=None):
    """{date: [turns]} from one tides4fishing monthly table. Month/year are read from the table heading
    ("December, 2026"); the args are only a fallback. Bad day numbers are skipped, never raised."""
    t = re.sub(r"(?s)<script.*?</script>|<style.*?</style>", "", page)
    t = html.unescape(re.sub(r"<[^>]+>", "\n", t))
    toks = [x.strip() for x in t.splitlines() if x.strip()]
    head = toks.index("TIDES FOR MAHURANGI")
    for x in reversed(toks[max(0, head - 8):head]):
        m = re.fullmatch(r"([A-Za-z]+),?\s+(\d{4})", x)
        if m and m.group(1).capitalize() in MONTHS:
            year, month = int(m.group(2)), MONTHS[m.group(1).capitalize()]
            break
    if not (year and month): raise ValueError("tide table month not found")
    toks = toks[toks.index("SOLUNAR ACTIVITY", head):]
    days, i, last_day = {}, 0, 0
    while i < len(toks) - 1:
        if toks[i].isdigit() and toks[i + 1] in WD:
            day = int(toks[i]); i += 2
            times, j = [], i
            while j < len(toks) - 1:
                m = re.fullmatch(r"(\d{1,2}):(\d{2})", toks[j])
                if m and toks[j + 1] in ("am", "pm"):
                    h = int(m.group(1)) % 12 + (12 if toks[j + 1] == "pm" else 0)
                    hm = f"{h:02d}:{m.group(2)}"
                    if j + 3 < len(toks) and re.fullmatch(r"\d+\.\d+", toks[j + 2]) and toks[j + 3] == "m":
                        times.append((hm, float(toks[j + 2]))); j += 4
                    else:
                        times.append((hm, None)); j += 2
                else:
                    break
            i = j
            if day <= last_day: break        # the page repeats day rows in later sections: first table wins
            last_day = day
            try:
                key = dt.date(year, month, day)
            except ValueError:
                continue
            days[key] = [(hm, h) for hm, h in times if h is not None]   # first two are sunrise/sunset
        else:
            i += 1
    allh = [h for v in days.values() for _, h in v]
    if not allh: raise ValueError("tide table empty")
    mid = (max(allh) + min(allh)) / 2
    return {d: [{"time": hm, "type": "high" if h > mid else "low", "heightM": h} for hm, h in v]
            for d, v in days.items()}


def scrape(url, months, fetch, log):
    """fetch(url, data=None) -> html. Current page first, then POST fecha=YYYY-MM-01 for any month still missing."""
    tides, errors = {}, []
    try:
        tides.update(parse_tides(fetch(url)))
    except ValueError as e:                     # page changed shape: other months may still parse
        errors.append(f"current: {type(e).__name__}: {e}"[:200])
    except Exception as e:  # noqa: BLE001     # site unreachable: don't wait on more pages
        errors.append(f"current: {type(e).__name__}: {e}"[:200]); months = []
    for y, m in months:
        if any(d.year == y and d.month == m for d in tides): continue
        try:
            got = parse_tides(fetch(url, data=f"fecha={y}-{m:02d}-01"))
            tides.update({d: v for d, v in got.items() if (d.year, d.month) == (y, m)})
        except Exception as e:  # noqa: BLE001
            errors.append(f"{y}-{m:02d}: {type(e).__name__}: {e}"[:200])
    log["ok"] = bool(tides)
    if errors: log["error"] = "; ".join(errors)[:300]
    return tides


# ---------- cache ----------
def load_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f).get("days", {})
        return {dt.date.fromisoformat(k): v for k, v in raw.items() if clean_day(v)}
    except Exception:  # noqa: BLE001
        return {}


def save_cache(path, cache, today):
    keep = {d: v for d, v in cache.items() if (today - d).days <= CACHE_KEEP_DAYS}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"source": "tides4fishing Mahurangi Harbour", "note": "every day scraped; fallback + harmonic fit input",
                   "days": {str(d): keep[d] for d in sorted(keep)}}, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


# ---------- harmonic ----------
def _hours(t): return (t - EPOCH).total_seconds() / 3600


def _basis(x, names):
    row, drow = [1.0], [0.0]
    for n in names:
        w = math.radians(SPEEDS[n]); a = w * x
        row += [math.cos(a), math.sin(a)]; drow += [-w * math.sin(a), w * math.cos(a)]
    return row, drow


def _lstsq(A, b):
    n = len(A[0])
    M = [[sum(r[i] * r[j] for r in A) for j in range(n)] for i in range(n)]
    v = [sum(r[i] * bb for r, bb in zip(A, b)) for i in range(n)]
    for i in range(n): M[i][i] += 1e-9
    for c in range(n):                                   # Gauss-Jordan with partial pivot
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        M[c], M[p], v[c], v[p] = M[p], M[c], v[p], v[c]
        for r in range(n):
            if r != c and M[c][c]:
                f = M[r][c] / M[c][c]
                M[r] = [a - f * bb for a, bb in zip(M[r], M[c])]; v[r] -= f * v[c]
    return [v[i] / M[i][i] for i in range(n)]


def harmonic_fit(known):
    """Fit tide constituents to known high/low turns: h(t_i)=H_i and h'(t_i)=0 (both linear)."""
    ev = [(dt.datetime.combine(d, dt.time.fromisoformat(t["time"])), t["heightM"]) for d, ts in known.items() for t in ts]
    span = (max(e[0] for e in ev) - min(e[0] for e in ev)).days if ev else 0
    if len(ev) < 20 or span < 7: return None
    names = list(SPEEDS) if span >= 25 else ["M2", "S2", "K1", "O1", "M4"]   # need ~a month to split S2/K2, K1/P1
    A, b = [], []
    for t, h in ev:
        row, drow = _basis(_hours(t), names)
        A.append(row); b.append(h); A.append([x * 0.5 for x in drow]); b.append(0.0)  # rad/h scale ~0.5
    return names, _lstsq(A, b)


def harmonic_predict(model, want):
    names, c = model
    h = lambda x: sum(ci * ri for ci, ri in zip(c, _basis(x, names)[0]))
    out = {}
    for d in sorted(want):
        t0 = dt.datetime.combine(d, dt.time()) - dt.timedelta(hours=1)
        x0, step, prev_s, turns = _hours(t0), 1 / 12, None, []
        for k in range(int(26 * 12) + 1):
            x = x0 + k * step
            s = h(x + 1e-3) - h(x - 1e-3)
            if prev_s is not None and (prev_s > 0) != (s > 0):
                lo, hi = x - step, x
                for _ in range(30):
                    m = (lo + hi) / 2
                    if (h(m + 1e-3) - h(m - 1e-3) > 0) == (prev_s > 0): lo = m
                    else: hi = m
                xm = (lo + hi) / 2
                t = EPOCH + dt.timedelta(hours=xm)
                t = (t + dt.timedelta(seconds=30)).replace(second=0, microsecond=0)
                if t.date() == d:
                    turns.append({"time": t.strftime("%H:%M"), "type": "high" if prev_s > 0 else "low",
                                  "heightM": round(h(xm), 1)})
            prev_s = s
        out[d] = turns
    return out


def extrapolate(known, want):
    """Last resort: carry the last known high/low sequence forward one half tide-cycle at a time."""
    ev = sorted((dt.datetime.combine(d, dt.time.fromisoformat(t["time"])), t["type"], t["heightM"])
                for d, ts in known.items() for t in ts)
    if len(ev) < 2 or not want: return {}
    out, last_day = {}, max(want)
    while ev[-1][0].date() <= last_day:
        t, typ, _ = ev[-1]
        ev.append((t + HALF_TIDE, "low" if typ == "high" else "high", ev[-2][2]))
    for t, typ, h in ev:
        if t.date() in want and t.date() not in known:
            out.setdefault(t.date(), []).append({"time": t.strftime("%H:%M"), "type": typ, "heightM": h})
    return out


def previous_forecast(path):
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        return {dt.date.fromisoformat(d["date"]): (d.get("tides"), d.get("tidesSource")) for d in old.get("days", [])}
    except Exception:  # noqa: BLE001
        return {}


# ---------- orchestration ----------
def months_for(dates):
    return sorted({(d.year, d.month) for d in dates})


def get_tides(dates, url, fetch, cache_path, out_path, now, scrape_enabled=True, linz_dir=None):
    """Never raises. Returns ({date: turns}, log) with every requested day valid where at all possible.
    `log` is the tides4fishing (cross-check) entry; `log["linz"]` is the official-source entry."""
    log = {"source": "tides4fishing", "role": "cross-check", "url": url, "at": now.replace(microsecond=0).isoformat(), "ok": False}
    official, llog = {}, {"source": "LINZ", "role": "primary", "at": log["at"], "ok": False}
    try:
        official, info = linz_tides.load(linz_dir) if linz_dir else ({}, {"years": [], "problems": []})
        llog.update({"years": info["years"], "through": info.get("through")})
        if info["problems"]: llog["error"] = "; ".join(info["problems"])[:300]
        if official:
            left = (max(official) - now.date()).days
            llog["daysLeft"] = left
            if left < linz_tides.WARN_DAYS_LEFT:
                llog["warning"] = f"only {max(left, 0)} days of LINZ tide tables left: add the next year to data/linz/"
    except Exception as e:  # noqa: BLE001
        llog["error"] = f"{type(e).__name__}: {e}"[:300]
    llog["ok"] = bool(official) and all(d in official for d in dates)
    log["linz"] = llog
    for k in ("error", "warning"):
        if llog.get(k): print(f"warning: LINZ tides {k}:", llog[k], file=sys.stderr)
    scraped = {}
    if scrape_enabled:
        try:
            scraped = scrape(url, months_for(dates), fetch, log)
        except Exception as e:  # noqa: BLE001
            log["error"] = f"{type(e).__name__}: {e}"[:300]
    if log.get("error"): print("warning: tides4fishing (cross-check/fallback):", log["error"], file=sys.stderr)
    cache = load_cache(cache_path)
    fresh = {d: c for d, v in scraped.items() if (c := clean_day(v))}
    cache.update(fresh)
    try:
        if fresh: save_cache(cache_path, cache, now.date())
    except Exception as e:  # noqa: BLE001
        print("warning: tide cache not saved:", e, file=sys.stderr)

    tides, src = {}, {}
    def take(d, ts, s):
        c = clean_day(ts)
        if c and d not in tides: tides[d] = c; src[d] = s
    for d in dates:
        if d in official: take(d, official[d], "official")
        if d in fresh: take(d, fresh[d], "tides4fishing")
        elif d in cache: take(d, cache[d], "previous")
    todo = [d for d in dates if d not in tides]
    if todo:
        try:
            model = harmonic_fit(cache)
            if model:
                for d, ts in harmonic_predict(model, set(todo)).items(): take(d, ts, "computed")
        except Exception as e:  # noqa: BLE001
            print("warning: harmonic tides:", e, file=sys.stderr)
    todo = [d for d in dates if d not in tides]
    if todo:
        prev = previous_forecast(out_path)
        for d in todo:
            if d in prev:
                ts, s = prev[d]
                take(d, ts, s if s in ("official", "computed") else "previous")
    todo = [d for d in dates if d not in tides]
    if todo:
        base = {**{d: v for d, (ts, _) in previous_forecast(out_path).items() if (v := clean_day(ts))}, **cache, **tides}
        for d, ts in extrapolate(base, set(todo)).items(): take(d, ts, "computed")
    try:   # cross-check: scraped (cache) turns vs official turns for the requested days; warn only
        shared = {d: official[d] for d in dates if d in official and d in cache}
        if shared:
            stats, big = linz_tides.cross_check(shared, cache)
            llog["crossCheck"] = stats
            for d, typ, ot, wt, diff in big:
                print(f"warning: tides4fishing differs from LINZ by {diff} min on {d} ({typ}: official {ot}, site {wt}); keeping official", file=sys.stderr)
            if big: llog["crossCheck"]["over30min"] = len(big)
    except Exception as e:  # noqa: BLE001
        print("warning: tide cross-check:", e, file=sys.stderr)
    missing = [d for d in dates if src.get(d) != "official"]
    if missing: log["fallback"] = {str(d): src.get(d, "none") for d in missing}
    log["bySource"] = {str(d): src.get(d, "none") for d in dates}
    return tides, log
