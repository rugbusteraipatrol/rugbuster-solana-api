"""What the scanner actually saw, split into claims that can each be checked.

The Avalanche twin of this module exists for the same reason: a single score
answers "how worried should I be" while hiding which question it answered. What
the mint's authorities can do, what the market looks like, who the issuer is and
what the creator has done before move independently and mean different things.

**Derived from what this service actually has, not from the Avalanche shape.**
That distinction is not pedantry. `withhold_verdict` was written here and reused
there against a response carrying `rug_score` and `rug_status`; it blanked the
two fields its author had in mind and left the stale verdict readable in the
others. Copying field names across services is how that happened, so every
dimension below reads Solana's own vocabulary -- the flags this service emits
and the RugCheck report it fetches -- and reports UNKNOWN where this service
simply does not have the input.

The most consequential of those is `creator_history`. This service performs no
deployer lookup of its own; what it can report is what the collector recorded
when it traced the creator of a mint it scanned, carried in the response as
`deployer_history`. Where no such record exists the dimension reports
NOT_COLLECTED rather than an empty record: a deployer with a long history of
rugs and one nobody has ever seen must not produce the same reassuring answer,
and the absence should be visible in the response instead of being inferable
only by reading the source.

Additive by construction: no verdict is read or written here, pinned by a test.
"""

from __future__ import annotations

from typing import Any

OK = "OK"
UNKNOWN = "UNKNOWN"
NOT_COLLECTED = "NOT_COLLECTED"
PARTIAL = "PARTIAL"

# Flags this service emits, or normalises out of a RugCheck report, that
# describe a power the mint's controller holds.
AUTHORITY_FLAGS = {
    "mint_authority_active": "mint",
    "mint_authority_still_enabled": "mint",
    "freeze_authority_active": "freeze",
    "freeze_authority_still_enabled": "freeze",
    "balance_mutable_authority": "balance_mutable",
    "non_transferable": "non_transferable",
}

# Flags about how supply is distributed. Kept apart from authorities because
# they answer a different question and, crucially, because "concentrated" is
# not made harmless by a recognised issuer.
IDENTIFIED_HOLDER_PREFIX = "concentration_held_by_"

DISTRIBUTION_FLAGS = {
    "single_holder_ownership",
    "top_10_holders_high_ownership",
    "high_holder_concentration",
    "high_ownership",
}

METADATA_FLAGS = {"mutable_metadata", "missing_file_metadata"}

# Raw account fields naming an authority, and the power each one carries.
RAW_AUTHORITY_FIELDS = {
    "mintAuthority": "mint",
    "freezeAuthority": "freeze",
    "updateAuthority": "update",
    # Token-2022 extensions, as read by chain_checks: a permanent delegate can
    # move any holder's balance; non-transferable locks it in place.
    "permanentDelegate": "balance_mutable",
    "nonTransferable": "non_transferable",
}

# Every power we know how to look for. An authority absent from a reading is
# UNKNOWN, never assumed revoked.
KNOWN_AUTHORITIES = sorted(set(RAW_AUTHORITY_FIELDS.values()) | set(AUTHORITY_FLAGS.values()))

PRESENT = "PRESENT"
ABSENT = "ABSENT"


def _flags(payload: dict[str, Any]) -> list[str]:
    flags = payload.get("risk_flags") or []
    if isinstance(flags, str):
        return []
    return [str(flag) for flag in flags]


