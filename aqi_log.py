#!/usr/bin/env python3
"""Log hourly agaar.gov.mn data for all stations and rebuild dashboard.html."""
import csv
import json
import math
import os
import statistics
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# Home value = average of the stations around Хос даль, weighted by how upwind each lies and how close it is
ESTIMATE_STATIONS = ("12601", "12801", "12803", "12602")  # Мишээл экспо, Баруун 4 зам, 3-4-р хорооллын эцэс, Витафит милк
FORECAST_STATION = "12801"
HOME_LOCATION = (47.9030487, 106.8808210)  # Хос даль
NEARBY_COUNT = 5
PREVAILING_WIND_FROM = 315  # north-west, used when the air is calm
MIN_WIND_SPEED_FOR_DIRECTION = 2  # m/s; below this the reported direction is not meaningful
COMPASS = ["хойд", "зүүн хойд", "зүүн", "зүүн урд", "урд", "баруун урд", "баруун", "баруун хойд"]
DISTRICT = "11"  # Улаанбаатар
BASE_URL = "https://agaar.gov.mn/web/"
POLLUTANTS = {"aqi": "KHAI", "pm25": "10008", "pm10": "10007", "so2": "10001", "no2": "10006", "co": "10002"}
FORECAST_IDS = {"10008": "pm25", "10007": "pm10", "10001": "so2", "10006": "no2", "10002": "co"}

BASE_DIR = Path(__file__).resolve().parent
STATIONS_CSV = BASE_DIR / "stations.csv"
WEATHER_CSV = BASE_DIR / "weather.csv"
DASHBOARD_PATH = Path(os.environ.get("AQI_DASHBOARD_PATH", BASE_DIR / "dashboard.html"))
STATION_FIELDS = ["data_time", "code", "name", "lat", "lon"] + list(POLLUTANTS) + ["grade"]
WEATHER_FIELDS = ["data_time", "temp", "wind_speed", "wind_dir"]
HISTORY_HOURS = 72
PATTERN_DAYS = 14


