#!/usr/bin/env python3
"""Fetch fresh forecasts and rewrite data/forecast.json (stdlib only).

Sources:
  wind          hourly slots 06-20; vector blend of met.no (smoothed over +-1 h) and Open-Meteo, equal weight
  UV index      Open-Meteo hourly uv_index (WHO scale); omitted on a slot when the model value is missing
  weather       met.no locationforecast 2.0 (compact) sky/temp; Open-Meteo gusts + rain probability
  swell, sea    Open-Meteo marine: Kawau Bay (inner) and off Te Arai (open coast)
  sun           Open-Meteo daily sunrise/sunset
  tides         tides4fishing.com Mahurangi Harbour table
  rain history  data/rain_history.json: home-station rain totals per run + Open-Meteo past hours (scripts/rain_history.py)
  water quality Safeswim https://safeswim.org.nz/api/locations (fail soft: omit if unreachable)

Usage:  python3 scripts/update_forecast.py [--days 4] [--start YYYY-MM-DD] [--out data/forecast.json]
Then:   python3 scripts/validate.py
See data/SCHEMA.md for the file format.
"""
import argparse, time, os, datetime as dt, html, json, math, re, sys, urllib.request
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tides as tides_mod  # noqa: E402

TZ = ZoneInfo("Pacific/Auckland")
UA = "snells-beach-site/1.0 github.com/sjurgis/snells-beach"
LAT, LON = -36.42, 174.73                 # Snells Beach
INNER = (-36.42, 174.80)                  # Kawau Bay (Open-Meteo snaps to -36.458, 174.875)
OPEN = (-36.13, 174.85)                   # off Te Arai (snaps to -36.125, 174.875)
SLOT_HOURS = list(range(6, 21))          # hourly 06:00-20:00 local
SWELL_HOURS = [6, 9, 12, 15, 18]
MS_TO_KN = 1.943844
TIDE_URL = "https://tides4fishing.com/nz/auckland/mahurangi-harbour"



SAFESWIM_URL = "https://safeswim.org.nz/api/locations"
SAFESWIM_ALERT = {"RED", "RED+", "BLACK"}  # official about page: red = high risk / exceeds guidelines; black = wastewater overflow


