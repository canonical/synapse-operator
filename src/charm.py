#!/usr/bin/env python3

# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm for Synapse on kubernetes."""

import logging
import time
import typing
from typing import Optional

import ops
from charms.data_platform_libs.v0.s3 import CredentialsChangedEvent, S3Requirer
from charms.nginx_ingress_integrator.v0.nginx_route import require_nginx_route
from charms.redis_k8s.v0.redis import (
    RedisRelationUpdatedEvent,
    RedisRequires,
)
from charms.saml_integrator.v0.saml import SamlRequires
from charms.smtp_integrator.v0.smtp import (
    AuthType,
    SmtpRelationData,
    SmtpRequires,
    TransportSecurity,
)
from charms.traefik_k8s.v2.ingress import IngressPerAppRequirer
from ops import main
from ops.charm import ActionEvent, RelationBrokenEvent
from ops.framework import EventSource
from pydantic.v1 import ValidationError

import macaroon_key
import pebble
import signing_key
import synapse
from admin_access_token import AdminAccessTokenService
from backup_observer import BackupObserver
from charm_state import (
    MAIN_UNIT_ID,
    CharmBaseWithState,
    CharmConfigInvalidError,
    CharmState,
    inject_charm_state,
)
from charm_types import (
    MediaConfiguration,
    RedisConfiguration,
    SAMLConfiguration,
    SMTPConfiguration,
)
from database_observer import DatabaseObserver
from main_service import (
    MainService,
    MainServiceConflictError,
    MainServiceError,
    MainServiceNotPermittedError,
)
from matrix_auth_observer import MatrixAuthObserver
from mjolnir import (
    Mjolnir,
    MjolnirEnableError,
    MjolnirModeratorsNotFoundError,
)
from observability import Observability
from s3_parameters import S3Parameters
from user import User
from valkey_observer import VALKEY_RELATION_NAME, ValkeyNotUsableError, ValkeyObserver

logger = logging.getLogger(__name__)

INGRESS_INTEGRATION_NAME = "ingress"
MAIN_SERVICE_IP_KEY = "main-service-ip"
# Seconds before the leader rechecks a refusal to create the main unit's Service. Juju grants
# the permission apart from the hook that `juju trust` fires, and keeps trying for a minute.
MAIN_SERVICE_RECHECK_DELAY = 120
MAIN_UNIT_IP_KEY = "main-unit-ip"
REDIS_RELATION_NAME = "redis"
# This constant is updated by Renovate.
SYNAPSE_VERSION = "1.165.0"
S3_CANNOT_ACCESS_BUCKET = "Media: S3 bucket does not exist or cannot be accessed"
S3_INVALID_CONFIGURATION = "Media: S3 configuration is invalid"


class SynapseCharmEvents(ops.CharmEvents):
    """Custom charm events for Synapse.

    This class adds Redis events to the charm.

    Attributes:
        redis_relation_updated: Event emitted when Redis relation is updated.
    """

    redis_relation_updated = EventSource(RedisRelationUpdatedEvent)


