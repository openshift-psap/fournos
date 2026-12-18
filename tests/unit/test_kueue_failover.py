from copy import deepcopy
from unittest.mock import Mock

import pytest
from kubernetes.client.exceptions import ApiException

from fournos.core.constants import CLUSTER_SLOT_RESOURCE
from fournos.core.kueue import CLUSTER_LABEL, CLUSTER_POOL_LABEL, KueueClient
from fournos.settings import settings


@pytest.fixture
def api():
    api = Mock()
    api.get_namespaced_custom_object.return_value = {"spec": {"clusterQueue": "active"}}
    gpu = "fournos/gpu-a100"
    api.get_cluster_custom_object.return_value = {
        "spec": {
            "resourceGroups": [
                {
                    "coveredResources": [CLUSTER_SLOT_RESOURCE, gpu],
                    "flavors": [
                        {
                            "name": name,
                            "resources": [
                                {"name": CLUSTER_SLOT_RESOURCE, "nominalQuota": slots},
                                {"name": gpu, "nominalQuota": gpus},
                            ],
                        }
                        for name, slots, gpus in [
                            ("primary", "100", 8),
                            ("backup", "100", 8),
                            ("disabled", "0", 8),
                            ("wrong-hardware", "100", 0),
                            ("outside", "100", 8),
                        ]
                    ],
                }
            ]
        }
    }
    api.list_cluster_custom_object.return_value = {
        "items": [
            {
                "metadata": {"name": name, "labels": {CLUSTER_POOL_LABEL: "pool"}},
                "spec": {"nodeLabels": {CLUSTER_LABEL: name}},
            }
            for name in ("primary", "backup", "disabled", "wrong-hardware")
        ]
    }
    return api


@pytest.mark.parametrize(
    ("quota", "fallback_enabled"),
    [
        (100, False),
        ("100", False),
        ("1k", False),
        (None, False),
        ("invalid", False),
        ("0x", False),
        (0, True),
        ("0", True),
        ("0m", True),
    ],
)
def test_only_explicit_zero_primary_quota_enables_pool(api, quota, fallback_enabled):
    queue = api.get_cluster_custom_object.return_value
    queue["spec"]["resourceGroups"][0]["flavors"][0]["resources"][0]["nominalQuota"] = (
        quota
    )
    # Full occupancy is separate from configured quota.
    queue["status"] = {
        "flavorsReservation": [
            {
                "name": "primary",
                "resources": [{"name": CLUSTER_SLOT_RESOURCE, "total": "100"}],
            }
        ]
    }

    targets = KueueClient(api).get_fallback_targets("job-local", "primary", "pool")
    # Kueue filters alternatives by hardware and quota after retargeting.
    assert targets == (
        ["backup", "disabled", "wrong-hardware"] if fallback_enabled else None
    )

    api.get_namespaced_custom_object.assert_called_once_with(
        group="kueue.x-k8s.io",
        version="v1beta2",
        namespace=settings.workload_namespace,
        plural="localqueues",
        name="job-local",
    )
    api.get_cluster_custom_object.assert_called_once()
    if targets is None:
        api.list_cluster_custom_object.assert_not_called()
    else:
        assert api.list_cluster_custom_object.call_args.kwargs["label_selector"] == (
            f"{CLUSTER_POOL_LABEL}=pool"
        )


def test_zero_quota_with_only_primary_in_pool_has_no_fallback(api):
    queue = api.get_cluster_custom_object.return_value
    flavors = queue["spec"]["resourceGroups"][0]["flavors"]
    flavors[0]["resources"][0]["nominalQuota"] = "0"
    api.list_cluster_custom_object.return_value["items"] = (
        api.list_cluster_custom_object.return_value["items"][:1]
    )

    assert KueueClient(api).get_fallback_targets("job-local", "primary", "pool") == []


@pytest.fixture
def workload():
    return {
        "metadata": {"name": "job", "resourceVersion": "42"},
        "spec": {
            "podSets": [
                {
                    "template": {
                        "spec": {
                            "nodeSelector": {CLUSTER_LABEL: "primary"},
                            "containers": [
                                {
                                    "resources": {
                                        "requests": {
                                            "fournos/gpu-a100": "2",
                                            CLUSTER_SLOT_RESOURCE: "100",
                                        }
                                    }
                                }
                            ],
                        }
                    }
                }
            ]
        },
    }


def test_patch_uses_version_and_keeps_workload_requirements(workload):
    original = deepcopy(workload)
    api = Mock()
    kueue = KueueClient(api)

    assert kueue.update_workload_targets(workload, "primary", ["backup"])

    body = api.patch_namespaced_custom_object.call_args.kwargs["body"]
    assert body["metadata"] == {"resourceVersion": "42"}
    pod = body["spec"]["podSets"][0]["template"]["spec"]
    affinity = pod["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert affinity["nodeSelectorTerms"] == [
        {
            "matchExpressions": [
                {"key": CLUSTER_LABEL, "operator": "In", "values": ["backup"]}
            ]
        }
    ]
    assert "nodeSelector" not in pod
    assert (
        pod["containers"]
        == original["spec"]["podSets"][0]["template"]["spec"]["containers"]
    )
    assert workload == original

    assert kueue.update_workload_targets(
        workload | {"spec": body["spec"]}, "primary", []
    )
    assert (
        api.patch_namespaced_custom_object.call_args.kwargs["body"]["spec"]
        == original["spec"]
    )


def test_unchanged_target_skips_write(workload):
    api = Mock()

    assert KueueClient(api).update_workload_targets(workload, "primary", [])
    api.patch_namespaced_custom_object.assert_not_called()


def test_reservation_race_requests_retry(workload):
    api = Mock()
    api.patch_namespaced_custom_object.side_effect = ApiException(status=409)

    assert not KueueClient(api).update_workload_targets(workload, "primary", ["backup"])
    api.delete_namespaced_custom_object.assert_not_called()
