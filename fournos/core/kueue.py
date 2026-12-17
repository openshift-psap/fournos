from __future__ import annotations

import logging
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
    """A pool target cannot be resolved in the configured queue."""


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
        if cluster and cluster_pool:
            raise ClusterPoolError("cluster and clusterPool are mutually exclusive")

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
            members = self.list_cluster_pool_members(cluster_pool, gpu_type)
            if not members:
                resources = (
                    f"{gpu_type!r} GPU and cluster-slot" if gpu_type else "cluster-slot"
                )
                raise ClusterPoolError(
                    f"Cluster pool {cluster_pool!r} has no members with {resources} quota "
                    f"in LocalQueue {settings.kueue_local_queue_name!r}"
                )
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

    def list_cluster_pool_members(
        self, pool: str, gpu_type: str | None = None
    ) -> list[str]:
        """Find members in the active ClusterQueue with the requested resource types.

        The GPU and slot requests must belong to the same resource group so
        Kueue assigns them to one flavor. Kueue checks free quota at admission.
        """
        try:
            local_queue = self._k8s.get_namespaced_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                namespace=settings.workload_namespace,
                plural=KUEUE_LOCAL_QUEUE_PLURAL,
                name=settings.kueue_local_queue_name,
            )
            queue_name = local_queue.get("spec", {}).get("clusterQueue")
            if not queue_name:
                raise ClusterPoolError(
                    f"LocalQueue {settings.kueue_local_queue_name!r} has no ClusterQueue"
                )
            queue = self._k8s.get_cluster_custom_object(
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                plural=KUEUE_CLUSTER_QUEUE_PLURAL,
                name=queue_name,
            )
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

        required = {CLUSTER_SLOT_RESOURCE}
        if gpu_type:
            required.add(self._gpu_resource_name(gpu_type))
        eligible_flavors = set()
        for group in queue.get("spec", {}).get("resourceGroups", []):
            if not required.issubset(group.get("coveredResources", [])):
                continue
            for flavor in group.get("flavors", []):
                positive_resources = {
                    resource["name"]
                    for resource in flavor.get("resources", [])
                    if self._positive_quota(resource.get("nominalQuota"))
                }
                if required.issubset(positive_resources):
                    eligible_flavors.add(flavor["name"])

        members = []
        for flavor in resource_flavors.get("items", []):
            name = flavor["metadata"]["name"]
            if name not in eligible_flavors:
                continue
            if flavor.get("spec", {}).get("nodeLabels", {}).get(CLUSTER_LABEL) != name:
                raise ClusterPoolError(
                    f"Pool member {name!r} must set its {CLUSTER_LABEL!r} node label to its name"
                )
            members.append(name)
        return sorted(members)

    @staticmethod
    def _positive_quota(value: object) -> bool:
        try:
            return parse_quantity(str(value)) > 0
        except (InvalidOperation, TypeError, ValueError):
            return False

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

    @staticmethod
    def is_admitted(workload: dict) -> bool:
        conditions = workload.get("status", {}).get("conditions", [])
        return any(
            c.get("type") == "Admitted" and c.get("status") == "True"
            for c in conditions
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
    def get_assigned_flavor(workload: dict, *, pooled: bool = False) -> str | None:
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
