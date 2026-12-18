import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

import psycopg2
from flask import Flask, jsonify, make_response, request, send_from_directory
from psycopg2.extras import Json, RealDictCursor

from build_identity import build_identity
from evidence import build_evidence
from plain_language import describe
from freshness import (
    LIVE_CACHE_MAX_AGE,
    assess,
    is_servable_as_current,
    now_utc,
    withhold_verdict,
)
import chain_checks
import name_copies
import copy_makers
import creator_position as creator_position_module
import x402_solana
import launch_snipe as launch_snipe_module
import launch_origin
import perks as perks_module
import push_alerts
import app_events
import quota
from scoring import (
    KNOWN_SOLANA_MINTS,
    SCORING_VERSION,
    apply_deployer_history,
    deployer_history_from_record,
    has_recomputable_evidence,
    label_for_risk,
    score_live_rugcheck_report,
    score_scan_row,
    stored_scoring_version,
)


DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
BASE58_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
RUGCHECK_REPORT_URL = "https://api.rugcheck.xyz/v1/tokens/{address}/report"
RUGCHECK_TIMEOUT_SECONDS = 6
RUGCHECK_MIN_GAP_SECONDS = 0.5

_rugcheck_lock = threading.Lock()
_last_rugcheck_call = 0.0
_schema_lock = threading.Lock()
_schema_ready = False

app = Flask(__name__)


@app.after_request
def _allow_browser_reads(response):
    # This is a public, read-only, GET-only score lookup -- no cookies/auth
    # header, so an open CORS policy is safe. Needed so the website (running
    # in a browser, unlike the Telegram bot's server-side requests) can call
    # this service directly instead of re-implementing scoring itself.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET"
    return response


@app.before_request
def _free_daily_limit():
    """Free /score calls per caller per day (see quota.py). /x402/score is not counted."""
    if request.path != "/score" or request.method != "GET":
        return None
    user_agent = request.headers.get("User-Agent") or ""
    if quota.is_own(user_agent):
        return None
    address = str(request.args.get("address") or "").strip()
    raw_key = quota.api_key_from(request.headers, request.args)
    if raw_key:
        try:
            plan = quota.lookup_key(db_connect, raw_key)
        except Exception:
            return None
        if plan is None:
            response = jsonify(with_identity(quota.invalid_key_answer(address)))
            response.status_code = 401
            return response
        try:
            calls = quota.count_call(db_connect, [plan["counter"]])
        except Exception:
            return None
        if calls <= plan["daily_limit"]:
            return None
        response = jsonify(with_identity(quota.plan_limit_answer(address, plan["plan"], plan["daily_limit"])))
        response.status_code = 429
        return response
    ip = quota.client_ip(request.headers, request.remote_addr)
    # Railway's edge terminates TLS, so request.host_url reads http://; the public URL is https.
    paid_url = f"https://{request.host}{x402_solana.PAID_PATH}?address={quote(address)}"
    if quota.is_app(user_agent):
        limits = quota.app_limits(ip, quota.app_device(request.headers, user_agent))
        try:
            counts = quota.count_calls(db_connect, [counter for counter, _ in limits])
        except Exception:
            return None
        if all(calls <= cap for calls, (_, cap) in zip(counts, limits)):
            return None
        response = jsonify(with_identity(quota.app_limit_answer(address, paid_url)))
        response.status_code = 402
        return response
    keys = quota.caller_keys(ip, user_agent)
    try:
        counts = quota.count_calls(db_connect, keys)
    except Exception:
        return None
    cap = quota.over_free_caps(keys, counts)
    if cap is None:
        return None
    response = jsonify(with_identity(quota.limit_answer(address, paid_url, cap)))
    response.status_code = 402
    return response


def is_valid_solana_mint(address: str) -> bool:
    return bool(address and not address.startswith("0x") and BASE58_MINT_RE.fullmatch(address))


def db_connect():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg2.connect(DATABASE_URL)


def fetch_latest_scan(address: str) -> dict[str, Any] | None:
    """Read collector-owned data. Never write to solana_scans."""
    with db_connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """
                SELECT contract_address, chain, label, full_record, created_at
                FROM solana_scans
                WHERE contract_address = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (address,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None


def ensure_live_cache_schema() -> None:
    """Create only the service-owned additive cache table and index."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with db_connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS solana_live_cache (
                      id BIGSERIAL PRIMARY KEY,
                      contract_address TEXT NOT NULL,
                      source TEXT NOT NULL DEFAULT 'live_rugcheck',
                      risk_score NUMERIC,
                      label TEXT,
                      rugcheck_score INTEGER,
                      risk_flags JSONB,
                      raw_response JSONB,
                      token_name TEXT,
                      token_symbol TEXT,
                      created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    );
                    CREATE INDEX IF NOT EXISTS idx_solana_live_cache_address
                      ON solana_live_cache (contract_address, created_at DESC);
                    ALTER TABLE solana_live_cache
                      ADD COLUMN IF NOT EXISTS scoring_version TEXT NOT NULL DEFAULT 'pre-2026.09.1';
                    ALTER TABLE solana_live_cache
                      ADD COLUMN IF NOT EXISTS creator_position JSONB;
                    ALTER TABLE solana_live_cache
                      ADD COLUMN IF NOT EXISTS launch_snipe JSONB;
                    ALTER TABLE solana_live_cache
                      ADD COLUMN IF NOT EXISTS deployer_history JSONB;
                    """
                )
        _schema_ready = True


def fetch_live_cache(address: str) -> dict[str, Any] | None:
    with db_connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """
                SELECT contract_address, risk_score, label, rugcheck_score,
                       risk_flags, token_name, token_symbol, created_at, creator_position, launch_snipe,
                       deployer_history
                FROM solana_live_cache
                WHERE contract_address = %s
                  AND created_at >= now() - interval '1 hour'
                  AND scoring_version = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (address, SCORING_VERSION),
            )
            row = cursor.fetchone()
            return dict(row) if row else None


