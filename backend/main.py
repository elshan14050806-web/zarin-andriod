import os
import sqlite3
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware

APP_NAME = os.getenv("APP_NAME", "ZarinTrader")
APP_ENV = os.getenv("APP_ENV", "production")
APP_API_KEY = os.getenv("APP_API_KEY", "")
DATABASE_PATH = os.getenv("DATABASE_PATH", "/tmp/zarintrader.db")
ARZPLUS_BASE_URL = os.getenv("ARZPLUS_BASE_URL", "https://api.arzplus.net/api/v1/")
ARZPLUS_TOKEN = os.getenv("ARZPLUS_TOKEN", "")
ENABLE_LIVE_TRADING = os.getenv("ENABLE_LIVE_TRADING", "false").lower() == "true"
ENABLE_AUTO_TRADING = os.getenv("ENABLE_AUTO_TRADING", "false").lower() == "true"
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))

class Emergency:
    def __init__(self):
        self._stopped = True
        self._reason = "Trading disabled by default"
        self._updated = datetime.now(timezone.utc).isoformat()
    def stop(self, reason="Emergency stop activated"):
        self._stopped = True
        self._reason = reason
        self._updated = datetime.now(timezone.utc).isoformat()
    def status(self):
        return {
            "stopped": self._stopped,
            "reason": self._reason,
            "updated_at": self._updated,
        }

emergency = Emergency()

@contextmanager
def db():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def init_db():
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

def audit(event, details):
    with db() as c:
        c.execute(
            "INSERT INTO audit_logs(event, details, created_at) VALUES (?,?,?)",
            (event, str(details), datetime.now(timezone.utc).isoformat()),
        )

def verify_key(x_api_key: str = Header(default="", alias="X-API-Key")):
    if not APP_API_KEY or len(APP_API_KEY) < 16:
        raise HTTPException(503, "API authentication is not configured.")
    if not secrets.compare_digest(x_api_key, APP_API_KEY):
        raise HTTPException(401, "Invalid API key.")
    return True

def trading_status():
    e = emergency.status()
    return {
        "app_name": APP_NAME,
        "live_trading_enabled": ENABLE_LIVE_TRADING,
        "auto_trading_enabled": ENABLE_AUTO_TRADING,
        "emergency_stop": e["stopped"],
        "emergency_reason": e["reason"],
        "updated_at": e["updated_at"],
        "real_orders_allowed": ENABLE_LIVE_TRADING and not e["stopped"],
    }

async def arz(method: str, endpoint: str, params=None):
    if not ARZPLUS_TOKEN:
        raise HTTPException(502, "ArzPlus API token is not configured.")
    url = f"{ARZPLUS_BASE_URL.rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {"Authorization": f"Token {ARZPLUS_TOKEN}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            r = await client.request(method, url, headers=headers, params=params)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"ArzPlus HTTP {exc.response.status_code}")
    except Exception:
        raise HTTPException(502, "Could not connect to ArzPlus API.")

def unwrap_list(raw):
    if isinstance(raw, dict):
        for k in ("results", "data", "balances", "symbols", "items"):
            if k in raw and isinstance(raw[k], list):
                return raw[k]
    return raw if isinstance(raw, list) else []

def map_balances(raw):
    items = unwrap_list(raw)
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        currency = (
            item.get("currency")
            or item.get("asset")
            or item.get("symbol")
            or item.get("coin")
            or item.get("name")
            or item.get("code")
            or ""
        )
        available = item.get("available")
        if available is None:
            available = item.get("free")
        if available is None:
            available = item.get("balance")
        if available is None:
            available = item.get("amount")
        if available is None:
            available = 0
        locked = (
            item.get("locked")
            or item.get("blocked")
            or item.get("in_order")
            or 0
        )
        try:
            available = float(available)
        except Exception:
            available = 0.0
        try:
            locked = float(locked)
        except Exception:
            locked = 0.0
        out.append({
            "currency": str(currency),
            "available": available,
            "locked": locked,
        })
    return out

def map_symbols(raw):
    items = unwrap_list(raw)
    out = []
    for item in items:
        if isinstance(item, dict):
            sym = (
                item.get("symbol")
                or item.get("pair")
                or item.get("name")
                or item.get("code")
                or ""
            )
            item_copy = dict(item)
            item_copy["symbol"] = str(sym)
            out.append(item_copy)
    return out

app = FastAPI(title="ZarinTrader API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["X-API-Key", "Content-Type"],
)

@app.on_event("startup")
def startup():
    init_db()
    audit("startup", {"env": APP_ENV})

@app.get("/health")
def health():
    return {"status": "ok", "app_name": APP_NAME, "version": "1.0.0"}

@app.get("/trading/status", dependencies=[Depends(verify_key)])
def status():
    return trading_status()

@app.post("/trading/emergency-stop", dependencies=[Depends(verify_key)])
def stop():
    emergency.stop("Emergency stop requested through API")
    audit("emergency_stop", "via API")
    return {"success": True, "message": "Emergency stop activated", "status": trading_status()}

@app.get("/market/symbols")
async def symbols():
    raw = await arz("GET", "market/symbols/")
    return map_symbols(raw)

@app.get("/market/symbol/{symbol}")
async def symbol(symbol: str):
    return await arz("GET", f"market/symbols/{symbol}/")

@app.get("/market/depth/{symbol}")
async def depth(symbol: str):
    return await arz("GET", f"market/depth/{symbol}/")

@app.get("/market/trades/{symbol}")
async def trades(symbol: str):
    return await arz("GET", "market/trades/", {"symbol": symbol})

@app.get("/account/balances", dependencies=[Depends(verify_key)])
async def balances():
    raw = await arz("GET", "wallet/balance/")
    return map_balances(raw)

@app.get("/account/orders", dependencies=[Depends(verify_key)])
async def orders():
    return await arz("GET", "market/orders/")
