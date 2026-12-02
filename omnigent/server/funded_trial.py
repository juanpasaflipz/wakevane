"""Service-funded trial policy: eligibility, pricing and scoped gateway tokens.

The server is the only authority. Eligibility needs the deployment kill switch
(``funded_trial`` feature), an active per-account grant in
:class:`~omnigent.server.funded_trial_store.FundedTrialStore`, the requested
capability, explicit operator pricing, and an atomic ledger reservation.
Anything unknown or unconfigured denies instead of falling back to another payer.

Operator settings come from ``OMNIGENT_FUNDED_TRIAL_CONFIG`` (JSON). The
gateway signing key and provider API key are read from the environment
variables it names and never leave the server.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from omnigent.llms.context_window import ModelPricing, compute_llm_cost
from omnigent.server.funded_trial_store import (
    CAPABILITIES,
    MICROS_PER_USD,
    FundedTrialDenied,
    FundedTrialStore,
    TrialCharge,
    TrialGrant,
)

CONFIG_ENV_VAR = "OMNIGENT_FUNDED_TRIAL_CONFIG"
TRIAL_PROVIDER = "wakevane-trial"
WELCOME_EVENT = "welcome_grant"
TRIAL_HARNESSES = ("claude-sdk", "claude-native")
CHAT_PROVIDER = "wakevane-chat"
CHAT_GATEWAY_PATH = "/v1/funded-trial/gateway/openai/v1"
CHAT_HARNESSES = ("pi-native",)
GATEWAY_PATH = "/v1/funded-trial/gateway/anthropic"
# Placeholder reference in catalogs and snapshots; launches replace it with a minted token.
_TOKEN_REF = "env:WAKEVANE_TRIAL_GATEWAY_TOKEN"
_TOKEN_PREFIX = "wvt1."
_logger = logging.getLogger(__name__)
_MAX_TOKEN_LIFETIME_S = 12 * 3600


def _usd_to_micros(value: float) -> int:
    """Round a dollar amount up to whole micro-USD so holds never undershoot."""
    micros = value * MICROS_PER_USD
    whole = int(micros)
    return whole if whole == micros else whole + 1


@dataclass(frozen=True)
class WelcomeGrant:
    """Trial terms every open-signup account receives when it registers.

    Absent from the operator config means no automatic grant; invited
    accounts never receive one (an operator grants those by hand).

    :param allowance_usd: Service-funded spend the account may use.
    :param expires_in_days: Days after registration the grant lapses.
    :param capabilities: Subset of the trial capabilities to allow.
    :param max_concurrent_roots: Root workflows the grant may run at once.
    :param max_per_day: Welcome grants the deployment issues in any rolling
        24 hours; later signups still succeed but get no credit. Bounds the
        money a scripted signup run can extract.
    :param max_per_source_per_week: Welcome grants one registration source
        (hashed client address) may receive in 7 days; 0 disables the check.
    """

    allowance_usd: float
    expires_in_days: float
    capabilities: frozenset[str]
    max_concurrent_roots: int = 1
    max_per_day: int = 20
    max_per_source_per_week: int = 1

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> WelcomeGrant:
        allowance = float(raw.get("allowance_usd", 0))
        days = float(raw.get("expires_in_days", 0))
        if allowance <= 0 or days <= 0:
            raise ValueError("welcome_grant needs a positive allowance_usd and expires_in_days")
        requested = frozenset(str(c) for c in (raw.get("capabilities") or sorted(CAPABILITIES)))
        unknown = requested - CAPABILITIES
        if unknown:
            raise ValueError(f"welcome_grant has unknown capabilities: {sorted(unknown)}")
        roots = int(raw.get("max_concurrent_roots", 1))
        if roots < 1:
            raise ValueError("welcome_grant max_concurrent_roots must be at least 1")
        per_day = int(raw.get("max_per_day", cls.max_per_day))
        per_source = int(raw.get("max_per_source_per_week", cls.max_per_source_per_week))
        if per_day < 1 or per_source < 0:
            raise ValueError(
                "welcome_grant max_per_day must be at least 1 and "
                "max_per_source_per_week non-negative"
            )
        return cls(
            allowance_usd=allowance,
            expires_in_days=days,
            capabilities=requested,
            max_concurrent_roots=roots,
            max_per_day=per_day,
            max_per_source_per_week=per_source,
        )


@dataclass(frozen=True)
class FundedChatProvider:
    """An operator-owned Chat Completions endpoint and server-only credential."""

    base_url: str
    api_key_env: str
    display_name: str

    @classmethod
    def from_mapping(cls, name: str, raw: Mapping[str, Any]) -> FundedChatProvider:
        url = str(raw["base_url"]).rstrip("/")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Chat provider base_url must be an HTTP(S) URL without credentials")
        env = str(raw["api_key_env"])
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
            raise ValueError("Chat provider api_key_env must name an environment variable")
        return cls(url, env, str(raw.get("display_name", name)))


@dataclass(frozen=True)
class FundedModelRoute:
    """Public model identity mapped to a fixed upstream model and provider."""

    provider: str
    upstream_model: str
    display_name: str
    upstream_provider: str | None = None


@dataclass(frozen=True)
class FundedTrialConfig:
    """Operator-approved prices and limits; absent entries are unpriced.

    :param model_pricing: Model id → per-token prices for the gateway upstream.
    :param compute_usd_per_hour: Sandbox provider → hourly price.
    :param max_output_tokens: Upper bound enforced on every gateway request.
    :param max_request_bytes: Upper bound on a gateway request body.
    :param max_compute_hours: Longest cloud lifetime one reservation covers.
    :param upstream_base_url: Anthropic-compatible upstream for the gateway.
    :param upstream_api_key_env: Server env var holding the service API key.
    :param signing_key_env: Server env var holding the token signing key.
    :param welcome_grant: Automatic trial terms for open-signup accounts,
        or ``None`` when registration grants nothing.
    """

    model_pricing: Mapping[str, ModelPricing] = field(default_factory=dict)
    chat_providers: Mapping[str, FundedChatProvider] = field(default_factory=dict)
    model_routes: Mapping[str, FundedModelRoute] = field(default_factory=dict)
    compute_usd_per_hour: Mapping[str, float] = field(default_factory=dict)
    max_output_tokens: int = 16_000
    max_request_bytes: int = 2_000_000
    max_compute_hours: float = 4.0
    upstream_base_url: str = "https://api.anthropic.com"
    upstream_api_key_env: str = "OMNIGENT_FUNDED_TRIAL_ANTHROPIC_API_KEY"
    signing_key_env: str = "OMNIGENT_FUNDED_TRIAL_SIGNING_KEY"
    welcome_grant: WelcomeGrant | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FundedTrialConfig:
        """Parse operator JSON; prices are USD per million tokens."""
        providers = {
            name: FundedChatProvider.from_mapping(name, value)
            for name, value in (raw.get("chat_providers") or {}).items()
        }
        routes: dict[str, FundedModelRoute] = {}
        models: dict[str, ModelPricing] = {}
        for model, prices in (raw.get("models") or {}).items():
            rates = [
                float(prices[key]) for key in ("input", "output", "cache_read", "cache_write")
            ]
            if any(not math.isfinite(rate) or rate < 0 for rate in rates):
                raise ValueError("Model prices must be finite and nonnegative")
            provider = prices.get("provider")
            if provider is not None:
                if provider not in providers:
                    raise ValueError(f"Model {model!r} selects an unknown chat provider")
                upstream = prices.get("upstream_model", model)
                if not isinstance(upstream, str) or not upstream.strip() or ":" in upstream:
                    raise ValueError(
                        "Upstream model must be a fixed model ID without routing suffixes"
                    )
                upstream_provider = prices.get("upstream_provider")
                if upstream_provider is not None and (
                    not isinstance(upstream_provider, str) or not upstream_provider.strip()
                ):
                    raise ValueError("upstream_provider must be a nonempty provider slug")
                routes[str(model)] = FundedModelRoute(
                    provider, upstream, str(prices.get("display_name", model)), upstream_provider
                )
            input_price = float(prices["input"])
            models[str(model)] = ModelPricing(
                input_per_token=input_price / 1_000_000,
                output_per_token=float(prices["output"]) / 1_000_000,
                cache_read_per_token=float(prices["cache_read"]) / 1_000_000,
                cache_write_per_token=float(prices["cache_write"]) / 1_000_000,
            )
        compute = {
            str(provider): float(rate)
            for provider, rate in (raw.get("compute_usd_per_hour") or {}).items()
        }
        if any(rate <= 0 for rate in compute.values()):
            raise ValueError("Compute prices must be positive")
        defaults = cls()
        return cls(
            model_pricing=models,
            chat_providers=providers,
            model_routes=routes,
            compute_usd_per_hour=compute,
            max_output_tokens=int(raw.get("max_output_tokens", defaults.max_output_tokens)),
            max_request_bytes=int(raw.get("max_request_bytes", defaults.max_request_bytes)),
            max_compute_hours=float(raw.get("max_compute_hours", defaults.max_compute_hours)),
            upstream_base_url=str(raw.get("upstream_base_url", defaults.upstream_base_url)).rstrip(
                "/"
            ),
            upstream_api_key_env=str(
                raw.get("upstream_api_key_env", defaults.upstream_api_key_env)
            ),
            signing_key_env=str(raw.get("signing_key_env", defaults.signing_key_env)),
            welcome_grant=(
                WelcomeGrant.from_mapping(raw["welcome_grant"])
                if raw.get("welcome_grant")
                else None
            ),
        )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> FundedTrialConfig:
        """Read ``OMNIGENT_FUNDED_TRIAL_CONFIG``; unset means nothing is priced."""
        text = (environ if environ is not None else os.environ).get(CONFIG_ENV_VAR, "").strip()
        return cls.from_mapping(json.loads(text)) if text else cls()

    def inference_hold_micros(self, model: str, request_bytes: int, max_tokens: int) -> int:
        """Conservative maximum cost of one Messages request.

        Every request byte is priced as a token at the dearest input rate,
        which bounds text, cache writes and images from above.
        """
        pricing = self.model_pricing[model]
        dearest_input = max(
            pricing.input_per_token,
            pricing.cache_write_per_token or 0.0,
            pricing.cache_read_per_token or 0.0,
        )
        return _usd_to_micros(
            request_bytes * dearest_input + max_tokens * pricing.output_per_token
        )

    def inference_cost_micros(self, model: str, usage: Mapping[str, Any]) -> int:
        """Measured cost from provider usage normalized into additive token buckets."""
        return _usd_to_micros(compute_llm_cost(dict(usage), self.model_pricing[model]))

    def compute_hold_micros(self, provider: str, hours: float) -> int:
        """Reservation for a bounded cloud lifetime."""
        return _usd_to_micros(self.compute_usd_per_hour[provider] * hours)


@dataclass(frozen=True)
class GatewayClaims:
    """Authority carried by a scoped gateway token."""

    user_id: str
    grant_id: str
    root_session_id: str
    session_id: str
    models: tuple[str, ...]
    expires_at: int
    generation: int


PAYMENT_DENIALS: frozenset[str] = frozenset(
    {"subscription_required", "allowance_exhausted", "past_due"}
)


def denial_error_code(reason: str) -> str:
    """HTTP error code for a funding denial: 402 when money fixes it, else 403."""
    from omnigent.errors import ErrorCode

    return ErrorCode.PAYMENT_REQUIRED if reason in PAYMENT_DENIALS else ErrorCode.FORBIDDEN


class FundedTrialPolicy:
    """Single decision point shared by launch paths and the inference gateway.

    Funding comes from the account's operator trial grant first, then from
    its seat subscription's period credit and overage grants when the
    :mod:`omnigent.server.billing` policy is attached. A hold is taken from
    exactly one grant; when a grant cannot cover it, the next one is tried.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        store: FundedTrialStore | None,
        config: FundedTrialConfig,
        environ: Mapping[str, str] | None = None,
        clock: Any = time.time,
        billing: Any | None = None,
    ) -> None:
        self.enabled = enabled
        self.store = store
        self.config = config
        self.billing = billing
        self._environ = environ if environ is not None else os.environ
        self._clock = clock

    def _signing_key(self) -> bytes:
        key = self._environ.get(self.config.signing_key_env, "")
        if len(key) < 32:
            raise FundedTrialDenied(
                "unconfigured", "The funded trial gateway signing key is not configured."
            )
        return key.encode("utf-8")

    def upstream_api_key(self, provider: str | None = None) -> str:
        """Service provider key for the gateway; never returned to clients."""
        env = (
            self.config.chat_providers[provider].api_key_env
            if provider is not None
            else self.config.upstream_api_key_env
        )
        key = self._environ.get(env, "")
        if not key:
            raise FundedTrialDenied(
                "unconfigured", "The funded trial provider credential is not configured."
            )
        return key

    def _require_store(self) -> FundedTrialStore:
        if not self.enabled or self.store is None:
            raise FundedTrialDenied("disabled", "The funded trial is not enabled.")
        return self.store

    def _billing_enabled(self) -> bool:
        return bool(self.billing is not None and getattr(self.billing, "enabled", False))

    def candidate_grants(self, user_id: str) -> list[TrialGrant]:
        """Every grant that could fund the account, trial first, active or not."""
        store = self._require_store()
        grants: list[TrialGrant] = []
        if (
            self.billing is not None
            and self.billing.enabled
            and self.billing.funding_owner(user_id) != user_id
        ):
            return self.billing.funding_grants(user_id)
        trial = store.get_grant(user_id, "trial")
        if trial is not None:
            grants.append(trial)
        billing = self.billing
        if billing is not None and billing.enabled:
            grants.extend(billing.funding_grants(user_id))
        return grants

    def _usable(self, grants: list[TrialGrant], capability: str) -> list[TrialGrant]:
        now = int(self._clock())
        return [
            grant
            for grant in grants
            if grant.inactive_reason(now) is None and capability in grant.capabilities
        ]

    def _denial_reason(self, user_id: str, grants: list[TrialGrant], capability: str) -> str:
        """Stable reason when no candidate grant can fund *capability*."""
        now = int(self._clock())
        if not self._billing_enabled():
            if not grants:
                return "no_grant"
            return grants[0].inactive_reason(now) or "capability"
        for grant in grants:
            if grant.inactive_reason(now) is None and capability not in grant.capabilities:
                return "capability"
        billing = self.billing
        assert billing is not None
        return str(billing.denial_reason(user_id))

    def active_grant(self, user_id: str | None, capability: str) -> TrialGrant:
        """Return the first grant that can fund *capability* or raise a denial (audited)."""
        store = self._require_store()
        if not user_id:
            raise FundedTrialDenied("no_grant", "Funded access requires a signed-in account.")
        grants = self.candidate_grants(user_id)
        usable = self._usable(grants, capability)
        if usable:
            return usable[0]
        reason = self._denial_reason(user_id, grants, capability)
        store.record_event(
            "denied",
            user_id=user_id,
            actor_id=user_id,
            detail={"reason": reason, "capability": capability},
        )
        raise FundedTrialDenied(reason, f"Funded access denied: {reason}.")

    def reserve(
        self,
        user_id: str | None,
        *,
        capability: str,
        kind: str,
        amount_micros: int,
        idempotency_key: str,
        root_session_id: str | None = None,
        session_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> TrialCharge:
        """Hold list-price ``amount_micros`` on the first grant that can cover it.

        A replayed ``idempotency_key`` returns the original charge from
        whichever grant holds it. Only an exhausted allowance moves on to the
        next grant; every other denial is final.
        """
        store = self._require_store()
        grants = self._usable(self.candidate_grants(user_id), capability) if user_id else []
        if not user_id or not grants:
            self.active_grant(user_id, capability)  # raises the audited denial
            raise AssertionError("unreachable")
        for grant in grants:
            replay = store.find_charge(grant.id, idempotency_key)
            if replay is not None:
                if (replay.actor_user_id or grant.user_id) != user_id:
                    raise FundedTrialDenied("no_grant", "This charge belongs to another member.")
                return replay
        last: FundedTrialDenied | None = None
        for grant in grants:
            try:
                return store.reserve(
                    user_id,
                    capability=capability,
                    kind=kind,
                    amount_micros=amount_micros,
                    idempotency_key=idempotency_key,
                    root_session_id=root_session_id,
                    session_id=session_id,
                    detail=detail,
                    grant_id=grant.id,
                )
            except FundedTrialDenied as denied:
                if denied.reason != "allowance_exhausted":
                    raise
                last = denied
        assert last is not None
        if self._billing_enabled() and all(grant.kind != "trial" for grant in grants):
            raise FundedTrialDenied(
                "allowance_exhausted",
                "Included credit is used up; raise the overage cap to continue.",
            )
        raise last

    def grant_welcome(self, user_id: str, *, source: str | None = None) -> TrialGrant | None:
        """Give a newly registered open-signup account its welcome trial.

        Returns ``None`` when the trial is disabled, nothing is configured,
        the account already holds a trial grant (re-registration after a
        deletion keeps the original ledger rather than minting fresh
        allowance), the deployment's rolling daily cap is reached, or the
        registration source already received its weekly share. Registration
        itself never fails because of this; the account simply starts
        without credit.

        :param source: Opaque registration source tag (a hashed client
            address); ``None`` skips the per-source check.
        """
        terms = self.config.welcome_grant
        if not self.enabled or self.store is None or terms is None or not user_id:
            return None
        store = self.store
        if store.get_grant(user_id, "trial") is not None:
            return None
        now = int(self._clock())
        issued_today = store.count_events_since(WELCOME_EVENT, since=now - 86_400)
        if issued_today >= terms.max_per_day:
            _logger.warning(
                "welcome grant refused for %s: daily cap %d reached", user_id, terms.max_per_day
            )
            return None
        source_tag = f"source:{source}" if source else None
        if source_tag is not None and terms.max_per_source_per_week > 0:
            from_source = store.count_events_since(
                WELCOME_EVENT, since=now - 7 * 86_400, actor_id=source_tag
            )
            if from_source >= terms.max_per_source_per_week:
                _logger.warning(
                    "welcome grant refused for %s: source already received %d this week",
                    user_id,
                    from_source,
                )
                return None
        grant = store.upsert_grant(
            user_id,
            allowance_micros=_usd_to_micros(terms.allowance_usd),
            expires_at=int(now + terms.expires_in_days * 86_400),
            capabilities=terms.capabilities,
            max_concurrent_roots=terms.max_concurrent_roots,
            actor_id="system:welcome",
        )
        # The source tag lives in actor_id so per-source counts stay a plain
        # equality; the detail keeps the amount for audit.
        store.record_event(
            WELCOME_EVENT,
            user_id=user_id,
            actor_id=source_tag,
            detail={"allowance_usd": terms.allowance_usd},
            grant_id=grant.id,
        )
        return grant

    def summary(self, user_id: str | None) -> dict[str, Any]:
        """The caller's own effective capabilities and remaining allowance."""
        if not self.enabled or self.store is None or not user_id:
            return {"enabled": False, "capabilities": [], "remaining_usd": 0.0}
        grants = self.candidate_grants(user_id)
        if not grants:
            summary: dict[str, Any] = {"enabled": False, "capabilities": [], "remaining_usd": 0.0}
            terms = self.config.welcome_grant
            if terms is not None:
                # Lets the UI tell an unverified member what verifying unlocks.
                summary["welcome_grant"] = {
                    "allowance_usd": terms.allowance_usd,
                    "expires_in_days": terms.expires_in_days,
                }
            return summary
        now = int(self._clock())
        active = [grant for grant in grants if grant.inactive_reason(now) is None]
        grant = active[0] if active else grants[0]
        inactive = grant.inactive_reason(now)
        return {
            "enabled": inactive is None,
            "status": inactive or "active",
            "funding": grant.kind,
            "capabilities": sorted(grant.capabilities) if inactive is None else [],
            "allowance_usd": grant.allowance_micros / MICROS_PER_USD,
            "spent_usd": grant.spent_micros / MICROS_PER_USD,
            "reserved_usd": grant.reserved_micros / MICROS_PER_USD,
            "remaining_usd": sum(g.remaining_micros for g in active) / MICROS_PER_USD,
            "expires_at": grant.expires_at,
            "models": sorted(self.config.model_pricing),
        }

    def reserve_compute(
        self,
        user_id: str | None,
        *,
        provider: str,
        idempotency_key: str,
        root_session_id: str,
        session_id: str,
        hours: float | None = None,
    ) -> TrialCharge:
        """Hold the cost of a bounded cloud lifetime before provisioning."""
        store = self._require_store()
        self.active_grant(user_id, "compute")
        assert user_id is not None
        if provider not in self.config.compute_usd_per_hour:
            store.record_event(
                "denied",
                user_id=user_id,
                actor_id=user_id,
                detail={"reason": "unpriced_compute", "provider": provider},
            )
            raise FundedTrialDenied(
                "unpriced_compute", f"No approved compute price for {provider!r}."
            )
        lifetime = min(hours or self.config.max_compute_hours, self.config.max_compute_hours)
        return self.reserve(
            user_id,
            capability="compute",
            kind="compute",
            amount_micros=self.config.compute_hold_micros(provider, lifetime),
            idempotency_key=idempotency_key,
            root_session_id=root_session_id,
            session_id=session_id,
            detail={"provider": provider, "hours": lifetime},
        )

    def settle_compute(self, charge_id: str, *, provider: str, seconds: int) -> TrialCharge:
        """Settle a compute hold from the generation's measured lifetime."""
        if self.store is None:
            raise FundedTrialDenied("disabled", "The funded trial is not enabled.")
        rate = self.config.compute_usd_per_hour.get(provider)
        if rate is None:
            # Unpriced now (config changed): charge the full hold rather than undercharge.
            charge = self.store.get_charge(charge_id)
            if charge is None:
                raise KeyError(charge_id)
            return self.store.settle(
                charge_id, charge.reserved_micros, detail={"unpriced": provider}
            )
        return self.store.settle(
            charge_id,
            _usd_to_micros(rate * seconds / 3600),
            detail={"provider": provider, "seconds": seconds},
        )

    def mint_gateway_token(
        self,
        user_id: str | None,
        *,
        root_session_id: str,
        session_id: str,
        models: tuple[str, ...] | None = None,
        lifetime_s: int = 3600,
    ) -> str:
        """Issue a short-lived token bound to account, grant, session tree and models."""
        grant = self.active_grant(user_id, "inference")
        allowed = tuple(sorted(models if models is not None else self.config.model_pricing))
        unpriced = [model for model in allowed if model not in self.config.model_pricing]
        if not allowed or unpriced:
            raise FundedTrialDenied("unpriced_model", f"Unpriced models requested: {unpriced}")
        expires_at = min(
            int(self._clock()) + min(lifetime_s, _MAX_TOKEN_LIFETIME_S), grant.expires_at
        )
        membership = None
        if grant.user_id != user_id:
            membership = (
                self.billing.team.membership(user_id) if self.billing is not None else None
            )
            if not membership or membership["owner_id"] != grant.user_id:
                raise FundedTrialDenied("no_grant", "This team seat is no longer active.")
        payload = json.dumps(
            {
                "sub": user_id,
                "seat": membership["generation"] if membership else None,
                "grant": grant.id,
                "gen": grant.generation,
                "root": root_session_id,
                "session": session_id,
                "models": list(allowed),
                "exp": expires_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        body = base64.urlsafe_b64encode(payload).rstrip(b"=")
        signature = hmac.new(self._signing_key(), body, hashlib.sha256).digest()
        return (
            _TOKEN_PREFIX
            + body.decode("ascii")
            + "."
            + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
        )

    def verify_gateway_token(self, token: str) -> GatewayClaims:
        """Validate signature, expiry and the grant still being active."""
        self._require_store()
        invalid = FundedTrialDenied("invalid_token", "The gateway credential is invalid.")
        if not token.startswith(_TOKEN_PREFIX):
            raise invalid
        try:
            body, signature = token[len(_TOKEN_PREFIX) :].split(".", 1)
            expected = hmac.new(self._signing_key(), body.encode("ascii"), hashlib.sha256).digest()
            presented = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
            if not hmac.compare_digest(expected, presented):
                raise invalid
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            result = GatewayClaims(
                user_id=str(claims["sub"]),
                grant_id=str(claims["grant"]),
                root_session_id=str(claims["root"]),
                session_id=str(claims["session"]),
                models=tuple(str(model) for model in claims["models"]),
                expires_at=int(claims["exp"]),
                generation=int(claims["gen"]),
            )
        except FundedTrialDenied:
            raise
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise invalid from None
        if result.expires_at <= int(self._clock()):
            raise FundedTrialDenied("token_expired", "The gateway credential has expired.")
        store = self._require_store()
        minted = store.get_grant_by_id(result.grant_id)
        if minted is None:
            raise invalid
        if minted.user_id != result.user_id:
            membership = (
                self.billing.team.membership(result.user_id)
                if self.billing is not None and self._billing_enabled()
                else None
            )
            if (
                not membership
                or membership["owner_id"] != minted.user_id
                or membership["generation"] != claims.get("seat")
            ):
                raise invalid
        active = self.active_grant(result.user_id, "inference")
        if minted.kind == "trial":
            # Revocation or new terms bump the generation, retiring older tokens.
            if active.id != minted.id or active.generation != result.generation:
                raise invalid
        elif minted.generation != result.generation and minted.revoked_at is not None:
            # A canceled subscription revokes its grants; the token dies with them.
            raise invalid
        return result


def has_trial_targets(deployment: Any) -> bool:
    """Whether any sandbox target in the deployment is trial-funded."""
    return any(
        getattr(target, "funding", None) == "trial"
        for target in getattr(deployment, "configs", ())
    )


def funded_target(deployment: Any, provider: str | None) -> Any | None:
    """The sandbox target if launches on it are trial-funded, else ``None``."""
    if not has_trial_targets(deployment):
        return None
    target = deployment.recorded(provider)
    return target if target is not None and getattr(target, "funding", None) == "trial" else None


def require_launch_eligibility(
    deployment: Any,
    provider: str | None,
    owner: str | None,
    capabilities: tuple[str, ...] = (),
) -> None:
    """Synchronous precheck so an ineligible create fails before anything persists.

    The authoritative check is :func:`admit_managed_launch`, which reserves.

    :param capabilities: Grant capabilities the launch needs beyond compute,
        e.g. ``("coding",)`` for an approved coding session.
    """
    target = funded_target(deployment, provider)
    if target is None:
        return
    policy: FundedTrialPolicy | None = getattr(deployment, "funded_trial", None)
    if policy is None:
        raise FundedTrialDenied("disabled", "The funded trial is not enabled.")
    for capability in capabilities:
        policy.active_grant(owner, capability)
    policy.active_grant(owner, "compute")
    if target.provider not in policy.config.compute_usd_per_hour:
        raise FundedTrialDenied(
            "unpriced_compute", f"No approved compute price for {target.provider!r}."
        )


def admit_managed_launch(
    deployment: Any,
    *,
    provider: str | None,
    owner: str | None,
    session_id: str,
    root_session_id: str,
    phase: str,
    launch_id: str,
    capabilities: tuple[str, ...] = (),
) -> TrialCharge | None:
    """Reserve compute before any trial-funded sandbox is provisioned or resumed.

    Returns ``None`` for operator-funded targets. Raises
    :class:`FundedTrialDenied` when the account cannot fund the launch.

    :param phase: ``launch``, ``relaunch`` or ``wake`` (audit detail and key).
    :param launch_id: Stable id of this launch attempt; replays reuse its hold.
    :param capabilities: Grant capabilities required besides compute.
    """
    target = funded_target(deployment, provider)
    if target is None:
        return None
    policy: FundedTrialPolicy | None = getattr(deployment, "funded_trial", None)
    if policy is None:
        raise FundedTrialDenied("disabled", "The funded trial is not enabled.")
    for capability in capabilities:
        policy.active_grant(owner, capability)
    return policy.reserve_compute(
        owner,
        provider=str(target.provider),
        idempotency_key=f"compute:{phase}:{session_id}:{launch_id}",
        root_session_id=root_session_id,
        session_id=session_id,
    )


def trial_inference_config(
    server_url: str, models: tuple[str, ...], config: FundedTrialConfig | None = None
) -> dict[str, Any]:
    """Bind Claude and Pi to their metered protocols for explicitly priced models.

    Carries only a placeholder credential reference, so it is safe to show in
    model catalogs and to persist in session inference snapshots.
    """
    config = config or FundedTrialConfig()
    allowlist = sorted(model for model in models if model not in config.model_routes)
    result: dict[str, Any] = {
        "providers": {
            TRIAL_PROVIDER: {
                "kind": "gateway",
                "anthropic": {
                    "base_url": server_url.rstrip("/") + GATEWAY_PATH,
                    "api_key_ref": _TOKEN_REF,
                },
            }
        },
        "inference": {
            "harnesses": {
                harness: {
                    "provider": TRIAL_PROVIDER,
                    "default_model": allowlist[0],
                    "model_allowlist": allowlist,
                }
                for harness in TRIAL_HARNESSES
                if allowlist
            }
        },
    }

    chat_models = sorted(model for model in models if model in config.model_routes)
    if chat_models:
        result["providers"][CHAT_PROVIDER] = {
            "kind": "gateway",
            "display_name": "Hosted models",
            "openai": {
                "base_url": server_url.rstrip("/") + CHAT_GATEWAY_PATH,
                "api_key_ref": _TOKEN_REF,
                "wire_api": "chat",
                "max_output_tokens": config.max_output_tokens,
            },
            "model_catalog": {
                model: {
                    "displayName": config.model_routes[model].display_name,
                    "providerLabel": config.chat_providers[
                        config.model_routes[model].provider
                    ].display_name,
                    "pricing": {
                        "input": config.model_pricing[model].input_per_token * 1_000_000,
                        "output": config.model_pricing[model].output_per_token * 1_000_000,
                        "cacheRead": compute_llm_cost(
                            {"cache_read_input_tokens": 1_000_000}, config.model_pricing[model]
                        ),
                        "cacheWrite": compute_llm_cost(
                            {"cache_creation_input_tokens": 1_000_000}, config.model_pricing[model]
                        ),
                    },
                }
                for model in chat_models
            },
        }
        for harness in CHAT_HARNESSES:
            result["inference"]["harnesses"][harness] = {
                "provider": CHAT_PROVIDER,
                "default_model": chat_models[0],
                "model_allowlist": chat_models,
            }
    return result


def bind_trial_inference(deployment: Any, policy: FundedTrialPolicy) -> None:
    """Give each trial target the gateway inference profile, when models are priced.

    Without priced models the targets keep no inference binding and their
    launches fail closed at the model picker.
    """
    models = tuple(policy.config.model_pricing)
    if not policy.enabled or not models:
        return
    deployment.configs = tuple(
        replace(
            target,
            host_config={
                **(target.host_config or {}),
                **trial_inference_config(target.server_url, models, policy.config),
            },
        )
        if getattr(target, "funding", None) == "trial"
        else target
        for target in deployment.configs
    )


def with_gateway_token(deployment: Any, token: str) -> Any:
    """Copy of *deployment* whose trial targets launch with *token* in the host env.

    The host config keeps the placeholder reference, which the host forwards to
    its runners, and the token travels as launch-only environment. It is never
    written to the sandbox config file or the persisted session snapshot.
    """
    from omnigent.onboarding.sandboxes.base import HOST_LAUNCH_ENV_KEY

    configs = []
    for target in deployment.configs:
        provider = ((target.host_config or {}).get("providers") or {}).get(TRIAL_PROVIDER)
        if getattr(target, "funding", None) != "trial" or not isinstance(provider, dict):
            configs.append(target)
            continue
        host_config = copy.deepcopy(target.host_config)
        host_config[HOST_LAUNCH_ENV_KEY] = {_TOKEN_REF.removeprefix("env:"): token}
        configs.append(replace(target, host_config=host_config))
    return replace(deployment, configs=tuple(configs))


@dataclass(frozen=True)
class TrialLaunch:
    """The deployment to launch with and the compute hold it reserved, if any."""

    deployment: Any
    charge: TrialCharge | None = None


def prepare_trial_launch(
    deployment: Any,
    *,
    provider: str | None,
    owner: str | None,
    session_id: str,
    root_session_id: str,
    phase: str,
    launch_id: str,
    capabilities: tuple[str, ...] = (),
) -> TrialLaunch:
    """Reserve compute and arm the workspace's gateway credential for one launch.

    Returns *deployment* unchanged for operator-funded targets. The token
    expires with the reserved compute lifetime, so an over-running sandbox
    loses model access instead of spending past its hold.
    """
    charge = admit_managed_launch(
        deployment,
        provider=provider,
        owner=owner,
        session_id=session_id,
        root_session_id=root_session_id,
        phase=phase,
        launch_id=launch_id,
        capabilities=capabilities,
    )
    if charge is None:
        return TrialLaunch(deployment)
    policy: FundedTrialPolicy = deployment.funded_trial
    try:
        token = policy.mint_gateway_token(
            owner,
            root_session_id=root_session_id,
            session_id=session_id,
            lifetime_s=int(policy.config.max_compute_hours * 3600),
        )
    except FundedTrialDenied:
        # No sandbox will start, so the compute hold must not stay reserved.
        assert policy.store is not None
        policy.store.release(charge.id)
        raise
    return TrialLaunch(with_gateway_token(deployment, token), charge)