def insert_live_cache(address: str, result: dict[str, Any], raw_response: dict[str, Any]) -> None:
    with db_connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO solana_live_cache (
                    contract_address, source, risk_score, label, rugcheck_score,
                    risk_flags, raw_response, token_name, token_symbol, scoring_version,
                    creator_position, launch_snipe, deployer_history
                ) VALUES (%s, 'live_rugcheck', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    address,
                    result.get("risk_score"),
                    result.get("label"),
                    result.get("rugcheck_score"),
                    Json(result.get("risk_flags") or []),
                    Json(raw_response),
                    result.get("token_name"),
                    result.get("token_symbol"),
                    SCORING_VERSION,
                    Json(result["creator_position"]) if isinstance(result.get("creator_position"), dict) else None,
                    Json(result["launch_snipe"]) if isinstance(result.get("launch_snipe"), dict) else None,
                    Json(result["deployer_history"]) if isinstance(result.get("deployer_history"), dict) else None,
                ),
            )


def request_live_rugcheck(address: str) -> dict[str, Any] | None:
    """Make one serialized, rate-limited RugCheck request."""
    global _last_rugcheck_call
    with _rugcheck_lock:
        wait_seconds = RUGCHECK_MIN_GAP_SECONDS - (time.monotonic() - _last_rugcheck_call)
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        _last_rugcheck_call = time.monotonic()
        request_object = Request(
            RUGCHECK_REPORT_URL.format(address=quote(address, safe="")),
            headers={"Accept": "application/json", "User-Agent": "RugBuster-Solana-API/2"},
        )
        try:
            with urlopen(request_object, timeout=RUGCHECK_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    return None
                payload = json.loads(response.read().decode("utf-8"))
                return payload if isinstance(payload, dict) else None
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, OSError):
            return None


def creator_history_from_scans(creator: Any, address: str) -> dict[str, Any] | None:
    """The creator's other tokens in the collector's table, for a mint the
    collector never scanned.

    Only the collector path used to carry a deployer history, so a token first
    seen through the live path reported its creator's record as uncollected even
    when the creator was known and their earlier tokens sat in solana_scans. A
    DANGER label on an earlier token is counted the same way the collector's
    own serial counter counts it. No rows returns a record saying so, with the
    count at zero: we see part of the launches, so that is coverage, not
    clearance. A failed query returns None and the gap stays listed.
    """
    if not isinstance(creator, str) or not creator.strip():
        return None
    creator = creator.strip()
    try:
        with db_connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = 5000")
                cursor.execute(
                    """
                    SELECT count(*), count(*) FILTER (WHERE upper(label) = 'DANGER')
                    FROM solana_scans
                    WHERE full_record->>'creator' = %s AND contract_address <> %s
                    """,
                    (creator, address),
                )
                scanned, danger = cursor.fetchone()
    except Exception:  # noqa: BLE001 -- a gap, never a failed answer
        return None
    scanned, danger = int(scanned or 0), int(danger or 0)
    return {
        "creator": creator,
        "prior_tokens_scanned_by_us": scanned,
        "prior_rugs_on_record": danger,
        "creator_rug_rate": None,
        "funding_hops": None,
        "serial_rugger": danger >= 1,
        "source": "solana_scans_by_creator",
        "observed_at": now_utc().isoformat(),
    }


def retrieval_times() -> dict[str, Any]:
    """Timestamps for an upstream fetch, saying only what we actually know.

    RugCheck's report carries no observation timestamp, so we know when we
    retrieved it and not when it was observed. Stamping retrieval time into
    `observed_at` presented the second as the first: a report describing a
    snapshot taken minutes or hours earlier was reported as observed now, age
    zero, FRESH.

    `observed_at` therefore stays null, `fetched_at` carries the retrieval
    time, and `observation_coverage` says which of the two we have. The verdict
    is not withheld -- a fetch made a moment ago is legitimately the most
    current thing available -- but the response no longer claims to know when
    the upstream looked.
    """
    now = now_utc().isoformat()
    return {
        "scanned_at": None,
        "observed_at": None,
        "fetched_at": now,
        "retrieved_at": now,
        "age_seconds": None,
        "data_freshness": "RETRIEVED_NOW",
        "observation_coverage": "RETRIEVAL_TIME_ONLY",
        "observation_coverage_note": (
            "The upstream report carries no observation timestamp. We know when "
            "we fetched it, not when it was gathered."
        ),
    }


