# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the Kubernetes Service that routes to the main unit."""

import logging
import types
import typing
from unittest.mock import MagicMock

import pytest
from lightkube.models.core_v1 import ServicePort, ServiceSpec
from lightkube.models.meta_v1 import ObjectMeta, OwnerReference
from lightkube.resources.core_v1 import Service
from ops import testing

import charm
import macaroon_key
import pebble
import signing_key
from charm import SynapseCharm
from main_service import (
    MainService,
    MainServiceConflictError,
    MainServiceError,
    MainServiceNotPermittedError,
)
from tests.fake_kubernetes import FakeKubernetes

MAIN_POD_SELECTOR = {
    "app.kubernetes.io/name": "synapse",
    "statefulset.kubernetes.io/pod-name": "synapse-0",
}
SERVICE_NAME = "synapse-main-unit"
# The time of the first hook in a test, in seconds since the epoch.
FIRST_HOOK_TIME = 1_800_000_000.0


def main_service() -> MainService:
    """Get the object under test, as the unit synapse/1 would build it.

    Returns:
        The main unit's Service of the application synapse in the namespace testmodel.
    """
    return MainService(app_name="synapse", namespace="testmodel", unit_name="synapse/1")


def other_application_s_service(created_by: typing.Optional[str] = None) -> Service:
    """Get a Service with the same name that belongs to another application.

    Args:
        created_by: the application whose charm created the Service. Without it, the Service is
            the one that Juju itself creates for an application called synapse-main-unit.

    Returns:
        The Service.
    """
    labels = {"app.kubernetes.io/managed-by": "juju"}
    if created_by:
        labels["app.juju.is/created-by"] = created_by
    else:
        labels["app.kubernetes.io/name"] = SERVICE_NAME
    return Service(
        metadata=ObjectMeta(name=SERVICE_NAME, namespace="testmodel", labels=labels),
        spec=ServiceSpec(
            clusterIP="10.152.183.200",
            selector={"app.kubernetes.io/name": created_by or SERVICE_NAME},
            ports=[ServicePort(port=65535)],
        ),
    )


def service_owners(kubernetes: FakeKubernetes) -> list[tuple[str, str, typing.Optional[str]]]:
    """Get the owners of the main unit's Service.

    Args:
        kubernetes: the fake Kubernetes API.

    Returns:
        The kind, name and UID of every owner of the Service as stored.
    """
    metadata = kubernetes.services[SERVICE_NAME].metadata
    assert metadata
    return [(owner.kind, owner.name, owner.uid) for owner in metadata.ownerReferences or []]


def service_spec(kubernetes: FakeKubernetes) -> ServiceSpec:
    """Get the spec of the main unit's Service.

    Args:
        kubernetes: the fake Kubernetes API.

    Returns:
        The spec of the Service as stored.
    """
    spec = kubernetes.services[SERVICE_NAME].spec
    assert spec
    return spec


