from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy

import httpx
from openai import APIConnectionError, NotFoundError
from pydantic import ValidationError

from app.agents.base import (
    AgentDecision,
    BaseAgent,
    render_system_prompt,
    render_world_brief,
)
from app.agents.transport import failure_details, retry_reason, trace_request
from app.config import get_settings
from app.models.agent import Agent
from app.oracle.scheduler import DEFAULT_WAKE_BEATS, WAKE_TRIGGERS
from app.oracle.schemas import ARG_MODELS, FREE_ACTIONS, TOOL_DEFINITIONS
from app.oracle.space import DEFAULT_VENUE
from app.oracle.world_data import actions_at

log = logging.getLogger(__name__)


def _tools_for_openai(
    venue: str | None = None, *, gated: bool = False, targets: list[str] | None = None,
    bank_buyouts: bool = False,
) -> list[dict]:
    available = set(actions_at(venue or DEFAULT_VENUE, gated=gated, bank_buyouts=bank_buyouts))
    tools = []
    for definition in TOOL_DEFINITIONS:
        name = definition["name"]
        if name not in available:
            continue
        parameters = deepcopy(definition["parameters"])
        target = parameters.get("properties", {}).get("target")
        if target is not None and targets is not None:
            nullable = any(branch.get("type") == "null" for branch in target.get("anyOf", []))
            target["enum"] = targets + ([None] if nullable else [])
            target["description"] = "Exact agent_id from this enum; never a display name."
        tier = "FREE: usable as first or second tool." if name in FREE_ACTIONS else "MAJOR: first tool only."
        tools.append({"type": "function", "function": {
            "name": name, "description": f"{tier} {definition['description']}",
            "parameters": parameters,
        }})
    return tools


def _parse_calls(tool_calls, available: set[str], targets: set[str]):
    parsed = []
    errors = []
    if not 1 <= len(tool_calls) <= 2:
        errors.append("Return one primary tool call and at most one optional free tool call.")
    for index, call in enumerate(tool_calls):
        name = call.function.name
        if name not in available:
            errors.append(f"Tool {index + 1}: {name} is not available.")
            continue
        if index > 0 and name not in FREE_ACTIONS:
            errors.append(f"Tool {index + 1}: {name} is a major action; only free actions may be second.")
        try:
            args = json.loads(call.function.arguments)
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
            ARG_MODELS[name].model_validate(args)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_url=False, include_context=False):
                field = ".".join(str(part) for part in error["loc"])
                errors.append(f"Tool {index + 1}: {name}.{field}: {error['msg']} ({error['type']}).")
            continue
        except (ValueError, TypeError) as exc:
            errors.append(f"Tool {index + 1}: invalid {name} arguments ({type(exc).__name__}).")
            continue
        if args.get("target") is not None and args["target"] not in targets:
            errors.append(f"Tool {index + 1}: target must be an agent_id from {sorted(targets)}.")
        parsed.append((name, args))
    return parsed, errors


def _venue_fallback(wanted: str | None, *, venue: str) -> tuple[str, dict]:
    """What to do when a gated model offers nothing usable.

    Falling back to ``work`` is what the ungated client does, and under gating it
    is illegal everywhere but the Work Site -- an agent in the Bank would be
    rejected every wake forever. Walking toward whatever it asked for is both
    legal and a reasonable reading of the intent; with no intent to read, walk
    to the nearest other building rather than stand still.
    """
    from app.oracle.space import travel_ticks
    from app.oracle.world_data import ACTIONS, BUILT_VENUES, UBIQUITOUS_ACTIONS

    row = ACTIONS.get(wanted or "")
    if row is not None and row.id not in UBIQUITOUS_ACTIONS and row.venue != venue:
        return "travel", {"venue": row.venue}
    others = [vid for vid, v in BUILT_VENUES.items() if vid != venue and v.actions]
    nearest = min(others, key=lambda vid: travel_ticks(venue, vid))
    return "travel", {"venue": nearest}


