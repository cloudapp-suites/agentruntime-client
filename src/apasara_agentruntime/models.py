# -*- coding: utf-8 -*-
"""Data models for the platform native modules (otel, identity, gateway)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

_REDACTED = "***"


class _Model(BaseModel):
    """Base model: tolerate unknown fields, accept both id spellings."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class OtelSamplerModel(_Model):
    """Sampler configured by the platform for trace collection."""

    name: str
    arg: Optional[float] = None


class OtelClusterModel(_Model):
    """Payload of ``GET /v1/otel/clusters/{cluster_id}``."""

    cluster_id: str = Field(validation_alias=AliasChoices("cluster_id", "clusterId"))
    protocol: str = "http/protobuf"
    endpoint: str
    headers: Dict[str, str] = Field(default_factory=dict)
    signals: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    sampler: Optional[OtelSamplerModel] = None
    expires_at: Optional[datetime] = None

    def signal_endpoint(self, signal: str) -> str:
        """Return the per-signal endpoint, falling back to the shared one."""
        entry = self.signals.get(signal) or {}
        return str(entry.get("endpoint") or self.endpoint)


class WorkloadIdentity(_Model):
    """An agent workload that can request resource credentials."""

    name: str
    description: Optional[str] = None
    allowed_return_urls: List[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_return_urls", "allowedReturnUrls"),
    )
    tags: Dict[str, str] = Field(default_factory=dict)
    created_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("created_at", "createdAt")
    )


class CredentialProvider(_Model):
    """A stored outbound credential (API key or OAuth2 client)."""

    name: str
    type: str = Field(validation_alias=AliasChoices("type", "credential_type"))
    vendor: Optional[str] = None
    status: Optional[str] = None
    description: Optional[str] = None
    scopes: List[str] = Field(default_factory=list)
    created_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("created_at", "createdAt")
    )


class WorkloadAccessToken(str):
    """A workload access token that also remembers its expiry.

    Behaves as ``str`` so it can be passed to any HTTP client, while carrying
    ``expires_at`` for callers that want to refresh proactively.
    """

    __slots__ = ("_expires_at",)

    def __new__(cls, token: str, expires_at: Optional[datetime] = None) -> "WorkloadAccessToken":
        if not token or not isinstance(token, str):
            raise ValueError("workload access token must be a non-empty string")
        instance = super().__new__(cls, token)
        instance._expires_at = expires_at
        return instance

    @property
    def token(self) -> str:
        """The raw token string."""
        return str(self)

    @property
    def expires_at(self) -> Optional[datetime]:
        """When the platform stops honouring this token, if it said."""
        return self._expires_at

    def __repr__(self) -> str:
        return f"WorkloadAccessToken({_REDACTED})"

    def __str__(self) -> str:
        return str.__str__(self)


class OAuth2TokenResult(_Model):
    """Outcome of a resource OAuth2 token request."""

    access_token: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("access_token", "accessToken")
    )
    authorization_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("authorization_url", "authorizationUrl"),
    )
    session_status: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("session_status", "sessionStatus")
    )
    session_uri: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("session_uri", "sessionUri")
    )
    expires_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("expires_at", "expiresAt")
    )

    @property
    def needs_user_authorization(self) -> bool:
        """Whether the caller must send a user to ``authorization_url``."""
        return bool(self.authorization_url) and not self.access_token

    def __repr__(self) -> str:
        shown = self.model_dump(exclude={"access_token"})
        if self.access_token:
            shown["access_token"] = _REDACTED
        return f"OAuth2TokenResult({shown!r})"


class GatewayModel(_Model):
    """Payload of a gateway resource."""

    id: str = Field(validation_alias=AliasChoices("id", "gateway_id", "gatewayId"))
    name: Optional[str] = None
    url: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("url", "gateway_url", "gatewayUrl")
    )
    status: Optional[str] = None
    protocol: Optional[str] = None
    auth: Optional[Dict[str, Any]] = None
    description: Optional[str] = None
    created_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("created_at", "createdAt")
    )
    updated_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("updated_at", "updatedAt")
    )


class TargetModel(_Model):
    """Payload of a gateway target."""

    id: str = Field(validation_alias=AliasChoices("id", "target_id", "targetId"))
    name: Optional[str] = None
    kind: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("kind", "target_type", "targetType")
    )
    spec: Optional[Dict[str, Any]] = Field(
        default=None,
        validation_alias=AliasChoices("spec", "target_configuration", "targetConfiguration"),
    )
    auth: Optional[Dict[str, Any]] = None
    status: Optional[str] = None
    description: Optional[str] = None
    created_at: Optional[datetime] = Field(
        default=None, validation_alias=AliasChoices("created_at", "createdAt")
    )


__all__ = [
    "CredentialProvider",
    "GatewayModel",
    "OAuth2TokenResult",
    "OtelClusterModel",
    "TargetModel",
    "WorkloadAccessToken",
    "WorkloadIdentity",
]
