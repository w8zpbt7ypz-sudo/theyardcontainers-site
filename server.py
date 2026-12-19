#!/usr/bin/env python3
"""The Yard Containers — local prototype. Python stdlib + SQLite only."""
import notify, secrets, threading, logging
import os, json, sqlite3, base64, hmac, hashlib, time, uuid, re, html, datetime, urllib.request, urllib.parse
from xml.sax.saxutils import escape as xml_escape
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DB_PATH", os.path.join(ROOT, "yards.db"))
PORT = int(os.environ.get("PORT", "8000"))
BASE_URL = os.environ.get("BASE_URL", f"http://localhost:{PORT}")
CANONICAL_URL = os.environ.get("CANONICAL_URL", "https://theyardcontainers.com")  # public site domain
STRIPE_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WHSEC = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_API_BASE = os.environ.get("STRIPE_API_BASE", "https://api.stripe.com")   # override only in tests
LLM_KEY = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
LLM_BASE = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
LLM_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
ADMIN_PW = os.environ.get("ADMIN_PASSWORD", "demo")  # "demo" is for local only; production refuses to start with it
STRIPE_PK = os.environ.get("STRIPE_PUBLISHABLE_KEY", "")
PRODUCTION = os.environ.get("APP_ENV", "").lower() == "production"
SECRET_KEY = os.environ.get("SECRET_KEY") or hashlib.sha256(("yards:" + ADMIN_PW).encode()).hexdigest()
CRON_TOKEN = os.environ.get("CRON_TOKEN", "")
VOICE_SECRET = os.environ.get("VOICE_SECRET", "")
RETELL_API_KEY = os.environ.get("RETELL_API_KEY", "")
RETELL_AGENT_ID = os.environ.get("RETELL_AGENT_ID", "agent_99d6cc33d6d94f7e1e462f0be8")
RETELL_API_BASE = os.environ.get("RETELL_API_BASE", "https://api.retellai.com")
TWILIO_VOICE_URL = os.environ.get("TWILIO_VOICE_URL", "https://theyardcontainers.onrender.com/twilio/voice")
PHONE_DISPLAY = "(855) 768-YARD (855-768-9273)"
PHONE_TEL = "+18557689273"  # shared secret for the AI phone assistant (X-Voice-Secret)
REMINDER_LOOP = os.environ.get("REMINDER_LOOP", "1") == "1"   # in-process day-before reminder loop
REMINDER_HOUR = int(os.environ.get("REMINDER_HOUR", "9"))        # local hour after which day-before reminders go out
DRIVERS = (1, 2, 3)
DEMO = not STRIPE_KEY

# ---- Single source of truth for prices (USD). Chat may only quote from here. ----
PRICES = {
 "buy":   {"20": {"pickup": 1945}, "40": {"pickup": 2545}},   # delivered = pickup price + ZIP delivery fee
 "rent":  {"20": {"monthly": 125}, "40": {"monthly": 175} },
 "lease": {"20": {"monthly": 175}, "40": {"monthly": 225}},   # delivery / swap / pickup each = ZIP delivery fee
 "rto":   {"20": {"monthly": 111, "months": 36}, "40": {"monthly": 139, "months": 36}},
}
# ---- Delivery pricing (est.) — edit this ONE table. (max_miles, base_fee, per_mile_over, over_miles) ----
ORIGIN = (42.288819, -85.518205)   # 5672 E Michigan Ave, Comstock MI 49048 (US Census geocoder)
ROAD_FACTOR = 1.25                 # straight-line -> road miles (est.)
DELIVERY_BANDS = [                 # last band ends at 100 mi; beyond = call for quote
    (15,  150, 0,    0),
    (30,  200, 0,    0),
    (60,  250, 0,    0),
    (100, 300, 0,    0),
]                                  # beyond last band (100 mi) = call for quote
WESTERN_DELIVERY_FEE = 1272        # competitor benchmark (user-supplied)
# Fuel/weather stay at $0 until owner sets rates. Deposit: 25% per line, min $300/container.
FUEL_PERCENT = float(os.environ.get("FUEL_PERCENT", "0"))       # % of transport; OWNER DECISION (default $0)
FUEL_PER_MILE = float(os.environ.get("FUEL_PER_MILE", "0"))     # $/mile fuel add-on; OWNER DECISION (default $0)
WEATHER_FEE = int(os.environ.get("WEATHER_FEE", "0"))           # flat $ per line when weather applies; OWNER DECISION (default $0)
WEATHER_SEASONAL = os.environ.get("WEATHER_SEASONAL", "0") == "1"  # Dec–Mar auto weather; OWNER DECISION
DEPOSIT_PERCENT = int(os.environ.get("DEPOSIT_PERCENT", "25"))  # of each buy line total
DEPOSIT_MIN_PER_CONTAINER = int(os.environ.get("DEPOSIT_MIN_PER_CONTAINER", "300"))  # floor per delivery line
INSTALLMENT_COUNT = int(os.environ.get("INSTALLMENT_COUNT", "3"))  # OWNER DECISION placeholder
ZIPS = {}
def load_zips():
    import csv
    with open(os.path.join(ROOT, "static", "zcta_centroids.csv")) as f:
        for r in csv.DictReader(f): ZIPS[r["zip"]] = (float(r["lat"]), float(r["lon"]))
def haversine(a, b):
    import math
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2-la1)/2)**2 + math.cos(la1)*math.cos(la2)*math.sin((lo2-lo1)/2)**2
    return 3958.8 * 2 * math.asin(math.sqrt(h))
def quote_delivery(zipc):
    """Returns {'zip','miles','fee'} ; fee None => call for quote ; error if unknown ZIP."""
    zipc = (zipc or "").strip()[:5]
    if not ZIPS: load_zips()
    if zipc not in ZIPS: return {"zip": zipc, "error": "Unknown ZIP"}
    miles = round(haversine(ORIGIN, ZIPS[zipc]) * ROAD_FACTOR, 1)
    for mx, base, per, over in DELIVERY_BANDS:
        if miles <= mx:
            return {"zip": zipc, "miles": miles, "fee": int(round(base + max(0, miles - over) * per)) if per else base}
    return {"zip": zipc, "miles": miles, "fee": None}

# ---- Full container catalog (catalog.json). Behind a review flag: nothing changes live until CATALOG_LIVE=1. ----
CATALOG_LIVE = os.environ.get("CATALOG_LIVE", "0") == "1"
with open(os.path.join(ROOT, "catalog.json")) as _f: CATALOG = json.load(_f)
CAT = {i["sku"]: i for i in CATALOG["items"]}
LEGACY = CATALOG["legacy_sizes"]          # "20" -> "20-std-wwt", "40" -> "40-std-wwt"
def catalog_item(size, live=None):
    """Resolve a size/SKU to {'sku','name','pickup','surcharge'} or None if not orderable online."""
    live = CATALOG_LIVE if live is None else live
    size = str(size or "").strip().rstrip("'").replace("ft", "").strip().lower()
    if not live:
        if size in ("20", "40"): return {"sku": size, "name": f"{size}' standard (used WWT)", "pickup": PRICES["buy"][size]["pickup"], "surcharge": 0}
        return None
    sku = LEGACY.get(size, size); i = CAT.get(sku)
    if not i or not i["orderable"] or not i["pickup"]: return None
    return {"sku": sku, "name": f"{i['name']} – {i['condition']}", "pickup": i["pickup"], "surcharge": i["delivery_surcharge"]}
def size_label(size):
    i = CAT.get(str(size)); return f"{i['name']} ({i['condition']})" if i else f"{size}'"
def catalog_delivered(fee, live=None):
    live = CATALOG_LIVE if live is None else live
    if fee is None: return {}
    if not live: return {}
    return {i["sku"]: i["pickup"] + fee + i["delivery_surcharge"] for i in CATALOG["items"] if i["orderable"] and i["pickup"]}

LABEL = {"buy": "Buy", "rent": "Storage rental", "lease": "Job-site lease", "rto": "Rent-to-own"}
# Feature flag: which products are offered. Sales only for now; rental code stays intact.
# Re-enable later with e.g. ENABLED_PRODUCTS=buy,rent (future: on-site storage at the Comstock yard).
ENABLED = [p for p in (x.strip().lower() for x in os.environ.get("ENABLED_PRODUCTS", "buy").split(",")) if p in LABEL] or ["buy"]
RENTALS_ON = any(p != "buy" for p in ENABLED)
NOT_OFFERED = ("We're selling containers only right now. Storage rentals at our Comstock yard are coming soon - "
               "call (855) 768-YARD or email info@theyardcontainers.com to get on the list.")
def product_error(product):
    return None if product in ENABLED else NOT_OFFERED
FAQ = {
 "wind": "Wind & watertight means no holes, working doors and seals; it may show dents and surface rust.",
 "access": "Delivery needs about 70–80 ft of straight, level access for a 20' and 120–130 ft for a 40', plus overhead clearance.",
 "permit": "Permit rules vary by township/city — please check with your local zoning office.",
 "area": "We deliver within 100 miles of Comstock, MI. Farther deliveries are quoted separately by our team.",
 "surface": "Firm, level ground; gravel or blocks under the corners work well.",
}

def db():
    c = sqlite3.connect(DB, timeout=15); c.row_factory = sqlite3.Row; return c

def ensure_data_dir():
    """Create the folder holding the SQLite file (e.g. a mounted persistent disk at /var/data)."""
    d = os.path.dirname(os.path.abspath(DB))
    os.makedirs(d, exist_ok=True)
    return d

