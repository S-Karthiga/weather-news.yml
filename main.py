#!/usr/bin/env python3
"""
Weather and News Briefing  (single file, Python 3.9+, standard library only)

One run does everything, no menu:
  1. Fetch live weather for your coordinates (Open-Meteo, no API key)
  2. Fetch the top 2 Indian and top 2 international headlines (public RSS feeds)
  3. Print the report in the console (shows in the GitHub Actions log)
  4. Send a clean table based mail through Gmail SMTP

Secrets (GitHub repository secrets, or environment variables locally):
  GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_TO     required
  LATITUDE, LONGITUDE, LOCATION_NAME          optional, override the defaults below
Optional:
  SEND_TIMES  e.g. "06:30:00,17:30:00" (local to TIMEZONE). When set, and one of
              these times is within the next 20 minutes, the script prepares the
              data and then waits so the mail leaves at that exact second.
              (GitHub cron can start late, so the workflow starts early.)

Local test:  python main.py
"""

import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid, parsedate_to_datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None


def env(name, default=""):
    v = os.getenv(name, "").strip()
    return v if v else default


# =============================================================================
# CONFIG  (edit the defaults, or override with environment variables / secrets)
# =============================================================================
LOCATION_NAME = env("LOCATION_NAME", "My Location")
LATITUDE = float(env("LATITUDE", "11.0168"))      # replace with your exact latitude
LONGITUDE = float(env("LONGITUDE", "76.9558"))    # replace with your exact longitude
TIMEZONE = env("TIMEZONE", "Asia/Kolkata")

GMAIL_USER = env("GMAIL_USER")
GMAIL_APP_PASSWORD = env("GMAIL_APP_PASSWORD").replace(" ", "")
MAIL_TO = env("MAIL_TO")                          # comma separated for many
SENDER_NAME = "Weather and News Briefing"

SEND_TIMES = [x.strip() for x in env("SEND_TIMES").split(",") if x.strip()]
MAX_WAIT_SECONDS = 20 * 60       # only wait for a send time within this window
PREPARE_LEAD_SECONDS = 30        # fetch fresh data this long before the send time

NEWS_PER_SECTION = 2
# Feeds are tried in order; the first ones that work fill the 2 slots.
INDIA_FEEDS = [
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeedstopstories.cms"),
    ("NDTV", "https://feeds.feedburner.com/ndtvnews-top-stories"),
    ("Google News India", "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"),
]
WORLD_FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("Google News World",
     "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en"),
]
HTTP_TIMEOUT = 25
# =============================================================================

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
USER_AGENT = "Mozilla/5.0 (compatible; weather-news-briefing/2.0)"

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}


# ----------------------------------------------------------------------------
# Utilities
# ----------------------------------------------------------------------------
def tz():
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(TIMEZONE)
    except Exception:
        return None


def now_local():
    z = tz()
    return datetime.now(z) if z else datetime.now().astimezone()


def log(msg, level="INFO"):
    print(f"[{now_local().strftime('%Y-%m-%d %H:%M:%S')}] {level:<5} {msg}", flush=True)


def http_get(url, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error: {exc.reason}") from None


def http_json(url):
    return json.loads(http_get(url).decode("utf-8"))


def retry(fn, attempts=3, delay=4, what="request"):
    last = None
    for i in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last = exc
            log(f"{what} attempt {i}/{attempts} failed: {exc}", "WARN")
            if i < attempts:
                time.sleep(delay * i)
    raise last


def compass(deg):
    if deg is None:
        return "-"
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg % 360) / 22.5 + 0.5) % 16]


def fmt(v, unit="", nd=0):
    if v is None:
        return "-"
    try:
        return f"{float(v):.{nd}f}{unit}"
    except (TypeError, ValueError):
        return f"{v}{unit}"


