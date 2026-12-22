"""Hotel rate tracker. Standard library only.
  python tracker.py            collect today's prices (once a day, from check_time), rebuild dashboard
  python tracker.py --force    collect now even if it is early or already done (uses searches)
  python tracker.py --render   rebuild dashboard.html only (uses no searches)
"""
import datetime as dt, json, os, re, sqlite3, sys, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
API = "https://serpapi.com/"
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(msg):
    line = f"{dt.datetime.now(IST):%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    with open(HERE / "tracker.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_key():
    key = os.environ.get("SERPAPI_API_KEY")
    for name in ("serpapi.env", "serpapi.env.txt"):
        if key:
            break
        p = HERE / name
        if p.exists():
            m = re.search(r'SERPAPI_API_KEY\s*=\s*"?([^"\s]+)', p.read_text(encoding="utf-8-sig"))
            key = m and m[1]
    if not key:
        raise SystemExit("No SerpApi key found in serpapi.env or serpapi.env.txt")
    return key


def call(key, path, **params):
    """GET with retries for temporary faults. Never puts the key in an error message."""
    url = API + path + "?" + urllib.parse.urlencode({**params, "api_key": key})
    err = "unknown error"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
            if e.code < 500:
                break
        except Exception as e:
            err = type(e).__name__
        if attempt < 2:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"SerpApi request failed: {err}")


