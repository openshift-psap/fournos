from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from kubernetes.client.exceptions import ApiException

from fournos.core.kueue import ClusterPoolError, KueueClient
from fournos.handlers.lifecycle import on_create, reconcile_pending
from fournos.handlers.resolving import (
    _create_workload_and_transition,
    reconcile_resolving,
)
from fournos.settings import settings
from fournos.state import ctx


@pytest.fixture(autouse=True)
def _clean_around_test():
    """Override integration cleanup; Cluster pool tests use a fake Kueue client."""


class FakeK8sClient:
    def __init__(self, queue=None, flavors=None):
        self.queue = queue
        self.flavors = flavors or []
        self.body = None

    def get_namespaced_custom_object(self, *, plural, **kwargs):
        assert kwargs["namespace"] == settings.workload_namespace
        if plural == "localqueues":
            assert kwargs["name"] == settings.kueue_local_queue_name
            assert self.queue is not None
            return {"spec": {"clusterQueue": self.queue["metadata"]["name"]}}
        assert plural == "workloads"
        if self.body is None or self.body["metadata"]["name"] != kwargs["name"]:
            raise ApiException(status=404)
        return self.body

    def get_cluster_custom_object(self, *, plural, **kwargs):
        assert plural == "clusterqueues"
        assert (
            self.queue is not None and kwargs["name"] == self.queue["metadata"]["name"]
        )
        return self.queue

    def list_cluster_custom_object(self, *, plural, **kwargs):
        if plural == "resourceflavors":
            key, _, value = kwargs["label_selector"].partition("=")
            assert key == "fournos.dev/cluster-pool"
            return {
                "items": [
                    flavor
                    for flavor in self.flavors
                    if flavor["metadata"].get("labels", {}).get(key) == value
                ]
            }
        raise AssertionError(f"Unexpected Kueue resource list: {plural}")

    def create_namespaced_custom_object(self, **kwargs):
        self.body = kwargs["body"]
        return self.body


def _resource_flavor(name: str, pool: str) -> dict:
    return {
        "metadata": {"name": name, "labels": {"fournos.dev/cluster-pool": pool}},
        "spec": {"nodeLabels": {"fournos.dev/cluster": name}},
    }


def test_pool_membership_requires_one_labeled_flavor_list() -> None:
    api = Mock()
    api.list_cluster_custom_object.return_value = {
        "items": [_resource_flavor(name, "inference") for name in ("zeus", "hera")]
    }

    assert KueueClient(api).list_cluster_pool_members("inference") == ["hera", "zeus"]
    assert api.mock_calls == [
        call.list_cluster_custom_object(
            group="kueue.x-k8s.io",
            version="v1beta2",
            plural="resourceflavors",
            label_selector="fournos.dev/cluster-pool=inference",
        )
    ]


def test_pool_member_requires_matching_cluster_label() -> None:
    flavor = _resource_flavor("hera", "inference")
    flavor["spec"]["nodeLabels"] = {"fournos.dev/cluster": "zeus"}
    api = FakeK8sClient(flavors=[flavor])

    with pytest.raises(
        ClusterPoolError, match="must set its .* node label to its name"
    ):
        KueueClient(api).list_cluster_pool_members("inference")


@pytest.fixture
def pool_kueue() -> KueueClient:
    return KueueClient(
        FakeK8sClient(
            queue={
                "metadata": {"name": "pool-queue"},
                "spec": {
                    "resourceGroups": [
                        {
                            "coveredResources": [
                                "fournos/gpu-h200",
                                "fournos/cluster-slot",
                            ],
                            "flavors": [
                                {
                                    "name": name,
                                    "resources": [
                                        {
                                            "name": "fournos/gpu-h200",
                                            "nominalQuota": gpus,
                                        },
                                        {
                                            "name": "fournos/cluster-slot",
                                            "nominalQuota": slots,
                                        },
                                    ],
                                }
                                for name, gpus, slots in [
                                    ("hera", "4", 0),
                                    ("zeus", 0, 100),
                                    ("outside", 8, 100),
                                    ("a100", "0m", 100),
                                ]
                            ],
                        }
                    ]
                },
            },
            flavors=[
                _resource_flavor("hera", "rhaiis-cpt-pool"),
                _resource_flavor("zeus", "rhaiis-cpt-pool"),
                _resource_flavor("outside", "other-pool"),
                _resource_flavor("a100", "a100-only"),
                _resource_flavor("unlisted", "a100-only"),
            ],
        )
    )


