from copy import deepcopy
from unittest.mock import Mock

import pytest
from kubernetes.client.exceptions import ApiException

from fournos.core.clusters import ClusterRegistry
from fournos.core.constants import LABEL_CLUSTER
from fournos.core.kueue import KueueClient
from fournos.settings import settings


@pytest.mark.parametrize(
    "status", [{}, {"kubeconfigStatus": "Valid"}, {"kubeconfigStatus": "Unreachable"}]
)
def test_cluster_health_comes_from_hearth(status):
    api = Mock()
    api.get_namespaced_custom_object.return_value = {"status": status}

    assert ClusterRegistry(Mock(), api).is_unreachable("primary") == (
        status.get("kubeconfigStatus") == "Unreachable"
    )
    api.get_namespaced_custom_object.assert_called_once_with(
        group="fournos.dev",
        version="v1",
        namespace=settings.hearth_namespace,
        plural="fournosclusters",
        name="primary",
    )


@pytest.mark.parametrize("status", [403, 404])
def test_missing_health_does_not_authorize_fallback(status):
    api = Mock()
    api.get_namespaced_custom_object.side_effect = ApiException(status=status)

    assert not ClusterRegistry(Mock(), api).is_unreachable("primary")


@pytest.fixture
def workload():
    return {
        "metadata": {"name": "job", "resourceVersion": "42"},
        "spec": {
            "podSets": [
                {
                    "template": {
                        "spec": {
                            "nodeSelector": {LABEL_CLUSTER: "primary"},
                            "containers": [
                                {"resources": {"requests": {"fournos/gpu-a100": "2"}}}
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

    assert KueueClient(api).update_workload_targets(workload, ["backup", "backup-2"])

    body = api.patch_namespaced_custom_object.call_args.kwargs["body"]
    assert body["metadata"] == {"resourceVersion": "42"}
    placement = body["spec"]["podSets"][0]["template"]["spec"]
    affinity = placement["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert affinity["nodeSelectorTerms"] == [
        {
            "matchExpressions": [
                {
                    "key": LABEL_CLUSTER,
                    "operator": "In",
                    "values": ["backup", "backup-2"],
                }
            ]
        }
    ]
    assert "nodeSelector" not in placement
    assert (
        placement["containers"]
        == original["spec"]["podSets"][0]["template"]["spec"]["containers"]
    )
    assert workload == original

    fallback_workload = workload | {"spec": body["spec"]}
    assert KueueClient(api).update_workload_targets(fallback_workload, ["primary"])
    assert (
        api.patch_namespaced_custom_object.call_args.kwargs["body"]["spec"]
        == original["spec"]
    )


def test_unchanged_target_skips_write(workload):
    api = Mock()

    assert KueueClient(api).update_workload_targets(workload, ["primary"])
    api.patch_namespaced_custom_object.assert_not_called()


def test_reservation_race_requests_retry(workload):
    api = Mock()
    api.patch_namespaced_custom_object.side_effect = ApiException(status=409)

    assert not KueueClient(api).update_workload_targets(workload, ["backup"])
    api.delete_namespaced_custom_object.assert_not_called()
