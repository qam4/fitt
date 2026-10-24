"""Alias router — resolves aliases to models and dispatches via LiteLLM.

This module is the heart of Phase 1. It:

1. Looks up the primary+fallback chain for an alias.
2. Builds LiteLLM-flavoured kwargs for each candidate model.
3. Tries the primary; on transport failure, tries the fallback exactly
   once.
4. Surfaces the backend that actually served the request so the HTTP
   layer can tag the response with ``X-FITT-Backend``.

Design decisions explicit in this code:

* **One-level fallback only** (Decision 6 in design.md). No cascade.
* **No auto-retry on rate-limit or overload.** Rate-limit failures are
  surfaced to the client as 503 + Retry-After (done in ``chat.py``).
* **Streaming preserves upstream chunk order byte-for-byte** modulo
  OpenAI envelope rewriting (LiteLLM handles the envelope).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import litellm
import structlog

from .config import Backend, Config, ModelConfig
from .errors import NoBackendAvailable, UnknownAlias
from .reachability import check_reachable_standalone

_log = structlog.get_logger("fitt.gateway.router")


@dataclass
class DispatchResult:
    """Outcome of a dispatch call.

    Either ``response`` or ``stream`` is set, never both. ``model_used``
    identifies which candidate model actually served the request — this
    is what populates the ``X-FITT-Backend`` header.
    """

    response: Any | None  # litellm ModelResponse, for non-streaming
    stream: AsyncIterator[Any] | None  # async iterator, for streaming
    model_used: ModelConfig
    fallback_used: bool


def _litellm_kwargs(model: ModelConfig, secrets_key: str | None) -> dict[str, Any]:
    """Build LiteLLM kwargs for one candidate model."""
    kwargs: dict[str, Any] = {}
    match model.backend:
        case "ollama":
            # LiteLLM's ollama_chat provider matches ollama's /api/chat
            # endpoint and supports tool calls + streaming cleanly.
            kwargs["model"] = f"ollama_chat/{model.model}"
            assert model.endpoint
            kwargs["api_base"] = model.endpoint
            # Explicitly request a context window when configured, rather
            # than trusting ollama's small default (4096), which FITT's
            # ~4k prompt fills entirely (gemma4 → output_tokens=1). LiteLLM
            # forwards num_ctx into the ollama options.
            if model.num_ctx is not None:
                kwargs["num_ctx"] = model.num_ctx
        case "openrouter":
            kwargs["model"] = f"openrouter/{model.model}"
            if secrets_key:
                kwargs["api_key"] = secrets_key
        case "anthropic":
            kwargs["model"] = f"anthropic/{model.model}"
            if secrets_key:
                kwargs["api_key"] = secrets_key
        case "openai":
            # Generic OpenAI-compatible endpoint: Nvidia Build,
            # Groq, Together, LM Studio, vLLM, and anything else
            # that speaks the OpenAI schema. LiteLLM uses the
            # "openai/<model>" prefix with an explicit api_base.
            kwargs["model"] = f"openai/{model.model}"
            assert model.endpoint
            kwargs["api_base"] = model.endpoint
            if secrets_key:
                kwargs["api_key"] = secrets_key
    return kwargs


# Exceptions that signal "transport failure — try the fallback."
# Upstream 4xx/5xx are NOT here: those are semantic failures, not
# transport failures, so we surface them directly without retrying.
_TRANSPORT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
    ConnectionError,
)


def _is_transport_failure(exc: BaseException) -> bool:
    """Best-effort classifier for 'try the fallback' conditions."""
    if isinstance(exc, _TRANSPORT_EXCEPTIONS):
        return True
    # LiteLLM wraps upstream errors; check the cause and the class name.
    if exc.__cause__ is not None and isinstance(exc.__cause__, _TRANSPORT_EXCEPTIONS):
        return True
    # LiteLLM-specific: APIConnectionError subclasses vary by version.
    cls_name = type(exc).__name__
    return cls_name in {
        "APIConnectionError",
        "Timeout",
        "ServiceUnavailableError",
    }


class AliasRouter:
    """Resolve aliases and dispatch requests to LiteLLM."""

    def __init__(self, config: Config) -> None:
        self._config = config

    def resolve(self, alias: str) -> list[ModelConfig]:
        """Return the primary+fallback chain, raising UnknownAlias if missing."""
        try:
            return self._config.resolve_alias(alias)
        except KeyError as e:
            raise UnknownAlias(alias, self._config.alias_names()) from e

    async def _unreachable_detail(self, candidate: ModelConfig) -> str | None:
        """Return a reason string if ``candidate`` is unreachable at the
        transport level, or ``None`` to dispatch.

        Deliberately fails OPEN. ``check_reachable`` reports
        ``reachable=False`` for two very different situations:

        * a transport error (connect refused, connect timeout, DNS) —
          ``detail`` carries the httpx message. The host is not there;
          skipping saves the full upstream timeout.
        * the host answered with 5xx, or the backend kind has no known
          liveness endpoint (``detail="unknown backend"``). The host IS
          reachable, or we simply don't know. Dispatching is correct;
          the real call will produce a properly classified error.

        Only the first case skips. Getting this backwards would take a
        working backend out of service, which is far worse than the
        latency this gate exists to remove.
        """
        result = await check_reachable_standalone(candidate)
        if result.reachable:
            return None
        if result.detail is None or result.detail == "unknown backend":
            return None
        return result.detail

    async def dispatch(
        self,
        alias: str,
        openai_request: dict[str, Any],
    ) -> DispatchResult:
        """Dispatch an OpenAI-shaped request to the alias's backend.

        ``openai_request`` is the raw JSON body from the client (with
        ``messages``, ``stream``, ``temperature``, etc.). We strip the
        ``model`` field because LiteLLM needs the backend-specific
        model name from our config.
        """
        chain = self.resolve(alias)
        secrets = self._config.secrets
        assert secrets is not None, "secrets must be loaded before dispatch"

        # Copy, strip client-supplied 'model'.
        body = {k: v for k, v in openai_request.items() if k != "model"}

        last_transport_exc: BaseException | None = None
        attempted_ids: list[str] = []

        for idx, candidate in enumerate(chain):
            attempted_ids.append(candidate.id)

            # Pre-flight reachability gate. ``upstream_timeout_secs``
            # covers the whole call, so a sleeping host burns all 300s
            # before we move on; a two-candidate chain took ~10 minutes
            # to report "couldn't reach any backend". A refused
            # connection fails fast, but a host asleep behind Tailscale
            # drops the SYN and runs the clock out.
            #
            # This can't be solved with ``httpx.Timeout(connect=...)``:
            # LiteLLM's ``supports_httpx_timeout()`` honours granular
            # timeouts only for openai/azure/bedrock and collapses them
            # to ``timeout.read`` for ollama — the backend that sleeps.
            if self._config.preflight_reachability:
                skip_detail = await self._unreachable_detail(candidate)
                if skip_detail is not None:
                    _log.info(
                        "router.candidate_skipped_unreachable",
                        model=candidate.id,
                        backend=candidate.backend,
                        detail=skip_detail,
                    )
                    # Synthesize the transport error the dispatch would
                    # have raised, so ``NoBackendAvailable.__cause__``
                    # stays populated and chat.py's existing
                    # classification keeps working unchanged.
                    last_transport_exc = httpx.ConnectError(skip_detail)
                    continue

            key = secrets.api_key_for(candidate.backend, model_id=candidate.id)
            kwargs = _litellm_kwargs(candidate, key)
            # Phase 4.9: pass the configured upstream timeout so
            # ``litellm.acompletion`` raises ``Timeout`` at OUR
            # threshold rather than its own ~600s default. The
            # chat handler wraps this in a shielded ``wait_for``
            # at the same threshold; the explicit ``timeout=``
            # kwarg here is belt-and-braces (so a misbehaving
            # backend that ignores asyncio cancellation still
            # gets the http-level timeout).
            call_kwargs = {
                **body,
                **kwargs,
                "timeout": self._config.upstream_timeout_secs,
            }

            # Debug-only: log the exact kwargs going to LiteLLM.
            # Gated on ``server.log_bodies`` alongside the
            # request-body log in chat.py. This is what the
            # model actually sees, so diffs here are the ground
            # truth when the request-body log looks identical
            # but the model behaves differently (2026-05-08 —
            # Telegram vs curl tool-call divergence
            # investigation).
            if getattr(self._config.server, "log_bodies", False):
                # Deep copy so the api_key is redacted without
                # mutating the real call_kwargs.
                safe = {k: v for k, v in call_kwargs.items() if k != "api_key"}
                if "api_key" in call_kwargs:
                    safe["api_key"] = "<redacted>"
                _log.info(
                    "router.dispatch_body",
                    model=candidate.id,
                    body=safe,
                )

            try:
                # Phase 4.9 commit 4: gateway-side timeout
                # enforcement. We pass ``timeout=`` to LiteLLM
                # (above) AND wrap the call in
                # ``asyncio.wait_for`` here, because LiteLLM's
                # own ``timeout`` was observed to be ignored
                # for openai-compatible streaming backends with
                # slow-drip responses (NVIDIA Build queue
                # depth, 2026-05-13: configured 300s, took 903s
                # to raise). The wait_for is the load-bearing
                # guarantee; the kwarg is belt-and-braces.
                #
                # ``shield`` keeps the in-flight task alive
                # after our wait_for cancellation: cancellation
                # propagation through LiteLLM/httpx to the
                # upstream provider is fragile to verify (we
                # don't try). Instead we orphan the task; it
                # eventually completes or fails and is GC'd.
                # On a wait_for timeout we synthesize a
                # ``litellm.Timeout`` so all downstream
                # classification (chat.py) just works — the
                # bot sees ``error.type=upstream_silent`` the
                # same way it would if LiteLLM had honored
                # its own kwarg.
                inner_task: asyncio.Task[Any] = asyncio.create_task(
                    litellm.acompletion(**call_kwargs)
                )
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(inner_task),
                        timeout=self._config.upstream_timeout_secs,
                    )
                except TimeoutError as timeout_exc:
                    raise litellm.Timeout(  # type: ignore[attr-defined]
                        message=(
                            f"Gateway-side timeout after "
                            f"{self._config.upstream_timeout_secs}s "
                            f"(LiteLLM didn't honor its own timeout "
                            f"kwarg for backend "
                            f"{candidate.backend!r})"
                        ),
                        model=candidate.model,
                        llm_provider=candidate.backend,
                    ) from timeout_exc
            except _TRANSPORT_EXCEPTIONS as e:
                last_transport_exc = e
                continue
            except Exception as e:
                # Semantic failure (4xx/5xx from upstream). If it's a
                # transport failure in disguise, try the fallback;
                # otherwise re-raise so the chat handler can translate
                # it to the right status code.
                if _is_transport_failure(e):
                    last_transport_exc = e
                    continue
                raise

            fallback_used = idx > 0
            if body.get("stream"):
                return DispatchResult(
                    response=None,
                    stream=result,
                    model_used=candidate,
                    fallback_used=fallback_used,
                )
            return DispatchResult(
                response=result,
                stream=None,
                model_used=candidate,
                fallback_used=fallback_used,
            )

        # Every candidate had a transport failure.
        raise NoBackendAvailable(alias, attempted_ids) from last_transport_exc


def backend_tag(model: ModelConfig) -> str:
    """Short string for the X-FITT-Backend header.

    Examples:
      * ``openrouter:anthropic/claude-sonnet-4.5``
      * ``ollama:http://laptop.tailnet:11434``
      * ``anthropic:claude-sonnet-4-5``
    """
    b: Backend = model.backend
    if b == "ollama":
        return f"ollama:{model.endpoint}"
    return f"{b}:{model.model}"
