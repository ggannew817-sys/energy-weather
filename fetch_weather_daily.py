#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""전사 일별 기상 — 실황(ERA5) + 최근 며칠 보충 + 7일 예보.  부하 피크 · 일 사용량(D+1) 예측의 외생요인.

왜(2026-12-02 전사 확대): 월별 하베스터(fetch_weather.py)는 월 집계만, 시간별(fetch_weather_hourly.py)은 WA 한 곳만 받는다.
  · 부하 피크(장기)는 "가장 더운·추운 며칠"이 필요하다 → 일 최고·일 평균 기온, 여러 해(연도별 시나리오).
  · 일 사용량은 제습 부하 때문에 절대습도가 필요하다 → 일 평균 절대습도.
  · 내일(D+1) 예측은 **내일 예보**가 있어야 한다. 그리고 ERA5 실황은 5일쯤 늦게 확정되므로 그 사이는 예보 모델의 분석값으로 메운다.

산출(data/)
  weather_daily.csv           plant,date,t_max,t_mean,t_min,ah_mean,src   date = 사업장 현지 날짜 · src: era5(확정) | recent(최근 보충 — 다음 실행 때 era5 로 바뀜)
  weather_daily_forecast.csv  plant,date,t_max,t_mean,t_min,ah_mean,issued  오늘(현지)~7일 뒤 예보 · issued = 받은 날(UTC)
  (절대습도 ah_mean 은 g/kg. 냉방도일 = max(t_mean-18,0), 난방도일 = max(15-t_mean,0), 잠열도일 = max(ah_mean-10,0) 로 쓰는 쪽에서 계산)
사용  python fetch_weather_daily.py [--plants all | GM2,HD,...] [--start 2019-01-01] [--full]
      처음에는 --start 부터 전부 받고, 다음부터는 마지막 확정일 10일 전부터만 다시 받는다(--full 이면 전부 다시).