def _record_of(row: dict[str, Any]) -> dict[str, Any]:
    """The stored record from a collector row, whatever shape it arrived in."""
    record = row.get("full_record")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except json.JSONDecodeError:
            return {}
    return record if isinstance(record, dict) else {}


def attach_chain_checks(payload: dict[str, Any]) -> None:
    """Contract, holders and funding read from chain (informational)."""
    if "label" not in payload or "chain_checks" in payload:
        return
    address = payload.get("address")
    if not isinstance(address, str) or not is_valid_solana_mint(address):
        return
    position = payload.get("creator_position") or {}
    creator = position.get("creator") or (payload.get("deployer_history") or {}).get("creator")
    created_at = (payload.get("launch_snipe") or {}).get("creation_time") or position.get("first_seen_at")
    try:
        checks = chain_checks.run(address, creator, created_at)
    except Exception:  # noqa: BLE001 -- informational; never fail the answer
        checks = None
    if checks is not None:
        payload["chain_checks"] = checks


def attach_name_copies(payload: dict[str, Any]) -> None:
    """Other tokens under the same ticker in the last day (informational)."""
    if "label" not in payload or "name_copies" in payload:
        return
    address = payload.get("address")
    if not isinstance(address, str) or not is_valid_solana_mint(address):
        return
    # A curated asset is the one its ticker names; its copies are someone
    # else's problem to explain, not a fact about it.
    if address in KNOWN_SOLANA_MINTS:
        return
    try:
        copies = name_copies.read(address, payload.get("token_symbol"))
    except Exception:  # noqa: BLE001 -- informational; never fail the answer
        return
    if copies.get("status") == "ok" and copies.get("same_symbol_seen"):
        try:
            copies["makers"] = copy_makers_for(copies.get("symbol") or "")
        except Exception:  # noqa: BLE001
            pass
    payload["name_copies"] = copies


def copy_makers_for(symbol: str) -> dict[str, Any]:
    """Who made the copies under this ticker: cached, or started in the background."""
    url = chain_checks.rpc_url()
    if not url:
        return {"status": "unavailable", "reason": "SOLANA_RPC_URL not configured"}
    call = chain_checks._rpc(url)
    return copy_makers.get_or_start(
        symbol,
        mints=lambda s: name_copies.mints_under(s),
        report=request_live_rugcheck,
        funding=lambda creator, created_at: chain_checks.read_funding(call, creator, created_at),
    )


@app.get("/copies")
def copies():
    symbol = str(request.args.get("symbol") or "").strip()
    if not symbol or len(symbol) > 32:
        return jsonify({"ok": False, "error": "symbol is required"}), 400
    return jsonify({"ok": True, **copy_makers_for(symbol)})


