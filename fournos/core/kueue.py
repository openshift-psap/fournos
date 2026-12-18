from __future__ import annotations

import logging
from copy import deepcopy
from decimal import InvalidOperation

from kubernetes import client
from kubernetes.utils.quantity import parse_quantity

from fournos.core.constants import (
    CLUSTER_SLOT_RESOURCE,
    LABEL_MANAGED_BY,
    MAX_CLUSTER_SLOTS,
)
from fournos.core.labels import base_labels
from fournos.settings import settings

logger = logging.getLogger(__name__)

KUEUE_GROUP = "kueue.x-k8s.io"
KUEUE_VERSION = "v1beta2"
KUEUE_WORKLOAD_PLURAL = "workloads"
KUEUE_WORKLOAD_PRIORITY_CLASS_PLURAL = "workloadpriorityclasses"
KUEUE_LOCAL_QUEUE_PLURAL = "localqueues"
KUEUE_RESOURCE_FLAVOR_PLURAL = "resourceflavors"
KUEUE_CLUSTER_QUEUE_PLURAL = "clusterqueues"
CLUSTER_LABEL = "fournos.dev/cluster"
CLUSTER_POOL_LABEL = "fournos.dev/cluster-pool"


class ClusterPoolError(ValueError):
    """A pool target cannot be resolved."""


def is_retryable_api_error(exc: client.exceptions.ApiException) -> bool:
    return exc.status in (408, 429, 500, 502, 503, 504)