def test_cluster_pool_keeps_full_gpu_request_on_one_podset(pool_kueue) -> None:
    workload = pool_kueue.create_workload(
        name="pool-job",
        gpu_type="h200",
        gpu_count=8,
        cluster_pool="rhaiis-cpt-pool",
        exclusive=False,
    )

    pod_sets = workload["spec"]["podSets"]
    assert len(pod_sets) == 1
    assert pod_sets[0]["count"] == 1
    pod_spec = pod_sets[0]["template"]["spec"]
    required = pod_spec["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert required["nodeSelectorTerms"] == [
        {
            "matchExpressions": [
                {
                    "key": "fournos.dev/cluster",
                    "operator": "In",
                    "values": ["hera", "zeus"],
                }
            ]
        }
    ]
    assert pod_spec["containers"][0]["resources"]["requests"] == {
        "fournos/gpu-h200": "8",
        "fournos/cluster-slot": "1",
    }


def test_exclusive_cluster_pool_can_request_slots_only(pool_kueue) -> None:
    pool_kueue._k8s.queue = None
    workload = pool_kueue.create_workload(
        name="pool-job", cluster_pool="rhaiis-cpt-pool", exclusive=True
    )
    pod_spec = workload["spec"]["podSets"][0]["template"]["spec"]
    assert pod_spec["containers"][0]["resources"]["requests"] == {
        "fournos/cluster-slot": "100"
    }


@pytest.mark.parametrize(
    ("gpu_requested", "assignments", "assigned"),
    [
        (False, {"pods": "default", "fournos/cluster-slot": "hera"}, "hera"),
        (
            True,
            {
                "pods": "default",
                "fournos/cluster-slot": "zeus",
                "fournos/gpu-h200": "zeus",
            },
            "zeus",
        ),
        (False, {"fournos/cluster-slot": "outside-pool"}, None),
        (True, {"fournos/gpu-h200": "hera"}, None),
        (
            True,
            {
                "pods": "default",
                "fournos/cluster-slot": "hera",
                "fournos/gpu-h200": "zeus",
            },
            None,
        ),
        (True, {"pods": "default", "fournos/cluster-slot": "hera"}, None),
    ],
)
def test_pooled_admission_locks_only_one_member(
    pool_kueue, monkeypatch, gpu_requested, assignments, assigned
) -> None:
    workload = pool_kueue.create_workload(
        name="pool-job",
        cluster_pool="rhaiis-cpt-pool",
        gpu_type="h200" if gpu_requested else None,
        gpu_count=8 if gpu_requested else 0,
        exclusive=True,
    )
    workload["status"] = {
        "conditions": [{"type": "Admitted", "status": "True"}],
        "admission": {"podSetAssignments": [{"flavors": assignments}]},
    }
    released = []
    monkeypatch.setattr(
        ctx,
        "kueue",
        SimpleNamespace(
            get_workload_or_none=lambda name: workload, delete_workload=released.append
        ),
    )
    patch = SimpleNamespace(status={}, meta={})
    spec = {"clusterPool": "rhaiis-cpt-pool", "exclusive": True}

    reconcile_pending(spec, "pool-job", {}, patch, {})

    if assigned:
        assert patch.status["phase"] == "Admitted"
        assert patch.status["cluster"] == assigned
        assert patch.meta["labels"]["fournos.dev/exclusive-cluster"] == assigned
        assert not released
    else:
        assert patch.status["phase"] == "Failed"
        assert "did not assign one member" in patch.status["message"]
        assert patch.meta == {}
        assert released == ["pool-job"]


def test_primary_and_pool_start_pinned_to_the_primary(pool_kueue) -> None:
    workload = pool_kueue.create_workload(
        name="pool-job",
        gpu_type="h200",
        gpu_count=8,
        cluster="hera",
        cluster_pool="rhaiis-cpt-pool",
    )
    pod_spec = workload["spec"]["podSets"][0]["template"]["spec"]
    assert pod_spec["nodeSelector"] == {"fournos.dev/cluster": "hera"}
    assert "affinity" not in pod_spec


def test_pinned_admission_uses_the_cluster_slot_flavor() -> None:
    workload = {
        "status": {
            "admission": {
                "podSetAssignments": [
                    {"flavors": {"pods": "default", "fournos/cluster-slot": "hera"}}
                ]
            }
        }
    }

    assert KueueClient.get_assigned_flavor(workload) == "hera"


def test_exclusive_cluster_pool_job_enters_resolving_without_pinning_a_cluster(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ctx, "kueue", SimpleNamespace())
    patch = SimpleNamespace(status={}, meta={})
    spec = {
        "exclusive": True,
        "clusterPool": "h200-pool",
        "executionEngine": {"forge": {"project": "test"}},
    }

    on_create(spec, "pool-job", "fournos", {}, patch, {"metadata": {}})

    assert patch.status["phase"] == "Resolving"
    assert "fournos.dev/exclusive-cluster" not in patch.meta.get("labels", {})