class SynapseCharm(CharmBaseWithState):
    """Charm the service.

    Attrs:
        on: listen to custom charm events (Redis events).
        peer_relation: charm peer relation.
        is_main: if is main unit or not.
    """

    # This class has several instance attributes like observers and libraries.
    # Consider refactoring if more attributes are added.
    # pylint: disable=too-many-instance-attributes
    on = SynapseCharmEvents()
    # Kept on the unit and not in the peer relation, because every change of the peer relation
    # makes the other units reconcile, which restarts NGINX.
    _stored = ops.StoredState()

    def __init__(self, *args: typing.Any) -> None:
        """Construct.

        Args:
            args: class arguments.
        """
        super().__init__(*args)
        self._stored.set_default(main_service_recheck_at=None)
        self._backup = BackupObserver(self)
        self._matrix_auth = MatrixAuthObserver(self)
        self._media = S3Requirer(self, relation_name="media")
        self._database = DatabaseObserver(self, relation_name=synapse.SYNAPSE_DB_RELATION_NAME)
        self._saml = SamlRequires(self)
        self._smtp = SmtpRequires(self, relation_name="smtp")
        self._redis = RedisRequires(self)
        self._valkey = ValkeyObserver(self)
        self._main_service = MainService(
            app_name=self.app.name, namespace=self.model.name, unit_name=self.unit.name
        )
        self.token_service = AdminAccessTokenService(app=self.app, model=self.model)
        # service-hostname is a required field so we're hardcoding to the same
        # value as service-name. service-hostname should be set via Nginx
        # Ingress Integrator charm config.
        require_nginx_route(
            charm=self,
            service_hostname=self.app.name,
            service_name=self.app.name,
            service_port=synapse.SYNAPSE_NGINX_PORT,
        )
        self._ingress = IngressPerAppRequirer(
            charm=self,
            relation_name=INGRESS_INTEGRATION_NAME,
            port=synapse.SYNAPSE_NGINX_PORT,
        )
        self._observability = Observability(self)
        self._mjolnir = Mjolnir(self, token_service=self.token_service)
        self.framework.observe(self.on.config_changed, self._trigger_reconcile)
        self.framework.observe(self.on.upgrade_charm, self._trigger_reconcile)
        self.framework.observe(
            self.on[synapse.SYNAPSE_PEER_RELATION_NAME].relation_departed,
            self._trigger_reconcile,
        )
        self.framework.observe(
            self.on[synapse.SYNAPSE_PEER_RELATION_NAME].relation_changed, self._trigger_reconcile
        )
        self.framework.observe(self.on.synapse_pebble_ready, self._trigger_reconcile)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(self.on.leader_elected, self._on_leader_elected)
        self.framework.observe(self.on.register_user_action, self._on_register_user_action)
        self.framework.observe(
            self.on.promote_user_admin_action, self._on_promote_user_admin_action
        )
        self.framework.observe(self.on.anonymize_user_action, self._on_anonymize_user_action)
        self.framework.observe(self.on.redis_relation_updated, self._trigger_reconcile)
        self.framework.observe(
            self.on[VALKEY_RELATION_NAME].relation_created, self._on_valkey_relation_created
        )
        self.framework.observe(self._smtp.on.smtp_data_available, self._trigger_reconcile)
        self.framework.observe(
            self._media.on.credentials_changed, self._on_media_credentials_changed
        )
        self.framework.observe(self._saml.on.saml_data_available, self._trigger_reconcile)
        self.framework.observe(
            self.on[self._saml.relation_name].relation_broken, self._on_saml_relation_broken
        )

    def build_charm_state(self) -> CharmState:
        """Build charm state.

        Returns:
            The current charm state.
        """
        return CharmState.from_charm(
            charm=self,
            datasource=self._database.get_relation_as_datasource(),
            saml_config=self.get_relation_as_saml_conf(),
            smtp_config=self.get_relation_as_smtp_conf(),
            media_config=self.get_relation_as_media_conf(),
            redis_config=self.get_relation_as_redis_conf(),
            registration_secrets=self._matrix_auth.get_requirer_registration_secrets(),
            instance_map_config=self.create_instance_map(),
        )

    @property
    def peer_relation(self) -> typing.Optional[ops.Relation]:
        """Get peer relation.

        Args:
            charm: charm instance.

        Returns:
            Synapse peer relation.
        """
        peer_relations = self.model.relations[synapse.SYNAPSE_PEER_RELATION_NAME]
        if not peer_relations:
            return None
        return peer_relations[0]

    @property
    def is_main(self) -> bool:
        """Check if this is the main unit.

        Returns:
            True if is main unit.
        """
        return f"/{MAIN_UNIT_ID}" in self.unit.name

    @inject_charm_state
    def _trigger_reconcile(self, event: ops.HookEvent, charm_state: CharmState) -> None:
        """Trigger or not reconcile based on events observed by the charm.

        Args:
            event: event triggers reconcile.
            charm_state: charm state.
        """
        if isinstance(event, ops.RelationDepartedEvent) and event.departing_unit == self.unit:
            return
        self.reconcile(charm_state)

    @inject_charm_state
    def _trigger_unit_reconcile(self, _: ops.HookEvent, charm_state: CharmState) -> None:
        """Reconcile this unit, without checking the main unit's Service again.

        Args:
            charm_state: The charm state.
        """
        self._reconcile_unit(charm_state)

    def _on_update_status(self, event: ops.UpdateStatusEvent) -> None:
        """Recheck the Service that routes to the main unit between reconciles.

        The charm reconciles when something changes in Juju. Nothing changes there when the
        Service is deleted or altered in Kubernetes, or when the leader couldn't put it in
        place, so the leader rechecks here. An application that doesn't use the Service, and
        has no recheck due, sends nothing to the Kubernetes API.

        Args:
            event: the update-status event.
        """
        recheck_at = typing.cast(typing.Optional[float], self._stored.main_service_recheck_at)
        recheck_is_due = recheck_at is not None and time.time() >= recheck_at
        if not self._uses_main_service and not recheck_is_due:
            return
        self._check_main_service(event, is_recheck=True)

    def _on_leader_elected(self, event: ops.LeaderElectedEvent) -> None:
        """Check the Service that routes to the main unit when this unit becomes the leader.

        A recheck that the last leader owed is kept on that unit, so the new leader doesn't
        know about it.

        Args:
            event: the leader-elected event.
        """
        self._check_main_service(event, is_recheck=False)

    def _check_main_service(self, event: ops.HookEvent, is_recheck: bool) -> None:
        """Check the Service outside a reconcile, and reconcile this unit if its address changed.

        Args:
            event: the event that asks for the check.
            is_recheck: whether this is the recheck on update-status.
        """
        service_ip = self._main_service_ip
        self._reconcile_main_service(is_recheck=is_recheck)
        if self._main_service_ip != service_ip:
            # NGINX on this unit follows the change in this hook, and the main unit publishes
            # its IP again when the Service is gone. The other units do this when the peer
            # relation tells them about the change. The decorator passes the charm state.
            self._trigger_unit_reconcile(event)  # pylint: disable=no-value-for-parameter

    @property
    def _main_service_ip(self) -> str | None:
        """Get the cluster IP of the Service that routes to the main unit.

        Returns:
            The cluster IP that the leader published, or None if the units don't use the Service.
        """
        if not self.peer_relation:
            return None
        return self.peer_relation.data[self.app].get(MAIN_SERVICE_IP_KEY) or None

    @property
    def _uses_main_service(self) -> bool:
        """Check if the units reach the main unit through its Service.

        Returns:
            True if the leader published the cluster IP of the Service.
        """
        return self._main_service_ip is not None

    def _reconcile_main_service(self, is_recheck: bool = False) -> None:
        """Keep the Service that routes to the main unit, and tell the units to use it.

        The leader publishes the cluster IP of the Service in the peer relation. The units send
        the main unit's requests to that IP while it is there, and a change of the IP makes them
        reconcile and restart NGINX with the new one.

        Creating the Service needs a trusted application. Without trust, the units keep sending
        requests to the main unit's pod address and follow it through its IP in the peer
        relation, as before.

        A refusal in a reconcile is rechecked once, on the first update-status that comes
        MAIN_SERVICE_RECHECK_DELAY seconds later or more. Juju grants the permission apart from
        the hook that ``juju trust`` fires, so that hook can come first and be refused. A
        failure of the Kubernetes API is rechecked on every update-status until it answers.

        Args:
            is_recheck: whether this is the recheck on update-status, and not a reconcile.
        """
        if not self.unit.is_leader() or not self.peer_relation:
            self._stored.main_service_recheck_at = None
            return
        app_data = self.peer_relation.data[self.app]
        try:
            cluster_ip = self._main_service.ensure()
        except MainServiceNotPermittedError:
            self._stored.main_service_recheck_at = (
                None if is_recheck else time.time() + MAIN_SERVICE_RECHECK_DELAY
            )
            # An application that was never trusted is a supported deployment, and the recheck
            # repeats what its reconcile logged. One that used the Service and lost it changes
            # how its units reach the main unit.
            if MAIN_SERVICE_IP_KEY in app_data:
                level = logging.WARNING
            else:
                level = logging.DEBUG if is_recheck else logging.INFO
            logger.log(
                level,
                "Not allowed to create the Service %s, so the units follow the main unit "
                "through the peer relation. The Service needs a trusted application, and trust "
                "gives the charm full access to the cluster: juju trust %s --scope=cluster",
                self._main_service.name,
                self.app.name,
            )
            app_data.pop(MAIN_SERVICE_IP_KEY, None)
            return
        except MainServiceConflictError as exc:
            self._stored.main_service_recheck_at = None
            logger.error("%s, so the units follow the main unit through the peer relation", exc)
            app_data.pop(MAIN_SERVICE_IP_KEY, None)
            return
        except MainServiceError as exc:
            self._stored.main_service_recheck_at = time.time()
            logger.warning(
                "Unable to check the Service %s, leaving the units as they are until the next "
                "update-status: %s",
                self._main_service.name,
                exc,
            )
            return
        self._stored.main_service_recheck_at = None
        if app_data.get(MAIN_SERVICE_IP_KEY) != cluster_ip:
            logger.info("Using the Service %s at %s", self._main_service.name, cluster_ip)
            app_data[MAIN_SERVICE_IP_KEY] = cluster_ip

    def _publish_main_unit_ip(self) -> None:
        """Publish the main unit's IP in the peer relation, unless its Service is used.

        NGINX on every unit looks up the main unit's address only when it starts. When the main
        unit's pod is replaced, it gets a new IP, and the other units keep sending requests to
        the old one. Publishing the new IP changes the peer relation data, which makes the other
        units reconcile and restart NGINX, so they look up the address again.

        With the Service, the other units have nothing to follow, so the IP is removed.
        """
        if not self.is_main or not self.peer_relation:
            return
        if self._uses_main_service:
            self.peer_relation.data[self.unit].pop(MAIN_UNIT_IP_KEY, None)
            return
        try:
            binding = self.model.get_binding(self.peer_relation)
            address = binding.network.bind_address if binding else None
        except ops.ModelError as exc:
            logger.warning("Unable to get the main unit's IP: %s", exc)
            return
        if address is None:
            logger.warning("The main unit's IP isn't available yet")
            return
        if self.peer_relation.data[self.unit].get(MAIN_UNIT_IP_KEY) != str(address):
            logger.info("Publishing the main unit's IP %s", address)
            self.peer_relation.data[self.unit][MAIN_UNIT_IP_KEY] = str(address)

    def reconcile(
        self, charm_state: CharmState, maintenance_status: str = "Configuring Synapse"
    ) -> None:
        """Reconcile Synapse configuration with charm state.

        This is the main entry for changes that require a restart.

        Args:
            charm_state: Instance of CharmState.
            maintenance_status: message to display during the reconcile.
        """
        self._reconcile_main_service()
        self._reconcile_unit(charm_state, maintenance_status)

    def _reconcile_unit(
        self, charm_state: CharmState, maintenance_status: str = "Configuring Synapse"
    ) -> None:
        """Reconcile this unit with the charm state and with the address of the main unit.

        Args:
            charm_state: Instance of CharmState.
            maintenance_status: message to display during the reconcile.
        """
        self.unit.set_workload_version(SYNAPSE_VERSION)
        self._publish_main_unit_ip()

        container = self.unit.get_container(synapse.SYNAPSE_CONTAINER_NAME)
        if not container.can_connect():
            self.unit.status = ops.MaintenanceStatus("Waiting for container")
            return

        if charm_state.redis_required:
            # Synapse is left as it is: if it runs, it keeps the cache it was configured with.
            self.unit.status = self._get_missing_cache_status()
            return

        self.model.unit.status = ops.MaintenanceStatus(maintenance_status)

        self.configure_and_start_services(charm_state, container)

        if self.unit.is_leader():
            self._matrix_auth.update_matrix_auth_integration(charm_state)

        if charm_state.mjolnir_enabled:
            try:
                self._mjolnir.enable(charm_state)
            except MjolnirEnableError as e:
                self.model.unit.status = ops.MaintenanceStatus(str(e))
            except MjolnirModeratorsNotFoundError as e:
                self.unit.status = ops.BlockedStatus(str(e))

        self._set_unit_with_service_status(charm_state)

    def configure_and_start_services(
        self, charm_state: CharmState, container: ops.Container
    ) -> None:
        """Configure and start pebble layers.

        Args:
            charm_state: charm state.
            container: charm container.
        """
        if self.peer_relation:
            try:
                signing_key.write_to_container(self.peer_relation, self, charm_state, container)
                macaroon_key.write_to_container(self.peer_relation, self, charm_state, container)
            except signing_key.SigningKeyWriteError:
                # only changes the status instead of letting the charm in error
                # since the secret might be created in next events/steps
                self.model.unit.status = ops.MaintenanceStatus(
                    "Signing key secret not found, check the logs"
                )
        unit_number = self.unit.name.split("/")[1]
        pebble.reconcile(charm_state, container, is_main=self.is_main, unit_number=unit_number)
        pebble.restart_nginx(container, self._get_main_address())
        if self.peer_relation:
            signing_key.write_to_secret(self.peer_relation, self, charm_state, container)
            macaroon_key.write_to_secret(self.peer_relation, self, charm_state, container)

    def _get_main_address(self) -> str:
        """Get the address that NGINX sends the main unit's requests to.

        NGINX looks up a name only when it starts, and doesn't start if the lookup fails. The
        cluster IP needs no lookup, and it stays the same for as long as the Service exists.

        Returns:
            The cluster IP of the Service if the units use it, the main unit's pod address
            otherwise. The main unit always gets its pod address, so it doesn't reach itself
            through the Service.
        """
        service_ip = self._main_service_ip
        if service_ip and not self.is_main:
            # NGINX needs brackets around an IPv6 address that is followed by a port.
            return f"[{service_ip}]" if ":" in service_ip else service_ip
        return self._get_unit_address(MAIN_UNIT_ID)

    def _get_unit_address(self, unit_id: int) -> str:
        """Get unit address.

        Args:
            unit_id: number as 0 in synapse/0.

        Returns:
            unit address as unit-0.synapse-endpoints.
        """
        return f"{self.app.name}-{unit_id}.{self.app.name}-endpoints"

    def create_instance_map(self) -> typing.Optional[typing.Dict]:
        """Create instance_map configuration.

        Returns:
            Instance map configuration as a dict or None if there is only one unit.
        """
        planned_units = self.app.planned_units()
        if planned_units == 1:
            logger.debug("Only one unit is planned; skipping instance_map configuration.")
            return None

        instance_map = {
            "main": {
                "host": self._get_unit_address(MAIN_UNIT_ID),
                "port": 8035,
            },
            "federationsender1": {
                "host": self._get_unit_address(MAIN_UNIT_ID),
                "port": 8034,
            },
        }

        for unit_id in range(planned_units):
            if unit_id == MAIN_UNIT_ID:
                continue
            instance_name = f"worker{unit_id}"
            instance_map[instance_name] = {
                "host": self._get_unit_address(unit_id),
                "port": 8034,
            }

        return instance_map

    def _set_unit_with_service_status(self, charm_state: CharmState) -> None:
        """Set unit status message after checking services.

        Args:
            charm_state: charm state.
        """
        container = self.unit.get_container(synapse.SYNAPSE_CONTAINER_NAME)
        if not container.can_connect():
            self.unit.status = ops.MaintenanceStatus("Waiting for Synapse pebble")
            return

        if isinstance(self.unit.status, ops.BlockedStatus):
            # Preserve BlockedStatus from backup/media observers (e.g., S3 config errors).
            # This should be refactored.
            return

        if self.peer_relation and not signing_key.is_secret_container_equal(
            self.peer_relation, self, charm_state, container
        ):
            self.unit.status = ops.MaintenanceStatus(
                "Signing key secret content is different from the file"
            )
            return

        try:
            service = container.get_service(synapse.MJOLNIR_SERVICE_NAME)
            if service and not service.is_running():
                self.unit.status = ops.MaintenanceStatus("Waiting for Mjolnir")
        except ops.ModelError:
            # ModelError is raised if service not found
            logger.info("mjolnir not found, skipping")

        self.unit.status = self._get_running_status(charm_state)

    # Integrations
    def get_relation_as_redis_conf(self) -> Optional[RedisConfiguration]:
        """Get the connection details of the cache that Synapse should use.

        Valkey is used as soon as its relation has everything needed to connect. Until then, and
        when there is no Valkey relation, Redis is used. This lets an operator add Valkey first
        and remove Redis later, and go back to Redis by removing the Valkey relation.

        Returns:
            The configuration for Valkey or Redis, or None if neither relation can be used.
        """
        try:
            valkey_config = self._valkey.get_relation_as_redis_conf()
        except ValkeyNotUsableError as exc:
            logger.info("Not using Valkey: %s", exc.msg)
            valkey_config = None
        return valkey_config or self._get_redis_relation_as_redis_conf()

    def _get_redis_relation_as_redis_conf(self) -> Optional[RedisConfiguration]:
        """Get the hostname and port from the redis relation data.

        Returns:
            RedisConfiguration instance with the hostname and port of the related redis or None
            if not found.
        """
        relation_data = self._redis.relation_data
        # The relation databag is empty until Redis publishes its address.
        hostname = relation_data.get("hostname") if relation_data else None
        if not relation_data or not hostname:
            logger.info("Redis databag has no hostname.")
            return None
        try:
            port = int(relation_data.get("port", "6379"))
        except ValueError:
            logger.warning("Redis published a port that isn't a number.")
            return None
        logger.debug("Got redis connection details from relation %s:%s", hostname, port)
        return RedisConfiguration(host=hostname, port=port, username=None, password=None)

    @inject_charm_state
    def _on_valkey_relation_created(self, _: ops.HookEvent, charm_state: CharmState) -> None:
        """Report that the unit waits for Valkey, without reconfiguring Synapse.

        Valkey answers some time after the relation is created. Until then the charm has no
        reason to reconcile, so without this the status would still describe the time before
        the relation existed.

        Args:
            charm_state: charm state.
        """
        if charm_state.redis_required:
            self.unit.status = self._get_missing_cache_status()
        elif isinstance(self.unit.status, ops.ActiveStatus):
            self.unit.status = self._get_running_status(charm_state)

    def _get_valkey_problem(self) -> Optional[ValkeyNotUsableError]:
        """Get the reason why the Valkey relation can't be used.

        Returns:
            The reason, or None if the relation can be used or there is none.
        """
        try:
            self._valkey.get_relation_as_redis_conf()
        except ValkeyNotUsableError as exc:
            return exc
        return None

    def _get_missing_cache_status(self) -> ops.StatusBase:
        """Get the status of a unit that needs Valkey or Redis and can use neither.

        Returns:
            Waiting if a relation exists and its data isn't complete yet, blocked otherwise.
        """
        problem = self._get_valkey_problem()
        if problem:
            if problem.needs_operator:
                return ops.BlockedStatus(problem.msg)
            return ops.WaitingStatus(problem.msg)
        if self.model.relations[REDIS_RELATION_NAME]:
            return ops.WaitingStatus("Waiting for Redis")
        return ops.BlockedStatus("Valkey or Redis integration is required.")

    def _get_running_status(self, charm_state: CharmState) -> ops.StatusBase:
        """Get the status of a unit whose Synapse runs, with Valkey, Redis or no cache.

        Args:
            charm_state: charm state.

        Returns:
            Blocked if the Valkey relation can't be used until the operator acts, even when
            Synapse uses Redis meanwhile. Active otherwise. The message says which cache is in
            use and why.
        """
        problem = self._get_valkey_problem()
        if problem:
            message = f"Using Redis. {problem.msg}" if charm_state.redis_config else problem.msg
            if problem.needs_operator:
                return ops.BlockedStatus(message)
            return ops.ActiveStatus(message)
        if self._valkey.is_related() and self.model.relations[REDIS_RELATION_NAME]:
            return ops.ActiveStatus("Using Valkey. The redis integration is no longer used")
        return ops.ActiveStatus()

    @inject_charm_state
    def _on_media_credentials_changed(
        self, _: CredentialsChangedEvent, charm_state: CharmState
    ) -> None:
        """Handle the S3 credentials changed event.

        Args:
            charm_state: The charm state.
        """
        try:
            _ = S3Parameters(**self._media.get_s3_connection_info())
        except ValueError:
            self.unit.status = ops.BlockedStatus(S3_INVALID_CONFIGURATION)
            return

        logger.debug("_on_media_credentials_changed emitting reconcile")
        self.reconcile(charm_state, "Preparing the Media integration")

    def get_relation_as_media_conf(self) -> Optional[MediaConfiguration]:
        """Get Media data from relation.

        Returns:
            Dict: Information needed for setting environment variables.
        """
        try:
            relation_data = S3Parameters(**self._media.get_s3_connection_info())
        except ValueError:
            logger.info("Relation data for S3 Media is not valid S3 Parameters.")
            return None

        if relation_data is None:
            return None

        rel_region = relation_data.region or ""
        rel_endpoint = relation_data.endpoint or ""

        return MediaConfiguration(
            bucket=relation_data.bucket,
            region_name=rel_region,
            endpoint_url=rel_endpoint,
            access_key_id=relation_data.access_key,
            secret_access_key=relation_data.secret_key,
            prefix=relation_data.path,
        )

    @inject_charm_state
    def _on_saml_relation_broken(self, _: RelationBrokenEvent, charm_state: CharmState) -> None:
        """Handle SAML relation broken.

        Args:
            charm_state: The charm state.
        """
        logger.debug("_on_saml_relation_broken emitting reconcile")
        self.reconcile(charm_state, "Reloading SAML configuration")

    def get_relation_as_saml_conf(self) -> Optional[SAMLConfiguration]:
        """Get SAML data from relation.

        Returns:
            Dict: Information needed for setting environment variables.
        """
        if not self.model.relations.get("saml"):
            return None

        relation_data = {}
        relations = list(self.model.relations["saml"])
        relation_id = relations[0].id
        for relation in relations:
            relation_data[relation.id] = (
                {key: value for key, value in relation.data[relation.app].items() if key != "data"}
                if relation.app
                else {}
            )

        return SAMLConfiguration(
            entity_id=relation_data[relation_id].get("entity_id", ""),
            metadata_url=relation_data[relation_id].get("metadata_url", ""),
        )

    def get_relation_as_smtp_conf(self) -> Optional[SMTPConfiguration]:
        """Get SMTP data from relation.

        Returns:
            Dict: Information needed for setting environment variables.

        Raises:
            CharmConfigInvalidError: If the SMTP configurations is not supported.
        """
        if not self.model.relations.get("smtp"):
            return None
        try:
            relation_data: Optional[SmtpRelationData] = self._smtp.get_relation_data()
        except (ValidationError, ValueError):
            # ValidationError happens in the smtp(_legacy)relation_created event, as
            # the relation databag is empty at that point.
            logger.info("SMTP databag is empty. SMTP information will be set in the next event.")
            return None

        if relation_data is None:
            return None

        if relation_data.transport_security == TransportSecurity.NONE:
            raise CharmConfigInvalidError("Transport security NONE is not supported for SMTP")

        if relation_data.auth_type != AuthType.PLAIN:
            raise CharmConfigInvalidError("Only PLAIN auth type is supported for SMTP")

        user = relation_data.user
        password = self._get_password_from_relation_data(relation_data)

        # Not all combinations for the next variables are correct. See:
        # https://github.com/matrix-org/synapse/blob/develop/synapse/config/emailconfig.py
        force_tls = False
        enable_tls = False
        require_transport_security = False
        if relation_data.transport_security == TransportSecurity.STARTTLS:
            enable_tls = True
            require_transport_security = True
        elif relation_data.transport_security == TransportSecurity.TLS:
            force_tls = True
            enable_tls = True
            require_transport_security = True

        return SMTPConfiguration(
            enable_tls=enable_tls,
            force_tls=force_tls,
            require_transport_security=require_transport_security,
            host=relation_data.host,
            port=relation_data.port,
            user=user,
            password=password,
        )

    def _get_password_from_relation_data(self, relation_data: SmtpRelationData) -> Optional[str]:
        """Get smtp password from relation data.

        Arguments:
            relation_data: The relation data from where to extract the password

        Returns:
            the password or None if no password found
        """
        # If the relation data password_id exists, that means that
        # Juju version is >= 3.0 and secrets are used for the password.
        # Otherwise, use the field password as a fallback
        if relation_data.password_id:
            secret = self.model.get_secret(id=relation_data.password_id)
            content = secret.get_content()
            return content["password"]
        return relation_data.password

    # Actions
    class RegisterUserError(Exception):
        """Exception raised when something fails while running register-user.

        Attrs:
            msg (str): Explanation of the error.
        """

        def __init__(self, msg: str):
            """Initialize a new instance of the RegisterUserError exception.

            Args:
                msg (str): Explanation of the error.
            """
            self.msg = msg

    def _register_user(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        container: ops.Container,
        username: str,
        admin: bool,
        admin_access_token: Optional[str] = None,
        server: str = "",
    ) -> "User":
        """Run register user action.

        Args:
            container: Container of the charm.
            username: username to be registered.
            admin: if user is admin.
            server: to be used to create the user id.
            admin_access_token: server admin access token to get user's access token if it exists.

        Raises:
            RegisterUserError: if something goes wrong while registering the user.

        Returns:
            User with password registered.
        """
        try:
            registration_shared_secret = synapse.get_registration_shared_secret(
                container=container
            )
            if registration_shared_secret is None:
                raise self.RegisterUserError(
                    "registration_shared_secret was not found, please check the logs"
                )
            user = User(username=username, admin=admin)
            access_token = synapse.register_user(
                registration_shared_secret=registration_shared_secret,
                user=user,
                admin_access_token=admin_access_token,
                server=server,
            )
            user.access_token = access_token
            return user
        except (ValidationError, synapse.APIError) as exc:
            raise self.RegisterUserError(str(exc)) from exc

    def _on_register_user_action(self, event: ActionEvent) -> None:
        """Register user and report action result.

        Args:
            event: Event triggering the register user instance action.
        """
        container = self.unit.get_container(synapse.SYNAPSE_CONTAINER_NAME)
        if not container.can_connect():
            event.fail("Failed to connect to the container")
            return
        try:
            user = self._register_user(
                container=container, username=event.params["username"], admin=event.params["admin"]
            )
        except self.RegisterUserError as exc:
            event.fail(str(exc))
            return
        results = {"register-user": True, "user-password": user.password}
        event.set_results(results)

    @inject_charm_state
    def _on_promote_user_admin_action(self, event: ActionEvent, charm_state: CharmState) -> None:
        """Promote user admin and report action result.

        Args:
            event: Event triggering the promote user admin action.
            charm_state: The charm state.
        """
        results = {
            "promote-user-admin": False,
        }
        container = self.unit.get_container(synapse.SYNAPSE_CONTAINER_NAME)
        if not container.can_connect():
            event.fail("Failed to connect to the container")
            return
        try:
            admin_access_token = self.token_service.get(container)
            if not admin_access_token:
                event.fail("Failed to get admin access token")
                return
            username = event.params["username"]
            server = charm_state.synapse_config.server_name
            user = User(username=username, admin=True)
            synapse.promote_user_admin(
                user=user, server=server, admin_access_token=admin_access_token
            )
            results["promote-user-admin"] = True
        except synapse.APIError as exc:
            event.fail(str(exc))
            return
        event.set_results(results)

    @inject_charm_state
    def _on_anonymize_user_action(self, event: ActionEvent, charm_state: CharmState) -> None:
        """Anonymize user and report action result.

        Args:
            event: Event triggering the anonymize user action.
            charm_state: The charm state.
        """
        results = {
            "anonymize-user": False,
        }
        container = self.unit.get_container(synapse.SYNAPSE_CONTAINER_NAME)
        if not container.can_connect():
            event.fail("Container not yet ready. Try again later")
            return
        try:
            admin_access_token = self.token_service.get(container)
            if not admin_access_token:
                event.fail("Failed to get admin access token")
                return
            username = event.params["username"]
            server = charm_state.synapse_config.server_name
            user = User(username=username, admin=False)
            synapse.deactivate_user(
                user=user, server=server, admin_access_token=admin_access_token
            )
            results["anonymize-user"] = True
        except synapse.APIError:
            event.fail("Failed to anonymize the user. Check if the user is created and active.")
            return
        event.set_results(results)


if __name__ == "__main__":  # pragma: nocover
    main(SynapseCharm)
