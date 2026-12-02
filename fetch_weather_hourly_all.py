#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""법인별 시간별 기온·습도 — 실시간(15분~H+1) · 일 사용량 예측을 WA 밖으로 넓힐 때 쓰는 외생요인.

왜(2026-12-02 전사 확대): 기존 fetch_weather_hourly.py 는 WA 한 곳만(시간대 Europe/Warsaw 고정) 받는다.
  이 스크립트는 **그 파일은 건드리지 않고**, 다른 법인을 같은 형식으로 받는다 — 실시간 모델을 다른 법인으로 넓힐 때
  파일 이름만 바꿔 같은 적재 코드를 쓸 수 있게 하려는 것이다. 예보(앞으로 72시간)는 따로 한 파일에 모은다.

산출(data/)
  weather_hourly_<법인 소문자>.csv   ts,temp_c,rh_pct,ah_gkg          ERA5 실황(확정분만 · WA 파일과 같은 형식 · ts = 현지시)
  weather_hourly_fc.csv              plant,ts,temp_c,rh_pct,ah_gkg,issued   지난 7일(분석값 — 실황이 확정되기 전 공백을 메운다) + 앞으로 72시간 예보 · 매 실행마다 새로 씀
사용  python fetch_weather_hourly_all.py [--plants GM2,HD,HG,MIH,MIL,GM1] [--fc-plants (기본 = plants + WA)] [--start 2025-01-01]
      처음에는 --start 부터, 다음부터는 마지막 시각 7일 전부터만 다시 받는다.
주의  GitHub Actions 에서 실행(requests 필요). 사내망에서는 실행되지 않는다. WA 실황은 기존 스크립트가 계속 맡는다.
"""
import argparse, csv, json, math, os, time, datetime as dt

try:
    import requests
except ImportError:
    requests = None

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
FORECAST = "https://api.open-meteo.com/v1/forecast"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
HOURLY = "temperature_2m,relative_humidity_2m"
#  수전점 태그가 들어왔거나 들어올 법인(실시간·일별 확대 대상). 늘어나면 --plants 로 넘기거나 여기에 추가.
DEFAULT_PLANTS = ["GM2", "HD", "HG", "MIH", "MIL", "GM1"]


def abs_humidity_gkg(t_c, rh_pct, p_hpa=1013.25):
    if t_c is None or rh_pct is None:
        return None
    es = 6.112 * math.exp(17.67 * t_c / (t_c + 243.5))
    e = max(0.0, rh_pct) / 100.0 * es
    if p_hpa - e <= 0:
        return None
    return 0.622 * e / (p_hpa - e) * 1000.0


def _get_json(url, params, tries=3, timeout=90):
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as ex:  # noqa
            last = ex
            time.sleep(3 * (attempt + 1))
    raise last


def rows_from(h):
    out = []
    for ts, t, rh in zip(h.get("time", []), h.get("temperature_2m", []), h.get("relative_humidity_2m", [])):
        if t is None:
            continue                               # 아직 확정되지 않은 시각
        ah = abs_humidity_gkg(t, rh)
        out.append((ts, t, rh if rh is not None else "", round(ah, 3) if ah is not None else ""))
    return out


def fetch_archive(lat, lon, start, end):
    out = []
    for yr in range(int(start[:4]), int(end[:4]) + 1):
        s = max(start, "%d-01-01" % yr); e = min(end, "%d-12-31" % yr)
        if s > e:
            continue
        j = _get_json(ARCHIVE, {"latitude": lat, "longitude": lon, "start_date": s, "end_date": e,
                                "hourly": HOURLY, "timezone": "auto", "models": "era5_seamless"})
        out += rows_from(j.get("hourly", {}))
        time.sleep(0.4)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plants", default=",".join(DEFAULT_PLANTS))
    ap.add_argument("--fc-plants", dest="fc_plants", default=None)
    ap.add_argument("--start", default="2025-01-01")
    args = ap.parse_args()
    if requests is None:
        raise SystemExit("requests 미설치 — GitHub Actions에서 실행하세요(사내망에서는 실행 불가).")
    cfg = json.load(open(os.path.join(HERE, "plants.json"), encoding="utf-8"))
    by = {p["code"]: p for p in cfg["plants"]}
    plants = [c.strip() for c in args.plants.split(",") if c.strip()]
    fc_plants = [c.strip() for c in (args.fc_plants or ",".join(plants + ["WA"])).split(",") if c.strip()]
    os.makedirs(DATA, exist_ok=True)
    end = dt.datetime.utcnow().date().isoformat()
    for code in plants:
        pl = by.get(code)
        if pl is None:
            print("[건너뜀] plants.json 에 code=%s 없음" % code)
            continue
        path = os.path.join(DATA, "weather_hourly_%s.csv" % code.lower())
        old = []
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig", newline="") as f:
                old = [(r["ts"], r["temp_c"], r["rh_pct"], r["ah_gkg"]) for r in csv.DictReader(f)]
        frm = args.start if not old else max(args.start, (dt.date.fromisoformat(old[-1][0][:10]) - dt.timedelta(days=7)).isoformat())
        try:
            new = fetch_archive(pl["lat"], pl["lon"], frm, end)
        except Exception as ex:  # noqa
            print("[실패] %s %s — 기존 파일 유지" % (code, ex))
            continue
        rows = [r for r in old if r[0][:10] < frm] + new
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f); w.writerow(["ts", "temp_c", "rh_pct", "ah_gkg"]); w.writerows(rows)
        print("[%s] %s  %d행 (%s ~ %s) · 새로 받은 %d행" % (code, pl["name"], len(rows), rows[0][0] if rows else "-", rows[-1][0] if rows else "-", len(new)), flush=True)
        time.sleep(0.6)
    issued = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ")
    fc = []
    for code in fc_plants:
        pl = by.get(code)
        if pl is None:
            continue
        try:
            j = _get_json(FORECAST, {"latitude": pl["lat"], "longitude": pl["lon"], "hourly": HOURLY, "timezone": "auto", "past_days": 7, "forecast_days": 4})
        except Exception as ex:  # noqa
            print("[예보 실패] %s %s" % (code, ex))
            continue
        fc += [(code,) + r + (issued,) for r in rows_from(j.get("hourly", {}))]
        time.sleep(0.4)
    with open(os.path.join(DATA, "weather_hourly_fc.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(["plant", "ts", "temp_c", "rh_pct", "ah_gkg", "issued"]); w.writerows(fc)
    print("완료: 시간별 %d개 법인 · 예보 %d행(%d개 법인)" % (len(plants), len(fc), len(fc_plants)))


if __name__ == "__main__":
    main()