def with_identity(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Attach build provenance, and the evidence split, to any response.

    Every exit needs the identity, not only the successful ones: a review
    cannot tell which code produced an error or an UNKNOWN either, and those
    are the answers most likely to be argued about.

    The evidence block is only built for answers that carry a verdict -- an
    invalid-address 400 has nothing to split. `report` is the raw upstream
    response where the caller has one; without it the market and account
    readings come out UNKNOWN rather than being inferred from the verdict.
    """
    enriched = dict(payload)
    enriched.update(build_identity(SCORING_VERSION))
    attach_chain_checks(enriched)
    attach_name_copies(enriched)
    if "label" in enriched:
        enriched["evidence"] = build_evidence(enriched, report)
        # A reader who stops at the top of the response should still be told
        # which kind of answer this is: something found, or something we could
        # not check. Restates the evidence block; never changes it.
        enriched.update(describe(enriched))
    return enriched


def history_block(history: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """The deployer history as it travels in a response: what the collector
    recorded, and when. A rug that happened does not un-happen when the row
    holding it ages, so the history is carried across a refresh; the date it
    was recorded is kept beside it rather than hidden."""
    return {**history, "source": "collector_record", "observed_at": state.get("observed_at")}


def with_deployer_history(
    result: dict[str, Any], history: dict[str, Any] | None, state: dict[str, Any]
) -> dict[str, Any]:
    """Apply a stored row's deployer history to an already-scored live answer.

    Used where the answer was scored without the history in hand -- a cached
    live row written on a direct fetch. The floors are the same ones the
    network path applies inside `score_live_rugcheck_report`, so the two
    refresh branches cannot disagree about the same deployer.
    """
    if not history or result.get("risk_score") is None:
        return result
    risk, flags = apply_deployer_history(int(result["risk_score"]), list(result.get("risk_flags") or []), history)
    updated = {
        **result,
        "risk_score": risk,
        "label": "DANGER" if result.get("label") == "DANGER" else label_for_risk(risk),
        "risk_flags": sorted(set(flags)),
        "deployer_history": history_block(history, state),
    }
    return with_identity(updated)


def refresh_stale_record(
    address: str, state: dict[str, Any], history: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Get a current reading for a token whose stored evidence is not current.

    Checks the live cache before the network. Returns None when neither can
    supply one, leaving the caller to withhold the verdict. `history` is what
    the stale row recorded about the creator; it is applied on both branches.
    """
    try:
        ensure_live_cache_schema()
        cached_live = fetch_live_cache(address)
    except Exception:
        cached_live = None

    if cached_live is not None:
        cached_state = assess(cached_live.get("created_at"), max_age=LIVE_CACHE_MAX_AGE)
        # A cached row that is itself stale, undated or future-dated cannot
        # stand in for a refresh. Returning it early meant an unusable cache
        # blocked the network call that could have recovered -- the cache's own
        # SQL has no upper time bound, so a future-dated row reaches here.
        if is_servable_as_current(cached_state):
            result = live_cache_result(cached_live, address)
            result["source"] = "live_cache_refresh"
            result["refreshed_stale_record_observed_at"] = state["observed_at"]
            return with_deployer_history(result, history, state)

    try:
        report = request_live_rugcheck(address)
    except Exception:
        report = None
    if report is None:
        return None

    launch_origin.fill_creator(report)
    position = creator_position_module.from_report(report)
    snipe = launch_snipe_module.from_report(report)
    live = score_live_rugcheck_report(report, history=history, position=position, snipe=snipe)
    live["creator_position"] = position
    live["launch_snipe"] = snipe
    try:
        insert_live_cache(address, live, report)
    except Exception:
        pass
    live.update(
        {
            "ok": True,
            "address": address,
            "chain": "solana",
            "source": "live_rugcheck_refresh",
            # The same upstream report must not mean different things depending
            # on whether an old collector row happened to exist. This path gets
            # the identical retrieval-only contract as a direct live fetch.
            **retrieval_times(),
            # The replaced row's own observation time, kept as history rather
            # than folded into this answer's.
            "refreshed_stale_record_observed_at": state["observed_at"],
        }
    )
    if history:
        live["deployer_history"] = history_block(history, state)
    return with_identity(live, report)


def cache_miss_response(address: str, source: str = "cache_miss") -> dict[str, Any]:
    return with_identity({
        "ok": True,
        "address": address,
        "chain": "solana",
        "risk_score": None,
        "label": "UNKNOWN",
        "risk_flags": ["not_in_intelligence_db"],
        "source": source,
        "scanned_at": None,
        "observed_at": None,
        "fetched_at": now_utc().isoformat(),
        "data_freshness": "UNDATED",
        "age_seconds": None,
        "note": (
            "No verified score is available. Treat this token as unverified."
        ),
    })


def _json_column(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def live_cache_result(row: dict[str, Any], address: str) -> dict[str, Any]:
    """A stored live verdict, aged the same way a collector row is.

    The SQL that selects these rows has a lower age bound but no upper one, so
    a row written with a future timestamp would pass the query. Assessing the
    row here as well means one place decides what "current" means, rather than
    the answer depending on which path a request happened to take.
    """
    flags = row.get("risk_flags") or []
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except json.JSONDecodeError:
            flags = []
    risk_value = row.get("risk_score")
    # `created_at` is when we wrote this row, not when the upstream observed
    # anything. The TTL is still enforced against it -- retrieval age is a real
    # and useful bound -- but it is reported as retrieval time, and observed_at
    # stays null, because the report it came from never carried one.
    state = assess(row.get("created_at"), max_age=LIVE_CACHE_MAX_AGE)
    retrieved_at = state["observed_at"]
    position = _json_column(row.get("creator_position"))
    snipe = _json_column(row.get("launch_snipe"))
    history = _json_column(row.get("deployer_history"))
    result = with_identity({
        "ok": True,
        "address": row.get("contract_address") or address,
        "chain": "solana",
        "risk_score": round(float(risk_value)) if risk_value is not None else None,
        "label": row.get("label") or "UNKNOWN",
        "rugcheck_score": row.get("rugcheck_score"),
        "risk_flags": flags,
        "token_name": row.get("token_name"),
        "token_symbol": row.get("token_symbol"),
        "source": "live_cache",
        "scanned_at": None,
        "observed_at": None,
        "retrieved_at": retrieved_at,
        "fetched_at": now_utc().isoformat(),
        "data_freshness": state["freshness"],
        "retrieval_age_seconds": state["age_seconds"],
        "age_seconds": None,
        "observation_coverage": "RETRIEVAL_TIME_ONLY",
        "observation_coverage_note": (
            "Cached from an upstream report that carries no observation "
            "timestamp. retrieval_age_seconds is the age of our copy, not of "
            "the evidence."
        ),
        # The position stored with the row, placed before the evidence split
        # is built so the split can see it.
        **({"creator_position": position} if isinstance(position, dict) else {}),
        **({"launch_snipe": snipe} if isinstance(snipe, dict) else {}),
        **({"deployer_history": history} if isinstance(history, dict) else {}),
    })
    if is_servable_as_current(state):
        return result
    return with_identity(withhold_verdict(result, state))


@app.get("/")
def service_info():
    return jsonify(
        {
            "ok": True,
            "name": "RugBuster Solana API",
            "version": "rugbuster-solana-api-v2",
            "chain": "solana",
            "mode": "collector_cache_plus_live_rugcheck",
            "endpoints": {
                "health": "/health",
                "score": "/score?address=<solana_mint>",
                **(
                    {"paid_score": f"{x402_solana.PAID_PATH}?address=<solana_mint>"}
                    if X402_ACTIVE
                    else {}
                ),
            },
            "x402": X402_SETTINGS.public_status() if X402_ACTIVE else {"enabled": False},
        }
    )


WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "").strip()
IPFS_GATEWAYS = (
    "https://gateway.pinata.cloud/ipfs/",
    "https://ipfs.io/ipfs/",
    "https://dweb.link/ipfs/",
)
_token_meta_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_token_meta_lock = threading.Lock()
TOKEN_META_TTL_SECONDS = 6 * 3600


def image_candidates(url: str | None) -> list[str]:
    """Where a browser can try to load a token image, best first.

    Metadata images mostly live on IPFS, and any one public gateway is often
    slow or rate-limited, so the same CID is offered through several.
    """
    if not url or not isinstance(url, str):
        return []
    url = url.strip()
    cid_path = None
    if url.startswith("ipfs://"):
        cid_path = url[len("ipfs://"):].lstrip("/")
        if cid_path.startswith("ipfs/"):
            cid_path = cid_path[len("ipfs/"):]
    elif "/ipfs/" in url:
        cid_path = url.split("/ipfs/", 1)[1]
    if cid_path:
        return [gateway + cid_path for gateway in IPFS_GATEWAYS]
    return [url] if url.startswith("https://") else []


def fetch_token_meta(address: str) -> dict[str, Any]:
    """Name, symbol and image from the chain's metadata (Helius DAS getAsset)."""
    now = time.time()
    with _token_meta_lock:
        hit = _token_meta_cache.get(address)
        if hit and now - hit[0] < TOKEN_META_TTL_SECONDS:
            return hit[1]
    meta: dict[str, Any] = {"address": address, "image": None, "image_candidates": []}
    if SOLANA_RPC_URL:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": "meta", "method": "getAsset", "params": {"id": address}}
        ).encode()
        req = Request(SOLANA_RPC_URL, data=body, headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=6) as response:
                asset = (json.load(response) or {}).get("result") or {}
            content = asset.get("content") or {}
            links = content.get("links") or {}
            files = content.get("files") or []
            image = links.get("image") or (files[0].get("uri") if files else None)
            info = content.get("metadata") or {}
            meta.update(
                {
                    "name": info.get("name"),
                    "symbol": info.get("symbol"),
                    "image": image,
                    "image_candidates": image_candidates(image),
                }
            )
        except (HTTPError, URLError, TimeoutError, ValueError, OSError):
            pass
    with _token_meta_lock:
        _token_meta_cache[address] = (now, meta)
        if len(_token_meta_cache) > 2000:
            _token_meta_cache.pop(next(iter(_token_meta_cache)))
    return meta


