#!/usr/bin/env python3
# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Integration tests for Synapse charm integrated with Redis."""

import asyncio
import json
import logging
import typing

import kubernetes
import pytest
import requests
from juju.application import Application
from juju.model import Model
from ops.model import ActiveStatus
from pytest_operator.plugin import OpsTest

import synapse

# mypy has trouble to inferred types for variables that are initialized in subclasses.
ACTIVE_STATUS_NAME = typing.cast(str, ActiveStatus.name)  # type: ignore

logger = logging.getLogger(__name__)


@pytest.mark.redis
async def test_synapse_scaling_nginx_configured(
    ops_test: OpsTest, model: Model, synapse_app: Application, redis_app: Application
):
    """
    arrange: integrate Synapse with Redis and scale 1 unit.
    act:  get the second unit IP address and request via ports 8080 and 8008.
    assert: 8080 should work because goes to the main unit and 8008 should fail.
    """
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    await synapse_app.scale(2)
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    assert ops_test.model
    status = await ops_test.model.get_status()
    application = typing.cast(Application, status.applications[synapse_app.name])
    unit = list(application.units)[1]
    address = status["applications"][synapse_app.name]["units"][unit]["address"]

    response_worker = requests.get(
        f"http://{address}:8008/", headers={"Host": synapse_app.name}, timeout=5
    )
    response_nginx = requests.get(
        f"http://{address}:8080/", headers={"Host": synapse_app.name}, timeout=5
    )

    # Returns 404 because a worker can't handle the / endpoint.
    assert response_worker.status_code == 404
    assert response_nginx.status_code == 200


@pytest.mark.redis
async def test_synapse_scaling_down(
    ops_test: OpsTest, model: Model, synapse_app: Application, redis_app: Application
):
    """
    arrange: scale Synapse to two units and check if all units are working.
    act:  Scale the application down to 1 unit.
    assert: the Synapse application (remaining unit) should return a correct response.
    """
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    await synapse_app.scale(2)
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    assert ops_test.model
    status = await ops_test.model.get_status()
    application = typing.cast(Application, status.applications[synapse_app.name])
    for unit in list(application.units):
        address = status["applications"][synapse_app.name]["units"][unit]["address"]
        response_worker = requests.get(
            f"http://{address}:8080/", headers={"Host": synapse_app.name}, timeout=5
        )
        assert response_worker.status_code == 200

    await synapse_app.scale(1)

    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    assert ops_test.model
    status = await ops_test.model.get_status()
    application = typing.cast(Application, status.applications[synapse_app.name])
    for unit in list(application.units):
        address = status["applications"][synapse_app.name]["units"][unit]["address"]
        response_worker = requests.get(
            f"http://{address}:8080/", headers={"Host": synapse_app.name}, timeout=5
        )
        assert response_worker.status_code == 200


@pytest.mark.redis
async def test_synapse_prometheus_configured(
    model: Model,
    synapse_app: Application,
    redis_app: Application,
    get_unit_ips: typing.Callable[[str], typing.Awaitable[tuple[str, ...]]],
):
    """
    arrange: integrate Synapse with Redis and scale 1 unit.
    act:  get all unit IPs and do a http request via port 9000.
    assert: collect metrics should work for all units.
    """
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    await synapse_app.scale(2)
    await model.wait_for_idle(
        idle_period=30,
        apps=[synapse_app.name, redis_app.name],
        status=ACTIVE_STATUS_NAME,
    )
    for unit_ip in await get_unit_ips(synapse_app.name):
        response = requests.get(f"http://{unit_ip}:{synapse.SYNAPSE_EXPORTER_PORT}/", timeout=5)
        assert response.status_code == 200
        assert "python_gc_objects_collected_total" in response.text


def _get_pod(namespace: str, name: str) -> typing.Optional[kubernetes.client.V1Pod]:
    """Get a pod from Kubernetes.

    Args:
        namespace: the pod's namespace, which is the model name.
        name: the pod name.

    Returns:
        The pod, or None if there is no pod with that name.
    """
    pods = kubernetes.client.CoreV1Api().list_namespaced_pod(
        namespace, field_selector=f"metadata.name={name}"
    )
    return pods.items[0] if pods.items else None


async def _wait_for_replaced_pod(
    namespace: str, name: str, old_uid: str
) -> typing.Optional[kubernetes.client.V1Pod]:
    """Wait until Kubernetes replaces a deleted pod with one that has an IP.

    The new pod has the same name and a new UID. Its IP is usually new, but can be the old one.

    Args:
        namespace: the pod's namespace, which is the model name.
        name: the pod name.
        old_uid: the deleted pod's UID.

    Returns:
        The new pod, or None if no new pod has an IP within ten minutes.
    """
    for _ in range(60):
        pod = _get_pod(namespace, name)
        if pod and pod.metadata.uid != old_uid and pod.status.pod_ip:
            return pod
        await asyncio.sleep(10)
    return None