def aqi_label(aqi):
    if aqi is None:
        return "-"
    for limit, name in ((50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                        (200, "Unhealthy"), (300, "Very unhealthy")):
        if aqi <= limit:
            return name
    return "Hazardous"


# ----------------------------------------------------------------------------
# 1. Weather (Open-Meteo)
# ----------------------------------------------------------------------------
def fetch_weather():
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TIMEZONE,
        "forecast_days": 2, "wind_speed_unit": "kmh", "temperature_unit": "celsius",
        "current": ",".join([
            "temperature_2m", "relative_humidity_2m", "apparent_temperature",
            "precipitation", "weather_code", "cloud_cover", "pressure_msl",
            "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m"]),
        "hourly": ",".join([
            "temperature_2m", "precipitation_probability", "precipitation",
            "weather_code", "wind_speed_10m", "visibility"]),
        "daily": ",".join([
            "weather_code", "temperature_2m_max", "temperature_2m_min",
            "precipitation_sum", "precipitation_probability_max", "uv_index_max",
            "sunrise", "sunset", "wind_speed_10m_max", "wind_gusts_10m_max"]),
    }
    raw = retry(lambda: http_json(OPEN_METEO_URL + "?" + urllib.parse.urlencode(params)),
                what="Open-Meteo")
    cur, hourly, daily = raw["current"], raw["hourly"], raw["daily"]

    cur_dt = datetime.fromisoformat(cur["time"]).replace(minute=0, second=0, microsecond=0)
    times = [datetime.fromisoformat(t) for t in hourly["time"]]
    start = next((i for i, t in enumerate(times) if t >= cur_dt), 0)
    next_hours = []
    for i in range(start, min(start + 12, len(times)), 2):
        vis = hourly["visibility"][i]
        next_hours.append({
            "time": times[i].strftime("%H:%M"),
            "condition": WMO.get(hourly["weather_code"][i], "Unknown"),
            "temp_c": hourly["temperature_2m"][i],
            "rain_probability_pct": hourly["precipitation_probability"][i],
            "rain_mm": hourly["precipitation"][i],
            "wind_kmh": hourly["wind_speed_10m"][i],
            "visibility_km": None if vis is None else round(vis / 1000, 1),
        })

    aqi = {}
    try:
        aq = http_json(AIR_QUALITY_URL + "?" + urllib.parse.urlencode({
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": TIMEZONE,
            "current": "us_aqi,pm2_5,pm10"}))
        aqi = aq.get("current", {})
    except Exception as exc:  # optional
        log(f"Air quality unavailable: {exc}", "WARN")

    return {
        "location": LOCATION_NAME,
        "latitude": raw.get("latitude"),
        "longitude": raw.get("longitude"),
        "observed_at": cur["time"].replace("T", " "),
        "current": {
            "condition": WMO.get(cur["weather_code"], "Unknown"),
            "temp_c": cur["temperature_2m"],
            "feels_like_c": cur["apparent_temperature"],
            "humidity_pct": cur["relative_humidity_2m"],
            "precipitation_mm": cur["precipitation"],
            "cloud_cover_pct": cur["cloud_cover"],
            "pressure_hpa": cur["pressure_msl"],
            "wind_kmh": cur["wind_speed_10m"],
            "wind_dir": compass(cur["wind_direction_10m"]),
            "gust_kmh": cur["wind_gusts_10m"],
        },
        "next_hours": next_hours,
        "today": {
            "condition": WMO.get(daily["weather_code"][0], "Unknown"),
            "max_c": daily["temperature_2m_max"][0],
            "min_c": daily["temperature_2m_min"][0],
            "rain_total_mm": daily["precipitation_sum"][0],
            "rain_probability_max_pct": daily["precipitation_probability_max"][0],
            "uv_index_max": daily["uv_index_max"][0],
            "sunrise": daily["sunrise"][0][-5:],
            "sunset": daily["sunset"][0][-5:],
            "wind_max_kmh": daily["wind_speed_10m_max"][0],
            "gust_max_kmh": daily["wind_gusts_10m_max"][0],
        },
        "air_quality": {
            "us_aqi": aqi.get("us_aqi"),
            "category": aqi_label(aqi.get("us_aqi")),
            "pm2_5": aqi.get("pm2_5"),
            "pm10": aqi.get("pm10"),
        },
    }


# ----------------------------------------------------------------------------
# 2. News (public RSS feeds, no API key)
# ----------------------------------------------------------------------------
def _pub_time(raw):
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        z = tz()
        if dt.tzinfo is None:
            return dt.strftime("%d %b %H:%M")
        return (dt.astimezone(z) if z else dt.astimezone()).strftime("%d %b %H:%M")
    except Exception:
        return ""


