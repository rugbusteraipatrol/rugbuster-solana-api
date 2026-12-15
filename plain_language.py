"""Say, in a sentence, what was found and what could not be established.

The evidence block already carries all of this. It carries it as six nested
dimensions with statuses, and the top of the response says `WARN 69` and a list
of machine flags -- so a reader sees a warning and has no way to tell whether
we found something against the token or simply could not check.

Those are completely different answers and the response has to say which. Most
of what keeps a token out of GOOD here is the second kind: an authority whose
holder nobody has identified, a deployer history this service does not collect.
That is a limit of what we looked at. Printing it as an unexplained warning
invites the reader to supply a reason we never gave them, and the reason they
supply will be worse than the truth.

Nothing here judges. Every sentence is a restatement of a field computed
elsewhere, so this module cannot move a verdict.
"""

from __future__ import annotations

from typing import Any

AUTHORITY_WORDS = {
    "mint": "mint authority",
    "freeze": "freeze authority",
    "update": "metadata update authority",
    "balance_mutable": "balance-mutation authority",
    "non_transferable": "transfer-restriction setting",
}


def _dimension(evidence: dict[str, Any], name: str) -> dict[str, Any]:
    value = (evidence or {}).get(name)
    return value if isinstance(value, dict) else {}


def not_established(evidence: dict[str, Any]) -> list[str]:
    """Plainly: the questions this answer does not settle.

    Absence is listed, never implied. A dimension we did not read must appear
    here rather than being silently dropped -- which is the single mistake this
    scanner has made most often.
    """
    gaps: list[str] = []

    controls = _dimension(evidence, "technical_controls")
    identity = _dimension(evidence, "issuer_identity")
    issuer_known = identity.get("recognised") is True

    for authority in controls.get("active_authorities") or []:
        word = AUTHORITY_WORDS.get(authority, f"{authority} authority")
        if not issuer_known:
            gaps.append(f"who holds the {word}")
    for authority in controls.get("unread_authorities") or []:
        word = AUTHORITY_WORDS.get(authority, f"{authority} authority")
        gaps.append(f"whether the {word} is still held")

    if not issuer_known:
        gaps.append("who issued this token")

    distribution = _dimension(evidence, "distribution")
    if distribution.get("concentration_signals"):
        if not distribution.get("owners_identified"):
            gaps.append("who the largest holders are")
        else:
            # Naming the holder answers who holds it, not who can move it. The
            # vault is program-owned, and that program is upgradeable by a key
            # we have not identified, so the question moves rather than closing.
            gaps.append(
                "who controls the program holding the identified concentration"
            )

    creator = _dimension(evidence, "creator_history")
    if str(creator.get("status") or "").upper() in {"NOT_COLLECTED", "NOT_QUERIED", "FETCH_FAILED", "UNKNOWN", "PARTIAL"}:
        gaps.append("what this deployer's previous tokens did")

    incidents = creator.get("confirmed_incidents")
    if isinstance(incidents, dict) and str(incidents.get("status") or "").upper() != "OK":
        gaps.append("whether this token or its deployer has a confirmed incident on record")

    position = _dimension(evidence, "creator_position")
    if str(position.get("status") or "").upper() != "OK":
        gaps.append("what the creator did with their own allocation")

    launch = _dimension(evidence, "launch")
    if str(launch.get("status") or "").upper() != "OK":
        gaps.append("who bought in the first seconds after creation")

    seen: set[str] = set()
    return [gap for gap in gaps if not (gap in seen or seen.add(gap))]


# Three kinds of headline, and they must not be blurred:
#   FINDING  -- we found something about this token
#   REFUSAL  -- we decline to clear it, and that is our answer, not a gap
#   GAP      -- we could not check, which says nothing about the token
FINDING, REFUSAL, GAP = "FINDING", "REFUSAL", "GAP"


HISTORY_FLAGS = {"creator_history_of_rugged_tokens", "creator_rug_rate_high", "creator_rug_rate_elevated"}
POSITION_FLAGS = {"creator_holds_launch_allocation", "creator_sold_launch_allocation", "creator_seeded_own_pool"}


