# -*- coding: utf-8 -*-
"""Observability service: wrap OpenTelemetry around platform OTLP endpoints."""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..bootstrap import BootstrapLoader
from ..config import RuntimeConfig
from ..errors import ConfigurationError, NotSupportedError
from ..models import OtelClusterModel
from ..transport import Transport

OTEL_INSTALL_HINT = (
    "OpenTelemetry support requires extra dependencies; "
    "install with: pip install 'apasara-agentruntime[otel]'"
)

DEFAULT_OTEL_PATH = "/v1/otel"
SUPPORTED_SIGNALS = ("traces",)

_global_lock = threading.Lock()
_global_provider_installed = False


def _require_otel(package: str) -> Any:
    try:
        return __import__(package, fromlist=["*"])
    except ImportError as exc:  # pragma: no cover - depends on extras
        raise NotSupportedError(OTEL_INSTALL_HINT) from exc


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class OtelService:
    """Fetch OTLP configuration for an observability cluster."""

    def __init__(
        self,
        config: RuntimeConfig,
        transport: Transport,
        bootstrap: BootstrapLoader,
    ) -> None:
        self._config = config
        self._transport = transport
        self._bootstrap = bootstrap

    def _base_url(self) -> str:
        return self._bootstrap.module_base_url("otel") or (
            f"{self._config.base_url}{DEFAULT_OTEL_PATH}"
        )

    def get(
        self,
        cluster_id: str,
        *,
        service_name: Optional[str] = None,
        signals: Sequence[str] = SUPPORTED_SIGNALS,
    ) -> "OtelCluster":
        """Return the OTLP configuration of ``cluster_id``.

        Args:
            cluster_id: Platform observability cluster.
            service_name: Default ``service.name`` for exporters built from this
                handle.
            signals: Telemetry signals to request; v1 wires ``traces`` only.
        """
        if not cluster_id or not isinstance(cluster_id, str):
            raise ConfigurationError("cluster_id is required")
        unknown = [signal for signal in signals if signal not in SUPPORTED_SIGNALS]
        if unknown:
            raise NotSupportedError(
                f"signals {unknown} are not wired in this SDK version; "
                f"supported: {list(SUPPORTED_SIGNALS)}"
            )
        model = self._fetch(cluster_id, signals)
        return OtelCluster(model, service_name=service_name, refresher=self._fetch)

    def _fetch(self, cluster_id: str, signals: Sequence[str]) -> OtelClusterModel:
        payload = self._transport.request(
            "GET",
            f"/clusters/{cluster_id}",
            base_url=self._base_url(),
            params={"signals": ",".join(signals)},
        )
        if not isinstance(payload, dict):
            raise ConfigurationError(
                "the otel endpoint did not return a cluster configuration object"
            )
        payload.setdefault("cluster_id", cluster_id)
        try:
            return OtelClusterModel.model_validate(payload)
        except Exception as exc:  # pydantic.ValidationError and friends
            raise ConfigurationError(
                f"invalid otel cluster configuration: {exc}"
            ) from exc