def init_db():
    ensure_data_dir()
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, created TEXT, product TEXT, size TEXT, mode TEXT,
      name TEXT, phone TEXT, email TEXT, address TEXT, date TEXT, notes TEXT,
      one_time INTEGER, monthly INTEGER, status TEXT, stripe_session TEXT, container_id TEXT, driver INTEGER,
      zip TEXT, miles REAL, delivery_fee INTEGER);
    CREATE TABLE IF NOT EXISTS containers(id TEXT PRIMARY KEY, size TEXT, status TEXT, order_id TEXT);
    CREATE TABLE IF NOT EXISTS chats(sid TEXT PRIMARY KEY, state TEXT);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS sms_threads(customer_phone TEXT PRIMARY KEY, session_id TEXT NOT NULL,
      human_takeover INTEGER NOT NULL DEFAULT 0, last_activity TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS delivery_lines(
      id TEXT PRIMARY KEY, order_id TEXT NOT NULL, line_no INTEGER NOT NULL,
      product TEXT, size TEXT, mode TEXT, condition TEXT, container_id TEXT,
      delivery_date TEXT, miles REAL, transport_fee INTEGER, fuel_fee INTEGER, weather_fee INTEGER,
      container_price INTEGER, line_total INTEGER,
      status TEXT, charged_at TEXT, stripe_ref TEXT, weather_applied INTEGER NOT NULL DEFAULT 0,
      driver INTEGER, UNIQUE(order_id, line_no));
    CREATE TABLE IF NOT EXISTS installments(
      id TEXT PRIMARY KEY, order_id TEXT NOT NULL, seq INTEGER NOT NULL,
      amount INTEGER NOT NULL, due_date TEXT, status TEXT, charged_at TEXT, stripe_ref TEXT,
      UNIQUE(order_id, seq));
    """)
    c.execute("PRAGMA journal_mode=WAL")
    cols = {r[1] for r in c.execute("PRAGMA table_info(orders)")}
    if "sms_opt_in" not in cols: c.execute("ALTER TABLE orders ADD COLUMN sms_opt_in INTEGER NOT NULL DEFAULT 0")
    for col, decl in (("deposit", "INTEGER"), ("balance", "INTEGER"), ("payment_plan", "TEXT"),
                      ("deposit_paid_at", "TEXT")):
        if col not in cols: c.execute(f"ALTER TABLE orders ADD COLUMN {col} {decl}")
    # Non-destructive: each legacy single-container order becomes one delivery line.
    for o in c.execute("select * from orders").fetchall():
        n = c.execute("select count(*) from delivery_lines where order_id=?", (o["id"],)).fetchone()[0]
        if n: continue
        lid = "DL-" + uuid.uuid4().hex[:8].upper()
        fee = o["delivery_fee"] if o["delivery_fee"] is not None else 0
        one = o["one_time"] if o["one_time"] is not None else 0
        c.execute("""insert into delivery_lines(id,order_id,line_no,product,size,mode,condition,container_id,
            delivery_date,miles,transport_fee,fuel_fee,weather_fee,container_price,line_total,status,charged_at,stripe_ref,weather_applied,driver)
            values(?,?,1,?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,?,?)""",
            (lid, o["id"], o["product"], o["size"], o["mode"], None, o["container_id"],
             o["date"], o["miles"], fee, max(0, one - (fee or 0)), one,
             "charged" if o["status"] == "paid" else "scheduled",
             None, o["stripe_session"], 0, o["driver"]))
        if o["deposit"] is None and o["one_time"] is not None:
            dep = deposit_amount(o["one_time"], o["product"])
            bal = max(0, (o["one_time"] or 0) - dep) if o["product"] == "buy" else 0
            plan = o["payment_plan"] or ("per_delivery" if o["product"] == "buy" else "full")
            c.execute("update orders set deposit=?, balance=?, payment_plan=? where id=?", (dep, bal, plan, o["id"]))
    notify.init(c)
    for i in DRIVERS:   # placeholders; edit in /admin/settings
        for k, v in (("name", f"Driver {i}"), ("phone", f"[driver {i} phone]"), ("email", f"[driver {i} email]"),
                     ("pin", os.environ.get(f"DRIVER{i}_PIN") or f"{secrets.randbelow(900000)+100000}")):
            c.execute("insert or ignore into settings values(?,?)", (f"driver{i}_{k}", v))
    c.execute("insert or ignore into settings values(?,?)", ("deposit_percent", str(DEPOSIT_PERCENT)))
    c.execute("insert or ignore into settings values(?,?)", ("deposit_min_per_container", str(DEPOSIT_MIN_PER_CONTAINER)))
    c.execute("insert or ignore into settings values(?,?)", ("installment_count", str(INSTALLMENT_COUNT)))
    if not c.execute("select count(*) from containers").fetchone()[0]:
        for i in range(1, 11):
            c.execute("insert into containers values(?,?,?,NULL)", (f"YC-{i:03d}", "20" if i <= 5 else "40", "available"))
    c.commit(); c.close()

def price_order(product, size, mode, fee):
    """fee = ZIP delivery fee (0 for pickup). Returns (one_time, monthly)."""
    if product == "buy":
        it = catalog_item(size)
        if not it: raise ValueError("That container isn't available online - call (855) 768-YARD for a quote")
        return it["pickup"] + ((fee + it["surcharge"]) if mode == "delivered" else 0), 0
    return fee, PRICES[product][size]["monthly"]

def deposit_percent_value(c=None):
    """DEPOSIT_PERCENT / settings.deposit_percent (default 25)."""
    if c is not None:
        try: return int(setting(c, "deposit_percent", str(DEPOSIT_PERCENT)))
        except ValueError: pass
    return DEPOSIT_PERCENT

def deposit_min_value(c=None):
    """DEPOSIT_MIN_PER_CONTAINER / settings.deposit_min_per_container (default 300)."""
    if c is not None:
        try: return int(setting(c, "deposit_min_per_container", str(DEPOSIT_MIN_PER_CONTAINER)))
        except ValueError: pass
    return DEPOSIT_MIN_PER_CONTAINER

def installment_count_value(c=None):
    """INSTALLMENT_COUNT / settings.installment_count."""
    if c is not None:
        try: return max(1, int(setting(c, "installment_count", str(INSTALLMENT_COUNT))))
        except ValueError: pass
    return max(1, INSTALLMENT_COUNT)

def line_deposit_amount(line_total, product="buy", c=None):
    """Deposit for one buy delivery line: max(25% of line total, $300), capped at the line total."""
    total = int(line_total or 0)
    if product != "buy": return total
    if total <= 0: return 0
    raw = int(round(total * deposit_percent_value(c) / 100.0))
    return min(total, max(raw, deposit_min_value(c)))

def deposit_amount(total, product="buy", c=None, line_totals=None):
    """Order deposit = sum of per-line deposits when line_totals given; else treat total as one line."""
    if product != "buy": return int(total or 0)
    if line_totals is not None:
        return sum(line_deposit_amount(t, product, c) for t in line_totals)
    return line_deposit_amount(total, product, c)

def compute_fuel_fee(transport, miles):
    """Fuel surcharge. Defaults to $0 until owner sets FUEL_PERCENT / FUEL_PER_MILE."""
    transport = int(transport or 0); miles = float(miles or 0)
    return int(round(transport * FUEL_PERCENT / 100.0 + miles * FUEL_PER_MILE))

def compute_weather_fee(delivery_date="", weather_applied=False):
    """Weather surcharge. Defaults to $0. Applied when flagged or (if WEATHER_SEASONAL) Dec–Mar."""
    if weather_applied: return WEATHER_FEE
    if WEATHER_SEASONAL and delivery_date:
        try:
            m = datetime.date.fromisoformat(str(delivery_date)[:10]).month
            if m in (12, 1, 2, 3): return WEATHER_FEE
        except ValueError: pass
    return 0

def price_delivery_line(product, size, mode, zipc, delivery_date="", weather_applied=False):
    """Per-line transport (existing bands) + fuel + weather + container price. Returns dict."""
    mode = mode or "delivered"
    q = {"zip": zipc or "", "miles": None, "fee": 0}
    if mode == "delivered":
        q = quote_delivery(zipc or "")
        if q.get("error"): raise ValueError("Unknown ZIP code")
        if q["fee"] is None: raise ValueError(f"{q['miles']} mi is beyond our 100-mile delivery area — call for a quote")
    transport = int(q.get("fee") or 0)
    fuel = compute_fuel_fee(transport, q.get("miles") or 0)
    weather = compute_weather_fee(delivery_date, weather_applied)
    one, mon = price_order(product, size, mode, transport)
    # container_price = one_time minus transport (buy); rentals keep transport as one_time
    if product == "buy":
        container_price = one - transport - (catalog_item(size)["surcharge"] if mode == "delivered" and catalog_item(size) else 0)
        # price_order already included transport+surcharge in one; rebuild cleanly:
        it = catalog_item(size)
        container_price = it["pickup"]
        surcharge = it["surcharge"] if mode == "delivered" else 0
        line_total = container_price + (transport + surcharge + fuel + weather if mode == "delivered" else 0)
        return {"zip": q.get("zip"), "miles": q.get("miles"), "transport_fee": transport if mode == "delivered" else 0,
                "fuel_fee": fuel if mode == "delivered" else 0, "weather_fee": weather if mode == "delivered" else 0,
                "container_price": container_price, "surcharge": surcharge, "line_total": line_total, "monthly": 0, "mode": mode, "size": it["sku"]}
    return {"zip": q.get("zip"), "miles": q.get("miles"), "transport_fee": transport, "fuel_fee": fuel,
            "weather_fee": weather, "container_price": 0, "surcharge": 0,
            "line_total": transport + fuel + weather, "monthly": mon, "mode": mode, "size": size}

def parse_order_lines(d):
    """Normalize payload to a list of line dicts. Supports legacy single fields or lines[] / size_N."""
    lines = d.get("lines")
    if isinstance(lines, str):
        try: lines = json.loads(lines)
        except ValueError: lines = None
    if isinstance(lines, list) and lines:
        out = []
        for i, ln in enumerate(lines):
            if not isinstance(ln, dict): continue
            raw_p = ln.get("product") if ln.get("product") not in (None, "") else d.get("product")
            out.append({
                "product": (raw_p if raw_p is not None else "buy").lower().strip(),
                "size": str(ln.get("size") or "").strip(),
                "mode": (ln.get("mode") or d.get("mode") or "delivered").lower(),
                "date": (ln.get("date") or ln.get("delivery_date") or "").strip(),
                "weather_applied": truthy(ln.get("weather_applied")),
            })
        if out: return out
    # Form fields size_0 / date_0 / mode_0 ...
    indexed = []
    for i in range(0, 50):
        sz = d.get(f"size_{i}")
        if sz is None or str(sz).strip() == "": 
            if i == 0 and d.get("size"): break
            if i > 0: break
            continue
        raw_p = d.get(f"product_{i}")
        if raw_p in (None, ""): raw_p = d.get("product")
        indexed.append({
            "product": (raw_p if raw_p is not None else "buy").lower().strip(),
            "size": str(sz).strip(),
            "mode": (d.get(f"mode_{i}") or d.get("mode") or "delivered").lower(),
            "date": str(d.get(f"date_{i}") or d.get("date") or "").strip(),
            "weather_applied": truthy(d.get(f"weather_{i}")),
        })
    if indexed: return indexed
    # Legacy single-container
    raw_p = d.get("product")
    return [{
        "product": (raw_p if raw_p is not None else "buy").lower().strip() if raw_p != "" else "",
        "size": str(d.get("size") or "").strip(),
        "mode": (d.get("mode") or "delivered").lower(),
        "date": str(d.get("date") or "").strip(),
        "weather_applied": truthy(d.get("weather_applied")),
    }]

def build_installment_schedule(c, oid, balance, count=None, start=None):
    """Split balance into INSTALLMENT_COUNT rows (last row gets remainder). Sums to balance."""
    count = count or installment_count_value(c)
    balance = int(balance or 0)
    if balance <= 0 or count <= 0: return []
    base = balance // count; rem = balance - base * count
    start = start or datetime.date.today()
    ids = []
    for i in range(count):
        amt = base + (rem if i == count - 1 else 0)
        iid = "IN-" + uuid.uuid4().hex[:8].upper()
        due = (start + datetime.timedelta(days=30 * (i + 1))).isoformat()
        c.execute("insert into installments(id,order_id,seq,amount,due_date,status,charged_at,stripe_ref) values(?,?,?,?,?,'scheduled',NULL,NULL)",
                  (iid, oid, i + 1, amt, due))
        ids.append(iid)
    return ids

def truthy(v):
    if isinstance(v, bool): return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on", "y")

def create_order(d):
    """Create one parent order with one delivery_line per container. Legacy single-container payloads still work.
    Returns order id, or raises ValueError (unknown ZIP / call for quote)."""
    raw_lines = parse_order_lines(d)
    if not raw_lines: raise ValueError("At least one container is required")
    plan = (d.get("payment_plan") or "per_delivery").strip().lower()
    if plan not in ("per_delivery", "installments", "full"): plan = "per_delivery"
    default_date = d.get("date") or (datetime.date.today() + datetime.timedelta(days=2)).isoformat()
    priced = []
    for ln in raw_lines:
        product = ln["product"]
        if product_error(product): raise ValueError(product_error(product))
        product = product or "buy"
        size, mode = ln["size"], (ln["mode"] if product == "buy" else "delivered") or "delivered"
        if product == "buy":
            if not catalog_item(size): raise ValueError("That container isn't available online - call (855) 768-YARD for a quote" if CATALOG_LIVE else "Size must be 20 or 40")
        elif size not in ("20", "40"): raise ValueError("Size must be 20 or 40")
        date = ln["date"] or default_date
        if date:
            try: datetime.date.fromisoformat(str(date)[:10])
            except ValueError: raise ValueError("date must be YYYY-MM-DD")
        pl = price_delivery_line(product, size, mode, d.get("zip", ""), date, ln.get("weather_applied"))
        pl.update(product=product, date=date, weather_applied=1 if ln.get("weather_applied") else 0)
        priced.append(pl)
    # Parent mirrors first line for legacy columns; totals sum all lines.
    first = priced[0]
    total_one = sum(p["line_total"] for p in priced)
    total_mon = sum(p["monthly"] for p in priced)
    # Multi-line buy: one shared monthly not supported; monthly only on single rental lines.
    product = first["product"]; size = first["size"]; mode = first["mode"]
    if any(p["product"] != product for p in priced):
        raise ValueError("All containers on one order must be the same product type")
    oid = "ORD-" + uuid.uuid4().hex[:6].upper()
    c = db()
    dep = deposit_amount(total_one, product, c, line_totals=[p["line_total"] for p in priced])
    bal = max(0, total_one - dep) if product == "buy" else 0
    if product != "buy": plan = "full"
    c.execute("""insert into orders(id,created,product,size,mode,name,phone,email,address,date,notes,one_time,monthly,status,
        stripe_session,container_id,driver,zip,miles,delivery_fee,sms_opt_in,deposit,balance,payment_plan,deposit_paid_at)
        values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, datetime.datetime.now().isoformat(timespec="seconds"),
         product, size, mode, d.get("name",""), d.get("phone",""), d.get("email",""), d.get("address",""),
         first["date"], d.get("notes",""), total_one, total_mon, "pending", None, None, None,
         first.get("zip") or d.get("zip",""), first.get("miles"), first.get("transport_fee"),
         1 if truthy(d.get("sms_opt_in")) else 0, dep, bal, plan, None))
    for i, p in enumerate(priced, 1):
        lid = "DL-" + uuid.uuid4().hex[:8].upper()
        transport = p["transport_fee"] + p.get("surcharge", 0)
        c.execute("""insert into delivery_lines(id,order_id,line_no,product,size,mode,condition,container_id,
            delivery_date,miles,transport_fee,fuel_fee,weather_fee,container_price,line_total,status,charged_at,stripe_ref,weather_applied,driver)
            values(?,?,?,?,?,?,NULL,NULL,?,?,?,?,?,?,?,'scheduled',NULL,NULL,?,NULL)""",
            (lid, oid, i, p["product"], p["size"], p["mode"], p["date"], p.get("miles"),
             transport, p["fuel_fee"], p["weather_fee"], p["container_price"], p["line_total"], p["weather_applied"]))
    if plan == "installments" and bal > 0:
        build_installment_schedule(c, oid, bal)
    c.commit(); c.close()
    if ALERT_PHONE: threading.Thread(target=alert_new_order_sms, args=(oid,), daemon=True).start()
    return oid

ALERT_PHONE = os.environ.get("ALERT_PHONE", "").strip()

def new_order_sms_text(o):
    try:
        c = db(); n = c.execute("select count(*) from delivery_lines where order_id=?", (o["id"],)).fetchone()[0]; c.close()
    except Exception: n = 0
    multi = f", {n} containers" if n and n > 1 else ""
    keys = o.keys() if hasattr(o, "keys") else o
    dep = o["deposit"] if "deposit" in keys and o["deposit"] is not None else o["one_time"]
    t = (f"New order {o['id']}: {LABEL.get(o['product'], o['product'])} {size_label(o['size'])}{multi}, {o['mode']}. "
         f"{o['name']} {o['phone']}. {o['address'] or '-'} ZIP {o['zip'] or '-'}. Total ${o['one_time']}"
         + (f" deposit ${dep}" if o["product"] == "buy" else "")
         + (f" +${o['monthly']}/mo" if o['monthly'] else ""))
    tail = f". Admin: {BASE_URL}/admin"
    return t[:320 - len(tail)] + tail

