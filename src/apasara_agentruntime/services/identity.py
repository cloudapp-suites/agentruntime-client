# -*- coding: utf-8 -*-
"""Identity service: workload identities, credential providers, token exchange.

Operation names follow Amazon Bedrock AgentCore Identity so the concepts are
recognisable, while parameters and payloads are platform native: no ARNs, no
SigV4, no boto3 wire compatibility.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import AuthenticationError, ValidationError
from ..models import CredentialProvider, OAuth2TokenResult, WorkloadAccessToken, WorkloadIdentity
from ..pagination import Page, iter_pages, page_from_payload, split_list_params
from ..transport import Transport

DEFAULT_IDENTITY_PATH = "/v1/identity"

#: Identity token injected for harness workloads.
IDENTITY_TOKEN_ENV = "AGENT_IDENTITY_TOKEN"
IDENTITY_TOKEN_PATH_ENV = "AGENT_IDENTITY_TOKEN_PATH"
DEFAULT_IDENTITY_TOKEN_PATH = "/var/run/agentruntime/credentials/identity/token"

#: Flows accepted by :meth:`IdentityService.get_resource_oauth2_token`.
OAUTH2_FLOWS = ("user_federation", "m2m", "on_behalf_of_token_exchange")


def identity_token(environment: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Read the workload identity token, re-reading the source on every call.

    Priority: ``AGENT_IDENTITY_TOKEN`` (direct value) > the file at
    ``AGENT_IDENTITY_TOKEN_PATH`` (default mount path). Returns ``None`` when
    unavailable, never caching so kubelet secret rotation takes effect.
    """
    env: Mapping[str, str] = os.environ if environment is None else environment
    direct = env.get(IDENTITY_TOKEN_ENV)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    path = env.get(IDENTITY_TOKEN_PATH_ENV) or DEFAULT_IDENTITY_TOKEN_PATH
    if not isinstance(path, (str, os.PathLike)):
        return None
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return token or None


def require_identity_token(environment: Optional[Mapping[str, str]] = None) -> str:
    """Return the identity token or raise :class:`AuthenticationError`."""
    token = identity_token(environment)
    if not token:
        raise AuthenticationError(
            "identity token is unavailable; set AGENT_IDENTITY_TOKEN or "
            "AGENT_IDENTITY_TOKEN_PATH"
        )
    return token


def _require_name(value: Any, field: str) -> str:
    if not value or not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} is required and must be a non-empty string")
    return value.strip()


def _require_token(value: Any, field: str = "workload_access_token") -> str:
    if value is None:
        raise ValidationError(f"{field} is required")
    if isinstance(value, WorkloadAccessToken):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ValidationError(f"{field} must be a non-empty string or WorkloadAccessToken")