class RefreshingSpanExporter:
    """Span exporter that rebuilds itself when platform credentials rotate.

    Upstream OTLP exporters copy their headers at construction time, so a
    long-lived exporter would keep sending an expired token. This wrapper
    compares the credential snapshot before every batch and swaps the delegate
    atomically, without touching any global provider.
    """

    def __init__(
        self,
        cluster: "OtelCluster",
        signal: str = "traces",
        factory: Optional[Callable[[str, str, Tuple[Tuple[str, str], ...]], Any]] = None,
    ) -> None:
        self._cluster = cluster
        self._signal = signal
        self._factory = factory or _build_span_exporter
        self._lock = threading.Lock()
        self._delegate: Any = None
        self._snapshot: Optional[Tuple[str, str, Tuple[Tuple[str, str], ...]]] = None
        self._shutdown = False

    def _current(self) -> Any:
        endpoint = self._cluster.signal_endpoint(self._signal)
        protocol = self._cluster.protocol
        headers = tuple(sorted(self._cluster.current_headers().items()))
        snapshot = (protocol, endpoint, headers)
        with self._lock:
            if self._shutdown:
                raise NotSupportedError("exporter was shut down")
            if self._delegate is None or snapshot != self._snapshot:
                if self._delegate is not None:
                    try:
                        self._delegate.shutdown()
                    except Exception:  # pragma: no cover - best effort
                        pass
                self._delegate = self._factory(protocol, endpoint, headers)
                self._snapshot = snapshot
            return self._delegate

    def export(self, spans: Iterable[Any]) -> Any:
        """Export one batch through the current delegate."""
        return self._current().export(spans)

    def shutdown(self) -> None:
        """Shut the delegate down and refuse further exports."""
        with self._lock:
            self._shutdown = True
            delegate, self._delegate = self._delegate, None
        if delegate is not None:
            delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Flush the current delegate."""
        with self._lock:
            delegate = self._delegate
        if delegate is None:
            return True
        return bool(delegate.force_flush(timeout_millis))


def _build_span_exporter(
    protocol: str,
    endpoint: str,
    headers: Tuple[Tuple[str, str], ...],
) -> Any:
    if protocol == "http/protobuf":
        module = _require_otel("opentelemetry.exporter.otlp.proto.http.trace_exporter")
        return module.OTLPSpanExporter(endpoint=endpoint, headers=dict(headers))
    if protocol == "grpc":
        module = _require_otel("opentelemetry.exporter.otlp.proto.grpc.trace_exporter")
        return module.OTLPSpanExporter(endpoint=endpoint, headers=list(headers))
    raise NotSupportedError(
        f"OTLP protocol {protocol!r} is not supported; expected 'http/protobuf' or 'grpc'"
    )


class OtelCluster:
    """OTLP configuration plus helpers to build exporters and providers."""

    def __init__(
        self,
        model: OtelClusterModel,
        *,
        service_name: Optional[str] = None,
        refresher: Optional[Callable[[str, Sequence[str]], OtelClusterModel]] = None,
        signals: Sequence[str] = SUPPORTED_SIGNALS,
    ) -> None:
        self._model = model
        self._service_name = service_name
        self._refresher = refresher
        self._signals = tuple(signals)
        self._lock = threading.Lock()

    # ── configuration ───────────────────────────────────────────────

    @property
    def cluster_id(self) -> str:
        return self._model.cluster_id

    @property
    def protocol(self) -> str:
        return self._model.protocol

    @property
    def endpoint(self) -> str:
        return self._model.endpoint

    @property
    def signals(self) -> Tuple[str, ...]:
        return self._signals

    @property
    def service_name(self) -> Optional[str]:
        return self._service_name

    @property
    def expires_at(self) -> Optional[datetime]:
        return self._model.expires_at

    @property
    def model(self) -> OtelClusterModel:
        """The parsed platform payload."""
        return self._model

    def signal_endpoint(self, signal: str = "traces") -> str:
        """Return the endpoint for one signal."""
        self._ensure_fresh()
        return self._model.signal_endpoint(signal)

    def current_headers(self) -> Dict[str, str]:
        """Headers to send now, refreshed when the platform rotated them."""
        self._ensure_fresh()
        return dict(self._model.headers)

    def _ensure_fresh(self) -> None:
        if self._refresher is None or not self._model.expires_at:
            return
        expires = self._model.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if _utc_now() < expires:
            return
        with self._lock:
            if self._model.expires_at and _utc_now() >= self._model.expires_at:
                self._model = self._refresher(self._model.cluster_id, self._signals)

    # ── standard OTel integration ───────────────────────────────────

    def env(self, service_name: Optional[str] = None) -> Dict[str, str]:
        """Standard ``OTEL_*`` variables for child processes.

        The result is a snapshot: a child process started later must call
        ``env()`` again after the credentials expire.
        """
        name = service_name or self._service_name or "agentruntime"
        headers = self.current_headers()
        return {
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.signal_endpoint("traces"),
            "OTEL_EXPORTER_OTLP_PROTOCOL": self.protocol,
            "OTEL_EXPORTER_OTLP_HEADERS": ",".join(
                f"{key}={value}" for key, value in headers.items()
            ),
            "OTEL_SERVICE_NAME": name,
            "OTEL_TRACES_EXPORTER": "otlp",
        }

    def exporter(self, signal: str = "traces") -> RefreshingSpanExporter:
        """Return a span exporter bound to this cluster."""
        if signal not in SUPPORTED_SIGNALS:
            raise NotSupportedError(
                f"signal {signal!r} is not wired in this SDK version; "
                f"supported: {list(SUPPORTED_SIGNALS)}"
            )
        return RefreshingSpanExporter(self, signal)

    def tracer_provider(
        self,
        *,
        service_name: Optional[str] = None,
        resource_attributes: Optional[Dict[str, Any]] = None,
        sample_rate: Optional[float] = None,
    ) -> Any:
        """Build a *scoped* TracerProvider; the caller owns its lifecycle.

        This never touches the global provider, so it is safe to call as often
        as needed and to shut the result down explicitly.
        """
        sdk_trace = _require_otel("opentelemetry.sdk.trace")
        sdk_trace_export = _require_otel("opentelemetry.sdk.trace.export")
        sdk_sampling = _require_otel("opentelemetry.sdk.trace.sampling")
        sdk_resource = _require_otel("opentelemetry.sdk.resources")

        attributes: Dict[str, Any] = {
            "service.name": service_name or self._service_name or "agentruntime",
            "agentruntime.cluster.id": self.cluster_id,
        }
        attributes.update(dict(resource_attributes or {}))
        resource = sdk_resource.Resource.create(attributes)
        if sample_rate is None:
            provider = sdk_trace.TracerProvider(resource=resource)
        else:
            if not 0.0 <= sample_rate <= 1.0:
                raise ConfigurationError("sample_rate must be between 0 and 1")
            provider = sdk_trace.TracerProvider(
                resource=resource,
                sampler=sdk_sampling.TraceIdRatioBased(sample_rate),
            )
        provider.add_span_processor(
            sdk_trace_export.BatchSpanProcessor(
                self.exporter("traces"),
                max_export_batch_size=512,
            )
        )
        return provider

    def install(
        self,
        *,
        service_name: Optional[str] = None,
        resource_attributes: Optional[Dict[str, Any]] = None,
        instrumentors: Optional[Sequence[Any]] = None,
        sample_rate: Optional[float] = None,
    ) -> "OtelInstallation":
        """Install tracing globally for this process.

        OpenTelemetry allows exactly one global provider per process, so a
        second call raises instead of silently keeping the first one. Use
        :meth:`tracer_provider` when a scoped provider is enough.
        """
        return OtelInstallation(
            self,
            service_name=service_name,
            resource_attributes=resource_attributes,
            instrumentors=instrumentors,
            sample_rate=sample_rate,
        )

    # ── context propagation ─────────────────────────────────────────

    def inject(self, carrier: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Inject W3C trace context into a carrier dict."""
        propagate = _require_otel("opentelemetry.propagate")
        target: Dict[str, str] = dict(carrier or {})
        propagate.inject(target)
        return target

    def extract(self, carrier: Dict[str, str]) -> Any:
        """Extract W3C trace context from a carrier dict."""
        propagate = _require_otel("opentelemetry.propagate")
        return propagate.extract(carrier)

    def __enter__(self) -> "OtelCluster":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def __repr__(self) -> str:
        return (
            f"OtelCluster(cluster_id={self.cluster_id!r}, "
            f"protocol={self.protocol!r}, endpoint={self.endpoint!r}, "
            "headers=***)"
        )