def alert_new_order_sms(oid):
    """Text the owner (ALERT_PHONE) about every new order, web or phone. Never raises."""
    if not ALERT_PHONE: return
    c = db()
    try:
        o = c.execute("select * from orders where id=?", (oid,)).fetchone()
        if o: notify.send(c, "sms", ALERT_PHONE, "", new_order_sms_text(o), "alert_new_order_sms", oid); c.commit()
    except Exception as e: logging.warning("new-order SMS alert failed: %s", e)
    finally: c.close()

def assign_driver(c, date):
    # Auto-assign: driver with fewest jobs that date; max 4 jobs/driver/day, else roll to next day.
    d = datetime.date.fromisoformat(date)
    for _ in range(30):
        loads = {i: c.execute("select count(*) from orders where driver=? and date=? and status='paid'", (i, d.isoformat())).fetchone()[0] for i in (1, 2, 3)}
        drv = min(loads, key=lambda k: (loads[k], k))
        if loads[drv] < 4: return drv, d.isoformat()
        d += datetime.timedelta(days=1)
    return 1, d.isoformat()

def _alloc_size(size):
    return {v: k for k, v in LEGACY.items()}.get(size, size)

def mark_paid(oid, session=None):
    """Mark deposit paid (order confirmed). Idempotent. Assigns inventory per delivery line; parent keeps first line's box/driver for legacy views."""
    c = db()
    try:
        cur = c.execute("update orders set status='paid', stripe_session=coalesce(?,stripe_session), deposit_paid_at=coalesce(deposit_paid_at, ?) where id=? and status!='paid'",
                        (session, datetime.datetime.now().isoformat(timespec="seconds"), oid))
        if cur.rowcount != 1: c.rollback(); return False
        o = c.execute("select * from orders where id=?", (oid,)).fetchone()
        inv_status = {"buy": "sold", "rent": "rented", "lease": "leased", "rto": "rented"}[o["product"]]
        lines = c.execute("select * from delivery_lines where order_id=? order by line_no", (oid,)).fetchall()
        first_cid, first_drv, first_date = None, None, o["date"]
        for ln in lines:
            box = c.execute("select id from containers where size=? and status='available' order by id limit 1", (_alloc_size(ln["size"]),)).fetchone()
            cid = box["id"] if box else None
            if cid: c.execute("update containers set status=?, order_id=? where id=?", (inv_status, oid, cid))
            drv, date = assign_driver(c, ln["delivery_date"] or o["date"])
            c.execute("update delivery_lines set container_id=?, driver=?, delivery_date=? where id=?",
                      (cid or "BACKORDER (source new box)", drv, date, ln["id"]))
            if first_cid is None:
                first_cid, first_drv, first_date = (cid or "BACKORDER (source new box)"), drv, date
        c.execute("update orders set container_id=?, driver=?, date=? where id=?", (first_cid, first_drv, first_date, oid))
        # Buy + full payment plan with no remaining balance: mark lines charged
        if o["product"] == "buy" and (o["balance"] or 0) == 0:
            c.execute("update delivery_lines set status='charged', charged_at=?, stripe_ref=coalesce(stripe_ref,?) where order_id=?",
                      (datetime.datetime.now().isoformat(timespec="seconds"), session, oid))
        o = c.execute("select * from orders where id=?", (oid,)).fetchone()
        notify_paid(c, o)
        c.commit(); return True
    except Exception:
        c.rollback(); raise
    finally:
        c.close()

def order_lines(oid):
    c = db(); rows = c.execute("select * from delivery_lines where order_id=? order by line_no", (oid,)).fetchall(); c.close(); return rows

def charge_delivery_line(line_id, session=None, demo=False):
    """Charge the balance share for one delivery line (per_delivery plan). Returns (ok, message)."""
    c = db()
    try:
        ln = c.execute("select * from delivery_lines where id=?", (line_id,)).fetchone()
        if not ln: return False, "line not found"
        o = c.execute("select * from orders where id=?", (ln["order_id"],)).fetchone()
        if not o or o["status"] != "paid": return False, "deposit not paid"
        if o["payment_plan"] != "per_delivery": return False, "order is not on per_delivery plan"
        if ln["status"] in ("charged", "dispatched", "delivered"): return False, "already charged"
        ref = session or (("demo_line_" + uuid.uuid4().hex[:8]) if demo or DEMO else None)
        if not ref and not DEMO: return False, "stripe ref required in live mode"
        now = datetime.datetime.now().isoformat(timespec="seconds")
        c.execute("update delivery_lines set status='charged', charged_at=?, stripe_ref=? where id=?", (now, ref, line_id))
        # Reduce order balance by this line's share of remaining (line_total proportional); simple: subtract line_total * (1 - deposit%) 
        share = ln["line_total"] - line_deposit_amount(ln["line_total"], o["product"], c)
        new_bal = max(0, (o["balance"] or 0) - share)
        c.execute("update orders set balance=? where id=?", (new_bal, o["id"]))
        c.commit(); return True, "charged"
    except Exception:
        c.rollback(); raise
    finally:
        c.close()

def dispatch_delivery_line(line_id):
    """Mark line dispatched. Blocked until charged when payment_plan is per_delivery."""
    c = db()
    try:
        ln = c.execute("select * from delivery_lines where id=?", (line_id,)).fetchone()
        if not ln: return False, "line not found"
        o = c.execute("select * from orders where id=?", (ln["order_id"],)).fetchone()
        if not o or o["status"] != "paid": return False, "deposit not paid"
        if o["payment_plan"] == "per_delivery" and ln["status"] not in ("charged", "dispatched", "delivered"):
            return False, "charge balance for this delivery before dispatch"
        if o["payment_plan"] == "installments":
            open_amt = c.execute("select coalesce(sum(amount),0) from installments where order_id=? and status!='paid'", (o["id"],)).fetchone()[0]
            # Installments don't block individual dispatch once deposit paid; owner may still charge installments separately.
            pass
        if ln["status"] == "scheduled":
            # installments / full: allow dispatch without per-line charge
            c.execute("update delivery_lines set status='dispatched' where id=?", (line_id,))
        else:
            c.execute("update delivery_lines set status='dispatched' where id=? and status in ('charged','dispatched')", (line_id,))
        c.commit(); return True, "dispatched"
    except Exception:
        c.rollback(); raise
    finally:
        c.close()

def charge_installment(inst_id, session=None, demo=False):
    c = db()
    try:
        inst = c.execute("select * from installments where id=?", (inst_id,)).fetchone()
        if not inst: return False, "installment not found"
        if inst["status"] == "paid": return False, "already paid"
        o = c.execute("select * from orders where id=?", (inst["order_id"],)).fetchone()
        if not o or o["status"] != "paid": return False, "deposit not paid"
        ref = session or (("demo_inst_" + uuid.uuid4().hex[:8]) if demo or DEMO else None)
        if not ref and not DEMO: return False, "stripe ref required in live mode"
        now = datetime.datetime.now().isoformat(timespec="seconds")
        c.execute("update installments set status='paid', charged_at=?, stripe_ref=? where id=?", (now, ref, inst_id))
        new_bal = max(0, (o["balance"] or 0) - inst["amount"])
        c.execute("update orders set balance=? where id=?", (new_bal, o["id"]))
        if new_bal == 0:
            c.execute("update delivery_lines set status='charged', charged_at=coalesce(charged_at,?), stripe_ref=coalesce(stripe_ref,?) where order_id=? and status='scheduled'",
                      (now, ref, o["id"]))
        c.commit(); return True, "charged"
    except Exception:
        c.rollback(); raise
    finally:
        c.close()

# ---------------- Stripe (REST via urllib; only used if STRIPE_SECRET_KEY set) ----------------
def amount_due_now(o):
    """Cents-facing dollar amount charged at checkout: deposit for buy, else full one_time."""
    if o["product"] == "buy":
        dep = o["deposit"] if o["deposit"] is not None else deposit_amount(o["one_time"], "buy")
        return int(dep or 0)
    return int(o["one_time"] or 0)

def stripe_checkout(o):
    n_lines = 0
    try:
        c = db(); n_lines = c.execute("select count(*) from delivery_lines where order_id=?", (o["id"],)).fetchone()[0]; c.close()
    except Exception: pass
    name = f"{LABEL[o['product']]} – {size_label(o['size'])} container" + (f" (×{n_lines})" if n_lines > 1 else "")
    due = amount_due_now(o)
    form = [("mode", "subscription" if o["monthly"] else "payment"),
            ("success_url", f"{BASE_URL}/success/{o['id']}"), ("cancel_url", f"{BASE_URL}/pay/{o['id']}"),
            ("client_reference_id", o["id"]), ("metadata[order_id]", o["id"]), ("metadata[charge_type]", "deposit" if o["product"] == "buy" else "full")]
    if "@" in (o["email"] or ""): form.append(("customer_email", o["email"]))
    if not o["monthly"]:
        form += [("payment_intent_data[metadata][order_id]", o["id"]), ("payment_intent_data[description]", f"The Yard Containers order {o['id']} deposit" if o["product"]=="buy" else f"The Yard Containers order {o['id']}")]
    i = 0
    if o["monthly"]:
        form += [(f"line_items[{i}][price_data][currency]", "usd"), (f"line_items[{i}][price_data][product_data][name]", name + " (monthly)"),
                 (f"line_items[{i}][price_data][unit_amount]", str(o["monthly"]*100)), (f"line_items[{i}][price_data][recurring][interval]", "month"),
                 (f"line_items[{i}][quantity]", "1"), ("subscription_data[metadata][order_id]", o["id"])]
        i += 1
    if due:
        label = (f"Deposit ({DEPOSIT_PERCENT}%, min ${DEPOSIT_MIN_PER_CONTAINER}/container) — {name}" if o["product"] == "buy" else (name if not o["monthly"] else "Delivery fee"))
        form += [(f"line_items[{i}][price_data][currency]", "usd"),
                 (f"line_items[{i}][price_data][product_data][name]", label),
                 (f"line_items[{i}][price_data][unit_amount]", str(due*100)), (f"line_items[{i}][quantity]", "1")]
    req = urllib.request.Request(STRIPE_API_BASE + "/v1/checkout/sessions", data=urllib.parse.urlencode(form).encode(),
        headers={"Authorization": "Bearer " + STRIPE_KEY})
    return json.load(urllib.request.urlopen(req, timeout=20))

def verify_stripe_sig(payload, header):
    if not STRIPE_WHSEC or not header: return False   # never accept unsigned events (anyone could mark orders paid)
    parts = dict(p.strip().split("=", 1) for p in header.split(",") if "=" in p)
    signed = f"{parts.get('t')}.".encode() + payload
    exp = hmac.new(STRIPE_WHSEC.encode(), signed, hashlib.sha256).hexdigest()
    sigs = [p.strip().split("=", 1)[1] for p in header.split(",") if p.strip().startswith("v1=")]
    try: ts_ok = abs(time.time() - int(parts.get("t", 0))) < 300
    except ValueError: return False
    return ts_ok and any(hmac.compare_digest(exp, s) for s in sigs)

# ---------------- Settings, drivers, notifications ----------------
def setting(c, k, default=""):
    r = c.execute("select v from settings where k=?", (k,)).fetchone(); return r["v"] if r else default
def driver_info(c, i):
    return {k: setting(c, f"driver{i}_{k}") for k in ("name", "phone", "email", "pin")}

