
import os
import json
import time
import math
import asyncio
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import requests
import websockets
from flask import Flask, request, jsonify
from dotenv import load_dotenv, dotenv_values
from notifications import notify_telegram

script_dir = os.path.dirname(os.path.abspath(__file__))
env_path = os.path.join(script_dir, ".env.hankolive")
if os.path.exists(env_path):
    load_dotenv(env_path, override=False)

app = Flask(__name__)

# Idempotency / Deduplication state
# Note: This in-memory state resets on Render restarts. If TradingView retries
# during the exact window where Render is restarting, the duplicate will slip through.
_seen_webhooks = {}
_webhooks_lock = threading.Lock()

_LAST_NO_ACCOUNTS_ALERT = 0.0
NO_ACCOUNTS_ALERT_COOLDOWN = 300  # 5 minutes

SYMBOL_MAP = {
    "GOLD": "XAUUSD",
    "XAUUSD": "XAUUSD",
    "US30": "US30",
    "DJI": "US30",
    "USA30": "US30",
    "DOW+": "US30",
    "NAS100": "NAS100",
    "NASDAQ": "NAS100",
    "NQ": "NAS100",
    "SPX": "SPX500",
    "US500": "SPX500",
    "SPX500": "SPX500",
    "BTCUSD": "BTCUSD",
    "USDCAD": "USDCAD",
    "BRENT": "BRENT",
    "UKOIL": "BRENT",
    "EURUSD": "EURUSD"
}

# Explicit aliases for cross-broker naming variations.
# Canonical Name -> List of possible broker names
SYMBOL_ALIASES = {
    "BRENT": ["BRENT", "BRENT+", "UKOIL", "BCO", "BRENT.cash"],
    "WTI":   ["USOIL", "OILUSD", "WTI", "WTI+"],
    "US30":  ["US30", "DOW+", "USA30", "WS30", "DJ30", "DOW"],
    "NAS100": ["NAS100", "NSDQ+", "NAS", "NQ100", "NDX"],
    "SPX500": ["SPX500", "SP+", "US500", "SPX"],
    "EURUSD": ["EURUSD", "EURUSD+", "EUR/USD"],
    "GBPUSD": ["GBPUSD", "GBPUSD+", "GBP/USD"],
    "XAUUSD": ["XAUUSD", "XAUUSD+", "GOLD", "GOLD+"],
}

# In-memory registry of resolved instruments per broker account.
# Format: { env_name: { canonical_symbol: instrument_record } }
_INSTRUMENT_REGISTRY = {}
_INSTRUMENT_REGISTRY_LOCK = threading.Lock()
_DEFERRED_REGISTRY_ACCOUNTS = set()

# ======================================================================
# ASSET CLASS CLASSIFICATION
# ======================================================================
# Used by resolve_offset() and the per-class sanity envelope.
# Add new symbols here as new instruments are onboarded.

_GOLD_SYMBOLS = {"XAUUSD", "GOLD", "XAUEUR", "XAGUSD"}
_JPY_SYMBOLS  = {"USDJPY", "EURJPY", "GBPJPY", "AUDJPY", "CADJPY", "CHFJPY", "NZDJPY"}
_FOREX_PIP_SYMBOLS = {
    # Majors
    "EURUSD", "GBPUSD", "USDCAD", "AUDUSD", "NZDUSD", "USDCHF",
    # Non-JPY crosses
    "EURGBP", "EURCHF", "EURAUD", "EURNZD", "EURCAD",
    "GBPCHF", "GBPAUD", "GBPNZD", "GBPCAD",
    "AUDNZD", "AUDCAD", "AUDCHF",
    "NZDCAD", "NZDCHF", "CADCHF",
    # NOTE: Any FX pair NOT in this set falls to the "index" default (multiplier=1.0)
    # which will misclassify it. Add symbols here as new pairs are onboarded.
}

# Max absolute price distance per asset class.
# NOTE: V5 changed index max from 10,000 (V2) to 5,000. Confirm this is
# acceptable before deploy. Strategies with 5,000-10,000 point stops will
# start raising sanity errors.
# TODO: expand to per-symbol dict when FX/Metals are fully onboarded.
_MAX_ABSOLUTE_DISTANCE = {
    "forex": 0.05,    # ~500 pip max on standard FX
    "gold":  50.0,    # $50 max on XAUUSD
    "index": 5000.0,  # 5,000 point max on US30/NAS100
}

def _get_asset_class(symbol):
    s = symbol.upper().replace("+", "")
    if s in _GOLD_SYMBOLS:                              return "gold"
    if s in _JPY_SYMBOLS or s in _FOREX_PIP_SYMBOLS:   return "forex"
    return "index"

def _convert_to_absolute_distance(value, symbol, sl_unit):
    """Converts a user-supplied numeric value to an absolute price distance.
    sl_unit must be one of: 'price', 'pips', 'points', or None (legacy fallback).
    """
    s = symbol.upper().replace("+", "")
    asset_class = _get_asset_class(symbol)

    # Guard: reject negative distances at the input boundary
    if value < 0:
        raise ValueError(
            f"Distance value must be non-negative for {symbol}; got {value}"
        )

    if sl_unit == "price":
        # Caller asserts value is already an absolute price distance — pass through
        return value

    if sl_unit == "pips":
        if asset_class != "forex":
            raise ValueError(
                f"sl_unit='pips' is invalid for {asset_class} symbol {symbol}. "
                f"Use 'points' for indices or 'price' for absolute distance."
            )
        pip_size = 0.001 if s in _JPY_SYMBOLS else 0.0001  # exact set, no substring
        return value * pip_size

    if sl_unit == "points":
        if asset_class != "index":
            raise ValueError(
                f"sl_unit='points' is invalid for {asset_class} symbol {symbol}. "
                f"Use 'pips' for FX or 'price' for absolute distance."
            )
        return value

    # Legacy fallback — sl_unit not set, guess by asset class, log loudly
    if s in _GOLD_SYMBOLS:          multiplier = 0.01
    elif s in _JPY_SYMBOLS:         multiplier = 0.001
    elif s in _FOREX_PIP_SYMBOLS:   multiplier = 0.0001
    else:                           multiplier = 1.0

    dist = value * multiplier
    print(
        f"[PAYLOAD CLASSIFY LEGACY FALLBACK] {symbol} class={asset_class} "
        f"raw={value} multiplier={multiplier} -> dist={dist}. "
        f"ADD sl_unit to your Pine alert to silence this log."
    )
    return dist

_ROUTE_CACHE = {}

# ======================================================================
# TRADE REGISTRY
# ======================================================================
# Persists to trade_registry.json on disk so it survives server restarts.
# Structure per entry:
# {
#   "trade_id": {
#     "symbol":         "EURUSD",
#     "side":           "buy",
#     "qty":            0.01,
#     "signal":         "elephant_buy",
#     "env":            ".env.crucialdemo",
#     "broker_order_id":"12345",        # returned by TradeLocker REST
#     "tl_position_id": "67890",        # fetched after order fills (optional)
#     "opened_at":      "2026-04-21T14:32:00",
#     "status":         "open"          # "open" | "closed"
#   }
# }

REGISTRY_PATH = os.path.join(script_dir, "trade_registry.json")
_registry_lock = threading.Lock()

def _migrate_legacy_entry(trade_id, entry):
    """Convert a flat legacy entry to the dispatches shape. No-op if already migrated."""
    if "dispatches" in entry:
        return entry
    env = entry.get("env", "unknown")
    legacy_status = entry.get("status", "open")
    return {
        "schema_version": 1,
        "trade_id": trade_id,
        "symbol": entry.get("symbol"),
        "side": entry.get("side"),
        "qty": entry.get("qty"),
        "signal": entry.get("signal"),
        "created_at": entry.get("opened_at"),
        "dispatches": {
            env: {
                "status": "open" if legacy_status == "open" else "closed",
                "broker_order_id": entry.get("broker_order_id"),
                "tl_position_id": entry.get("tl_position_id"),
                "attempted_at": entry.get("opened_at"),
                "filled_at":    entry.get("opened_at"),
                "closed_at":    entry.get("closed_at"),
                "failure_reason": None,
            }
        }
    }

def _load_registry():
    if not os.path.exists(REGISTRY_PATH):
        return {}
    try:
        with open(REGISTRY_PATH) as f:
            reg = json.load(f)
        return {tid: _migrate_legacy_entry(tid, e) for tid, e in reg.items()}
    except Exception as e:
        print(f"[Registry] Load error: {e}")
        return {}

def _save_registry(registry):
    """Atomic write: tmp → fsync → replace. Survives crashes mid-write."""
    tmp = REGISTRY_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(registry, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, REGISTRY_PATH)
    except Exception as e:
        print(f"[Registry] Save error: {e}")

def registry_add_pending(trade_id, symbol, side, qty, signal, env_name):
    """Create or extend a registry entry with a pending dispatch for one broker."""
    now = datetime.utcnow().isoformat()
    with _registry_lock:
        reg = _load_registry()
        if trade_id not in reg:
            reg[trade_id] = {
                "schema_version": 1,
                "trade_id": trade_id,
                "symbol": symbol, "side": side, "qty": qty, "signal": signal,
                "created_at": now,
                "dispatches": {},
            }
        reg[trade_id]["dispatches"][env_name] = {
            "status": "pending",
            "broker_order_id": None,
            "tl_position_id": None,
            "attempted_at": now,
            "filled_at": None,
            "closed_at": None,
            "failure_reason": None,
        }
        _save_registry(reg)
        print(f"[Registry] PENDING {trade_id} on {env_name}")

def registry_mark_filled(trade_id, env_name, broker_order_id):
    with _registry_lock:
        reg = _load_registry()
        if trade_id in reg and env_name in reg[trade_id]["dispatches"]:
            d = reg[trade_id]["dispatches"][env_name]
            d["status"] = "open"
            d["broker_order_id"] = broker_order_id
            d["filled_at"] = datetime.utcnow().isoformat()
            _save_registry(reg)
            print(f"[Registry] FILLED {trade_id} on {env_name} (broker_id={broker_order_id})")

def registry_mark_failed(trade_id, env_name, reason):
    """Mark a dispatch failed. Creates a stub entry if the trade was never pending."""
    now = datetime.utcnow().isoformat()
    with _registry_lock:
        reg = _load_registry()
        if trade_id not in reg:
            reg[trade_id] = {
                "schema_version": 1, "trade_id": trade_id,
                "symbol": None, "side": None, "qty": None, "signal": None,
                "created_at": now, "dispatches": {},
            }
        if env_name not in reg[trade_id]["dispatches"]:
            reg[trade_id]["dispatches"][env_name] = {
                "status": "failed", "broker_order_id": None, "tl_position_id": None,
                "attempted_at": now, "filled_at": None, "closed_at": None,
                "failed_at": now, "failure_reason": str(reason)[:500],
            }
        else:
            d = reg[trade_id]["dispatches"][env_name]
            d["status"] = "failed"
            d["failed_at"] = now
            d["failure_reason"] = str(reason)[:500]
        _save_registry(reg)
        print(f"[Registry] FAILED {trade_id} on {env_name}: {reason}")

def registry_mark_closed(trade_id, env_name=None):
    """Mark dispatches closed. env_name=None closes all open dispatches for this trade."""
    with _registry_lock:
        reg = _load_registry()
        if trade_id not in reg:
            return
        now = datetime.utcnow().isoformat()
        for env, d in reg[trade_id]["dispatches"].items():
            if env_name is None or env == env_name:
                if d["status"] == "open":
                    d["status"] = "closed"
                    d["closed_at"] = now
        _save_registry(reg)
        print(f"[Registry] CLOSED {trade_id} on {env_name or 'all envs'}")

def registry_mark_closed_for_env(env_name):
    """Mark all open dispatches for a specific env_name as closed."""
    with _registry_lock:
        reg = _load_registry()
        now = datetime.utcnow().isoformat()
        changed = False
        for tid, entry in reg.items():
            d = entry.get("dispatches", {}).get(env_name)
            if d and d.get("status") == "open":
                d["status"] = "closed"
                d["closed_at"] = now
                changed = True
        if changed:
            _save_registry(reg)
            print(f"[Registry] CLOSED all open dispatches on {env_name}")

def registry_get_open(symbol, side, env_name=None):
    """Return [(trade_id, env, dispatch), ...] for open dispatches matching filters, FIFO."""
    with _registry_lock:
        reg = _load_registry()
    matches = []
    for tid, entry in reg.items():
        if entry.get("symbol") != symbol or entry.get("side") != side:
            continue
        for env, d in entry.get("dispatches", {}).items():
            if d["status"] == "open" and (env_name is None or env == env_name):
                matches.append((tid, env, d))
    matches.sort(key=lambda x: x[2].get("attempted_at", ""))
    return matches

def registry_get(trade_id):
    with _registry_lock:
        reg = _load_registry()
    return reg.get(trade_id)

# ======================================================================
# ACCOUNT CONFIG LOADER
# ======================================================================

def get_active_configs(verbose=True):
    configs = []
    toggles = {}
    toggle_path = os.path.join(script_dir, "toggles.json")
    if os.path.exists(toggle_path):
        try:
            with open(toggle_path, "r") as f:
                toggles = json.load(f)
        except Exception:
            pass

    env_files = [".env.hankodemo", ".env.hankolive", ".env.crucialdemo", ".env.cruciallive", ".env.atlasdemo", ".env.atlasdemo2", ".env.atlasdemo3", ".env.e8demo", ".env.e8live", ".env.e8markets", ".env.e8markets2", ".env.e8tradelocker"]

    config_dirs = [
        os.environ.get("WISE_STEWARD_CONFIG_DIR"),
        script_dir,
        "/etc/secrets",
    ]
    config_dirs = [d for d in config_dirs if d]

    for env_name in env_files:
        ep = next(
            (os.path.join(d, env_name) for d in config_dirs
             if os.path.exists(os.path.join(d, env_name))),
            None,
        )
        if ep is None:
            continue
        vals = dotenv_values(ep)
        
        # --- CLOUD SYNC FEATURE ---
        cloud_settings_path = os.path.join(script_dir, "cloud_settings.json")
        if os.path.exists(cloud_settings_path):
            try:
                import json
                with open(cloud_settings_path, "r") as f:
                    cs = json.load(f)
                    for cs_key, cs_vals in cs.items():
                        if cs_key == env_name or os.path.basename(cs_key) == env_name:
                            for k, v in cs_vals.items():
                                vals[k] = v
            except Exception as e:
                print(f"Error reading cloud_settings.json: {e}")
                
        is_active = str(vals.get("ACCOUNT_ACTIVE", "false")).strip().lower() == "true"
        if env_name in toggles:
            is_active = bool(toggles[env_name])
        if not is_active:
            continue

        if verbose:
            print(f"Routing logic includes active account: {env_name}")

        if "hanko" in env_name.lower():
            b_type = "hankotrade"
            is_live = "live" in env_name.lower()
            configs.append({
                "name": env_name,
                "type": b_type,
                "is_live": is_live,
                "auth_url": "https://tradeapi.hankotrade.com/api/login",
                "acc_info_url": "https://tradeapi.hankotrade.com/api/act/user/account/balance",
                "ws_url": "wss://livefeed.hankotrade.com/" if is_live else "wss://demofeed.hankotrade.com/",
                "email": vals.get("HANKOX_EMAIL") or vals.get("HANKOX_LIVE_ACCOUNT_ID") or vals.get("HANKOX_DEMO_ACCOUNT_ID"),
                "password": vals.get("HANKOX_PASSWORD") or vals.get("HANKOX_LIVE_PASSWORD") or vals.get("HANKOX_DEMO_PASSWORD"),
                "server": vals.get("HANKOX_SERVER", "Hankotrade-Live" if is_live else "Hankotrade-Demo"),
                "symbol_suffix": ".HKT",
                "env_vars": vals
            })
        elif "crucial" in env_name.lower() or "atlas" in env_name.lower() or "e8" in env_name.lower():
            b_type = "tradelocker"
            is_live = "live" in env_name.lower()
            api_url = vals.get("TRADELOCKER_API_URL",
                "https://live.tradelocker.com/backend-api" if is_live else "https://demo.tradelocker.com/backend-api")
            configs.append({
                "name": env_name,
                "type": b_type,
                "is_live": is_live,
                "api_url": api_url,
                "email": vals.get("TRADELOCKER_EMAIL"),
                "password": vals.get("TRADELOCKER_PASSWORD"),
                "server": vals.get("TRADELOCKER_SERVER"),
                "account_id": vals.get("TRADELOCKER_ACCOUNT_ID"),
                "acc_num": str(vals.get("TRADELOCKER_ACCNUM", "1" if "e8" in env_name.lower() else vals.get("TRADELOCKER_ACCOUNT_ID"))).strip(),
                "symbol_suffix": "",
                "env_vars": vals
            })

    return configs

def get_tradelocker_configs_only(active_configs):
    return [c for c in active_configs if c["type"] == "tradelocker"]

# ======================================================================
# AUTHENTICATION
# ======================================================================

_TL_AUTH_CACHE = {}
_TL_AUTH_LOCK = threading.Lock()
_TL_TOKEN_TTL_SECONDS = 2400  # Reuse token + account index for 40 minutes
_TL_RATE_LIMIT_UNTIL = {}     # env_name -> unix timestamp when 429 cooldown expires
_TL_ORDER_PACE_LOCK = threading.Lock()
_TL_LAST_ORDER_TS = {}        # env_name -> unix timestamp of last scheduled order POST