def test_pool_with_no_labeled_flavors_fails_in_job_status(
    pool_kueue, monkeypatch
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    patch = SimpleNamespace(status={})
    spec = {"exclusive": False, "clusterPool": "missing"}
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}

    _create_workload_and_transition(spec, "pool-job", [], patch, body, "h200", 1)

    assert patch.status["phase"] == "Failed"
    assert (
        "Cluster pool 'missing' has no labeled ResourceFlavors"
        in patch.status["message"]
    )
    assert patch.status["conditions"][0]["reason"] == "InvalidClusterPool"
    assert pool_kueue.get_workload_or_none("pool-job") is None


def test_pool_without_configured_gpu_type_fails_before_workload_creation(
    pool_kueue, monkeypatch
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    patch = SimpleNamespace(status={})
    spec = {"exclusive": False, "clusterPool": "a100-only"}
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}

    _create_workload_and_transition(spec, "pool-job", [], patch, body, "h200", 1)

    assert patch.status["phase"] == "Failed"
    assert patch.status["conditions"][0]["reason"] == "InvalidClusterPool"
    assert patch.status["message"] == (
        "Cluster pool 'a100-only' has no member configured for GPU type 'h200' "
        "in ClusterQueue 'pool-queue'"
    )
    assert pool_kueue.get_workload_or_none("pool-job") is None


@pytest.mark.parametrize("resource", ["fournos/gpu-h200", "fournos/cluster-slot"])
def test_known_pool_with_insufficient_quota_shows_kueue_pending_reason(
    pool_kueue, monkeypatch, resource
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    spec = {"exclusive": False, "clusterPool": "rhaiis-cpt-pool"}
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}
    created = SimpleNamespace(status={})

    _create_workload_and_transition(spec, "pool-job", [], created, body, "h200", 1)

    assert created.status["phase"] == "Pending"
    workload = pool_kueue.get_workload("pool-job")
    message = f"insufficient quota for {resource}"
    workload["status"] = {
        "conditions": [
            {"type": "QuotaReserved", "reason": "Pending", "message": message}
        ]
    }
    waiting = SimpleNamespace(status={})
    reconcile_pending(spec, "pool-job", created.status, waiting, body)

    assert (created.status | waiting.status)["phase"] == "Pending"
    assert message in waiting.status["message"]


@pytest.mark.parametrize(
    ("method", "resource", "status_code"),
    [
        ("list_cluster_custom_object", "resourceflavors", 503),
        ("get_namespaced_custom_object", "localqueues", 503),
        ("get_cluster_custom_object", "clusterqueues", 503),
        ("list_cluster_custom_object", "resourceflavors", 403),
        ("get_namespaced_custom_object", "localqueues", 403),
    ],
)
def test_pool_resolution_retries_temporary_api_errors(
    pool_kueue, monkeypatch, method, resource, status_code
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    resolve_job = {"status": {"conditions": [{"type": "Complete", "status": "True"}]}}
    monkeypatch.setattr(
        ctx, "resolve", Mock(get_job_or_none=Mock(return_value=resolve_job))
    )
    original = getattr(pool_kueue._k8s, method)

    def unavailable(**kwargs):
        if kwargs["plural"] == resource:
            raise ApiException(status=status_code)
        return original(**kwargs)

    spec = {
        "exclusive": False,
        "clusterPool": "rhaiis-cpt-pool",
        "hardware": {"gpuType": "h200", "gpuCount": 1},
    }
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}
    status = {"phase": "Resolving"}
    first = SimpleNamespace(status={})
    with monkeypatch.context() as temporary:
        temporary.setattr(pool_kueue._k8s, method, unavailable)
        reconcile_resolving(spec, "pool-job", status, first, body)

    assert pool_kueue.get_workload_or_none("pool-job") is None
    if status_code == 403:
        assert first.status["phase"] == "Failed"
        assert first.status["conditions"][0]["reason"] == "InvalidClusterPool"
        return

    status.update(first.status)
    assert status["phase"] == "Resolving"
    assert status["conditions"][0]["reason"] == "KueueUnavailable"
    retry = SimpleNamespace(status={})
    reconcile_resolving(spec, "pool-job", status, retry, body)

    assert retry.status["phase"] == "Pending"
    assert pool_kueue.get_workload_or_none("pool-job") is not None