def authority_readings(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, str]:
    """Per-authority reading: PRESENT, ABSENT or UNKNOWN.

    Field presence carries three distinct meanings and the first version of
    this collapsed them into `bool(token)`. A token object holding nothing but
    `decimals` reported the whole account as read, and an explicit
    `mintAuthority` address vanished whenever no flag happened to mention it.

      key missing   -> UNKNOWN. Nothing was said about this power.
      value is None -> ABSENT.  The account says it is revoked.
      an address    -> PRESENT. Someone holds it.

    Flags add positive evidence only. An authority nobody flagged is not
    thereby revoked -- absence of a flag is absence of a statement, and
    treating it as a denial is how a reading of "we did not check" becomes
    "there is nothing there".
    """
    readings = {name: UNKNOWN for name in KNOWN_AUTHORITIES}

    token = (report or {}).get("token")
    if isinstance(token, dict):
        for field, authority in RAW_AUTHORITY_FIELDS.items():
            if field not in token:
                continue
            readings[authority] = ABSENT if token[field] is None else PRESENT

    # Our own read of the mint account (chain_checks) answers what the report
    # did not carry. It fills unread powers only; it never overrides a report.
    chain_raw = (((payload.get("chain_checks") or {}).get("contract") or {}).get("raw_fields")) or {}
    if isinstance(chain_raw, dict):
        for field, authority in RAW_AUTHORITY_FIELDS.items():
            if field in chain_raw and readings[authority] == UNKNOWN:
                readings[authority] = ABSENT if chain_raw[field] is None else PRESENT

    for flag in _flags(payload):
        authority = AUTHORITY_FLAGS.get(flag)
        if authority:
            # Positive evidence wins over an unread field, and over a raw null
            # it disagrees with: a contradiction is not a reason to report the
            # reassuring half.
            readings[authority] = PRESENT

    return readings