def _wait_for_order_slot(env_name):
    """Paces outbound TradeLocker order POSTs per account (default 600ms apart) to prevent HTTP 429/502 bursts."""
    try:
        gap = float(os.environ.get("TRADELOCKER_ORDER_PACE_SECONDS", "0.60"))
    except Exception:
        gap = 0.60
    if gap <= 0:
        return
    with _TL_ORDER_PACE_LOCK:
        now = time.time()
        last_ts = _TL_LAST_ORDER_TS.get(env_name, 0.0)
        target_ts = max(now, last_ts + gap)
        _TL_LAST_ORDER_TS[env_name] = target_ts
        wait_sec = target_ts - now
    if wait_sec > 0:
        time.sleep(wait_sec)

def _summarize_http_error(resp):
    """Returns a concise, single-line summary of an HTTP error (stripping Cloudflare HTML pages)."""
    if resp is None:
        return "No response"
    text = (resp.text or "").strip()
    if resp.status_code == 429 or "Error 1015" in text or "rate limited" in text.lower():
        return f"HTTP {resp.status_code} Cloudflare Rate Limit (Error 1015 - temporary IP cooldown)"
    if text.lower().startswith("<!doctype html") or "<html" in text.lower():
        return f"HTTP {resp.status_code} HTML Error Page from Cloudflare/Server"
    if not text:
        return f"HTTP {resp.status_code} Empty response body"
    return f"HTTP {resp.status_code}: {text[:180]}"

def invalidate_tradelocker_auth_cache(env_name):
    with _TL_AUTH_LOCK:
        _TL_AUTH_CACHE.pop(env_name, None)

def authenticate_tradelocker(config, force_refresh=False):
    env_name = config.get("name", "Unknown")
    now_ts = time.time()

    if not force_refresh:
        with _TL_AUTH_LOCK:
            cached = _TL_AUTH_CACHE.get(env_name)
            if cached and (now_ts - cached["ts"]) < _TL_TOKEN_TTL_SECONDS:
                return cached["token"], cached["acc_id"], cached["acc_num"]

    with _TL_AUTH_LOCK:
        # Double-check after acquiring lock so concurrent threads don't stampede TradeLocker
        if not force_refresh:
            cached = _TL_AUTH_CACHE.get(env_name)
            if cached and (time.time() - cached["ts"]) < _TL_TOKEN_TTL_SECONDS:
                return cached["token"], cached["acc_id"], cached["acc_num"]

        auth_url = f"{config['api_url']}/auth/jwt/token"
        payload = {
            "email": config["email"],
            "password": config["password"],
            "server": config["server"]
        }
        print(f"[{env_name}] Authenticating via TradeLocker REST...")

        last_err = None
        resp = None
        token = None
        for attempt in range(4):
            try:
                resp = requests.post(auth_url, json=payload, headers={"Content-Type": "application/json"}, timeout=(5, 15))
                if resp.status_code == 429:
                    _TL_RATE_LIMIT_UNTIL[env_name] = time.time() + 120
                    print(f"[{env_name}] Auth hit {_summarize_http_error(resp)} — backing off...", flush=True)
                    if attempt < 3:
                        time.sleep(5 * (attempt + 1))
                        continue
                if resp.status_code >= 500:
                    print(f"[{env_name}] Auth hit transient server error {_summarize_http_error(resp)} (attempt {attempt + 1}/4) — retrying...", flush=True)
                    if attempt < 3:
                        time.sleep(2 * (attempt + 1))
                        continue
                if resp.ok:
                    if not (resp.text or "").strip():
                        last_err = f"Empty auth response body ({_summarize_http_error(resp)})"
                        print(f"[{env_name}] Auth token request retry {attempt + 1}/4 after error: {last_err}", flush=True)
                        if attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                    try:
                        resp_json = resp.json()
                    except ValueError as je:
                        last_err = f"Non-JSON auth response ({_summarize_http_error(resp)}): {je}"
                        print(f"[{env_name}] Auth token request retry {attempt + 1}/4 after error: {last_err}", flush=True)
                        if attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                    token = resp_json.get("accessToken") if isinstance(resp_json, dict) else None
                    if token:
                        break
                    last_err = f"Empty accessToken in auth response ({_summarize_http_error(resp)})"
                    print(f"[{env_name}] Auth token request retry {attempt + 1}/4 after error: {last_err}", flush=True)
                    if attempt < 3:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                else:
                    break
            except Exception as e:
                last_err = e
                print(f"[{env_name}] Auth token request retry {attempt + 1}/4 after error: {e}", flush=True)
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
        if resp is None or (resp.ok and not token):
            raise Exception(f"TradeLocker Auth network/JSON error after retries: {last_err}")

        if not resp.ok:
            short_err = _summarize_http_error(resp)
            notify_telegram(f"❌ {env_name} auth failed: {short_err}")
            raise Exception(f"TradeLocker Auth failed: {short_err}")

        # Keep cached acc_id / acc_num if already discovered in this process
        prev_cached = _TL_AUTH_CACHE.get(env_name)
        if prev_cached and prev_cached.get("acc_id") and prev_cached.get("acc_num") is not None:
            matched_acc_id = prev_cached["acc_id"]
            matched_acc_num = prev_cached["acc_num"]
            _TL_AUTH_CACHE[env_name] = {
                "token": token,
                "acc_id": matched_acc_id,
                "acc_num": matched_acc_num,
                "ts": time.time(),
            }
            return token, matched_acc_id, matched_acc_num

        import re
        print(f"[{env_name}] FETCHING ALL ACCOUNTS TO DISCOVER INDEX...", flush=True)
        r2 = None
        last_err = None
        all_accounts_data = None
        for attempt in range(4):
            try:
                r2 = requests.get(f"{config['api_url']}/auth/jwt/all-accounts", headers={"Authorization": f"Bearer {token}"}, timeout=(5, 15))
                if r2.status_code == 429:
                    _TL_RATE_LIMIT_UNTIL[env_name] = time.time() + 120
                    if attempt < 3:
                        time.sleep(5 * (attempt + 1))
                        continue
                if r2.status_code >= 500:
                    print(f"[{env_name}] all-accounts hit transient server error {_summarize_http_error(r2)} (attempt {attempt + 1}/4) — retrying...", flush=True)
                    if attempt < 3:
                        time.sleep(2 * (attempt + 1))
                        continue
                if r2.ok:
                    if not (r2.text or "").strip():
                        last_err = f"Empty all-accounts response body ({_summarize_http_error(r2)})"
                        print(f"[{env_name}] all-accounts request retry {attempt + 1}/4 after error: {last_err}", flush=True)
                        if attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                    try:
                        all_accounts_data = r2.json()
                        break
                    except ValueError as je:
                        last_err = f"Non-JSON all-accounts response ({_summarize_http_error(r2)}): {je}"
                        print(f"[{env_name}] all-accounts request retry {attempt + 1}/4 after error: {last_err}", flush=True)
                        if attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                else:
                    break
            except Exception as e:
                last_err = e
                print(f"[{env_name}] all-accounts request retry {attempt + 1}/4 after error: {e}", flush=True)
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
        if r2 is None or (r2.ok and all_accounts_data is None):
            raise Exception(f"Failed to fetch all-accounts for {env_name} after retries: {last_err}")

        if not r2.ok:
            raise Exception(f"Failed to fetch all-accounts for {env_name}: {_summarize_http_error(r2)}")

        accounts_list = all_accounts_data.get("accounts", []) if isinstance(all_accounts_data, dict) else all_accounts_data

        raw_acct_id = str(config.get("account_id", "") or config.get("acc_num", ""))
        target_account_id = re.sub(r'\D', '', raw_acct_id)

        matched_acc_num = None
        matched_acc_id = None

        print(f"[{env_name}] TARGET INTEGER ACCOUNT ID: '{target_account_id}'", flush=True)

        for acc in accounts_list:
            acc_id_str = re.sub(r'\D', '', str(acc.get("id", "")))
            print(f"[{env_name}] Comparing API accountId '{acc_id_str}' with TARGET '{target_account_id}'", flush=True)
            if acc_id_str == target_account_id:
                matched_acc_num = acc.get("accNum")
                matched_acc_id = acc.get("id")
                break

        if matched_acc_num is None:
            msg = f"CRITICAL: Account ID {target_account_id} not found in all-accounts for {env_name}! Halting."
            print(msg, flush=True)
            raise Exception(msg)

        print(f"[{env_name}] Found match! accNum index: {matched_acc_num}, accountId: {matched_acc_id}", flush=True)

        _TL_AUTH_CACHE[env_name] = {
            "token": token,
            "acc_id": matched_acc_id,
            "acc_num": matched_acc_num,
            "ts": time.time(),
        }
        return token, matched_acc_id, matched_acc_num

def authenticate_hankotrade(config):
    login_data = {
        "email": config["email"],
        "password": config["password"],
        "server_type": "hankotrade_live" if config["is_live"] else "hankotrade_demo"
    }
    headers = {
        'User-Agent': 'Mozilla/5.0',
        'Origin': 'https://trade.hankotrade.com',
        'Referer': 'https://trade.hankotrade.com/'
    }
    print(f"[{config['name']}] Authenticating via Hanko X Specific API...")
    resp = requests.post(config["auth_url"], json=login_data, headers=headers, timeout=10)
    if not resp.ok:
        notify_telegram(f"❌ {config['name']} auth failed: {resp.text[:200]}")
        raise Exception(f"Hanko Auth failed: {resp.text}")
    token = resp.json().get('data', {}).get('user', {}).get('token')
    if not token:
        raise Exception("No token received from Hanko login.")
    headers['Authorization'] = f'Bearer {token}'
    acc_resp = requests.post(config["acc_info_url"], json={}, headers=headers, timeout=10)
    acc_id = acc_resp.json().get('data', {}).get('ACCOUNT_ID') if acc_resp.ok else None
    return token, acc_id

# ======================================================================
# TRADELOCKER INSTRUMENT REGISTRY
# ======================================================================

def fetch_instrument_registry(config):
    """
    Fetches the full instrument list for a TradeLocker account and populates 
    the _INSTRUMENT_REGISTRY with optimized lookups.
    """
    env_name = config.get("name", "Unknown")
    print(f"[{env_name}] Fetching instrument registry...")
    
    auth_data = authenticate_tradelocker(config)
    if not auth_data:
        raise RuntimeError(f"Failed to authenticate for instrument fetch on {env_name}")
    
    token, acc_id, acc_num = auth_data
    api_url = config.get("api_url")
    
    headers = {
        "Authorization": f"Bearer {token}",
        "accNum": str(acc_num)
    }
    
    inst_url = f"{api_url}/trade/accounts/{acc_id}/instruments"
    resp = requests.get(inst_url, headers=headers, timeout=(5, 20))
    if not resp.ok:
        raise RuntimeError(f"Failed to fetch instruments for {env_name}: {_summarize_http_error(resp)}")
    
    try:
        data = resp.json()
    except ValueError as e:
        raise RuntimeError(f"Non-JSON instruments response for {env_name} ({_summarize_http_error(resp)}): {e}")
    raw_list = data.get("d", {}).get("instruments", []) if isinstance(data, dict) else []
    if not raw_list and isinstance(data, list):
        raw_list = data
        
    registry = {}
    
    def get_plausibility_score(inst):
        # Tie-break logic: prefer standard precision for the asset class
        name = inst.get("name", "").upper()
        ts = inst.get("tickSize")
        if ts is None: return 0
        
        ts = float(ts)
        if "EURUSD" in name or "GBPUSD" in name:
            return 100 if ts == 1e-05 else 10
        if "US30" in name or "DOW" in name:
            return 100 if ts == 1.0 else 10
        return 50

    # Sort so that better records (more plausible) are processed later and overwrite
    indexed_count = 0
    for inst in raw_list:
        name = inst.get("name", "")
        if not name: continue
        
        # 1. Index by exact name
        registry[name.upper()] = inst
        
        # 2. Index by Alias / Canonical mapping
        for canonical, aliases in SYMBOL_ALIASES.items():
            if name.upper() in [a.upper() for a in aliases]:
                existing = registry.get(canonical)
                if not existing or get_plausibility_score(inst) > get_plausibility_score(existing):
                    registry[canonical] = inst
        
        # 3. Automatic suffix stripping (e.g. BRENT+ -> BRENT)
        if "+" in name:
            stripped = name.replace("+", "").upper()
            if stripped not in registry:
                registry[stripped] = inst
        
        indexed_count += 1
        
    with _INSTRUMENT_REGISTRY_LOCK:
        _INSTRUMENT_REGISTRY[env_name] = registry
        _DEFERRED_REGISTRY_ACCOUNTS.discard(env_name)
    print(f"[{env_name}] Successfully indexed {indexed_count} instruments into registry.")

# ======================================================================
# TRADELOCKER REST — OPEN A TRADE
# ======================================================================

def _get_fallback_tick_size(symbol, env_name=""):
    """
    Returns a safe fallback tickSize when TradeLocker's /trade/instruments/{id}
    endpoint omits or fails to return a tickSize schedule (e.g. on Atlas Demo).
    """
    s = symbol.upper().replace("+", "").replace(".HKT", "")
    asset_class = _get_asset_class(s)
    is_e8 = "e8" in str(env_name).lower()
    if asset_class == "forex":
        return 0.001 if s in _JPY_SYMBOLS else 0.00001
    if asset_class == "gold":
        return 0.01
    # Indices (US30, NAS100, SPX500) / Crypto / Energies
    if is_e8 and s in ("US30", "DOW", "NAS100", "NSDQ", "SPX500", "SP", "US500"):
        return 0.01
    return 1.0

