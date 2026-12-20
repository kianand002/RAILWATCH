#!/usr/bin/env python3
"""Current-ticket watcher for Patna Jn (PNBE), using irctc.dev chart-vacant data.

Each run is ONE pass: it works out which train/date pairs are inside their
current-booking window, checks those that are due, and sends a phone alert
through ntfy when enough berths are vacant. Schedule it every ~5 minutes
(GitHub Actions does this; on a Mac use the loop shown in the README notes).

Environment:
  IRCTC_DEV_KEY   your irctc.dev API key
  NTFY_TOPIC      your private ntfy topic

Commands:
  python3 chart_watch.py            one normal pass
  python3 chart_watch.py --plan     show each train/date window and whether it is active now
  python3 chart_watch.py --test     send a test alert to your phone
  python3 chart_watch.py --once TRAIN YYYY-MM-DD   print the raw API reply for one train
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# ------------------------- SETTINGS -------------------------
STATION = "PNBE"
STATION_NAME = "Patna Jn"
MIN_BERTHS = 2            # two tickets for your parents
CLOSE_BEFORE_MIN = 30     # current booking closes about 30 min before departure
FAST_GAP_MIN = 3          # when in a "busy" period, check on (almost) every run
SLOW_GAP_MIN = 13         # otherwise check roughly every 15 minutes
FAST_NEAR_DEP_HOURS = 4   # last hours before departure count as busy
CHART_BAND_BEFORE_MIN = 30  # watch window opens this long before the earliest expected chart time
FAST_AFTER_CHART_MIN = 90   # fast checks for this long after a chart first appears
DAYS_AHEAD = 2            # journey dates considered: today .. today+2
REPEAT_GAP_MIN = 8        # while seats stay open, repeat the alert at least this often...
MAX_ALERTS = 6            # ...up to this many alerts per appearance
STALE_RUN_MIN = 25        # warn if the previous run was this long ago during a watch window

# days = weekdays the train BOARDS at Patna (Mon=0 ... Sun=6).
# dep = scheduled departure from Patna. origin_dep/origin_day = departure from the
# train's first station (origin_day -1 means the day before it reaches Patna); the
# first chart may be prepared by origin timing, so the window opens by the earlier one.
# api_date_offset: shift the date sent to the API (try --once to confirm for trains
# that start before Patna).
TRAINS = [
    {"train": "22345", "name": "Vande Bharat", "cls": "CC", "dep": "06:05", "days": [0, 1, 2, 3, 5, 6]},
    {"train": "12355", "name": "Archana Express", "cls": "2A", "dep": "07:20", "days": [1, 5]},
    {"train": "13041", "name": "Himgiri Express", "cls": "2A", "dep": "10:15", "days": [2, 5, 6],
     "origin_dep": "23:55", "origin_day": -1},
    {"train": "12391", "name": "Shramjeevi Express", "cls": "2A", "dep": "10:30", "days": [0, 1, 2, 3, 4, 5, 6],
     "origin_dep": "07:45", "origin_day": 0},
    {"train": "19314", "name": "Indore Express", "cls": "2A", "dep": "11:25", "days": [2, 4]},
    {"train": "19322", "name": "Patna-Indore Express", "cls": "2A", "dep": "11:25", "days": [0]},
    {"train": "13237", "name": "Patna-Kota Express", "cls": "2A", "dep": "11:45", "days": [1, 5, 6]},
    {"train": "13239", "name": "Patna-Kota Express", "cls": "2A", "dep": "11:45", "days": [0, 2, 3, 4]},
    {"train": "13429", "name": "Malda Town-Anand Vihar Express", "cls": "2A", "dep": "18:05", "days": [4],
     "origin_dep": "09:30", "origin_day": 0},
    {"train": "13037", "name": "Kumbha Express", "cls": "2A", "dep": "21:15", "days": [0, 2, 3, 5, 6],
     "origin_dep": "13:00", "origin_day": 0},
]
# ------------------------------------------------------------

API_BASE = os.environ.get("IRCTC_DEV_BASE", "https://api.irctc.dev")
NTFY_BASE = os.environ.get("NTFY_BASE", "https://ntfy.sh")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")


def log(msg):
    print(datetime.now(IST).strftime("%d %b %H:%M:%S"), msg, flush=True)


def at(d, hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=IST)


def chart_guess(ref_dep):
    """Expected first-chart time for a departure, per the Railway Board rule:
    departures 05:00-14:00 get a chart at about 20:00 the previous evening;
    all others about 10 hours before departure."""
    minutes = ref_dep.hour * 60 + ref_dep.minute
    if 300 <= minutes <= 840:
        prev = ref_dep.date() - timedelta(days=1)
        return at(prev, "20:00")
    return ref_dep - timedelta(hours=10)


def window(t, d):
    dep = at(d, t["dep"])
    patna_chart = chart_guess(dep)
    charts = [patna_chart]
    if t.get("origin_dep"):
        origin_dt = at(d + timedelta(days=t.get("origin_day", 0)), t["origin_dep"])
        charts.append(chart_guess(origin_dt))
    opens = min(charts) - timedelta(minutes=CHART_BAND_BEFORE_MIN)
    closes = dep - timedelta(minutes=CLOSE_BEFORE_MIN)
    return opens, closes, charts, dep


def is_busy(now, dep, s):
    """Fast checking: last hours before departure, shortly after a chart first appears,
    or while an alert is active."""
    if dep - now <= timedelta(hours=FAST_NEAR_DEP_HOURS):
        return True
    seen = s.get("chart_seen_at")
    if seen and now - datetime.fromisoformat(seen) <= timedelta(minutes=FAST_AFTER_CHART_MIN):
        return True
    return s.get("alerts", 0) > 0


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)


def fetch(train, d, offset=0):
    qs = urllib.parse.urlencode(
        {"boardingStation": STATION, "date": (d + timedelta(days=offset)).isoformat(), "class": "ALL"}
    )
    url = f"{API_BASE}/api/v1/trains/{train}/chart-vacant?{qs}"
    req = urllib.request.Request(
        url, headers={"x-api-key": os.environ.get("IRCTC_DEV_KEY", ""), "User-Agent": "chart-watch/2.0"}
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def notify(title, body, priority="high"):
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        raise RuntimeError("NTFY_TOPIC is not set")
    req = urllib.request.Request(
        f"{NTFY_BASE}/{topic}",
        data=body.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Tags": "train"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=20).read()


def check(t, d, st, now):
    key = f"{t['train']}|{d.isoformat()}"
    s = st.setdefault(key, {})
    s["last_check"] = now.isoformat()
    label = f"{t['train']} {t['name']} {d:%d %b}"
    try:
        data = fetch(t["train"], d, t.get("api_date_offset", 0))
    except urllib.error.HTTPError as e:
        log(f"{label}: HTTP {e.code}")
        return
    except Exception as e:
        log(f"{label}: error {type(e).__name__}")
        return

    if not data.get("success", True):
        log(f"{label}: API did not succeed")
        return
    if data.get("code") == "TRAIN_ALREADY_DEPARTED_STATION":
        s["done"] = True
        log(f"{label}: already departed, finished")
        return
    cs = data.get("chartStatus", {})
    summary = data.get("summaryByClass", {}) or {}
    flag = bool(cs.get("isChartPrepared"))
    # The API's "chart prepared" flag can lag IRCTC, so berth counts are always trusted when present.
    if not flag and t["cls"] not in summary:
        s["chart"] = False
        log(f"{label}: chart not prepared yet")
        return
    if not flag:
        log(f"{label}: API flag says not prepared, but berth data is present - using it")
    if not s.get("chart"):
        s["chart_seen_at"] = now.isoformat()
        log(f"{label}: chart first seen (API first chart time: {cs.get('firstChartTime')})")
    s["chart"] = True

    if t["cls"] not in summary:
        log(f"{label}: class {t['cls']} not reported by the API (got {sorted(summary)})")
        return
    vacant = summary[t["cls"]]
    ct = str(cs.get("currentChartTime") or "")[11:16]
    log(f"{label}: {t['cls']} vacant = {vacant}" + (f" (data as of {ct})" if ct else "") + (" [cached]" if data.get("_cached") else ""))

    if vacant >= MIN_BERTHS:
        n = s.get("alerts", 0)
        last = s.get("alerted_at")
        gap = (now - datetime.fromisoformat(last)).total_seconds() / 60 if last else 0
        if n == 0 or (n < MAX_ALERTS and gap >= REPEAT_GAP_MIN):
            notify(
                "Current ticket available",
                f"{t['train']} {t['name']}, {t['cls']}, {d:%d %b} from {STATION_NAME}"
                + (" (still available)" if n else ""),
            )
            s["alerts"] = n + 1
            s["alerted_at"] = now.isoformat()
            log("alert sent")
    else:
        s["alerts"] = 0
        s.pop("alerted_at", None)


def run_pass(now=None):
    now = now or datetime.now(IST)
    st = load_state()
    meta = st.setdefault("_meta", {})
    today = now.date()
    for k in [k for k in st if k != "_meta" and date.fromisoformat(k.split("|")[1]) < today - timedelta(days=2)]:
        del st[k]

    active = []
    for offset in range(0, DAYS_AHEAD + 1):
        d = today + timedelta(days=offset)
        for t in TRAINS:
            if d.weekday() not in t["days"]:
                continue
            opens, closes, charts, dep = window(t, d)
            if opens <= now <= closes:
                active.append((t, d, charts, dep))

    # Safeguards: tell the user if the scheduler ran late, and confirm daily that it is alive.
    if active:
        last_run = meta.get("last_run")
        if last_run:
            late = (now - datetime.fromisoformat(last_run)).total_seconds() / 60
            if late >= STALE_RUN_MIN:
                notify("Watcher was delayed",
                       f"No check for {int(late)} min (GitHub ran late). Check IRCTC yourself if urgent.", "low")
        if now.hour >= 19 and meta.get("heartbeat") != today.isoformat():
            notify("Current ticket watcher is running", f"{len(active)} train windows active now.", "low")
            meta["heartbeat"] = today.isoformat()

    for t, d, charts, dep in active:
        s = st.get(f"{t['train']}|{d.isoformat()}", {})
        if s.get("done"):
            continue
        gap_needed = FAST_GAP_MIN if is_busy(now, dep, s) else SLOW_GAP_MIN
        if s.get("last_check"):
            gap = (now - datetime.fromisoformat(s["last_check"])).total_seconds() / 60
            if gap < gap_needed:
                continue
        check(t, d, st, now)
    meta["last_run"] = now.isoformat()
    save_state(st)


def plan(now=None):
    now = now or datetime.now(IST)
    for offset in range(0, DAYS_AHEAD + 1):
        d = now.date() + timedelta(days=offset)
        print(f"--- {d:%a %d %b %Y}")
        for t in TRAINS:
            if d.weekday() not in t["days"]:
                continue
            opens, closes, charts, dep = window(t, d)
            state = "ACTIVE" if opens <= now <= closes else ("done" if now > closes else "later")
            print(f"{t['train']:>6} {t['name'][:24]:<24} {t['cls']:<2} watch {opens:%a %H:%M} -> {closes:%a %H:%M}  [{state}]")


def main():
    args = sys.argv[1:]
    if "--test" in args:
        notify("Chart watch test", "If you see this, alerts work.", "default")
        log("test alert sent")
    elif "--plan" in args:
        plan()
    elif "--once" in args:
        i = args.index("--once")
        print(json.dumps(fetch(args[i + 1], date.fromisoformat(args[i + 2])), indent=2))
    else:
        if not os.environ.get("IRCTC_DEV_KEY"):
            sys.exit("Set IRCTC_DEV_KEY first")
        run_pass()


if __name__ == "__main__":
    main()
