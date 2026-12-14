# -*- coding: utf-8 -*-
"""Observability service: OTLP configuration, refreshing exporters, global install."""
from __future__ import annotations

import pytest

from apasara_agentruntime import ConfigurationError, NotSupportedError
from apasara_agentruntime.models import OtelClusterModel
from apasara_agentruntime.services.otel import (
    OtelCluster,
    OtelInstallation,
    RefreshingSpanExporter,
    reset_global_provider_state,
)
from conftest import BOOTSTRAP_PAYLOAD, Platform, future, json_response, past

CLUSTER_PAYLOAD = {
    "cluster_id": "c1",
    "protocol": "http/protobuf",
    "endpoint": "https://otel.test:4318",
    "headers": {"x-api-key": "otel-secret"},
    "signals": {"traces": {"endpoint": "https://otel.test:4318/v1/traces"}},
    "expires_at": future(30),
}


@pytest.fixture
def otel_platform():
    return Platform(routes={("GET", "/v1/otel/clusters/c1"): dict(CLUSTER_PAYLOAD)})


@pytest.fixture
def reset_otel():
    reset_global_provider_state()
    yield
    reset_global_provider_state()


class FakeExporter:
    def __init__(self, protocol, endpoint, headers):
        self.args = (protocol, endpoint, headers)
        self.batches = []
        self.shutdowns = 0

    def export(self, spans):
        self.batches.append(list(spans))
        return "exported"

    def shutdown(self):
        self.shutdowns += 1

    def force_flush(self, timeout_millis=30000):
        return True


def build_cluster(**overrides):
    payload = {**CLUSTER_PAYLOAD, **overrides}
    return OtelCluster(OtelClusterModel.model_validate(payload), service_name="svc")


# ── fetching ────────────────────────────────────────────────────────


def test_get_returns_the_cluster_configuration(make_runtime, otel_platform):
    runtime = make_runtime(otel_platform)
    cluster = runtime.otel.get("c1")

    request = otel_platform.calls[-1]
    assert request.url.path == "/v1/otel/clusters/c1"
    assert request.url.params["signals"] == "traces"
    assert cluster.cluster_id == "c1"
    assert cluster.protocol == "http/protobuf"
    assert cluster.endpoint == "https://otel.test:4318"
    assert cluster.signal_endpoint("traces") == "https://otel.test:4318/v1/traces"


def test_cluster_id_is_required(make_runtime, otel_platform):
    runtime = make_runtime(otel_platform)
    with pytest.raises(ConfigurationError, match="cluster_id is required"):
        runtime.otel.get("")


def test_unsupported_signal_is_refused(make_runtime, otel_platform):
    runtime = make_runtime(otel_platform)
    with pytest.raises(NotSupportedError, match="not wired"):
        runtime.otel.get("c1", signals=("metrics",))


def test_non_object_payload_is_rejected(make_runtime):
    platform = Platform(routes={("GET", "/v1/otel/clusters/c1"): [1, 2]})
    runtime = make_runtime(platform)
    with pytest.raises(ConfigurationError, match="cluster configuration object"):
        runtime.otel.get("c1")


def test_invalid_payload_is_rejected(make_runtime):
    platform = Platform(routes={("GET", "/v1/otel/clusters/c1"): {"protocol": "grpc"}})
    runtime = make_runtime(platform)
    with pytest.raises(ConfigurationError, match="invalid otel cluster configuration"):
        runtime.otel.get("c1")


def test_module_base_url_falls_back_to_the_entry_point(make_runtime):
    payload = {key: value for key, value in BOOTSTRAP_PAYLOAD.items() if key != "otel"}
    platform = Platform(
        bootstrap=payload,
        routes={("GET", "/v1/otel/clusters/c1"): dict(CLUSTER_PAYLOAD)},
    )
    runtime = make_runtime(platform)
    assert runtime.otel.get("c1").cluster_id == "c1"


# ── configuration surface ───────────────────────────────────────────


def test_env_snapshot_uses_standard_otel_variables():
    cluster = build_cluster()
    env = cluster.env()

    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "https://otel.test:4318/v1/traces"
    assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
    assert env["OTEL_EXPORTER_OTLP_HEADERS"] == "x-api-key=otel-secret"
    assert env["OTEL_SERVICE_NAME"] == "svc"
    assert env["OTEL_TRACES_EXPORTER"] == "otlp"
    assert cluster.env("other")["OTEL_SERVICE_NAME"] == "other"