async def execute_trade_rest(token, acc_id, acc_num, symbol, side, qty, api_url, env_name,
                              sl=0, tp=0, trade_id=None, sl_type="offset", tp_type="offset"):
    """
    Places a market order via TradeLocker REST.
    Returns the broker_order_id string on success, None on failure.
    """
    side_tl = "buy" if side.lower() in ("buy", "long") else "sell"
    base_symbol = symbol.upper().replace(".HKT", "")
    mapped_symbol = SYMBOL_MAP.get(base_symbol, base_symbol)

    # Resolve from dynamic registry (lazy-populate if worker cache is cold)
    registry = _INSTRUMENT_REGISTRY.get(env_name, {})
    if not registry:
        try:
            cfg = next((c for c in get_active_configs(verbose=False) if c["name"] == env_name), None)
            if cfg:
                fetch_instrument_registry(cfg)
                registry = _INSTRUMENT_REGISTRY.get(env_name, {})
        except Exception as e:
            print(f"[{env_name}] Lazy registry fetch warning: {e}")
    inst_record = registry.get(mapped_symbol)
    
    if not inst_record:
        # One last try: strip suffixes and check
        inst_record = registry.get(mapped_symbol.replace("+", ""))

    if not inst_record:
        candidates = sorted(list(registry.keys()))[:10] # Show first 10 for debugging
        error_msg = f"[SYMBOL UNMAPPED] {env_name} cannot resolve '{mapped_symbol}'. Candidates: {candidates}..."
        print(error_msg)
        notify_telegram(f"❌ {error_msg}")
        if trade_id:
            registry_mark_failed(trade_id, env_name, f"Symbol lookup failed: {mapped_symbol}")
        return None

    inst_id = inst_record.get("tradableInstrumentId")
    if not inst_id:
        # Fallback to name if ID is missing in record (unlikely)
        inst_id = inst_record.get("name")
        
    print(f"[{env_name}] Resolved {mapped_symbol} -> ID {inst_id} ({inst_record.get('name')})")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "accNum": str(acc_num)
    }

    route_id = None
    meta = None
    route_cache_key = f"{env_name}_{inst_id}"

    if route_cache_key in _ROUTE_CACHE and _ROUTE_CACHE[route_cache_key].get("tickSizeSchedule"):
        meta = _ROUTE_CACHE[route_cache_key]
        route_id = meta["routeId"]
    else:
        # Logic to find the TRADE route and tickSize schedule
        routes = inst_record.get("routes", [])
        for r in routes:
            if r.get("type") == "TRADE":
                route_id = r.get("id")
                schedule = []
                # 1. Prefer tickSize directly from cached instrument registry (0 extra API calls)
                if inst_record.get("tickSize"):
                    raw_inst_ts = inst_record.get("tickSize")
                    if isinstance(raw_inst_ts, list) and raw_inst_ts:
                        schedule = raw_inst_ts
                    elif isinstance(raw_inst_ts, (int, float)) and float(raw_inst_ts) > 0:
                        schedule = [{"tickSize": float(raw_inst_ts)}]
                # 2. Only query /trade/instruments/{id} if not on Atlas Demo (which omits tickSize schedule)
                if not schedule and "atlas" not in str(env_name).lower():
                    try:
                        det_resp = requests.get(f"{api_url}/trade/instruments/{inst_id}?routeId={route_id}", headers=headers, timeout=10)
                        if det_resp.ok:
                            det_data = det_resp.json()
                            d_obj = det_data.get("d", det_data) if isinstance(det_data, dict) else {}
                            if isinstance(d_obj, dict):
                                raw_ts = d_obj.get("tickSize") or d_obj.get("tickSizeSchedule")
                                if isinstance(raw_ts, list) and raw_ts:
                                    schedule = raw_ts
                                elif isinstance(raw_ts, (int, float)) and float(raw_ts) > 0:
                                    schedule = [{"tickSize": float(raw_ts)}]
                    except Exception:
                        pass
                # 3. Final fallback: use asset-class standard tickSize so trade never crashes or wastes calls
                if not schedule:
                    fb_ts = _get_fallback_tick_size(mapped_symbol, env_name)
                    schedule = [{"tickSize": fb_ts}]
                meta = {"routeId": route_id, "tickSizeSchedule": schedule}
                _ROUTE_CACHE[route_cache_key] = meta
                break
        
        if not route_id:
            print(f"[{env_name}] CRITICAL: No TRADE route found for {mapped_symbol} (ID {inst_id})")
            return None

    order_url = f"{api_url}/trade/accounts/{acc_id}/orders"

    sl_val = None
    tp_val = None

    # Per-asset-class sanity bounds on resolved absolute distance (NOT ticks).
    # These are consistent across brokers because they operate in price units.
    asset_class = _get_asset_class(mapped_symbol)
    max_dist = _MAX_ABSOLUTE_DISTANCE[asset_class]
    if sl and float(sl) > max_dist:
        notify_telegram(f"⚠️ Sanity bound exceeded: {mapped_symbol} sl={sl} max={max_dist}")
        raise ValueError(f"SANITY: sl_distance={sl} exceeds {asset_class} max={max_dist} ticks. Assuming misconfigured offset and aborting to protect account.")
    if tp and float(tp) > max_dist * 2:
        notify_telegram(f"⚠️ Sanity bound exceeded: {mapped_symbol} tp={tp} max={max_dist*2}")
        raise ValueError(
            f"SANITY: tp_distance={tp} exceeds {asset_class} max={max_dist*2} for {mapped_symbol}"
        )

    # TradeLocker REST API requires stopLossType="offset" for both static and trailing stops.
    # The trailing mechanism is activated by passing "trStopOffset" in the payload (handled below).
    if sl_type == "trailing" or sl_type == "offset" or tp_type == "offset":
        schedule = meta.get("tickSizeSchedule") if meta else None
        if not schedule:
            fb_ts = _get_fallback_tick_size(mapped_symbol, env_name)
            schedule = [{"tickSize": fb_ts}]
        
        # Select appropriate tier (default to first tier if single-tier or no price lookup)
        tier = schedule[0] if isinstance(schedule, list) and schedule else {"tickSize": _get_fallback_tick_size(mapped_symbol, env_name)}
        tick_size = float(tier.get("tickSize", _get_fallback_tick_size(mapped_symbol, env_name)))
        
        if sl:
            sl_val = math.floor(float(sl) / tick_size)
            if sl_val <= 0:
                raise ValueError(
                    f"Stop loss offset rounded to {sl_val} ticks "
                    f"(sl_distance={sl}, tickSize={tick_size}) — "
                    f"strategy SL is too tight for this instrument's price granularity"
                )
            # Guard against floating-point rounding artifacts in tick division
            raw_ticks = float(sl) / tick_size
            if abs(raw_ticks - round(raw_ticks)) > 0.01:
                print(f"[{env_name}] [TICK ROUNDING] {mapped_symbol} sl raw={raw_ticks:.6f} -> floored={sl_val}")
        if tp:
            tp_val = math.floor(float(tp) / tick_size)
            if tp_val <= 0:
                raise ValueError(
                    f"Take profit offset rounded to {tp_val} ticks "
                    f"(tp_distance={tp}, tickSize={tick_size}) — "
                    f"strategy TP is too tight for this instrument's price granularity"
                )
                
        print(f"[{env_name}] [ORDER RESOLUTION] {mapped_symbol} sl_pts={sl} tp_pts={tp} tickSize={tick_size} sl_ticks={sl_val} tp_ticks={tp_val}")
    else:
        sl_val = float(sl) if sl else None
        tp_val = float(tp) if tp else None

    payload = {
        "price": 0,
        "qty": float(qty),
        "side": side_tl,
        "type": "market",
        "validity": "IOC",
        "stopLossType": sl_type if sl else None,
        "takeProfitType": tp_type if tp else None,
        "tradableInstrumentId": inst_id if inst_id else mapped_symbol,
        "stopLoss": sl_val,
        "takeProfit": tp_val
    }

    # TradeLocker implements trailing stops by setting stopLossType to "offset"
    # and passing the trail distance in ticks via "trStopOffset".
    if sl_type == "trailing":
        payload["stopLossType"] = "trailingOffset"
        payload["trStopOffset"] = sl_val
        print(f"[{env_name}] [TRAILING STOP] Attached trStopOffset={sl_val} ticks")
    if route_id:
        payload["routeId"] = route_id

    safe_headers = {k: ("***" if k.lower() == 'authorization' else v) for k, v in headers.items()}
    print(f"[{env_name}] OUTBOUND REST: URL={order_url} Headers={json.dumps(safe_headers)} Body={json.dumps(payload)}", flush=True)

    resp = None
    last_err = None
    route_refreshed = False
    for attempt in range(5):
        try:
            _wait_for_order_slot(env_name)
            resp = requests.post(order_url, json=payload, headers=headers, timeout=15)
            if resp.status_code == 401 and attempt == 0:
                print(f"[{env_name}] Order got 401 Unauthorized — refreshing cached token and retrying...", flush=True)
                invalidate_tradelocker_auth_cache(env_name)
                cfg = next((c for c in get_active_configs(verbose=False) if c["name"] == env_name), None)
                if cfg:
                    token, acc_id, acc_num = authenticate_tradelocker(cfg, force_refresh=True)
                    headers["Authorization"] = f"Bearer {token}"
                    headers["accNum"] = str(acc_num)
                    continue
            if resp.status_code == 429:
                _TL_RATE_LIMIT_UNTIL[env_name] = time.time() + 120
                print(f"[{env_name}] Order POST hit {_summarize_http_error(resp)} (attempt {attempt + 1}/5) — backing off...", flush=True)
                if attempt < 4:
                    time.sleep(6 * (attempt + 1))
                    continue
            if resp.status_code >= 500:
                print(f"[{env_name}] Order POST hit transient server error {_summarize_http_error(resp)} (attempt {attempt + 1}/5) — retrying...", flush=True)
                if attempt < 4:
                    time.sleep(2 * (attempt + 1))
                    continue

            # Check if TradeLocker returned HTTP 200 with {"s":"error","errmsg":"..."}
            if resp.ok:
                try:
                    check_json = resp.json()
                except Exception:
                    check_json = {}
                if isinstance(check_json, dict) and check_json.get("s") == "error":
                    errmsg = str(check_json.get("errmsg", ""))
                    err_lower = errmsg.lower()
                    if "route" in err_lower and not route_refreshed:
                        route_refreshed = True
                        print(f"[{env_name}] Stale/forbidden routeId={payload.get('routeId')} detected ('{errmsg}') — refreshing instrument registry and retrying...", flush=True)
                        _ROUTE_CACHE.pop(route_cache_key, None)
                        cfg = next((c for c in get_active_configs(verbose=False) if c["name"] == env_name), None)
                        if cfg:
                            try:
                                fetch_instrument_registry(cfg)
                                fresh_inst = _INSTRUMENT_REGISTRY.get(env_name, {}).get(mapped_symbol) or _INSTRUMENT_REGISTRY.get(env_name, {}).get(mapped_symbol.replace("+", ""))
                                if fresh_inst:
                                    fresh_trade_routes = [r.get("id") for r in fresh_inst.get("routes", []) if r.get("type") == "TRADE" and r.get("id")]
                                    alt_routes = [rid for rid in fresh_trade_routes if rid != payload.get("routeId")]
                                    if alt_routes:
                                        payload["routeId"] = alt_routes[0]
                                        print(f"[{env_name}] Switched to fresh TRADE routeId={payload['routeId']}", flush=True)
                                        continue
                                    elif fresh_trade_routes:
                                        payload["routeId"] = fresh_trade_routes[0]
                                        continue
                            except Exception as re_err:
                                print(f"[{env_name}] Route refresh error: {re_err}", flush=True)
                        # Also try without explicit routeId if the cached routeId was rejected
                        if "routeId" in payload:
                            print(f"[{env_name}] Retrying order without explicit routeId...", flush=True)
                            payload.pop("routeId", None)
                            continue
                    # Daily rollover / session reopen transition ("SL orders are forbidden by trade session status")
                    if ("trade session status" in err_lower or "session" in err_lower) and attempt < 4:
                        wait_s = 15 * (attempt + 1)
                        print(f"[{env_name}] Broker session reopen transition ('{errmsg}') on {mapped_symbol} (attempt {attempt + 1}/5) — waiting {wait_s}s for session to open...", flush=True)
                        time.sleep(wait_s)
                        continue
            break
        except Exception as e:
            last_err = e
            print(f"[{env_name}] Order POST retry {attempt + 1}/4 after network error: {e}", flush=True)
            time.sleep(1.5 * (attempt + 1))

    if resp is None:
        err_msg = f"Order POST timed out after retries: {last_err}"
        print(f"[{env_name}] {err_msg}", flush=True)
        notify_telegram(f"❌ {env_name} order network timeout: {mapped_symbol} {side} {qty}\n{last_err}")
        if trade_id:
            registry_mark_failed(trade_id, env_name, err_msg)
        return None

    if resp.ok:
        print(f"[{env_name}] REST RESPONSE: Status={resp.status_code} Body={resp.text}", flush=True)
        try:
            resp_data = resp.json()
        except Exception:
            resp_data = {}

        if isinstance(resp_data, dict) and resp_data.get("s") == "error":
            errmsg = resp_data.get("errmsg") or resp.text[:200]
            print(f"[{env_name}] REST Order Rejected by Broker: {errmsg}", flush=True)
            notify_telegram(f"❌ {env_name} order rejected: {mapped_symbol} {side} {qty}\n{errmsg}")
            if trade_id:
                registry_mark_failed(trade_id, env_name, f"Broker error: {errmsg}")
            return None

        print(f"[{env_name}] REST Order Success: {resp.text}")

        # TradeLocker returns orderId inside {"s":"ok","d":{"orderId":"..."}}
        broker_order_id = (
            str(resp_data.get("d", {}).get("orderId", "") if isinstance(resp_data.get("d"), dict) else "")
            or str(resp_data.get("orderId", ""))
            or str(resp_data.get("id", ""))
            or str(resp_data.get("data", {}).get("orderId", "") if isinstance(resp_data.get("data"), dict) else "")
        )

        if trade_id:
            registry_mark_filled(trade_id, env_name, broker_order_id or "unknown")

        return broker_order_id or "unknown"
    else:
        short_err = _summarize_http_error(resp)
        print(f"[{env_name}] REST Order Failed: {short_err}", flush=True)
        notify_telegram(f"❌ {env_name} order rejected: {mapped_symbol} {side} {qty}\n{short_err}")
        if trade_id:
            registry_mark_failed(trade_id, env_name, f"Order rejected: {short_err}")
        return None

# ======================================================================
# TRADELOCKER REST — CLOSE A SPECIFIC POSITION
# ======================================================================

def fetch_tl_positions(token, acc_id, acc_num, api_url, env_name):
    """
    Fetches all open positions from TradeLocker for a given account.
    Returns a list of position dicts.
    """
    pos_url = f"{api_url}/trade/accounts/{acc_id}/positions"
    headers = {
        "Authorization": f"Bearer {token}",
        "accNum": str(acc_num)
    }
    resp = requests.get(pos_url, headers=headers, timeout=10)
    if resp.ok:
        data = resp.json()
        # TradeLocker wraps positions in different keys depending on version
        positions = (data.get("positions")
                     or data.get("data", {}).get("positions")
                     or [])
        print(f"[{env_name}] Fetched {len(positions)} open positions")
        return positions
    else:
        print(f"[{env_name}] Failed to fetch positions: {resp.text}")
        return []