async def _get_juju_unit_address(
    ops_test: OpsTest, app_name: str, unit_name: str
) -> typing.Optional[str]:
    """Get the address that Juju reports for a unit.

    Args:
        ops_test: the pytest-operator helper.
        app_name: the application name.
        unit_name: the unit name.

    Returns:
        The address, or None if Juju doesn't report the unit or its address.
    """
    return_code, stdout, _ = await ops_test.juju("status", "--format", "json")
    if return_code != 0:
        return None
    units = json.loads(stdout).get("applications", {}).get(app_name, {}).get("units", {})
    return units.get(unit_name, {}).get("address") or None


async def _wait_for_juju_unit_address(
    ops_test: OpsTest, app_name: str, unit_name: str, address: str
) -> typing.Optional[str]:
    """Wait until Juju reports an address for a unit.

    The charm gets the unit's address from Juju, so it can only act on a new one once Juju has it.

    Args:
        ops_test: the pytest-operator helper.
        app_name: the application name.
        unit_name: the unit name.
        address: the address to wait for.

    Returns:
        The address that Juju reported last, or None if it reported none.
    """
    reported = None
    for _ in range(30):
        reported = await _get_juju_unit_address(ops_test, app_name, unit_name)
        if reported == address:
            break
        await asyncio.sleep(10)
    return reported


async def _nginx_reaches_main_unit(address: str, host: str) -> bool:
    """Check that NGINX on a unit forwards a request for / to the main unit.

    Only the main unit serves /. While NGINX uses an old address, the request times out.

    Args:
        address: the unit's address.
        host: the Host header to send.

    Returns:
        True if the main unit answers within two minutes.
    """
    for _ in range(12):
        try:
            response = requests.get(f"http://{address}:8080/", headers={"Host": host}, timeout=5)
            if response.status_code == 200:
                return True
        except requests.RequestException as exc:
            logger.info("NGINX on %s did not reach the main unit yet: %s", address, exc)
        await asyncio.sleep(10)
    return False


@pytest.mark.redis
async def test_synapse_nginx_follows_replaced_main_unit(
    ops_test: OpsTest,
    model: Model,
    model_name: str,
    synapse_app: Application,
    redis_app: Application,
):
    """
    arrange: integrate Synapse with Redis and scale to two units.
    act: delete the main unit's pod, so that Kubernetes replaces it.
    assert: NGINX on every unit forwards requests to the main unit's new IP.
    """
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name, redis_app.name], status=ACTIVE_STATUS_NAME
    )
    await synapse_app.scale(2)
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name], status=ACTIVE_STATUS_NAME, wait_for_exact_units=2
    )
    kubernetes.config.load_kube_config()
    pod_names = [f"{synapse_app.name}-{number}" for number in range(2)]
    old_main_pod = _get_pod(model_name, pod_names[0])
    assert old_main_pod, f"there's no pod {pod_names[0]}"

    kubernetes.client.CoreV1Api().delete_namespaced_pod(name=pod_names[0], namespace=model_name)
    main_pod = await _wait_for_replaced_pod(model_name, pod_names[0], old_main_pod.metadata.uid)

    assert main_pod, f"{pod_names[0]} wasn't replaced by a pod with an IP"
    main_ip = main_pod.status.pod_ip
    if main_ip == old_main_pod.status.pod_ip:
        # Not a failure: the address NGINX already has is still right.
        pytest.skip(f"the new {pod_names[0]} pod got the old IP {main_ip} back, nothing to follow")
    main_unit = f"{synapse_app.name}/0"
    juju_address = await _wait_for_juju_unit_address(
        ops_test, synapse_app.name, main_unit, main_ip
    )
    assert juju_address == main_ip, (
        f"Juju hasn't caught up with {main_unit}'s new pod at {main_ip}: "
        f"it reports {juju_address or 'no address for the unit'}"
    )
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name], status=ACTIVE_STATUS_NAME, wait_for_exact_units=2
    )
    for pod_name in pod_names:
        pod = _get_pod(model_name, pod_name)
        assert pod and pod.status.pod_ip, f"there's no pod {pod_name} with an IP"
        assert await _nginx_reaches_main_unit(
            pod.status.pod_ip, synapse_app.name
        ), f"NGINX on {pod_name} doesn't reach the main unit at {main_ip}"