def database(path=None):
    db = sqlite3.connect(path or HERE / "rates.db", timeout=30)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, day TEXT, slot TEXT, started TEXT,
        status TEXT, searches_left INTEGER, UNIQUE(day, slot));
    CREATE TABLE IF NOT EXISTS checks(run_id INT, hotel TEXT, stay TEXT, ok INT, note TEXT,
        PRIMARY KEY(run_id, hotel, stay));
    CREATE TABLE IF NOT EXISTS rooms(run_id INT, hotel TEXT, stay TEXT, source TEXT, room TEXT,
        category TEXT, guests INT, breakfast INT, free_cancel INT, price INT);
    CREATE TABLE IF NOT EXISTS sites(run_id INT, hotel TEXT, stay TEXT, source TEXT, official INT, price INT);
    """)
    # early versions stored Morning/Afternoon; there is now one check a day
    db.execute("UPDATE OR IGNORE runs SET slot='Daily' WHERE slot!='Daily'")
    db.commit()
    return db


def site_name(s):
    """Merge country versions of one site: Expedia.com.my -> Expedia, br.Bluepillow.com -> Bluepillow."""
    low = (s or "Unknown").lower()
    for k, v in {"hoteis.com": "Hotels.com", "hotels.com": "Hotels.com", "expedia": "Expedia",
                 "bluepillow": "Bluepillow", "travelmyth": "Travelmyth", "booking.com": "Booking.com"}.items():
        if low == k or (k in low and k in ("expedia", "bluepillow", "travelmyth")):
            return v
    return s or "Unknown"


def category(room, rules):
    low = room.lower()
    return next((c for c, words in rules if any(w in low for w in words)), "Other")


def price_of(x):
    return (x.get("rate_per_night") or {}).get("extracted_lowest")


def parse(d, rules, adults):
    rooms, sites = {}, {}
    for block in ("featured_prices", "prices"):
        for s in d.get(block) or []:
            src, p = site_name(s.get("source")), price_of(s)
            if p:
                old = sites.get(src)
                sites[src] = (int(bool(s.get("official")) or bool(old and old[0])), min(p, old[1]) if old else p)
            for m in s.get("rooms") or []:
                name = m.get("name") or "Unnamed room"
                for r in m.get("rates") or [m]:
                    rp = price_of(r)
                    if not rp:
                        continue
                    k = (src, name, category(name, rules), r.get("num_guests") or m.get("num_guests") or adults,
                         int(bool(r.get("breakfast_included"))), int(bool(r.get("free_cancellation"))))
                    rooms[k] = min(rp, rooms.get(k, rp))
    return rooms, sites


def collect(force=False):
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))
    now = dt.datetime.now(IST)
    day, slot = now.date().isoformat(), "Daily"
    h, m = map(int, cfg["check_time"].split(":"))
    # five minutes of tolerance for a PC clock that runs slightly fast
    if not force and now < now.replace(hour=h, minute=m, second=0, microsecond=0) - dt.timedelta(minutes=5):
        log(f"Today's check is at {cfg['check_time']}; no searches used.")
        return "ok"
    key, db = load_key(), database()
    db.execute("BEGIN IMMEDIATE")          # two copies started together cannot both collect
    row = db.execute("SELECT id, status, started FROM runs WHERE day=? AND slot=?", (day, slot)).fetchone()
    if row and not force:
        busy = row[1] == "running" and now - dt.datetime.fromisoformat(row[2]) < dt.timedelta(minutes=20)
        if row[1] == "ok" or busy:
            db.rollback()
            log(f"The check for {day} is already done or running; no searches used.")
            return "ok"
    if row:
        rid = row[0]
        db.execute("UPDATE runs SET status='running', started=? WHERE id=?", (now.isoformat(), rid))
    else:
        rid = db.execute("INSERT INTO runs(day,slot,started,status) VALUES(?,?,?,'running')",
                         (day, slot, now.isoformat())).lastrowid
    db.commit()

    done = set() if force else {tuple(r) for r in
        db.execute("SELECT hotel, stay FROM checks WHERE run_id=? AND ok=1", (rid,))}
    jobs = [(h, now.date() + dt.timedelta(days=n)) for n in cfg["days_ahead"] for h in cfg["hotels"]]
    jobs = [j for j in jobs if (j[0]["name"], j[1].isoformat()) not in done]
    status, left = "ok", None
    try:
        left = call(key, "account.json").get("total_searches_left")
        if left is not None and left < len(jobs) + cfg.get("keep_searches_in_reserve", 0):
            raise RuntimeError(f"only {left} searches left; this check needs {len(jobs)}")
        for h, stay in jobs:
            s, ok, note, rooms, sites = stay.isoformat(), 1, "", {}, {}
            try:
                d = call(key, "search.json", engine="google_hotels", q=h["name"], property_token=h["token"],
                         check_in_date=s, check_out_date=(stay + dt.timedelta(days=1)).isoformat(),
                         adults=cfg["adults"], currency="INR", gl="in", hl="en")
                rooms, sites = parse(d, cfg["category_rules"], cfg["adults"])
                note = "" if rooms else "No room prices found"
            except Exception as e:
                ok, note, status = 0, str(e), "partial"
            for t in ("rooms", "sites", "checks"):
                db.execute(f"DELETE FROM {t} WHERE run_id=? AND hotel=? AND stay=?", (rid, h["name"], s))
            db.executemany("INSERT INTO rooms VALUES(?,?,?,?,?,?,?,?,?,?)",
                           [(rid, h["name"], s, *k, p) for k, p in rooms.items()])
            db.executemany("INSERT INTO sites VALUES(?,?,?,?,?,?)",
                           [(rid, h["name"], s, k, *v) for k, v in sites.items()])
            db.execute("INSERT INTO checks VALUES(?,?,?,?,?)", (rid, h["name"], s, ok, note))
            db.commit()
            log(f"{h['name']} {s}: {len(rooms)} room rates, {len(sites)} sites {note}")
        try:
            left = call(key, "account.json").get("total_searches_left")
        except RuntimeError:
            pass
    except Exception as e:
        status = "failed"
        log(f"Check failed: {e}")
    db.execute("UPDATE runs SET status=?, searches_left=? WHERE id=?", (status, left, rid))
    db.commit()
    log(f"Daily check: {status}. Searches left: {left}")
    return status


def render():
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))
    db = database()
    since = (dt.datetime.now(IST).date() - dt.timedelta(days=60)).isoformat()
    ids = "SELECT id FROM runs WHERE day>=?"
    q = lambda sql: [list(r) for r in db.execute(sql, (since,))]
    data = {
        "hotels": [h["name"] for h in cfg["hotels"]], "adults": cfg["adults"],
        "categories": [c for c, _ in reversed(cfg["category_rules"])] + ["Other"],
        "runs": q("SELECT id,day,slot,started,status,searches_left FROM runs WHERE day>=? "
                  "ORDER BY day, started"),
        "checks": q(f"SELECT run_id,hotel,stay,ok,note FROM checks WHERE run_id IN ({ids})"),
        "rooms": q("SELECT run_id,hotel,stay,source,room,category,guests,breakfast,free_cancel,price "
                   f"FROM rooms WHERE run_id IN ({ids})"),
        "sites": q(f"SELECT run_id,hotel,stay,source,official,price FROM sites WHERE run_id IN ({ids})"),
    }
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    html = (HERE / "template.html").read_text(encoding="utf-8").replace("/*DATA*/null", blob)
    tmp = HERE / "dashboard.tmp"
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, HERE / "dashboard.html")


if __name__ == "__main__":
    result = "ok" if "--render" in sys.argv else collect("--force" in sys.argv)
    render()
    if result != "ok":
        sys.exit(1)      # lets GitHub show the run as failed