def close_tl_position(token, acc_id, acc_num, api_url, env_name, position_id, qty):
    """
    Closes a specific position by its TradeLocker position ID.
    Uses the /positions/{id} DELETE or close endpoint.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "accNum": str(acc_num)
    }

    # TradeLocker close position endpoint
    close_url = f"{api_url}/trade/accounts/{acc_id}/positions/{position_id}"
    payload = {"qty": float(qty)}

    print(f"[{env_name}] Closing position {position_id} qty={qty}")
    resp = requests.delete(close_url, json=payload, headers=headers, timeout=10)

    if resp.ok:
        print(f"[{env_name}] Position {position_id} closed successfully: {resp.text}")
        return True
    else:
        print(f"[{env_name}] Failed to close position {position_id}: {resp.text}")
        return False

def find_tl_position_by_order(positions, broker_order_id, symbol, side):
    """
    Tries to match a TradeLocker position to our registry entry.
    Matching priority:
      1. By broker_order_id if TradeLocker exposes it on the position
      2. By symbol + side (FIFO — oldest first)
    """
    mapped_symbol = SYMBOL_MAP.get(symbol.upper(), symbol.upper())
    side_tl = "buy" if side.lower() in ("buy", "long") else "sell"

    # Priority 1: exact order ID match
    if broker_order_id and broker_order_id != "unknown":
        for pos in positions:
            if str(pos.get("orderId", "")) == str(broker_order_id):
                return pos

    # Priority 2: symbol + side match (take oldest by creation time)
    candidates = []
    for pos in positions:
        raw_pos_symbol = pos.get("symbol", "").replace(".HKT", "").upper()
        pos_symbol = SYMBOL_MAP.get(raw_pos_symbol, raw_pos_symbol)
        pos_side = pos.get("side", "").lower()
        if pos_symbol == mapped_symbol and pos_side == side_tl:
            candidates.append(pos)

    if candidates:
        # Sort by open time ascending (oldest first = FIFO)
        candidates.sort(key=lambda p: p.get("openTime", p.get("createdAt", "")))
        print(f"[Registry] Matched position by symbol+side FIFO for {mapped_symbol} {side_tl}")
        return candidates[0]

    return None

def close_tradelocker_trade(config, trade_id, entry, dispatch):
    """
    Main close logic for a single TradeLocker trade dispatch.
    """
    try:
        token, acc_id, acc_num = authenticate_tradelocker(config)
        positions = fetch_tl_positions(token, acc_id, acc_num, config["api_url"], config["name"])

        if not positions:
            print(f"[{config['name']}] No open positions found — nothing to close for {trade_id}")
            return False

        # Determine the matching side (we're closing, so look for the open side)
        open_side = entry["side"]  # "buy" or "sell"
        symbol = entry["symbol"]
        broker_order_id = dispatch.get("broker_order_id")
        qty = entry["qty"]

        position = find_tl_position_by_order(positions, broker_order_id, symbol, open_side)

        if not position:
            print(f"[{config['name']}] Could not find matching position for trade {trade_id} "
                  f"({symbol} {open_side}). It may already be closed.")
            registry_mark_closed(trade_id, config["name"])
            return False

        position_id = position.get("id") or position.get("positionId")
        pos_qty = float(position.get("qty", qty))

        success = close_tl_position(token, acc_id, acc_num, config["api_url"],
                                     config["name"], position_id, pos_qty)
        if success:
            registry_mark_closed(trade_id, config["name"])

        return success

    except Exception as e:
        print(f"[{config['name']}] close_tradelocker_trade error: {e}")
        notify_telegram(f"⚠️ Close failed: {trade_id} ({entry['symbol']} {entry['side']})")
        return False

# ======================================================================
# HANKO WEBSOCKET — OPEN A TRADE (unchanged, kept for future use)
# ======================================================================

async def execute_trade_ws(token, acc_id, symbol, side, qty, wss_url, env_name, sl=0, tp=0):
    side_lower = side.lower()
    side_int = 1 if side_lower in ("buy", "long") else 2
    base_symbol = symbol.upper().replace(".HKT", "")
    mapped_symbol = SYMBOL_MAP.get(base_symbol, base_symbol)
    formatted_symbol = f"{mapped_symbol}.HKT"

    try:
        async with websockets.connect(wss_url) as websocket:
            auth_msg = {"auth": token, "defaults": [formatted_symbol], "rawFeed": True}
            await websocket.send(json.dumps(auth_msg))
            await asyncio.sleep(0.5)

            order_msg = {
                "placeOrder": {
                    "symbol": formatted_symbol,
                    "quantity": float(qty),
                    "side": side_int,
                    "stop": float(sl) if sl else 0,
                    "limit": float(tp) if tp else 0,
                    "trail": 0,
                    "commentary": "Wise Steward Webhook",
                    "tempOrderId": int(time.time() * 1000),
                    "account_id": int(acc_id)
                }
            }
            print(f"[{env_name}] WS Payload Dispatch: {json.dumps(order_msg['placeOrder'])}")
            await websocket.send(json.dumps(order_msg))

            try:
                import zlib, base64
                def decode_hanko(msg):
                    try:
                        if isinstance(msg, bytes):
                            if len(msg) > 2 and msg[0] == 0x78 and msg[1] == 0x9c:
                                try: return zlib.decompress(msg).decode('utf-8')
                                except: pass
                        if isinstance(msg, str):
                            if not msg.startswith("eJ"): return msg
                            try:
                                msg_bytes = base64.b64decode(msg)
                                return zlib.decompress(msg_bytes).decode('utf-8')
                            except: return msg
                        if isinstance(msg, bytes):
                            try: return zlib.decompress(msg).decode('utf-8')
                            except: pass
                        return str(msg)
                    except: return str(msg)

                end_time = time.time() + 5.0
                while time.time() < end_time:
                    try:
                        resp = await asyncio.wait_for(websocket.recv(), timeout=1.0)
                        decoded = decode_hanko(resp)
                        if "{" in decoded:
                            try:
                                data = json.loads(decoded)
                                if "stat" in str(data) or "tempOrderId" in str(data):
                                    print(f"[{env_name}] WS ORDER RESP: {decoded}")
                                    break
                            except: pass
                        if "error" in decoded.lower() or "NOK" in decoded:
                            print(f"[{env_name}] WS STATUS: {decoded}")
                            if "tempOrderId" in decoded: break
                    except asyncio.TimeoutError: continue
            except Exception as e:
                print(f"[{env_name}] WS Wait Error: {e}")

            return True
    except Exception as e:
        print(f"[{env_name}] WebSocket Error: {e}")
        return False

# ======================================================================
# MULTI-BROKER OPEN — WITH TRADE ID
# ======================================================================

async def place_multi_orders_async(active_configs, symbol, side, qty,
                                    sl=0, tp=0, trade_id=None, signal="", sl_type="offset", tp_type="offset"):
    tasks = []
    for config in active_configs:
        config_qty = float(os.environ.get("DEFAULT_LOT_SIZE", 0.01))
        if "env_vars" in config:
            sym_qty = float(config["env_vars"].get(f"LOT_SIZE_{symbol}", 0.0))
            if sym_qty > 0:
                config_qty = sym_qty
            else:
                base_qty = float(config["env_vars"].get("BASE_LOT_SIZE", 0.01))
                if base_qty > 0 and str(os.environ.get("USE_ENV_BASE_LOT_SIZE", "false")).lower() == "true":
                    config_qty = base_qty
                elif 0 < qty < 1.0:
                    config_qty = qty
        elif 0 < qty < 1.0:
            config_qty = qty

        if trade_id:
            registry_add_pending(trade_id, symbol, side, config_qty, signal, config["name"])
            
        if config_qty <= 0:
            print(f"[{config['name']}] Skipping trade: resolved lot size is {config_qty}")
            if trade_id:
                registry_mark_filled(trade_id, config["name"], broker_id="skipped")
            continue
            
        try:
            if config["type"] == "hankotrade":
                token, acc_id = authenticate_hankotrade(config)
                task = asyncio.create_task(
                    execute_trade_ws(token, acc_id, symbol, side, config_qty,
                                     config["ws_url"], config["name"], sl, tp)
                )
                tasks.append({"env": config["name"], "task": task,
                               "type": "hankotrade", "trade_id": trade_id})
            else:
                token, acc_id, acc_num = authenticate_tradelocker(config)
                task = asyncio.create_task(
                    execute_trade_rest(token, acc_id, acc_num, symbol, side, config_qty,
                                       config["api_url"], config["name"],
                                       sl, tp, trade_id, sl_type, tp_type)
                )
                tasks.append({"env": config["name"], "task": task,
                               "type": "tradelocker", "trade_id": trade_id})
        except Exception as e:
            print(f"[{config['name']}] Multi-Routing Fail: {e}")
            notify_telegram(f"❌ {config['name']} multi-routing fail: {e}")
            if trade_id:
                registry_mark_failed(trade_id, config["name"], f"Setup error: {e}")

    results = {}
    for t in tasks:
        try:
            result = await t["task"]
            success = bool(result)
            results[t["env"]] = success

            # For Hanko (no order ID returned), mark filled or failed
            if t["type"] == "hankotrade" and t["trade_id"]:
                if success:
                    registry_mark_filled(t["trade_id"], t["env"], "hanko_ws")
                else:
                    registry_mark_failed(t["trade_id"], t["env"], "WebSocket execute failed")

            status = "SUCCESS" if success else "FAILED"
            print(f"[{t['env']}] Global Routing Result: {status}")
        except Exception as e:
            print(f"[{t['env']}] Task Error: {e}")
            if t.get("trade_id"):
                registry_mark_failed(t["trade_id"], t["env"], f"Task Exception: {e}")
            results[t["env"]] = False

    return results

def place_market_orders_sync(active_configs, symbol, side, qty,
                              sl=0, tp=0, trade_id=None, signal="", sl_type="offset", tp_type="offset"):
    try:
        def run_in_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(
                place_multi_orders_async(active_configs, symbol, side, qty,
                                          sl, tp, trade_id, signal, sl_type, tp_type)
            )
            loop.close()
        thread = threading.Thread(target=run_in_loop)
        thread.daemon = True
        thread.start()
        return "Dispatched to background thread"
    except Exception as e:
        print(f"Failed to dispatch thread: {e}")
        return "Dispatch Error"

# ======================================================================
# CLOSE A SPECIFIC TRADE — TRADELOCKER ONLY
# ======================================================================

def close_specific_trade(active_configs, trade_id):
    """
    Looks up a trade_id in the registry and closes all matching open dispatches.
    Returns True if at least one broker closed successfully.
    """
    entry = registry_get(trade_id)
    if not entry:
        print(f"[Registry] trade_id '{trade_id}' not found in registry")
        return False

    dispatches = entry.get("dispatches", {})
    if not dispatches:
        print(f"[Registry] trade_id '{trade_id}' has no dispatches")
        return False

    success = False
    
    for env_name, dispatch in dispatches.items():
        if dispatch.get("status") != "open":
            continue
            
        matching_config = next((c for c in active_configs if c["name"] == env_name), None)
        if not matching_config:
            print(f"[Registry] Skipping close for {trade_id} on {env_name}: config not active")
            continue

        if matching_config["type"] == "tradelocker":
            print(f"[Registry] Closing TL trade {trade_id} on {env_name}")
            if close_tradelocker_trade(matching_config, trade_id, entry, dispatch):
                success = True
        else:
            # Hanko fallback: net out with opposite order
            print(f"[Registry] Hanko fallback net-close for {trade_id} on {env_name}")
            close_side = "sell" if entry["side"] == "buy" else "buy"
            place_market_orders_sync([matching_config], entry["symbol"],
                                      close_side, entry["qty"], 0, 0)
            registry_mark_closed(trade_id, env_name)
            success = True

    return success

def close_by_symbol_side_fifo(active_configs, symbol, action):
    """
    Fallback when no trade_id is provided.
    Closes the oldest open position matching symbol + side (FIFO).
    Only operates on TradeLocker configs.
    """
    open_side = "buy" if action == "close_long" else "sell"
    mapped_symbol = SYMBOL_MAP.get(symbol.upper(), symbol.upper())

    tl_configs = get_tradelocker_configs_only(active_configs)
    if not tl_configs:
        print("[Close FIFO] No active TradeLocker configs found")
        return False

    matches = registry_get_open(mapped_symbol, open_side)
    if not matches:
        print(f"[Close FIFO] No open registry entries for {mapped_symbol} {open_side} — "
              "attempting raw position close on broker")
        # No registry entry — try to close oldest broker position directly
        for config in tl_configs:
            try:
                token, acc_id, acc_num = authenticate_tradelocker(config)
                positions = fetch_tl_positions(token, acc_id, acc_num, config["api_url"], config["name"])
                position = find_tl_position_by_order(positions, None, mapped_symbol, open_side)
                if position:
                    pos_id = position.get("id") or position.get("positionId")
                    pos_qty = float(position.get("qty", 0.01))
                    return close_tl_position(token, acc_id, acc_num, config["api_url"],
                                              config["name"], pos_id, pos_qty)
            except Exception as e:
                print(f"[{config['name']}] Raw close error: {e}")
        return False

    # Close the oldest open match
    trade_id, env_name, dispatch = matches[0]
    print(f"[Close FIFO] Closing oldest open trade {trade_id} for {mapped_symbol} {open_side} on {env_name}")
    return close_specific_trade(active_configs, trade_id)

# ======================================================================
# UTILITY & RED FOLDER NEWS LOCKOUT
# ======================================================================

_news_cache = {
    "events": [],
    "last_fetched": 0.0,
    "last_utc_date": "",
}
_ff_news_cache = {
    "events": [],
    "last_fetched": 0.0,
}
_myfxbook_news_cache = {
    "events": [],
    "last_fetched": 0.0,
    "last_utc_date": "",
}
_news_cache_lock = threading.Lock()
_last_news_alert_ts = 0.0

FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MYFXBOOK_CALENDAR_URL = "https://www.myfxbook.com/rss/forex-economic-calendar-events"
FF_CACHE_TTL_SECONDS = 14400
MYFXBOOK_CACHE_TTL_SECONDS = 3600
NEWS_ERROR_BACKOFF_SECONDS = 900

_MYFXBOOK_COUNTRY_TO_CURRENCY = {
    "united-states": "USD",
    "united-kingdom": "GBP",
    "japan": "JPY",
    "switzerland": "CHF",
    "canada": "CAD",
    "australia": "AUD",
    "new-zealand": "NZD",
    "china": "CNY",
    "hong-kong": "HKD",
    "sweden": "SEK",
    "norway": "NOK",
    "denmark": "DKK",
    "mexico": "MXN",
    "south-africa": "ZAR",
    "singapore": "SGD",
    "south-korea": "KRW",
    "india": "INR",
    "brazil": "BRL",
    "turkey": "TRY",
    "poland": "PLN",
    "czech-republic": "CZK",
    "hungary": "HUF",
    "euro-area": "EUR",
    "germany": "EUR",
    "france": "EUR",
    "italy": "EUR",
    "spain": "EUR",
    "netherlands": "EUR",
    "belgium": "EUR",
    "austria": "EUR",
    "ireland": "EUR",
    "portugal": "EUR",
    "finland": "EUR",
    "greece": "EUR",
    "slovakia": "EUR",
    "slovenia": "EUR",
    "estonia": "EUR",
    "latvia": "EUR",
    "lithuania": "EUR",
    "cyprus": "EUR",
    "malta": "EUR",
    "croatia": "EUR",
    "luxembourg": "EUR",
}


def _is_all_currency_news_lockout_enabled():
    return os.environ.get("NEWS_LOCKOUT_ALL_CURRENCIES", "true").strip().lower() == "true"


def _get_relevant_currencies(symbol: str):
    sym = SYMBOL_MAP.get(symbol.upper(), symbol.upper())
    currencies = {"USD"}  # Default USD for US30, NAS100, SPX, XAUUSD, BTCUSD, etc.
    for ccy in ("EUR", "GBP", "JPY", "CAD", "AUD", "NZD", "CHF", "CNY", "HKD"):
        if ccy in sym:
            currencies.add(ccy)
    return currencies


def _myfxbook_country_code(link: str, title: str) -> str:
    """Maps a Myfxbook event link/title to its ISO currency code."""
    slug = ""
    if "/forex-economic-calendar/" in link:
        slug = link.split("/forex-economic-calendar/", 1)[1].split("/", 1)[0].strip().lower()
    if slug in _MYFXBOOK_COUNTRY_TO_CURRENCY:
        return _MYFXBOOK_COUNTRY_TO_CURRENCY[slug]

    title_lower = title.strip().lower()
    for country_slug, ccy in _MYFXBOOK_COUNTRY_TO_CURRENCY.items():
        if title_lower.startswith(country_slug.replace("-", " ")):
            return ccy

    return slug.upper() if slug else "ALL"


def _parse_myfxbook_rss(xml_text: str) -> list:
    """Parses Myfxbook economic calendar RSS XML and returns High-Impact events."""
    root = ET.fromstring(xml_text)
    high_events = []
    for item in root.findall(".//item"):
        desc = (item.findtext("description") or "").lower()
        if "sprite-high-impact" not in desc:
            continue
        pub_str = (item.findtext("pubDate") or "").strip()
        if not pub_str:
            continue
        try:
            dt = parsedate_to_datetime(pub_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_utc = dt.astimezone(timezone.utc)
        except Exception:
            continue

        title = (item.findtext("title") or "Red Folder News").strip()
        link = (item.findtext("link") or "").strip()
        high_events.append({
            "title": title,
            "country": _myfxbook_country_code(link, title),
            "timestamp": dt_utc.timestamp(),
            "date_iso": dt_utc.isoformat(),
            "source": "myfxbook",
        })
    return high_events


def _fetch_myfxbook_events(now_ts: float, now_utc_date: str, force: bool = False) -> list:
    """Fetches and caches today's High-Impact events from Myfxbook RSS."""
    with _news_cache_lock:
        if (
            not force
            and _myfxbook_news_cache["last_fetched"] > 0
            and _myfxbook_news_cache["last_utc_date"] == now_utc_date
            and (now_ts - _myfxbook_news_cache["last_fetched"]) < MYFXBOOK_CACHE_TTL_SECONDS
        ):
            return list(_myfxbook_news_cache["events"])

    try:
        resp = requests.get(
            MYFXBOOK_CALENDAR_URL,
            headers={"User-Agent": "WiseStewardBot/1.0"},
            timeout=10,
        )
        if resp.ok:
            high_events = _parse_myfxbook_rss(resp.text)
            with _news_cache_lock:
                _myfxbook_news_cache["events"] = high_events
                _myfxbook_news_cache["last_fetched"] = now_ts
                _myfxbook_news_cache["last_utc_date"] = now_utc_date
            print(f"[NewsLockout] Cached {len(high_events)} Red Folder (High-Impact) events from Myfxbook.")
            return high_events
        with _news_cache_lock:
            _myfxbook_news_cache["last_fetched"] = now_ts - MYFXBOOK_CACHE_TTL_SECONDS + NEWS_ERROR_BACKOFF_SECONDS
            _myfxbook_news_cache["last_utc_date"] = now_utc_date
        print(f"[NewsLockout] Myfxbook fetch returned status {resp.status_code} (backing off 15m, using cached events)")
    except Exception as e:
        with _news_cache_lock:
            _myfxbook_news_cache["last_fetched"] = now_ts - MYFXBOOK_CACHE_TTL_SECONDS + NEWS_ERROR_BACKOFF_SECONDS
            _myfxbook_news_cache["last_utc_date"] = now_utc_date
        print(f"[NewsLockout] Myfxbook fetch/parse error (backing off 15m, using cached events): {e}")

    with _news_cache_lock:
        return list(_myfxbook_news_cache["events"])


def _fetch_forexfactory_events(now_ts: float, force: bool = False) -> list:
    """Fetches and caches this week's High-Impact events from ForexFactory JSON."""
    with _news_cache_lock:
        if (
            not force
            and _ff_news_cache["last_fetched"] > 0
            and (now_ts - _ff_news_cache["last_fetched"]) < FF_CACHE_TTL_SECONDS
        ):
            return list(_ff_news_cache["events"])

    try:
        resp = requests.get(
            FF_CALENDAR_URL,
            headers={"User-Agent": "WiseStewardBot/1.0"},
            timeout=6,
        )
        if resp.ok:
            raw_events = resp.json()
            high_events = []
            for ev in raw_events:
                if str(ev.get("impact", "")).strip().lower() != "high":
                    continue
                date_str = ev.get("date")
                if not date_str:
                    continue
                try:
                    dt = datetime.fromisoformat(date_str)
                    high_events.append({
                        "title": ev.get("title", "Red Folder News"),
                        "country": str(ev.get("country", "USD")).upper().strip(),
                        "timestamp": dt.timestamp(),
                        "date_iso": date_str,
                        "source": "forexfactory",
                    })
                except Exception:
                    continue
            with _news_cache_lock:
                _ff_news_cache["events"] = high_events
                _ff_news_cache["last_fetched"] = now_ts
            print(f"[NewsLockout] Cached {len(high_events)} Red Folder (High-Impact) events from ForexFactory.")
            return high_events
        with _news_cache_lock:
            _ff_news_cache["last_fetched"] = now_ts - FF_CACHE_TTL_SECONDS + NEWS_ERROR_BACKOFF_SECONDS
        print(f"[NewsLockout] ForexFactory fetch returned status {resp.status_code} (backing off 15m, using cached events)")
    except Exception as e:
        with _news_cache_lock:
            _ff_news_cache["last_fetched"] = now_ts - FF_CACHE_TTL_SECONDS + NEWS_ERROR_BACKOFF_SECONDS
        print(f"[NewsLockout] ForexFactory fetch error (backing off 15m, using cached events): {e}")

    with _news_cache_lock:
        return list(_ff_news_cache["events"])


def _merge_news_events(myfxbook_events: list, ff_events: list) -> list:
    """Merges Myfxbook and ForexFactory events, prioritizing Myfxbook and deduplicating."""
    merged = []
    seen = set()
    for ev in list(myfxbook_events) + list(ff_events):
        key = (int(ev["timestamp"]), ev["country"], ev["title"].strip().lower())
        if key in seen:
            continue
        seen.add(key)
        merged.append(ev)
    merged.sort(key=lambda ev: (ev["timestamp"], 0 if ev.get("source") == "myfxbook" else 1))
    return merged


