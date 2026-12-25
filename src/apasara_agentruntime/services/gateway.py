# -*- coding: utf-8 -*-
"""Gateway service: MCP gateways and their targets.

Resource and operation names follow Amazon Bedrock AgentCore Gateway; parameters
are platform native. Inbound authorization must always be stated explicitly, so
an accidentally public gateway cannot be created by omission.
"""
from __future__ import annotations

import inspect
import threading
from datetime import timedelta
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence
from urllib.parse import urlparse

import httpx

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import (
    ConfigurationError,
    NotSupportedError,
    RequestTimeoutError,
    ValidationError,
)
from ..models import GatewayModel, TargetModel
from ..pagination import Page, iter_pages, page_from_payload, split_list_params
from ..transport import Transport, inject_trace_context

DEFAULT_GATEWAY_PATH = "/v1/gateways"

#: Gateway protocols understood by the platform.
GATEWAY_PROTOCOLS = ("mcp", "http")
#: Target kinds understood by the platform.
TARGET_KINDS = ("openapi", "mcp", "http")

MCP_INSTALL_HINT = (
    "gateway.session() needs the MCP client; install with: "
    "pip install 'apasara-agentruntime[mcp]'"
)


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class _GatewayTracingAuth(httpx.Auth):
    """Adds the current per-call trace headers to outbound requests."""

    def __init__(self, holder: Callable[[], Dict[str, str]]) -> None:
        self._holder = holder

    def _apply(self, request: httpx.Request) -> None:
        for key, value in self._holder().items():
            request.headers[key] = value

    def sync_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request

    async def async_auth_flow(self, request: httpx.Request):
        self._apply(request)
        yield request


def _no_redirect_http_client_factory(
    headers: Optional[Dict[str, str]] = None,
    timeout: Any = None,
    auth: Any = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout if timeout is not None else httpx.Timeout(60.0),
        auth=auth,
        follow_redirects=False,
        max_redirects=0,
    )


class _Unset:
    """Sentinel distinguishing "omitted" from an explicit ``None``."""

    _instance: Optional["_Unset"] = None

    def __new__(cls) -> "_Unset":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "<unset>"


UNSET = _Unset()