@app.get("/token-meta")
def token_meta():
    address = str(request.args.get("address") or "").strip()
    if not is_valid_solana_mint(address):
        return jsonify({"ok": False, "error": "invalid solana mint address"}), 400
    response = jsonify({"ok": True, **fetch_token_meta(address)})
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


TOKEN_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml"}
TOKEN_IMAGE_MAX_BYTES = 2_000_000


def _is_public_https(url: str) -> bool:
    """Only fetch https URLs whose host resolves to public addresses.

    The image URL comes from token metadata, which anyone who mints a token
    writes, so it must never reach an internal address on our side.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


class _PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_public_https(newurl):
            raise URLError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_image_opener = build_opener(_PublicRedirects())


def fetch_public_image(url: str) -> tuple[bytes, str] | None:
    if not _is_public_https(url):
        return None
    req = Request(url, headers={"User-Agent": "RugBuster/1.0 (+https://rugbuster.io)", "Accept": "image/*"})
    try:
        with _image_opener.open(req, timeout=6) as response:
            ctype = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype not in TOKEN_IMAGE_TYPES:
                return None
            body = response.read(TOKEN_IMAGE_MAX_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, ValueError, OSError):
        return None
    if not body or len(body) > TOKEN_IMAGE_MAX_BYTES:
        return None
    return body, ctype


@app.get("/token-image")
def token_image():
    """The token's own image, served with CORS so a page can draw it as particles.

    Many image hosts send no CORS header, and a canvas cannot read pixels from
    such an image. Only the image named in the mint's metadata is fetched.
    """
    address = str(request.args.get("address") or "").strip()
    if not is_valid_solana_mint(address):
        return jsonify({"ok": False, "error": "invalid solana mint address"}), 400
    for url in fetch_token_meta(address).get("image_candidates") or []:
        got = fetch_public_image(url)
        if not got:
            continue
        body, ctype = got
        response = make_response(body)
        response.headers["Content-Type"] = ctype
        response.headers["Cache-Control"] = "public, max-age=86400"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # an SVG opened directly must not run anything on this origin
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"
        return response
    return jsonify({"ok": False, "error": "no readable image for this token"}), 404


def _span(seconds: float) -> str:
    if seconds < 90:
        return f"{round(seconds)}s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    if seconds < 172800:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} days"


def feed_reason(position: Any, snipe: Any) -> str | None:
    """One line on why a token in the feed stands out, from fields already stored."""
    position = position if isinstance(position, dict) else {}
    snipe = snipe if isinstance(snipe, dict) else {}
    share = position.get("share_at_creation_pct")
    if not isinstance(share, (int, float)):
        share = position.get("peak_share_pct")
    if position.get("status") == "sold" and isinstance(share, (int, float)) and share >= 1:
        after = position.get("sold_after_seconds")
        when = f" {'within' if position.get('sold_after_is_upper_bound') else 'after'} {_span(after)}" if isinstance(after, (int, float)) else ""
        return f"Creator bought {share:.1f}% at creation and sold it{when}."
    bought, held = snipe.get("early_bought_pct"), snipe.get("early_held_now_pct")
    if isinstance(bought, (int, float)) and isinstance(held, (int, float)) and bought >= 10 and held <= bought * 0.2:
        return f"Wallets bought {bought:.1f}% in the first {snipe.get('window_seconds') or 5}s and sold it."
    if snipe.get("status") == "sniped":
        return f"{snipe.get('buyers_within_window')} wallets bought in the first {snipe.get('window_seconds')}s."
    if position.get("status") == "holding" and isinstance(share, (int, float)) and share >= 1:
        return f"Creator still holds {share:.1f}% bought at creation."
    if position.get("status") == "pooled":
        return "Creator put the supply into a pool themselves; they can take it back."
    return None


_feed_cache: dict[str, Any] = {"at": 0.0, "items": []}
_feed_lock = threading.Lock()


@app.get("/feed")
def feed():
    """The latest tokens anyone scanned here, newest first, one row per token.

    Only what /score already answered and stored: verdict, score, name and a
    one-line reason. Nothing about who asked.
    """
    with _feed_lock:
        if time.time() - _feed_cache["at"] < 30:
            items = _feed_cache["items"]
        else:
            items = None
    if items is None:
        with db_connect() as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT * FROM (
                      SELECT DISTINCT ON (contract_address)
                             contract_address, label, risk_score, token_name, token_symbol,
                             created_at, creator_position, launch_snipe
                      FROM solana_live_cache
                      WHERE created_at >= now() - interval '48 hours'
                      ORDER BY contract_address, created_at DESC
                    ) latest
                    ORDER BY created_at DESC
                    LIMIT 50
                    """
                )
                rows = cursor.fetchall()
        items = [
            {
                "address": row["contract_address"],
                "label": row["label"],
                "risk_score": float(row["risk_score"]) if row["risk_score"] is not None else None,
                "name": row["token_name"],
                "symbol": row["token_symbol"],
                "scanned_at": row["created_at"].isoformat(),
                "reason": feed_reason(row["creator_position"], row["launch_snipe"]),
            }
            for row in rows
        ]
        with _feed_lock:
            _feed_cache.update({"at": time.time(), "items": items})
    label = str(request.args.get("label") or "").upper()
    if label in {"DANGER", "WARN", "GOOD"}:
        items = [item for item in items if item["label"] == label]
    response = jsonify({"ok": True, "items": items[:50]})
    response.headers["Cache-Control"] = "public, max-age=30"
    return response