def refresh_news_calendar(force: bool = False):
    """
    Fetches High-Impact (Red Folder) events from both Myfxbook RSS (1h TTL + UTC-day
    rollover) and ForexFactory JSON (4h TTL), merging them into _news_cache.
    """
    now_ts = time.time()
    now_utc_date = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    with _news_cache_lock:
        cached_date = _news_cache.get("last_utc_date", "")
        same_utc_day = (not cached_date) or (cached_date == now_utc_date)
        if (
            not force
            and _news_cache["events"]
            and same_utc_day
            and (now_ts - _news_cache["last_fetched"]) < MYFXBOOK_CACHE_TTL_SECONDS
        ):
            return list(_news_cache["events"])

    myfxbook_events = _fetch_myfxbook_events(now_ts, now_utc_date, force=force)
    ff_events = _fetch_forexfactory_events(now_ts, force=force)
    merged = _merge_news_events(myfxbook_events, ff_events)

    with _news_cache_lock:
        _news_cache["events"] = merged
        _news_cache["last_fetched"] = now_ts
        _news_cache["last_utc_date"] = now_utc_date
        return list(_news_cache["events"])


def _check_manual_news_windows(now_ts: float, buffer_minutes: float):
    """
    Parses optional manual lockout entries from NEWS_LOCKOUT_WINDOWS (in America/New_York time).
    Supported comma-separated formats:
      - '2026-10-28 14:00'           (specific date & time, ±buffer_minutes)
      - '2026-10-28 13:55-14:35'     (specific date & explicit start-end range)
      - 'WED 14:00' or 'THU 08:30'   (day of week & time, ±buffer_minutes)
      - 'WED 13:55-14:35'            (day of week & explicit range)
      - '08:30'                      (daily recurring time, ±buffer_minutes)
    """
    raw_windows = os.environ.get("NEWS_LOCKOUT_WINDOWS", "").strip()
    if not raw_windows:
        for cfg in get_active_configs(verbose=False):
            w = cfg.get("env_vars", {}).get("NEWS_LOCKOUT_WINDOWS", "").strip()
            if w:
                raw_windows = w
                break
    if not raw_windows:
        return False, None

    try:
        from zoneinfo import ZoneInfo
        ny_tz = ZoneInfo("America/New_York")
    except Exception:
        from datetime import timezone, timedelta
        ny_tz = timezone(timedelta(hours=-4))

    now_ny = datetime.fromtimestamp(now_ts, tz=ny_tz)
    weekday_map = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}
    buffer_sec = buffer_minutes * 60.0

    for entry in raw_windows.split(","):
        token = entry.strip()
        if not token:
            continue
        try:
            parts = token.split()
            target_date = now_ny.date()
            time_part = parts[-1]

            if len(parts) == 2:
                prefix = parts[0].upper()
                if prefix in weekday_map:
                    if now_ny.weekday() != weekday_map[prefix]:
                        continue
                else:
                    target_date = datetime.strptime(parts[0], "%Y-%m-%d").date()
                    if target_date != now_ny.date():
                        continue

            if "-" in time_part:
                start_str, end_str = time_part.split("-", 1)
                sh, sm = [int(x) for x in start_str.split(":")]
                eh, em = [int(x) for x in end_str.split(":")]
                start_dt = datetime(target_date.year, target_date.month, target_date.day, sh, sm, tzinfo=ny_tz)
                end_dt = datetime(target_date.year, target_date.month, target_date.day, eh, em, tzinfo=ny_tz)
                if start_dt.timestamp() <= now_ts <= end_dt.timestamp():
                    return True, f"Manual News Lockout ({token} ET)"
            else:
                hh, mm = [int(x) for x in time_part.split(":")]
                ev_dt = datetime(target_date.year, target_date.month, target_date.day, hh, mm, tzinfo=ny_tz)
                diff = abs(now_ts - ev_dt.timestamp())
                if diff <= buffer_sec:
                    return True, f"Manual News Lockout ({token} ET ±{int(buffer_minutes)}m)"
        except Exception as e:
            print(f"[NewsLockout] Could not parse manual window '{token}': {e}")

    return False, None


def is_news_lockout_active(symbol: str = "US30", now_ts: float = None):
    """
    Returns (is_locked: bool, reason: str or None).
    Checks both:
      1. Manual day/time entries in NEWS_LOCKOUT_WINDOWS
      2. Automatic ForexFactory High-Impact (Red Folder) calendar events
    Default window: 5 minutes before to 5 minutes after the event.
    """
    if os.environ.get("DISABLE_NEWS_LOCKOUT", "false").strip().lower() == "true":
        return False, None

    if now_ts is None:
        now_ts = time.time()

    try:
        buffer_minutes = float(os.environ.get("NEWS_BUFFER_MINUTES", "5"))
    except Exception:
        buffer_minutes = 5.0
    buffer_sec = buffer_minutes * 60.0

    # 1. Check manual day/time lockout windows
    manual_locked, manual_reason = _check_manual_news_windows(now_ts, buffer_minutes)
    if manual_locked:
        return True, manual_reason

    # 2. Check automatic Red Folder calendar events
    all_ccys = _is_all_currency_news_lockout_enabled()
    relevant_ccys = None if all_ccys else _get_relevant_currencies(symbol)
    events = refresh_news_calendar(force=False)
    for ev in events:
        if relevant_ccys is not None and ev["country"] not in relevant_ccys:
            continue
        ev_ts = ev["timestamp"]
        if (ev_ts - buffer_sec) <= now_ts <= (ev_ts + buffer_sec):
            mins_Away = (ev_ts - now_ts) / 60.0
            timing_str = f"in {mins_Away:.1f}m" if mins_Away >= 0 else f"{abs(mins_Away):.1f}m ago"
            reason = f"Red Folder News Lockout: [{ev['country']}] {ev['title']} ({timing_str}, ±{int(buffer_minutes)}m window)"
            return True, reason

    return False, None


def is_sabbath_mode_active():
    """
    Sabbath Mode blocks new entries from Friday 4:00 PM ET (16:00 America/New_York)
    through Sunday 5:00 PM ET (17:00 America/New_York).
    Always evaluated in America/New_York time regardless of server (Render UTC) clock.
    """
    try:
        from zoneinfo import ZoneInfo
        ny_tz = ZoneInfo("America/New_York")
    except Exception:
        from datetime import timezone, timedelta
        ny_tz = timezone(timedelta(hours=-5))
    now = datetime.now(tz=ny_tz)
    if now.weekday() == 4 and now.hour >= 16: return True
    if now.weekday() == 5: return True
    if now.weekday() == 6 and now.hour < 17: return True
    return False

def is_daily_rollover_break(symbol, now_ny=None):
    """
    Returns True if the instrument is currently inside the daily CME / broker
    settlement break (16:59 to 18:00 America/New_York, Mon-Thu).
    """
    if _get_asset_class(symbol) not in ("index", "gold"):
        return False
    if now_ny is None:
        try:
            from zoneinfo import ZoneInfo
            ny_tz = ZoneInfo("America/New_York")
        except Exception:
            from datetime import timezone, timedelta
            ny_tz = timezone(timedelta(hours=-5))
        now_ny = datetime.now(tz=ny_tz)
    # Daily settlement break occurs Mon-Thu from 4:59 PM ET to 6:00 PM ET
    if now_ny.weekday() in (0, 1, 2, 3):
        if (now_ny.hour == 16 and now_ny.minute == 59) or now_ny.hour == 17:
            return True
    return False

def _get_allowed_trading_days(sym):
    default_days = "Tue,Wed,Thu,Fri" if sym == "US30" else "Mon,Tue,Wed,Thu,Fri"
    days_str = os.environ.get(f"ALLOWED_TRADING_DAYS_{sym}")
    if days_str is None:
        days_str = os.environ.get("ALLOWED_TRADING_DAYS", default_days)
    return days_str

def _get_allowed_sessions(sym, raw_symbol):
    default_sessions = "London-NY" if sym == "US30" else "Asian,London,New York"
    sessions_str = os.environ.get(f"SESSIONS_{sym}")
    if sessions_str is None and raw_symbol != sym:
        sessions_str = os.environ.get(f"SESSIONS_{raw_symbol}")
    if sessions_str is None:
        sessions_str = default_sessions
    return sessions_str

def is_session_active(symbol, now_utc=None):
    from datetime import timezone, timedelta
    raw_symbol = symbol.upper()
    sym = SYMBOL_MAP.get(raw_symbol, raw_symbol)

    if now_utc is None:
        now_utc = datetime.now(tz=timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    try:
        from zoneinfo import ZoneInfo
        ny_tz = ZoneInfo("America/New_York")
    except Exception:
        ny_tz = timezone(timedelta(hours=-5))
    now_ny = now_utc.astimezone(ny_tz)

    if is_daily_rollover_break(sym, now_ny=now_ny):
        print(f"[Session] {sym} is in daily CME rollover break (5:00 PM - 6:00 PM ET) — skipping entry.")
        return False

    day_map = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
    allowed_days_str = _get_allowed_trading_days(sym)
    if allowed_days_str.strip():
        allowed_days = set()
        for part in allowed_days_str.split(","):
            key = part.strip().lower()[:3]
            if key in day_map:
                allowed_days.add(day_map[key])
        if allowed_days and now_ny.weekday() not in allowed_days:
            print(f"[Session] {sym} blocked on {now_ny.strftime('%a')} ET (allowed days: {allowed_days_str}).")
            return False

    allowed_sessions_str = _get_allowed_sessions(sym, raw_symbol)
    if not allowed_sessions_str.strip():
        return True
    allowed_sessions = [s.strip().lower() for s in allowed_sessions_str.split(",") if s.strip()]
    hour = now_utc.hour
    is_asian     = (22 <= hour or hour < 8)
    is_london    = (7 <= hour < 16)
    is_new_york  = (13 <= hour < 22)
    is_london_ny = (13 <= hour < 16)
    if "asian" in allowed_sessions and is_asian:
        return True
    if "london" in allowed_sessions and is_london:
        return True
    if "new york" in allowed_sessions and is_new_york:
        return True
    if any(s in allowed_sessions for s in ("london-ny", "london-ny overlap", "overlap")) and is_london_ny:
        return True
    print(f"[Session] {sym} outside allowed session(s) [{allowed_sessions_str}] at {now_utc.strftime('%H:%M')} UTC.")
    return False

def generate_trade_id(signal, symbol, timeframe=""):
    """
    Generates a unique trade ID using signal name, symbol, and timestamp.
    Example: WS_elephant_buy_EURUSD_3_1745123456789
    """
    ts = int(time.time() * 1000)
    parts = [p for p in ["WS", signal, symbol, timeframe, str(ts)] if p]
    return "_".join(parts)

# ======================================================================
# FLASK ROUTES
# ======================================================================

@app.route("/toggle", methods=["POST"])
def toggle_account():
    # Webhook Authentication
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        print("[Auth] CRITICAL: WEBHOOK_SECRET not configured")
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        print("[Auth] Rejected unauthenticated /toggle request")
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json
    env_name = data.get("env_name")
    is_active = data.get("active")
    valid_envs = [".env.hankodemo", ".env.hankolive", ".env.crucialdemo",
                  ".env.cruciallive", ".env.atlasdemo", ".env.atlasdemo2", ".env.atlasdemo3", ".env.forexcom",
                  ".env.e8demo", ".env.e8live", ".env.e8markets", ".env.e8markets2", ".env.e8tradelocker"]
    if env_name and env_name in valid_envs:
        toggle_path = os.path.join(script_dir, "toggles.json")
        toggles = {}
        if os.path.exists(toggle_path):
            try:
                with open(toggle_path, "r") as f:
                    toggles = json.load(f)
            except Exception: pass
        toggles[env_name] = bool(is_active)
        with open(toggle_path, "w") as f:
            json.dump(toggles, f)
        return jsonify({"status": "success",
                        "message": f"{env_name} set to {is_active}"})
    return jsonify({"status": "error", "message": "Invalid environment file"}), 400

@app.route("/test-notification", methods=["GET", "POST"])
def test_notification():
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        return jsonify({"error": "Unauthorized"}), 401
    
    notify_telegram("Test alert from /test-notification")
    return jsonify({"status": "success", "message": "Telegram notification triggered."})

@app.route("/registry", methods=["GET"])
def view_registry():
    """Debug endpoint — returns the full trade registry."""
    # Webhook Authentication
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        print("[Auth] CRITICAL: WEBHOOK_SECRET not configured")
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        print("[Auth] Rejected unauthenticated /registry request")
        return jsonify({"error": "Unauthorized"}), 401

    trade_id_filter = request.args.get("trade_id")
    reg = _load_registry()
    if trade_id_filter:
        reg = {k: v for k, v in reg.items() if k == trade_id_filter}
    return jsonify(reg), 200

@app.route("/guardrails", methods=["GET"])
def view_guardrails():
    """Returns live status of the Red Folder News Lockout (±5m) and 1% Daily Equity Loss Stop-Trading guardrails."""
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        return jsonify({"error": "Unauthorized"}), 401

    symbol = request.args.get("symbol", "US30").upper()
    news_locked, news_reason = is_news_lockout_active(symbol)
    now_ts = time.time()
    events = refresh_news_calendar(force=False)
    all_ccys = _is_all_currency_news_lockout_enabled()
    relevant_ccys = None if all_ccys else _get_relevant_currencies(symbol)
    upcoming = [
        ev for ev in events
        if (relevant_ccys is None or ev["country"] in relevant_ccys) and ev["timestamp"] >= (now_ts - 3600)
    ]
    upcoming.sort(key=lambda x: x["timestamp"])

    sym_norm = SYMBOL_MAP.get(symbol, symbol)
    return jsonify({
        "symbol": symbol,
        "session_schedule": {
            "symbol": sym_norm,
            "allowed_days": _get_allowed_trading_days(sym_norm),
            "allowed_sessions": _get_allowed_sessions(sym_norm, symbol),
            "active_now": is_session_active(symbol),
        },
        "news_lockout": {
            "active": news_locked,
            "reason": news_reason,
            "sources": ["myfxbook", "forexfactory"],
            "all_currencies": all_ccys,
            "buffer_minutes": float(os.environ.get("NEWS_BUFFER_MINUTES", "5")),
            "manual_windows": os.environ.get("NEWS_LOCKOUT_WINDOWS", ""),
            "upcoming_red_folder_events": upcoming[:15],
        },
        "daily_loss_kill_switch": kill_switch_state,
    }), 200

@app.route("/reset-kill-switch", methods=["GET", "POST"])
def reset_kill_switch():
    """Manually resets the 1% Daily Loss Kill Switch and re-anchors the baseline to current live equity."""
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        return jsonify({"error": "Unauthorized"}), 401

    now_ts = time.time()
    reset_envs = []
    with _kill_switch_lock:
        for env_name, state in list(kill_switch_state.items()):
            cur_equity = state.get("equity") or state.get("baseline")
            cur_balance = state.get("balance") or cur_equity
            if cur_equity:
                set_start_of_day_baseline(env_name, cur_equity, now_ts)
            if cur_balance:
                set_utc_day_baseline(env_name, cur_balance, now_ts)
            set_kill_switch_flag(env_name, False)
            set_profit_alert_flag(env_name, False)
            set_daily_profit_alert_flag(env_name, False)
            state["kill_switch_active"] = False
            state["profit_alert_sent"] = False
            state["daily_profit_alert_sent"] = False
            state["baseline"] = cur_equity
            state["utc_day_baseline"] = cur_balance
            state["last_updated"] = now_ts
            reset_envs.append(env_name)

    notify_telegram(f"🔄 1% Daily Loss Lockout manually reset for: {', '.join(reset_envs) or 'all accounts'}. Baseline re-anchored to current equity.")
    return jsonify({
        "status": "success",
        "reset_accounts": reset_envs,
        "daily_loss_kill_switch": kill_switch_state,
    }), 200

@app.route("/close-all", methods=["GET", "POST"])
def manual_close_all():
    """Manually flattens all open positions on a specific account (or all active TradeLocker accounts)."""
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        return jsonify({"error": "Unauthorized"}), 401

    target_env = request.args.get("account") or request.args.get("env")
    force_close = request.args.get("force", "false").strip().lower() == "true"
    if not force_close:
        news_locked, news_reason = is_news_lockout_active("US30")
        if news_locked:
            base_url = os.environ.get("EXECUTOR_BASE_URL", "https://wise-steward.onrender.com").rstrip("/")
            acct_param = f"&account={target_env}" if target_env else ""
            force_url = f"{base_url}/close-all?token={expected_token}{acct_param}&force=true"
            notify_telegram(
                f"⚠️ Blocked /close-all during active News Window to protect your Atlas profit!\n"
                f"{news_reason}\n"
                f"Wait until the ±5m window clears, or force-close anyway: {force_url}"
            )
            return jsonify({"status": "blocked_by_news", "reason": news_reason, "force_url": force_url}), 409

    configs = get_tradelocker_configs_only(get_active_configs(verbose=False))
    if target_env:
        configs = [c for c in configs if c["name"] == target_env or c["name"].lstrip(".") == target_env.lstrip(".")]

    flattened = []
    failed = []
    for cfg in configs:
        env_name = cfg["name"]
        try:
            token, acc_id, acc_num = authenticate_tradelocker(cfg)
            if flatten_account(cfg, token, acc_id, acc_num, cfg["api_url"], env_name):
                flattened.append(env_name)
                set_profit_alert_flag(env_name, False)
            else:
                failed.append(env_name)
        except Exception as e:
            print(f"[{env_name}] Manual close-all error: {e}")
            failed.append(env_name)

    # Also mark registry entries closed for flattened accounts
    for env_name in flattened:
        registry_mark_closed_for_env(env_name)

    notify_telegram(f"💰 Manual Close-All executed for: {', '.join(flattened) or 'none'}. Failed: {', '.join(failed) or 'none'}.")
    return jsonify({
        "status": "success" if not failed else "partial_error",
        "flattened_accounts": flattened,
        "failed_accounts": failed,
    }), 200

def _validate_absolute_direction(symbol, side, target_type, abs_price, price, source):
    if target_type == 'sl':
        if side == "buy" and abs_price >= price:
            raise ValueError(f"Buy SL must be below entry; got {source}={abs_price}, price={price} for {symbol}")
        if side == "sell" and abs_price <= price:
            raise ValueError(f"Sell SL must be above entry; got {source}={abs_price}, price={price} for {symbol}")
    elif target_type == 'tp':
        if side == "buy" and abs_price <= price:
            raise ValueError(f"Buy TP must be above entry; got {source}={abs_price}, price={price} for {symbol}")
        if side == "sell" and abs_price >= price:
            raise ValueError(f"Sell TP must be below entry; got {source}={abs_price}, price={price} for {symbol}")

def resolve_offset(symbol, side, target_type, data, price):
    # Priority 0: sl_points / tp_points — pre-computed absolute distance from Pine Script.
    # f_json() in wise_steward_master.pine sends slp = abs(price - sl) as sl_points.
    # This is the highest-confidence path: Pine already did the math.
    points_key = f"{target_type}_points"
    precomputed = data.get(points_key)
    if precomputed is not None:
        dist = float(precomputed)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} {points_key}={dist} (pre-computed) -> dist={dist}")
        return dist

    # Priority 1: Explicit absolute PRICE LEVEL key (e.g. sl_price)
    explicit_price = data.get(f"{target_type}_price")
    if explicit_price is not None:
        if not price or price <= 0:
            raise ValueError(
                f"Cannot resolve {target_type}_price={explicit_price} for {symbol}: "
                f"entry price missing or invalid (got {price})"
            )
        abs_val = float(explicit_price)
        _validate_absolute_direction(symbol, side, target_type, abs_val, price, f"explicit_{target_type}_price")
        dist = abs(price - abs_val)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} explicit={target_type}_price -> dist={dist}")
        return dist

    sl_unit = data.get(f"{target_type}_unit")  # "price", "pips", or "points"

    # Priority 2: Explicit distance key — unit applied via shared converter
    explicit_offset = data.get(f"{target_type}_offset")
    if explicit_offset is not None:
        dist = _convert_to_absolute_distance(float(explicit_offset), symbol, sl_unit)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} explicit={target_type}_offset sl_unit={sl_unit} -> dist={dist}")
        return dist

    value = float(data.get(target_type, 0))

    # Legitimate "no SL/TP" case — value of zero means not set
    if value == 0:
        return 0

    # Priority 3: Typed legacy key (sl_type)
    # NOTE: price==0 guard is placed AFTER this block intentionally.
    # Pure-offset payloads (sl_type='offset', sl_unit='pips') don't need
    # an anchor price and must not raise here.
    explicit_type = data.get(f"{target_type}_type")
    if explicit_type == "absolute":
        # Absolute price level DOES need anchor price
        if not price or price <= 0:
            raise ValueError(
                f"Cannot resolve {target_type}={value} for {symbol} as absolute: "
                f"entry price missing or invalid (got {price})"
            )
        _validate_absolute_direction(symbol, side, target_type, value, price, "type=absolute")
        dist = abs(price - value)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} type=absolute -> dist={dist}")
        return dist
    elif explicit_type == "offset":
        dist = _convert_to_absolute_distance(value, symbol, sl_unit)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} type=offset sl_unit={sl_unit} -> dist={dist}")
        return dist

    # V5: sl_unit is authoritative — bypasses heuristic entirely.
    # Pure-offset payloads with sl_unit set do not need price.
    if sl_unit is not None:
        dist = _convert_to_absolute_distance(value, symbol, sl_unit)
        print(f"[PAYLOAD CLASSIFY] {symbol} {side} sl_unit={sl_unit} (no sl_type) -> dist={dist}")
        return dist

    raise ValueError(
        f"No SL/TP info in payload for {symbol}. "
        f"Need one of: sl_points, sl_offset, sl_type, sl_unit, stopLoss. "
        f"sl_unit is auto-injected for known asset classes — verify {symbol} is in "
        f"_FOREX_PIP_SYMBOLS, _GOLD_SYMBOLS, _JPY_SYMBOLS, or treated as 'index'."
    )