class OtelInstallation:
    """Context manager owning one global tracing installation."""

    def __init__(
        self,
        cluster: OtelCluster,
        *,
        service_name: Optional[str] = None,
        resource_attributes: Optional[Dict[str, Any]] = None,
        instrumentors: Optional[Sequence[Any]] = None,
        sample_rate: Optional[float] = None,
    ) -> None:
        self._cluster = cluster
        self._service_name = service_name
        self._resource_attributes = resource_attributes
        self._instrumentors: List[Any] = list(instrumentors or [])
        self._sample_rate = sample_rate
        self._provider: Any = None
        self._registered_global = False
        self._closed = False

    @property
    def cluster(self) -> OtelCluster:
        return self._cluster

    @property
    def provider(self) -> Any:
        """The provider owned by this installation."""
        if self._provider is None:
            raise ConfigurationError("installation was not started")
        return self._provider

    def tracer(self, name: str, version: Optional[str] = None) -> Any:
        """Return a tracer from the owned provider."""
        trace_api = _require_otel("opentelemetry.trace")
        return trace_api.get_tracer(name, version, tracer_provider=self.provider)

    def __enter__(self) -> "OtelInstallation":
        global _global_provider_installed
        trace_api = _require_otel("opentelemetry.trace")

        self._provider = self._cluster.tracer_provider(
            service_name=self._service_name,
            resource_attributes=self._resource_attributes,
            sample_rate=self._sample_rate,
        )
        with _global_lock:
            if _global_provider_installed:
                try:
                    self._provider.shutdown()
                except Exception:  # pragma: no cover - best effort
                    pass
                self._provider = None
                raise ConfigurationError(
                    "a global TracerProvider was already installed in this process; "
                    "OpenTelemetry does not allow replacing it. Reuse the existing "
                    "installation or call OtelCluster.tracer_provider() for a scoped "
                    "provider."
                )
            trace_api.set_tracer_provider(self._provider)
            _global_provider_installed = True
            self._registered_global = True

        for instrumentor in self._instrumentors:
            instrumentor.instrument()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Flush and shut down the owned provider.

        The global registration cannot be undone - OpenTelemetry has no
        unregister API - so the process keeps pointing at this (now closed)
        provider. Install once per process, or use a scoped provider.
        """
        if self._closed:
            return
        self._closed = True
        for instrumentor in reversed(self._instrumentors):
            uninstrument = getattr(instrumentor, "uninstrument", None)
            if uninstrument is None:
                continue
            try:
                uninstrument()
            except Exception:  # pragma: no cover - best effort
                pass
        if self._provider is not None:
            self._provider.shutdown()

    def __repr__(self) -> str:
        return (
            f"OtelInstallation(cluster_id={self._cluster.cluster_id!r}, "
            f"global={self._registered_global}, closed={self._closed})"
        )


def reset_global_provider_state() -> None:
    """Clear the install-once guard (tests and embedded runtimes only)."""
    global _global_provider_installed
    with _global_lock:
        _global_provider_installed = False


__all__ = [
    "DEFAULT_OTEL_PATH",
    "OTEL_INSTALL_HINT",
    "SUPPORTED_SIGNALS",
    "OtelCluster",
    "OtelInstallation",
    "OtelService",
    "RefreshingSpanExporter",
    "reset_global_provider_state",
]