@app.get("/perks")
def perks():
    """What a wallet unlocks in the app: Pro for SKR or Seeker Genesis Token holders.

    A read of public balances, nothing more: no signature is verified here and
    nothing of value is paid out on it, so a wrong answer costs at most a perk.
    """
    wallet = str(request.args.get("wallet") or "").strip()
    if not is_valid_solana_mint(wallet):
        return jsonify({"ok": False, "error": "invalid wallet address"}), 400
    result = perks_module.perks_for(wallet)
    response = jsonify({"ok": True, **result})
    response.headers["Cache-Control"] = "private, max-age=300"
    return response, (200 if result.get("checked") else 503)


@app.get("/shield")
def shield_page():
    """Creator Trace: the browser front end for /score and /x402/score."""
    return send_from_directory(WEB_DIR, "shield.html")


@app.get("/trace3d.js")
def shield_trace3d():
    """The 3D scene Creator Trace loads; the page keeps a 2D trace without WebGL."""
    response = send_from_directory(WEB_DIR, "trace3d.js", mimetype="text/javascript")
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


# --- push alerts: the phone is told the moment a tracked creator sells --------

push_store = push_alerts.Store(db_connect)
DEVICE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_:\-]{20,4096}$")


def _watch_body() -> tuple[str, str] | None:
    body = request.get_json(silent=True) or {}
    device = str(body.get("device_token") or "").strip()
    mint = str(body.get("mint") or "").strip()
    if not DEVICE_TOKEN_RE.fullmatch(device) or not is_valid_solana_mint(mint):
        return None
    return device, mint


@app.post("/watch")
def watch():
    parsed = _watch_body()
    if parsed is None:
        return jsonify({"ok": False, "error": "device_token and a solana mint are required"}), 400
    device, mint = parsed
    # Read the creator and their share from the same answer the app shows.
    answer = app.test_client().get(f"/score?address={quote(mint)}").get_json(silent=True) or {}
    position = answer.get("creator_position") or {}
    creator = position.get("creator")
    share = position.get("current_share_pct")
    if share is None:
        share = position.get("share_at_creation_pct")
    if position.get("status") != "holding" or not creator or not isinstance(share, (int, float)) or share <= 0:
        return jsonify({"ok": True, "watching": False, "mint": mint,
                        "reason": f"creator position is {position.get('status') or 'unknown'}; nothing to watch for a sale"})
    try:
        outcome = push_store.add(device, mint, creator, answer.get("token_symbol"), float(share))
    except Exception:
        return jsonify({"ok": False, "error": "watch store unavailable"}), 503
    if outcome == "limit":
        return jsonify({"ok": False, "error": f"at most {push_alerts.MAX_WATCHES_PER_DEVICE} tracked tokens per device"}), 429
    if outcome == "added_new_creator":
        push_alerts.mark_webhook_dirty()
    return jsonify({"ok": True, "watching": True, "mint": mint, "creator": creator, "share_pct": round(float(share), 3)})


