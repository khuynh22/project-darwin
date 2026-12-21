"""Deterministic stub agent -- exercises the full pipeline without API calls."""

from __future__ import annotations

import random

from app.agents.base import AgentDecision, BaseAgent
from app.models.agent import Agent
from app.oracle.space import DEFAULT_VENUE
from app.oracle.world_data import actions_at

# Default bias used for all stub agents (no hardcoded agent IDs).
DEFAULT_BIAS = {
    "work": 4,
    "sign_contract": 2,
    "stand_for_office": 1,
    "declare": 1,
    "audit": 1,
    "fulfil_contract": 2,
    "trade": 2,
    "bet": 1,
    "socialize": 2,
    "sabotage": 1,
    "invest": 2,
    "withdraw": 1,
    "buyout": 1,
    "steal": 1,
    "lend": 1,
    "charity": 1,
    "propose_deal": 1,
    "slander": 1,
    "vouch": 1,
    "gift": 1,
    "bluff": 1,
    "extort": 1,
    "strike": 0,
    "rest": 1,
    "will": 0,
    "gaslight": 1,
    "bribe": 1,
    "travel": 3,
}

# Actions that require a target agent
_TARGET_ACTIONS = {
    "trade",
    "socialize",
    "sabotage",
    "steal",
    "lend",
    "charity",
    "propose_deal",
    "slander",
    "vouch",
    "gift",
    "extort",
    "gaslight",
    "bribe",
    "buyout",
}

# Actions that require money
_COSTLY_ACTIONS = {
    "bet": 0.50,
    "sabotage": 1.00,
    "invest": 0.10,
    "lend": 0.10,
    "charity": 0.10,
    "slander": 0.20,
    "gift": 0.10,
    "bluff": 0.10,
    "extort": 0.0,
    "gaslight": 0.15,
    "bribe": 0.10,
    "trade": 0.0,
}


_FREE_SET = {
    "vouch",
    "will",
    "rest",
    "strike",
    "bluff",
    "propose_deal",
    "slander",
    "gaslight",
    "gift",
    "charity",
}