@pytest.mark.parametrize("existing_owner", ["job-uid", "previous-job-uid"])
def test_pool_retry_checks_existing_workload_before_pool_lookup(
    pool_kueue, monkeypatch, existing_owner
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    spec = {"exclusive": False, "clusterPool": "rhaiis-cpt-pool"}
    previous = {"metadata": {"name": "pool-job", "uid": existing_owner}}
    pending = SimpleNamespace(status={})
    _create_workload_and_transition(spec, "pool-job", [], pending, previous, "h200", 1)
    assert pending.status["phase"] == "Pending"

    original = pool_kueue.get_workload("pool-job")
    discover_pool = Mock(side_effect=ClusterPoolError("Pool lookup temporarily failed"))
    monkeypatch.setattr(pool_kueue, "list_cluster_pool_members", discover_pool)
    retry = SimpleNamespace(status={})
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}
    _create_workload_and_transition(spec, "pool-job", [], retry, body, "h200", 1)

    discover_pool.assert_not_called()
    assert pool_kueue.get_workload("pool-job") is original
    if existing_owner == "job-uid":
        assert retry.status["phase"] == "Pending"
    else:
        assert retry.status["phase"] == "Failed"
        assert "different owner" in retry.status["message"]


@pytest.mark.parametrize(
    "failure", [ApiException(status=409), ClusterPoolError("Pool membership changed")]
)
def test_pool_retry_adopts_workload_created_by_another_reconcile(
    monkeypatch, failure
) -> None:
    existing = Mock(side_effect=[None, {"metadata": {"name": "pool-job"}}])
    kueue = SimpleNamespace(
        get_owned_workload_or_none=existing,
        create_workload=Mock(side_effect=failure),
    )
    monkeypatch.setattr(ctx, "kueue", kueue)
    spec = {"exclusive": False, "clusterPool": "rhaiis-cpt-pool"}
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}
    patch = SimpleNamespace(status={})

    _create_workload_and_transition(spec, "pool-job", [], patch, body, "h200", 1)

    assert patch.status["phase"] == "Pending"
    assert existing.call_args_list == [call("pool-job", "job-uid")] * 2


@pytest.mark.parametrize(
    ("existing_owner", "deleting", "phase"),
    [
        ("job-uid", False, "Pending"),
        ("previous-job-uid", False, "Failed"),
        ("previous-job-uid", True, None),
    ],
)
def test_primary_and_pool_check_workload_owner_after_create_conflict(
    pool_kueue, monkeypatch, existing_owner, deleting, phase
) -> None:
    monkeypatch.setattr(ctx, "kueue", pool_kueue)
    spec = {
        "cluster": "hera",
        "clusterPool": "rhaiis-cpt-pool",
        "exclusive": False,
    }
    previous = {"metadata": {"name": "pool-job", "uid": existing_owner}}
    _create_workload_and_transition(
        spec, "pool-job", [], SimpleNamespace(status={}), previous, "h200", 1
    )
    original = pool_kueue.get_workload("pool-job")
    if deleting:
        original["metadata"]["deletionTimestamp"] = "2025-01-01T00:00:00Z"
    create = Mock(side_effect=ApiException(status=409))
    monkeypatch.setattr(pool_kueue, "create_workload", create)
    body = {"metadata": {"name": "pool-job", "uid": "job-uid"}}
    patch = SimpleNamespace(status={})

    _create_workload_and_transition(spec, "pool-job", [], patch, body, "h200", 1)

    create.assert_called_once()
    assert pool_kueue.get_workload("pool-job") is original
    assert patch.status.get("phase") == phase
    if phase == "Failed":
        assert "different owner" in patch.status["message"]
    if deleting:
        assert not patch.status


def test_sample_cluster_queue_keeps_gpu_and_slot_quotas_per_flavor() -> None:
    import yaml

    config_path = Path(__file__).parents[1] / "config" / "kueue-cluster-config.yaml"
    documents = list(yaml.safe_load_all(config_path.read_text()))
    queue = next(doc for doc in documents if doc and doc.get("kind") == "ClusterQueue")

    resource_groups = queue["spec"]["resourceGroups"]
    assert len(resource_groups) == 1
    resource_group = resource_groups[0]
    assert "fournos/gpu-h200" in resource_group["coveredResources"]
    assert "fournos/cluster-slot" in resource_group["coveredResources"]
    h200_quotas = {
        flavor["name"]: next(
            resource["nominalQuota"]
            for resource in flavor["resources"]
            if resource["name"] == "fournos/gpu-h200"
        )
        for flavor in resource_group["flavors"]
        if any(
            resource["name"] == "fournos/gpu-h200" for resource in flavor["resources"]
        )
    }
    assert h200_quotas == {
        "cluster-1": 0,
        "cluster-2": 0,
        "cluster-3": 8,
        "cluster-4": 8,
    }