def test_ensure_selects_only_the_main_pod(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application without the Service.
    act: ensure the Service.
    assert: the Service routes the ports that NGINX proxies to the main unit's pod only, whether
        or not that pod is ready.
    """
    kubernetes.trusted = True

    main_service().ensure()

    spec = service_spec(kubernetes)
    assert spec.selector == MAIN_POD_SELECTOR
    assert {port.port: port.targetPort for port in spec.ports or []} == {8008: 8008, 9999: 9999}
    assert spec.publishNotReadyAddresses is True


def test_ensure_returns_the_cluster_ip(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application without the Service.
    act: ensure the Service.
    assert: the cluster IP that Kubernetes gave the Service is returned.
    """
    kubernetes.trusted = True

    assert main_service().ensure() == "10.152.183.10"


def test_ensure_ties_the_service_to_the_statefulset(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application without the Service.
    act: ensure the Service.
    assert: the StatefulSet owns the Service, so Kubernetes deletes it with the application.
    """
    kubernetes.trusted = True

    main_service().ensure()

    assert service_owners(kubernetes) == [("StatefulSet", "synapse", kubernetes.STATEFULSET_UID)]


def test_ensure_takes_back_a_service_that_lost_its_owner(kubernetes: FakeKubernetes) -> None:
    """
    arrange: ensure the Service, then remove its owner, as Kubernetes does when the StatefulSet
        is deleted without its dependents. Juju does that to change the application's storage.
    act: ensure the Service again, without trust.
    assert: the Service is still the application's, because Juju labelled it as created by the
        application. It keeps its cluster IP, and the StatefulSet owns it again.
    """
    kubernetes.trusted = True
    main_service().ensure()
    kubernetes.trusted = False
    kubernetes.orphan(SERVICE_NAME)

    assert main_service().ensure() == "10.152.183.10"

    assert service_owners(kubernetes) == [("StatefulSet", "synapse", kubernetes.STATEFULSET_UID)]


def test_ensure_takes_over_a_service_of_a_replaced_statefulset(
    kubernetes: FakeKubernetes,
) -> None:
    """
    arrange: a Service that a StatefulSet with the application's name owned, left behind after
        the application was removed and deployed again, so its owner has another UID.
    act: ensure the Service, without trust.
    assert: the Service keeps its cluster IP, routes to the main unit's pod, and the present
        StatefulSet owns it, so Kubernetes doesn't delete it for its missing owner.
    """
    old_owner = OwnerReference(
        apiVersion="apps/v1",
        kind="StatefulSet",
        name="synapse",
        uid="00000000-0000-4000-8000-000000000000",
    )
    kubernetes.services[SERVICE_NAME] = Service(
        metadata=ObjectMeta(name=SERVICE_NAME, namespace="testmodel", ownerReferences=[old_owner]),
        spec=ServiceSpec(clusterIP="10.152.183.77", selector={"app.kubernetes.io/name": "x"}),
    )

    assert main_service().ensure() == "10.152.183.77"

    assert service_owners(kubernetes) == [("StatefulSet", "synapse", kubernetes.STATEFULSET_UID)]
    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR


def test_ensure_limits_the_wait_for_the_api_server(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application without the Service.
    act: ensure the Service.
    assert: the client gives up on an API server that doesn't accept a connection or doesn't
        answer, so that a hook isn't held up for long. The leader looks again later.
    """
    kubernetes.trusted = True

    main_service().ensure()

    timeout = kubernetes.client_options["timeout"]
    assert (timeout.connect, timeout.read, timeout.write) == (5.0, 10.0, 10.0)


def test_ensure_corrects_a_changed_service(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application, ensure the Service, then make it select every pod.
    act: ensure the Service again.
    assert: it selects only the main unit's pod again and keeps its cluster IP.
    """
    kubernetes.trusted = True
    main_service().ensure()
    service_spec(kubernetes).selector = {"app.kubernetes.io/name": "synapse"}

    assert main_service().ensure() == "10.152.183.10"

    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR


def test_ensure_works_without_trust_once_the_service_exists(kubernetes: FakeKubernetes) -> None:
    """
    arrange: ensure the Service as a trusted application, then remove the trust.
    act: ensure the Service again.
    assert: the cluster IP is returned, because the charm may still read and patch the Service.
    """
    kubernetes.trusted = True
    main_service().ensure()
    kubernetes.trusted = False

    assert main_service().ensure() == "10.152.183.10"


@pytest.mark.parametrize(
    "created_by",
    [
        pytest.param(None, id="juju-s-service-of-an-application-with-that-name"),
        pytest.param("other", id="created-by-another-charm"),
    ],
)
def test_ensure_leaves_another_application_s_service_alone(
    kubernetes: FakeKubernetes, created_by: typing.Optional[str]
) -> None:
    """
    arrange: a trusted application, and a Service with the same name that the StatefulSet
        doesn't own and that Juju didn't label as created by the application.
    act: ensure the Service.
    assert: it fails with a conflict and the other Service is unchanged.
    """
    kubernetes.trusted = True
    kubernetes.services[SERVICE_NAME] = other_application_s_service(created_by)

    with pytest.raises(MainServiceConflictError):
        main_service().ensure()

    assert kubernetes.services[SERVICE_NAME] == other_application_s_service(created_by)


def test_ensure_without_trust_is_not_permitted(kubernetes: FakeKubernetes) -> None:
    """
    arrange: an application that isn't trusted, without the Service.
    act: ensure the Service.
    assert: it fails as not permitted and creates nothing.
    """
    with pytest.raises(MainServiceNotPermittedError):
        main_service().ensure()

    assert not kubernetes.services


def test_ensure_needs_a_pod_of_the_statefulset(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application, and a unit whose pod belongs to another StatefulSet.
    act: ensure the Service.
    assert: it fails and creates nothing, because a Service without the StatefulSet as its owner
        would never be removed, and would be taken for another application's Service later.
    """
    kubernetes.trusted = True
    service = MainService(app_name="synapse", namespace="testmodel", unit_name="other/1")

    with pytest.raises(MainServiceError):
        service.ensure()

    assert not kubernetes.services


def test_ensure_needs_a_cluster_ip(kubernetes: FakeKubernetes) -> None:
    """
    arrange: a trusted application, and a Kubernetes that gives the Service no cluster IP.
    act: ensure the Service.
    assert: it fails, so the leader never tells the units to use a Service without an address.
    """
    kubernetes.trusted = True
    kubernetes.cluster_ips = iter([""])

    with pytest.raises(MainServiceError):
        main_service().ensure()


@pytest.mark.parametrize(
    "attribute, value",
    [
        pytest.param("reachable", False, id="api-server-down"),
        pytest.param("server_error", True, id="api-server-error"),
    ],
)
def test_ensure_reports_a_kubernetes_failure(
    kubernetes: FakeKubernetes, attribute: str, value: bool
) -> None:
    """
    arrange: a trusted application, and an API server that is down or answers with an error.
    act: ensure the Service.
    assert: it fails with the general error, which doesn't say that the charm lacks permission
        or that the name is taken.
    """
    kubernetes.trusted = True
    setattr(kubernetes, attribute, value)

    with pytest.raises(MainServiceError) as exc_info:
        main_service().ensure()

    assert not isinstance(exc_info.value, (MainServiceNotPermittedError, MainServiceConflictError))


def set_clock(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Set the time that the charm sees.

    Args:
        monkeypatch: the pytest monkeypatch fixture.
        seconds: the time, in seconds after the first hook of the test.
    """
    clock = types.SimpleNamespace(time=lambda: FIRST_HOOK_TIME + seconds)
    monkeypatch.setattr(charm, "time", clock)


def run_hook(  # pylint: disable=too-many-arguments
    base_state: dict,
    monkeypatch: pytest.MonkeyPatch,
    *,
    hook: str,
    relations: list,
    peers_relation: testing.PeerRelation,
    leader: bool,
    unit_id: int,
) -> tuple[testing.Context, testing.State, testing.PeerRelation]:
    """Run a hook on one unit of three.

    Args:
        base_state: the state with the Synapse container.
        monkeypatch: the pytest monkeypatch fixture.
        hook: the hook, as ops names its event.
        relations: the relations other than the peer relation.
        peers_relation: the peer relation.
        leader: whether the unit is the leader.
        unit_id: the number of the unit.

    Returns:
        The context, the state after the event and the peer relation after the event.
    """
    monkeypatch.setattr(signing_key, "is_secret_container_equal", MagicMock(return_value=True))
    monkeypatch.setattr(signing_key, "get_signing_key_secret", MagicMock())
    monkeypatch.setattr(signing_key, "write_to_secret", MagicMock())
    monkeypatch.setattr(signing_key, "write_to_container", MagicMock())
    monkeypatch.setattr(macaroon_key, "write_to_secret", MagicMock())
    monkeypatch.setattr(macaroon_key, "write_to_container", MagicMock())
    monkeypatch.setattr(pebble, "reconcile", MagicMock())
    set_clock(monkeypatch, 0)
    base_state["planned_units"] = 3
    base_state["leader"] = leader
    base_state["relations"] = [*relations, peers_relation]
    context = testing.Context(charm_type=SynapseCharm, unit_id=unit_id)
    out = context.run(getattr(context.on, hook)(), testing.State(**base_state))
    return context, out, typing.cast(testing.PeerRelation, out.get_relation(peers_relation.id))


def run_config_changed(
    base_state: dict, monkeypatch: pytest.MonkeyPatch, **kwargs: typing.Any
) -> tuple[testing.Context, testing.State, testing.PeerRelation]:
    """Run config-changed, which reconciles, on one unit of three.

    Args:
        base_state: the state with the Synapse container.
        monkeypatch: the pytest monkeypatch fixture.
        kwargs: the relations, the peer relation, whether the unit is the leader and its number.

    Returns:
        The context, the state after the event and the peer relation after the event.
    """
    return run_hook(base_state, monkeypatch, hook="config_changed", **kwargs)


def run_update_status(
    base_state: dict, monkeypatch: pytest.MonkeyPatch, **kwargs: typing.Any
) -> tuple[testing.Context, testing.State, testing.PeerRelation]:
    """Run update-status, which Juju fires every few minutes, on one unit of three.

    Args:
        base_state: the state with the Synapse container.
        monkeypatch: the pytest monkeypatch fixture.
        kwargs: the relations, the peer relation, whether the unit is the leader and its number.

    Returns:
        The context, the state after the event and the peer relation after the event.
    """
    return run_hook(base_state, monkeypatch, hook="update_status", **kwargs)


def run_next_update_status(
    context: testing.Context, state: testing.State, monkeypatch: pytest.MonkeyPatch, after: float
) -> tuple[testing.State, testing.PeerRelation]:
    """Run update-status on a unit, as a later hook.

    Args:
        context: the context that the unit's last hook ran in.
        state: the state after the unit's last hook.
        monkeypatch: the pytest monkeypatch fixture.
        after: the seconds between the first hook of the test and this one.

    Returns:
        The state after the event and the peer relation after the event.
    """
    set_clock(monkeypatch, after)
    out = context.run(context.on.update_status(), state)
    peer = next(rel for rel in out.relations if rel.endpoint == "synapse-peers")
    return out, typing.cast(testing.PeerRelation, peer)


def peers(
    app_data: typing.Optional[dict] = None, unit_data: typing.Optional[dict] = None
) -> testing.PeerRelation:
    """Get the peer relation with the given data.

    Args:
        app_data: the application's data.
        unit_data: this unit's data.

    Returns:
        The peer relation.
    """
    return testing.PeerRelation(
        endpoint="synapse-peers",
        interface="synapse-instance",
        local_app_data=app_data or {},
        local_unit_data=unit_data or {},
    )


def nginx_main_location(context: testing.Context, state: testing.State) -> str:
    """Get the NGINX configuration for requests that go to the main unit.

    Args:
        context: the context that the event ran in.
        state: the state after the event.

    Returns:
        The content of the file.
    """
    root = state.get_container("synapse").get_filesystem(context)
    return (root / "etc" / "nginx" / "main_location.conf").read_text(encoding="utf-8")


def test_leader_publishes_the_service_s_cluster_ip(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application without the Service.
    act: reconcile on the leader.
    assert: the Service exists and the application's peer data has its cluster IP, which tells
        every unit to use it.
    """
    kubernetes.trusted = True

    _, _, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )

    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR
    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_leader_without_trust_withdraws_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted, whose Service is gone, with the cluster IP still
        in the peer data.
    act: reconcile on the leader.
    assert: the cluster IP is removed from the peer data, so the units go back to the main
        unit's pod address.
    """
    _, _, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=True,
        unit_id=1,
    )

    assert "main-service-ip" not in peer.local_app_data


def trust_hint_levels(caplog: pytest.LogCaptureFixture) -> list[int]:
    """Get the levels at which the charm logged the hint to trust the application.

    Args:
        caplog: the pytest log capture fixture.

    Returns:
        The level of every record that has the command to run.
    """
    return [
        record.levelno for record in caplog.records if "juju trust synapse" in record.getMessage()
    ]


def test_leader_that_was_never_trusted_only_informs(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    arrange: an application that isn't trusted and never had the Service.
    act: reconcile on the leader.
    assert: the hint to trust the application is information, not a warning, because a
        deployment without trust is supported and the leader logs the hint in every reconcile.
    """
    caplog.set_level(logging.INFO, logger="charm")

    run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )

    assert trust_hint_levels(caplog) == [logging.INFO]


def test_leader_that_loses_the_service_warns(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    arrange: an application that isn't trusted, whose Service is gone, with the cluster IP still
        in the peer data.
    act: reconcile on the leader.
    assert: the hint to trust the application is a warning, because the units stop using the
        Service.
    """
    caplog.set_level(logging.INFO, logger="charm")

    run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=True,
        unit_id=1,
    )

    assert trust_hint_levels(caplog) == [logging.WARNING]


def test_leader_withdraws_the_service_when_the_name_is_taken(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application, another application's Service under the same name, and a
        cluster IP in the peer data.
    act: reconcile on the leader.
    assert: the cluster IP is removed from the peer data, so no unit routes to the other
        application.
    """
    kubernetes.trusted = True
    kubernetes.services[SERVICE_NAME] = other_application_s_service()

    _, _, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=True,
        unit_id=1,
    )

    assert "main-service-ip" not in peer.local_app_data


def test_leader_keeps_the_service_when_kubernetes_is_unreachable(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: the cluster IP in the peer data, and an API server that doesn't answer.
    act: reconcile on the leader.
    assert: the reconcile succeeds and the cluster IP stays, so a short outage of the API server
        doesn't move every unit off the Service.
    """
    kubernetes.reachable = False

    _, out, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=True,
        unit_id=1,
    )

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"
    assert out.unit_status == testing.ActiveStatus()


def test_other_units_leave_the_service_to_the_leader(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application without the Service.
    act: reconcile on a unit that isn't the leader.
    assert: no Service is created.
    """
    kubernetes.trusted = True

    run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=False,
        unit_id=1,
    )

    assert not kubernetes.services


@pytest.mark.parametrize(
    "addresses",
    [
        pytest.param(("10.152.183.10", "10.152.183.10"), id="ipv4"),
        pytest.param(("fd98::1a2b", "[fd98::1a2b]"), id="ipv6"),
    ],
)
def test_nginx_proxies_to_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
    addresses: tuple[str, str],
) -> None:
    """
    arrange: the cluster IP in the peer data.
    act: reconcile on a unit that isn't the main unit.
    assert: NGINX sends requests for the main unit to the cluster IP of the Service, which it
        doesn't have to look up, in the form that NGINX accepts before a port.
    """
    cluster_ip, address = addresses

    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": cluster_ip}),
        leader=False,
        unit_id=1,
    )

    assert f"proxy_pass http://{address}:8008;" in nginx_main_location(context, out)
    root = out.get_container("synapse").get_filesystem(context)
    abuse_report = (root / "etc" / "nginx" / "abuse_report_location.conf").read_text("utf-8")
    assert f"proxy_pass http://{address}:9999/api/1/report/" in abuse_report