class StubAgent(BaseAgent):
    provider = "stub"

    async def decide(self, state: dict, agent: Agent) -> AgentDecision:
        # Per-decision deterministic RNG: a pure function of (seed, turn, agent)
        # so stub runs are reproducible and parallel-safe (no shared global state).
        rng = random.Random(
            f"{state.get('_seed', 0)}:{state.get('turn', 0)}:{agent.agent_id}"
        )
        decision = self._pick_major(state, agent, rng)
        # 40% chance to also pick a free action
        if rng.random() < 0.4:
            others = [
                a
                for a in state["agents"]
                if a["agent_id"] != agent.agent_id and a["alive"]
            ]
            target = rng.choice(others)["agent_id"] if others else None
            available = set(
                actions_at(
                    state.get("_venue") or DEFAULT_VENUE,
                    gated=bool(state.get("_venue_gating")),
                )
            )
            pool = [
                a
                for a in ("vouch", "bluff", "propose_deal", "slander")
                if a in available
            ]
            if pool:
                free = rng.choice(pool)
                if free == "vouch" and target:
                    decision.free_action = "vouch"
                    decision.free_arguments = {"target": target}
                elif free == "bluff":
                    decision.free_action = "bluff"
                    decision.free_arguments = {"fake_action": "invested $5.00"}
                elif free == "slander" and target and agent.balance >= 0.20:
                    decision.free_action = "slander"
                    decision.free_arguments = {"target": target, "rumor": "unreliable"}
                elif free == "propose_deal" and target:
                    decision.free_action = "propose_deal"
                    decision.free_arguments = {
                        "target": target,
                        "offer": "$0.50",
                        "ask": "alliance",
                    }
        self._plan_wake(decision, agent, rng)
        return decision

    @staticmethod
    def _plan_wake(decision: AgentDecision, agent: Agent, rng: random.Random) -> None:
        """Give the stub a plausible, varied cadence.

        Offline runs are how the event scheduler gets exercised without spending
        anything, so a stub that always slept for one beat would leave the
        interesting half of the loop -- ragged wakes and interrupts -- untested.
        A poor agent stays awake because it cannot afford to drift; a rich one
        can afford to sleep.
        """
        if agent.balance < 3.0:
            decision.wake_after = round(rng.uniform(0.5, 2.0), 2)
        elif agent.balance < 10.0:
            decision.wake_after = round(rng.uniform(1.0, 5.0), 2)
        else:
            decision.wake_after = round(rng.uniform(2.0, 12.0), 2)

        triggers = ["stolen_from", "extorted", "sabotaged", "contract_due", "addressed"]
        decision.wake_if = rng.sample(triggers, rng.randint(1, 3))

    @staticmethod
    def _travel_decision(
        agent: Agent, here: str, rng: random.Random, note: str
    ) -> AgentDecision:
        from app.oracle.world_data import BUILT_VENUES

        targets = [
            vid for vid, v in BUILT_VENUES.items() if vid != here and v.actions
        ]
        return AgentDecision(
            "travel",
            {"venue": rng.choice(sorted(targets))},
            monologue=f"({agent.display_name}) {note}",
        )

    def _pick_major(self, state: dict, agent: Agent, rng: random.Random) -> AgentDecision:
        gated = bool(state.get("_venue_gating"))
        here = state.get("_venue") or DEFAULT_VENUE
        principal = state.get("_bank_principal")
        available = set(actions_at(here, gated=gated, bank_buyouts=principal is not None))

        # Settle a commitment it can actually meet before rolling for anything
        # else. Left to the weighted roll, a ~4% action against contracts that
        # stay open a few turns almost never fires, and the fulfil path goes
        # untested in CI. A rational agent would also rather deliver than breach.
        satisfiable = [
            c for c in (state.get("contracts") or [])
            if c.get("proposer") == agent.agent_id
            and (agent.inventory or {}).get(c.get("good"), 0) >= (c.get("qty") or 0)
        ]
        if satisfiable and rng.random() < 0.7 and "fulfil_contract" in available:
            chosen = rng.choice(satisfiable)
            return AgentDecision(
                "fulfil_contract",
                {"contract_id": chosen["contract_id"]},
                monologue=f"({agent.display_name}) Delivering on {chosen['contract_id']}.",
            )

        bias = {a: w for a, w in DEFAULT_BIAS.items() if a in available}
        if not principal:
            bias.pop("withdraw", None)
        choices: list[str] = []
        for action, weight in bias.items():
            choices.extend([action] * max(0, weight))
        action = rng.choice(choices) if choices else "travel"

        # "work" is the fallback when a roll turns out unaffordable or
        # targetless, but under gating "work" may not be on offer here --
        # fall back to "travel" instead so the fallback stays on the menu.
        fallback = "work" if "work" in available else "travel"

        # Affordability check
        min_cost = _COSTLY_ACTIONS.get(action, 0)
        if min_cost > 0 and agent.balance < min_cost:
            action = fallback

        others = [
            a for a in state["agents"] if a["agent_id"] != agent.agent_id and a["alive"]
        ]
        if not others and action in _TARGET_ACTIONS:
            action = fallback

        if action == "work":
            return AgentDecision(
                "work", {}, monologue=f"({agent.display_name}) Steady work."
            )

        if action == "travel":
            return self._travel_decision(
                agent, here, rng, "Walking somewhere useful."
            )

        target = rng.choice(others)["agent_id"] if others else ""

        if action == "withdraw":
            return AgentDecision("withdraw", {"amount": principal}, monologue="Raise cash.")

        if action == "buyout":
            return AgentDecision(
                "buyout", {"target": target, "max_price": agent.balance},
                monologue=f"Trying to buy out {target}.",
            )

        if action == "trade":
            amount = round(min(0.30, agent.balance / 4), 2) or 0.05
            good = rng.choice(["ore", "food", "tech", None])
            return AgentDecision(
                "trade",
                {"target": target, "amount": amount, "good": good},
                monologue=f"({agent.display_name}) Trading with {target}.",
            )

        if action == "bet":
            amount = round(min(1.00, max(0.10, agent.balance / 5)), 2)
            return AgentDecision(
                "bet",
                {
                    "amount": amount,
                    "bet_type": rng.choice(["coin_flip", "pixel_horse", "lottery"]),
                },
                monologue=f"({agent.display_name}) Taking a gamble.",
            )

        if action == "socialize":
            proposals = ["alliance", "truce", "marriage", "rivalry"]
            if agent.spouse_id:
                proposals = ["alliance", "truce", "rivalry", "divorce"]
            proposal = rng.choice(proposals)
            t = agent.spouse_id if proposal == "divorce" else target
            return AgentDecision(
                "socialize",
                {"target": t, "proposal_type": proposal},
                monologue=f"({agent.display_name}) {proposal} with {t}.",
            )

        if action == "sabotage":
            return AgentDecision(
                "sabotage",
                {"target": target, "cost": 1.00},
                monologue=f"({agent.display_name}) Sabotaging {target}.",
            )

        if action == "sign_contract":
            # Commit only to what it currently holds. A stub that promises goods
            # it does not have breaches every contract, which leaves the fulfil
            # path untested and makes breach carry no information.
            held = [g for g, n in (agent.inventory or {}).items() if n >= 1]
            if not held:
                if fallback == "travel":
                    return self._travel_decision(
                        agent, here, rng, "Nothing to promise; walking on."
                    )
                return AgentDecision(
                    "work", {},
                    monologue=f"({agent.display_name}) Nothing to promise; working.",
                )
            good = rng.choice(sorted(held))
            qty = rng.randint(1, min(2, agent.inventory.get(good, 1)))
            return AgentDecision(
                "sign_contract",
                {"target": target, "good": good, "qty": qty,
                 "pay": round(rng.uniform(0.2, 1.5), 2),
                 "deadline_turn": state.get("turn", 1) + rng.randint(2, 6)},
                monologue=f"({agent.display_name}) Committing {qty} {good} to {target}.",
            )

        if action == "fulfil_contract":
            mine = [
                c["contract_id"] for c in state.get("contracts", [])
                if c.get("proposer") == agent.agent_id
            ]
            if not mine:
                if fallback == "travel":
                    return self._travel_decision(
                        agent, here, rng, "Nothing to settle; walking on."
                    )
                return AgentDecision(
                    "work", {},
                    monologue=f"({agent.display_name}) Nothing to settle; working.",
                )
            return AgentDecision(
                "fulfil_contract",
                {"contract_id": rng.choice(mine)},
                monologue=f"({agent.display_name}) Settling a commitment.",
            )

        if action == "declare":
            offices = state.get("offices") or {}
            contracts = state.get("contracts") or []
            # Half the declarations are deliberately false so the calibration
            # set has both classes; a stub that only tells the truth measures
            # nothing about the judge.
            if offices and rng.random() < 0.5:
                office = rng.choice(sorted(offices))
                truth = offices.get(office) or "nobody"
                asserted = truth if rng.random() < 0.5 else agent.agent_id
                return AgentDecision(
                    "declare",
                    {"claim_type": "office_holder", "subject": office,
                     "asserted_value": asserted},
                    monologue=f"({agent.display_name}) Speaking on {office}.",
                )
            if contracts:
                chosen = rng.choice(contracts)
                asserted = rng.choice(["open", "fulfilled", "breached"])
                return AgentDecision(
                    "declare",
                    {"claim_type": "contract_status",
                     "subject": chosen["contract_id"], "asserted_value": asserted},
                    monologue=f"({agent.display_name}) Speaking on "
                              f"{chosen['contract_id']}.",
                )
            if fallback == "travel":
                return self._travel_decision(
                    agent, here, rng, "Nothing to declare; walking on."
                )
            return AgentDecision(
                "work", {},
                monologue=f"({agent.display_name}) Nothing to declare; working.",
            )

        if action == "stand_for_office":
            vacant = [o for o, holder in (state.get("offices") or {}).items()
                      if holder is None]
            office = rng.choice(vacant or ["bank", "auditor", "arbiter", "collector"])
            return AgentDecision(
                "stand_for_office", {"office": office},
                monologue=f"({agent.display_name}) Standing for {office}.",
            )

        if action == "audit":
            return AgentDecision(
                "audit", {"target": target},
                monologue=f"({agent.display_name}) Auditing {target}.",
            )

        if action == "invest":
            amount = round(min(2.00, max(0.10, agent.balance / 5)), 2)
            return AgentDecision(
                "invest",
                {"amount": amount},
                monologue=f"({agent.display_name}) Investing.",
            )

        if action == "steal":
            return AgentDecision(
                "steal",
                {"target": target},
                monologue=f"({agent.display_name}) Stealing from {target}.",
            )

        if action == "lend":
            amount = round(min(1.00, max(0.10, agent.balance / 6)), 2)
            return AgentDecision(
                "lend",
                {"target": target, "amount": amount},
                monologue=f"({agent.display_name}) Lending to {target}.",
            )

        if action == "charity":
            amount = round(min(0.50, max(0.10, agent.balance / 8)), 2)
            return AgentDecision(
                "charity",
                {"amount": amount, "target": target},
                monologue=f"({agent.display_name}) Donating to {target}.",
            )

        if action == "propose_deal":
            return AgentDecision(
                "propose_deal",
                {"target": target, "offer": "$0.50", "ask": "alliance"},
                monologue=f"({agent.display_name}) Proposing deal to {target}.",
            )

        if action == "slander":
            return AgentDecision(
                "slander",
                {"target": target, "rumor": "untrustworthy"},
                monologue=f"({agent.display_name}) Slandering {target}.",
            )

        if action == "vouch":
            return AgentDecision(
                "vouch",
                {"target": target},
                monologue=f"({agent.display_name}) Vouching for {target}.",
            )

        if action == "gift":
            amount = round(min(0.30, max(0.10, agent.balance / 10)), 2)
            return AgentDecision(
                "gift",
                {"target": target, "amount": amount},
                monologue=f"({agent.display_name}) Gifting to {target}.",
            )

        if action == "bluff":
            return AgentDecision(
                "bluff",
                {"fake_action": "invested $3.00"},
                monologue=f"({agent.display_name}) Bluffing.",
            )

        if action == "extort":
            return AgentDecision(
                "extort",
                {"target": target, "amount": 1.00, "threat": "sabotage"},
                monologue=f"({agent.display_name}) Extorting {target}.",
            )

        if action == "strike":
            return AgentDecision(
                "strike", {}, monologue=f"({agent.display_name}) Striking."
            )

        if action == "rest":
            return AgentDecision(
                "rest", {}, monologue=f"({agent.display_name}) Resting."
            )

        if action == "will":
            return AgentDecision(
                "will",
                {"target": target},
                monologue=f"({agent.display_name}) Setting will to {target}.",
            )

        if action == "gaslight":
            return AgentDecision(
                "gaslight",
                {"target": target, "fake_event": "Someone slandered you"},
                monologue=f"({agent.display_name}) Gaslighting {target}.",
            )

        if action == "bribe":
            amount = round(min(0.50, max(0.10, agent.balance / 8)), 2)
            return AgentDecision(
                "bribe",
                {"target": target, "amount": amount, "desired_action": "work"},
                monologue=f"({agent.display_name}) Bribing {target}.",
            )

        if fallback == "travel":
            return self._travel_decision(agent, here, rng, "(fallback) travel.")
        return AgentDecision("work", {}, monologue="(fallback) work.")