def collect_safeswim(now):
    """Current Safeswim water quality for beaches that have a slug in beaches.json. None if the API fails."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "beaches.json")
        beaches = json.load(open(path, encoding="utf-8")).get("beaches") or []
    except Exception as e:
        print("warning: safeswim: beaches.json:", e, file=sys.stderr)
        return None
    try:
        req = urllib.request.Request(SAFESWIM_URL, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        locs = {loc["slug"]: loc for loc in (data.get("locations") or []) if loc.get("slug")}
        if not locs:
            print("warning: safeswim: empty location list", file=sys.stderr)
            return None
    except Exception as e:
        print("warning: safeswim:", e, file=sys.stderr)
        return None
    out = {}
    for b in beaches:
        slug = b.get("safeswim")
        if not slug:
            continue
        loc = locs.get(slug)
        if not loc:
            print(f"warning: safeswim: no location for slug {slug}", file=sys.stderr)
            continue
        quality = (loc.get("state") or {}).get("quality")
        if not quality:
            continue  # unknown: show nothing rather than invent a status
        if quality in ("RED", "RED+"):
            label = "Not suitable for swimming"
        elif quality == "BLACK":
            label = "Wastewater overflow — stay out of the water"
        elif quality == "GREEN":
            label = "Suitable for swimming"
        else:
            label = quality  # don't invent wording for an unexpected code
        out[b["id"]] = {
            "slug": slug,
            "name": loc.get("name") or slug,
            "quality": quality,
            "alert": quality in SAFESWIM_ALERT,
            "label": label,
            "url": f"https://safeswim.org.nz/locations/{slug}",
        }
    return {
        "updated": now.replace(microsecond=0).isoformat(),
        "source": {"what": "Water quality", "name": "Safeswim", "url": "https://safeswim.org.nz/"},
        "beaches": out,
    }


def get(url, raw=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA if "met.no" in url else
                                               "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "ignore")
    return body if raw else json.loads(body)


def sky(symbol):
    s = symbol or ""
    if "thunder" in s: return "storm"
    if "showers" in s: return "showers"
    if "rain" in s or "sleet" in s or "snow" in s: return "rain"
    if s.startswith("partlycloudy"): return "partly"
    if s.startswith("clearsky") or s.startswith("fair"): return "sun"
    if s.startswith("fog"): return "fog"
    if s: return "cloud"
    return None


TIDE_TRIES = 3


def fetch_page(url, data=None, tries=TIDE_TRIES):
    """GET (or form POST) with a short backoff; tides4fishing sometimes resets the TLS connection."""
    errs = []
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data.encode() if data else None, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001 - network errors of every kind
            errs.append(f"{type(e).__name__}: {e}"[:160])
            if i < tries - 1: time.sleep(3 * (i + 1))
    raise RuntimeError("; ".join(errs))


def fetch_tides(dates, out_path, now):
    """Tides never abort the run (see tides.py for the fallback order)."""
    cache = os.path.join(os.path.dirname(os.path.abspath(out_path)), "tide_cache.json")
    linz_dir = os.path.join(os.path.dirname(os.path.abspath(out_path)), "linz")
    return tides_mod.get_tides(dates, TIDE_URL, fetch_page, cache, out_path, now,
                               scrape_enabled=not os.environ.get("TIDES_OFFLINE"), linz_dir=linz_dir)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=4)
    ap.add_argument("--start", help="first day YYYY-MM-DD (default today in Pacific/Auckland)")
    ap.add_argument("--out", default="data/forecast.json")
    a = ap.parse_args()
    now = dt.datetime.now(TZ)
    start = dt.date.fromisoformat(a.start) if a.start else now.date()
    dates = [start + dt.timedelta(days=k) for k in range(a.days)]
    end = dates[-1]

    met = get(f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={LAT}&lon={LON}")
    metno = {}
    for ts in met["properties"]["timeseries"]:
        t = dt.datetime.fromisoformat(ts["time"].replace("Z", "+00:00")).astimezone(TZ)
        d = ts["data"]; inst = d["instant"]["details"]
        nx = d.get("next_1_hours") or d.get("next_6_hours") or {}
        hours = 1 if "next_1_hours" in d else 6
        rain = nx.get("details", {}).get("precipitation_amount")
        metno[t.replace(minute=0, second=0, microsecond=0)] = {
            "windDirDeg": round(inst["wind_from_direction"]),
            "windKn": round(inst["wind_speed"] * MS_TO_KN, 1),
            "airC": round(inst["air_temperature"], 1),
            "cloudPct": round(inst.get("cloud_area_fraction", 0)),
            "rainMm": None if rain is None else round(rain / hours, 1),
            "sky": sky(nx.get("summary", {}).get("symbol_code")),
            "step": hours,
        }

    om = get("https://api.open-meteo.com/v1/forecast?"
             f"latitude={LAT}&longitude={LON}&timezone=Pacific%2FAuckland&wind_speed_unit=kn"
             f"&start_date={start}&end_date={end}"
             "&hourly=wind_speed_10m,wind_direction_10m,wind_gusts_10m,precipitation,precipitation_probability,temperature_2m,cloud_cover,weather_code,uv_index"
             "&daily=sunrise,sunset,temperature_2m_max")
    oh = om["hourly"]; ohi = {t: i for i, t in enumerate(oh["time"])}

    mar = get("https://marine-api.open-meteo.com/v1/marine?"
              f"latitude={INNER[0]},{OPEN[0]}&longitude={INNER[1]},{OPEN[1]}&cell_selection=sea"
              "&hourly=swell_wave_height,swell_wave_period,swell_wave_direction,wave_height,wave_period,wave_direction,sea_surface_temperature"
              f"&timezone=Pacific%2FAuckland&start_date={start}&end_date={end}")
    inner, open_ = mar[0]["hourly"], mar[1]["hourly"]

    tides, tide_log = fetch_tides(dates, a.out, now)

    def wmo_sky(code):
        if code is None: return None
        if code >= 95: return "storm"
        if code >= 80: return "showers"
        if code >= 51: return "rain"
        if code >= 45: return "fog"
        if code == 3: return "cloud"
        if code in (1, 2): return "partly"
        return "sun"

    days = []
    for di, d in enumerate(dates):
        slots = []
        for h in SLOT_HOURS:
            t = dt.datetime(d.year, d.month, d.day, h, tzinfo=TZ)
            key = f"{d}T{h:02d}:00"
            # met.no: smooth over h-1..h+1 while it is hourly; after ~2.5 days it is 6-hourly, use the exact step only
            mn = [metno[k] for k in (t - dt.timedelta(hours=1), t, t + dt.timedelta(hours=1))
                  if k in metno and metno[k]["step"] == 1]
            if not mn and t in metno:
                mn = [metno[t]]
            om_i = ohi.get(key)
            om_w = None
            if om_i is not None and oh["wind_speed_10m"][om_i] is not None:
                om_w = (oh["wind_direction_10m"][om_i], oh["wind_speed_10m"][om_i])
            if not mn and om_w is None:
                continue
            # Blend direction as a vector mean (met.no smoothed vs Open-Meteo, equal weight); speed = plain mean.
            models, u, v, spd = {}, 0.0, 0.0, []
            if mn:
                mu = sum(math.sin(math.radians(x["windDirDeg"])) * x["windKn"] for x in mn) / len(mn)
                mv = sum(math.cos(math.radians(x["windDirDeg"])) * x["windKn"] for x in mn) / len(mn)
                mk = sum(x["windKn"] for x in mn) / len(mn)
                md = math.degrees(math.atan2(mu, mv)) % 360
                models["metno"] = [round(md), round(mk, 1)]
                u += math.sin(math.radians(md)) * mk; v += math.cos(math.radians(md)) * mk; spd.append(mk)
            if om_w:
                models["openmeteo"] = [round(om_w[0]), round(om_w[1], 1)]
                u += math.sin(math.radians(om_w[0])) * om_w[1]; v += math.cos(math.radians(om_w[0])) * om_w[1]; spd.append(om_w[1])
            kn = sum(spd) / len(spd)
            wdir = round(math.degrees(math.atan2(u, v)) % 360) if (u or v) else (models.get("metno") or models["openmeteo"])[0]
            exact = metno.get(t)
            rain = []
            if exact and exact["step"] == 1 and exact.get("rainMm") is not None: rain.append(exact["rainMm"])
            if om_i is not None and oh["precipitation"][om_i] is not None: rain.append(oh["precipitation"][om_i])
            slot = {"time": f"{h:02d}:00", "windDirDeg": wdir % 360, "windKn": round(kn, 1)}
            if om_i is not None and oh["wind_gusts_10m"][om_i] is not None:
                slot["gustKn"] = round(max(oh["wind_gusts_10m"][om_i], kn), 1)
            if rain: slot["rainMm"] = round(sum(rain) / len(rain), 1)
            if om_i is not None and oh["precipitation_probability"][om_i] is not None:
                slot["rainProbPct"] = round(oh["precipitation_probability"][om_i])
            uvs = oh.get("uv_index") or []
            if om_i is not None and om_i < len(uvs) and uvs[om_i] is not None:
                slot["uvIndex"] = round(float(uvs[om_i]), 1)
            if exact and exact["step"] == 1:
                slot.update({"airC": exact["airC"], "cloudPct": exact["cloudPct"]})
                if exact.get("sky"): slot["sky"] = exact["sky"]
            elif om_i is not None:
                slot.update({"airC": round(oh["temperature_2m"][om_i], 1), "cloudPct": round(oh["cloud_cover"][om_i])})
                sk = wmo_sky(oh["weather_code"][om_i])
                if sk: slot["sky"] = sk
            slot["src"] = "+".join(k for k in ("metno", "openmeteo") if k in models)
            slot["models"] = models
            slots.append(slot)
        swell = []
        for h in SWELL_HOURS:
            key = f"{d}T{h:02d}:00"
            if key not in inner["time"]: continue
            i = inner["time"].index(key); j = open_["time"].index(key)
            swell.append({"time": f"{h:02d}:00",
                          "open": {"swellM": open_["swell_wave_height"][j], "periodS": open_["swell_wave_period"][j],
                                   "dirDeg": open_["swell_wave_direction"][j], "waveM": open_["wave_height"][j]},
                          "inner": {"waveM": inner["wave_height"][i], "periodS": inner["wave_period"][i],
                                    "dirDeg": inner["wave_direction"][i]}})
        sst = [inner["sea_surface_temperature"][k] for k, t in enumerate(inner["time"])
               if t.startswith(str(d)) and 9 <= int(t[11:13]) <= 18 and inner["sea_surface_temperature"][k] is not None]
        di_om = om["daily"]["time"].index(str(d))
        day = {"date": str(d),
               "sunrise": om["daily"]["sunrise"][di_om][11:16],
               "sunset": om["daily"]["sunset"][di_om][11:16],
               "airMaxC": om["daily"]["temperature_2m_max"][di_om],
               "waterTempC": round(sum(sst) / len(sst), 1) if sst else None,
               "tides": tides.get(d, []),
               **({"tidesSource": tide_log["bySource"][str(d)]} if tide_log["bySource"].get(str(d)) in ("official", "tides4fishing", "previous", "computed") else {}),
               "slots": slots, "swell": swell}
        if d.weekday() >= 5:
            day["traffic"] = {"level": "busy",
                              "note": "Weekend: expect queues through Matakana village, worst late morning to mid-afternoon"}
        if day["waterTempC"] is None: del day["waterTempC"]
        days.append(day)

    out = {
        "schemaVersion": 1,
        "updated": now.replace(microsecond=0).isoformat(),
        "timezone": "Pacific/Auckland",
        "location": {"name": "Snells Beach", "lat": LAT, "lon": LON},
        "sources": [
            {"what": "Wind & weather (blended)", "name": "met.no Locationforecast (Snells Beach)",
             "url": f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={LAT}&lon={LON}",
             "issued": dt.datetime.fromisoformat(met["properties"]["meta"]["updated_at"].replace("Z", "+00:00")).astimezone(TZ).replace(microsecond=0).isoformat()},
            {"what": "Wind (blended), gusts, rain chance, sun, UV index", "name": "Open-Meteo forecast (best match)", "url": f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"},
            {"what": "Swell & sea temp", "name": "Open-Meteo Marine (Kawau Bay; off Te Ārai)", "url": "https://open-meteo.com/en/docs/marine-weather-api"},
            ({"what": "Tides", "name": "LINZ official tide tables (Auckland), adjusted for Mahurangi Harbour"
              + (" (some days from the harbour's tide pattern instead)" if set(tide_log["bySource"].values()) - {"official"} else ""),
              "url": "https://www.linz.govt.nz/products-services/tides-and-tidal-streams"}
             if "official" in tide_log["bySource"].values() else
             {"what": "Tides", "name": "tides4fishing Mahurangi Harbour" + (
                     " (some days estimated from the harbour's tide pattern)" if "computed" in tide_log["bySource"].values() else
                     " (site unreachable this run: using the saved table)" if "previous" in tide_log["bySource"].values() else ""),
              "url": TIDE_URL}),
        ],
        "days": days,
        "fetchLog": [tide_log.pop("linz"), tide_log],
    }
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from observations import collect, live_line
        obs, osrc = collect(now)
    except Exception as e:  # live obs must never break the forecast
        print("warning: observations:", e, file=sys.stderr)
        obs, osrc, live_line = None, None, (lambda o: "Live: no station readings right now.")
    if obs:
        out["observations"] = obs; out["sources"].append(osrc)
    # water quality is best-effort: a failed Safeswim fetch must not break the forecast
    wq = collect_safeswim(now)
    if wq:
        out["safeswim"] = wq
        out["sources"].append(wq["source"])
        print(f"safeswim: {sum(1 for v in wq['beaches'].values() if v.get('alert'))} alert(s), {len(wq['beaches'])} mapped")
    with open(os.path.join(os.path.dirname(a.out) or ".", "live.txt"), "w", encoding="utf-8") as f:
        f.write(live_line(obs) + "\n")
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"wrote {a.out}: {len(days)} days, updated {out['updated']}")
    # rolling 48 h rain history for the header heatline; never breaks the forecast run
    try:
        from rain_history import update as rain_update
        rh = rain_update(os.path.join(os.path.dirname(a.out) or ".", "rain_history.json"), obs, now)
        print(f"wrote rain_history.json: {len(rh['hours'])} hours ({sum(h['src'] == 'station' for h in rh['hours'])} from stations)")
    except Exception as e:
        print("warning: rain_history.json:", e, file=sys.stderr)
    try:
        from observations import API_CALLS
        print(f"PWS API calls this run: {sum(API_CALLS.values())} " + json.dumps(API_CALLS, sort_keys=True))
    except Exception:  # noqa: BLE001
        pass
    # tiny 3-pick summary for the wall screen, scored by app.js itself; never breaks the forecast run
    try:
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        r = subprocess.run(["node", os.path.join(here, "summary.js"), "--out",
                            os.path.join(os.path.dirname(a.out) or ".", "summary.json")],
                           capture_output=True, text=True, timeout=60)
        print((r.stdout or "").strip() or f"warning: summary.js: {(r.stderr or '').strip()[-300:]}")
    except Exception as e:
        print("warning: summary.json:", e, file=sys.stderr)


if __name__ == "__main__":
    main()