VOICE_FIELDS = ("name", "phone", "email", "address", "zip", "size", "product", "mode", "date", "notes", "payment_plan")
def voice_order(d):
    """Validate a phone-assistant order. Returns (status, dict). Accepts legacy single-container or lines[]."""
    if not isinstance(d, dict): return 400, {"error": "JSON object expected"}
    opt = truthy(d.get("sms_opt_in"))
    plan = (d.get("payment_plan") or "per_delivery")
    lines_in = d.get("lines")
    base = {k: str(d.get(k) or "").strip() for k in VOICE_FIELDS if k != "payment_plan"}
    base["sms_opt_in"] = opt; base["payment_plan"] = str(plan).strip().lower() or "per_delivery"
    if isinstance(lines_in, list) and lines_in:
        base["lines"] = lines_in
        # Derive top-level size/product for validation echoes from first line
        first = lines_in[0] if isinstance(lines_in[0], dict) else {}
        base["size"] = str(first.get("size") or base.get("size") or "").strip()
        base["product"] = str(first.get("product") or base.get("product") or "buy").lower()
        base["mode"] = str(first.get("mode") or base.get("mode") or "delivered").lower()
        base["date"] = str(first.get("date") or first.get("delivery_date") or base.get("date") or "").strip()
    base["size"] = base["size"].rstrip("'").replace("ft", "").strip().lower()
    base["product"] = (base["product"] or "buy").lower(); base["mode"] = (base["mode"] or "delivered").lower()
    d = base
    if d["product"] in ("buy", "") and not catalog_item(d["size"]) and not d.get("lines"):
        return 400, {"error": "size must be 20 or 40" if not CATALOG_LIVE else "not orderable online - take details for a quote", "code": "call_for_quote" if CATALOG_LIVE else "bad_size"}
    if d.get("lines"):
        for ln in d["lines"]:
            if not isinstance(ln, dict): return 400, {"error": "each line must be an object"}
            sz = str(ln.get("size") or "").rstrip("'").replace("ft", "").strip().lower()
            prod = (ln.get("product") or d["product"] or "buy").lower()
            if prod == "buy" and not catalog_item(sz):
                return 400, {"error": "size must be 20 or 40" if not CATALOG_LIVE else "not orderable online - take details for a quote", "code": "call_for_quote" if CATALOG_LIVE else "bad_size"}
            if prod not in ("buy", "") and sz not in ("20", "40"): return 400, {"error": "size must be 20 or 40"}
            ln["size"] = sz; ln["product"] = prod
    elif d["product"] not in ("buy", "") and d["size"] not in ("20", "40"):
        return 400, {"error": "size must be 20 or 40"}
    if d["product"] not in LABEL: return 400, {"error": "product must be one of: " + ", ".join(ENABLED)}
    if product_error(d["product"]): return 400, {"error": "product_not_offered", "message": NOT_OFFERED, "enabled_products": ENABLED}
    if d["mode"] not in ("delivered", "pickup"): return 400, {"error": "mode must be delivered or pickup"}
    if d["product"] != "buy": d["mode"] = "delivered"
    if not d["name"] or not d["phone"]: return 400, {"error": "name and phone are required"}
    if d["mode"] == "delivered" and not d["zip"]: return 400, {"error": "zip is required for delivery"}
    if d["date"]:
        try: datetime.date.fromisoformat(d["date"])
        except ValueError: return 400, {"error": "date must be YYYY-MM-DD"}
    d["notes"] = ("[phone order] " + d["notes"]).strip()
    try: oid = create_order(d)
    except ValueError as e:
        q = quote_delivery(d["zip"]); code = "unknown_zip" if q.get("error") else "call_for_quote"
        return 422, {"error": str(e), "code": code, "miles": q.get("miles")}
    c = db(); o = c.execute("select * from orders where id=?", (oid,)).fetchone()
    dlines = c.execute("select line_no,size,delivery_date,transport_fee,fuel_fee,weather_fee,container_price,line_total,status from delivery_lines where order_id=? order by line_no", (oid,)).fetchall()
    c.close()
    totals = {"one_time": o["one_time"], "monthly": o["monthly"], "delivery_fee": o["delivery_fee"], "miles": o["miles"],
              "deposit": o["deposit"], "balance": o["balance"], "payment_plan": o["payment_plan"]}
    pay_url = f"{BASE_URL}/pay/{oid}"
    alert = (f"NEW PHONE ORDER {oid} (unpaid): {LABEL[o['product']]} {size_label(o['size'])} container, {o['mode']}, {o['date']} -> {o['address'] or '-'} "
             f"(ZIP {o['zip'] or '-'}). Customer {o['name']} {o['phone']} {o['email'] or '-'}. Due now ${amount_due_now(o)}"
             + (f", then ${o['monthly']}/mo" if o["monthly"] else "") + f". Text updates: {'YES (opted in)' if o['sms_opt_in'] else 'no'}. Notes: {o['notes']}. Pay link: {pay_url}  Admin: {BASE_URL}/admin")
    def _alert():
        c2 = db()
        try: notify.send(c2, "email", notify.ALERT_EMAIL, f"New phone order {oid} — {o['name']}", alert, "alert_voice", oid); c2.commit()
        except Exception as e: logging.warning("voice alert failed: %s", e)
        finally: c2.close()
    threading.Thread(target=_alert, daemon=True).start()
    return 200, {"order_id": oid, "totals": totals, "pay_url": pay_url, "lines": [dict(x) for x in dlines]}


def notify_paid(c, o):
    d = driver_info(c, o["driver"]); when = o["date"]
    what = f"{LABEL[o['product']]} {size_label(o['size'])} container"
    cust = (f"The Yard Containers: order {o['id']} is paid. Your {what} is scheduled for {when}"
            + (f" to {o['address']}." if o["mode"] == "delivered" else " for pickup at our yard (5672 E Michigan Ave, Comstock).")
            + " Questions? Reply or call (855) 768-YARD.")
    notify.send(c, "email", o["email"], f"Order {o['id']} confirmed — {when}", cust, "confirm_customer", o["id"])
    notify.send(c, "sms", o["phone"], "", cust + " Reply STOP to opt out.", "confirm_customer", o["id"], sms_ok=bool(o["sms_opt_in"]))
    link = f"{BASE_URL}/driver/po/{o['id']}"
    job = f"New job {o['id']} on {when}: {what} -> {o['address']} (ZIP {o['zip'] or '-'}). Customer {o['name']} {o['phone']}. Work order: {link}"
    notify.send(c, "email", d["email"], f"New job {o['id']} — {when}", job, "job_driver", o["id"], notify.DISPATCH_FROM, notify.DISPATCH_REPLY_TO)
    notify.send(c, "sms", d["phone"], "", job, "job_driver", o["id"])
    alert = f"PAID order {o['id']}: {what}, {o['mode'] or '-'}, {when} -> {o['address']} (ZIP {o['zip'] or '-'}). Customer {o['name']} {o['phone']} {o['email']}. Text updates: {'YES (opted in)' if o['sms_opt_in'] else 'no'}. Driver {d['name'] or o['driver']}. Admin: {BASE_URL}/admin"
    notify.send(c, "email", notify.ALERT_EMAIL, f"New paid order {o['id']} — {when}", alert, "alert_admin", o["id"])

def send_reminders(today=None, force=False):
    """Day-before reminders for paid orders dated tomorrow. Idempotent (one per order). Returns count."""
    today = today or datetime.date.today()
    if not force and datetime.datetime.now().hour < REMINDER_HOUR and today == datetime.date.today(): return 0
    tomorrow = (today + datetime.timedelta(days=1)).isoformat(); n = 0
    c = db()
    for o in c.execute("select * from orders where status='paid' and date=?", (tomorrow,)).fetchall():
        if c.execute("select 1 from outbox where kind like 'reminder%' and order_id=?", (o["id"],)).fetchone(): continue
        d = driver_info(c, o["driver"])
        msg = f"Reminder from The Yard Containers: your {LABEL[o['product']]} {size_label(o['size'])} container ({o['id']}) is scheduled for tomorrow, {o['date']}. Please make sure the site is clear and accessible."
        notify.send(c, "email", o["email"], f"Tomorrow: order {o['id']}", msg, "reminder_customer", o["id"])
        notify.send(c, "sms", o["phone"], "", msg + " Reply STOP to opt out.", "reminder_customer", o["id"], sms_ok=bool(o["sms_opt_in"]))
        jm = f"Reminder: job {o['id']} tomorrow {o['date']} -> {o['address']}. Work order: {BASE_URL}/driver/po/{o['id']}"
        notify.send(c, "email", d["email"], f"Tomorrow: job {o['id']}", jm, "reminder_driver", o["id"], notify.DISPATCH_FROM, notify.DISPATCH_REPLY_TO)
        notify.send(c, "sms", d["phone"], "", jm, "reminder_driver", o["id"]); n += 1
    c.commit(); c.close(); return n

def reminder_loop():
    while True:
        try: send_reminders()
        except Exception as e: logging.exception("reminder loop: %s", e)
        time.sleep(900)

def driver_cookie(i):
    exp = int(time.time()) + 14 * 86400; v = f"{i}.{exp}"
    return v + "." + hmac.new(SECRET_KEY.encode(), v.encode(), hashlib.sha256).hexdigest()[:32]
