"""סורק טיסות זולות — שלב 1.

מה הסקריפט עושה בכל ריצה:
1. בודק מחירים ב-Google Flights לכל מסלול × מחלקה × תאריך (לפי config.yaml)
2. שומר היסטוריה ב-data/observations.csv ותמונת מצב עדכנית ב-data/latest.json
3. מזהה מציאות לפי החוקים בקונפיג ושולח התראה לטלגרם
4. בונה לוח מחירים (docs/index.html) לצפייה מהטלפון

הרצה:  python scanner.py            (סריקה אמיתית)
       python scanner.py --demo     (נתונים מדומים, לבדיקה בלי אינטרנט)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import statistics
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).parent
DATA = ROOT / "data"
OBS_FILE = DATA / "observations_v3.csv"
LATEST_FILE = DATA / "latest_v3.json"
ALERTED_FILE = DATA / "alerted_v3.json"
DASHBOARD = ROOT / "docs" / "index.html"

CABIN_HE = {
    "economy": "אקונומי",
    "premium_economy": "פרימיום אקונומי",
    "business": "עסקים",
    "first": "ראשונה",
}
OBS_FIELDS = ["scan_date", "route", "cabin", "depart_date", "return_date", "stay", "price", "currency",
              "airline", "stops", "duration_min"]


# ---------------------------------------------------------------- helpers
def load_config() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def route_cabins(route: dict, cfg: dict) -> list[str]:
    """מחלקות לבדיקה במסלול: הגדרה של המסלול עצמו, ואם אין — ברירת המחדל."""
    return route.get("cabins") or cfg["cabins"]


def dates_for_today(cfg: dict, today: date) -> list[str]:
    """תאריך אחד מכל date_step ימים, עם הזזה יומית כדי לכסות את כל הטווח."""
    step = max(1, int(cfg["date_step"]))
    offset = today.toordinal() % step
    out = []
    d = cfg["days_from"] + offset
    while d <= cfg["days_to"]:
        out.append((today + timedelta(days=d)).isoformat())
        d += step
    return out


def is_round_trip(cfg: dict) -> bool:
    return cfg.get("trip") == "round_trip"


def stay_for(day: str, today: date, cfg: dict) -> int | None:
    """משך שהייה לתאריך יציאה: מתחלף בין האפשרויות לאורך הימים, כך שכולן נבדקות."""
    if not is_round_trip(cfg):
        return None
    stays = [int(x) for x in (cfg.get("stay_days") or [7])]
    idx = (date.fromisoformat(day).toordinal() + today.toordinal()) % len(stays)
    return stays[idx]


def return_of(day: str, stay: int | None) -> str | None:
    if not stay:
        return None
    return (date.fromisoformat(day) + timedelta(days=stay)).isoformat()


def google_link(route: dict, cabin: str, day: str, cfg: dict, ret: str | None = None) -> str:
    cabin_txt = {"economy": "economy", "premium_economy": "premium economy",
                 "business": "business class", "first": "first class"}[cabin]
    if ret:
        q = (f"Flights from {route['from'][0]} to {route['to'][0]} on {day} "
             f"returning {ret} {cabin_txt}")
    else:
        q = (f"Flights from {route['from'][0]} to {route['to'][0]} on {day} "
             f"one way {cabin_txt}")
    return ("https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)
            + f"&curr={cfg['currency']}")


# ---------------------------------------------------------------- fetching
def secret(name: str) -> str | None:
    """קורא סוד מהסביבה, או מתוך SECRETS_JSON (כל הסודות של GitHub)."""
    if os.getenv(name):
        return os.getenv(name)
    try:
        return json.loads(os.getenv("SECRETS_JSON") or "{}").get(name)
    except ValueError:
        return None


class _BeeResponse:
    def __init__(self, r, url: str):
        self.text, self.url, self.status_code, self._r = r.text, url, r.status_code, r

    def raise_for_status(self):
        if not self._r.ok:
            raise RuntimeError(f"ScrapingBee {self.status_code}: {self.text[:200]}")


class BeeClient:
    """שולח את הבקשות לגוגל דרך ScrapingBee, כדי שגוגל לא יחסום את GitHub."""

    def __init__(self, key: str):
        import requests
        self.key, self.requests = key, requests

    def get(self, url, **_):
        r = self.requests.get("https://app.scrapingbee.com/api/v1/", timeout=150, params={
            "api_key": self.key, "url": url, "custom_google": "true",
            "render_js": "false", "country_code": "us"})
        self.last_text = r.text or ""
        return _BeeResponse(r, url)


def describe_page(html: str) -> str:
    """תיאור קצר של דף שלא הכיל תוצאות, כדי להבין למה נכשל."""
    import re
    low = html.lower()
    title = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    hints = [k for k in ("errorresponse", "consent", "unusual traffic", "captcha",
                         "sorry", "no results", "unsupported") if k in low]
    return f"len={len(html)} title={title.group(1).strip()[:60] if title else '-'} hints={hints}"


class BrightClient:
    """שולח את הבקשות לגוגל דרך Bright Data (משלמים רק על הצלחות)."""

    def __init__(self, key: str, zone: str):
        import requests
        self.key, self.zone, self.requests = key, zone, requests

    def get(self, url, **_):
        r = self.requests.post(
            "https://ub.api.brightdata.com/request", timeout=150,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
            json={"zone": self.zone, "url": url, "format": "raw"})
        self.last_text = r.text or ""
        return _BeeResponse(r, url)


class GoogleSource:
    """שליפת המחיר הזול ביותר לתאריך מ-Google Flights (ספריית fli)."""

    def __init__(self, cfg: dict):
        from fli.models import (Airport, FlightSearchFilters, MaxStops,
                                PassengerInfo, SeatType, SortBy)
        from fli.core.builders import build_flight_segments
        from fli.search import SearchFlights

        self.Airport, self.FSF, self.MaxStops = Airport, FlightSearchFilters, MaxStops
        self.PI, self.SeatType, self.SortBy = PassengerInfo, SeatType, SortBy
        self.build = build_flight_segments
        self.client = SearchFlights()
        self.cfg = cfg
        self.proxied = False
        import fli.search._tfs as tfs
        bright, bee = secret("BRIGHTDATA_API_KEY"), secret("SCRAPINGBEE_API_KEY")
        if bright:
            tfs.PAGE_FETCH_ATTEMPTS = 1
            self.client.client = BrightClient(bright, secret("BRIGHTDATA_ZONE") or "serp_api1")
            self.proxied = True
            print("משתמש ב-Bright Data")
        elif bee:
            tfs.PAGE_FETCH_ATTEMPTS = 1  # כל ניסיון עולה קרדיטים — בלי ניסיונות חוזרים
            self.client.client = BeeClient(bee)
            self.proxied = True
            print("משתמש ב-ScrapingBee")

    def cheapest(self, route: dict, cabin: str, day: str, ret: str | None = None) -> dict | None:
        segs, trip_type = self.build(
            origin=[self.Airport[c] for c in route["from"]],
            destination=[self.Airport[c] for c in route["to"]],
            departure_date=day,
            return_date=ret,
        )
        filters = self.FSF(
            trip_type=trip_type,
            passenger_info=self.PI(adults=int(self.cfg.get("adults", 1))),
            flight_segments=segs,
            stops=self.MaxStops.ANY,
            seat_type=self.SeatType[cabin.upper()],
            sort_by=self.SortBy.CHEAPEST,
        )
        preferred = {c.upper() for c in (self.cfg.get("preferred_airlines") or [])}
        if ret:
            results = self._round_trip(filters, preferred)
        else:
            results = self.client.search(filters, top_n=1, currency=self.cfg["currency"])
        best, best_price = None, None
        for r in results or []:
            legs_sets = r if isinstance(r, tuple) else (r,)
            # בהלוך-חזור, המחיר שגוגל מציג בקטע החזור הוא המחיר הכולל של הכרטיס
            price = legs_sets[-1].price
            if price is None:
                continue
            if preferred:
                # כל כיוון חייב לכלול לפחות חברה מועדפת אחת (קטעי המשך בחברות שותפות מותרים)
                if not all({getattr(leg.airline, "name", str(leg.airline)) for leg in part.legs}
                           & preferred for part in legs_sets):
                    continue
            if best is None or price < best_price:
                best, best_price = legs_sets, price
        if best is None:
            return None  # אין טיסה של חברה מועדפת בתאריך הזה
        airlines = []
        for part in best:
            for leg in part.legs:
                name = leg.airline.value if hasattr(leg.airline, "value") else str(leg.airline)
                if name not in airlines:
                    airlines.append(name)
        return {
            "price": round(float(best_price)),
            "currency": best[-1].currency or self.cfg["currency"],
            "airline": " + ".join(airlines),
            "stops": max(int(part.stops or 0) for part in best),
            "duration_min": best[0].duration,
        }


def _codes(part) -> set:
    return {getattr(leg.airline, "name", str(leg.airline)) for leg in part.legs}


def _round_trip_impl(self, filters, preferred: set) -> list:
    """הלוך-חזור: בוחרים קודם טיסת הלוך של חברה מועדפת, ורק אותה מרחיבים לטיסות חזור.

    (ברירת המחדל של הספרייה מרחיבה רק את ההלוך הזול ביותר — בדרך כלל לואו-קוסט —
    ואז כל הצירופים נפסלים בסינון החברות.)
    """
    cur = self.cfg["currency"]
    outs = self.client._fetch_flights(filters, currency=cur, language=None, country=None,
                                      capture_session=False)
    if not outs:
        raise LookupError("no outbound results")
    outs = [o for o in outs if o.price is not None and (not preferred or _codes(o) & preferred)]
    outs.sort(key=lambda o: o.price)
    combos = []
    for out in outs[:2]:  # לכל היותר 2 הרחבות, כדי לחסוך בקשות
        combos = self.client._expand_multi_leg([out], filters, top_n=1, currency=cur,
                                               language=None, country=None)
        if any(not preferred or _codes(c[-1]) & preferred for c in combos):
            break
    return combos


GoogleSource._round_trip = _round_trip_impl


class DemoSource:
    """נתונים מדומים לבדיקת המערכת בלי חיבור לגוגל."""

    BASE = {"economy": 1.0, "premium_economy": 1.7, "business": 3.4, "first": 6.0}
    ROUTE_BASE = {"טוקיו": 260, "אוסקה": 240, "בנגקוק": 210, "פורטלנד": 720}

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def cheapest(self, route: dict, cabin: str, day: str, ret: str | None = None) -> dict | None:
        rb = next((v for k, v in self.ROUTE_BASE.items() if k in route["name"]), 400)
        rnd = random.Random(f"{route['name']}{cabin}{day}{date.today()}")
        price = rb * self.BASE[cabin] * rnd.uniform(0.8, 1.25) * (1.8 if ret else 1)
        if rnd.random() < 0.03:  # מדי פעם "מציאה"
            price *= 0.55
        return {"price": round(price), "currency": self.cfg["currency"],
                "airline": rnd.choice(["EVA Air", "China Airlines", "Starlux", "JAL"]),
                "stops": 0 if "פורטלנד" not in route["name"] else 1,
                "duration_min": rnd.randint(180, 900)}


# ---------------------------------------------------------------- deals
def baseline(history: list[dict], route: str, cabin: str, since: str) -> tuple[float | None, int]:
    prices = [float(h["price"]) for h in history
              if h["route"] == route and h["cabin"] == cabin and h["scan_date"] >= since]
    if not prices:
        return None, 0
    return statistics.median(prices), len(prices)


def find_deals(cfg: dict, today_obs: list[dict], history: list[dict], today: date) -> list[dict]:
    rules = cfg["deals"]
    since = (today - timedelta(days=rules["history_days"])).isoformat()
    econ = {(o["route"], o["depart_date"], o.get("return_date")): o["price"]
            for o in today_obs if o["cabin"] == "economy"}
    ratio_key = {"premium_economy": "premium_economy_max_ratio",
                 "business": "business_max_ratio", "first": "first_max_ratio"}
    targets = rules.get("targets") or {}
    deals = []
    for o in today_obs:
        reasons = []
        # 1) ירידה חדה מהמחיר הרגיל
        base, n = baseline(history, o["route"], o["cabin"], since)
        if base and n >= rules["min_history"]:
            drop = 100 * (1 - o["price"] / base)
            if drop >= rules["drop_pct"]:
                reasons.append(f"זול ב-{drop:.0f}% מהרגיל (~{base:.0f})")
        # 2) פרימיום זול ביחס לאקונומי
        ekey = (o["route"], o["depart_date"], o.get("return_date"))
        if o["cabin"] in ratio_key and ekey in econ:
            e = econ[ekey]
            ratio = o["price"] / e if e else 99
            if ratio <= rules[ratio_key[o["cabin"]]]:
                reasons.append(f"רק פי {ratio:.1f} מאקונומי ({e})")
        # 3) מחיר יעד
        t = (targets.get(o["route"]) or {}).get(o["cabin"])
        if t and o["price"] <= t:
            reasons.append(f"מתחת למחיר היעד ({t})")
        if reasons:
            deals.append({**o, "reasons": reasons})
    return deals


def filter_new_alerts(deals: list[dict], alerted: dict, cfg: dict, today: date) -> list[dict]:
    # ניקוי התראות על תאריכים שעברו
    for k in [k for k in alerted if k.split("|")[2] < today.isoformat()]:
        del alerted[k]
    fresh = []
    drop = cfg["deals"]["realert_drop_pct"] / 100
    for d in deals:
        key = f"{d['route']}|{d['cabin']}|{d['depart_date']}|{d.get('return_date') or ''}"
        prev = alerted.get(key)
        if prev is None or d["price"] <= prev * (1 - drop):
            alerted[key] = d["price"]
            fresh.append(d)
    return fresh


# ---------------------------------------------------------------- telegram
def send_telegram(text: str) -> None:
    token, chat = secret("TELEGRAM_BOT_TOKEN"), secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram לא מוגדר — ההודעה מודפסת במקום]\n" + text)
        return
    import requests
    chunks, cur = [], ""
    for part in text.split("\n\n"):
        if cur and len(cur) + len(part) + 2 > 3800:
            chunks.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    if cur:
        chunks.append(cur)
    for chunk in chunks:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": chunk, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=30)
        if not r.ok:
            print("Telegram error:", r.status_code, r.text[:300])


def when_text(o: dict, long: bool = False) -> str:
    fmt = "%d/%m/%y" if long else "%d/%m"
    out = datetime.strptime(o["depart_date"], "%Y-%m-%d").strftime(fmt)
    if o.get("return_date"):
        back = datetime.strptime(o["return_date"], "%Y-%m-%d").strftime(fmt)
        return f"הלוך {out} · חזור {back} ({o['stay']} לילות)"
    return out


def format_alert(deals: list[dict], cfg: dict, routes_by_name: dict) -> str:
    deals = sorted(deals, key=lambda d: (d["route"], d["cabin"], d["depart_date"]))[:25]
    lines = [f"✈️ <b>{len(deals)} מציאות חדשות</b>\n{price_note(cfg)}\n"]
    for d in deals:
        dt = when_text(d, long=True)
        stops = "ישירה" if int(d["stops"] or 0) == 0 else f"{d['stops']} עצירות"
        link = google_link(routes_by_name[d["route"]], d["cabin"], d["depart_date"], cfg,
                           d.get("return_date"))
        lines.append(
            f"<b>{d['route']}</b> · {CABIN_HE[d['cabin']]}\n"
            f"📅 {dt} · 💰 <b>{d['price']} {d['currency']}</b> · {d['airline']} · {stops}\n"
            f"• " + "\n• ".join(d["reasons"]) + f"\n<a href=\"{link}\">פתח בגוגל טיסות</a>\n")
    return "\n".join(lines)


def price_note(cfg: dict) -> str:
    """הסבר קצר על המחירים: כיוון אחד / הלוך-חזור, ולכמה נוסעים."""
    trip = "הלוך-חזור (מחיר כולל לשני הכיוונים)" if is_round_trip(cfg) else "כיוון אחד בלבד"
    n = int(cfg.get("adults", 1))
    who = "למבוגר אחד" if n == 1 else f"ל-{n} מבוגרים יחד"
    return f"💡 כל המחירים: {trip}, {who}, בדולרים"


def format_summary(obs: list[dict], ok: int, fail: int, n_deals: int, cfg: dict) -> str:
    """סיכום יומי: הטיסה הזולה ביותר בכל מסלול ומחלקה, עם חברה וקישור."""
    routes_by_name = {r["name"]: r for r in cfg["routes"]}
    lines = [f"📊 <b>סריקה יומית הסתיימה</b> · {len(obs)} מחירים · {n_deals} מציאות חדשות",
             price_note(cfg)]
    for r in cfg["routes"]:
        block = []
        for c in route_cabins(r, cfg):
            rows = [o for o in obs if o["route"] == r["name"] and o["cabin"] == c]
            if not rows:
                continue
            b = min(rows, key=lambda o: o["price"])
            dt = when_text(b)
            stops = "ישירה" if int(b["stops"] or 0) == 0 else f"{b['stops']} עצירות"
            link = google_link(routes_by_name[r["name"]], c, b["depart_date"], cfg,
                               b.get("return_date"))
            block.append(f"• {CABIN_HE[c]} <b>${b['price']}</b> · {dt} · {b['airline']} · {stops} · "
                         f"<a href=\"{link}\">גוגל טיסות</a>")
        if block:
            lines.append(f"\n<b>{r['name']}</b>\n" + "\n".join(block))
    if fail:
        lines.append(f"\n⚠️ {fail} חיפושים נכשלו")
    return "\n".join(lines)


# ---------------------------------------------------------------- dashboard
def build_dashboard(cfg: dict, latest: dict, deals_today: list[dict], updated: str) -> None:
    template = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")
    payload = {
        "updated": updated,
        "note": price_note(cfg).replace("💡 ", ""),
        "currency": cfg["currency"],
        "cabins": cfg["cabins"],
        "cabin_he": CABIN_HE,
        "routes": [r["name"] for r in cfg["routes"]],
        "links": {r["name"]: {c: google_link(r, c, "DATE", cfg) for c in route_cabins(r, cfg)}
                  for r in cfg["routes"]},
        "latest": latest,
        "deals": [{k: d[k] for k in ("route", "cabin", "depart_date", "price",
                                     "airline", "stops", "reasons")}
                  | {"l": google_link({r["name"]: r for r in cfg["routes"]}[d["route"]], d["cabin"],
                                      d["depart_date"], cfg, d.get("return_date") or None),
                     "r": d.get("return_date") or "", "n": d.get("stay") or ""} for d in deals_today],
    }
    html = template.replace("/*__DATA__*/null",
                            json.dumps(payload, ensure_ascii=False).replace("</", "<\\/"))
    DASHBOARD.parent.mkdir(parents=True, exist_ok=True)
    DASHBOARD.write_text(html, encoding="utf-8")


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="נתונים מדומים")
    ap.add_argument("--limit", type=int, default=0, help="מספר תאריכים מקסימלי (לבדיקה)")
    ap.add_argument("--sleep", type=float, default=1.5, help="השהיה בין בקשות (שניות)")
    args = ap.parse_args()

    cfg = load_config()
    today = datetime.now(timezone.utc).date()
    source = DemoSource(cfg) if args.demo else GoogleSource(cfg)
    days = dates_for_today(cfg, today)
    first_run = False
    if args.limit:
        days = days[: args.limit]
    cap = int(cfg.get("max_requests_per_run", 10**6))

    # סריקת גיבוי מתוזמנת: אם כבר נסרק היום — לא לסרוק שוב
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and OBS_FILE.exists():
        with open(OBS_FILE, encoding="utf-8") as f:
            if any(row.get("scan_date") == today.isoformat() for row in csv.DictReader(f)):
                print("כבר נסרק היום — מדלג")
                return 0

    history = []
    if OBS_FILE.exists():
        with open(OBS_FILE, encoding="utf-8") as f:
            history = list(csv.DictReader(f))

    today_obs, ok, fail, streak, aborted = [], 0, 0, 0, ""
    jobs = [(r, c, d) for d in days for r in cfg["routes"] for c in route_cabins(r, cfg)][:cap]
    print(f"סורק {len(jobs)} חיפושים ({len(days)} תאריכים)…", flush=True)
    retries = int(cfg.get("retries", 1))
    for route, cabin, day in jobs:
        try:
            res = None
            for attempt in range(retries + 1):
                try:
                    stay = stay_for(day, today, cfg)
                    ret = return_of(day, stay)
                    res = source.cheapest(route, cabin, day, ret)
                    break
                except Exception as e:  # noqa: BLE001
                    bee = getattr(getattr(getattr(source, "client", None), "client", None), "last_text", None)
                    info = describe_page(bee) if bee is not None else ""
                    print(f"  … ניסיון {attempt + 1} נכשל: {route['name']} {cabin} {day}: "
                          f"{type(e).__name__} {info}"[:300], flush=True)
                    if attempt == retries:
                        raise
            ok, streak = ok + 1, 0
        except Exception as e:  # noqa: BLE001
            fail, streak = fail + 1, streak + 1
            print(f"  ✗ {route['name']} {cabin} {day}: {type(e).__name__}: {e}"[:300], flush=True)
            res = None
            if streak >= 6:
                aborted = f"{type(e).__name__}: {e}"[:300]
                print("6 כשלונות ברצף — עוצר כדי לא לבזבז קרדיטים")
                break
        if res:
            today_obs.append({"scan_date": today.isoformat(), "route": route["name"],
                              "cabin": cabin, "depart_date": day, "return_date": ret or "",
                              "stay": stay or "", **res})
            print(f"  ✓ {route['name']} {cabin} {day}: {res['price']} {res['currency']}", flush=True)
        if not args.demo and not getattr(source, "proxied", False):
            time.sleep(args.sleep * random.uniform(0.7, 1.3))
    print(f"הצלחות: {ok}, כשלונות: {fail}, מחירים: {len(today_obs)}")

    if not today_obs:
        send_telegram("⚠️ סורק הטיסות לא הצליח להביא אף מחיר היום. "
                      "ייתכן שנגמרו הקרדיטים ב-ScrapingBee או שגוגל שינה משהו.\n" + aborted)
        return 1

    # מציאות (לפני הוספת התצפיות של היום להיסטוריה)
    deals = find_deals(cfg, today_obs, history, today)
    alerted = load_json(ALERTED_FILE, {})
    fresh = filter_new_alerts(deals, alerted, cfg, today)
    routes_by_name = {r["name"]: r for r in cfg["routes"]}
    if fresh:
        send_telegram(format_alert(fresh, cfg, routes_by_name))
    send_telegram(format_summary(today_obs, ok, fail, len(fresh), cfg))
    print(f"מציאות: {len(deals)} (חדשות: {len(fresh)})")

    # שמירה
    DATA.mkdir(exist_ok=True)
    new_file = not OBS_FILE.exists()
    with open(OBS_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OBS_FIELDS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(today_obs)

    latest = load_json(LATEST_FILE, {})
    for o in today_obs:
        latest.setdefault(o["route"], {}).setdefault(o["cabin"], {})[o["depart_date"]] = {
            "p": o["price"], "a": o["airline"], "s": o["stops"], "seen": o["scan_date"],
            "r": o.get("return_date") or "", "n": o.get("stay") or "",
            "l": google_link(routes_by_name[o["route"]], o["cabin"], o["depart_date"], cfg,
                             o.get("return_date") or None)}
    for r in latest.values():  # מחיקת תאריכים שעברו
        for c in r.values():
            for d in [d for d in c if d < today.isoformat()]:
                del c[d]
    save_json(LATEST_FILE, latest)
    save_json(ALERTED_FILE, alerted)
    build_dashboard(cfg, latest, deals, datetime.now(timezone.utc).isoformat(timespec="minutes"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
