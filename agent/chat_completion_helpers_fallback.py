"""Fallback-related API-call helpers extracted from :class:`AIAgent`.

Each function takes the parent ``AIAgent`` as ``agent``; AIAgent keeps thin
forwarders. Symbols tests patch on ``run_agent`` are resolved through
``__init__.py`` at call time.
"""

from __future__ import annotations

import logging
from typing import Optional

from utils import base_url_hostname, base_url_host_matches

logger = logging.getLogger(__name__)


def _fallback_entry_key(fb: dict) -> tuple[str, str, str]:
    """Return a tuple key ``(provider, model, base_url)`` for a fallback entry dict."""
    return (str(fb.get("provider") or "").strip().lower(), str(fb.get("model") or "").strip(),
            str(fb.get("base_url") or "").strip().rstrip("/"))


def _fallback_entry_unavailable_without_network(agent, fb: dict) -> Optional[str]:
    """Return a skip reason for fallback entries known to be unusable locally."""
    if (fb.get("provider") or "").strip().lower() != "nous":
        return None
    try:
        from hermes_cli.auth import get_provider_auth_state
        state = get_provider_auth_state("nous") or {}
    except Exception as exc:
        return f"nous_auth_unreadable:{type(exc).__name__}"
    has_token = any(isinstance(t, str) and t.strip() for t in (state.get("access_token"), state.get("refresh_token")))
    return None if has_token else "nous_token_missing"


def _is_anthropic_wire_url(url: str) -> bool:
    """Same Messages-only host match as determine_api_mode() / _detect_api_mode_for_url(): api.anthropic.com,
    a /anthropic suffix, or Kimi Code's api.kimi.com/coding (its /chat/completions 404s — #77256)."""
    from hermes_cli.providers import host_mandated_api_mode
    return host_mandated_api_mode(url) == "anthropic_messages"


def _fallback_api_mode_hint(fb: dict, fb_provider: str, fb_base_url_hint: Optional[str]) -> tuple[bool, str]:
    """(explicit, api_mode) for a fallback entry from its ORIGINAL base_url: resolve_provider_client()
    rewrites a dual-surface /anthropic base to /v1, losing the Anthropic wire signal. An explicit
    ``api_mode`` always wins (even "chat_completions") and suppresses later re-detection;
    ``provider: anthropic`` without a base_url still resolves to anthropic_messages."""
    from hermes_cli.runtime_provider import _get_named_custom_provider, _parse_api_mode
    # Entries accept the same ``api_mode`` / ``transport`` spellings as ``providers.<name>``.
    explicit = _parse_api_mode(fb.get("api_mode") or fb.get("transport"))
    if explicit:
        return True, explicit
    # A named ``providers.<name>`` block declares its wire once (``api_mode``/``transport``); a
    # fallback entry naming that provider inherits it instead of being re-detected from the host
    # (#33062, #81932: an Anthropic-Messages or Responses-only relay on a plain host was downgraded
    # to chat_completions while resolve_provider_client had already built the declared client).
    if fb_provider and fb_provider not in {"custom", "moa"}:
        declared = (_get_named_custom_provider(fb_provider) or {}).get("api_mode")
        if declared:
            return True, declared
    if fb_provider == "anthropic" or (fb_base_url_hint and _is_anthropic_wire_url(fb_base_url_hint)):
        return False, "anthropic_messages"
    return False, "chat_completions"


def _fallback_api_mode_resolved(agent, fb_provider: str, fb_model: str, fb_base_url: str) -> str:
    """Re-detect api_mode from provider / resolved base URL / model when the hint pass
    landed on the chat_completions default (never called for an explicit api_mode)."""
    from hermes_cli.runtime_provider_custom import _opencode_family_for_custom, is_builtin_xai_route
    if fb_provider == "openai-codex" or is_builtin_xai_route(fb_provider):  # agent_init pins these to Responses (#54671)
        return "codex_responses"
    from hermes_cli.models import opencode_model_api_mode
    opencode_family = _opencode_family_for_custom(fb_provider, fb_base_url)
    if opencode_family is not None:
        # OpenCode Zen/Go/free serve Responses-only (muse-spark, gpt-*, grok-*), anthropic_messages
        # (minimax, qwen) and chat_completions models behind one provider; the primary /model path
        # already re-derives per model — the fallback wire must agree (#102148).
        return opencode_model_api_mode(opencode_family, fb_model)
    if fb_provider in {"nous", "nous-portal", "nousresearch"}:
        # Portal is dual-wire: anthropic/* must land on /v1/messages (the swap rebuilds the native client).
        from hermes_cli.providers import nous_api_mode
        return nous_api_mode(fb_model)
    if _is_anthropic_wire_url(fb_base_url):
        # Named custom providers (cron-anthropic) resolve base_url from config; the hint pass never saw it.
        return "anthropic_messages"
    if agent._is_azure_openai_url(fb_base_url):
        return "chat_completions"  # Azure serves gpt-5.x on /chat/completions — no Responses API.
    # Per-model provider exceptions stay inside the requires-responses predicate.
    if agent._is_direct_openai_url(fb_base_url) or agent._provider_model_requires_responses_api(fb_model, provider=fb_provider):
        return "codex_responses"
    host = base_url_hostname(fb_base_url)
    if fb_provider == "bedrock" or (host.startswith("bedrock-runtime.") and base_url_host_matches(fb_base_url, "amazonaws.com")):
        return "bedrock_converse"
    return "chat_completions"


def _rebind_fallback_credential_pool(agent, fb_provider: str, fb_model: str, prefetched_pool=None) -> None:
    """Rebind the credential pool when the provider changes (else rate_limit/billing/auth recovery
    mutates the wrong credentials and overwrites the fallback's base_url); a same-provider pool is
    kept. ``prefetched_pool``, the pool the fallback's key came from, is always the one bound."""
    pool_provider = (getattr(getattr(agent, "_credential_pool", None), "provider", "") or "").strip().lower()
    if prefetched_pool is not None or pool_provider not in ("", fb_provider):
        if prefetched_pool is None:
            logger.info(
                "Fallback to %s/%s: clearing primary credential pool (pool_provider=%s) to prevent cross-provider contamination",
                fb_provider, fb_model, pool_provider)
        agent._credential_pool = agent._credential_pool_entry_id = None
    if getattr(agent, "_credential_pool", None) is None:
        try:
            from agent.custom_entry_pool import load_route_pool
            fallback_pool = prefetched_pool or load_route_pool(fb_provider, getattr(agent, "base_url", None))
            if fallback_pool and fallback_pool.has_credentials():
                agent._credential_pool = fallback_pool
                logger.info("Fallback to %s/%s: attached fallback credential pool", fb_provider, fb_model)
        except Exception as exc:
            logger.debug("Fallback to %s/%s: could not attach credential pool: %s", fb_provider, fb_model, exc)