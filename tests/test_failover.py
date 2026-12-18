import time
from types import SimpleNamespace

from kubernetes.client.exceptions import ApiException

from fournos.core.constants import CLUSTER_SLOT_RESOURCE, Phase
from fournos.core.kueue import (
    CLUSTER_LABEL,
    CLUSTER_POOL_LABEL,
    KUEUE_CLUSTER_QUEUE_PLURAL,
    KUEUE_GROUP,
    KUEUE_RESOURCE_FLAVOR_PLURAL,
    KUEUE_VERSION,
    KueueClient,
)
from fournos.handlers.lifecycle import reconcile_pending
from fournos.handlers.status import owner_ref
from fournos.state import ctx
from tests.conftest import create_job


def _wait_until(read, is_ready):
    deadline = time.monotonic() + 20
    while True:
        result = read()
        if is_ready(result):
            return result
        assert time.monotonic() < deadline, result
        time.sleep(0.5)


def test_busy_primary_waits_and_zero_quota_enables_pool_fallback(k8s, monkeypatch):
    name = "test-primary-pool-failover"
    blocker = "test-primary-slot-blocker"
    primary, backup = "cluster-1", "cluster-2"
    pool = "test-failover-pool"
    spec = {
        "cluster": primary,
        "clusterPool": pool,
        "exclusive": False,
        "hardware": {"gpuType": "a100", "gpuCount": 1},
    }
    # Terminal job records keep the operator's GC from deleting these Workloads.
    job = create_job(k8s, name, spec | {"shutdown": "Stop"})
    assert job["spec"]["clusterPool"] == pool
    create_job(k8s, blocker, {"exclusive": False, "shutdown": "Stop"})
    kueue = KueueClient(k8s)
    monkeypatch.setattr(ctx, "kueue", kueue)

    flavor = {
        "group": KUEUE_GROUP,
        "version": KUEUE_VERSION,
        "plural": KUEUE_RESOURCE_FLAVOR_PLURAL,
        "name": backup,
    }
    queue = {
        "group": KUEUE_GROUP,
        "version": KUEUE_VERSION,
        "plural": KUEUE_CLUSTER_QUEUE_PLURAL,
        "name": "fournos-queue",
    }
    previous_pool = (
        k8s.get_cluster_custom_object(**flavor)["metadata"]
        .get("labels", {})
        .get(CLUSTER_POOL_LABEL)
    )

    def read_primary_quota(groups):
        return next(
            resource
            for group in groups
            for flavor_quota in group["flavors"]
            if flavor_quota["name"] == primary
            for resource in flavor_quota["resources"]
            if resource["name"] == CLUSTER_SLOT_RESOURCE
        )

    def set_primary_slot_quota(quota):
        def attempt():
            current = k8s.get_cluster_custom_object(**queue)
            groups = current["spec"]["resourceGroups"]
            read_primary_quota(groups)["nominalQuota"] = quota
            try:
                k8s.patch_cluster_custom_object(
                    **queue,
                    body={
                        "metadata": {
                            "resourceVersion": current["metadata"]["resourceVersion"]
                        },
                        "spec": {"resourceGroups": groups},
                    },
                )
            except ApiException as exc:
                if exc.status == 409:
                    return False
                raise
            return True

        _wait_until(attempt, bool)

    def primary_slot_quota():
        current = k8s.get_cluster_custom_object(**queue)
        return read_primary_quota(current["spec"]["resourceGroups"])["nominalQuota"]

    def reconcile():
        patch = SimpleNamespace(status={}, meta={})
        reconcile_pending(spec, name, {}, patch, job)
        return patch.status

    previous_quota = primary_slot_quota()
    try:
        k8s.patch_cluster_custom_object(
            **flavor, body={"metadata": {"labels": {CLUSTER_POOL_LABEL: pool}}}
        )
        kueue.create_workload(name=blocker, cluster=primary, exclusive=True)
        _wait_until(lambda: kueue.get_workload(blocker), kueue.is_admitted)
        workload = kueue.create_workload(
            name=name,
            gpu_type="a100",
            gpu_count=1,
            exclusive=False,
            cluster=primary,
            cluster_pool=pool,
            owner_ref=owner_ref(job),
        )
        uid = workload["metadata"]["uid"]
        _wait_until(
            lambda: kueue.get_workload(name),
            lambda wl: bool(wl.get("status", {}).get("conditions")),
        )

        reconcile()
        waiting = kueue.get_workload(name)
        pod = waiting["spec"]["podSets"][0]["template"]["spec"]
        assert not kueue.has_quota_reservation(waiting)
        assert pod["nodeSelector"] == {CLUSTER_LABEL: primary}

        set_primary_slot_quota(0)
        admitted = _wait_until(
            reconcile, lambda status: status.get("phase") == Phase.ADMITTED
        )
        assert admitted["cluster"] == backup
        assert kueue.get_workload(name)["metadata"]["uid"] == uid
    finally:
        try:
            set_primary_slot_quota(previous_quota)
        finally:
            k8s.patch_cluster_custom_object(
                **flavor,
                body={"metadata": {"labels": {CLUSTER_POOL_LABEL: previous_pool}}},
            )