def _launch_dump_sentence(snipe: dict[str, Any]) -> str:
    bought = snipe.get("early_bought_pct")
    held = snipe.get("early_held_now_pct")
    n = snipe.get("early_wallets_balance_checked") or snipe.get("buyers_within_window")
    window = snipe.get("window_seconds") or 5
    who = f"{n} wallets" if isinstance(n, int) else "The first wallets"
    if isinstance(bought, (int, float)) and isinstance(held, (int, float)):
        now = "none of it" if held < 0.01 else f"only {held:.1f}%"
        return (
            f"{who} bought {bought:.1f}% of the supply within {window} seconds of "
            f"this token's creation, and hold {now} today. That exit already "
            "happened; it is read from chain, wallet by wallet."
        )
    return "The wallets that bought in this token's first seconds have sold what they bought."


def _snipe_sentence(snipe: dict[str, Any]) -> str:
    n = snipe.get("buyers_within_window")
    bots = snipe.get("bot_wallets_among_checked")
    checked = snipe.get("wallets_checked")
    window = snipe.get("window_seconds") or 5
    if isinstance(n, int):
        head = f"{n} wallets bought within {window} seconds of this token's creation"
    else:
        head = "Several wallets bought within seconds of this token's creation"
    bot_text = ""
    if isinstance(bots, int) and isinstance(checked, int) and checked:
        bot_text = f"; {bots} of the {checked} checked are high-frequency bot wallets"
    return (
        f"{head}{bot_text}. The first sellers were positioned before a person could "
        "act. That is a fact about the launch, not proof of intent."
    )


def _duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "later"
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} seconds later"
    if seconds < 5400:
        return f"{seconds // 60} minutes later"
    if seconds < 172800:
        return f"{seconds // 3600} hours later"
    return f"{seconds // 86400} days later"


def _position_sentence(position: dict[str, Any]) -> str:
    share = position.get("peak_share_pct")
    if not isinstance(share, (int, float)):
        share = position.get("share_at_creation_pct")
    share_text = f"{share:.1f}%" if isinstance(share, (int, float)) else "part"
    base = position.get("base_rate") if isinstance(position.get("base_rate"), dict) else {}
    hour = base.get("exit_within_1h")
    rate_text = (
        f" In our data, {round(100 * hour)} of every 100 creators who held a position like this sold it within the first hour."
        if isinstance(hour, (int, float)) else ""
    )
    if position.get("status") == "pooled":
        return (
            f"The creator minted {share_text} of the supply to themselves and put it into a "
            "liquidity pool. That is not a sale. Unless that liquidity is locked or burned, "
            "they can take it back out."
        )
    if position.get("status") == "sold":
        sold = position.get("sold_pct_of_peak")
        sold_text = f"{sold:.0f}%" if isinstance(sold, (int, float)) else "nearly all"
        seconds = position.get("sold_after_seconds")
        when = _duration(seconds)
        if position.get("sold_after_is_upper_bound") and isinstance(seconds, (int, float)):
            when = f"within {when[:-len(' later')]}" if when.endswith(" later") else when
        return (
            f"The creator bought {share_text} of the supply when the token was created and "
            f"sold {sold_text} of it {when}. "
            f"That exit already happened; it is a finding about this token, read from chain.{rate_text}"
        )
    return (
        f"The creator bought {share_text} of the supply when the token was created and still "
        f"holds it. Nothing stops them from selling it into the buyers.{rate_text}"
    )


def _history_sentence(history: dict[str, Any]) -> str:
    prior = history.get("prior_rugs_on_record")
    rate = history.get("creator_rug_rate")
    parts: list[str] = []
    if isinstance(prior, (int, float)) and prior >= 1:
        count = int(prior)
        parts.append(f"{count} earlier token{'s' if count != 1 else ''} by this creator rated DANGER when we scanned them")
    if isinstance(rate, (int, float)):
        parts.append(f"creator rug rate {rate:g}%")
    detail = "; ".join(parts) or "this creator's earlier tokens were rated high risk"
    return (
        f"This creator's record counts against it: {detail}. That is a finding about "
        "the creator's record, not a measurement of this token's current market."
    )