def test_nginx_proxies_to_the_main_pod_without_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: no cluster IP in the peer data.
    act: reconcile on a unit that isn't the main unit.
    assert: NGINX sends requests for the main unit to its pod address.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=False,
        unit_id=1,
    )

    assert "proxy_pass http://synapse-0.synapse-endpoints:8008;" in nginx_main_location(
        context, out
    )


def test_main_unit_s_nginx_proxies_to_its_own_pod(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: the cluster IP in the peer data.
    act: reconcile on the main unit.
    assert: its NGINX sends requests to its own pod, not back to itself through the Service.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=False,
        unit_id=0,
    )

    assert "proxy_pass http://synapse-0.synapse-endpoints:8008;" in nginx_main_location(
        context, out
    )


def test_main_unit_stops_publishing_its_ip_with_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: the cluster IP in the peer data, and the main unit's IP in its own peer data from
        the time before the Service.
    act: reconcile on the main unit.
    assert: the main unit removes its IP, so the other units no longer restart NGINX when the
        main unit's pod is replaced.
    """
    _, _, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(
            app_data={"main-service-ip": "10.152.183.10"}, unit_data={"main-unit-ip": "10.1.2.3"}
        ),
        leader=False,
        unit_id=0,
    )

    assert "main-unit-ip" not in peer.local_unit_data


def test_main_unit_publishes_its_ip_without_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted, with a cluster IP left in the peer data.
    act: reconcile on the main unit, which is the leader.
    assert: in the same reconcile, the cluster IP is withdrawn and the main unit publishes its
        IP, so the other units follow it from then on.
    """
    _, _, peer = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.10"}),
        leader=True,
        unit_id=0,
    )

    assert "main-service-ip" not in peer.local_app_data
    assert peer.local_unit_data["main-unit-ip"] == "192.0.2.0"


