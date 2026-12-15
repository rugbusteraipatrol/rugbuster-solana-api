"""Live-path creator lookups added 2026-12-15.

1. A creator token account whose address only shows up in other wallets'
   trades, never opened, is read as "the creator never held it", not as
   unreadable.
2. A mint the collector never scanned still gets its creator's earlier tokens
   from solana_scans; zero earlier tokens stays a listed gap.
"""
from __future__ import annotations

import creator_position as cp
from evidence import OK, PARTIAL, creator_history
from plain_language import not_established

MINT = "AnAL9QQBFE3QiAnVDUXFUSutaNXei4msP6sV1npQpump"
CREATOR = "HYnLDvDdPQJ7YTcAeiLXALxhwUS8dFEDbVaBc4YVQe42"
OTHER = "Azmt7hBj663XC7eyeXqeqB4h7ZEnn78rp7hKF1QSf4ws"


def trade_by_someone_else():
    return {"meta": {"postTokenBalances": [{"owner": OTHER, "mint": MINT, "uiTokenAmount": {"uiAmount": 5.0}}],
                     "preTokenBalances": []}}


def make_call(n_signatures, account_exists, creator_balance_at=None):
    reads = []

    def call(method, params):
        if method == "getSignaturesForAddress":
            account = params[0]
            if account == cp.associated_token_account(CREATOR, MINT, dict(cp.TOKEN_PROGRAMS)["token2022"]):
                return [{"signature": f"s{i}", "slot": i, "blockTime": 1000 + i} for i in range(n_signatures)]
            return []
        if method == "getTransaction":
            reads.append(params[0])
            i = int(params[0][1:])
            if creator_balance_at is not None and i == creator_balance_at:
                return {"meta": {"postTokenBalances": [{"owner": CREATOR, "mint": MINT, "uiTokenAmount": {"uiAmount": 1e6}}],
                                 "preTokenBalances": []}}
            return trade_by_someone_else()
        if method == "getAccountInfo":
            return {"value": {"data": {}} if account_exists else None}
        raise AssertionError(method)

    return call, reads


def test_an_account_never_opened_reads_as_never_held():
    call, reads = make_call(21, account_exists=False)
    result = cp.lookup(CREATOR, MINT, 1e9, call)
    assert result["status"] == "none"
    assert result["transactions_on_record"] == 21
    assert len(reads) == 21  # the whole short history was read first


def test_an_existing_account_with_no_readable_balance_stays_unavailable():
    call, _ = make_call(21, account_exists=True)
    assert cp.lookup(CREATOR, MINT, 1e9, call)["status"] == "unavailable"


def test_a_balance_in_the_middle_is_not_called_never_held():
    call, _ = make_call(21, account_exists=False, creator_balance_at=10)
    assert cp.lookup(CREATOR, MINT, 1e9, call)["status"] == "unavailable"


def test_a_long_history_is_not_read_in_full():
    call, reads = make_call(cp.MAX_NEVER_HELD_READS + 1, account_exists=False)
    assert cp.lookup(CREATOR, MINT, 1e9, call)["status"] == "unavailable"
    assert len(reads) == cp.MAX_TRANSACTIONS


def history(scanned, danger):
    return {"creator": CREATOR, "prior_tokens_scanned_by_us": scanned, "prior_rugs_on_record": danger,
            "creator_rug_rate": None, "funding_hops": None, "serial_rugger": danger >= 1,
            "source": "solana_scans_by_creator", "observed_at": "2026-12-15T12:00:00+00:00"}


def test_earlier_tokens_on_record_are_reported():
    block = creator_history({"deployer_history": history(3, 1)})
    assert block["status"] == OK and block["creator"] == CREATOR
    assert block["prior_tokens_scanned_by_us"] == 3
    assert block["confirmed_incidents"] == {"count": 1, "status": OK}
    gaps = not_established({"creator_history": block})
    assert "what this deployer's previous tokens did" not in gaps


def test_no_earlier_tokens_keeps_the_gap_but_names_the_creator():
    block = creator_history({"deployer_history": history(0, 0)})
    assert block["status"] == PARTIAL and block["creator"] == CREATOR
    gaps = not_established({"creator_history": block})
    assert "what this deployer's previous tokens did" in gaps
    assert "whether this token or its deployer has a confirmed incident on record" in gaps