def _finding_sentence(
    label: str, flags: list[str], history: dict[str, Any] | None = None,
    position: dict[str, Any] | None = None, snipe: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """The headline, and which of the three kinds it is."""
    if "rugcheck_flagged_rugged" in flags:
        return "The upstream report marks this token as already rugged.", FINDING
    # The creator's own position outranks everything below it: it is about this
    # token, read from chain, and it is either a dump ahead or one that happened.
    if any(flag in POSITION_FLAGS for flag in flags):
        return _position_sentence(position or {}), FINDING
    if "launch_wallets_sold_out" in flags:
        return _launch_dump_sentence(snipe or {}), FINDING
    if "launch_sniped_by_bots" in flags and not any(flag in HISTORY_FLAGS for flag in flags):
        return _snipe_sentence(snipe or {}), FINDING
    # A deployer with rugs on record outranks a refusal: the refusal says we
    # found nothing to clear the token with, and this says we found something.
    if any(flag in HISTORY_FLAGS for flag in flags):
        return _history_sentence(history or {}), FINDING
    if "young_token_launch_not_readable" in flags:
        return (
            "Too young to clear: who bought in its first seconds could not be "
            "read, and nothing else checked here can stand in for that. Large "
            "early wallets can still sell into buyers.",
            REFUSAL,
        )
    if "live_scan_cannot_clear_token" in flags:
        return (
            "Nothing here supports calling this token safe: it has almost no "
            "holders or liquidity left, so a low upstream score says only that "
            "there is nothing left to measure.",
            REFUSAL,
        )
    if "identity_mismatch" in flags:
        return (
            "This address carries a well-known ticker but is not the asset that "
            "ticker names. That is an address mismatch, not proof of intent.",
            FINDING,
        )
    if "curated_mint_administrative_flags_only" in flags:
        return (
            "A hand-verified asset whose retained powers are expected for its "
            "issuer. The powers are real and are still listed below.",
            FINDING,
        )
    if "regulated_issuer_controls_capped_at_warn" in flags:
        return (
            "A tokenized security from a regulated issuer. The issuer can freeze "
            "wallets, move tokens out of any wallet and mint more: expected for "
            "this kind of asset, and still control over what you hold.",
            FINDING,
        )
    if "non_conclusive_signals_capped_at_warn" in flags:
        return (
            "Everything found here is a disclosure about who controls the token "
            "or who holds it. Nothing found shows the token being drained.",
            GAP,
        )
    if label == "DANGER":
        return "Findings against this token, listed below.", FINDING
    if label == "GOOD":
        return "Nothing found against this token in what was checked.", FINDING
    if label == "UNKNOWN":
        return "No verdict is being given for this token.", GAP
    return "Nothing conclusive was found either way.", GAP


def describe(payload: dict[str, Any]) -> dict[str, Any]:
    """A sentence and a list, both restating fields already computed."""
    label = str(payload.get("label") or "").upper()
    flags = [str(flag) for flag in (payload.get("risk_flags") or [])]
    evidence = payload.get("evidence") if isinstance(payload.get("evidence"), dict) else {}
    history = payload.get("deployer_history") if isinstance(payload.get("deployer_history"), dict) else None
    position = payload.get("creator_position") if isinstance(payload.get("creator_position"), dict) else None
    snipe = payload.get("launch_snipe") if isinstance(payload.get("launch_snipe"), dict) else None

    summary, kind = _finding_sentence(label, flags, history, position, snipe)
    gaps = not_established(evidence)

    # Only a GAP earns the reassuring clause. A refusal to clear must never be
    # softened with it: on a token whose holders are gone, "not evidence
    # against the token" is the sentence a reader would most like to hear and
    # the one least supported by what we know.
    if kind == GAP and gaps and label not in {"GOOD", "DANGER"}:
        summary += (
            " What is missing is knowledge on our side, not evidence against "
            "the token: see not_established."
        )

    return {"verdict_summary": summary, "verdict_basis": kind, "not_established": gaps}