def test_update_status_recreates_a_deleted_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application whose units use the Service, and the Service was deleted.
    act: update-status on the leader, with no other event.
    assert: the Service exists again, and the peer data has its new cluster IP, which makes the
        other units follow it.
    """
    kubernetes.trusted = True

    _, _, peer = run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=True,
        unit_id=1,
    )

    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR
    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_update_status_points_the_leader_s_nginx_at_a_new_cluster_ip(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application whose units use the Service, and the Service was deleted.
    act: update-status on the leader, which isn't the main unit.
    assert: NGINX on the leader sends requests for the main unit to the new cluster IP, in the
        same hook.
    """
    kubernetes.trusted = True

    context, out, _ = run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=True,
        unit_id=1,
    )

    assert "proxy_pass http://10.152.183.10:8008;" in nginx_main_location(context, out)


def test_update_status_repairs_a_changed_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application whose units use the Service, and something made the Service
        select every pod of the application.
    act: update-status on the leader.
    assert: the Service selects only the main unit's pod again.
    """
    kubernetes.trusted = True
    cluster_ip = main_service().ensure()
    service_spec(kubernetes).selector = {"app.kubernetes.io/name": "synapse"}

    run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": cluster_ip}),
        leader=True,
        unit_id=1,
    )

    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR


def test_update_status_leaves_the_unit_alone_while_the_service_stays(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application whose units use the Service, which is as it should be.
    act: update-status on the leader.
    assert: the cluster IP stays and the unit isn't reconciled, which would restart NGINX every
        few minutes: its status is untouched and no NGINX configuration is written.
    """
    kubernetes.trusted = True
    cluster_ip = main_service().ensure()

    context, out, peer = run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": cluster_ip}),
        leader=True,
        unit_id=1,
    )

    assert peer.local_app_data["main-service-ip"] == cluster_ip
    assert out.unit_status == testing.UnknownStatus()
    root = out.get_container("synapse").get_filesystem(context)
    assert not (root / "etc" / "nginx" / "main_location.conf").exists()


