# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""An in-memory stand-in for the parts of the Kubernetes API that the charm uses."""

import itertools
import typing
from unittest.mock import MagicMock

import httpx2
import pytest
from lightkube.core.exceptions import ApiError
from lightkube.models.meta_v1 import ObjectMeta, OwnerReference, Status
from lightkube.resources.core_v1 import Pod, Service

import main_service


class FakeKubernetes:
    """The Kubernetes API of one namespace, with the permissions Juju gives a charm.

    A charm may always read pods and Services and patch existing ones. It may create a Service
    only if the application is trusted. Juju labels every Service that a charm writes with the
    name of its application.

    Attributes:
        STATEFULSET_UID: the UID of the StatefulSet that owns every pod.
        trusted: whether the application is trusted.
        reachable: whether the API server answers.
        server_error: whether the API server answers every request with an error.
        services: the Services in the namespace, by name.
        cluster_ips: the cluster IPs that new Services get, in order.
        client_options: the options that the charm built its client with.
        requests: the requests that the charm sent, in order.
    """

    STATEFULSET_UID = "d6bae939-f55e-4aa9-a036-dd5b2cb02764"

    def __init__(self) -> None:
        """Start with an untrusted application and no Services."""
        self.trusted = False
        self.reachable = True
        self.server_error = False
        self.services: dict[str, Service] = {}
        self.cluster_ips: typing.Iterator[str] = (
            f"10.152.183.{host}" for host in itertools.count(10)
        )
        self.client_options: dict[str, typing.Any] = {}
        self.requests: list[str] = []

    def new_client(self, **kwargs: typing.Any) -> "FakeKubernetes":
        """Stand in for the lightkube Client class.

        Args:
            kwargs: the options of the client.

        Returns:
            This object, which answers the client's calls.
        """
        self.client_options = kwargs
        return self

    def orphan(self, name: str) -> None:
        """Remove the owners of a Service, as deleting a StatefulSet without its dependents does.

        Args:
            name: the name of the Service.
        """
        metadata = self.services[name].metadata
        assert metadata
        metadata.ownerReferences = None

    def _check_available(self) -> None:
        """Fail the request if the API server is down or broken.

        Raises:
            ConnectError: if the API server doesn't answer.
            ApiError: if the API server answers with an error.
        """
        if not self.reachable:
            raise httpx2.ConnectError("[Errno 111] Connection refused")
        if self.server_error:
            raise ApiError(status=Status(code=500, reason="InternalError", message="etcd is down"))

    def get(
        self, res: type, name: str, *, namespace: typing.Optional[str] = None
    ) -> typing.Union[Pod, Service]:
        """Read a pod or a Service.

        Args:
            res: the kind of resource.
            name: the name of the resource.
            namespace: the namespace of the resource.

        Returns:
            The resource.

        Raises:
            ApiError: if the Service doesn't exist.
        """
        self.requests.append(f"get {res.__name__} {name}")
        self._check_available()
        if res is Pod:
            return Pod(
                metadata=ObjectMeta(
                    name=name,
                    namespace=namespace,
                    ownerReferences=[
                        OwnerReference(
                            apiVersion="apps/v1",
                            kind="StatefulSet",
                            name=name.rsplit("-", 1)[0],
                            uid=self.STATEFULSET_UID,
                            controller=True,
                            blockOwnerDeletion=True,
                        )
                    ],
                )
            )
        if name not in self.services:
            raise ApiError(
                status=Status(code=404, reason="NotFound", message=f'services "{name}" not found')
            )
        return self.services[name]

    def apply(self, obj: Service, **_kwargs: typing.Any) -> Service:
        """Create a Service, or replace an existing one, keeping its cluster IP.

        Args:
            obj: the Service.

        Returns:
            The Service as stored.

        Raises:
            ApiError: if the Service doesn't exist and the application isn't trusted.
        """
        assert obj.metadata and obj.metadata.name and obj.spec
        name = obj.metadata.name
        self.requests.append(f"apply Service {name}")
        self._check_available()
        existing = self.services.get(name)
        if existing is None and not self.trusted:
            raise ApiError(
                status=Status(
                    code=403,
                    reason="Forbidden",
                    message=f'services "{name}" is forbidden: cannot create resource "services"',
                )
            )
        obj.spec.clusterIP = (
            existing.spec.clusterIP if existing and existing.spec else next(self.cluster_ips)
        )
        obj.metadata.labels = {
            **(obj.metadata.labels or {}),
            "app.juju.is/created-by": self.client_options.get("field_manager", ""),
            "app.kubernetes.io/managed-by": "juju",
        }
        self.services[name] = obj
        return obj


@pytest.fixture(autouse=True, name="kubernetes")
def kubernetes_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeKubernetes:
    """Replace the Kubernetes API with an in-memory one, so no test reaches a real cluster.

    Args:
        monkeypatch: the pytest monkeypatch fixture.

    Returns:
        The in-memory Kubernetes API.
    """
    fake = FakeKubernetes()
    monkeypatch.setattr(main_service, "Client", fake.new_client)
    monkeypatch.setattr(main_service, "KubeConfig", MagicMock())
    return fake