@app.route("/webhook", methods=["POST"])
def webhook():
    # Webhook Authentication
    import hmac
    expected_token = os.environ.get("WEBHOOK_SECRET")
    if not expected_token:
        print("[Auth] CRITICAL: WEBHOOK_SECRET not configured")
        return jsonify({"error": "Service misconfigured"}), 503
    if not hmac.compare_digest(expected_token, request.args.get("token", "")):
        print("[Auth] Rejected unauthenticated /webhook request")
        return jsonify({"error": "Unauthorized"}), 401

    if not (request.is_json or request.content_type == 'text/plain'):
        return jsonify({"status": "error", "message": "Unsupported Media Type"}), 415

    try:
        data = request.get_json(force=True)
        
        # Idempotency / Deduplication check
        symbol = data.get("symbol", data.get("ticker", "UNKNOWN")).upper()
        action = data.get("action", "").lower()
        signal = data.get("signal", action)
        qty = str(data.get("contracts", data.get("qty", "")))
        bar_time = str(data.get("bar_time", ""))
        sl_mode_tag = str(data.get("stopLossType", data.get("sl_type", "static")))
        twin_tag = str(data.get("twin_trade", data.get("twin_trail", "")))
        
        fingerprint = f"{symbol}_{action}_{signal}_{sl_mode_tag}_{twin_tag}_{bar_time or qty}"
        
        # Kill Switch Fast-Fail Check
        now_ts = time.time()
        for env_name, state in kill_switch_state.items():
            if (now_ts - state.get("last_updated", 0)) > 600:
                print(f"[KillSwitch] CRITICAL: Cache for {env_name} is STALE (>600s). Failing closed.")
                return jsonify({"error": f"Kill switch cache stale for {env_name}. Failsafe active."}), 503
            if state.get("kill_switch_active") and not state.get("fail_closed"):
                print(f"[KillSwitch] BLOCKED webhook. Kill switch ACTIVE for {env_name}.")
                return jsonify({"error": f"Kill switch active for {env_name}"}), 403

        
        global _seen_webhooks
        with _webhooks_lock:
            now = time.time()
            # Sweep expired entries (TTL = 60s)
            _seen_webhooks = {k: t for k, t in _seen_webhooks.items() if now - t < 60}
            if fingerprint in _seen_webhooks:
                age = now - _seen_webhooks[fingerprint]
                print(f"[DEDUP] Ignored duplicate fingerprint={fingerprint} age={age:.1f}s")
                return jsonify({"status": "ignored", "reason": "Duplicate webhook"}), 200
            _seen_webhooks[fingerprint] = now

        print(f"\n--- Wise Steward Webhook ---\nReceived: {data}")

        # Set DEBUG_PAYLOAD_CAPTURE=true in Render env vars to log full formatted payload.
        # Use this to capture live fixture samples — copy output to tests/fixtures/.
        if os.environ.get("DEBUG_PAYLOAD_CAPTURE", "").lower() == "true":
            import json as _json
            print(f"[DEBUG PAYLOAD]\n{_json.dumps(data, indent=2)}")

        # Pine Script sends "ticker" not "symbol" — check both
        symbol    = data.get("symbol", data.get("ticker", "UNKNOWN")).upper()
        action    = data.get("action", "").lower()
        signal    = data.get("signal", action)
        timeframe = data.get("timeframe", data.get("tf", ""))

        # -- Sabbath check --
        bypass_sabbath = str(data.get("bypass_sabbath", "false")).lower() == "true"
        if is_sabbath_mode_active() and not bypass_sabbath:
            print(f"Rejecting {symbol}: Sabbath Mode Active.")
            return jsonify({"status": "rejected", "reason": "Sabbath Mode Active"}), 200

        # -- Red Folder News Lockout (±5 minutes before/after high-impact news) --
        bypass_news = str(data.get("bypass_news", "false")).lower() == "true"
        if not bypass_news and action != "signal":
            news_locked, news_reason = is_news_lockout_active(symbol)
            if news_locked:
                print(f"[NewsLockout] Rejecting {symbol} ({action}): {news_reason}")
                global _last_news_alert_ts
                now_alert = time.time()
                if now_alert - _last_news_alert_ts > 300:
                    notify_telegram(f"📰 {news_reason}\nBlocked {symbol} ({action}) webhook to protect account.")
                    _last_news_alert_ts = now_alert
                return jsonify({"status": "rejected", "reason": news_reason}), 200

        # -- Session filter (skip for close actions) --
        if action not in ["close_long", "close_short", "close_all"] and symbol != "UNKNOWN":
            if not is_session_active(symbol):
                print(f"Rejecting {symbol}: Outside allowed sessions.")
                return jsonify({"status": "rejected", "reason": "Session Closed"}), 200

        # -- Signal (informational only) --
        if action == "signal":
            print(f"Signal alert for {symbol} — logging only.")
            return jsonify({"status": "logged",
                            "message": f"Signal for {symbol} recorded"}), 200

        active_configs = get_active_configs()
        if not active_configs:
            error_msg = "CRITICAL: Webhook received but zero active accounts configured. Trade dropped."
            print(error_msg)
            
            global _LAST_NO_ACCOUNTS_ALERT
            now_time = time.time()
            if now_time - _LAST_NO_ACCOUNTS_ALERT > NO_ACCOUNTS_ALERT_COOLDOWN:
                notify_telegram(f"❌ {error_msg}")
                _LAST_NO_ACCOUNTS_ALERT = now_time
                
            return jsonify({"status": "ignored", "reason": "No active accounts"}), 200

        # ==============================================================
        # CLOSE ALL
        # ==============================================================
        if action == "close_all":
            print("CLOSE_ALL triggered — flattening all positions.")

            # Close all open dispatches in registry
            with _registry_lock:
                reg = _load_registry()
            open_dispatches = []
            for tid, e in reg.items():
                for env_name, d in e.get("dispatches", {}).items():
                    if d["status"] == "open":
                        open_dispatches.append((tid, env_name, d, e))
                        
            tl_configs = get_tradelocker_configs_only(active_configs)
            closed_count = 0

            for trade_id, env_name, dispatch, entry in open_dispatches:
                matching = [c for c in tl_configs if c["name"] == env_name]
                if matching:
                    if close_tradelocker_trade(matching[0], trade_id, entry, dispatch):
                        closed_count += 1
                else:
                    # Hanko fallback
                    hanko_cfgs = [c for c in active_configs
                                  if c["type"] == "hankotrade" and c["name"] == env_name]
                    if hanko_cfgs:
                        close_side = "sell" if entry["side"] == "buy" else "buy"
                        place_market_orders_sync(hanko_cfgs, entry["symbol"],
                                                  close_side, entry["qty"], 0, 0)
                        registry_mark_closed(trade_id, env_name)
                        closed_count += 1

            print("CLOSE_ALL sequence completed.")
            return jsonify({
                "status": "accepted",
                "closed_count": closed_count,
                "message": f"Close-all dispatched: {closed_count} positions transitioned to closed"
            }), 200

        # ==============================================================
        # CLOSE LONG / CLOSE SHORT
        # ==============================================================
        elif action in ["close_long", "close_short"]:
            trade_id = data.get("trade_id")

            if trade_id:
                # Preferred path — close the exact trade by ID
                print(f"Close request for specific trade_id: {trade_id}")
                success = close_specific_trade(active_configs, trade_id)
            else:
                # Fallback path — close oldest open position for this symbol/side (FIFO)
                print(f"No trade_id provided — using FIFO close for {symbol} {action}")
                success = close_by_symbol_side_fifo(active_configs, symbol, action)

            status_msg = "closed" if success else "close_attempted_no_match"
            return jsonify({"status": status_msg,
                            "trade_id": trade_id or "fifo"}), 200

        # ==============================================================
        # OPEN A TRADE (buy / sell / long / short / entry)
        # ==============================================================
        elif action in ("buy", "sell", "long", "short", "entry"):
            # Default to 0.01 lot size (1 micro lot) unless overridden below
            raw_qty = float(data.get("contracts", data.get("qty", 0.01)))
            qty = raw_qty if 0 < raw_qty < 1.0 else float(os.environ.get("DEFAULT_LOT_SIZE", 0.01))

            raw_side   = data.get("side", "").lower()
            raw_action = action
            if raw_side in ("buy", "sell", "long", "short"):
                side = "buy" if raw_side in ("buy", "long") else "sell"
            elif raw_action in ("buy", "sell", "long", "short"):
                side = "buy" if raw_action in ("buy", "long") else "sell"
            else:
                side = "buy"

            price_val = float(data.get("price", 0))

            # Normalize Pine Script camelCase field names to executor keys.
            if "stopLoss" in data and "sl" not in data:   data["sl"] = data["stopLoss"]
            if "takeProfit" in data and "tp" not in data:  data["tp"] = data["takeProfit"]
            if "stopLossType" in data and "sl_type" not in data:   data["sl_type"] = data["stopLossType"]
            if "takeProfitType" in data and "tp_type" not in data: data["tp_type"] = data["takeProfitType"]

            # Auto-inject sl_unit / tp_unit ONLY when sl_points/tp_points are NOT present.
            asset_class_hint = _get_asset_class(symbol)
            if "sl_unit" not in data and "sl_points" not in data:
                if asset_class_hint == "forex":   data["sl_unit"] = "pips"
                elif asset_class_hint == "index": data["sl_unit"] = "points"
            if "tp_unit" not in data and "tp_points" not in data:
                if asset_class_hint == "forex":   data["tp_unit"] = "pips"
                elif asset_class_hint == "index": data["tp_unit"] = "points"

            # ---------------------------------------------------------------
            # TRAILING STOP DETECTION
            # When stopLossType is 'trailingOffset' or 'trailing', the SL is
            # maintained dynamically by the broker relative to live price.
            # resolve_offset() must NOT be called — it would convert the offset
            # to a static distance and defeat the trail entirely.
            # trStopOffset (or stopLoss as fallback) is passed straight through.
            # ---------------------------------------------------------------
            # Check if Render-side env or .env.atlasdemo secret file requests Trailing Stop or Twin Trade
            cfg_force_trail = any(
                str(c.get("env_vars", {}).get("FORCE_TRAILING_STOP", "")).lower() == "true"
                for c in active_configs
            )
            cfg_trail_pts = next(
                (float(c["env_vars"]["TRAIL_STOP_POINTS"]) for c in active_configs if c.get("env_vars", {}).get("TRAIL_STOP_POINTS")),
                None,
            )
            cfg_twin_trail = any(
                str(c.get("env_vars", {}).get("ENABLE_TWIN_TRAIL", "")).lower() == "true"
                for c in active_configs
            )
            cfg_twin_pts = next(
                (float(c["env_vars"]["TWIN_TRAIL_POINTS"]) for c in active_configs if c.get("env_vars", {}).get("TWIN_TRAIL_POINTS")),
                None,
            )

            raw_sl_type = str(data.get("sl_type", data.get("stopLossType", ""))).strip().strip("'\"")
            force_trail = (
                os.environ.get("FORCE_TRAILING_STOP", "false").lower() == "true"
                or cfg_force_trail
            )
            twin_enabled = (
                str(data.get("twin_trade", data.get("twin_trail", ""))).lower() == "true"
                or data.get("twin_trail_points") is not None
                or os.environ.get("ENABLE_TWIN_TRAIL", "false").lower() == "true"
                or cfg_twin_trail
            )
            # When Twin Trade is enabled (and FORCE_TRAILING_STOP is not forcing every order to trail),
            # Trade 1 uses a static SL + TP ("offset") while Trade 2 (the Twin Runner) uses a Trailing Stop ("trailing", TP=0).
            is_trailing = (
                force_trail
                or (
                    not twin_enabled
                    and (
                        raw_sl_type in ("trailingOffset", "trailing", "trailingStop", "trailing_stop", "trail")
                        or str(data.get("trailing", "false")).lower() == "true"
                    )
                )
            )

            if is_trailing:
                env_trail_pts = float(os.environ.get("TRAIL_STOP_POINTS", 0)) or cfg_trail_pts
                if data.get("trStopOffset") is not None:
                    trail_raw = float(data.get("trStopOffset"))
                    sl = _convert_to_absolute_distance(trail_raw, symbol, data.get("sl_unit")) if trail_raw > 0 else 0
                elif env_trail_pts:
                    sl = _convert_to_absolute_distance(env_trail_pts, symbol, data.get("sl_unit"))
                elif data.get("sl_points") is not None:
                    sl = float(data.get("sl_points"))
                else:
                    # Resolve whether sl is an offset (e.g. 100) or an absolute price level
                    sl_candidate = float(data.get("sl", data.get("stopLoss", 0)))
                    max_dist = _MAX_ABSOLUTE_DISTANCE.get(_get_asset_class(symbol), 5000.0)
                    if 0 < sl_candidate <= max_dist:
                        sl = _convert_to_absolute_distance(sl_candidate, symbol, data.get("sl_unit"))
                    elif sl_candidate > max_dist and price_val > 0:
                        sl = abs(price_val - sl_candidate)
                    else:
                        sl = 100.0
                sl_type = "trailing"
                print(f"[TRAILING STOP] {symbol} {side} -> trail_dist={sl}")
            else:
                sl = resolve_offset(symbol, side, 'sl', data, price_val)
                sl_type = "offset"

            # When FORCE_TRAILING_STOP is active (or strip_tp_on_trail is set), set TP=0 so the trail is the sole exit
            if force_trail and str(os.environ.get("KEEP_TP_ON_TRAIL", "false")).lower() != "true":
                tp = 0
            else:
                tp = resolve_offset(symbol, side, 'tp', data, price_val)
            tp_type = "offset"

            # Generate unique trade ID and attach to this order
            trade_id = generate_trade_id(signal, symbol, timeframe)
            print(f"Opening trade {trade_id}: {side} {qty} {symbol} | SL={sl} ({sl_type}) TP={tp} ({tp_type})")

            results = place_market_orders_sync(
                active_configs, symbol, side, qty, sl, tp,
                trade_id=trade_id, signal=signal, sl_type=sl_type, tp_type=tp_type
            )
            print(f"Dispatch results: {results}")

            # ---------------------------------------------------------------
            # TWIN TRADE RUNNER (Optional Secondary Trailing Stop Position)
            # Fires a second position with a Trailing Stop ('T' badge on TradeLocker)
            # and NO Take Profit (tp=0), using the trailing stop as the exit.
            # Activated via payload ("twin_trade": true or "twin_trail_points": 100)
            # or Render / .env.atlasdemo variable ENABLE_TWIN_TRAIL=true.
            # ---------------------------------------------------------------
            twin_trade_id = None
            if twin_enabled and (not is_trailing or tp > 0):
                twin_trail_raw = float(
                    data.get("twin_trail_points")
                    or os.environ.get("TWIN_TRAIL_POINTS", 0)
                    or cfg_twin_pts
                    or sl
                    or 100.0
                )
                twin_sl = _convert_to_absolute_distance(twin_trail_raw, symbol, data.get("sl_unit")) if twin_trail_raw > 0 else sl
                twin_trade_id = generate_trade_id(f"{signal}_TWIN_TRAIL", symbol, timeframe)
                print(f"[TWIN TRADE] Opening runner {twin_trade_id}: {side} {qty} {symbol} | Trail SL={twin_sl} (trailingOffset) TP=0 (trail-only exit)")
                place_market_orders_sync(
                    active_configs, symbol, side, qty, twin_sl, 0,
                    trade_id=twin_trade_id, signal=f"{signal}_twin_trail", sl_type="trailing", tp_type="offset"
                )

            resp_payload = {
                "status": "accepted",
                "trade_id": trade_id,
                "message": "Dispatch enqueued — check /registry for outcome"
            }
            if twin_trade_id:
                resp_payload["twin_trade_id"] = twin_trade_id
            return jsonify(resp_payload), 200

        else:
            print(f"Unknown action '{action}' — ignoring.")
            return jsonify({"status": "ignored",
                            "reason": f"Unknown action: {action}"}), 200

    except Exception as e:
        import sys, traceback
        traceback.print_exc(file=sys.stderr)
        return jsonify({"status": "error", "message": str(e)}), 500

    return jsonify({"status": "accepted", "message": "Signal processed"}), 200