class GatewayAuth:
    """Factory for inbound authorization configuration."""

    @staticmethod
    def none() -> Dict[str, Any]:
        """Explicitly allow unauthenticated callers (public gateway)."""
        return {"type": "none"}

    @staticmethod
    def custom_jwt(
        discovery_url: str,
        *,
        allowed_clients: Optional[Sequence[str]] = None,
        allowed_audiences: Optional[Sequence[str]] = None,
        allowed_scopes: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Accept JWTs issued by an external identity provider."""
        if not discovery_url or not isinstance(discovery_url, str):
            raise ValidationError("discovery_url is required for custom_jwt")
        config: Dict[str, Any] = {"discovery_url": discovery_url}
        if allowed_clients:
            config["allowed_clients"] = list(allowed_clients)
        if allowed_audiences:
            config["allowed_audiences"] = list(allowed_audiences)
        if allowed_scopes:
            config["allowed_scopes"] = list(allowed_scopes)
        return {"type": "custom_jwt", "custom_jwt": config}

    @staticmethod
    def api_key(provider_name: str) -> Dict[str, Any]:
        """Accept platform API keys stored under a credential provider."""
        if not provider_name or not isinstance(provider_name, str):
            raise ValidationError("provider_name is required for api_key auth")
        return {"type": "api_key", "provider_name": provider_name}


class TargetAuth:
    """Factory for outbound (gateway -> target) authorization."""

    @staticmethod
    def none() -> Dict[str, Any]:
        """Call the target without credentials."""
        return {"type": "none"}

    @staticmethod
    def api_key(provider_name: str) -> Dict[str, Any]:
        """Inject a stored API key when calling the target."""
        if not provider_name or not isinstance(provider_name, str):
            raise ValidationError("provider_name is required for api_key target auth")
        return {"type": "api_key", "provider_name": provider_name}

    @staticmethod
    def oauth2(provider_name: str, scopes: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Inject an OAuth2 token when calling the target."""
        if not provider_name or not isinstance(provider_name, str):
            raise ValidationError("provider_name is required for oauth2 target auth")
        config: Dict[str, Any] = {"type": "oauth2", "provider_name": provider_name}
        if scopes:
            config["scopes"] = list(scopes)
        return config


class TargetCollection:
    """Targets of one gateway."""

    def __init__(self, service: "GatewayService", gateway_id: str) -> None:
        self._service = service
        self._gateway_id = gateway_id

    @property
    def gateway_id(self) -> str:
        return self._gateway_id

    def create(
        self,
        name: str,
        kind: str,
        spec: Any,
        *,
        auth: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        client_token: Optional[str] = None,
    ) -> "Target":
        """Attach a target and return its handle."""
        target = self._service._create_target(
            self._gateway_id,
            name=name,
            kind=kind,
            spec=spec,
            auth=auth,
            description=description,
            client_token=client_token,
        )
        return target

    def get(self, target_id: str) -> "Target":
        """Read one target."""
        return self._service._get_target(self._gateway_id, target_id)

    def list(
        self,
        *,
        limit: Optional[int] = None,
        next_token: Optional[str] = None,
    ) -> Page["Target"]:
        """Return one page of targets."""
        return self._service._list_targets(self._gateway_id, limit=limit, next_token=next_token)

    def iter_all(self, *, limit: int = 50) -> Iterator["Target"]:
        """Iterate every target of this gateway."""
        return iter_pages(lambda token: self.list(limit=limit, next_token=token))

    def update(self, target_id: str, **fields: Any) -> "Target":
        """Update mutable target fields."""
        return self._service._update_target(self._gateway_id, target_id, fields)

    def delete(self, target_id: str) -> None:
        """Detach a target."""
        self._service._delete_target(self._gateway_id, target_id)

    def synchronize(self) -> Dict[str, Any]:
        """Re-import OpenAPI/MCP definitions so tools match the source."""
        return self._service._synchronize_targets(self._gateway_id)

    def __repr__(self) -> str:
        return f"TargetCollection(gateway_id={self._gateway_id!r})"


class Target:
    """Handle for one gateway target."""

    def __init__(self, model: TargetModel, service: "GatewayService", gateway_id: str) -> None:
        self._model = model
        self._service = service
        self._gateway_id = gateway_id

    @property
    def id(self) -> str:
        return self._model.id

    @property
    def name(self) -> Optional[str]:
        return self._model.name

    @property
    def kind(self) -> Optional[str]:
        return self._model.kind

    @property
    def spec(self) -> Optional[Dict[str, Any]]:
        return self._model.spec

    @property
    def auth(self) -> Optional[Dict[str, Any]]:
        return self._model.auth

    @property
    def status(self) -> Optional[str]:
        return self._model.status

    @property
    def description(self) -> Optional[str]:
        return self._model.description

    @property
    def model(self) -> TargetModel:
        """The parsed platform payload."""
        return self._model

    @property
    def raw(self) -> Dict[str, Any]:
        """The payload as returned by the platform."""
        return self._model.model_dump(exclude_none=True)

    def refresh(self) -> "Target":
        """Reload this target from the platform."""
        return self._service._get_target(self._gateway_id, self.id)

    def update(self, **fields: Any) -> "Target":
        """Update mutable fields."""
        return self._service._update_target(self._gateway_id, self.id, fields)

    def delete(self) -> None:
        """Detach this target."""
        self._service._delete_target(self._gateway_id, self.id)

    def __repr__(self) -> str:
        return f"Target(id={self.id!r}, name={self.name!r}, status={self.status!r})"


class Gateway:
    """Handle for one gateway."""

    def __init__(self, model: GatewayModel, service: "GatewayService") -> None:
        self._model = model
        self._service = service
        self.targets = TargetCollection(service, model.id)

    @property
    def id(self) -> str:
        return self._model.id

    @property
    def name(self) -> Optional[str]:
        return self._model.name

    @property
    def url(self) -> Optional[str]:
        """The MCP (or HTTP) endpoint agents connect to."""
        return self._model.url

    @property
    def status(self) -> Optional[str]:
        return self._model.status

    @property
    def protocol(self) -> Optional[str]:
        return self._model.protocol

    @property
    def auth(self) -> Optional[Dict[str, Any]]:
        return self._model.auth

    @property
    def description(self) -> Optional[str]:
        return self._model.description

    @property
    def model(self) -> GatewayModel:
        """The parsed platform payload."""
        return self._model

    @property
    def raw(self) -> Dict[str, Any]:
        """The payload as returned by the platform."""
        return self._model.model_dump(exclude_none=True)

    def refresh(self) -> "Gateway":
        """Reload this gateway from the platform."""
        return self._service.get(self.id)

    def delete(self) -> None:
        """Delete this gateway and its targets."""
        self._service.delete(self.id)

    def __repr__(self) -> str:
        return f"Gateway(id={self.id!r}, name={self.name!r}, status={self.status!r})"


class GatewaySession:
    """Synchronous MCP session against a gateway endpoint.

    The official MCP client is async-only, so this bridge runs one persistent
    anyio portal for the lifetime of the session and keeps every call on the
    same task, which the MCP transport requires.
    """

    def __init__(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> None:
        if not url:
            raise ValidationError("gateway url is required for a session")
        self._url = url
        self._headers = dict(headers or {})
        self._timeout = timeout
        self._portal_cm: Any = None
        self._portal: Any = None
        self._transport_cm: Any = None
        self._session_cm: Any = None
        self._session: Any = None
        self._fail_after: Any = None
        self._trace_headers: Dict[str, str] = {}
        self._auth: Optional[_GatewayTracingAuth] = None
        self._call_lock = threading.Lock()
        self._closed = False

    @property
    def url(self) -> str:
        return self._url

    def __enter__(self) -> "GatewaySession":
        try:
            from anyio import fail_after
            from anyio.from_thread import start_blocking_portal
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client
        except ImportError as exc:  # pragma: no cover - depends on extras
            raise NotSupportedError(MCP_INSTALL_HINT) from exc

        self._fail_after = fail_after
        self._auth = _GatewayTracingAuth(lambda: dict(self._trace_headers))
        base_headers = dict(self._headers)
        inject_trace_context(base_headers)
        transport_kwargs: Dict[str, Any] = {}
        if _supports_kwarg(streamablehttp_client, "auth"):
            transport_kwargs["auth"] = self._auth
        if _supports_kwarg(streamablehttp_client, "httpx_client_factory"):
            transport_kwargs["httpx_client_factory"] = _no_redirect_http_client_factory

        self._portal_cm = start_blocking_portal()
        self._portal = self._portal_cm.__enter__()
        try:
            self._transport_cm = self._portal.wrap_async_context_manager(
                streamablehttp_client(
                    self._url, headers=base_headers or None, **transport_kwargs
                )
            )
            read_stream, write_stream, _get_session_id = self._transport_cm.__enter__()
            self._session_cm = self._portal.wrap_async_context_manager(
                ClientSession(read_stream, write_stream)
            )
            self._session = self._session_cm.__enter__()
            self._portal.call(self._session.initialize)
        except BaseException:
            self.close()
            raise
        return self

    def list_tools(self) -> Any:
        """List the tools the gateway exposes."""
        return self._invoke(
            lambda: self._session.list_tools(), timeout=self._timeout
        )

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        """Call one gateway tool."""
        if not name or not isinstance(name, str):
            raise ValidationError("tool name is required")
        timeout = self._timeout
        read_timeout = timedelta(seconds=timeout) if timeout is not None else None
        return self._invoke(
            lambda: self._session.call_tool(
                name, arguments or {}, read_timeout_seconds=read_timeout
            ),
            timeout=timeout,
        )

    def _invoke(self, factory: Callable[[], Any], *, timeout: Optional[float]) -> Any:
        if self._closed or self._session is None or self._portal is None:
            raise ConfigurationError("gateway session is not open")
        with self._call_lock:
            trace_headers: Dict[str, str] = {}
            inject_trace_context(trace_headers)
            self._trace_headers = trace_headers
            try:
                async def runner() -> Any:
                    if timeout is not None:
                        with self._fail_after(timeout):
                            return await factory()
                    return await factory()

                try:
                    return self._portal.call(runner)
                except TimeoutError as exc:
                    raise RequestTimeoutError(
                        f"gateway session call timed out after {timeout}s"
                    ) from exc
            finally:
                self._trace_headers = {}

    def close(self) -> None:
        """Tear the session, transport and portal down in order."""
        if self._closed:
            return
        self._closed = True
        for closer in (
            lambda: self._session_cm.__exit__(None, None, None) if self._session_cm else None,
            lambda: self._transport_cm.__exit__(None, None, None) if self._transport_cm else None,
            lambda: self._portal_cm.__exit__(None, None, None) if self._portal_cm else None,
        ):
            try:
                closer()
            except Exception:  # pragma: no cover - best effort teardown
                continue
        self._session = None
        self._session_cm = None
        self._transport_cm = None
        self._portal = None
        self._portal_cm = None

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"GatewaySession(url={self._url!r}, open={not self._closed})"


class GatewayService:
    """Manage gateways, targets and MCP sessions."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap
        self._lock = threading.Lock()
        self.auth = GatewayAuth()
        self.target_auth = TargetAuth()

    def _base_url(self) -> str:
        return self._bootstrap.module_base_url("gateway") or (
            f"{self._config.base_url}{DEFAULT_GATEWAY_PATH}"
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

    # ── gateways ────────────────────────────────────────────────────

    def create(
        self,
        name: str,
        *,
        protocol: str = "mcp",
        auth: Any = UNSET,
        description: Optional[str] = None,
        tags: Optional[Dict[str, str]] = None,
        client_token: Optional[str] = None,
    ) -> Gateway:
        """Create a gateway.

        ``auth`` is mandatory: pass ``runtime.gateway.auth.none()`` for an open
        gateway, or ``custom_jwt(...)`` / ``api_key(...)`` for an authenticated
        one. Omitting it is an error rather than a silent public endpoint.
        """
        if not name or not isinstance(name, str) or not name.strip():
            raise ValidationError("name is required and must be a non-empty string")
        if protocol not in GATEWAY_PROTOCOLS:
            raise ValidationError(
                f"protocol must be one of {list(GATEWAY_PROTOCOLS)}, got {protocol!r}"
            )
        if auth is UNSET or auth is None:
            raise ValidationError(
                "auth is required; use runtime.gateway.auth.none() for an open "
                "gateway, or auth.custom_jwt()/auth.api_key() to protect it"
            )
        if not isinstance(auth, dict) or not auth.get("type"):
            raise ValidationError(
                "auth must be built with runtime.gateway.auth.* helpers"
            )
        body: Dict[str, Any] = {
            "name": name.strip(),
            "protocol": protocol,
            "auth": auth,
        }
        if description is not None:
            body["description"] = description
        if tags:
            body["tags"] = dict(tags)
        payload = self._request("POST", "", json_body=body, client_token=client_token)
        return self._parse_gateway(payload, body["name"])

    def get(self, identifier: str) -> Gateway:
        """Read one gateway by id or name."""
        payload = self._request("GET", f"/{self._encode(identifier)}")
        return self._parse_gateway(payload, identifier)

    def list(
        self,
        *,
        limit: Optional[int] = None,
        next_token: Optional[str] = None,
    ) -> Page[Gateway]:
        """Return one page of gateways."""
        params, _ = split_list_params(limit, next_token)
        payload = self._request("GET", "", params=params)
        return page_from_payload(
            payload,
            lambda item: self._parse_gateway(item, None),
            resource_key="gateways",
        )

    def iter_all(self, *, limit: int = 50) -> Iterator[Gateway]:
        """Iterate every gateway, following the cursor."""
        return iter_pages(lambda token: self.list(limit=limit, next_token=token))

    def update(self, identifier: str, **fields: Any) -> Gateway:
        """Update mutable gateway fields."""
        if not fields:
            raise ValidationError("update requires at least one field")
        payload = self._request("PATCH", f"/{self._encode(identifier)}", json_body=dict(fields))
        return self._parse_gateway(payload, identifier)

    def delete(self, identifier: str) -> None:
        """Delete a gateway."""
        self._request("DELETE", f"/{self._encode(identifier)}")

    def session(
        self,
        identifier: str,
        *,
        bearer_token: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        url: Optional[str] = None,
    ) -> GatewaySession:
        """Open a synchronous MCP session against a gateway.

        Args:
            identifier: Gateway id or name, used to resolve the endpoint when
                ``url`` is omitted.
            bearer_token: Inbound token for ``custom_jwt`` gateways.
            headers: Extra headers merged over the defaults.
            url: Use this endpoint instead of resolving the gateway.
        """
        endpoint = url
        if endpoint is None:
            gateway = self.get(identifier)
            endpoint = gateway.url
            if not endpoint:
                raise ConfigurationError(
                    f"gateway {identifier!r} has no url; pass url= explicitly"
                )
        explicit_url = url is not None
        parsed = urlparse(endpoint)
        if parsed.scheme == "http":
            if not self._config.allow_insecure:
                raise ConfigurationError(
                    "gateway session url must use https (pass allow_insecure=True "
                    "for local debugging)"
                )
        elif parsed.scheme != "https":
            raise ConfigurationError("gateway session url must be an http(s) URL")

        session_headers: Dict[str, str] = {
            "Accept": "application/json, text/event-stream",
        }
        if bearer_token:
            session_headers["Authorization"] = f"Bearer {bearer_token}"
        elif (
            not explicit_url
            and self._config.api_key
            and self._config.is_trusted_url(endpoint)
        ):
            # Only a gateway resolved by the control plane on the entry origin
            # (or an explicitly trusted origin) inherits the platform key; an
            # explicit url or a foreign host must state its own credentials.
            session_headers["Authorization"] = f"Bearer {self._config.api_key}"
        if headers:
            session_headers.update(dict(headers))
        return GatewaySession(endpoint, headers=session_headers, timeout=self._config.timeout)

    # ── targets ─────────────────────────────────────────────────────

    def _encode(self, identifier: str) -> str:
        if not identifier or not isinstance(identifier, str) or not identifier.strip():
            raise ValidationError("gateway identifier is required")
        from urllib.parse import quote

        return quote(identifier.strip(), safe="")

    def _create_target(
        self,
        gateway_id: str,
        *,
        name: str,
        kind: str,
        spec: Any,
        auth: Optional[Dict[str, Any]] = None,
        description: Optional[str] = None,
        client_token: Optional[str] = None,
    ) -> Target:
        if kind not in TARGET_KINDS:
            raise ValidationError(
                f"target kind must be one of {list(TARGET_KINDS)}, got {kind!r}"
            )
        if not name or not isinstance(name, str) or not name.strip():
            raise ValidationError("target name is required")
        if spec is None or (isinstance(spec, (dict, str)) and not spec):
            raise ValidationError(f"target spec is required for kind {kind!r}")
        body: Dict[str, Any] = {"name": name.strip(), "kind": kind, "spec": spec}
        if auth is not None:
            if not isinstance(auth, dict) or not auth.get("type"):
                raise ValidationError(
                    "target auth must be built with runtime.gateway.target_auth.* helpers"
                )
            body["auth"] = auth
        if description is not None:
            body["description"] = description
        payload = self._request(
            "POST",
            f"/{self._encode(gateway_id)}/targets",
            json_body=body,
            client_token=client_token,
        )
        return self._parse_target(payload, gateway_id, name)

    def _get_target(self, gateway_id: str, target_id: str) -> Target:
        payload = self._request(
            "GET", f"/{self._encode(gateway_id)}/targets/{self._encode(target_id)}"
        )
        return self._parse_target(payload, gateway_id, target_id)

    def _list_targets(
        self,
        gateway_id: str,
        *,
        limit: Optional[int] = None,
        next_token: Optional[str] = None,
    ) -> Page[Target]:
        params, _ = split_list_params(limit, next_token)
        payload = self._request(
            "GET", f"/{self._encode(gateway_id)}/targets", params=params
        )
        return page_from_payload(
            payload,
            lambda item: self._parse_target(item, gateway_id, None),
            resource_key="targets",
        )

    def _update_target(self, gateway_id: str, target_id: str, fields: Dict[str, Any]) -> Target:
        if not fields:
            raise ValidationError("target update requires at least one field")
        payload = self._request(
            "PATCH",
            f"/{self._encode(gateway_id)}/targets/{self._encode(target_id)}",
            json_body=dict(fields),
        )
        return self._parse_target(payload, gateway_id, target_id)

    def _delete_target(self, gateway_id: str, target_id: str) -> None:
        self._request(
            "DELETE", f"/{self._encode(gateway_id)}/targets/{self._encode(target_id)}"
        )

    def _synchronize_targets(self, gateway_id: str) -> Dict[str, Any]:
        payload = self._request(
            "POST", f"/{self._encode(gateway_id)}/targets:synchronize", json_body={}
        )
        return payload if isinstance(payload, dict) else {"result": payload}

    # ── parsing ─────────────────────────────────────────────────────

    def _parse_gateway(self, payload: Any, fallback: Optional[str]) -> Gateway:
        data: Dict[str, Any] = {}
        if isinstance(payload, dict):
            data = dict(payload)
            inner = data.get("gateway")
            if isinstance(inner, dict):
                data = dict(inner)
        if not data.get("id") and not data.get("gateway_id") and fallback:
            data["id"] = fallback
        if not (data.get("id") or data.get("gateway_id")):
            raise ValidationError("the platform did not return a gateway id")
        return Gateway(GatewayModel.model_validate(data), self)

    def _parse_target(
        self, payload: Any, gateway_id: str, fallback: Optional[str]
    ) -> Target:
        data: Dict[str, Any] = {}
        if isinstance(payload, dict):
            data = dict(payload)
            inner = data.get("target")
            if isinstance(inner, dict):
                data = dict(inner)
        if not (data.get("id") or data.get("target_id")) and fallback:
            data["id"] = fallback
        if not (data.get("id") or data.get("target_id")):
            raise ValidationError("the platform did not return a target id")
        return Target(TargetModel.model_validate(data), self, gateway_id)

    def __repr__(self) -> str:
        return f"GatewayService(base_url={self._base_url()!r})"


__all__ = [
    "DEFAULT_GATEWAY_PATH",
    "GATEWAY_PROTOCOLS",
    "MCP_INSTALL_HINT",
    "TARGET_KINDS",
    "Gateway",
    "GatewayAuth",
    "GatewayService",
    "GatewaySession",
    "Target",
    "TargetAuth",
    "TargetCollection",
    "UNSET",
]
