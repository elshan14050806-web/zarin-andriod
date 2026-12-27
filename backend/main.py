import os, sqlite3, secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

APP_NAME = os.getenv("APP_NAME", "ZarinTrader")
APP_ENV = os.getenv("APP_ENV", "production")
APP_API_KEY = os.getenv("APP_API_KEY", "")
DATABASE_PATH = os.getenv("DATABASE_PATH", "/tmp/zarintrader.db")
ARZPLUS_BASE_URL = os.getenv("ARZPLUS_BASE_URL", "https://api.arzplus.net/api/v1/")
ARZPLUS_TOKEN = os.getenv("ARZPLUS_TOKEN", "")
ENABLE_LIVE_TRADING = os.getenv("ENABLE_LIVE_TRADING", "true").lower() == "true"
ENABLE_AUTO_TRADING = os.getenv("ENABLE_AUTO_TRADING", "false").lower() == "true"
MAX_ORDER_AMOUNT = float(os.getenv("MAX_ORDER_AMOUNT", "1000000000"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))

class Emergency:
    def __init__(self):
        self._stopped = True
        self._reason = "Trading disabled by default"
        self._updated = datetime.now(timezone.utc).isoformat()
    def stop(self, reason="Emergency stop activated"):
        self._stopped = True; self._reason = reason; self._updated = datetime.now(timezone.utc).isoformat()
    def resume(self, reason="Trading enabled by user"):
        self._stopped = False; self._reason = reason; self._updated = datetime.now(timezone.utc).isoformat()
    def status(self):
        return {"stopped": self._stopped, "reason": self._reason, "updated_at": self._updated}

emergency = Emergency()

@contextmanager
def db():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        with conn: yield conn
    finally: conn.close()

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT, details TEXT, created_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT UNIQUE, symbol TEXT, side TEXT, order_type TEXT, amount REAL, price REAL, status TEXT, exchange_response TEXT, created_at TEXT)")

def audit(event, details):
    with db() as c:
        c.execute("INSERT INTO audit_logs(event, details, created_at) VALUES (?,?,?)", (event, str(details), datetime.now(timezone.utc).isoformat()))

def verify_key(x_api_key: str = Header(default="", alias="X-API-Key")):
    if not APP_API_KEY or len(APP_API_KEY) < 16: raise HTTPException(503, "API key not configured")
    if not secrets.compare_digest(x_api_key, APP_API_KEY): raise HTTPException(401, "Invalid API key")
    return True

def trading_status():
    e = emergency.status()
    return {"app_name": APP_NAME, "live_trading_enabled": ENABLE_LIVE_TRADING, "auto_trading_enabled": ENABLE_AUTO_TRADING,
            "emergency_stop": e["stopped"], "emergency_reason": e["reason"], "updated_at": e["updated_at"],
            "real_orders_allowed": ENABLE_LIVE_TRADING and not e["stopped"]}

async def arz(method, endpoint, params=None, json_body=None):
    if not ARZPLUS_TOKEN: raise HTTPException(502, "ArzPlus token not configured")
    url = f"{ARZPLUS_BASE_URL.rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {"Authorization": f"Token {ARZPLUS_TOKEN}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            r = await client.request(method, url, headers=headers, params=params, json=json_body)
        if r.status_code >= 400: raise HTTPException(502, f"ArzPlus HTTP {r.status_code}: {r.text[:200]}")
        return r.json()
    except HTTPException: raise
    except Exception: raise HTTPException(502, "Could not connect to ArzPlus")

def unwrap_list(raw):
    if isinstance(raw, dict):
        for k in ("results", "data", "balances", "symbols", "items"):
            if k in raw and isinstance(raw[k], list): return raw[k]
    return raw if isinstance(raw, list) else []

def map_balances(raw):
    out = []
    for item in unwrap_list(raw):
        if not isinstance(item, dict): continue
        cur = item.get("currency") or item.get("asset") or item.get("symbol") or item.get("coin") or item.get("name") or item.get("code") or ""
        avail = item.get("available")
        if avail is None: avail = item.get("free") or item.get("balance") or item.get("amount") or 0
        locked = item.get("locked") or item.get("blocked") or item.get("in_order") or 0
        try: avail = float(avail)
        except: avail = 0.0
        try: locked = float(locked)
        except: locked = 0.0
        out.append({"currency": str(cur), "available": avail, "locked": locked})
    return out