@app.post("/app/event")
def app_event():
    """Anonymous usage counts from the phone app (see app_events.py). Never fails the app."""
    parsed = app_events.parse(request.get_json(silent=True))
    if parsed is None:
        return jsonify({"ok": False, "error": "unknown event"}), 400
    try:
        app_events.record(db_connect, *parsed)
    except Exception:
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True})


@app.post("/unwatch")
def unwatch():
    parsed = _watch_body()
    if parsed is None:
        return jsonify({"ok": False, "error": "device_token and a solana mint are required"}), 400
    try:
        push_store.remove(*parsed)
    except Exception:
        return jsonify({"ok": False, "error": "watch store unavailable"}), 503
    return jsonify({"ok": True, "watching": False, "mint": parsed[1]})


@app.post("/hooks/helius")
def helius_hook():
    secret = push_alerts.webhook_secret()
    if not secret or request.headers.get("Authorization", "") != secret:
        return jsonify({"ok": False}), 401
    payload = request.get_json(silent=True)
    try:
        creators = sorted(push_alerts.creators_in(payload) & set(push_store.active_creators()))
        sent = push_alerts.check(push_store, creators) if creators else 0
        if creators and not sent:
            push_alerts.recheck_later(push_store, creators)
    except Exception:
        return jsonify({"ok": False}), 503
    return jsonify({"ok": True, "creators": len(creators), "sent": sent})


if DATABASE_URL and os.getenv("PUSH_ALERTS_ENABLED", "1") != "0" and push_alerts.service_account():
    push_alerts.start_background(push_store)


@app.get("/health")
def health():
    try:
        with db_connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        return jsonify({
            "ok": True,
            "database": "connected",
            "chain": "solana",
            **build_identity(SCORING_VERSION),
        })
    except Exception:
        return jsonify({
            "ok": False,
            "database": "unavailable",
            "chain": "solana",
            **build_identity(SCORING_VERSION),
        }), 503


@app.get("/score")
def score():
    address = str(request.args.get("address") or "").strip()
    if not is_valid_solana_mint(address):
        return jsonify(with_identity({"ok": False, "error": "invalid solana mint address"})), 400

    try:
        row = fetch_latest_scan(address)
    except Exception:
        return (
            jsonify(
                with_identity({
                    "ok": False,
                    "error": "intelligence db unavailable",
                    "source": "db_error",
                })
            ),
            503,
        )

    if row is None:
        try:
            ensure_live_cache_schema()
            cached_live = fetch_live_cache(address)
        except Exception:
            return jsonify(cache_miss_response(address, "live_scan_unavailable"))

        if cached_live is not None:
            return jsonify(live_cache_result(cached_live, address))

        report = request_live_rugcheck(address)
        if report is None:
            return jsonify(cache_miss_response(address, "live_scan_unavailable"))

        launch_origin.fill_creator(report)
        position = creator_position_module.from_report(report)
        snipe = launch_snipe_module.from_report(report)
        history = creator_history_from_scans(report.get("creator") or position.get("creator"), address)
        result = score_live_rugcheck_report(report, history=history, position=position, snipe=snipe)
        result["creator_position"] = position
        result["launch_snipe"] = snipe
        if history:
            result["deployer_history"] = history
        _live_observed = now_utc().isoformat()
        try:
            insert_live_cache(address, result, report)
        except Exception:
            # The verdict is still valid, but the next request may need to rescan.
            pass
        result.update(
            {
                "ok": True,
                "address": address,
                "chain": "solana",
                "source": "live_rugcheck",
                **retrieval_times(),
                **build_identity(SCORING_VERSION),
            }
        )
        attach_chain_checks(result)
        attach_name_copies(result)
        result["evidence"] = build_evidence(result, report)
        result.update(describe(result))
        return jsonify(result)

    # A stored risk_percent was produced by whichever rules wrote the row, and
    # today's collector records carry no version at all -- fifty keys in a live
    # sample, not one of them naming a scorer. Serving that number under the
    # running scoring_version would claim a provenance we cannot support.
    #
    # Three options in order, per the agreed acceptance: recompute from the
    # record's own raw signals if they are adequate; otherwise refresh; and only
    # if that fails, withhold. Recomputation is preferred because the evidence is
    # already in hand and it costs no upstream call.
    #
    # A stored *label* inherits exactly as a stored number does -- with no
    # precomputed score and no usable evidence, `derive_score` maps the label
    # the previous run wrote -- so the ladder turns on whether the verdict can be
    # derived here, not on which field the old verdict happened to sit in.
    record = _record_of(row)
    source_version = stored_scoring_version(record)
    provenance_known = source_version == SCORING_VERSION

    if provenance_known:
        result = score_scan_row(row)
        verdict_provenance = "current_rules"
    elif has_recomputable_evidence(record):
        result = score_scan_row(row, trust_stored_score=False)
        verdict_provenance = "recomputed_from_raw_evidence"
    else:
        result = score_scan_row(row)
        verdict_provenance = "inherited_unknown_version"

    # Evidence age and verdict provenance are separate axes and a row can fail
    # either. Overwriting the freshness state with a provenance verdict lost the
    # first: an undated row with an unversioned score is both, and a reader
    # needs both reasons.
    state = assess(row.get("created_at"))
    inherited_unknown = verdict_provenance == "inherited_unknown_version"
    # What the row recorded about the creator. `derive_score` already applied
    # its floors to the stored verdict above; carrying the block here lets the
    # evidence split report the history instead of calling it uncollected, and
    # lets a refresh below keep it when the rest of the row is too old to serve.
    history = deployer_history_from_record(record)
    if history:
        result["deployer_history"] = history_block(history, state)
    result.update(
        {
            "ok": True,
            "address": row.get("contract_address") or address,
            "chain": "solana",
            "source": "postgres_cache",
            # Kept for existing integrators; observed_at is the precise name.
            "scanned_at": state["observed_at"],
            "observed_at": state["observed_at"],
            "fetched_at": now_utc().isoformat(),
            "data_freshness": state["freshness"],
            "age_seconds": state["age_seconds"],
            "verdict_provenance": verdict_provenance,
            "source_scoring_version": source_version,
            **build_identity(SCORING_VERSION),
        }
    )

    if is_servable_as_current(state) and not inherited_unknown:
        # Through with_identity like every other exit, so no path can quietly
        # skip the evidence split by building its response inline.
        return jsonify(with_identity(result))

    if inherited_unknown and is_servable_as_current(state):
        # The evidence is current; only the number's provenance is not. Say so
        # rather than reporting a staleness that is not the problem.
        state = {
            **state,
            "reason": (
                "stored score carries no scoring version and the record has no "
                "raw evidence to recompute from"
            ),
        }

    # The observation is too old, undated or impossible. Replace it with a
    # current reading if one can be had, and prefer an already-cached live
    # result over another upstream call: the stale collector row does not go
    # away, so without this every subsequent request re-fetches the same token
    # and an upstream outage returns UNKNOWN while valid recent evidence sits
    # in the cache unread.
    refreshed = refresh_stale_record(address, state, history)
    if refreshed is not None:
        return jsonify(refreshed)

    return jsonify(with_identity(withhold_verdict(result, state)))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))