# ======================================================================
# DAILY LOSS KILL SWITCH DAEMON
# ======================================================================

kill_switch_state = {}
_kill_switch_lock = threading.Lock()

class MemoryRedis:
    def __init__(self):
        self.store = {}
    def get(self, key):
        return self.store.get(key)
    def set(self, key, value):
        self.store[key] = str(value)

def init_redis():
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        print("WARNING: REDIS_URL is not set. Using in-memory store (state will wipe on restart).")
        return MemoryRedis()
    try:
        import redis
        client = redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5)
        client.ping()
        return client
    except Exception as e:
        from urllib.parse import urlparse
        parsed = urlparse(redis_url)
        redacted = f"{parsed.scheme}://{parsed.hostname or 'unknown'}:{parsed.port or ''}".rstrip(":")
        print(f"WARNING: Could not connect to Redis ({redacted}): {e}. Falling back to in-memory store.")
        return MemoryRedis()

redis_client = init_redis()

def get_kill_switch_flag(env_name):
    try:
        return redis_client.get(f"kill_switch_{env_name}") == "true"
    except Exception as e:
        print(f"[KillSwitch] Redis error reading flag: {e}")
        return True # Fail closed

def set_kill_switch_flag(env_name, state: bool):
    try:
        redis_client.set(f"kill_switch_{env_name}", "true" if state else "false")
    except Exception as e:
        print(f"[KillSwitch] Redis error setting flag: {e}")

def get_profit_alert_flag(env_name):
    try:
        return redis_client.get(f"profit_alert_{env_name}") == "true"
    except Exception as e:
        print(f"[KillSwitch] Redis error reading profit alert flag: {e}")
        return False

def set_profit_alert_flag(env_name, state: bool):
    try:
        redis_client.set(f"profit_alert_{env_name}", "true" if state else "false")
    except Exception as e:
        print(f"[KillSwitch] Redis error setting profit alert flag: {e}")

def get_daily_profit_alert_flag(env_name):
    try:
        return redis_client.get(f"daily_profit_alert_{env_name}") == "true"
    except Exception as e:
        print(f"[DailyProfitAlert] Redis error reading flag: {e}")
        return False

def set_daily_profit_alert_flag(env_name, state: bool):
    try:
        redis_client.set(f"daily_profit_alert_{env_name}", "true" if state else "false")
    except Exception as e:
        print(f"[DailyProfitAlert] Redis error setting flag: {e}")

def get_utc_day_baseline(env_name):
    try:
        v = redis_client.get(f"utc_day_baseline_{env_name}")
        return float(v) if v else None
    except Exception:
        return None

def set_utc_day_baseline(env_name, value, ts):
    try:
        redis_client.set(f"utc_day_baseline_{env_name}", str(value))
        redis_client.set(f"utc_day_ts_{env_name}", str(ts))
    except Exception as e:
        print(f"[DailyProfitAlert] Redis error setting UTC baseline: {e}")

def get_utc_day_ts(env_name):
    try:
        v = redis_client.get(f"utc_day_ts_{env_name}")
        return float(v) if v else 0.0
    except Exception:
        return 0.0

def get_start_of_day_baseline(env_name):
    try:
        v = redis_client.get(f"start_of_day_baseline_{env_name}")
        return float(v) if v else None
    except:
        return None

def set_start_of_day_baseline(env_name, value, ts):
    try:
        redis_client.set(f"start_of_day_baseline_{env_name}", str(value))
        redis_client.set(f"start_of_day_ts_{env_name}", str(ts))
    except Exception as e:
        print(f"[KillSwitch] Redis error setting baseline: {e}")

def get_start_of_day_ts(env_name):
    try:
        v = redis_client.get(f"start_of_day_ts_{env_name}")
        return float(v) if v else 0.0
    except:
        return 0.0

def _get_daily_rollover_ts():
    """
    Returns the Unix timestamp of the most recent daily trading rollover.
    Defaults to 17:00 America/New_York (5:00 PM ET / 2:00 PM PT), which is the
    standard prop-firm & US indices (US30) end-of-day rollover.
    Can be overridden via DAILY_RESET_HOUR_ET (0-23).
    """
    try:
        from zoneinfo import ZoneInfo
        ny_tz = ZoneInfo("America/New_York")
    except Exception:
        from datetime import timezone, timedelta
        ny_tz = timezone(timedelta(hours=-4))

    try:
        reset_hour = int(os.environ.get("DAILY_RESET_HOUR_ET", "17"))
    except Exception:
        reset_hour = 17

    from datetime import timedelta
    now_ny = datetime.now(tz=ny_tz)
    rollover_today = now_ny.replace(hour=reset_hour, minute=0, second=0, microsecond=0)
    if now_ny < rollover_today:
        rollover_dt = rollover_today - timedelta(days=1)
    else:
        rollover_dt = rollover_today
    return rollover_dt.timestamp()

def _get_utc_daily_rollover_ts(now_ts=None):
    """Returns the Unix timestamp of the most recent 00:00 UTC daily rollover."""
    from datetime import timezone
    now_utc = (
        datetime.fromtimestamp(now_ts, tz=timezone.utc)
        if now_ts is not None
        else datetime.now(tz=timezone.utc)
    )
    return now_utc.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

def evaluate_daily_profit_alert(
    env_name,
    balance,
    projected_balance,
    now_ts,
    daily_profit_alert_enabled=True,
    daily_profit_alert_pct=0.011,
    starting_balance=0.0,
):
    """
    Evaluates the UTC-day profit target (default +1.1% combined realized + floating)
    and updates Redis baseline/alert state so each threshold crossing fires once.
    """
    utc_rollover_ts = _get_utc_daily_rollover_ts(now_ts)
    stored_utc_ts = get_utc_day_ts(env_name)

    if stored_utc_ts < utc_rollover_ts:
        # Anchor to realized balance so overnight open trades closed after 00:00 UTC count toward the new UTC day
        utc_day_baseline = balance
        set_utc_day_baseline(env_name, utc_day_baseline, now_ts)
        set_daily_profit_alert_flag(env_name, False)
        print(f"[{env_name}] [DailyProfitAlert] NEW UTC DAY BASELINE CAPTURED: {utc_day_baseline}")
    else:
        utc_day_baseline = get_utc_day_baseline(env_name)
        if utc_day_baseline is None:
            utc_day_baseline = balance
            set_utc_day_baseline(env_name, utc_day_baseline, now_ts)
            set_daily_profit_alert_flag(env_name, False)
            print(f"[{env_name}] [DailyProfitAlert] COLD START UTC BASELINE CAPTURED: {utc_day_baseline}")

    utc_day_realized_pnl = balance - utc_day_baseline
    floating_pnl = projected_balance - balance
    utc_day_total_pnl = projected_balance - utc_day_baseline
    daily_profit_base = starting_balance if starting_balance > 0 else utc_day_baseline
    daily_profit_target_dollars = daily_profit_base * daily_profit_alert_pct
    daily_profit_pct = (utc_day_total_pnl / daily_profit_base) if daily_profit_base > 0 else 0.0
    daily_profit_hit = (
        daily_profit_alert_enabled
        and daily_profit_base > 0
        and utc_day_total_pnl >= daily_profit_target_dollars
    )
    daily_profit_already_sent = get_daily_profit_alert_flag(env_name)

    should_notify = False
    if daily_profit_hit and not daily_profit_already_sent:
        set_daily_profit_alert_flag(env_name, True)
        daily_profit_already_sent = True
        should_notify = True
    elif (
        not daily_profit_hit
        and daily_profit_already_sent
        and utc_day_total_pnl < (daily_profit_target_dollars * 0.5)
    ):
        set_daily_profit_alert_flag(env_name, False)
        daily_profit_already_sent = False

    return {
        "should_notify": should_notify,
        "utc_rollover_ts": utc_rollover_ts,
        "utc_day_baseline": utc_day_baseline,
        "utc_day_realized_pnl": utc_day_realized_pnl,
        "floating_pnl": floating_pnl,
        "utc_day_total_pnl": utc_day_total_pnl,
        "daily_profit_base": daily_profit_base,
        "daily_profit_target_dollars": daily_profit_target_dollars,
        "daily_profit_pct": daily_profit_pct,
        "daily_profit_alert_pct": daily_profit_alert_pct,
        "daily_profit_already_sent": daily_profit_already_sent,
    }

def flatten_account(config, token, acc_id, acc_num, api_url, env_name):
    print(f"[{env_name}] [KILL SWITCH] Flattening account...")
    retries = 3
    while retries > 0:
        positions = fetch_tl_positions(token, acc_id, acc_num, api_url, env_name)
        if not positions:
            print(f"[{env_name}] [KILL SWITCH] Account confirmed flat.")
            notify_telegram(f"🛡️ Kill Switch triggered for {env_name}. Account is FLAT.")
            return True
        for pos in positions:
            pos_id = pos.get("id") or pos[0] # Handle dict or array
            qty = pos.get("qty") or pos[4]
            close_tl_position(token, acc_id, acc_num, api_url, env_name, pos_id, qty)
        time.sleep(2)
        retries -= 1
    
    positions = fetch_tl_positions(token, acc_id, acc_num, api_url, env_name)
    if positions:
        print(f"[{env_name}] [KILL SWITCH] CRITICAL: Failed to flatten after 3 retries!")
        notify_telegram(f"🚨 CRITICAL: Kill Switch triggered for {env_name} but FAILED to flatten {len(positions)} positions!")
        return False
    return True

def _compute_auth_backoff_seconds(consecutive_failures, base_seconds=60, max_seconds=600):
    """Exponential backoff for consecutive TradeLocker auth failures: 60s, 120s, 240s, 480s, capped at 600s."""
    if consecutive_failures <= 0:
        return 0
    return min(max_seconds, base_seconds * (2 ** (consecutive_failures - 1)))