def _get_main_service(namespace: str, name: str) -> typing.Optional[kubernetes.client.V1Service]:
    """Get the Service that routes to the main unit.

    Args:
        namespace: the Service's namespace, which is the model name.
        name: the Service name.

    Returns:
        The Service, or None if there is no Service with that name.
    """
    services = kubernetes.client.CoreV1Api().list_namespaced_service(
        namespace, field_selector=f"metadata.name={name}"
    )
    return services.items[0] if services.items else None


def _get_service_addresses(namespace: str, name: str) -> list[str]:
    """Get the pod IPs that a Service routes to.

    Args:
        namespace: the Service's namespace, which is the model name.
        name: the Service name.

    Returns:
        The IPs, sorted.
    """
    slices = kubernetes.client.DiscoveryV1Api().list_namespaced_endpoint_slice(
        namespace, label_selector=f"kubernetes.io/service-name={name}"
    )
    return sorted(
        address
        for endpoint_slice in slices.items
        for endpoint in endpoint_slice.endpoints or []
        for address in endpoint.addresses
    )


async def _wait_for_main_service(
    namespace: str, name: str, replaced_uid: typing.Optional[str] = None
) -> typing.Optional[kubernetes.client.V1Service]:
    """Wait until the Service that routes to the main unit exists and has a cluster IP.

    Args:
        namespace: the Service's namespace, which is the model name.
        name: the Service name.
        replaced_uid: the UID of a deleted Service that the new one replaces.

    Returns:
        The Service, or None if there is none within five minutes.
    """
    for _ in range(30):
        service = _get_main_service(namespace, name)
        if service and service.spec.cluster_ip and service.metadata.uid != replaced_uid:
            return service
        await asyncio.sleep(10)
    return None


def _may_create_services(namespace: str, app_name: str) -> bool:
    """Check if Kubernetes lets the charm create Services, which it does for a trusted one.

    Args:
        namespace: the application's namespace, which is the model name.
        app_name: the application name, which is also the name of its service account.

    Returns:
        True if the charm's service account may create Services in the namespace.
    """
    review = kubernetes.client.AuthorizationV1Api().create_subject_access_review(
        kubernetes.client.V1SubjectAccessReview(
            spec=kubernetes.client.V1SubjectAccessReviewSpec(
                user=f"system:serviceaccount:{namespace}:{app_name}",
                resource_attributes=kubernetes.client.V1ResourceAttributes(
                    namespace=namespace, verb="create", resource="services"
                ),
            )
        )
    )
    return bool(review.status.allowed)


async def _remove_trust_and_main_service(
    ops_test: OpsTest, namespace: str, app: Application, service_name: str
) -> None:
    """Put the application back as it was deployed: not trusted, and without the Service.

    Removing the trust isn't enough, because the charm may still patch a Service that exists,
    and keeps using it. Without trust it can't create the Service again once it is deleted, and
    the leader's next update-status sends the units back to the main unit's pod address.

    Args:
        ops_test: the pytest-operator helper.
        namespace: the application's namespace, which is the model name.
        app: the application.
        service_name: the name of the Service that routes to the main unit.
    """
    await ops_test.juju("trust", app.name, "--remove", "--scope=cluster")
    for _ in range(30):
        if not _may_create_services(namespace, app.name):
            break
        await asyncio.sleep(10)
    assert ops_test.model
    await ops_test.model.wait_for_idle(idle_period=30, apps=[app.name])
    if _get_main_service(namespace, service_name):
        kubernetes.client.CoreV1Api().delete_namespaced_service(service_name, namespace)


async def _get_nginx_main_location(ops_test: OpsTest, unit_name: str) -> str:
    """Get the NGINX configuration for requests that go to the main unit.

    Args:
        ops_test: the pytest-operator helper.
        unit_name: the unit name.

    Returns:
        The content of the file in the unit's Synapse container, or an empty string if it can't
        be read.
    """
    return_code, stdout, _ = await ops_test.juju(
        "ssh", "--container", "synapse", unit_name, "cat", "/etc/nginx/main_location.conf"
    )
    return stdout if return_code == 0 else ""


async def _nginx_uses(ops_test: OpsTest, unit_name: str, proxy_pass: str) -> bool:
    """Wait until NGINX on a unit sends the main unit's requests to an address.

    Args:
        ops_test: the pytest-operator helper.
        unit_name: the unit name.
        proxy_pass: the directive to wait for.

    Returns:
        True if the configuration has the directive within five minutes.
    """
    for _ in range(30):
        if proxy_pass in await _get_nginx_main_location(ops_test, unit_name):
            return True
        await asyncio.sleep(10)
    return False