def parse_feed(xml_bytes, default_source):
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        title = html.unescape(it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = html.unescape(it.findtext("source") or "").strip()
        if not title:
            continue
        if src and title.endswith(" - " + src):
            title = title[:-(len(src) + 3)]
        elif not src and default_source.startswith("Google News") and " - " in title:
            title, src = title.rsplit(" - ", 1)
        items.append({
            "title": re.sub(r"\s+", " ", title).strip(),
            "source": src or default_source,
            "link": link if link.lower().startswith(("http://", "https://")) else "",
            "published": _pub_time(it.findtext("pubDate")),
        })
    return items


def fetch_headlines(feeds, count=NEWS_PER_SECTION):
    out, seen = [], set()
    for name, url in feeds:
        if len(out) >= count:
            break
        try:
            items = parse_feed(retry(lambda: http_get(url), attempts=2, delay=2, what=name), name)
        except Exception as exc:
            log(f"News feed '{name}' failed: {exc}", "WARN")
            continue
        for item in items:
            key = item["title"].lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
            if len(out) >= count:
                break
    return out


# ----------------------------------------------------------------------------
# 3. Report, HTML mail and console text
# ----------------------------------------------------------------------------
def build_report():
    log("Fetching weather from Open-Meteo")
    wx = fetch_weather()
    log("Fetching Indian headlines")
    india = fetch_headlines(INDIA_FEEDS)
    log("Fetching international headlines")
    world = fetch_headlines(WORLD_FEEDS)
    return {"wx": wx, "india": india, "world": world,
            "generated_at": now_local().strftime("%Y-%m-%d %H:%M:%S")}


def _e(v):
    return html.escape(str(v))


TH = ("padding:8px 10px;border:1px solid #d9d9d9;background:#f3f4f6;color:#222222;"
      "text-align:left;font-weight:bold;font-size:13px;")
TD = "padding:8px 10px;border:1px solid #d9d9d9;color:#333333;font-size:13px;vertical-align:top;"


def _table(headers, rows, widths=None):
    out = ['<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
           'style="border-collapse:collapse;margin:0 0 22px 0;">']
    if headers:
        out.append("<tr>")
        for i, h in enumerate(headers):
            w = f' width="{widths[i]}"' if widths else ""
            out.append(f'<th{w} style="{TH}">{_e(h)}</th>')
        out.append("</tr>")
    for r in rows:
        cells = []
        for c in r:
            cells.append(f'<td style="{TD}">{c[1] if isinstance(c, tuple) else _e(c)}</td>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</table>")
    return "".join(out)


def _h(text):
    return (f'<div style="font-size:15px;font-weight:bold;color:#222222;margin:0 0 8px 0;'
            f'padding-bottom:4px;border-bottom:1px solid #d9d9d9;">{_e(text)}</div>')


def _news_table(items):
    if not items:
        return _table(None, [["Headlines are not available right now."]])
    rows = []
    for n, it in enumerate(items, 1):
        if it["link"]:
            head = ("raw", f'<a href="{html.escape(it["link"], quote=True)}" '
                           f'style="color:#222222;text-decoration:underline;">{_e(it["title"])}</a>')
        else:
            head = ("raw", _e(it["title"]))
        rows.append([str(n), head, it["source"], it["published"] or "-"])
    return _table(["No.", "Headline", "Source", "Time"], rows, ["7%", "63%", "18%", "12%"])


def render_html(rep):
    wx = rep["wx"]
    c, t, aq = wx["current"], wx["today"], wx["air_quality"]
    current_rows = [
        ["Condition", c["condition"], "Temperature", fmt(c["temp_c"], " C", 1)],
        ["Feels like", fmt(c["feels_like_c"], " C", 1), "Humidity", fmt(c["humidity_pct"], " %")],
        ["Wind", f"{fmt(c['wind_kmh'], ' km/h')} {c['wind_dir']}", "Gusts", fmt(c["gust_kmh"], " km/h")],
        ["Precipitation", fmt(c["precipitation_mm"], " mm", 1), "Cloud cover", fmt(c["cloud_cover_pct"], " %")],
        ["Pressure", fmt(c["pressure_hpa"], " hPa"), "Air quality",
         f"{fmt(aq['us_aqi'])} ({aq['category']})" if aq["us_aqi"] is not None else "-"],
    ]
    hour_rows = [[h["time"], h["condition"], fmt(h["temp_c"], " C"), fmt(h["rain_probability_pct"], " %"),
                  fmt(h["rain_mm"], " mm", 1), fmt(h["wind_kmh"], " km/h"), fmt(h["visibility_km"], " km", 1)]
                 for h in wx["next_hours"]]
    today_rows = [
        ["Condition", t["condition"]],
        ["Minimum / Maximum", f"{fmt(t['min_c'], ' C', 1)} / {fmt(t['max_c'], ' C', 1)}"],
        ["Total rain / Peak probability",
         f"{fmt(t['rain_total_mm'], ' mm', 1)} / {fmt(t['rain_probability_max_pct'], ' %')}"],
        ["Peak wind / Peak gust", f"{fmt(t['wind_max_kmh'], ' km/h')} / {fmt(t['gust_max_kmh'], ' km/h')}"],
        ["UV index (max)", fmt(t["uv_index_max"], "", 1)],
        ["Sunrise / Sunset", f"{t['sunrise']} / {t['sunset']}"],
    ]
    body = (
        '<div style="font-size:20px;font-weight:bold;color:#222222;margin-bottom:4px;">'
        'Weather and News Briefing</div>'
        f'<div style="font-size:13px;color:#555555;margin-bottom:20px;">{_e(wx["location"])} '
        f'({wx["latitude"]:.4f}, {wx["longitude"]:.4f}) &nbsp;|&nbsp; Observed {_e(wx["observed_at"])}</div>'
        + _h("Current Conditions") + _table(None, current_rows, ["20%", "30%", "20%", "30%"])
        + _h("Next 12 Hours")
        + _table(["Time", "Condition", "Temp", "Rain prob.", "Rain", "Wind", "Visibility"], hour_rows)
        + _h("Today") + _table(None, today_rows, ["40%", "60%"])
        + _h("Top Headlines: India") + _news_table(rep["india"])
        + _h("Top Headlines: International") + _news_table(rep["world"])
        + f'<div style="font-size:11px;color:#777777;border-top:1px solid #d9d9d9;padding-top:10px;">'
          f'Sources: Open-Meteo and the news outlets listed above. Generated {_e(rep["generated_at"])} '
          f'({_e(TIMEZONE)}). Forecasts are estimates.</div>'
    )
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
            '<body style="margin:0;padding:0;background:#ffffff;">'
            '<div style="max-width:680px;margin:0 auto;padding:24px;font-family:Arial,Helvetica,sans-serif;">'
            + body + "</div></body></html>")


def render_text(rep):
    wx = rep["wx"]
    c, t, aq = wx["current"], wx["today"], wx["air_quality"]
    L = [
        "WEATHER AND NEWS BRIEFING",
        f"{wx['location']} ({wx['latitude']:.4f}, {wx['longitude']:.4f})  Observed {wx['observed_at']}",
        "", "CURRENT CONDITIONS",
        f"  {c['condition']}, {fmt(c['temp_c'], ' C', 1)} (feels {fmt(c['feels_like_c'], ' C', 1)})",
        f"  Humidity {fmt(c['humidity_pct'], ' %')}, wind {fmt(c['wind_kmh'], ' km/h')} {c['wind_dir']}, "
        f"gusts {fmt(c['gust_kmh'], ' km/h')}",
        f"  Precipitation {fmt(c['precipitation_mm'], ' mm', 1)}, cloud cover {fmt(c['cloud_cover_pct'], ' %')}, "
        f"pressure {fmt(c['pressure_hpa'], ' hPa')}",
        f"  Air quality (US AQI) {fmt(aq['us_aqi'])} {aq['category']}",
        "", "NEXT 12 HOURS",
    ]
    for h in wx["next_hours"]:
        L.append(f"  {h['time']}  {h['condition']:<24} {fmt(h['temp_c'], ' C'):>6}  "
                 f"rain {fmt(h['rain_probability_pct'], '%'):>4}  wind {fmt(h['wind_kmh'], ' km/h')}")
    L += ["", "TODAY",
          f"  {t['condition']}, {fmt(t['min_c'], ' C', 1)} to {fmt(t['max_c'], ' C', 1)}, "
          f"rain {fmt(t['rain_total_mm'], ' mm', 1)} (peak {fmt(t['rain_probability_max_pct'], ' %')}), "
          f"UV max {fmt(t['uv_index_max'], '', 1)}",
          f"  Sunrise {t['sunrise']}, sunset {t['sunset']}"]
    for title, items in (("TOP HEADLINES: INDIA", rep["india"]), ("TOP HEADLINES: INTERNATIONAL", rep["world"])):
        L += ["", title]
        if not items:
            L.append("  Headlines are not available right now.")
        for n, it in enumerate(items, 1):
            L.append(f"  {n}. {it['title']}")
            L.append(f"     {it['source']}" + (f"  |  {it['published']}" if it["published"] else ""))
    L += ["", f"Generated {rep['generated_at']} ({TIMEZONE})."]
    return "\n".join(L)


def write_step_summary(text):
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("## Weather and News Briefing\n\n```\n" + text + "\n```\n")
    except OSError:
        pass


# ----------------------------------------------------------------------------
# 4. Mail (Gmail SMTP)
# ----------------------------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def recipients():
    return [r.strip() for r in MAIL_TO.split(",") if r.strip()]


def check_mail_config():
    problems = []
    if not EMAIL_RE.match(GMAIL_USER):
        problems.append("GMAIL_USER is missing or invalid")
    if not GMAIL_APP_PASSWORD:
        problems.append("GMAIL_APP_PASSWORD is missing")
    rc = recipients()
    if not rc or not all(EMAIL_RE.match(r) for r in rc):
        problems.append("MAIL_TO is missing or invalid")
    return problems


def send_mail(rep, retries=3):
    c = rep["wx"]["current"]
    subject = (f"Weather and News Briefing - {rep['wx']['location']} - "
               f"{now_local().strftime('%d %b %Y %H:%M')} - {c['condition']}, {fmt(c['temp_c'], ' C')}")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr((SENDER_NAME, GMAIL_USER))
    msg["To"] = ", ".join(recipients())
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.attach(MIMEText(render_text(rep), "plain", "utf-8"))
    msg.attach(MIMEText(render_html(rep), "html", "utf-8"))

    last = None
    for attempt in range(1, retries + 1):
        try:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30) as server:
                server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
                server.sendmail(GMAIL_USER, recipients(), msg.as_string())
            log(f"Mail sent to {', '.join(recipients())}")
            return
        except smtplib.SMTPAuthenticationError:
            raise RuntimeError("Gmail rejected the login. Use a 16 character App Password "
                               "(2-Step Verification must be on).") from None
        except Exception as exc:
            last = exc
            log(f"Send attempt {attempt}/{retries} failed: {exc}", "WARN")
            time.sleep(4 * attempt)
    raise RuntimeError(f"Mail could not be sent: {last}")