# --- x402 pay-per-scan on Solana -------------------------------------------
#
# Same answer as /score, sold per request in USDC on Solana. The free route is
# untouched. A misconfigured deploy must not take the free API down with it,
# so a settings error disables only the paid route and says why in the log.

X402_SETTINGS = x402_solana.X402Settings.from_env()
X402_ACTIVE = False
_settlements_ready = False
_settlements_lock = threading.Lock()


def record_settlement(record: dict[str, Any]) -> None:
    """Append to the shared x402 ledger that the Base service already writes.

    One table for every chain: `network` tells Solana from Base, and `tier`
    names the product that was sold.
    """
    global _settlements_ready
    with db_connect() as connection:
        with connection.cursor() as cursor:
            if not _settlements_ready:
                with _settlements_lock:
                    cursor.execute(
                        """
                        CREATE TABLE IF NOT EXISTS x402_settlements (
                            id BIGSERIAL PRIMARY KEY,
                            settled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                            network TEXT,
                            payer TEXT,
                            pay_to TEXT,
                            asset TEXT,
                            amount_atomic NUMERIC,
                            tier TEXT,
                            route TEXT,
                            transaction TEXT
                        )
                        """
                    )
                    _settlements_ready = True
            cursor.execute(
                """
                INSERT INTO x402_settlements
                    (settled_at, network, payer, pay_to, asset, amount_atomic, tier, route, transaction)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    record["recorded_at"],
                    record.get("network"),
                    record.get("payer"),
                    record.get("pay_to"),
                    record.get("asset"),
                    None if record.get("amount") is None else str(record["amount"]),
                    x402_solana.LEDGER_TIER,
                    record.get("route"),
                    record.get("transaction"),
                ),
            )
        connection.commit()


@app.get(x402_solana.PAID_PATH)
def paid_score():
    if not X402_ACTIVE:
        return jsonify({"ok": False, "error": "not found"}), 404
    response = make_response(score())
    if response.status_code >= 400:
        return response
    payload = response.get_json(silent=True) or {}
    if x402_solana.is_chargeable(payload):
        return response
    # No verdict to sell. A 5xx keeps the middleware from settling the payment.
    payload["x402"] = {
        "charged": False,
        "reason": "No verdict was available for this token, so the payment was not settled.",
    }
    return jsonify(payload), 503


if X402_SETTINGS.enabled:
    try:
        x402_solana.install(app, X402_SETTINGS, record=record_settlement)
        X402_ACTIVE = True
    except Exception as exc:  # noqa: BLE001
        print(f"x402 paid route disabled: {exc}", file=sys.stderr)
