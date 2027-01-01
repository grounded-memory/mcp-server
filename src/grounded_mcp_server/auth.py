"""Environment-backed bot identities and authorization scopes."""

from dataclasses import dataclass
from hmac import compare_digest
import json
import os
from collections.abc import Mapping

from .models import TRUST_LEVELS, short_name


class AuthenticationError(PermissionError):
    """A required bot credential was missing or invalid."""


class AuthorizationError(PermissionError):
    """The authenticated bot is outside the requested scope."""


@dataclass(frozen=True)
class BotIdentity:
    bot_id: str
    display_name: str
    allowed_tenants: frozenset[str]
    allowed_trust_levels: frozenset[str]
    allowed_tools: frozenset[str] = frozenset({"*"})


_PUBLIC = frozenset({"operatorData", "reviewedData"})
_BOOK = "tenant-book-pipeline-syn"
_QUESTION = "tenant-question-review-syn"
_SAMPLES = "mvp-samples"
_DEFAULTS = {
    "book-bot": BotIdentity("book-bot", "Book Bot", frozenset({_SAMPLES, _BOOK}), _PUBLIC),
    "question-writing-bot": BotIdentity("question-writing-bot", "Question Writing Bot", frozenset({_SAMPLES, _QUESTION}), _PUBLIC),
    "review-bot": BotIdentity("review-bot", "Review Bot", frozenset({_SAMPLES, _BOOK, _QUESTION}), _PUBLIC),
    "dev-agent": BotIdentity("dev-agent", "Dev Agent", frozenset({"*"}), TRUST_LEVELS),
}


def _scope(config: dict, key: str, default: frozenset[str]) -> frozenset[str]:
    if key not in config:
        return default
    values = config[key]
    if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
        raise ValueError(f"{key} must be a JSON array of non-empty strings")
    return frozenset(values)


class AuthRegistry:
    def __init__(self, environ: Mapping[str, str] | None = None, *, allow_default_token: bool = True):
        env = os.environ if environ is None else environ
        tokens: dict[str, BotIdentity] = {}

        def register(token: str, identity: BotIdentity) -> None:
            if not token:
                raise ValueError("Empty bot credentials are not supported")
            if token in tokens and tokens[token] != identity:
                raise ValueError("A bot credential has conflicting policies")
            tokens[token] = identity

        for name, policy in _DEFAULTS.items():
            token = env.get("GROUNDED_MCP_TOKEN_" + name.upper().replace("-", "_"))
            if token:
                register(token, policy)
        try:
            overrides = json.loads(env.get("GROUNDED_MCP_BOT_TOKENS_JSON") or "{}")
        except json.JSONDecodeError:
            raise ValueError("Invalid GROUNDED_MCP_BOT_TOKENS_JSON") from None
        if not isinstance(overrides, dict):
            raise ValueError("GROUNDED_MCP_BOT_TOKENS_JSON must map credentials to bot policies")
        for token, config in overrides.items():
            if not isinstance(config, dict) or not isinstance(name := config.get("bot_id"), str) or not name:
                raise ValueError("Each bot policy requires a non-empty bot_id")
            default = _DEFAULTS.get(name, BotIdentity(name, name, frozenset(), frozenset()))
            display_name = config.get("display_name", default.display_name)
            trust = _scope(config, "allowed_trust_levels", default.allowed_trust_levels)
            if not isinstance(display_name, str) or not trust <= TRUST_LEVELS:
                raise ValueError("Invalid bot display name or trust levels")
            register(token, BotIdentity(name, display_name,
                                       _scope(config, "allowed_tenants", default.allowed_tenants), trust,
                                       _scope(config, "allowed_tools", default.allowed_tools)))
        self._tokens = tuple((token.encode("utf-8"), identity) for token, identity in tokens.items())
        self._default_token = env.get("GROUNDED_MCP_DEFAULT_TOKEN") if allow_default_token else None

    @classmethod
    def from_env(cls, *, allow_default_token: bool = True) -> "AuthRegistry":
        return cls(allow_default_token=allow_default_token)

    def authenticate(self, token: str | None, *, allow_default: bool = True) -> BotIdentity:
        if token is None and allow_default:
            token = self._default_token
        if not token:
            raise AuthenticationError("Bot token required")
        try:
            candidate = token.encode("utf-8")
        except UnicodeEncodeError:
            raise AuthenticationError("Invalid bot token") from None
        match = None
        for secret, identity in self._tokens:
            if compare_digest(candidate, secret):
                match = identity
        if match is None:
            raise AuthenticationError("Invalid bot token")
        return match

    @staticmethod
    def _allows_tenant(identity: BotIdentity, *values: str | None) -> bool:
        return "*" in identity.allowed_tenants or any(
            value in identity.allowed_tenants or short_name(value) in identity.allowed_tenants
            for value in values if value
        )

    def authorize_tenant(self, identity: BotIdentity, tenant: str | None) -> None:
        if tenant is not None and not self._allows_tenant(identity, tenant):
            raise AuthorizationError("Requested tenant is outside the bot's scope")

    def can_access_record(self, identity: BotIdentity, record: dict) -> bool:
        return (record.get("trustLevel") in identity.allowed_trust_levels
                and self._allows_tenant(identity, record.get("tenantId"), record.get("tenant"))
                and all(self._allows_tenant(identity, tenant) for tenant in record.get("_provenanceTenants", ())))

    def authorize_record(self, identity: BotIdentity, record: dict) -> None:
        if not self.can_access_record(identity, record):
            raise AuthorizationError("Record is outside the bot's tenant or trust scope")

    @staticmethod
    def authorize_tool(identity: BotIdentity, tool_name: str) -> None:
        if "*" not in identity.allowed_tools and tool_name not in identity.allowed_tools:
            raise AuthorizationError("Tool is outside the bot's scope")