# ----------------------------------------------------------------------------
# 5. Exact send time
# ----------------------------------------------------------------------------
def parse_time(s):
    for f in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s.strip(), f).time()
        except ValueError:
            continue
    raise ValueError(f"Invalid time '{s}'. Use HH:MM or HH:MM:SS (24 hour).")


def pick_target(now):
    """Nearest SEND_TIMES moment that is still ahead and within MAX_WAIT_SECONDS."""
    best = None
    for s in SEND_TIMES:
        tm = parse_time(s)
        for d in (-1, 0, 1):
            t = datetime.combine((now + timedelta(days=d)).date(), tm, tzinfo=now.tzinfo)
            diff = (t - now).total_seconds()
            if 0 < diff <= MAX_WAIT_SECONDS and (best is None or t < best):
                best = t
    return best


def wait_until(target):
    while True:
        remaining = (target - now_local()).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(5.0, remaining / 2) if remaining > 0.002 else 0.0005)


# ----------------------------------------------------------------------------
# Main: one straight run, no menu
# ----------------------------------------------------------------------------
def main():
    problems = check_mail_config()
    target = None
    if SEND_TIMES and not problems:
        target = pick_target(now_local())

    if target:
        log(f"Mail will be sent at exactly {target.strftime('%Y-%m-%d %H:%M:%S %Z')}")
        wait_until(target - timedelta(seconds=PREPARE_LEAD_SECONDS))

    rep = build_report()
    text = render_text(rep)
    print("\n" + "=" * 68 + "\n" + text + "\n" + "=" * 68 + "\n", flush=True)
    write_step_summary(text)

    if problems:
        log("Mail not sent: " + "; ".join(problems), "ERROR")
        return 1

    if target:
        wait_until(target)
        log(f"Trigger fired at {now_local().strftime('%H:%M:%S.%f')[:-3]}")
    send_mail(rep)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(str(exc), "ERROR")
        sys.exit(1)
