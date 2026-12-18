"""Free daily limit on GET /score (2026-11-14).

Since 2026-11-11 a few outside programs call /score around the clock (about
1,000 fresh scans a day), and every fresh scan costs Helius credits. Anyone
keeps FREE_PER_DAY free calls per UTC day. After that /score answers 402 and
points to the paid route /x402/score ($0.01 USDC on Solana), which is unaffected.

A caller is counted under its IP address and, for a program that names itself,
also under that name, so a program spread over many IPs still shares one
allowance. Since 2026-12-18 a self-named program gets BOT_FREE_PER_DAY (20)
under its name, while each IP keeps FREE_PER_DAY (100): one bot (NovaScanner)
was calling ~1,100 times a day across rotating IPs. Bots that need more write
for a free API key, so we learn who they are. Browser and generic library User-Agents are counted by IP only, so
one python-requests user cannot use up another's allowance. Our own bot is not
counted.

Only salted hashes of the keys are stored, never a raw IP. If the database is
unreachable the call is let through: a broken counter must never break the
free product.

API keys (2026-11-15, beta): a caller that sends a key in the X-API-Key header
(or ?api_key=) is counted under that key against its plan's daily cap instead
of the free 100. During the beta every plan is free; keys are issued by hand
with scripts/issue_api_key.py. Only a sha256 of a key is stored.

The Android app (2026-11-19) sends a random id made on the phone in the
X-RugBuster-Device header. Its calls are counted per phone instead of per IP:
everyone behind one Wi-Fi or one carrier's shared address would otherwise
share 100 a day, and the app re-checks tracked tokens in the background. A
wider cap per IP stops made-up ids from becoming a free pass.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timezone

FREE_PER_DAY = int(os.getenv("SCORE_FREE_PER_DAY", "100"))
BOT_FREE_PER_DAY = int(os.getenv("SCORE_BOT_FREE_PER_DAY", "20"))
SALT = os.getenv("SCORE_QUOTA_SALT", "rugbuster-score-quota")
CONTACT = "fedja@rugbuster.io"

# Daily caps per plan: the monthly volume on rugbuster.io divided by 30.
PLANS = {"starter": 3400, "growth": 17000, "pro": 34000}

# Our own services, never counted. Live Desk is our in-house desktop tool: on
# 2026-11-19 it used up the free 100 for every device on Fedja's home network.
OWN_AGENTS = ("RugBuster-Bot/", "rugbuster-solana-qa/", "rugbuster-confirmed-rug-regression/", "RugBuster-Live-Desk/")

# The Android app: React Native's HTTP client plus the phone's random id.
APP_PER_DEVICE = int(os.getenv("SCORE_APP_PER_DEVICE", "1000"))
APP_PER_IP = int(os.getenv("SCORE_APP_PER_IP", "2000"))
APP_LEGACY_PER_IP = int(os.getenv("SCORE_APP_LEGACY_PER_IP", "1000"))
APP_AGENTS = ("okhttp/",)
DEVICE_ID = re.compile(r"[a-z0-9]{16}")

# Shared by many unrelated users, so never used as a caller identity.
GENERIC_AGENTS = (
    "mozilla/", "python-requests/", "python-urllib/", "python-httpx/", "aiohttp/",
    "curl/", "wget/", "node-fetch/", "node", "axios/", "undici", "go-http-client/",
    "okhttp/", "java/", "dart/", "postmanruntime/", "insomnia/", "ruby", "php",
)

_ready = False
_keys_ready = False

# Own table name: an older service left an unrelated `api_keys` table in this database.
KEYS_TABLE = """
CREATE TABLE IF NOT EXISTS score_api_keys (
  key_hash TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  plan TEXT NOT NULL,
  daily_limit INTEGER NOT NULL,
  active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def client_ip(headers, remote_addr: str | None) -> str:
    """The caller's IP as Railway's edge reports it.

    X-Real-IP is set by the edge. X-Forwarded-For may carry entries the client
    wrote itself, so only its last entry (added by the edge) is trusted.
    """
    real = (headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    forwarded = [part.strip() for part in (headers.get("X-Forwarded-For") or "").split(",") if part.strip()]
    if forwarded:
        return forwarded[-1]
    return remote_addr or "unknown"


def is_own(user_agent: str) -> bool:
    return any(user_agent.startswith(prefix) for prefix in OWN_AGENTS)


def caller_keys(ip: str, user_agent: str) -> list[str]:
    """Raw identities this call is counted under (hashed before storage)."""
    keys = [f"ip:{ip}"]
    ua = (user_agent or "").strip()
    if ua and not ua.lower().startswith(GENERIC_AGENTS):
        keys.append(f"ua:{ua[:200]}")
    return keys


def free_cap(key: str) -> int:
    """Free daily cap for one caller key: named programs get less than an IP."""
    return BOT_FREE_PER_DAY if key.startswith("ua:") else FREE_PER_DAY


def over_free_caps(keys: list[str], counts: list[int]) -> int | None:
    """The cap that was passed, or None while every key is within its cap."""
    for key, calls in zip(keys, counts):
        if calls > free_cap(key):
            return free_cap(key)
    return None


def hashed(key: str, day: str) -> str:
    return hashlib.sha256(f"{SALT}|{day}|{key}".encode("utf-8")).hexdigest()[:32]


def is_app(user_agent: str) -> bool:
    return (user_agent or "").lower().startswith(APP_AGENTS)


def app_device(headers, user_agent: str) -> str | None:
    """The app's phone id, or None when this call is not from the app."""
    device = (headers.get("X-RugBuster-Device") or "").strip()
    if DEVICE_ID.fullmatch(device) and is_app(user_agent):
        return device
    return None


def app_limits(ip: str, device: str | None) -> list[tuple[str, int]]:
    """(counter, daily cap) pairs for one app call.

    Versions up to 1.7.4 send no phone id: they get their own allowance per IP,
    apart from browsers and scripts on the same network.
    """
    if device is None:
        return [(f"appip-legacy:{ip}", APP_LEGACY_PER_IP)]
    return [(f"dev:{device}", APP_PER_DEVICE), (f"appip:{ip}", APP_PER_IP)]


def count_call(connect, keys: list[str], day: str | None = None) -> int:
    """Add one call to every key and return the highest count among them."""
    return max(count_calls(connect, keys, day), default=0)


def count_calls(connect, keys: list[str], day: str | None = None) -> list[int]:
    """Add one call to every key and return each key's count, in order."""
    global _ready
    day = day or today()
    counts = []
    with connect() as connection:
        with connection.cursor() as cursor:
            if not _ready:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS score_quota (
                      day DATE NOT NULL,
                      caller TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      calls INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (day, caller)
                    )
                    """
                )
                _ready = True
            for key in keys:
                cursor.execute(
                    """
                    INSERT INTO score_quota (day, caller, kind, calls) VALUES (%s, %s, %s, 1)
                    ON CONFLICT (day, caller) DO UPDATE SET calls = score_quota.calls + 1
                    RETURNING calls
                    """,
                    (day, hashed(key, day), key.split(":", 1)[0]),
                )
                counts.append(int(cursor.fetchone()[0]))
        connection.commit()
    return counts


def key_hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def api_key_from(headers, args) -> str:
    return str(headers.get("X-API-Key") or args.get("api_key") or "").strip()


def lookup_key(connect, raw_key: str) -> dict | None:
    """The active key's plan and daily cap, or None for an unknown or revoked key."""
    global _keys_ready
    with connect() as connection:
        with connection.cursor() as cursor:
            if not _keys_ready:
                cursor.execute(KEYS_TABLE)
                _keys_ready = True
            cursor.execute(
                "SELECT plan, daily_limit FROM score_api_keys WHERE key_hash = %s AND active",
                (key_hash(raw_key),),
            )
            row = cursor.fetchone()
        connection.commit()
    if not row:
        return None
    return {"plan": row[0], "daily_limit": int(row[1]), "counter": f"key:{key_hash(raw_key)}"}


def issue_key(connect, label: str, plan: str) -> str:
    """Create a key for `plan` and return it. It is shown once and never stored in clear."""
    if plan not in PLANS:
        raise ValueError(f"unknown plan {plan!r}, use one of {sorted(PLANS)}")
    raw_key = "rb_" + secrets.token_urlsafe(24)
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(KEYS_TABLE)
            cursor.execute(
                "INSERT INTO score_api_keys (key_hash, label, plan, daily_limit) VALUES (%s, %s, %s, %s)",
                (key_hash(raw_key), label, plan, PLANS[plan]),
            )
        connection.commit()
    return raw_key


def invalid_key_answer(address: str) -> dict:
    return {
        "ok": False,
        "error": "invalid_api_key",
        "message": f"This API key is unknown or revoked. Leave it out to use the free {FREE_PER_DAY} checks a day, or write to {CONTACT}.",
        "contact": CONTACT,
        "address": address,
    }


def plan_limit_answer(address: str, plan: str, daily_limit: int) -> dict:
    return {
        "ok": False,
        "error": "plan_daily_limit",
        "plan": plan,
        "daily_limit": daily_limit,
        "message": f"Your {plan} key has used its {daily_limit} checks for today. Write to {CONTACT} for more.",
        "resets": "00:00 UTC",
        "contact": CONTACT,
        "address": address,
    }


def over_limit(calls: int) -> bool:
    return calls > FREE_PER_DAY


def app_limit_answer(address: str, paid_url: str) -> dict:
    """Same error code as the free limit, with words a phone user can act on."""
    answer = limit_answer(address, paid_url)
    answer["message"] = (
        "This phone has used its free checks for today. "
        "They come back at 00:00 UTC. Questions: " + CONTACT
    )
    answer["free_per_day"] = APP_PER_DEVICE
    return answer


def limit_answer(address: str, paid_url: str, free_per_day: int | None = None) -> dict:
    free_per_day = free_per_day or FREE_PER_DAY
    return {
        "ok": False,
        "error": "free_daily_limit",
        "free_per_day": free_per_day,
        "message": (
            f"The free limit of {free_per_day} checks per day is used up. "
            "Pay per check over x402 at paid_url ($0.01 USDC on Solana), "
            f"or write to {CONTACT} for an API key (free during the beta)."
        ),
        "paid_url": paid_url,
        "price": {"amount": "0.01", "asset": "USDC", "network": "solana", "protocol": "x402"},
        "resets": "00:00 UTC",
        "contact": CONTACT,
        "address": address,
    }