@pytest.mark.redis
async def test_synapse_nginx_reaches_replaced_main_unit_through_service(
    ops_test: OpsTest,
    model: Model,
    model_name: str,
    synapse_app: Application,
    redis_app: Application,
):
    """
    arrange: integrate Synapse with Redis, scale to two units, and trust the application, so that
        the charm creates the Service that routes to the main unit.
    act: delete the main unit's pod, so that Kubernetes replaces it. Then delete the Service.
        Afterwards, remove the trust and the Service, which leaves the application as it was for
        the tests that follow.
    assert: NGINX on the other unit sends the main unit's requests to the cluster IP of the
        Service, the Service keeps that IP and routes to the new pod only, and NGINX on every
        unit reaches the main unit. The leader's next update-status creates the deleted Service
        again, and NGINX on the other unit moves to its new cluster IP. Without trust and the
        Service, NGINX on the other unit goes back to the main unit's pod address.
    """
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name, redis_app.name], status=ACTIVE_STATUS_NAME
    )
    await synapse_app.scale(2)
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name], status=ACTIVE_STATUS_NAME, wait_for_exact_units=2
    )
    kubernetes.config.load_kube_config()
    pod_names = [f"{synapse_app.name}-{number}" for number in range(2)]
    service_name = f"{synapse_app.name}-main-unit"
    other_unit = f"{synapse_app.name}/1"

    trust = await ops_test.juju("trust", synapse_app.name, "--scope=cluster")
    assert trust[0] == 0, f"juju trust failed: {trust[2]}"
    # Deleting the Service changes nothing in Juju, so the charm notices it on update-status.
    await model.set_config({"update-status-hook-interval": "1m"})
    try:
        service = await _wait_for_main_service(model_name, service_name)
        assert service, f"there's no Service {service_name}"
        assert service.spec.selector == {
            "app.kubernetes.io/name": synapse_app.name,
            "statefulset.kubernetes.io/pod-name": pod_names[0],
        }
        proxy_pass = f"proxy_pass http://{service.spec.cluster_ip}:8008;"
        assert await _nginx_uses(
            ops_test, other_unit, proxy_pass
        ), f"NGINX on {other_unit} doesn't use the Service"
        await model.wait_for_idle(
            idle_period=30,
            apps=[synapse_app.name],
            status=ACTIVE_STATUS_NAME,
            wait_for_exact_units=2,
        )
        old_main_pod = _get_pod(model_name, pod_names[0])
        assert old_main_pod, f"there's no pod {pod_names[0]}"

        kubernetes.client.CoreV1Api().delete_namespaced_pod(
            name=pod_names[0], namespace=model_name
        )
        main_pod = await _wait_for_replaced_pod(
            model_name, pod_names[0], old_main_pod.metadata.uid
        )

        assert main_pod, f"{pod_names[0]} wasn't replaced by a pod with an IP"
        await model.wait_for_idle(
            idle_period=30,
            apps=[synapse_app.name],
            status=ACTIVE_STATUS_NAME,
            wait_for_exact_units=2,
        )
        service = _get_main_service(model_name, service_name)
        assert service and proxy_pass == f"proxy_pass http://{service.spec.cluster_ip}:8008;"
        assert _get_service_addresses(model_name, service_name) == [main_pod.status.pod_ip]
        assert proxy_pass in await _get_nginx_main_location(
            ops_test, other_unit
        ), f"NGINX on {other_unit} stopped using the Service"
        for pod_name in pod_names:
            pod = _get_pod(model_name, pod_name)
            assert pod and pod.status.pod_ip, f"there's no pod {pod_name} with an IP"
            assert await _nginx_reaches_main_unit(
                pod.status.pod_ip, synapse_app.name
            ), f"NGINX on {pod_name} doesn't reach the main unit through {service_name}"

        kubernetes.client.CoreV1Api().delete_namespaced_service(service_name, model_name)
        service = await _wait_for_main_service(model_name, service_name, service.metadata.uid)

        assert service, f"the deleted Service {service_name} wasn't created again"
        assert await _nginx_uses(
            ops_test, other_unit, f"proxy_pass http://{service.spec.cluster_ip}:8008;"
        ), f"NGINX on {other_unit} doesn't use the new Service"
    finally:
        await _remove_trust_and_main_service(ops_test, model_name, synapse_app, service_name)

    assert await _nginx_uses(
        ops_test,
        other_unit,
        f"proxy_pass http://{pod_names[0]}.{synapse_app.name}-endpoints:8008;",
    ), f"NGINX on {other_unit} still uses the Service"
    assert not _get_main_service(model_name, service_name), f"{service_name} is back"
    await model.set_config({"update-status-hook-interval": "5m"})
    await model.wait_for_idle(
        idle_period=30, apps=[synapse_app.name], status=ACTIVE_STATUS_NAME, wait_for_exact_units=2
    )