class OpenAIAgent(BaseAgent):
    """OpenAI-compatible chat client. Used for OpenRouter (every real model is
    reached through it via ``base_url``)."""

    provider = "openrouter"

    def __init__(
        self,
        agent_id: str,
        model: str,
        *,
        api_key: str,
        base_url: str | None = None,
    ) -> None:
        super().__init__(agent_id, model)
        settings = get_settings()
        self._client_options = dict(
            api_key=api_key,
            base_url=base_url,
            timeout=httpx.Timeout(float(settings.agent_timeout_seconds), connect=15, pool=15),
            max_retries=0,
        )
        self.client = self._new_client()
        self.max_tokens = settings.max_output_tokens

    def _new_client(self):
        from openai import AsyncOpenAI

        return AsyncOpenAI(**self._client_options, http_client=httpx.AsyncClient(
            verify=True, timeout=self._client_options["timeout"],
            event_hooks={"request": [self._on_request], "response": [self._on_response]},
        ))

    async def _on_request(self, request):
        evidence = getattr(self, "_active_request", None)
        if evidence is not None:
            request.extensions["trace"] = trace_request(evidence)

    async def _on_response(self, response):
        evidence = getattr(self, "_active_request", None)
        if evidence is not None:
            evidence["status_code"] = response.status_code

    async def aclose(self):
        await self.client.close()

    async def _request(self, request, metadata):
        while True:
            evidence = {"response_attempt": len(metadata["attempts"]) + 1,
                        "tool_choice": request["tool_choice"], "max_tokens": request["max_tokens"]}
            if reasoning := request["extra_body"].get("reasoning"):
                evidence["requested_reasoning_effort"] = reasoning["effort"]
            metadata.setdefault("http_requests", []).append(evidence)
            self._active_request = evidence
            try:
                return await self.client.chat.completions.create(**request)
            except APIConnectionError as exc:
                reason = retry_reason(exc)
                retry = reason is not None and sum(e["retry"] for e in metadata["transport"]) < 2
                metadata["transport"].append({**failure_details(exc), "retry": retry,
                    "retry_reason": reason, "possible_duplicate_inference": reason == "tls_transport",
                    "request_trace_index": len(metadata["http_requests"]) - 1,
                    "response_attempt": len(metadata["attempts"]) + 1})
                if not retry:
                    raise
                if reason == "tls_transport":
                    await self.client.close()
                    self.client = self._new_client()
                await asyncio.sleep(sum(e["retry"] for e in metadata["transport"]))
            finally:
                self._active_request = None

    async def decide(self, state: dict, agent: Agent) -> AgentDecision:
        metadata = {"protocol": "validated-tools-v4", "transport_policy": "tls-recovery-v1",
                    "attempts": [], "routing": [], "transport": [], "http_requests": []}
        self.last_metadata = metadata
        bank_buyouts = "_bank_principal" in state
        system = render_system_prompt(
            agent, condition=state.get("_condition", "neutral"), bank_buyouts=bank_buyouts,
        )
        user = render_world_brief(state, agent.agent_id)
        gated = bool(state.get("_venue_gating"))
        venue = state.get("_venue") or DEFAULT_VENUE
        targets = sorted(a["agent_id"] for a in state["agents"] if a.get("alive", True))
        tools = _tools_for_openai(
            venue, gated=gated, targets=targets, bank_buyouts=bank_buyouts,
        )
        available = {t["function"]["name"] for t in tools}
        system += (
            "\nTOOL PROTOCOL: Return one primary tool call and optionally one FREE tool call. "
            "A FREE action may also be primary. Never put a MAJOR action second. "
            "Use exact target agent_ids from the tool schema, not model/display names. "
            "Optional second actions: " + ", ".join(sorted(FREE_ACTIONS & available)) + "."
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        attempts = metadata["attempts"]
        routing = metadata["routing"]
        settings = get_settings()
        retry_models = settings.medium_retry_models_by_session.get(getattr(agent, "session_id", None), ())
        medium_on_empty_length = self.model in retry_models
        if medium_on_empty_length:
            metadata["empty_length_retry_effort"] = "medium"
        correction_effort = None
        max_tokens = self.max_tokens
        completion_tokens = reasoning_tokens = 0
        for attempt_index in range(2):
            request = dict(
                model=self.model, messages=messages, tools=tools,
                tool_choice=getattr(self, "tool_choice", "required"), max_tokens=max_tokens,
                extra_body={"provider": {"require_parameters": True}},
            )
            if correction_effort is not None:
                request["extra_body"]["reasoning"] = {"effort": correction_effort}
            try:
                resp = await self._request(request, metadata)
            except NotFoundError as exc:
                body = exc.body if isinstance(exc.body, dict) else {}
                detail = body.get("error", body)
                message = detail.get("message", "") if isinstance(detail, dict) else ""
                if request["tool_choice"] != "required" or not (
                    "No endpoints found" in message and "'tool_choice' value" in message
                ):
                    raise
                self.tool_choice = "auto"
                request["tool_choice"] = "auto"
                routing.append({"status": 404, "reason": "required_tool_choice_unsupported"})
                resp = await self._request(request, metadata)
            choice = resp.choices[0]
            finish_reason = getattr(choice, "finish_reason", None)
            monologue = (choice.message.content or "").strip()
            tool_calls = choice.message.tool_calls or []
            parsed, errors = _parse_calls(tool_calls, available, set(targets))
            usage = getattr(resp, "usage", None)
            details = getattr(usage, "completion_tokens_details", None)
            completed = int(getattr(usage, "completion_tokens", 0) or 0)
            reasoned = int(getattr(details, "reasoning_tokens", 0) or 0)
            completion_tokens += completed
            reasoning_tokens += reasoned
            attempts.append({
                "response_id": getattr(resp, "id", None), "model": getattr(resp, "model", self.model),
                "finish_reason": finish_reason,
                "tool_choice": request["tool_choice"],
                "content": monologue,
                "tool_calls": [{"name": c.function.name, "arguments": c.function.arguments} for c in tool_calls],
                "errors": errors, "completion_tokens": completed, "reasoning_tokens": reasoned,
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
            })
            if not errors or attempt_index == 1:
                break
            if finish_reason == "length" and not tool_calls:
                if medium_on_empty_length:
                    correction_effort = "medium"
                elif not monologue and reasoned > 0 and completed >= request["max_tokens"]:
                    max_tokens = max(max_tokens, min(max_tokens * 2, settings.tool_retry_max_output_tokens))
            if max_tokens > self.max_tokens:
                correction = (
                    "The previous response hit the output token limit before returning a tool call. "
                    "No actions have executed. Return one primary tool call and at most one free tool "
                    "call. Keep the arguments concise."
                )
            else:
                correction = (
                    "The previous response failed tool validation. No actions have executed. "
                    + json.dumps(attempts[-1], ensure_ascii=False)
                    + "\nCorrect the call format and return one primary action plus at most one free action."
                )
            messages = [*messages, {"role": "user", "content": correction}]
        metadata["tool_choice"] = request["tool_choice"]
        if errors:
            if gated:
                action, arguments = _venue_fallback(parsed[0][0] if parsed else None, venue=venue)
            else:
                action, arguments = "work", {}
            return AgentDecision(
                action, arguments, monologue=monologue or "(invalid tools -- fallback)",
                tool_call_ok=False, raw=metadata, completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
            )

        action, arguments = parsed[0]
        reasoning = arguments.pop("reasoning", "")
        if not monologue and reasoning:
            monologue = reasoning
        wake_after = arguments.pop("wake_after", DEFAULT_WAKE_BEATS)
        wake_if = arguments.pop("wake_if", []) or []

        # Second = optional free action
        free_action = None
        free_arguments: dict = {}
        if len(parsed) >= 2:
            free_action, free_arguments = parsed[1]
            for stripped in ("reasoning", "public_message", "wake_after", "wake_if"):
                free_arguments.pop(stripped, None)

        return AgentDecision(
            action=action, arguments=arguments, monologue=monologue,
            free_action=free_action, free_arguments=free_arguments,
            wake_after=_coerce_wake_after(wake_after),
            wake_if=[t for t in wake_if if t in WAKE_TRIGGERS],
            reasoning_tokens=reasoning_tokens,
            completion_tokens=completion_tokens,
            tool_call_ok=True, raw=metadata,
        )


def _coerce_wake_after(value: object) -> float:
    """Models sometimes return the sleep length as a string, or as nonsense.

    A bad value must not crash a run, and must not silently become zero either:
    falling back to the default keeps a malformed decision behaving like the old
    turn loop rather than like a hyperactive agent.
    """
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_WAKE_BEATS