def check_driver_cookie(v):
    try:
        i, exp, sig = v.split(".")
        good = hmac.new(SECRET_KEY.encode(), f"{i}.{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        return int(i) if hmac.compare_digest(good, sig) and int(exp) > time.time() else None
    except Exception: return None

def outbox_page():
    c = db(); rows = c.execute("select * from outbox order by id desc limit 300").fetchall(); c.close()
    mode = f"SMS: {'Twilio' if notify.sms_enabled() else 'log only'} · Email: {'SendGrid' if notify.SENDGRID_KEY else 'SMTP' if notify.SMTP_HOST else 'log only'}"
    t = "<table class=t><tr><th>#</th><th>When</th><th>Kind</th><th>Ch</th><th>To</th><th>Status</th><th>Message</th></tr>" + "".join(
        f"<tr><td>{r['id']}</td><td>{esc(r['created'])}</td><td>{esc(r['kind'])}<br>{esc(r['order_id'])}</td><td>{r['channel']}</td><td>{esc(r['to_addr'])}</td><td>{r['status']}{'<br><small>'+esc(r['error'])+'</small>' if r['error'] else ''}</td><td>{('<b>'+esc(r['subject'])+'</b><br>') if r['subject'] else ''}{esc(r['body'])}</td></tr>" for r in rows) + "</table>"
    return page("Outbox", f"<div class=eyebrow>Notifications</div><h2>Outbox</h2><p class=sub>{mode}</p><form method=post action=/admin/run-reminders><button class=btn>Run day-before reminders now</button></form><br>{t}", "<a href='/admin'>Admin</a>")

def settings_page(msg=""):
    c = db(); ds = {i: driver_info(c, i) for i in DRIVERS}; c.close()
    rows = "".join(f"<tr><td>{i}</td>" + "".join(f"<td><input name=driver{i}_{k} value='{esc(ds[i][k])}'></td>" for k in ("name","phone","email","pin")) + "</tr>" for i in DRIVERS)
    return page("Settings", f"""<div class=eyebrow>Settings</div><h2>Drivers</h2>{'<p><b>'+esc(msg)+'</b></p>' if msg else ''}
<form method=post action=/admin/settings><table class=t><tr><th>#</th><th>Name</th><th>Phone (E.164, e.g. +12695551234)</th><th>Email</th><th>PIN (4–8 digits)</th></tr>{rows}</table>
<p><button class='btn p'>Save</button></p></form><p class=sub>Drivers sign in at <a href=/driver>/driver</a> with their PIN and see only their own jobs.</p>""", "<a href='/admin'>Admin</a>")

def driver_login_page(err=""):
    return page("Driver sign-in", f"""<div class=eyebrow>Drivers</div><h2>Sign in</h2>{'<p><b>'+esc(err)+'</b></p>' if err else ''}
<form method=post action=/driver/login class=card style='max-width:360px'><label>PIN<br><input name=pin type=password inputmode=numeric autocomplete=off required></label><p><button class='btn p'>Sign in</button></p></form>""")

# ---------------- Chat secretary ----------------
STEPS = ["product", "size", "mode", "zip", "name", "phone", "email", "address", "date", "notes", "confirm"]
ASK = {
 "product": "Are you looking to buy, rent for storage, lease for a job site, or rent-to-own?",
 "size": "20' or 40'?", "mode": "Delivered (priced by ZIP) or pickup at our yard?",
 "zip": "What ZIP code is it going to? I'll quote delivery.", "name": "What's your name?", "phone": "Best phone number?", "email": "And your email?",
 "address": "Street address for delivery?", "date": "Preferred delivery date (YYYY-MM-DD)?",
 "notes": "Any site conditions? (ground surface, access width, overhead wires, gate) — or say 'none'.",
}
def bands_text():
    out = []; lo = 0
    for mx, base, per, over in DELIVERY_BANDS:
        out.append(f"{lo}-{mx} mi ${base}" + (f" + ${per:.2f}/mi over {over}" if per else "")); lo = mx
    return "; ".join(out) + f"; over {lo} mi call for quote"

def price_sheet():
    b = PRICES["buy"]
    if not RENTALS_ON:
        return (f"Buy: 20' ${b['20']['pickup']:,}, 40' ${b['40']['pickup']:,} at our yard, plus delivery by ZIP. "
                f"Delivery by road miles from Comstock: {bands_text()}.")
    b, r, l, t = PRICES["buy"], PRICES["rent"], PRICES["lease"], PRICES["rto"]
    return (f"Buy: 20' ${b['20']['pickup']:,}, 40' ${b['40']['pickup']:,} at our yard, plus delivery by ZIP. "
            f"Storage rental: 20' ${r['20']['monthly']}/mo, 40' ${r['40']['monthly']}/mo. "
            f"Job-site lease: 20' ${l['20']['monthly']}/mo, 40' ${l['40']['monthly']}/mo. "
            f"Rent-to-own: 20' ${t['20']['monthly']}/mo, 40' ${t['40']['monthly']}/mo for {t['20']['months']} months. "
            f"Delivery (also rental pickup/swap) by road miles from Comstock: {bands_text()}.")

def faq_answer(m):
    m = m.lower(); out = []
    if re.search(r"price|cost|how much|\$|rate", m): out.append(price_sheet())
    if "watertight" in m or "condition" in m: out.append(FAQ["wind"])
    if re.search(r"access|room|space|clearance", m): out.append(FAQ["access"])
    if "permit" in m or "zoning" in m: out.append(FAQ["permit"])
    if re.search(r"area|far|miles|deliver to", m): out.append(FAQ["area"])
    if re.search(r"surface|ground|level", m): out.append(FAQ["surface"])
    return " ".join(out)

def llm_rephrase(text, user_msg):
    """Optional: polish replies with an LLM. Prices are injected verbatim; model told never to add prices."""
    if not LLM_KEY: return text
    try:
        body = {"model": LLM_MODEL, "temperature": 0.2, "messages": [
            {"role": "system", "content": "You are the friendly secretary for The Yard Containers Rewrite the DRAFT reply naturally in 1-3 sentences. "
             "Never add, change or estimate any price, fee or term; only use numbers appearing in the DRAFT. Keep the final question. Price list: " + price_sheet()},
            {"role": "user", "content": f"Customer said: {user_msg}\nDRAFT: {text}"}]}
        req = urllib.request.Request(LLM_BASE.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
              headers={"Authorization": "Bearer " + LLM_KEY, "Content-Type": "application/json"})
        out = json.load(urllib.request.urlopen(req, timeout=20))["choices"][0]["message"]["content"]
        nums = set(re.findall(r"\$[\d,]+", out)); allowed = set(re.findall(r"\$[\d,]+", text + price_sheet()))
        return out if nums <= allowed else text  # guardrail: reject any invented $ figure
    except Exception:
        return text

def chat(sid, msg):
    if not RENTALS_ON and ASK["product"].startswith("Are you looking to buy, rent"):
        ASK["product"] = "Are you looking to buy a container? (Say 'buy' — storage rentals are coming soon.)"
    c = db(); row = c.execute("select state from chats where sid=?", (sid,)).fetchone()
    st = json.loads(row["state"]) if row else {"step": "product", "d": {}}
    d, m, low = st["d"], msg.strip(), msg.strip().lower()
    pre = faq_answer(m) if st["step"] not in ("name", "phone", "email", "address", "notes", "zip") else ""
    reply = ""
    s = st["step"]
    if s == "product":
        for k, pat in [("rto", r"rent.?to.?own|rto"), ("lease", r"lease|job.?site"), ("rent", r"rent|storage"), ("buy", r"buy|purchase")]:
            if re.search(pat, low): d["product"] = k; break
        if d.get("product") and product_error(d["product"]):
            d.pop("product"); reply = NOT_OFFERED + " " + ASK["product"]
    elif s == "size":
        mm = re.search(r"\b(20|40)\b", low)
        if mm: d["size"] = mm.group(1)
    elif s == "mode":
        if "pick" in low: d["mode"] = "pickup"
        elif "deliver" in low: d["mode"] = "delivered"
    elif s == "zip" and re.search(r"\b\d{5}\b", m):
        q = quote_delivery(re.search(r"\b\d{5}\b", m).group(0))
        if q.get("error"): reply = "I couldn't find that ZIP. " + ASK["zip"]
        elif q["fee"] is None:
            reply = f"ZIP {q['zip']} is about {q['miles']:.0f} road miles from Comstock — beyond our 100-mile delivery area, so our team will need to quote it. Please call (855) 768-YARD."
            st["step"] = "quote"
        else:
            d["zip"] = q["zip"]; pre = f"Delivery to {q['zip']} (about {q['miles']:.0f} road mi): ${q['fee']}."
    elif s == "name" and len(m) > 1: d["name"] = m
    elif s == "phone" and len(re.sub(r"\D", "", m)) >= 10: d["phone"] = m
    elif s == "email" and re.match(r"[^@\s]+@[^@\s]+\.[^@\s]+$", m): d["email"] = m
    elif s == "address" and len(m) > 3: d["address"] = m
    elif s == "date" and re.match(r"\d{4}-\d{2}-\d{2}$", m): d["date"] = m
    elif s == "notes": d["notes"] = "" if low in ("none", "no") else m
    elif s == "confirm":
        if low.startswith("y"):
            oid = create_order(d); st = {"step": "done", "d": d, "order": oid}
            reply = f"Order {oid} created. Pay securely here: {BASE_URL}/pay/{oid} — once paid we'll schedule your driver and send a work order."
        elif low.startswith("n"):
            st = {"step": "product", "d": {}}; reply = "No problem — let's start over. " + ASK["product"]
    elif s == "quote":
        reply = "Our team will quote that delivery by phone at (855) 768-YARD (855-768-9273). Anything else I can help with?"
    elif s == "done":
        reply = f"Your order is {st.get('order')}. Payment link: {BASE_URL}/pay/{st.get('order')}"
    if not reply:
        # advance to next missing step
        for step in STEPS:
            if step == "mode" and d.get("product") != "buy": continue
            if step == "zip" and d.get("mode") == "pickup": continue
            if step == "notes" and "notes" in d: continue
            if step == "confirm":
                fee = 0 if d.get("mode") == "pickup" else quote_delivery(d["zip"])["fee"]
                one, mon = price_order(d["product"], d["size"], d.get("mode", "delivered"), fee)
                money = (f"${one:,} total" + (f" (box ${one-fee:,} + delivery ${fee})" if fee else "") if not mon
                         else f"${mon}/mo + ${one} delivery" + (f" (pickup/swap ${one} each)" if d['product'] in ('rent','lease') else ""))
                reply = (f"Summary: {LABEL[d['product']]}, {d['size']}'{', '+d['mode'] if d.get('mode') else ''} — {money}. "
                         f"{d['name']}, {d['phone']}, {d['email']}, {d['address']} on {d['date']}. Notes: {d.get('notes') or 'none'}. Create the order? (yes/no)")
                st["step"] = "confirm"; break
            if step not in d:
                reply = ("Sorry, I didn't catch that. " if (s == step and not pre) else "") + ASK[step]; st["step"] = step; break
    reply = (pre + " " + reply).strip() if pre else reply
    c.execute("insert or replace into chats values(?,?)", (sid, json.dumps(st))); c.commit(); c.close()
    return llm_rephrase(reply, m)

# ---------------- Inbound SMS relay (AI replies + owner live takeover) ----------------
TWILIO_SMS_URL = os.environ.get("TWILIO_SMS_URL") or (
    TWILIO_VOICE_URL[:-len("/twilio/voice")] + "/twilio/sms" if TWILIO_VOICE_URL.endswith("/twilio/voice")
    else "https://theyardcontainers.onrender.com/twilio/sms")
XML_DECL = '<?xml version="1.0" encoding="UTF-8"?>'

SMS_WELCOME = ("Hi! Thanks for texting The Yard Containers in Comstock, MI. We sell 20' and 40' shipping containers "
               "with delivery within 100 miles of Comstock (storage rentals coming soon). Ask us about pricing, delivery, or availability — "
               "or let us know what size and ZIP code you need!")
SMS_GREETING_RE = re.compile(
    r"^[\W_]*(?:hi|hello|hey|hey\s+there|hi\s+there|hello\s+there|good\s+morning|good\s+afternoon|good\s+evening|yo|hola)"
    r"(?:\s+(?:there|everyone|all|team|folks))?[\W_]*$", re.I)

def is_sms_greeting(body):
    """True only for a pure greeting (no question or request attached)."""
    return bool(body) and bool(SMS_GREETING_RE.match(body))

def e164(p):
    """Normalize a phone number to E.164 (+1XXXXXXXXXX for US/Canada)."""
    d = re.sub(r"\D", "", p or "")
    if len(d) == 10: return "+1" + d
    if len(d) == 11 and d.startswith("1"): return "+" + d
    return ("+" + d) if d else ""

def owner_sms_phone(): return e164(os.environ.get("ALERT_PHONE", "").strip() or "+19294200093")

def sms_plain(t):
    """Strip markdown that looks clunky in a text message."""
    t = t or ""
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1: \2", t)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = re.sub(r"(?<!\w)[*_](\S(?:.*?\S)?)[*_](?!\w)", r"\1", t)
    t = t.replace(chr(96), "")
    t = re.sub(r"^\s{0,3}#{1,6}\s+", "", t, flags=re.M)
    return t.strip()

def twiml(body=None, to=None):
    if body is None: return XML_DECL + "<Response/>"
    attr = f' to="{xml_escape(to)}"' if to else ""
    return XML_DECL + f"<Response><Message{attr}>{xml_escape(body)}</Message></Response>"

def sms_copy_owner(text):
    """Copy to the owner's cell via the existing Twilio helper. Never raises."""
    try:
        c = db()
        try: st = notify.send(c, "sms", owner_sms_phone(), "", text, "sms_relay_owner"); c.commit()
        finally: c.close()
        if st != "sent": logging.warning("SMS relay: owner copy not sent (%s)", st)
    except Exception as e:
        logging.warning("SMS relay: owner copy failed: %s", e)

def sms_email_owner(subject, text):
    """Email copy to ALERT_EMAIL via the existing email helper. Never raises."""
    try:
        c = db()
        try: st = notify.send(c, "email", notify.ALERT_EMAIL, subject, text, "alert_sms_relay"); c.commit()
        finally: c.close()
        if st != "sent": logging.warning("SMS relay: owner email not sent (%s)", st)
    except Exception as e:
        logging.warning("SMS relay: owner email failed: %s", e)

def sms_send_customer(to, text):
    """Send the owner's reply to the customer from 855-768-YARD. Returns outbox status; never raises."""
    try:
        c = db()
        try: st = notify.send(c, "sms", to, "", text, "sms_relay_human"); c.commit()
        finally: c.close()
        return st
    except Exception as e:
        logging.warning("SMS relay: send to customer failed: %s", e); return "failed"

def sms_media_note(f):
    try: n = int(f.get("NumMedia", "0") or 0)
    except ValueError: n = 0
    urls = [f.get(f"MediaUrl{i}", "") for i in range(n)]
    urls = [u for u in urls if u]
    return ("\nAttachments: " + " ".join(urls)) if urls else ""

def handle_inbound_sms(f):
    """Returns TwiML for an inbound text to 855-768-YARD."""
    frm = e164(f.get("From", "")); to = f.get("To", ""); body = (f.get("Body", "") or "").strip()
    media = sms_media_note(f)
    owner = owner_sms_phone(); now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    c = db()
    try:
        if frm and frm == owner:
            return owner_sms_command(c, body, now)
        if not frm: return twiml()
        c.execute("""insert into sms_threads(customer_phone, session_id, human_takeover, last_activity) values(?,?,0,?)
                     on conflict(customer_phone) do update set last_activity=excluded.last_activity""",
                  (frm, f"sms:{frm}", now))
        c.commit()
        row = c.execute("select session_id, human_takeover from sms_threads where customer_phone=?", (frm,)).fetchone()
    finally:
        c.close()
    last4 = frm[-4:]
    shown = body + media
    if row["human_takeover"]:
        note = f"[Yard SMS {last4} - LIVE] {frm}: {shown}"
        sms_copy_owner(note)
        sms_email_owner(f"Yard SMS {last4} - LIVE from {frm}", f"Customer: {frm}\nTo: {to}\nMessage: {shown}\n\nAI is paused for this customer. Reply from your cell to answer them.")
        return twiml()
    try:
        if is_sms_greeting(body) and not media:
            reply = SMS_WELCOME
        else:
            reply = sms_plain(chat(row["session_id"], body or ("(sent an attachment)" if media else "")))
    except Exception as e:
        logging.exception("SMS relay: chat failed: %s", e)
        reply = "Sorry, I couldn't process that. Please call (855) 768-YARD (855-768-9273) or email info@theyardcontainers.com."
    if not reply: reply = "Thanks for texting The Yard Containers. How can we help?"
    sms_copy_owner(f"[Yard SMS {last4}] {frm}: {shown}\n\nAI: {reply}\n(Reply to take over; start with {last4} if multiple)")
    sms_email_owner(f"Yard SMS {last4} from {frm}", f"Customer: {frm}\nTo: {to}\nMessage: {shown}\n\nAI reply: {reply}\n\nTo take over, reply to the text copy from your cell.")
    return twiml(reply)

def owner_sms_command(c, body, now):
    target = None; text = body
    m = re.match(r"^\s*(\+?1?[\s.\-]*\(?\d{3}\)?[\s.\-]*\d{3}[\s.\-]*\d{4})\s+(.*)$", body, re.S)
    if m:
        full = e164(m.group(1)); text = m.group(2).strip()
        r = c.execute("select customer_phone from sms_threads where customer_phone=?", (full,)).fetchone()
        if not r: return twiml(f"No Yard Containers SMS thread for {full}.")
        target = r["customer_phone"]
    else:
        m = re.match(r"^\s*(\d{4})\s+(.*)$", body, re.S)
        if m:
            text = m.group(2).strip()
            r = c.execute("select customer_phone from sms_threads where customer_phone like ? order by last_activity desc limit 1",
                          ("%" + m.group(1),)).fetchone()
            if not r: return twiml(f"No Yard Containers SMS thread ending in {m.group(1)}.")
            target = r["customer_phone"]
    if not target:
        r = c.execute("select customer_phone from sms_threads order by last_activity desc limit 1").fetchone()
        if not r: return twiml("No active Yard Containers SMS thread yet.")
        target = r["customer_phone"]
    prev = c.execute("select human_takeover from sms_threads where customer_phone=?", (target,)).fetchone()["human_takeover"]
    cmd = re.sub(r"\s+", " ", text).strip().upper().rstrip(".!")
    if cmd in ("AI ON", "RESUME"):
        c.execute("update sms_threads set human_takeover=0, last_activity=? where customer_phone=?", (now, target)); c.commit()
        return twiml(f"AI resumed for {target}.")
    if cmd in ("AI OFF", "PAUSE"):
        c.execute("update sms_threads set human_takeover=1, last_activity=? where customer_phone=?", (now, target)); c.commit()
        return twiml(f"AI paused for {target}. Reply here to text them directly.")
    if not text: return twiml()
    c.execute("update sms_threads set human_takeover=1, last_activity=? where customer_phone=?", (now, target)); c.commit()
    st = sms_send_customer(target, text)
    if st != "sent":
        return twiml(f"NOT sent to {target} ({st}). AI is paused for them; try again or call them.")
    if not prev:
        return twiml(f'Sent to {target} (AI paused — text "AI ON" to resume).')
    return twiml()

# ---------------- HTML ----------------
CSS = open(os.path.join(ROOT, "static", "style.css")).read()
RENT_NAV = '<a href="/#rent">Rent</a><a href="/#jobsite">Job-site</a>'
def page(title, body, sub=""):
    return f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>{title}</title><style>{CSS}</style></head>
<body><div class="phone-bar">Call or text <a href="tel:+18557689273" aria-label="Call or text 855-768-YARD (855-768-9273)">855-768-YARD</a></div><header><div class="wrap nav"><a href="/" class="logo">THE YARD <span>CONTAINERS</span></a><nav><a href="/#buy">Buy</a>{RENT_NAV if RENTALS_ON else ''}{sub}</nav></div></header>
{('<div class="demo-bar">DEMO PAYMENT MODE — no Stripe key set; payments are simulated, nothing is charged.</div>' if DEMO else '')}
<main class="wrap" style="padding:48px 24px">{body}</main><footer><div class="wrap">© 2026 The Yard Containers, a sole proprietorship of Santiago Moncada · Comstock Township, MI · <a href="tel:+18557689273">(855) 768-YARD (855-768-9273)</a> · <a href="/privacy">Privacy Policy</a> · <a href="/terms">Terms &amp; Conditions</a></div></footer></body></html>"""

def esc(x): return html.escape(str(x if x is not None else ""))

def size_options(sel):
    if not CATALOG_LIVE:
        return "".join(f"<option value={z} {'selected' if z==sel else ''}>{z}' standard</option>" for z in ("20", "40"))
    sel = LEGACY.get(sel, sel)
    return "".join(f"<option value={i['sku']} {'selected' if i['sku']==sel else ''}>{esc(i['name'])} – {esc(i['condition'])} · ${i['pickup']:,}</option>"
                   for i in CATALOG["items"] if i["orderable"] and i["pickup"])

def catalog_page():
    f = lambda v: f"${v:,}" if v else "Call"
    near = DELIVERY_BANDS[0][1]
    rows = "".join(f"<tr><td>{esc(i['name'])}</td><td>{esc(i['condition'])}</td><td>{f(i['pickup'])}</td><td>{f(i['pickup'] and i['pickup']+near+i['delivery_surcharge'])}</td>"
                   f"<td>{'Order online' if i['orderable'] else 'Call for quote'}</td><td class=sub>{esc(i['availability'])}</td>"
                   f"<td class=sub>{f(i['comp_low'])} / {f(i['comp_median'])}</td><td>{esc(i['confidence'])}</td>"
                   f"<td>{'<a href=/checkout?product=buy&size='+i['sku']+'>checkout</a>' if i['orderable'] and i['pickup'] else ''}</td></tr>" for i in CATALOG["items"])
    adds = "".join(f"<tr><td>{esc(a['name'])}</td><td>{f(a['price'])}</td></tr>" for a in CATALOG["addons"])
    state = "LIVE" if CATALOG_LIVE else "PREVIEW ONLY — not live (CATALOG_LIVE=0)"
    return page("Catalog preview", f"""<div class=eyebrow>{state} · {esc(CATALOG['version'])}</div><h2>Full container catalog</h2>
<p class=sub>Delivered-from = pickup + ${near} nearest delivery band + length surcharge (45' +${CATALOG['length_surcharge']['45']}, 53' +${CATALOG['length_surcharge']['53']}). Competitor columns are internal (low / median).</p>
<table class=t><tr><th>Container</th><th>Condition</th><th>Pickup</th><th>Delivered from</th><th>Online</th><th>Availability</th><th>Comp low / median</th><th>Conf.</th><th></th></tr>{rows}</table>
<h3 style="margin-top:32px">Add-ons</h3><table class=t>{adds}</table>""")


def checkout_form(q):
    product = q.get("product", ["buy"])[0]; size = q.get("size", ["20"])[0]
    if product not in ENABLED: product = ENABLED[0]
    opts = "".join(f"<option value={k} {'selected' if k==product else ''}>{v}</option>" for k, v in LABEL.items() if k in ENABLED)
    sz_opts = size_options(size)
    return page("Checkout", f"""<div class=eyebrow>Checkout</div><h2>Order containers</h2><p class=sub>{esc(price_sheet())} Deposit due now: {DEPOSIT_PERCENT}% (minimum ${DEPOSIT_MIN_PER_CONTAINER} per container), non-refundable except if we cancel or can't deliver the unit you ordered. Fuel and weather default $0 until configured.</p>
<form method=post action="/order" class=form id=orderForm>
<div><label>Product</label><select name=product>{opts}</select></div>
<div><label>{'Buy only: delivery' if RENTALS_ON else 'Delivery or pickup'}</label><select name=mode id=modeSel><option value=delivered>Delivered (fee by ZIP)</option><option value=pickup>Yard pickup</option></select></div>
<div><label>Delivery ZIP</label><input name=zip id=zip maxlength=5 oninput="zq(this.value)"><div id=zres class=sub></div></div>
<div class=full><label>Containers &amp; delivery dates</label>
<div id=lines></div>
<button type=button class=btn onclick="addLine()" style="margin-top:8px">+ Add another container</button>
</div>
<input type=hidden name=size id=legacySize value="{esc(size)}">
<input type=hidden name=date id=legacyDate>
<div class=full><label>Balance after deposit</label>
<label style="font-weight:normal;margin-right:16px"><input type=radio name=payment_plan value=per_delivery checked style="width:auto"> Charge per delivery before dispatch</label>
<label style="font-weight:normal"><input type=radio name=payment_plan value=installments style="width:auto"> Pay balance in {INSTALLMENT_COUNT} installments</label>
</div>
<div><label>Name</label><input name=name required></div><div><label>Phone</label><input name=phone required></div>
<div><label>Email</label><input name=email type=email required></div><div><label>Delivery address</label><input name=address required></div>
<div class=full><label>Site conditions / notes</label><textarea name=notes rows=3></textarea></div>
<div class=full id=totals></div>
<div class=full><label style="display:flex;gap:8px;align-items:flex-start;font-weight:normal"><input type=checkbox name=sms_opt_in value=1 style="width:auto;margin-top:4px"> <span>Text me updates about my order<br><span class=sub style="font-size:.85em">By checking this box, you agree to receive order-related text messages from The Yard Containers at the phone number above. Message and data rates may apply. Msg frequency varies. Reply STOP to opt out, HELP for help. Consent not required to purchase. See our <a href=/terms target=_blank>Terms</a> and <a href=/privacy target=_blank>Privacy Policy</a>.</span></span></label></div>
<div class=full><button class="btn p">Continue to payment</button></div></form>
<script>
const SZ=`{sz_opts}`;
let lineN=0; const DEP={DEPOSIT_PERCENT}; const DEPMIN={DEPOSIT_MIN_PER_CONTAINER};
function lineDep(total){{ total=Math.max(0, Math.round(Number(total)||0)); if(!total) return 0; return Math.min(total, Math.max(Math.round(total*DEP/100), DEPMIN)); }}
function addLine(sz, dt){{
  const i=lineN++;
  const row=document.createElement('div'); row.className='card'; row.style.margin='8px 0'; row.dataset.i=i;
  row.innerHTML=`<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:end">
    <div><label>Container</label><select name=size_${{i}}>${{SZ}}</select></div>
    <div><label>Delivery date</label><input name=date_${{i}} type=date required></div>
    <button type=button class=btn onclick="this.closest('.card').remove();syncLegacy();est()">Remove</button></div>`;
  if(sz){{ const s=row.querySelector('select'); if([...s.options].some(o=>o.value===sz)) s.value=sz; }}
  if(dt) row.querySelector('input[type=date]').value=dt;
  lines.appendChild(row); syncLegacy(); est();
}}
function syncLegacy(){{
  const first=lines.querySelector('[name^=size_]'); const fd=lines.querySelector('[name^=date_]');
  legacySize.value=first?first.value:'{esc(size)}'; legacyDate.value=fd?fd.value:'';
}}
async function zq(v){{if(v.length<5){{zres.textContent='';est();return}}const r=await (await fetch('/api/delivery?zip='+v)).json();
zres.textContent=r.error?r.error:(r.fee==null?`${{r.miles}} road mi — over 100 mi: call for a quote at (855) 768-YARD (855-768-9273). Online payment not available.`:`${{r.miles}} road mi · delivery $${{r.fee}}`);
const b=document.querySelector('form.form button.p');const m=document.querySelector('[name=mode]');const block=r.fee==null&&!(m&&m.value=='pickup');b.disabled=!!block;b.textContent=block?'Call for quote — (855) 768-YARD':'Continue to payment'; window._fee=r.fee;est()}}
function est(){{
  const fee=(modeSel.value==='pickup')?0:(window._fee||0);
  const sels=[...lines.querySelectorAll('[name^=size_]')];
  const n=sels.length||1;
  let orderDep=0, orderTot=0;
  sels.forEach(s=>{{
    const m=(s.options[s.selectedIndex]?.text||'').match(/[$]([0-9,]+)/);
    const box=m?parseInt(m[1].replace(/,/g,''),10):2000;
    const lt=box+(modeSel.value==='pickup'?0:(fee||0));
    orderTot+=lt; orderDep+=lineDep(lt);
  }});
  totals.innerHTML=`<p class=sub>Estimated ${{n}} container(s) · ~$${{orderTot.toLocaleString()}} total · deposit due now ~$${{orderDep.toLocaleString()}} (${{DEP}}%, min $${{DEPMIN}}/container, non-refundable except if we cancel or can't deliver). Balance ~$${{(orderTot-orderDep).toLocaleString()}} by your selected plan. Server calculates the final amount on the next screen.</p>`;
  syncLegacy();
}}
modeSel.addEventListener('change',()=>zq(zip.value));
addLine('{esc(size)}','');
</script>""")

def pay_page(o):
    one, mon = o["one_time"], o["monthly"]
    dlines = order_lines(o["id"])
    dl = f"ZIP {o['zip']}, ~{o['miles']} road mi" if o['zip'] else "yard pickup"
    items = []
    for ln in dlines:
        items.append(f"<li>Line {ln['line_no']}: {LABEL.get(ln['product'], ln['product'])} {size_label(ln['size'])} on {esc(ln['delivery_date'])} — "
                     f"box ${ln['container_price']:,} · transport ${ln['transport_fee'] or 0} · fuel ${ln['fuel_fee'] or 0} · weather ${ln['weather_fee'] or 0} · <b>${ln['line_total']:,}</b></li>")
    if not items:
        items = [f"<li>{LABEL[o['product']]} {size_label(o['size'])} ({o['mode']}) — box ${one-(o['delivery_fee'] or 0):,}</li>",
                 f"<li>Delivery ({esc(dl)}) ${o['delivery_fee'] or 0}</li>"]
    dep = amount_due_now(o)
    bal = o["balance"] if o["balance"] is not None else max(0, one - dep)
    plan = o["payment_plan"] or "per_delivery"
    if mon:
        lines = f"<li>{LABEL[o['product']]} {size_label(o['size'])} — <b>${mon}/month</b> (subscription)</li><li>Delivery fee ({esc(dl)}) <b>${one}</b> (one-time)</li>"
        due_note = ""
    else:
        lines = "".join(items) + f"<li>Order total <b>${one:,}</b></li><li>Deposit due now ({DEPOSIT_PERCENT}%, min ${DEPOSIT_MIN_PER_CONTAINER}/container, non-refundable except if we cancel or can't deliver) <b>${dep:,}</b></li><li>Balance ${bal:,} via <b>{esc(plan)}</b></li>"
        due_note = ""
    btn_label_demo = "Simulate deposit payment (demo)" if not mon else "Simulate successful payment (demo)"
    btn_label_live = "Pay deposit with Stripe" if not mon else "Pay with Stripe"
    btn = (f"<form method=post action='/demo/pay/{o['id']}'><button class='btn p'>{btn_label_demo}</button></form>" if DEMO else
           f"<form method=post action='/stripe/session/{o['id']}'><button class='btn p'>{btn_label_live}</button></form>")
    return page("Pay", f"""<div class=eyebrow>Order {esc(o['id'])}</div><h2>Review &amp; pay</h2>
<div class=card><ul class=l>{lines}{due_note}</ul><p class=sub>{esc(o['name'])} · {esc(o['address'])}</p>
<p class=sub>Status: <b>{esc(o['status'])}</b></p>{btn if o['status']!='paid' else '<p>Deposit paid ✔ — <a href="/success/'+o['id']+'">view</a></p>'}</div>""")



def po_html(o):
    dlines = order_lines(o["id"])
    fees = ""
    for ln in dlines:
        fees += (f"<tr><td>Line {ln['line_no']} ({esc(ln['delivery_date'])})</td><td>{size_label(ln['size'])} · "
                 f"transport ${ln['transport_fee'] or 0} · fuel ${ln['fuel_fee'] or 0} · weather ${ln['weather_fee'] or 0} · "
                 f"box ${ln['container_price'] or 0} · total ${ln['line_total'] or 0} · {esc(ln['status'])} · box {esc(ln['container_id'] or '—')}</td></tr>")
    if not fees:
        fees = f"<tr><td>Delivery</td><td>ZIP {esc(o['zip'])} · ~{o['miles']} road mi (est., straight-line × {ROAD_FACTOR}) · fee ${o['delivery_fee']}</td></tr>" if o['zip'] else "<tr><td>Delivery</td><td>Yard pickup</td></tr>"
    if o["product"] in ("rent", "lease", "rto"): fees += f"<tr><td>Swap / pickup fee (as needed)</td><td>${o['delivery_fee']} each (same band)</td></tr>"
    return page(f"Work Order {o['id']}", f"""<div class=eyebrow>Work order / PO</div><h2>{esc(o['id'])}</h2>
<table class=t><tr><td>Created</td><td>{esc(o['created'])}</td></tr><tr><td>Customer</td><td>{esc(o['name'])} · {esc(o['phone'])} · {esc(o['email'])} · texts: {'opted in' if o['sms_opt_in'] else 'no'}</td></tr>
<tr><td>Service</td><td>{LABEL[o['product']]} — {size_label(o['size'])} ({esc(o['mode'])})</td></tr><tr><td>Container</td><td>{esc(o['container_id'])}</td></tr>
<tr><td>Deliver to</td><td>{esc(o['address'])}</td></tr><tr><td>Scheduled</td><td>{esc(o['date'])}</td></tr>
<tr><td>Assigned</td><td>Driver {o['driver']} · Truck {o['driver']}</td></tr><tr><td>Site notes</td><td>{esc(o['notes']) or '—'}</td></tr>
<tr><td>Charges</td><td>{'$%s one-time' % format(o['one_time'],',') if not o['monthly'] else '$%s/mo + $%s delivery' % (o['monthly'], o['one_time'])} · deposit ${o['deposit'] or 0} · balance ${o['balance'] or 0} · plan {esc(o['payment_plan'] or '')}</td></tr>{fees}
<tr><td>Payment</td><td>{esc(o['status'])}{' (DEMO — simulated)' if (o['stripe_session'] or '').startswith('demo') else ''}</td></tr></table>
<p class=sub style="margin-top:24px">Driver checklist: confirm access (20': ~70–80 ft, 40': ~120–130 ft straight), overhead clearance, level ground; photo container on drop; customer signature.</p>
<p class=sub>Signature: ______________________ Date: __________</p>""", "<a href='/admin'>Admin</a>")


def admin_page():
    c = db(); orders = c.execute("select * from orders order by date, driver").fetchall(); boxes = c.execute("select * from containers order by id").fetchall()
    lines = c.execute("select * from delivery_lines order by order_id, line_no").fetchall()
    insts = c.execute("select * from installments order by order_id, seq").fetchall(); c.close()
    by_order = {}
    for ln in lines: by_order.setdefault(ln["order_id"], []).append(ln)
    by_inst = {}
    for i in insts: by_inst.setdefault(i["order_id"], []).append(i)
    dates = sorted({ln["delivery_date"] for ln in lines if ln["delivery_date"]} | {o["date"] for o in orders if o["status"] == "paid" and o["date"]})
    board = "<table class=t><tr><th>Date</th>" + "".join(f"<th>Driver {i} / Truck {i}</th>" for i in (1,2,3)) + "</tr>"
    for dt in dates:
        cells = []
        for i in (1, 2, 3):
            bits = []
            for ln in lines:
                if ln["delivery_date"] == dt and ln["driver"] == i:
                    bits.append(f"<a href='/po/{ln['order_id']}'>{ln['order_id']}</a> L{ln['line_no']} {size_label(ln['size'])} · {esc(ln['status'])}")
            cells.append("<br>".join(bits))
        board += f"<tr><td>{dt}</td>" + "".join(f"<td>{c or ''}</td>" for c in cells) + "</tr>"
    board += "</table>"
    ol_rows = []
    for o in orders:
        dls = by_order.get(o["id"], [])
        line_html = "<br>".join(
            f"L{ln['line_no']} {size_label(ln['size'])} {esc(ln['delivery_date'])} "
            f"${ln['line_total']} [{esc(ln['status'])}] "
            + (f"<form style='display:inline' method=post action='/admin/charge-line/{ln['id']}'><button class=btn>Charge balance for this delivery</button></form> "
               if o['status']=='paid' and o['payment_plan']=='per_delivery' and ln['status']=='scheduled' else "")
            + (f"<form style='display:inline' method=post action='/admin/dispatch-line/{ln['id']}'><button class=btn>Dispatch</button></form>"
               if o['status']=='paid' and ln['status'] in ('charged','scheduled') else "")
            for ln in dls) or "—"
        inst_html = "<br>".join(
            f"#{i['seq']} ${i['amount']} due {esc(i['due_date'])} [{esc(i['status'])}] "
            + (f"<form style='display:inline' method=post action='/admin/charge-installment/{i['id']}'><button class=btn>Charge installment</button></form>"
               if o['status']=='paid' and i['status']!='paid' else "")
            for i in by_inst.get(o["id"], [])) or "—"
        ol_rows.append(
            f"<tr><td>{o['id']}<div class=sub>plan {esc(o['payment_plan'] or '')} · deposit ${o['deposit'] or 0} ({DEPOSIT_PERCENT}% min ${DEPOSIT_MIN_PER_CONTAINER}/unit) · bal ${o['balance'] or 0}</div></td>"
            f"<td>{esc(o['name'])}</td><td>{LABEL.get(o['product'], o['product'])} {size_label(o['size'])}</td>"
            f"<td>{o['status']}</td><td>{'✔ opted in' if o['sms_opt_in'] else '—'}</td>"
            f"<td>{esc(o['container_id'] or '')}</td><td>{o['driver'] or ''}</td>"
            f"<td>{'<a href=/po/'+o['id']+'>PO</a>' if o['status']=='paid' else '<a href=/pay/'+o['id']+'>pay link</a>'}</td></tr>"
            f"<tr><td colspan=8><div class=sub><b>Delivery lines</b><br>{line_html}<br><b>Installments</b><br>{inst_html}</div></td></tr>")
    ol = "<table class=t><tr><th>Order</th><th>Customer</th><th>Product</th><th>Status</th><th>Texts</th><th>Box</th><th>Driver</th><th>PO</th></tr>" + "".join(ol_rows) + "</table>"
    inv = "<table class=t><tr><th>ID</th><th>Size</th><th>Status</th><th>Order</th></tr>" + "".join(
        f"<tr><td>{b['id']}</td><td>{size_label(b['size'])}</td><td><span class='pill {b['status']}'>{b['status']}</span></td><td>{esc(b['order_id'] or '')}</td></tr>" for b in boxes) + "</table>"
    return page("Admin", f"""<div class=eyebrow>Back office</div><h2>Dispatch board</h2>{board}
<p class=sub><a href=/admin/outbox>Notification outbox</a> · <a href=/admin/settings>Driver settings &amp; PINs</a></p>
<p class=sub>Driver views (admin): <a href=/admin/driver/1>Driver 1</a> · <a href=/admin/driver/2>Driver 2</a> · <a href=/admin/driver/3>Driver 3</a></p>
<h2 style="margin-top:48px">Orders</h2>{ol}<h2 style="margin-top:48px">Container inventory</h2>{inv}""", "<a href='/admin'>Admin</a>")



def driver_page(n, po_prefix='/po/'):
    c = db(); name = setting(c, f'driver{n}_name', f'Driver {n}')
    jobs = c.execute("select * from delivery_lines where driver=? and status in ('scheduled','charged','dispatched') order by delivery_date", (n,)).fetchall()
    # Fallback to legacy order-level assignment when lines have no driver yet
    if not jobs:
        orders = c.execute("select * from orders where driver=? and status='paid' order by date", (n,)).fetchall()
        c.close()
        rows = "".join(f"<div class=card style='margin-bottom:16px'><div class=step>{o['date']}</div><h3>{LABEL[o['product']]} — {size_label(o['size'])} · {esc(o['container_id'])}</h3><p>{esc(o['address'])}</p><p class=sub>{esc(o['name'])} · {esc(o['phone'])} · Notes: {esc(o['notes']) or '—'}</p><a class=btn href='{po_prefix}{o['id']}'>Work order</a></div>" for o in orders) or "<p class=sub>No jobs assigned.</p>"
        return page(f"Driver {n}", f"<div class=eyebrow>{esc(name)} · Truck {n}</div><h2>My jobs</h2>{rows}", "<a href='/driver/logout'>Sign out</a>" if po_prefix != '/po/' else "<a href='/admin'>Admin</a>")
    # Enrich with order customer fields
    rows = []
    for ln in jobs:
        o = c.execute("select * from orders where id=?", (ln["order_id"],)).fetchone()
        rows.append(f"<div class=card style='margin-bottom:16px'><div class=step>{esc(ln['delivery_date'])} · line {ln['line_no']} · {esc(ln['status'])}</div>"
                    f"<h3>{LABEL.get(ln['product'],'') } — {size_label(ln['size'])} · {esc(ln['container_id'])}</h3>"
                    f"<p>{esc(o['address'] if o else '')}</p>"
                    f"<p class=sub>{esc(o['name'] if o else '')} · {esc(o['phone'] if o else '')} · Notes: {esc(o['notes'] if o else '') or '—'}</p>"
                    f"<a class=btn href='{po_prefix}{ln['order_id']}'>Work order</a></div>")
    c.close()
    return page(f"Driver {n}", f"<div class=eyebrow>{esc(name)} · Truck {n}</div><h2>My jobs</h2>{''.join(rows) or '<p class=sub>No jobs assigned.</p>'}",
                "<a href='/driver/logout'>Sign out</a>" if po_prefix != '/po/' else "<a href='/admin'>Admin</a>")


def legal_page(name):
    body = open(os.path.join(ROOT, "static", name + ".html")).read()
    return page("Privacy Policy — The Yard Containers" if name == "privacy" else "Terms & Conditions — The Yard Containers", body)

def home():
    body = open(os.path.join(ROOT, "static", "index.html")).read()
    keep, drop = ("rentals", "salesonly") if RENTALS_ON else ("salesonly", "rentals")
    body = re.sub(rf"<!--IF:{drop}-->.*?<!--/IF:{drop}-->", "", body, flags=re.S)
    body = body.replace(f"<!--IF:{keep}-->", "").replace(f"<!--/IF:{keep}-->", "")
    return body.replace("{{DEMO_BAR}}", '<div class="demo-bar">DEMO PAYMENT MODE — payments are simulated.</div>' if DEMO else "")

def twilio_sig_ok(url, params, sig):
    tok = os.environ.get("TWILIO_AUTH_TOKEN", "")
    if not tok: return True
    data = url + "".join(k + params[k] for k in sorted(params))
    exp = base64.b64encode(hmac.new(tok.encode(), data.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(exp, sig or "")

def retell_register_call(from_number, to_number, call_sid=""):
    body = {"agent_id": RETELL_AGENT_ID, "from_number": from_number, "to_number": to_number, "direction": "inbound"}
    if call_sid: body["metadata"] = {"twilio_call_sid": call_sid}
    req = urllib.request.Request(RETELL_API_BASE + "/v2/register-phone-call", data=json.dumps(body).encode(), method="POST",
          headers={"Authorization": "Bearer " + RETELL_API_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r: return json.loads(r.read())["call_id"]

TWIML_SORRY = ('<?xml version="1.0" encoding="UTF-8"?><Response><Say voice="alice">Sorry, The Yard Containers can\'t take your call right now. '
               'Please call back in a few minutes, or email info at the yard containers dot com.</Say></Response>')

class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    def redirect(self, url): self.send(303, "", headers={"Location": url})
    def authed(self):
        a = self.headers.get("Authorization", "")
        if a.startswith("Basic ") and base64.b64decode(a[6:]).decode().split(":", 1)[-1] == ADMIN_PW: return True
        self.send(401, "Auth required", headers={"WWW-Authenticate": 'Basic realm="admin"'}); return False
    def order(self, oid):
        c = db(); o = c.execute("select * from orders where id=?", (oid,)).fetchone(); c.close(); return o
    def driver_session(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "drv": return check_driver_cookie(v)
        return None
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); p = u.path; q = urllib.parse.parse_qs(u.query)
        if p == "/": return self.send(200, home())
        if p == "/checkout": return self.send(200, checkout_form(q))
        if p == "/privacy": return self.send(200, legal_page("privacy"))
        if p == "/terms": return self.send(200, legal_page("terms"))
        if p == "/preview/catalog":
            if not self.authed(): return
            return self.send(200, catalog_page(), headers={"X-Robots-Tag": "noindex"})
        if p == "/api/catalog": return self.send(200, json.dumps({"live": CATALOG_LIVE, "items": [i for i in CATALOG["items"]] if CATALOG_LIVE else []}), "application/json")
        if p.startswith("/pay/"):
            o = self.order(p[5:]); return self.send(200, pay_page(o)) if o else self.send(404, "not found")
        if p.startswith("/success/"):
            o = self.order(p[9:])
            if not o: return self.send(404, "not found")
            if o["status"] != "paid": return self.send(200, page("Thanks", f"<h2>Thank you!</h2><p>Order {esc(o['id'])}: we're confirming your payment now. This usually takes a few seconds; refresh this page, and you'll also get a confirmation email.</p>"))
            return self.send(200, page("Thanks", f"<h2>Thank you!</h2><p>Order {esc(o['id'])} is <b>{o['status']}</b>. Scheduled {o['date']} with Driver {o['driver'] or 'TBD'}.</p>"))
        if p == "/api/prices": return self.send(200, json.dumps({"prices": PRICES, "bands": DELIVERY_BANDS}), "application/json")
        if p == "/api/delivery":
            q2 = quote_delivery(q.get("zip", [""])[0]); size = q.get("size", [None])[0]
            if q2.get("miles") is not None: q2["call_for_quote"] = q2.get("fee") is None
            if q2.get("call_for_quote"): q2["message"] = "Over 100 road miles — call for a quote at (855) 768-YARD (855-768-9273). Online payment isn't available for this ZIP."
            if q2.get("fee") is not None:
                q2["buy_delivered"] = {sz: catalog_item(sz)["pickup"] + q2["fee"] for sz in ("20", "40")}
                if CATALOG_LIVE: q2["catalog_delivered"] = catalog_delivered(q2["fee"])
            return self.send(200, json.dumps(q2), "application/json")
        if p in ("/healthz", "/health"):
            try: c = db(); c.execute("select 1"); c.close(); ok = True
            except Exception: ok = False
            return self.send(200 if ok else 503, json.dumps({"ok": ok, "payments": "demo" if DEMO else "live", "stripe_mode": None if DEMO else ("test" if STRIPE_KEY.startswith(("sk_test_", "rk_test_")) else "live"),
                "stripe_webhook_secret": bool(STRIPE_WHSEC), "production": PRODUCTION,
                "sms": notify.sms_enabled(), "email": notify.email_enabled()}), "application/json")
        if p == "/cron/reminders":
            if not CRON_TOKEN or q.get("token", [""])[0] != CRON_TOKEN: return self.send(403, "forbidden")
            return self.send(200, json.dumps({"reminders": send_reminders(force=True)}), "application/json")
        if p in ("/driver", "/driver/"):
            n = self.driver_session()
            return self.send(200, driver_page(n, "/driver/po/")) if n else self.send(200, driver_login_page())
        if p == "/driver/logout":
            return self.send(303, "", headers={"Location": "/driver", "Set-Cookie": "drv=; Path=/; Max-Age=0"})
        if p.startswith("/driver/po/"):
            n = self.driver_session()
            if not n: return self.redirect("/driver")
            o = self.order(p[11:])
            if not o or o["status"] != "paid" or o["driver"] != n: return self.send(404, page("Not found", "<h2>Not one of your jobs.</h2><p><a href=/driver>My jobs</a></p>"))
            return self.send(200, po_html(o).replace("<a href='/admin'>Admin</a>", "<a href='/driver'>My jobs</a>"))
        if p.startswith("/admin") or p.startswith("/po/"):
            if not self.authed(): return
            if p.rstrip("/") == "/admin": return self.send(200, admin_page())
            if p == "/admin/outbox": return self.send(200, outbox_page())
            if p == "/admin/settings": return self.send(200, settings_page())
            if p.startswith("/admin/driver/"): return self.send(200, driver_page(int(p[14:])))
            if p.startswith("/po/"):
                o = self.order(p[4:]); return self.send(200, po_html(o)) if o and o["status"] == "paid" else self.send(404, "PO exists only for paid orders")
        self.send(404, "not found")
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n); p = self.path
        if p == "/driver/login":
            pin = urllib.parse.parse_qs(raw.decode()).get("pin", [""])[0].strip()
            c = db(); match = [i for i in DRIVERS if pin and hmac.compare_digest(setting(c, f"driver{i}_pin"), pin)]; c.close()
            if not match: time.sleep(1); return self.send(401, driver_login_page("Wrong PIN."))
            sec = "; Secure" if BASE_URL.startswith("https") else ""
            return self.send(303, "", headers={"Location": "/driver", "Set-Cookie": f"drv={driver_cookie(match[0])}; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600{sec}"})
        if p in ("/admin/settings", "/admin/run-reminders"):
            if not self.authed(): return
            if p == "/admin/run-reminders":
                n = send_reminders(force=True); return self.redirect("/admin/outbox")
            f = {k: v[0].strip() for k, v in urllib.parse.parse_qs(raw.decode()).items()}
            pins = [f.get(f"driver{i}_pin", "") for i in DRIVERS]
            if any(not (x.isdigit() and 4 <= len(x) <= 8) for x in pins) or len(set(pins)) != len(pins):
                return self.send(400, settings_page("PINs must be 4–8 digits and unique per driver. Nothing saved."))
            c = db()
            for k, v in f.items():
                if k.startswith("driver") and k.split("_", 1)[-1] in ("name", "phone", "email", "pin"): c.execute("insert or replace into settings values(?,?)", (k, v))
            c.commit(); c.close(); return self.send(200, settings_page("Saved."))
        if p.split("?")[0] == "/twilio/voice":
            xml = "text/xml; charset=utf-8"
            f = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(), keep_blank_values=True).items()}
            if not twilio_sig_ok(TWILIO_VOICE_URL, f, self.headers.get("X-Twilio-Signature", "")):
                logging.warning("rejected Twilio voice webhook (bad signature)"); return self.send(403, "bad signature", "text/plain")
            try:
                if not RETELL_API_KEY: raise RuntimeError("RETELL_API_KEY not set")
                cid = retell_register_call(f.get("From", ""), f.get("To", ""), f.get("CallSid", ""))
                if not re.fullmatch(r"[A-Za-z0-9_-]+", cid or ""): raise RuntimeError("bad call_id")
                return self.send(200, f'<?xml version="1.0" encoding="UTF-8"?><Response><Dial><Sip>sip:{cid}@sip.retellai.com</Sip></Dial></Response>', xml)
            except Exception as e:
                logging.error("Retell register-phone-call failed: %s", e); return self.send(200, TWIML_SORRY, xml)
        if p.split("?")[0] == "/twilio/sms":
            xml = "application/xml; charset=utf-8"
            f = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(errors="replace"), keep_blank_values=True).items()}
            if not twilio_sig_ok(TWILIO_SMS_URL, f, self.headers.get("X-Twilio-Signature", "")):
                logging.warning("rejected Twilio SMS webhook (bad signature)"); return self.send(403, "bad signature", "text/plain")
            try:
                return self.send(200, handle_inbound_sms(f), xml)
            except Exception as e:
                logging.exception("inbound SMS handling failed: %s", e); return self.send(200, twiml(), xml)
        if p.split("?")[0] == "/api/delivery":
            try: d = json.loads(raw or b"{}")
            except ValueError: d = {}
            if isinstance(d.get("args"), dict): d = d["args"]
            q2 = quote_delivery(str(d.get("zip", "")).strip()[:5])
            if q2.get("miles") is not None: q2["call_for_quote"] = q2.get("fee") is None
            if q2.get("fee") is not None:
                q2["buy_delivered"] = {sz: catalog_item(sz)["pickup"] + q2["fee"] for sz in ("20", "40")}
                if CATALOG_LIVE: q2["catalog_delivered"] = catalog_delivered(q2["fee"])
            return self.send(200, json.dumps(q2), "application/json")
        if p == "/api/voice/order":
            jh = {"Cache-Control": "no-store"}
            if not VOICE_SECRET: return self.send(503, json.dumps({"error": "voice ordering not configured"}), "application/json", jh)
            if not hmac.compare_digest(self.headers.get("X-Voice-Secret", "").encode(), VOICE_SECRET.encode()):
                return self.send(401, json.dumps({"error": "unauthorized"}), "application/json", jh)
            try: d = json.loads(raw or b"{}")
            except ValueError: return self.send(400, json.dumps({"error": "invalid JSON"}), "application/json", jh)
            if isinstance(d.get("args"), dict): d = d["args"]
            code, out = voice_order(d); return self.send(code, json.dumps(out), "application/json", jh)
        if p == "/api/chat":
            d = json.loads(raw or "{}"); return self.send(200, json.dumps({"reply": chat(d.get("sid","anon"), d.get("message",""))}), "application/json")
        if p.startswith("/admin/charge-line/") or p.startswith("/admin/dispatch-line/") or p.startswith("/admin/charge-installment/"):
            if not self.authed(): return
            if p.startswith("/admin/charge-line/"):
                ok, msg = charge_delivery_line(p.split("/admin/charge-line/")[1], demo=True); return self.redirect("/admin")
            if p.startswith("/admin/dispatch-line/"):
                ok, msg = dispatch_delivery_line(p.split("/admin/dispatch-line/")[1]); return self.redirect("/admin")
            ok, msg = charge_installment(p.split("/admin/charge-installment/")[1], demo=True); return self.redirect("/admin")
        if p == "/order":
            # parse_qs with keep blank; multi-value size_N fields use first value each
            f = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode(), keep_blank_values=True).items()}
            if f.get("product") != "buy": f["mode"] = "delivered"
            try: return self.redirect("/pay/" + create_order(f))
            except ValueError as e:
                if str(e) == NOT_OFFERED or str(e).startswith("Size"): return self.send(400, page("Not available", f"<div class=eyebrow>Sales only</div><h2>{esc(e)}</h2><p><a class=btn href='/checkout'>Back</a></p>"))
                return self.send(400, page("Delivery quote needed", f"<div class=eyebrow>Call for quote</div><h2>{esc(e)}</h2><p>Online payment isn't available for this delivery. Call (855) 768-YARD (855-768-9273) or email info@theyardcontainers.com and we'll quote it.</p><p><a class=btn href='/checkout'>Back</a></p>"))
        if p.startswith("/demo/pay/"):
            if not DEMO: return self.send(403, "Demo payments disabled when STRIPE_SECRET_KEY is set")
            oid = p[10:]; mark_paid(oid, "demo_" + uuid.uuid4().hex[:8]); return self.redirect("/success/" + oid)
        if p.startswith("/stripe/session/"):
            if DEMO: return self.send(403, "Stripe is not configured")
            o = self.order(p[16:])
            if not o: return self.send(404, "not found")
            if o["status"] == "paid": return self.redirect("/success/" + o["id"])
            try:
                s = stripe_checkout(o)
                c = db(); c.execute("update orders set stripe_session=? where id=? and status!='paid'", (s["id"], o["id"])); c.commit(); c.close()
                return self.redirect(s["url"])
            except Exception as e:
                logging.error("Stripe checkout session failed for %s: %s", o["id"], e)
                return self.send(502, page("Payment unavailable", f"<div class=eyebrow>Order {esc(o['id'])}</div><h2>We couldn't start the payment page.</h2><p>Nothing was charged. Please <a href='/pay/{esc(o['id'])}'>try again</a> or call {PHONE_DISPLAY}.</p>"))
        if p in ("/stripe/webhook", "/webhook/stripe"):
            if not verify_stripe_sig(raw, self.headers.get("Stripe-Signature", "")):
                logging.warning("rejected Stripe webhook (bad/missing signature)"); return self.send(400, "bad signature")
            try: ev = json.loads(raw); typ = ev.get("type"); obj = ev["data"]["object"]
            except (ValueError, KeyError, TypeError): return self.send(400, "bad event")
            if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded", "invoice.paid"):
                oid = (obj.get("metadata") or {}).get("order_id") or obj.get("client_reference_id") \
                      or ((obj.get("subscription_details") or {}).get("metadata") or {}).get("order_id")
                ok = True
                if typ.startswith("checkout.session") and obj.get("payment_status") not in ("paid", "no_payment_required"):
                    ok = False; logging.info("Stripe %s for %s not paid yet (%s); waiting", typ, oid, obj.get("payment_status"))
                if ok and oid:
                    o = self.order(oid)
                    if not o: logging.warning("Stripe event for unknown order %s", oid)
                    elif typ.startswith("checkout.session") and (obj.get("amount_total") or 0) < (amount_due_now(o) + (o["monthly"] or 0)) * 100:
                        logging.error("Stripe amount %s < order %s due-now %s: NOT marking paid", obj.get("amount_total"), oid, (amount_due_now(o) + (o["monthly"] or 0)) * 100)
                    else:
                        try:
                            if mark_paid(oid, obj.get("id") if typ.startswith("checkout.session") else None): logging.info("order %s marked paid via Stripe", oid)
                        except Exception:
                            logging.exception("mark_paid failed for %s", oid); return self.send(500, "error")   # Stripe will retry
            return self.send(200, '{"received":true}', "application/json")
        self.send(404, "not found")
    def log_message(self, *a): pass

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if PRODUCTION:
        problems = [m for ok, m in ((ADMIN_PW != "demo", "ADMIN_PASSWORD"), (STRIPE_KEY, "STRIPE_SECRET_KEY"), (STRIPE_WHSEC, "STRIPE_WEBHOOK_SECRET"),
                    (os.environ.get("SECRET_KEY"), "SECRET_KEY"), (BASE_URL.startswith("https://"), "BASE_URL (https)")) if not ok]
        if problems: raise SystemExit("APP_ENV=production but missing/unsafe: " + ", ".join(problems))
    init_db(); load_zips()
    if REMINDER_LOOP: threading.Thread(target=reminder_loop, daemon=True).start()
    print(f"The Yard Containers prototype on {BASE_URL} — payments: {'DEMO (simulated)' if DEMO else 'Stripe'}; chat: {'LLM + rules' if LLM_KEY else 'rule-based'}")
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