def equity_poller_daemon():
    print("[KillSwitch] Daemon thread started (1% Daily Equity Loss Stop-Trading + +1.1% Daily Profit Alert + +4% Floating Profit Alert + News Calendar Sync).")
    # Keep track of tokens per env
    tokens = {}
    last_refresh = {}
    auth_failures = {}
    auth_backoff_until = {}

    # Warm the Red Folder news calendar cache on daemon start
    try:
        refresh_news_calendar(force=True)
    except Exception as e:
        print(f"[NewsLockout] Initial calendar warm error: {e}")

    while True:
        try:
            # Periodically keep the Red Folder news cache fresh in the background
            refresh_news_calendar(force=False)

            configs = get_tradelocker_configs_only(get_active_configs(verbose=False))
            for config in configs:
                try:
                    env_name = config["name"]
                    env_vars = config.get("env_vars", {})

                    kill_switch_enabled = (
                        "atlas" in env_name.lower()
                        or str(env_vars.get("ENABLE_KILL_SWITCH", os.environ.get("ENABLE_KILL_SWITCH", "true"))).lower() == "true"
                    )
                    profit_alert_enabled = (
                        str(env_vars.get("ENABLE_PROFIT_ALERT", os.environ.get("ENABLE_PROFIT_ALERT", "true"))).lower() == "true"
                    )
                    daily_profit_alert_enabled = (
                        str(env_vars.get("ENABLE_DAILY_PROFIT_ALERT", os.environ.get("ENABLE_DAILY_PROFIT_ALERT", "true"))).lower() == "true"
                    )
                    if not kill_switch_enabled and not profit_alert_enabled and not daily_profit_alert_enabled:
                        continue

                    # Default to 1% (0.01) daily losing equity stop-trading threshold
                    personal_pct_str = (
                        env_vars.get("ATLAS_PERSONAL_LOSS_PCT")
                        or env_vars.get("PERSONAL_LOSS_PCT")
                        or os.environ.get("ATLAS_PERSONAL_LOSS_PCT", "0.01")
                    )
                    firm_pct_str = (
                        env_vars.get("ATLAS_FIRM_LOSS_PCT")
                        or env_vars.get("FIRM_LOSS_PCT")
                        or os.environ.get("ATLAS_FIRM_LOSS_PCT", "0.03")
                    )
                    profit_alert_pct_str = (
                        env_vars.get("FLOATING_PROFIT_ALERT_PCT")
                        or env_vars.get("PROFIT_ALERT_PCT")
                        or os.environ.get("FLOATING_PROFIT_ALERT_PCT", "0.04")
                    )
                    daily_profit_alert_pct_str = (
                        env_vars.get("DAILY_PROFIT_ALERT_PCT")
                        or os.environ.get("DAILY_PROFIT_ALERT_PCT", "0.011")
                    )
                    default_starting_balance = "25000" if "atlas" in env_name.lower() else "0"
                    starting_balance_str = (
                        env_vars.get("ATLAS_STARTING_BALANCE")
                        or env_vars.get("STARTING_BALANCE")
                        or os.environ.get("ATLAS_STARTING_BALANCE")
                        or os.environ.get("STARTING_BALANCE", default_starting_balance)
                    )
                    try:
                        personal_pct = float(personal_pct_str)
                        firm_pct = float(firm_pct_str)
                    except Exception:
                        personal_pct = 0.01
                        firm_pct = 0.03
                    try:
                        profit_alert_pct = float(profit_alert_pct_str)
                    except Exception:
                        profit_alert_pct = 0.04
                    try:
                        daily_profit_alert_pct = float(daily_profit_alert_pct_str)
                    except Exception:
                        daily_profit_alert_pct = 0.011
                    try:
                        starting_balance = float(starting_balance_str)
                    except Exception:
                        starting_balance = 0.0
                    
                    # Check if this account is currently in a Cloudflare 429 or auth backoff cooldown window
                    now_ts = time.time()
                    cooldown_until = max(
                        _TL_RATE_LIMIT_UNTIL.get(env_name, 0),
                        auth_backoff_until.get(env_name, 0),
                    )
                    if now_ts < cooldown_until:
                        with _kill_switch_lock:
                            if env_name in kill_switch_state:
                                kill_switch_state[env_name]["last_updated"] = now_ts
                        continue

                    # Check Token age
                    if env_name not in tokens or (now_ts - last_refresh.get(env_name, 0)) > 2400: # Refresh every 40 mins
                        try:
                            token, acc_id, acc_num = authenticate_tradelocker(config)
                            tokens[env_name] = (token, acc_id, acc_num, config["api_url"])
                            last_refresh[env_name] = now_ts
                            prev_failures = auth_failures.get(env_name, 0)
                            if prev_failures > 0:
                                print(f"[{env_name}] [KillSwitch] Auth recovered after {prev_failures} consecutive failure(s).", flush=True)
                            auth_failures[env_name] = 0
                            auth_backoff_until.pop(env_name, None)
                            with _INSTRUMENT_REGISTRY_LOCK:
                                needs_registry = not _INSTRUMENT_REGISTRY.get(env_name)
                                was_deferred = env_name in _DEFERRED_REGISTRY_ACCOUNTS
                            if needs_registry:
                                try:
                                    fetch_instrument_registry(config)
                                    if was_deferred or prev_failures > 0:
                                        notify_telegram(f"✅ {env_name} TradeLocker connection recovered — instrument registry loaded.")
                                except Exception as reg_err:
                                    print(f"[{env_name}] [KillSwitch] Background instrument registry retry warning: {reg_err}", flush=True)
                        except Exception as e:
                            failures = auth_failures.get(env_name, 0) + 1
                            auth_failures[env_name] = failures
                            backoff_s = _compute_auth_backoff_seconds(failures)
                            auth_backoff_until[env_name] = now_ts + backoff_s
                            print(f"[{env_name}] [KillSwitch] Auth warning (failure #{failures}, backing off {backoff_s}s): {e}", flush=True)
                            with _kill_switch_lock:
                                if env_name in kill_switch_state:
                                    kill_switch_state[env_name]["last_updated"] = now_ts
                            continue
                    
                    token, acc_id, acc_num, api_url = tokens[env_name]
                    
                    headers = {"Authorization": f"Bearer {token}", "accNum": str(acc_num)}
                    state_url = f"{api_url}/trade/accounts/{acc_id}/state"
                    try:
                        resp = requests.get(state_url, headers=headers, timeout=10)
                        
                        if resp.status_code == 401:
                            # Token expired, force refresh next loop
                            invalidate_tradelocker_auth_cache(env_name)
                            last_refresh[env_name] = 0
                            continue
                        elif resp.status_code == 429:
                            # Cloudflare Error 1015 rate-limit: back off for 120s and preserve last known state
                            _TL_RATE_LIMIT_UNTIL[env_name] = now_ts + 120
                            print(f"[{env_name}] [KillSwitch] {_summarize_http_error(resp)} — pausing state polls for 120s.", flush=True)
                            with _kill_switch_lock:
                                if env_name in kill_switch_state:
                                    kill_switch_state[env_name]["last_updated"] = now_ts
                            continue
                        elif not resp.ok:
                            print(f"[{env_name}] [KillSwitch] {_summarize_http_error(resp)}", flush=True)
                            with _kill_switch_lock:
                                if env_name in kill_switch_state:
                                    kill_switch_state[env_name]["last_updated"] = now_ts
                            continue
                    except Exception as e:
                        print(f"[{env_name}] [KillSwitch] Network Error during state fetch: {e}")
                        with _kill_switch_lock:
                            if env_name in kill_switch_state:
                                kill_switch_state[env_name]["last_updated"] = now_ts
                        continue
                    
                    try:
                        data = resp.json().get("d", {}).get("accountDetailsData", [])
                    except Exception as e:
                        print(f"[{env_name}] [KillSwitch] JSON parse error: {e}")
                        continue
                        
                    if len(data) < 24:
                        print(f"[{env_name}] [KillSwitch] Unexpected array length: {len(data)}")
                        with _kill_switch_lock:
                            kill_switch_state[env_name] = {"kill_switch_active": True, "last_updated": now_ts, "fail_closed": True}
                        continue
                        
                    balance = float(data[0])
                    projectedBalance = float(data[1])
                    todayNet = float(data[18])
                    openNetPnL = float(data[23])
                    
                    # Sanity check
                    expected_proj = balance + openNetPnL
                    if projectedBalance <= 0:
                        print(f"[{env_name}] [KillSwitch] Sanity check failed! proj={projectedBalance}")
                        with _kill_switch_lock:
                            kill_switch_state[env_name] = {"kill_switch_active": True, "last_updated": now_ts, "fail_closed": True}
                        continue
                    
                    # Baseline logic (resets daily at 5:00 PM ET / 2:00 PM PT prop-firm EOD rollover)
                    rollover_ts = _get_daily_rollover_ts()
                    stored_ts = get_start_of_day_ts(env_name)
                    was_locked = get_kill_switch_flag(env_name)
                    
                    if stored_ts < rollover_ts:
                        # Daily Rollover! Capture new start-of-day baseline and clear any lockout
                        baseline = max(balance, projectedBalance)
                        set_start_of_day_baseline(env_name, baseline, now_ts)
                        set_kill_switch_flag(env_name, False)
                        set_profit_alert_flag(env_name, False)
                        print(f"[{env_name}] [KillSwitch] NEW DAY BASELINE CAPTURED: {baseline}")
                        if was_locked:
                            notify_telegram(
                                f"🟢 1% Daily Loss Lockout has RESET for {env_name}!\n"
                                f"New Start-of-Day Baseline: ${baseline:,.2f} (1% Floor: ${baseline * (1 - personal_pct):,.2f}). Trading is active."
                            )
                    else:
                        baseline = get_start_of_day_baseline(env_name)
                        if baseline is None:
                            # Cold start mid-day: anchor directly to current live equity/balance
                            baseline = max(balance, projectedBalance)
                            set_start_of_day_baseline(env_name, baseline, now_ts)
                            set_kill_switch_flag(env_name, False)
                            set_profit_alert_flag(env_name, False)
                            print(f"[{env_name}] [KillSwitch] COLD START BASELINE CAPTURED: {baseline}")
                    
                    # Breach calculation (strictly measured against our captured daily baseline
                    # so TradeLocker's internal todayNet clock mismatch cannot false-trip after reset)
                    personal_floor = baseline * (1 - personal_pct)
                    firm_floor = baseline * (1 - firm_pct)
                    daily_pnl = projectedBalance - baseline
                    
                    # +4% Floating Equity Alert calculation (measured against current realized account balance)
                    profit_target_equity = balance * (1 + profit_alert_pct)
                    floating_pnl = projectedBalance - balance
                    floating_pct = (floating_pnl / balance) if balance > 0 else 0.0
                    profit_hit = profit_alert_enabled and balance > 0 and projectedBalance >= profit_target_equity
                    profit_already_sent = get_profit_alert_flag(env_name)

                    if profit_hit and not profit_already_sent:
                        set_profit_alert_flag(env_name, True)
                        profit_already_sent = True
                        base_url = os.environ.get("EXECUTOR_BASE_URL", "https://wise-steward.onrender.com").rstrip("/")
                        secret = os.environ.get("WEBHOOK_SECRET", "")
                        close_link = f"\n👉 Tap to Close All on {env_name}: {base_url}/close-all?token={secret}&account={env_name}" if secret else ""
                        print(f"[{env_name}] [ProfitAlert] +{profit_alert_pct*100:.1f}% Floating Equity Target Hit! Equity=${projectedBalance:,.2f}, Balance=${balance:,.2f}")
                        notify_telegram(
                            f"💰 +{profit_alert_pct*100:.1f}% Floating Equity Alert for {env_name}!\n"
                            f"Floating Equity: ${projectedBalance:,.2f} (+{floating_pct*100:.2f}% / +${floating_pnl:,.2f} open profit)\n"
                            f"Account Balance: ${balance:,.2f} (+{profit_alert_pct*100:.1f}% Target: ${profit_target_equity:,.2f})\n"
                            f"Positions remain OPEN so you can decide whether to close out or let winners run.{close_link}"
                        )
                    elif not profit_hit and profit_already_sent and projectedBalance < balance * (1 + profit_alert_pct * 0.5):
                        # Reset alert flag once floating profit drops below half the threshold (e.g. < +2% or after positions are closed)
                        set_profit_alert_flag(env_name, False)
                        profit_already_sent = False

                    # +1.1% Daily Profit Alert (00:00 UTC day reset, realized + open floating combined)
                    daily_alert = evaluate_daily_profit_alert(
                        env_name,
                        balance,
                        projectedBalance,
                        now_ts,
                        daily_profit_alert_enabled=daily_profit_alert_enabled,
                        daily_profit_alert_pct=daily_profit_alert_pct,
                        starting_balance=starting_balance,
                    )
                    if daily_alert["should_notify"]:
                        base_url = os.environ.get("EXECUTOR_BASE_URL", "https://wise-steward.onrender.com").rstrip("/")
                        secret = os.environ.get("WEBHOOK_SECRET", "")
                        close_link = f"\n👉 Tap to Close All on {env_name}: {base_url}/close-all?token={secret}&account={env_name}" if secret else ""
                        base_label = (
                            f"starting balance ${daily_alert['daily_profit_base']:,.2f}"
                            if starting_balance > 0
                            else f"UTC day open ${daily_alert['utc_day_baseline']:,.2f}"
                        )
                        is_flat = abs(daily_alert["floating_pnl"]) < 0.01 and daily_alert["utc_day_realized_pnl"] >= daily_alert["daily_profit_target_dollars"]
                        news_locked_now, news_reason_now = is_news_lockout_active("US30", now_ts=now_ts)
                        news_warning = (
                            f"\n⚠️ NEWS WINDOW ACTIVE ({news_reason_now}) — wait until the ±5m window clears before tapping Close All so Atlas doesn't strip profit!"
                            if not is_flat and news_locked_now
                            else ""
                        )
                        if is_flat:
                            decision_line = "All profit is already realized — today's +1% Atlas qualifying day threshold is locked in."
                        else:
                            decision_line = f"Positions remain OPEN — closing now locks in a +1% Atlas qualifying day.{news_warning}{close_link}"
                        print(
                            f"[{env_name}] [DailyProfitAlert] +{daily_profit_alert_pct*100:.1f}% UTC Daily Profit Target Hit! "
                            f"DailyPnL=+${daily_alert['utc_day_total_pnl']:,.2f}, Equity=${projectedBalance:,.2f}, Balance=${balance:,.2f}"
                        )
                        notify_telegram(
                            f"🎯 +{daily_profit_alert_pct*100:.1f}% Daily Profit Alert for {env_name}!\n"
                            f"Daily P&L (UTC): +${daily_alert['utc_day_total_pnl']:,.2f} (+{daily_alert['daily_profit_pct']*100:.2f}% of {base_label} | Target: +${daily_alert['daily_profit_target_dollars']:,.2f})\n"
                            f"Realized Today: ${daily_alert['utc_day_realized_pnl']:+,.2f} | Open Floating: ${daily_alert['floating_pnl']:+,.2f}\n"
                            f"Balance: ${balance:,.2f} | Live Equity: ${projectedBalance:,.2f}\n"
                            f"{decision_line}"
                        )

                    breached = False
                    reason = ""
                    
                    if kill_switch_enabled and projectedBalance <= personal_floor:
                        breached = True
                        reason = (
                            f"Equity (${projectedBalance:,.2f}) hit -{personal_pct*100:.1f}% Daily Stop Floor "
                            f"(${personal_floor:,.2f} | Daily P&L: ${daily_pnl:,.2f} from ${baseline:,.2f} baseline)"
                        )
                    
                    # Update memory cache
                    is_active = get_kill_switch_flag(env_name) if kill_switch_enabled else False
                    
                    with _kill_switch_lock:
                        kill_switch_state[env_name] = {
                            "kill_switch_active": is_active or breached,
                            "last_updated": now_ts,
                            "fail_closed": False,
                            "baseline": baseline,
                            "balance": balance,
                            "equity": projectedBalance,
                            "floating_pnl": round(floating_pnl, 2),
                            "floating_pct": round(floating_pct * 100, 2),
                            "profit_target_equity": round(profit_target_equity, 2),
                            "profit_alert_pct": profit_alert_pct,
                            "profit_alert_sent": profit_already_sent,
                            "utc_day_baseline": round(daily_alert["utc_day_baseline"], 2),
                            "utc_day_realized_pnl": round(daily_alert["utc_day_realized_pnl"], 2),
                            "utc_day_total_pnl": round(daily_alert["utc_day_total_pnl"], 2),
                            "utc_day_total_pct": round(daily_alert["daily_profit_pct"] * 100, 2),
                            "daily_profit_alert_pct": daily_profit_alert_pct,
                            "daily_profit_target_dollars": round(daily_alert["daily_profit_target_dollars"], 2),
                            "daily_profit_alert_sent": daily_alert["daily_profit_already_sent"],
                            "last_utc_rollover_ts": daily_alert["utc_rollover_ts"],
                            "daily_pnl": round(daily_pnl, 2),
                            "personal_floor": personal_floor,
                            "personal_loss_pct": personal_pct,
                            "last_rollover_ts": rollover_ts,
                        }
                    
                    if breached and not is_active:
                        print(f"[{env_name}] [KillSwitch] TRIPPED! {reason}")
                        set_kill_switch_flag(env_name, True)
                        notify_telegram(
                            f"🛑 1% Daily Loss Lockout triggered for {env_name}!\n"
                            f"{reason}\n"
                            f"Trading is locked for the rest of the session (resets at 5:00 PM ET / 2:00 PM PT)."
                        )
                        # Only flatten if not currently inside a Red Folder News restriction window
                        news_locked, _ = is_news_lockout_active("US30")
                        should_flatten = str(env_vars.get("KILL_SWITCH_FLATTEN", os.environ.get("KILL_SWITCH_FLATTEN", "true"))).lower() == "true"
                        if should_flatten and not news_locked:
                            flatten_account(config, token, acc_id, acc_num, api_url, env_name)
                        elif news_locked:
                            print(f"[{env_name}] [KillSwitch] Skipping flatten during active News Lockout window to avoid rule violation.")
                except Exception as e:
                    print(f"[KillSwitch] Unexpected error for config {config.get('name', 'unknown')}: {e}")
                    import traceback
                    traceback.print_exc()

                
        except Exception as e:
            print(f"[KillSwitch] Unexpected loop error: {e}")
            import traceback
            traceback.print_exc()
            
        time.sleep(float(os.environ.get("KILL_SWITCH_POLL_SECONDS", 45)))

_daemon_started = False
_daemon_lock = threading.Lock()

def start_daemon():
    global _daemon_started
    with _daemon_lock:
        if not _daemon_started:
            threading.Thread(target=equity_poller_daemon, daemon=True).start()
            _daemon_started = True
def check_startup_health():
    import sys
    import os
    # Telegram check
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        print("CRITICAL: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing from main environment.")
        sys.exit(3)
        
    configs = get_active_configs()
    if not configs:
        msg = "CRITICAL: Wise Steward booted with ZERO active accounts. Shutting down worker."
        print(msg)
        # ... diagnostic code ...
        sys.exit(3)
        
    # --- Instrument Registry Bootstrapping ---
    print("--- Initializing Dynamic Instrument Registry ---")
    tl_configs = get_tradelocker_configs_only(configs)
    deferred_accounts = []
    for cfg in tl_configs:
        env_name = cfg.get("name", "Unknown")
        try:
            fetch_instrument_registry(cfg)
        except Exception as e:
            with _INSTRUMENT_REGISTRY_LOCK:
                _DEFERRED_REGISTRY_ACCOUNTS.add(env_name)
            deferred_accounts.append(env_name)
            print(
                f"WARNING: Startup instrument registry fetch deferred for {env_name} "
                f"(TradeLocker may be in maintenance/unreachable; will auto-retry in background). Error: {e}",
                flush=True,
            )
        
    # Warm Red Folder News Lockout calendar on boot
    try:
        high_events = refresh_news_calendar(force=True)
        all_ccys = _is_all_currency_news_lockout_enabled()
        scope_label = "all-currency" if all_ccys else "USD"
        scoped_events = high_events if all_ccys else [e for e in high_events if e["country"] == "USD"]
        print(f"--- Red Folder News Lockout Ready ({len(scoped_events)} {scope_label} High-Impact events from Myfxbook + ForexFactory, ±5m buffer) ---")
    except Exception as e:
        print(f"[NewsLockout] Startup calendar warm warning: {e}")

    # Send heartbeat alert on successful boot to verify master process context
    active_names = ", ".join([c.get("name", "Unknown") for c in configs])
    if deferred_accounts:
        msg = (
            f"⚠️ Wise Steward booted in degraded mode with {len(configs)} active account(s): {active_names} "
            f"— instrument registry deferred for {', '.join(deferred_accounts)} (will auto-load when TradeLocker recovers)"
        )
    else:
        msg = f"✅ Wise Steward booted successfully with {len(configs)} active account(s): {active_names} (1% Daily Stop + +1.1% UTC Daily Profit Alert + +4% Floating Profit Alert + ±5m All-Currency Red Folder News Lockout ACTIVE)"
    print(msg)
    from notifications import notify_telegram
    notify_telegram(msg)

if __name__ == "__main__":
    check_startup_health()
    start_daemon()
    print("Starting Wise Steward Webhook Executor (TradeLocker + Hanko)...")
    app.run(host="0.0.0.0", port=5001)