def map_symbols(raw):
    out = []
    for item in unwrap_list(raw):
        if isinstance(item, dict):
            sym = item.get("symbol") or item.get("pair") or item.get("name") or item.get("code") or ""
            it = dict(item); it["symbol"] = str(sym); out.append(it)
    return out

class OrderBody(BaseModel):
    symbol: str; amount: float; side: str; order_type: str; market: str = "spot"; price: float | None = None; idempotency_key: str

app = FastAPI(title="ZarinTrader API", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["GET", "POST"], allow_headers=["X-API-Key", "Content-Type"])

@app.on_event("startup")
def startup():
    init_db(); audit("startup", {"env": APP_ENV})

@app.get("/health")
def health(): return {"status": "ok", "app_name": APP_NAME, "version": "2.0.0"}

@app.get("/trading/status", dependencies=[Depends(verify_key)])
def status(): return trading_status()

@app.post("/trading/resume", dependencies=[Depends(verify_key)])
def resume():
    emergency.resume("Trading enabled via API"); audit("resume", "via API")
    return {"success": True, "message": "Trading enabled", "status": trading_status()}

@app.post("/trading/emergency-stop", dependencies=[Depends(verify_key)])
def stop():
    emergency.stop("Emergency stop via API"); audit("stop", "via API")
    return {"success": True, "message": "Emergency stop activated", "status": trading_status()}

@app.post("/orders", dependencies=[Depends(verify_key)])
async def place_order(order: OrderBody):
    if emergency.is_stopped(): raise HTTPException(400, "ابتدا دکمه فعال‌سازی معامله را بزنید")
    if not ENABLE_LIVE_TRADING: raise HTTPException(400, "معامله زنده غیرفعال است")
    if order.amount <= 0 or order.amount > MAX_ORDER_AMOUNT: raise HTTPException(400, "مقدار نامعتبر است")
    if order.order_type == "limit" and order.price is None: raise HTTPException(400, "سفارش محدود نیاز به قیمت دارد")
    if order.order_type == "market" and order.price is not None: raise HTTPException(400, "سفارش بازار نباید قیمت داشته باشد")
    with db() as c:
        ex = c.execute("SELECT id,status,exchange_response FROM orders WHERE idempotency_key=?", (order.idempotency_key,)).fetchone()
    if ex: return {"ok": True, "duplicate": True, "id": ex["id"], "status": ex["status"]}
    with db() as c:
        cur = c.execute("INSERT INTO orders(idempotency_key,symbol,side,order_type,amount,price,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (order.idempotency_key, order.symbol, order.side, order.order_type, order.amount, order.price, "pending", datetime.now(timezone.utc).isoformat()))
        oid = cur.lastrowid
    payload = {"symbol": order.symbol, "side": order.side, "type": order.order_type, "amount": order.amount}
    if order.price is not None: payload["price"] = order.price
    try:
        raw = await arz("POST", "market/orders/", json_body=payload)
        with db() as c: c.execute("UPDATE orders SET status=?, exchange_response=? WHERE id=?", ("submitted", str(raw)[:1000], oid))
        return {"ok": True, "id": oid, "status": "submitted", "exchange_response": raw}
    except HTTPException as e:
        with db() as c: c.execute("UPDATE orders SET status=?, exchange_response=? WHERE id=?", ("failed", str(e.detail), oid))
        raise

@app.get("/market/symbols")
async def symbols(): return map_symbols(await arz("GET", "market/symbols/"))

@app.get("/market/symbol/{symbol}")
async def symbol(symbol: str): return await arz("GET", f"market/symbols/{symbol}/")

@app.get("/market/depth/{symbol}")
async def depth(symbol: str): return await arz("GET", f"market/depth/{symbol}/")

@app.get("/market/trades/{symbol}")
async def trades(symbol: str): return await arz("GET", "market/trades/", {"symbol": symbol})

@app.get("/account/balances", dependencies=[Depends(verify_key)])
async def balances(): return map_balances(await arz("GET", "wallet/balance/"))

@app.get("/account/orders", dependencies=[Depends(verify_key)])
async def orders(): return await arz("GET", "market/orders/")