class KueueClient:
    def __init__(self, k8s_client: client.CustomObjectsApi) -> None:
        self._k8s = k8s_client

    @staticmethod
    def _gpu_resource_name(gpu_type: str) -> str:
        return f"{settings.gpu_resource_prefix}{gpu_type.lower()}"

    def _get_workload_priority_value(self, priority_class_name: str) -> int:
        try:
            priority_class = self._k8s.get_cluster_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                plural=KUEUE_WORKLOAD_PRIORITY_CLASS_PLURAL,
                name=priority_class_name,
            )
        except client.exceptions.ApiException as exc:
            if exc.status == 404:
                raise ValueError(
                    f"Kueue WorkloadPriorityClass {priority_class_name!r} does not exist"
                ) from exc
            raise

        value = priority_class.get("value")
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(
                f"Kueue WorkloadPriorityClass {priority_class_name!r} "
                "does not have an integer value"
            )
        return value

    def create_workload(
        self,
        *,
        name: str,
        gpu_type: str | None = None,
        gpu_count: int = 0,
        cluster: str | None = None,
        cluster_pool: str | None = None,
        exclusive: bool = True,
        priority: str | None = None,
        owner_ref: dict | None = None,
        labels: dict[str, str] | None = None,
        annotations: dict[str, str] | None = None,
    ) -> dict:
        resource_requests: dict[str, str] = {}
        if gpu_type and gpu_count:
            gpu_resource = self._gpu_resource_name(gpu_type)
            resource_requests[gpu_resource] = str(gpu_count)

        slots = MAX_CLUSTER_SLOTS if exclusive else 1
        resource_requests[CLUSTER_SLOT_RESOURCE] = str(slots)

        pod_spec: dict = {
            "containers": [
                {
                    "name": "placeholder",
                    "image": "registry.k8s.io/pause:3.9",
                    "resources": {"requests": resource_requests},
                }
            ],
            "restartPolicy": "Never",
        }

        if cluster:
            pod_spec["nodeSelector"] = {CLUSTER_LABEL: cluster}
        elif cluster_pool:
            members = self.list_cluster_pool_members(cluster_pool)
            if not members:
                raise ClusterPoolError(
                    f"Cluster pool {cluster_pool!r} has no labeled ResourceFlavors"
                )
            if gpu_type and gpu_count:
                self._validate_pool_gpu_type(cluster_pool, members, gpu_type)
            pod_spec["affinity"] = self._pool_affinity(members)

        metadata: dict = {
            "name": name,
            "namespace": settings.workload_namespace,
            "labels": {
                "kueue.x-k8s.io/queue-name": settings.kueue_local_queue_name,
                **base_labels(name, labels),
            },
        }
        if annotations:
            metadata["annotations"] = annotations
        if owner_ref:
            metadata["ownerReferences"] = [owner_ref]

        body: dict = {
            "apiVersion": f"{KUEUE_GROUP}/{KUEUE_VERSION}",
            "kind": "Workload",
            "metadata": metadata,
            "spec": {
                "queueName": settings.kueue_local_queue_name,
                "podSets": [
                    {
                        "name": "launcher",
                        "count": 1,
                        "template": {"spec": pod_spec},
                    }
                ],
            },
        }

        if priority:
            body["spec"]["priorityClassRef"] = {
                "group": KUEUE_GROUP,
                "kind": "WorkloadPriorityClass",
                "name": priority,
            }
            body["spec"]["priority"] = self._get_workload_priority_value(priority)

        result = self._k8s.create_namespaced_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            namespace=settings.workload_namespace,
            plural=KUEUE_WORKLOAD_PLURAL,
            body=body,
        )
        logger.info("Created Kueue Workload %s", name)
        return result

    def get_workload(self, name: str) -> dict:
        return self._k8s.get_namespaced_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            namespace=settings.workload_namespace,
            plural=KUEUE_WORKLOAD_PLURAL,
            name=name,
        )

    def get_workload_or_none(self, name: str) -> dict | None:
        try:
            return self.get_workload(name)
        except client.exceptions.ApiException as exc:
            if exc.status == 404:
                return None
            raise

    def get_owned_workload_or_none(self, name: str, owner_uid: str) -> dict | None:
        workload = self.get_workload_or_none(name)
        if workload is None:
            return None
        metadata = workload["metadata"]
        if metadata.get("deletionTimestamp"):
            return None
        if any(
            ref.get("controller") and ref.get("uid") == owner_uid
            for ref in metadata.get("ownerReferences", [])
        ):
            return workload
        raise ClusterPoolError(
            f"Workload {name!r} already exists with a different owner"
        )

    def list_workloads(self) -> list[dict]:
        result = self._k8s.list_namespaced_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            namespace=settings.workload_namespace,
            plural=KUEUE_WORKLOAD_PLURAL,
            label_selector=f"{LABEL_MANAGED_BY}=fournos",
        )
        return result.get("items", [])

    def list_flavors(self) -> set[str]:
        """Return the set of ResourceFlavor names known to Kueue."""
        result = self._k8s.list_cluster_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            plural=KUEUE_RESOURCE_FLAVOR_PLURAL,
        )
        return {item["metadata"]["name"] for item in result.get("items", [])}

    def list_gpu_types(self) -> set[str]:
        """Return the set of GPU type short names that have quota in any ClusterQueue."""
        result = self._k8s.list_cluster_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            plural=KUEUE_CLUSTER_QUEUE_PLURAL,
        )
        prefix = settings.gpu_resource_prefix
        gpu_types: set[str] = set()
        for cq in result.get("items", []):
            for rg in cq.get("spec", {}).get("resourceGroups", []):
                for resource in rg.get("coveredResources", []):
                    if resource.startswith(prefix):
                        gpu_types.add(resource[len(prefix) :])
        return gpu_types

    def _get_cluster_queue(self, local_queue_name: str) -> dict:
        local_queue = self._k8s.get_namespaced_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            namespace=settings.workload_namespace,
            plural=KUEUE_LOCAL_QUEUE_PLURAL,
            name=local_queue_name,
        )
        queue_name = local_queue.get("spec", {}).get("clusterQueue")
        if not queue_name:
            raise ClusterPoolError(
                f"LocalQueue {local_queue_name!r} has no ClusterQueue"
            )
        return self._k8s.get_cluster_custom_object(
            group=KUEUE_GROUP,
            version=KUEUE_VERSION,
            plural=KUEUE_CLUSTER_QUEUE_PLURAL,
            name=queue_name,
        )

    def list_cluster_pool_members(self, pool: str) -> list[str]:
        """List labeled pool members without filtering by quota."""
        try:
            resource_flavors = self._k8s.list_cluster_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                plural=KUEUE_RESOURCE_FLAVOR_PLURAL,
                label_selector=f"{CLUSTER_POOL_LABEL}={pool}",
            )
        except client.exceptions.ApiException as exc:
            if is_retryable_api_error(exc):
                raise
            raise ClusterPoolError(
                f"Cannot read cluster pool {pool!r}: {exc.reason}"
            ) from exc

        members = []
        for flavor in resource_flavors.get("items", []):
            name = flavor["metadata"]["name"]
            if flavor.get("spec", {}).get("nodeLabels", {}).get(CLUSTER_LABEL) != name:
                raise ClusterPoolError(
                    f"Pool member {name!r} must set its {CLUSTER_LABEL!r} node label to its name"
                )
            members.append(name)
        return sorted(members)

    def get_fallback_targets(
        self,
        local_queue_name: str,
        primary: str,
        pool: str | None,
    ) -> list[str] | None:
        """Return pool alternatives, or None unless the primary has zero slot quota."""
        try:
            queue = self._get_cluster_queue(local_queue_name)
        except client.exceptions.ApiException as exc:
            raise ClusterPoolError(
                f"Cannot read ClusterQueue for LocalQueue {local_queue_name!r}: {exc.reason}"
            ) from exc

        if not self._has_zero_slot_quota(queue, primary):
            return None
        if not pool:
            return []
        return [
            member
            for member in self.list_cluster_pool_members(pool)
            if member != primary
        ]

    @staticmethod
    def _has_zero_slot_quota(cluster_queue: dict, cluster: str) -> bool:
        for group in cluster_queue.get("spec", {}).get("resourceGroups", []):
            if CLUSTER_SLOT_RESOURCE not in group.get("coveredResources", []):
                continue
            flavor = next(
                (
                    flavor
                    for flavor in group.get("flavors", [])
                    if flavor["name"] == cluster
                ),
                {},
            )
            for quota in flavor.get("resources", []):
                if quota["name"] == CLUSTER_SLOT_RESOURCE:
                    try:
                        return parse_quantity(str(quota.get("nominalQuota"))) == 0
                    except (InvalidOperation, TypeError, ValueError):
                        return False
        return False

    def _validate_pool_gpu_type(
        self, pool: str, members: list[str], gpu_type: str
    ) -> None:
        """Require configured GPU quota on at least one pool member."""
        local_queue_name = settings.kueue_local_queue_name
        try:
            queue = self._get_cluster_queue(local_queue_name)
        except client.exceptions.ApiException as exc:
            if is_retryable_api_error(exc):
                raise
            raise ClusterPoolError(
                f"Cannot read GPU quota for cluster pool {pool!r}: {exc.reason}"
            ) from exc

        resource_name = self._gpu_resource_name(gpu_type)
        for group in queue.get("spec", {}).get("resourceGroups", []):
            if resource_name not in group.get("coveredResources", []):
                continue
            for flavor in group.get("flavors", []):
                if flavor["name"] in members and any(
                    quota["name"] == resource_name
                    and parse_quantity(quota["nominalQuota"]) > 0
                    for quota in flavor.get("resources", [])
                ):
                    return

        raise ClusterPoolError(
            f"Cluster pool {pool!r} has no member configured for GPU type "
            f"{gpu_type!r} in ClusterQueue {queue['metadata']['name']!r}"
        )

    @staticmethod
    def _pool_affinity(members: list[str]) -> dict:
        return {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": CLUSTER_LABEL,
                                    "operator": "In",
                                    "values": members,
                                }
                            ]
                        }
                    ]
                }
            }
        }

    def update_workload_targets(
        self, workload: dict, primary: str, fallback_members: list[str]
    ) -> bool:
        """Set placement before reservation, preserving the Workload and the resource request."""
        original = workload["spec"]["podSets"]
        pod_sets = deepcopy(original)
        pod_spec = pod_sets[0]["template"]["spec"]
        pod_spec.pop("nodeSelector", None)
        pod_spec.pop("affinity", None)
        if fallback_members:
            pod_spec["affinity"] = self._pool_affinity(fallback_members)
        else:
            pod_spec["nodeSelector"] = {CLUSTER_LABEL: primary}
        if pod_sets == original:
            return True

        metadata = workload["metadata"]
        try:
            self._k8s.patch_namespaced_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                namespace=settings.workload_namespace,
                plural=KUEUE_WORKLOAD_PLURAL,
                name=metadata["name"],
                body={
                    # A concurrent reservation invalidates the version we read.
                    "metadata": {"resourceVersion": metadata["resourceVersion"]},
                    "spec": {"podSets": pod_sets},
                },
            )
        except client.exceptions.ApiException as exc:
            if exc.status in (404, 409):
                return False
            raise
        return True

    @staticmethod
    def is_admitted(workload: dict) -> bool:
        conditions = workload.get("status", {}).get("conditions", [])
        return any(
            c.get("type") == "Admitted" and c.get("status") == "True"
            for c in conditions
        )

    @staticmethod
    def has_quota_reservation(workload: dict) -> bool:
        """Check for reserved quota, including while admission checks are pending."""
        status = workload.get("status", {})
        return bool(status.get("admission")) or any(
            c.get("type") == "QuotaReserved" and c.get("status") == "True"
            for c in status.get("conditions", [])
        )

    @staticmethod
    def get_pending_message(workload: dict) -> tuple[str, str]:
        """Return (reason, message) from the most relevant Workload condition."""
        conditions = workload.get("status", {}).get("conditions", [])
        for c in reversed(conditions):
            if c.get("message"):
                return c.get("reason", ""), c.get("message", "")
        return "", ""

    @staticmethod
    def get_assigned_flavor(
        workload: dict, *, pooled: bool = False, primary: str | None = None
    ) -> str | None:
        """Read the admitted flavor, checking pooled assignments against their selector."""
        admission = workload.get("status", {}).get("admission", {})
        assignments = admission.get("podSetAssignments", [])
        if not assignments:
            return None
        flavors = assignments[0].get("flavors", {})
        if not pooled:
            return flavors.get(CLUSTER_SLOT_RESOURCE) or next(
                iter(flavors.values()), None
            )
        cluster = flavors.get(CLUSTER_SLOT_RESOURCE)
        if len(assignments) != 1 or not cluster:
            return None

        # The Workload stores the membership used at submission. Check it
        # before starting a pipeline even if Kueue admitted a flavor without
        # the common cluster label and thus ignored the affinity.
        try:
            pod = workload["spec"]["podSets"][0]["template"]["spec"]
            requested_resources = {
                resource
                for container in pod.get("containers", [])
                for resource in container.get("resources", {}).get("requests", {})
            }
            # Kueue can account for resources such as pods on a separate flavor.
            if any(
                flavors.get(resource) != cluster
                for resource in flavors.keys() | requested_resources
                if resource.startswith(settings.gpu_resource_prefix)
            ):
                return None
            if primary and CLUSTER_LABEL in pod.get("nodeSelector", {}):
                return (
                    cluster
                    if pod["nodeSelector"][CLUSTER_LABEL] == primary == cluster
                    else None
                )
            affinity = pod["affinity"]["nodeAffinity"]
            terms = affinity["requiredDuringSchedulingIgnoredDuringExecution"][
                "nodeSelectorTerms"
            ]
            expression = terms[0]["matchExpressions"][0]
            if expression["key"] == CLUSTER_LABEL and cluster in expression["values"]:
                return cluster
        except (KeyError, IndexError):
            return None
        return None

    def delete_workload(self, name: str) -> None:
        """Delete the virtual Workload to release Kueue quota."""
        try:
            self._k8s.delete_namespaced_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                namespace=settings.workload_namespace,
                plural=KUEUE_WORKLOAD_PLURAL,
                name=name,
            )
            logger.info("Deleted Kueue Workload %s", name)
        except client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise
