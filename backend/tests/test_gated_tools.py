"""Which tools an agent is offered, and what it falls back to when it offers none."""

from __future__ import annotations

from app.agents.openai_agent import _tools_for_openai, _venue_fallback


def _names(tools: list[dict]) -> set[str]:
    return {t["function"]["name"] for t in tools}


def test_ungated_offers_the_actions_enabled_for_this_economy():
    import app.oracle.world_data as wd

    available = set(wd.ACTIONS) - {"travel"}
    assert _names(_tools_for_openai()) == available - {"withdraw", "buyout"}
    assert _names(_tools_for_openai(bank_buyouts=True)) == available


def test_gated_offers_this_venue_plus_travel():
    assert _names(_tools_for_openai("bank", gated=True)) == {
        "invest",
        "lend",
        "audit",
        "will",
        "travel",
    }


def test_gated_at_the_plaza_offers_only_travel():
    assert _names(_tools_for_openai("plaza", gated=True)) == {"travel"}


def test_bank_actions_respect_the_current_venue():
    assert {"withdraw", "buyout"} <= _names(_tools_for_openai("bank", gated=True, bank_buyouts=True))
    assert not {"withdraw", "buyout"} & _names(_tools_for_openai("lounge", gated=True, bank_buyouts=True))


def test_the_fallback_walks_toward_the_action_it_wanted():
    action, arguments = _venue_fallback("steal", venue="bank")

    assert action == "travel"
    assert arguments == {"venue": "alley"}


def test_the_fallback_from_nowhere_in_particular_still_moves():
    action, arguments = _venue_fallback(None, venue="plaza")

    assert action == "travel"
    assert arguments["venue"] in {"market", "bank", "lounge", "work", "alley", "casino"}