주의  GitHub Actions 에서 실행(requests 필요). 사내망에서는 Open-Meteo 가 막혀 있어 실행되지 않는다.
"""
import argparse, collections, csv, json, math, os, time, datetime as dt

try:
    import requests
except ImportError:
    requests = None

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
FORECAST = "https://api.open-meteo.com/v1/forecast"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "weather_daily.csv")
OUTF = os.path.join(HERE, "data", "weather_daily_forecast.csv")
FIELDS = ["plant", "date", "t_max", "t_mean", "t_min", "ah_mean", "src"]
HOURLY = "temperature_2m,relative_humidity_2m"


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


def daily_from_hourly(h):
    """시간별(현지시) → {날짜: (최고, 평균, 최저, 평균 절대습도)}. 하루 18시간 미만이면 버린다."""
    by = collections.defaultdict(list)
    for ts, t, rh in zip(h.get("time", []), h.get("temperature_2m", []), h.get("relative_humidity_2m", [])):
        if t is None:
            continue
        by[ts[:10]].append((t, abs_humidity_gkg(t, rh)))
    out = {}
    for d, a in by.items():
        if len(a) < 18:
            continue
        ts_ = [x[0] for x in a]; ah = [x[1] for x in a if x[1] is not None]
        out[d] = (round(max(ts_), 1), round(sum(ts_) / len(ts_), 2), round(min(ts_), 1), round(sum(ah) / len(ah), 3) if ah else "")
    return out


def fetch_archive(lat, lon, start, end):
    """ERA5 실황 — 1년씩 나눠 받는다(타임아웃 방지)."""
    out = {}
    for yr in range(int(start[:4]), int(end[:4]) + 1):
        s = max(start, "%d-01-01" % yr); e = min(end, "%d-12-31" % yr)
        if s > e:
            continue
        j = _get_json(ARCHIVE, {"latitude": lat, "longitude": lon, "start_date": s, "end_date": e,
                                "hourly": HOURLY, "timezone": "auto", "models": "era5_seamless"})
        out.update(daily_from_hourly(j.get("hourly", {})))
        time.sleep(0.4)
    return out


def fetch_recent_forecast(lat, lon):
    """예보 모델 — 지난 7일(분석값) + 앞으로 8일. 반환: ({날짜: 값}, 현지 오늘 날짜)."""
    j = _get_json(FORECAST, {"latitude": lat, "longitude": lon, "hourly": HOURLY, "timezone": "auto", "past_days": 7, "forecast_days": 8})
    off = int(j.get("utc_offset_seconds") or 0)
    today = (dt.datetime.utcnow() + dt.timedelta(seconds=off)).date().isoformat()
    return daily_from_hourly(j.get("hourly", {})), today


def load_existing(path):
    out = collections.defaultdict(dict)
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                out[r["plant"]][r["date"]] = r
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--plants", default="all")
    ap.add_argument("--full", action="store_true", help="기존 파일을 무시하고 전부 다시 받는다")
    args = ap.parse_args()
    if requests is None:
        raise SystemExit("requests 미설치 — GitHub Actions에서 실행하세요(사내망에서는 실행 불가).")
    cfg = json.load(open(os.path.join(HERE, "plants.json"), encoding="utf-8"))
    by = {p["code"]: p for p in cfg["plants"]}
    want = list(by) if args.plants.strip().lower() == "all" else [c.strip() for c in args.plants.split(",") if c.strip()]
    old = {} if args.full else load_existing(OUT)
    issued = dt.datetime.utcnow().date().isoformat()
    end = dt.datetime.utcnow().date().isoformat()
    daily_rows, fc_rows = [], []
    for code in want:
        pl = by.get(code)
        if pl is None:
            print("[건너뜀] plants.json 에 code=%s 없음" % code)
            continue
        keep = {d: r for d, r in (old.get(code) or {}).items() if r.get("src") == "era5"}
        last = max(keep) if keep else None
        frm = args.start if not last else max(args.start, (dt.date.fromisoformat(last) - dt.timedelta(days=10)).isoformat())
        try:
            arc = fetch_archive(pl["lat"], pl["lon"], frm, end)
            rf, today = fetch_recent_forecast(pl["lat"], pl["lon"])
        except Exception as ex:  # noqa — 한 법인이 실패해도 나머지는 계속, 기존 값은 유지
            print("[실패] %s %s — 기존 값 유지" % (code, ex))
            daily_rows += [[code, d, r.get("t_max"), r.get("t_mean"), r.get("t_min"), r.get("ah_mean"), r.get("src")] for d, r in sorted((old.get(code) or {}).items())]
            continue
        rows = {d: [code, d, r.get("t_max"), r.get("t_mean"), r.get("t_min"), r.get("ah_mean"), "era5"] for d, r in keep.items() if d < frm}
        for d, v in arc.items():
            rows[d] = [code, d, v[0], v[1], v[2], v[3], "era5"]
        n_recent = n_fc = 0
        for d, v in sorted(rf.items()):
            if d in rows:
                continue
            if d < today:
                rows[d] = [code, d, v[0], v[1], v[2], v[3], "recent"]; n_recent += 1
            else:
                fc_rows.append([code, d, v[0], v[1], v[2], v[3], issued]); n_fc += 1
        daily_rows += [rows[d] for d in sorted(rows)]
        ds = sorted(rows)
        print("[%s] %s  %d일 (%s ~ %s) · 새로 받은 확정 %d일 · 최근 보충 %d일 · 예보 %d일" % (code, pl["name"], len(ds), ds[0] if ds else "-", ds[-1] if ds else "-", len(arc), n_recent, n_fc), flush=True)
        time.sleep(0.6)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(FIELDS); w.writerows(daily_rows)
    with open(OUTF, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(["plant", "date", "t_max", "t_mean", "t_min", "ah_mean", "issued"]); w.writerows(fc_rows)
    print("완료: %s (%d행) · %s (%d행)" % (OUT, len(daily_rows), OUTF, len(fc_rows)))


if __name__ == "__main__":
    main()
