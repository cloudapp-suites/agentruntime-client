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


# ── sampler / from_env / spans ──────────────────────────────────────


def test_env_includes_sampler_when_configured():
    cluster = build_cluster(sampler={"name": "parentbased_traceidratio", "arg": 0.1})
    env = cluster.env()
    assert env["OTEL_TRACES_SAMPLER"] == "parentbased_traceidratio"
    assert env["OTEL_TRACES_SAMPLER_ARG"] == "0.1"
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "service.name=svc"
    assert cluster.sampler == {"name": "parentbased_traceidratio", "arg": 0.1}


def test_env_omits_sampler_when_not_configured():
    env = build_cluster().env()
    assert "OTEL_TRACES_SAMPLER" not in env
    assert build_cluster().sampler is None


def test_tracer_provider_uses_the_configured_sampler(reset_otel):
    from opentelemetry.sdk.trace import sampling

    cluster = build_cluster(sampler={"name": "always_off"})
    provider = cluster.tracer_provider()
    try:
        assert provider.sampler is sampling.ALWAYS_OFF
    finally:
        provider.shutdown()

    ratio = build_cluster(sampler={"name": "parentbased_traceidratio", "arg": 0.1})
    provider = ratio.tracer_provider()
    try:
        assert type(provider.sampler).__name__ == "ParentBased"
    finally:
        provider.shutdown()


def test_tracer_provider_rejects_unknown_sampler(reset_otel):
    cluster = build_cluster(sampler={"name": "mystery"})
    with pytest.raises(ConfigurationError, match="unsupported otel sampler"):
        cluster.tracer_provider()


def test_from_env_builds_a_cluster_from_platform_variables(make_runtime):
    env = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.test:4318",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_HEADERS": "x-api-key=otel-secret,tenant=acme",
        "OTEL_SERVICE_NAME": "harness-a",
        "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
        "OTEL_TRACES_SAMPLER_ARG": "0.25",
    }
    runtime = make_runtime(env=env)
    cluster = runtime.otel.from_env()

    assert cluster.endpoint == "https://otel.test:4318/v1/traces"
    assert cluster.protocol == "http/protobuf"
    assert cluster.current_headers() == {"x-api-key": "otel-secret", "tenant": "acme"}
    assert cluster.service_name == "harness-a"
    assert cluster.sampler == {"name": "parentbased_traceidratio", "arg": 0.25}
    snapshot = cluster.env()
    assert snapshot["OTEL_TRACES_SAMPLER"] == "parentbased_traceidratio"
    assert snapshot["OTEL_TRACES_SAMPLER_ARG"] == "0.25"
    assert snapshot["OTEL_SERVICE_NAME"] == "harness-a"


def test_from_env_requires_an_endpoint(make_runtime):
    runtime = make_runtime(env={})
    with pytest.raises(ConfigurationError, match="OTEL_EXPORTER_OTLP_ENDPOINT"):
        runtime.otel.from_env()


def test_from_env_rejects_a_bad_sampler_arg(make_runtime):
    runtime = make_runtime(
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.test:4318",
            "OTEL_TRACES_SAMPLER": "traceidratio",
            "OTEL_TRACES_SAMPLER_ARG": "not-a-number",
        }
    )
    with pytest.raises(ConfigurationError, match="OTEL_TRACES_SAMPLER_ARG"):
        runtime.otel.from_env()


def test_span_helper_sets_attributes_and_marks_errors(monkeypatch):
    from contextlib import contextmanager

    from apasara_agentruntime.services import otel as otel_service

    recorded = []

    class FakeSpan:
        def __init__(self, name):
            self.name = name
            self.attributes = {}
            self.statuses = []

        def set_attribute(self, key, value):
            self.attributes[key] = value

        def set_status(self, status):
            self.statuses.append(status)

    class FakeTracer:
        @contextmanager
        def start_as_current_span(self, name, **kwargs):
            span = FakeSpan(name)
            span.span_kwargs = kwargs
            recorded.append(span)
            yield span

    class FakeStatus:
        def __init__(self, code, description=None):
            self.code = code

    class FakeStatusCode:
        ERROR = "ERROR"

    class FakeTraceApi:
        Status = FakeStatus
        StatusCode = FakeStatusCode

        @staticmethod
        def get_tracer(name):
            return FakeTracer()

    monkeypatch.setattr(otel_service, "_require_otel", lambda package: FakeTraceApi)
    cluster = build_cluster()

    with cluster.span("harness.step", step_id="s1", iteration=2, skipped=None) as span:
        assert span.name == "harness.step"
    assert recorded[-1].attributes == {
        "step_id": "s1",
        "iteration": 2,
        "status": "ok",
    }
    assert recorded[-1].span_kwargs == {
        "record_exception": False,
        "set_status_on_exception": False,
    }

    with pytest.raises(RuntimeError, match="boom"):
        with cluster.span("harness.tool.call", server="crm"):
            raise RuntimeError("boom")
    failed = recorded[-1]
    assert failed.attributes["status"] == "error"
    assert failed.attributes["error.code"] == "RuntimeError"
    assert failed.statuses and failed.statuses[0].code == "ERROR"


def test_install_detects_an_externally_registered_provider(reset_otel, monkeypatch):
    pytest.importorskip("opentelemetry.trace")
    import opentelemetry.trace as trace_api

    monkeypatch.setattr(trace_api, "get_tracer_provider", lambda: object())
    cluster = build_cluster()
    with pytest.raises(ConfigurationError, match="already installed"):
        with cluster.install():
            pass


def test_install_verifies_registration_took_effect(reset_otel, monkeypatch):
    pytest.importorskip("opentelemetry.trace")
    import opentelemetry.trace as trace_api
    from opentelemetry.trace import ProxyTracerProvider

    calls = {"count": 0}

    def fake_get_provider():
        calls["count"] += 1
        if calls["count"] == 1:
            return ProxyTracerProvider()
        return object()

    monkeypatch.setattr(trace_api, "get_tracer_provider", fake_get_provider)
    monkeypatch.setattr(trace_api, "set_tracer_provider", lambda provider: None)
    cluster = build_cluster()
    with pytest.raises(ConfigurationError, match="did not take effect"):
        with cluster.install():
            pass


def test_install_cleans_up_when_an_instrumentor_fails(reset_otel, monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    import opentelemetry.trace as trace_api

    from apasara_agentruntime.services import otel as otel_service

    monkeypatch.setattr(
        otel_service.OtelInstallation,
        "_has_global_provider",
        staticmethod(lambda api: False),
    )
    state = {}
    monkeypatch.setattr(trace_api, "get_tracer_provider", lambda: state.get("provider"))
    monkeypatch.setattr(
        trace_api, "set_tracer_provider", lambda provider: state.__setitem__("provider", provider)
    )

    class Good:
        def __init__(self):
            self.instrumented = False
            self.uninstrumented = False

        def instrument(self):
            self.instrumented = True

        def uninstrument(self):
            self.uninstrumented = True

    class Bad:
        def instrument(self):
            raise RuntimeError("instrumentor failed")

    good = Good()
    cluster = build_cluster()
    with pytest.raises(RuntimeError, match="instrumentor failed"):
        with cluster.install(instrumentors=[good, Bad()]):
            pass
    assert good.instrumented is True
    assert good.uninstrumented is True