def test_repr_never_shows_credentials():
    cluster = build_cluster()
    assert "otel-secret" not in repr(cluster)
    assert "headers=***" in repr(cluster)


def test_expired_credentials_are_refetched(make_runtime):
    payloads = [
        {**CLUSTER_PAYLOAD, "headers": {"x-api-key": "old"}, "expires_at": past(1)},
        {**CLUSTER_PAYLOAD, "headers": {"x-api-key": "new"}, "expires_at": future(30)},
    ]
    state = {"index": 0}

    def route(request):
        payload = payloads[min(state["index"], len(payloads) - 1)]
        state["index"] += 1
        return json_response(payload)

    platform = Platform(routes={("GET", "/v1/otel/clusters/c1"): route})
    runtime = make_runtime(platform)

    cluster = runtime.otel.get("c1")
    assert state["index"] == 1
    assert cluster.current_headers() == {"x-api-key": "new"}
    assert state["index"] == 2


# ── refreshing exporter ─────────────────────────────────────────────


def test_exporter_reuses_its_delegate_until_credentials_change():
    built = []

    def factory(protocol, endpoint, headers):
        exporter = FakeExporter(protocol, endpoint, headers)
        built.append(exporter)
        return exporter

    cluster = build_cluster()
    exporter = RefreshingSpanExporter(cluster, "traces", factory=factory)

    assert exporter.export(["span-1"]) == "exported"
    exporter.export(["span-2"])
    assert len(built) == 1
    assert built[0].args[0] == "http/protobuf"
    assert built[0].args[1] == "https://otel.test:4318/v1/traces"
    assert built[0].args[2] == (("x-api-key", "otel-secret"),)

    cluster.model.headers["x-api-key"] = "rotated"
    exporter.export(["span-3"])

    assert len(built) == 2
    assert built[0].shutdowns == 1
    assert built[1].args[2] == (("x-api-key", "rotated"),)


def test_exporter_refuses_to_export_after_shutdown():
    cluster = build_cluster()
    exporter = RefreshingSpanExporter(cluster, "traces", factory=FakeExporter)

    exporter.export(["span"])
    exporter.shutdown()
    with pytest.raises(NotSupportedError, match="shut down"):
        exporter.export(["span"])


def test_force_flush_without_a_delegate_is_a_noop():
    cluster = build_cluster()
    exporter = RefreshingSpanExporter(cluster, "traces", factory=FakeExporter)
    assert exporter.force_flush() is True


def test_exporter_rejects_unwired_signals():
    cluster = build_cluster()
    with pytest.raises(NotSupportedError, match="not wired"):
        cluster.exporter("metrics")


# ── OpenTelemetry SDK integration (needs the otel extra) ────────────


def test_tracer_provider_is_scoped_and_does_not_touch_the_global(reset_otel):
    pytest.importorskip("opentelemetry.sdk.trace")
    cluster = build_cluster()
    provider = cluster.tracer_provider(service_name="worker")
    try:
        assert provider.resource.attributes["service.name"] == "worker"
        assert provider.resource.attributes["agentruntime.cluster.id"] == "c1"
    finally:
        provider.shutdown()


def test_sample_rate_is_validated(reset_otel):
    pytest.importorskip("opentelemetry.sdk.trace")
    cluster = build_cluster()
    with pytest.raises(ConfigurationError, match="between 0 and 1"):
        cluster.tracer_provider(sample_rate=1.5)


def test_global_install_happens_once(reset_otel):
    pytest.importorskip("opentelemetry.sdk.trace")
    cluster = build_cluster()

    installation = cluster.install(service_name="worker")
    assert isinstance(installation, OtelInstallation)
    with pytest.raises(ConfigurationError, match="installation was not started"):
        installation.provider

    with installation as active:
        assert active.provider is not None
        assert active.tracer("test") is not None

    with pytest.raises(ConfigurationError, match="already installed"):
        with cluster.install():
            pass


def test_inject_and_extract_round_trip(reset_otel):
    pytest.importorskip("opentelemetry.propagate")
    cluster = build_cluster()
    carrier = cluster.inject({"x-existing": "1"})
    assert carrier["x-existing"] == "1"
    assert cluster.extract(carrier) is not None