def technical_controls(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Powers the mint's controller holds, whoever they are.

    Reported whether or not `issuer_identity` recognises the mint. A curated
    identity explains why an authority exists; it does not remove a holder's
    exposure to it. Scoring the two together is what produced DANGER on
    JitoSOL and Jupiter's own LP token while memecoins passed -- the flags were
    right, reading them as a rug verdict was not.

    Coverage is reported per authority rather than as one boolean for the
    account, because a partial reading is the normal case and rounding it up to
    "checked" is the failure this dimension exists to avoid.
    """
    readings = authority_readings(payload, report)
    metadata = sorted(flag for flag in _flags(payload) if flag in METADATA_FLAGS)

    active = sorted(name for name, value in readings.items() if value == PRESENT)
    revoked = sorted(name for name, value in readings.items() if value == ABSENT)
    unread = sorted(name for name, value in readings.items() if value == UNKNOWN)

    if not unread:
        status = OK
    elif active or revoked:
        status = PARTIAL
    else:
        status = UNKNOWN

    return {
        "status": status,
        "authority_readings": readings,
        "active_authorities": active,
        "revoked_authorities": revoked,
        "unread_authorities": unread,
        "metadata_flags": metadata,
        "note": (
            "Powers held now. Legitimate for some asset classes -- a bridge must "
            "mint, a regulated stablecoin must be able to freeze -- and still "
            "exposure for a holder. issuer_identity never cancels this. An "
            "authority under unread_authorities was not checked; it is not "
            "reported as revoked."
        ),
    }


def distribution(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """How supply is spread, and whether we established who holds it.

    Separate from `technical_controls` on purpose. Concentration was folded in
    with administrative flags once already, on the assumption that on a large
    token the top holders are pools and bridges. That was an assumption, never
    a check: no ownership was established anywhere. Until it is, concentration
    is reported and not explained away.
    """
    flags = _flags(payload)
    signals = sorted(flag for flag in flags if flag in DISTRIBUTION_FLAGS)
    holders = (report or {}).get("totalHolders")

    # Scoring names a concentrated holder only when the address is derivable
    # from an already-curated mint's authority. That derivation is the only
    # thing that turns "unidentified" into "identified" here; a large holder
    # count still does not.
    identified = sorted(
        flag[len(IDENTIFIED_HOLDER_PREFIX):]
        for flag in flags if flag.startswith(IDENTIFIED_HOLDER_PREFIX)
    )

    return {
        "status": OK if signals or holders is not None else UNKNOWN,
        "concentration_signals": signals,
        "total_holders": holders,
        "owners_identified": bool(identified),
        "identified_holders": identified,
        "note": (
            "Concentration held by: " + ", ".join(identified) + ". Named, which "
            "is not the same as safe: each is a program-derived address with no "
            "private key, and the program governing it can itself be "
            "upgradeable, so the control chain may end at a key nobody here has "
            "identified. See KNOWN_PROTOCOL_VAULTS for the recorded chain."
            if identified else
            "Who the concentrated holders are has not been established. A high "
            "holder count does not make concentration benign."
        ),
    }


def market(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Liquidity as reported by the upstream source, or UNKNOWN."""
    liquidity = (report or {}).get("totalMarketLiquidity")
    holders = (report or {}).get("totalHolders")
    if liquidity is None and holders is None:
        return {
            "status": UNKNOWN,
            "liquidity_usd": None,
            "total_holders": None,
            "note": "No market figures on this path; the cached verdict does not carry them.",
        }
    return {
        "status": OK,
        "liquidity_usd": liquidity,
        "total_holders": holders,
        "source": "rugcheck",
        "note": "Reported by RugCheck, not independently verified on chain.",
    }


def issuer_identity(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether the mint is on our curated canonical list.

    Deliberately blind to holder count and liquidity. Size is not identity, and
    treating it as identity is precisely how an unverified mint with both
    authorities live and concentrated ownership reached a clean verdict in the
    frozen PR #4.
    """
    recognised = "known_canonical_solana_mint" in _flags(payload)
    if recognised:
        return {
            "status": OK,
            "recognised": True,
            "basis": "curated_list",
            "note": "On our curated list of canonical Solana mints.",
        }
    return {
        "status": UNKNOWN,
        "recognised": False,
        "basis": "curated_list",
        "note": (
            "Not on the curated list. The issuer is unestablished here, which is "
            "the common case and not an accusation."
        ),
    }


def creator_history(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """What is on record about the creator, or the plain fact that nothing is.

    This service performs no deployer lookup of its own. When the collector
    traced the creator of this mint, that record travels in the payload as
    `deployer_history` and is reported here. Otherwise the dimension is
    uncollected: a creator with a long record of rugs and one nobody has ever
    seen must not produce the same answer, and reporting an empty record would
    present that absence as a clean one.
    """
    history = payload.get("deployer_history")
    if not isinstance(history, dict):
        return {
            "status": NOT_COLLECTED,
            "creator": None,
            "prior_tokens_scanned_by_us": None,
            "confirmed_incidents": {"count": None, "status": NOT_COLLECTED},
            "note": (
                "No deployer history is on record for this mint. Absent coverage, "
                "not an absence of incidents."
            ),
        }
    prior = history.get("prior_rugs_on_record")
    scanned = history.get("prior_tokens_scanned_by_us")
    if history.get("source") == "solana_scans_by_creator":
        # Read live from our own table for a mint the collector never scanned.
        # Zero earlier tokens is what we saw, not what the creator did: the
        # collector sees part of the launches, so that case stays PARTIAL and
        # the question stays listed.
        return {
            "status": OK if isinstance(scanned, int) and scanned > 0 else PARTIAL,
            "creator": history.get("creator"),
            "prior_tokens_scanned_by_us": scanned,
            "prior_rugs_on_record": prior,
            "creator_rug_rate": None,
            "funding_hops": None,
            "observed_at": history.get("observed_at"),
            "source": history.get("source"),
            "confirmed_incidents": {
                "count": prior,
                "status": OK if isinstance(prior, (int, float)) and prior >= 1 else PARTIAL,
            },
            "note": (
                f"{scanned or 0} earlier token(s) by this creator in our records, "
                f"{prior or 0} of them labelled DANGER when scanned. We record part "
                "of the launches, not all of them."
            ),
        }
    return {
        "status": OK,
        "creator": history.get("creator"),
        "prior_tokens_scanned_by_us": None,
        "prior_rugs_on_record": prior,
        "creator_rug_rate": history.get("creator_rug_rate"),
        "funding_hops": history.get("funding_hops"),
        "observed_at": history.get("observed_at"),
        "source": history.get("source"),
        # A count of one or more is a finding. A count of zero says only that
        # the tokens the collector traced had not rugged when it looked, which
        # is coverage, not clearance, so the gap stays listed.
        "confirmed_incidents": {
            "count": prior,
            "status": OK if isinstance(prior, (int, float)) and prior >= 1 else PARTIAL,
        },
        "note": (
            "Recorded by the collector when it traced this creator's earlier "
            "tokens. A history of rugs is a finding about the deployer, not a "
            "measurement of this token's current market."
        ),
    }


def coverage(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """How current the evidence is, and where the verdict came from."""
    flags = _flags(payload)
    provenance = next(
        (flag for flag in flags if flag.startswith("verdict_")),
        None,
    )
    return {
        "status": OK if payload.get("data_freshness") else UNKNOWN,
        "data_freshness": payload.get("data_freshness"),
        # Each moment under its own name, matching the Avalanche service's
        # vocabulary so one contract reads the same on both. `observed_at` is
        # null on every upstream-derived path here: RugCheck's report carries no
        # observation time, so we know when we retrieved it and not when it was
        # gathered.
        "observed_at": payload.get("observed_at"),
        "retrieved_at": payload.get("retrieved_at"),
        "computed_at": payload.get("computed_at"),
        "fetched_at": payload.get("fetched_at"),
        "observation_coverage": payload.get("observation_coverage"),
        "age_seconds": payload.get("age_seconds"),
        "retrieval_age_seconds": payload.get("retrieval_age_seconds"),
        "source": payload.get("source"),
        "verdict_provenance": provenance,
        "note": (
            "observed_at is when the evidence was gathered; fetched_at when this "
            "response was built. verdict_provenance says whether the number was "
            "recomputed or inherited from a stored row."
        ),
    }


def creator_position(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """What the creator bought when they made the token, and whether they still
    hold it. Read from chain on the live path (see creator_position.py). A
    stored collector row never carries it, and a failed lookup is reported as
    a gap, not as an empty position."""
    position = payload.get("creator_position")
    if not isinstance(position, dict) or position.get("status") in {None, "unavailable"}:
        reason = position.get("reason") if isinstance(position, dict) else None
        return {
            "status": NOT_COLLECTED,
            "creator": position.get("creator") if isinstance(position, dict) else None,
            "reason": reason,
            "note": (
                "The creator's own position in this token was not read. Absent "
                "coverage, not an absent position."
            ),
        }
    return {
        "status": OK,
        "creator": position.get("creator"),
        "position": position.get("status"),
        "share_at_creation_pct": position.get("share_at_creation_pct"),
        "peak_share_pct": position.get("peak_share_pct"),
        "current_share_pct": position.get("current_share_pct"),
        "sold_pct_of_peak": position.get("sold_pct_of_peak"),
        "sold_after_seconds": position.get("sold_after_seconds"),
        "observed_at": position.get("observed_at"),
        "source": position.get("source"),
        "base_rate": position.get("base_rate"),
        "note": (
            "The creator's own wallet only. Side wallets funded by the creator "
            "are not traced here, so 'none' means this wallet never held the "
            "token, not that nobody connected to the creator did."
        ),
    }


def launch(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Who first held the token in the seconds after its creation. Read from
    chain on the live path (see launch_snipe.py); a stored collector row never
    carries it, and a token older than its readable window is a gap."""
    snipe = payload.get("launch_snipe")
    if not isinstance(snipe, dict) or snipe.get("status") in {None, "unavailable"}:
        return {
            "status": NOT_COLLECTED,
            "reason": snipe.get("reason") if isinstance(snipe, dict) else None,
            "note": "The launch's first seconds were not read. Absent coverage, not a clean launch.",
        }
    return {
        "status": OK,
        "launch": snipe.get("status"),
        "buyers_within_window": snipe.get("buyers_within_window"),
        "window_seconds": snipe.get("window_seconds"),
        "bot_wallets_among_checked": snipe.get("bot_wallets_among_checked"),
        "wallets_checked": snipe.get("wallets_checked"),
        "creation_time": snipe.get("creation_time"),
        "observed_at": snipe.get("observed_at"),
        "source": snipe.get("source"),
        "study": snipe.get("study"),
        "note": (
            "Distinct wallets that first held the token within the window after "
            "creation, the creator and the pool account excluded. A bot wallet is "
            "one with over 1,000 transactions on record."
        ),
    }


DIMENSIONS = {
    "technical_controls": technical_controls,
    "distribution": distribution,
    "market": market,
    "issuer_identity": issuer_identity,
    "creator_history": creator_history,
    "creator_position": creator_position,
    "launch": launch,
    "coverage": coverage,
}


def build_evidence(payload: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """The eight dimensions, each derived only from its own inputs.

    `report` is the raw upstream response where the caller has one. Without it
    the market and account-level readings are UNKNOWN rather than inferred from
    the verdict, because a cached row genuinely does not carry them.
    """
    return {name: builder(payload, report) for name, builder in DIMENSIONS.items()}