def post(endpoint, params):
    data = urllib.parse.urlencode(params).encode()
    request = urllib.request.Request(BASE_URL + endpoint, data=data, headers={"User-Agent": "home-aqi-logger"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def to_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_stations():
    stations = {}
    for key, item_code in POLLUTANTS.items():
        for row in post("mRealAirInfoAjax", {"itemCode": item_code}).get("list") or []:
            if row["DISTRICT_NUM"] != DISTRICT:
                continue
            station = stations.setdefault(row["STATION_CODE"], {
                "data_time": row["DATA_TIME"], "code": row["STATION_CODE"], "name": row["STATION_NAME"],
                "lat": row["DM_Y"], "lon": row["DM_X"],
            })
            station[key] = to_number(row["VALUE"])
            if key == "aqi":
                station["grade"] = row["GRADE"]
    return list(stations.values())


def fetch_weather():
    info = post("getWeatherAjax", {"district_num": DISTRICT}).get("weatherInfo") or {}
    return {"data_time": info.get("MSRMT_DT"), "temp": to_number(info.get("TP")),
            "wind_speed": to_number(info.get("WSPD")), "wind_dir": to_number(info.get("WDRCT"))}


def fetch_forecast():
    forecast = {}
    today = datetime.now().date()
    for increase_day in (0, 1):
        day = today + timedelta(days=increase_day)
        rows = post("mItemAreaForecastDetailAjax", {
            "increaseDay": increase_day, "area_code": DISTRICT, "station_code": FORECAST_STATION,
        }).get("list") or []
        for row in rows:
            key = FORECAST_IDS.get(row["ARTCL_ID"])
            for hour in range(24):
                value = to_number(row.get(f"TIME_{hour}"))
                if key and value is not None:
                    forecast.setdefault(f"{day:%Y-%m-%d} {hour:02d}", {})[key] = value
    return forecast


def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_new_rows(path, fields, existing, rows):
    logged = {(r["data_time"], r.get("code", "")) for r in existing}
    new_rows = [r for r in rows if r.get("data_time") and (r["data_time"], r.get("code", "")) not in logged]
    if not new_rows:
        return 0
    is_new_file = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if is_new_file:
            writer.writeheader()
        for row in new_rows:
            writer.writerow({k: "" if row.get(k) is None else row[k] for k in fields})
    existing.extend({k: "" if r.get(k) is None else str(r[k]) for k in fields} for r in new_rows)
    return len(new_rows)


def distance_km(lat, lon):
    lat1, lon1, lat2, lon2 = map(math.radians, (HOME_LOCATION[0], HOME_LOCATION[1], lat, lon))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def bearing_deg(lat, lon):
    lat1, lat2 = math.radians(HOME_LOCATION[0]), math.radians(lat)
    d_lon = math.radians(lon - HOME_LOCATION[1])
    x = math.sin(d_lon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(d_lon)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def compass_name(degrees):
    return COMPASS[int((degrees + 22.5) // 45) % 8]


def wind_from(weather_row):
    speed = to_number(weather_row.get("wind_speed"))
    direction = to_number(weather_row.get("wind_dir"))
    if speed is not None and direction is not None and speed >= MIN_WIND_SPEED_FOR_DIRECTION:
        return direction, True
    return PREVAILING_WIND_FROM, False


def upwind_scores(rows, wind_from_deg):
    """Wind factor 2 for a station straight upwind, 1 for crosswind, 0 straight downwind."""
    scored = []
    for row in rows:
        if row["code"] not in ESTIMATE_STATIONS:
            continue
        difference = abs(bearing_deg(float(row["lat"]), float(row["lon"])) - wind_from_deg) % 360
        angle_off_wind = min(difference, 360 - difference)
        scored.append((row, 1 + math.cos(math.radians(angle_off_wind)), angle_off_wind))
    return sorted(scored, key=lambda item: item[2])


def station_weight(row, score):
    return score / distance_km(float(row["lat"]), float(row["lon"])) ** 2


def estimate_at_home(rows, key, wind_from_deg):
    weighted = [(to_number(row.get(key)), station_weight(row, score))
                for row, score, _ in upwind_scores(rows, wind_from_deg)]
    weighted = [(value, weight) for value, weight in weighted if value is not None]
    if not weighted:
        return None
    return round(sum(value * weight for value, weight in weighted) / sum(weight for _, weight in weighted), 1)


def parse_hour(text):
    return datetime.strptime(text, "%Y-%m-%d %H")


def upcoming_forecast(forecast, after, key, hours=24):
    upcoming = sorted((t, values[key]) for t, values in forecast.items()
                      if key in values and after < parse_hour(t) <= after + timedelta(hours=hours))
    return [{"time": t, "value": value} for t, value in upcoming]


def build_dashboard_data(station_rows, weather_rows, forecast):
    by_time = defaultdict(list)
    for row in station_rows:
        by_time[row["data_time"]].append(row)
    if not by_time:
        return None
    latest_time = max(by_time, key=parse_hour)
    latest = by_time[latest_time]

    def mean_of(rows, key):
        values = [to_number(r.get(key)) for r in rows]
        values = [v for v in values if v is not None]
        return round(statistics.mean(values), 1) if values else None

    latest_end = parse_hour(latest_time)
    first_logged = min(parse_hour(t) for t in by_time)
    timeline, moment = [], max(first_logged, latest_end - timedelta(hours=HISTORY_HOURS - 1))
    while moment <= latest_end:
        timeline.append(f"{moment:%Y-%m-%d %H}")
        moment += timedelta(hours=1)
    weather_by_time = {r["data_time"]: r for r in weather_rows}

    def weather_at(t):
        earlier = [w for w in weather_by_time if parse_hour(w) <= parse_hour(t)]
        return weather_by_time[max(earlier, key=parse_hour)] if earlier else {}

    wind_by_time = {t: wind_from(weather_at(t))[0] for t in by_time}
    home_aqi_by_time = {t: estimate_at_home(rows, "aqi", wind_by_time[t]) for t, rows in by_time.items()}
    by_distance = sorted(latest, key=lambda r: distance_km(float(r["lat"]), float(r["lon"])))
    so2_station = next((r for r in by_distance if to_number(r.get("so2")) is not None), {})
    so2_by_time = {t: next((r for r in rows if r["code"] == so2_station.get("code")), {}) for t, rows in by_time.items()}

    pattern = defaultdict(list)
    pattern_start = latest_end - timedelta(days=PATTERN_DAYS)
    for t, value in home_aqi_by_time.items():
        if value is not None and parse_hour(t) > pattern_start:
            pattern[parse_hour(t).hour].append(value)

    station_aqis = [to_number(r.get("aqi")) for r in latest if to_number(r.get("aqi")) is not None]
    wind_now, wind_measured = wind_from(weather_at(latest_time))
    home_now = {k: estimate_at_home(latest, k, wind_now) for k in POLLUTANTS}
    home_rank = 1 + sum(v < home_now["aqi"] for v in station_aqis) if home_now["aqi"] is not None else None
    weather_now = weather_at(latest_time)

    return {
        "home": {"code": "home", "name": "Хос даль (тооцоо)", "lat": HOME_LOCATION[0], "lon": HOME_LOCATION[1]},
        "estimate_stations": [r["name"] for r in latest if r["code"] in ESTIMATE_STATIONS],
        "wind": {"from": wind_now, "from_name": compass_name(wind_now), "measured": wind_measured},
        "estimate_scores": [{"name": row["name"], "aqi": to_number(row.get("aqi")), "score": round(score, 2),
                             "weight": round(station_weight(row, score), 2),
                             "direction": compass_name(bearing_deg(float(row["lat"]), float(row["lon"]))),
                             "off_wind": round(off_wind),
                             "km": round(distance_km(float(row["lat"]), float(row["lon"])), 1)}
                            for row, score, off_wind in upwind_scores(latest, wind_now)],
        "latest_time": latest_time,
        "now": home_now,
        "city_mean": {k: mean_of(latest, k) for k in POLLUTANTS},
        "rank": home_rank,
        "station_count": len(station_aqis) + 1,
        "weather": {"temp": to_number(weather_now.get("temp")), "wind_speed": to_number(weather_now.get("wind_speed")),
                    "data_time": weather_now.get("data_time")},
        "timeline": timeline,
        "home_aqi": [home_aqi_by_time.get(t) for t in timeline],
        "home_so2": [to_number(so2_by_time.get(t, {}).get("so2")) for t in timeline],
        "so2_station": {"name": so2_station.get("name"), "value": to_number(so2_station.get("so2")),
                        "km": round(distance_km(float(so2_station["lat"]), float(so2_station["lon"])), 1)
                        if so2_station else None},
        "home_location": HOME_LOCATION,
        "nearby": [{"name": r["name"], "code": r["code"], "aqi": to_number(r.get("aqi")),
                    "used": r["code"] in ESTIMATE_STATIONS,
                    "pm25": to_number(r.get("pm25")),
                    "km": round(distance_km(float(r["lat"]), float(r["lon"])), 1)} for r in by_distance[:NEARBY_COUNT]],
        "city_aqi": [mean_of(by_time.get(t, []), "aqi") for t in timeline],
        "city_so2": [mean_of(by_time.get(t, []), "so2") for t in timeline],
        "forecast_pm10": upcoming_forecast(forecast, latest_end, "pm10"),
        "hour_pattern": [round(statistics.mean(pattern[h]), 1) if pattern[h] else None for h in range(24)],
        "pattern_days": len({t[:10] for t in home_aqi_by_time if parse_hour(t) > pattern_start}),
        "station_history": {
            code: [to_number(next((r for r in by_time.get(t, []) if r["code"] == code), {}).get("aqi")) for t in timeline]
            for code in {r["code"] for r in latest}
        } | {"home": [home_aqi_by_time.get(t) for t in timeline]},
        "stations": [{"code": r["code"], "name": r["name"], "lat": to_number(r["lat"]), "lon": to_number(r["lon"]),
                      **{k: to_number(r.get(k)) for k in POLLUTANTS}} for r in latest],
        "generated": f"{datetime.now():%Y-%m-%d %H:%M}",
    }


def write_dashboard(data):
    template = (BASE_DIR / "dashboard_template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    DASHBOARD_PATH.write_text(template.replace("__DASHBOARD_DATA__", payload), encoding="utf-8")


def main():
    station_rows = read_csv(STATIONS_CSV)
    weather_rows = read_csv(WEATHER_CSV)
    forecast = {}
    errors = []
    try:
        added = append_new_rows(STATIONS_CSV, STATION_FIELDS, station_rows, fetch_stations())
    except Exception as error:  # keep logging other sources and still rebuild the dashboard
        added = 0
        errors.append(f"stations: {error}")
    try:
        append_new_rows(WEATHER_CSV, WEATHER_FIELDS, weather_rows, [fetch_weather()])
    except Exception as error:
        errors.append(f"weather: {error}")
    try:
        forecast = fetch_forecast()
    except Exception as error:
        errors.append(f"forecast: {error}")

    data = build_dashboard_data(station_rows, weather_rows, forecast)
    if data:
        write_dashboard(data)
        print(f"{data['latest_time']} home AQI={data['now']['aqi']} city mean={data['city_mean']['aqi']} "
              f"rank={data['rank']}/{data['station_count']} new station rows={added}")
    for error in errors:
        print(f"fetch failed: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