class IdentityService:
    """Manage workload identities and fetch resource credentials."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
        *,
        environment: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._environment: Mapping[str, str] = (
            os.environ if environment is None else environment
        )

    def identity_token(self) -> Optional[str]:
        """The workload identity token from the platform-injected source."""
        return identity_token(self._environment)

    def require_identity_token(self) -> str:
        """The workload identity token, or :class:`AuthenticationError`."""
        return require_identity_token(self._environment)

    def _base_url(self) -> str:
        return self._bootstrap.module_base_url("identity") or (
            f"{self._config.base_url}{DEFAULT_IDENTITY_PATH}"
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        client_token: Optional[str] = None,
    ) -> Any:
        return self._transport.request(
            method,
            path,
            base_url=self._base_url(),
            json_body=json_body,
            params=params,
            client_token=client_token,
        )

    # ── workload identities ─────────────────────────────────────────

    def create_workload_identity(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        allowed_return_urls: Optional[Sequence[str]] = None,
        tags: Optional[Dict[str, str]] = None,
        client_token: Optional[str] = None,
    ) -> WorkloadIdentity:
        """Register an agent workload that may request credentials."""
        body: Dict[str, Any] = {"name": _require_name(name, "name")}
        if description is not None:
            body["description"] = description
        if allowed_return_urls:
            body["allowed_return_urls"] = list(allowed_return_urls)
        if tags:
            body["tags"] = dict(tags)
        payload = self._request(
            "POST", "/workload-identities", json_body=body, client_token=client_token
        )
        return self._parse_identity(payload, body["name"])

    def get_workload_identity(self, name: str) -> WorkloadIdentity:
        """Read one workload identity."""
        payload = self._request("GET", f"/workload-identities/{_require_name(name, 'name')}")
        return self._parse_identity(payload, name)

    def list_workload_identities(
        self,
        *,
        limit: Optional[int] = None,
        next_token: Optional[str] = None,
    ) -> Page[WorkloadIdentity]:
        """Return one page of workload identities."""
        params, _ = split_list_params(limit, next_token)
        payload = self._request("GET", "/workload-identities", params=params)
        return page_from_payload(
            payload,
            lambda item: self._parse_identity(item, None),
            resource_key="workload_identities",
        )

    def iter_workload_identities(self, *, limit: Optional[int] = 50) -> Iterator[WorkloadIdentity]:
        """Iterate every workload identity, following the cursor."""
        return iter_pages(lambda token: self.list_workload_identities(limit=limit, next_token=token))

    def update_workload_identity(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        allowed_return_urls: Optional[Sequence[str]] = None,
        tags: Optional[Dict[str, str]] = None,
    ) -> WorkloadIdentity:
        """Update mutable fields of a workload identity."""
        body: Dict[str, Any] = {}
        if description is not None:
            body["description"] = description
        if allowed_return_urls is not None:
            body["allowed_return_urls"] = list(allowed_return_urls)
        if tags is not None:
            body["tags"] = dict(tags)
        if not body:
            raise ValidationError("update_workload_identity requires at least one field")
        payload = self._request(
            "PATCH", f"/workload-identities/{_require_name(name, 'name')}", json_body=body
        )
        return self._parse_identity(payload, name)

    def delete_workload_identity(self, name: str) -> None:
        """Delete a workload identity."""
        self._request("DELETE", f"/workload-identities/{_require_name(name, 'name')}")

    # ── credential providers ────────────────────────────────────────

    def create_api_key_credential_provider(
        self,
        name: str,
        api_key: str,
        *,
        description: Optional[str] = None,
        tags: Optional[Dict[str, str]] = None,
        client_token: Optional[str] = None,
    ) -> CredentialProvider:
        """Store an outbound API key the platform injects for agents."""
        if not api_key or not isinstance(api_key, str):
            raise ValidationError("api_key is required")
        body: Dict[str, Any] = {
            "name": _require_name(name, "name"),
            "type": "api_key",
            "api_key": api_key,
        }
        if description is not None:
            body["description"] = description
        if tags:
            body["tags"] = dict(tags)
        payload = self._request(
            "POST", "/credential-providers", json_body=body, client_token=client_token
        )
        return self._parse_provider(payload, body["name"], "api_key")

    def create_oauth2_credential_provider(
        self,
        name: str,
        vendor: str,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        scopes: Optional[Sequence[str]] = None,
        discovery_url: Optional[str] = None,
        authorization_url: Optional[str] = None,
        token_url: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[Dict[str, str]] = None,
        client_token: Optional[str] = None,
    ) -> CredentialProvider:
        """Store an outbound OAuth2 client.

        ``vendor="custom"`` requires explicit ``authorization_url`` and
        ``token_url`` (or a ``discovery_url``); preset vendors may fill them in
        server-side.
        """
        vendor_name = _require_name(vendor, "vendor")
        if vendor_name == "custom" and not (discovery_url or (authorization_url and token_url)):
            raise ValidationError(
                "vendor='custom' requires discovery_url, or both authorization_url "
                "and token_url"
            )
        if vendor_name != "custom" and not (client_id or discovery_url):
            raise ValidationError(
                "a preset vendor requires at least client_id or discovery_url"
            )
        body: Dict[str, Any] = {
            "name": _require_name(name, "name"),
            "type": "oauth2",
            "vendor": vendor_name,
        }
        for key, value in (
            ("client_id", client_id),
            ("client_secret", client_secret),
            ("discovery_url", discovery_url),
            ("authorization_url", authorization_url),
            ("token_url", token_url),
            ("description", description),
        ):
            if value is not None:
                body[key] = value
        if scopes:
            body["scopes"] = list(scopes)
        if tags:
            body["tags"] = dict(tags)
        payload = self._request(
            "POST", "/credential-providers", json_body=body, client_token=client_token
        )
        return self._parse_provider(payload, body["name"], "oauth2")

    def get_credential_provider(self, name: str) -> CredentialProvider:
        """Read one credential provider (secrets are never returned)."""
        payload = self._request("GET", f"/credential-providers/{_require_name(name, 'name')}")
        return self._parse_provider(payload, name, None)

    def list_credential_providers(
        self,
        *,
        limit: Optional[int] = None,
        next_token: Optional[str] = None,
        type: Optional[str] = None,
    ) -> Page[CredentialProvider]:
        """Return one page of credential providers."""
        params, _ = split_list_params(limit, next_token, type=type)
        payload = self._request("GET", "/credential-providers", params=params)
        return page_from_payload(
            payload,
            lambda item: self._parse_provider(item, None, None),
            resource_key="credential_providers",
        )

    def update_credential_provider(self, name: str, **fields: Any) -> CredentialProvider:
        """Update mutable provider fields (rotation, scopes, description)."""
        if not fields:
            raise ValidationError("update_credential_provider requires at least one field")
        payload = self._request(
            "PATCH",
            f"/credential-providers/{_require_name(name, 'name')}",
            json_body=dict(fields),
        )
        return self._parse_provider(payload, name, None)

    def delete_credential_provider(self, name: str) -> None:
        """Delete a credential provider and its stored secret."""
        self._request("DELETE", f"/credential-providers/{_require_name(name, 'name')}")

    # ── data plane ──────────────────────────────────────────────────

    def get_workload_access_token(
        self,
        workload_name: str,
        *,
        user_token: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> WorkloadAccessToken:
        """Exchange a caller identity for a workload access token.

        Exactly one of ``user_token`` (a JWT the platform can verify) or
        ``user_id`` (an opaque identifier supplied by a trusted caller) must be
        given. The platform binds the token to the workload, the user and the
        tenant; holding a valid API key is never sufficient on its own.
        """
        _require_name(workload_name, "workload_name")
        if bool(user_token) == bool(user_id):
            raise ValidationError(
                "provide exactly one of user_token or user_id; user_token is "
                "preferred because the platform can verify it"
            )
        body: Dict[str, Any] = {"workload_name": workload_name}
        if user_token:
            body["user_token"] = user_token
        else:
            body["user_id"] = user_id
        payload = self._request("POST", "/workload-access-tokens", json_body=body)
        return self._parse_token(payload)

    def get_resource_api_key(
        self,
        workload_access_token: Any,
        provider_name: str,
    ) -> str:
        """Fetch a stored API key on behalf of a user and workload."""
        body = {
            "workload_access_token": _require_token(workload_access_token),
            "provider_name": _require_name(provider_name, "provider_name"),
        }
        payload = self._request("POST", "/resource-api-keys", json_body=body)
        api_key = self._extract(payload, ("api_key", "apiKey", "value"))
        if not api_key or not isinstance(api_key, str):
            raise ValidationError("the platform did not return an api_key")
        return api_key

    def get_resource_oauth2_token(
        self,
        workload_access_token: Any,
        provider_name: str,
        scopes: Sequence[str],
        *,
        flow: str = "user_federation",
        return_url: Optional[str] = None,
        force_authentication: bool = False,
        custom_parameters: Optional[Dict[str, str]] = None,
        session_uri: Optional[str] = None,
        audiences: Optional[Sequence[str]] = None,
        resources: Optional[Sequence[str]] = None,
    ) -> OAuth2TokenResult:
        """Fetch an OAuth2 token, or the URL a user must approve.

        For ``flow="user_federation"`` the platform may answer with
        ``authorization_url`` instead of a token; ``return_url`` must be part of
        the workload identity allow-list.
        """
        if flow not in OAUTH2_FLOWS:
            raise ValidationError(f"flow must be one of {list(OAUTH2_FLOWS)}, got {flow!r}")
        if not scopes:
            raise ValidationError("scopes is required and must not be empty")
        body: Dict[str, Any] = {
            "workload_access_token": _require_token(workload_access_token),
            "provider_name": _require_name(provider_name, "provider_name"),
            "scopes": list(scopes),
            "flow": flow,
        }
        if return_url is not None:
            body["return_url"] = return_url
        if force_authentication:
            body["force_authentication"] = True
        if custom_parameters:
            body["custom_parameters"] = dict(custom_parameters)
        if session_uri:
            body["session_uri"] = session_uri
        if audiences:
            body["audiences"] = list(audiences)
        if resources:
            body["resources"] = list(resources)
        payload = self._request("POST", "/resource-oauth2-tokens", json_body=body)
        return self._parse_oauth2(payload)

    def complete_resource_token_auth(
        self,
        session_uri: str,
        *,
        code: Optional[str] = None,
        workload_access_token: Optional[Any] = None,
    ) -> OAuth2TokenResult:
        """Finish a three-legged authorization started earlier."""
        body: Dict[str, Any] = {"session_uri": _require_name(session_uri, "session_uri")}
        if code is not None:
            body["code"] = code
        if workload_access_token is not None:
            body["workload_access_token"] = _require_token(workload_access_token)
        payload = self._request("POST", "/resource-token-auths:complete", json_body=body)
        return self._parse_oauth2(payload)

    # ── parsing ─────────────────────────────────────────────────────

    @staticmethod
    def _extract(payload: Any, keys: Sequence[str]) -> Any:
        if isinstance(payload, dict):
            for key in keys:
                if key in payload and payload[key] is not None:
                    return payload[key]
        return None

    def _parse_identity(self, payload: Any, fallback_name: Optional[str]) -> WorkloadIdentity:
        if isinstance(payload, dict):
            data = dict(payload)
            inner = data.get("workload_identity") or data.get("workloadIdentity")
            if isinstance(inner, dict):
                data = dict(inner)
            data.setdefault("name", fallback_name)
            if data.get("name"):
                return WorkloadIdentity.model_validate(data)
        if fallback_name:
            return WorkloadIdentity(name=fallback_name)
        raise ValidationError("the platform did not return a workload identity")

    def _parse_provider(
        self,
        payload: Any,
        fallback_name: Optional[str],
        fallback_type: Optional[str],
    ) -> CredentialProvider:
        data: Dict[str, Any] = {}
        if isinstance(payload, dict):
            data = dict(payload)
            inner = data.get("credential_provider") or data.get("credentialProvider")
            if isinstance(inner, dict):
                data = dict(inner)
        data.setdefault("name", fallback_name)
        data.setdefault("type", fallback_type or "api_key")
        if not data.get("name"):
            raise ValidationError("the platform did not return a credential provider")
        return CredentialProvider.model_validate(data)

    def _parse_token(self, payload: Any) -> WorkloadAccessToken:
        token = self._extract(
            payload, ("token", "workload_access_token", "workloadAccessToken", "access_token")
        )
        if not token or not isinstance(token, str):
            raise ValidationError("the platform did not return a workload access token")
        expires_at = self._extract(payload, ("expires_at", "expiresAt"))
        parsed_expiry = None
        if isinstance(expires_at, str):
            try:
                from datetime import datetime

                parsed_expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            except ValueError:
                parsed_expiry = None
        return WorkloadAccessToken(token, expires_at=parsed_expiry)

    def _parse_oauth2(self, payload: Any) -> OAuth2TokenResult:
        if not isinstance(payload, dict):
            raise ValidationError("the platform did not return an oauth2 token result")
        return OAuth2TokenResult.model_validate(payload)

    def __repr__(self) -> str:
        return f"IdentityService(base_url={self._base_url()!r})"


__all__ = [
    "DEFAULT_IDENTITY_PATH",
    "DEFAULT_IDENTITY_TOKEN_PATH",
    "IDENTITY_TOKEN_ENV",
    "IDENTITY_TOKEN_PATH_ENV",
    "OAUTH2_FLOWS",
    "IdentityService",
    "identity_token",
    "require_identity_token",
]