def test_update_status_sends_nothing_when_the_units_never_used_the_service(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted and never had the Service.
    act: update-status on the leader.
    assert: the leader sends no request to the Kubernetes API, so a deployment without trust
        isn't asked for a Service every few minutes.
    """
    run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )

    assert not kubernetes.requests


def test_update_status_on_another_unit_leaves_the_service_to_the_leader(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application whose units use the Service, and the Service was deleted.
    act: update-status on a unit that isn't the leader.
    assert: the unit sends no request to the Kubernetes API.
    """
    kubernetes.trusted = True

    run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=False,
        unit_id=1,
    )

    assert not kubernetes.requests


def test_update_status_creates_the_service_after_the_api_server_was_unreachable(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application without the Service, whose leader reconciled while the API
        server didn't answer.
    act: update-status on the leader a few seconds later, when the API server answers again.
    assert: the Service exists and the peer data has its cluster IP, although nothing else
        happened that makes the leader reconcile.
    """
    kubernetes.trusted = True
    kubernetes.reachable = False
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    kubernetes.reachable = True

    _, peer = run_next_update_status(context, out, monkeypatch, after=6)

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_update_status_keeps_looking_while_the_api_server_is_unreachable(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application without the Service, whose leader reconciled and then ran
        update-status while the API server didn't answer.
    act: update-status on the leader again, once the API server answers.
    assert: the Service exists and the peer data has its cluster IP.
    """
    kubernetes.trusted = True
    kubernetes.reachable = False
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    out, _ = run_next_update_status(context, out, monkeypatch, after=60)
    kubernetes.reachable = True

    _, peer = run_next_update_status(context, out, monkeypatch, after=120)

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_update_status_creates_the_service_when_trust_arrives_after_the_hook(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application without the Service, whose leader reconciled before Juju gave it
        the permission to create Services. Juju grants it apart from the hook that
        ``juju trust`` fires, so the hook can come first.
    act: update-status on the leader three minutes later, when the permission is there.
    assert: the Service exists and the peer data has its cluster IP.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    kubernetes.trusted = True

    _, peer = run_next_update_status(context, out, monkeypatch, after=180)

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_update_status_right_after_a_refusal_sends_nothing(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application without the Service, whose leader reconciled and was refused.
    act: update-status on the leader six seconds later.
    assert: the leader sends no request to the Kubernetes API. Juju can take a minute to grant
        the permission, so a recheck this early would be refused again and settle nothing.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    kubernetes.requests.clear()

    run_next_update_status(context, out, monkeypatch, after=6)

    assert not kubernetes.requests


def test_update_status_creates_the_service_when_trust_arrives_after_an_early_update_status(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application without the Service, whose leader reconciled and was refused, and
        ran update-status six seconds later, before Juju granted the permission.
    act: update-status on the leader again, two minutes after the refusal, when the permission
        is there.
    assert: the Service exists and the peer data has its cluster IP. The early update-status
        didn't use up the recheck.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    out, _ = run_next_update_status(context, out, monkeypatch, after=6)
    kubernetes.trusted = True

    _, peer = run_next_update_status(context, out, monkeypatch, after=126)

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_update_status_looks_only_once_after_a_refusal(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted, whose leader reconciled and was refused again
        on an update-status three minutes later.
    act: update-status on the leader once more, five minutes after that.
    assert: the leader sends no request to the Kubernetes API, so a deployment without trust is
        refused twice for a reconcile and not every few minutes.
    """
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    out, _ = run_next_update_status(context, out, monkeypatch, after=180)
    kubernetes.requests.clear()

    run_next_update_status(context, out, monkeypatch, after=480)

    assert not kubernetes.requests


def test_update_status_withdraws_a_service_that_it_cannot_recreate(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted, whose units use the Service, and the Service
        was deleted.
    act: update-status on the leader, which isn't the main unit.
    assert: the cluster IP is removed from the peer data, and NGINX on the leader goes back to
        the main unit's pod address.
    """
    context, out, peer = run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=True,
        unit_id=1,
    )

    assert "main-service-ip" not in peer.local_app_data
    assert "proxy_pass http://synapse-0.synapse-endpoints:8008;" in nginx_main_location(
        context, out
    )


def test_update_status_on_the_main_unit_publishes_its_ip_when_the_service_is_lost(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application that isn't trusted, whose units use the Service, and the Service
        was deleted.
    act: update-status on the main unit, which is the leader.
    assert: in the same hook, the cluster IP is withdrawn and the main unit publishes its IP,
        so the other units follow it from then on.
    """
    _, _, peer = run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=True,
        unit_id=0,
    )

    assert "main-service-ip" not in peer.local_app_data
    assert peer.local_unit_data["main-unit-ip"] == "192.0.2.0"


def test_update_status_warns_once_when_the_service_is_lost(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    arrange: an application that isn't trusted, whose units use the Service, and the Service
        was deleted.
    act: update-status on the leader.
    assert: the hint to trust the application is logged once, as a warning.
    """
    caplog.set_level(logging.DEBUG, logger="charm")

    run_update_status(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(app_data={"main-service-ip": "10.152.183.99"}),
        leader=True,
        unit_id=1,
    )

    assert trust_hint_levels(caplog) == [logging.WARNING]


def test_update_status_does_not_repeat_the_hint_to_trust(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    arrange: an application that isn't trusted and never had the Service, whose leader
        reconciled and logged the hint to trust the application.
    act: update-status on the leader three minutes later, which is refused again.
    assert: the second refusal is logged for debugging only.
    """
    caplog.set_level(logging.DEBUG, logger="charm")
    context, out, _ = run_config_changed(
        base_state,
        monkeypatch,
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )

    run_next_update_status(context, out, monkeypatch, after=180)

    assert trust_hint_levels(caplog) == [logging.INFO, logging.DEBUG]


def test_new_leader_creates_the_service_that_the_last_leader_could_not(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: a trusted application without the Service. The unit that led before couldn't create
        it, and the recheck that it owed is kept on that unit.
    act: leader-elected on another unit.
    assert: the new leader creates the Service and publishes its cluster IP, without waiting for
        an event that makes it reconcile.
    """
    kubernetes.trusted = True

    _, _, peer = run_hook(
        base_state,
        monkeypatch,
        hook="leader_elected",
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )

    assert service_spec(kubernetes).selector == MAIN_POD_SELECTOR
    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"


def test_new_leader_that_is_refused_rechecks_later(
    base_state: dict,
    postgresql_relation,
    redis_relation,
    kubernetes: FakeKubernetes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    arrange: an application without the Service, whose new leader was refused when it was
        elected, before Juju granted the permission.
    act: update-status on the leader three minutes later, when the permission is there.
    assert: the Service exists and the peer data has its cluster IP.
    """
    context, out, _ = run_hook(
        base_state,
        monkeypatch,
        hook="leader_elected",
        relations=[postgresql_relation, redis_relation],
        peers_relation=peers(),
        leader=True,
        unit_id=1,
    )
    kubernetes.trusted = True

    _, peer = run_next_update_status(context, out, monkeypatch, after=180)

    assert peer.local_app_data["main-service-ip"] == "10.152.183.10"
