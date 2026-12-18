from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes.client.exceptions import ApiException

from fournos.core.constants import CLUSTER_SLOT_RESOURCE, LABEL_EXCLUSIVE_CLUSTER, Phase
from fournos.core.kueue import CLUSTER_LABEL, ClusterPoolError, KueueClient
from fournos.handlers import lifecycle


@pytest.fixture
def ctx(monkeypatch):
    ctx = SimpleNamespace(kueue=Mock())
    ctx.kueue.list_flavors.return_value = {"primary", "backup"}
    ctx.kueue.update_workload_targets.return_value = True
    ctx.kueue.get_fallback_targets.return_value = ["backup"]
    ctx.kueue.get_workload_or_none.return_value = {
        "spec": {"queueName": "job-local"},
        "status": {
            "conditions": [
                {
                    "reason": "Pending",
                    "message": f"Insufficient {CLUSTER_SLOT_RESOURCE}",
                }
            ]
        },
    }
    monkeypatch.setattr(lifecycle, "ctx", ctx)
    monkeypatch.setattr(
        lifecycle, "_find_exclusive_locker", Mock(return_value="other-job")
    )
    return ctx


@pytest.fixture
def spec():
    return {
        "cluster": "primary",
        "clusterPool": "pool",
        "hardware": {"gpuType": "a100", "gpuCount": 1},
        "exclusive": False,
        "executionEngine": {"forge": {}},
    }


@pytest.fixture
def patch_obj():
    return SimpleNamespace(status={}, meta={}, spec={})


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"lockOnly": True}, "lockOnly jobs require a single cluster"),
        ({"clusterless": True}, "clusterless: true cannot be combined"),
    ],
)
def test_rejects_combined_target_for_lock_only_or_clusterless(
    ctx, spec, patch_obj, overrides, message
):
    lifecycle.on_create(spec | overrides, "job", "ns", {}, patch_obj, {})

    assert patch_obj.status["phase"] == Phase.FAILED
    assert message in patch_obj.status["message"]


def test_accepts_primary_with_pool_for_execution(ctx, spec, patch_obj):
    lifecycle.on_create(spec, "job", "ns", {}, patch_obj, {})

    assert patch_obj.status["phase"] == Phase.RESOLVING


def test_zero_quota_allows_only_pool_fallback(ctx, spec, patch_obj):
    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    workload = ctx.kueue.get_workload_or_none.return_value
    ctx.kueue.get_fallback_targets.assert_called_once_with(
        "job-local", "primary", "pool"
    )
    ctx.kueue.update_workload_targets.assert_called_once_with(
        workload, "primary", ["backup"]
    )
    assert patch_obj.status["conditions"][0]["reason"] == "PrimaryClusterUnavailable"
    ctx.kueue.delete_workload.assert_not_called()
    ctx.kueue.create_workload.assert_not_called()


def test_no_pool_means_hard_pin_at_zero_quota(ctx, spec, patch_obj):
    del spec["clusterPool"]
    ctx.kueue.get_fallback_targets.return_value = []

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    ctx.kueue.update_workload_targets.assert_not_called()
    assert "Waiting for cluster primary to reopen" in patch_obj.status["message"]


@pytest.mark.parametrize(
    "lookup", [None, ClusterPoolError("queue read failed"), ApiException(status=503)]
)
def test_no_confirmed_zero_quota_restores_primary_pin(ctx, spec, patch_obj, lookup):
    workload = ctx.kueue.get_workload_or_none.return_value
    workload["spec"]["podSets"] = [
        {"template": {"spec": {"affinity": KueueClient._pool_affinity(["backup"])}}}
    ]
    if lookup is None:
        ctx.kueue.get_fallback_targets.return_value = lookup
    else:
        ctx.kueue.get_fallback_targets.side_effect = lookup

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    ctx.kueue.update_workload_targets.assert_called_once_with(workload, "primary", [])
    assert "exclusively locked" in patch_obj.status["message"]


def test_zero_quota_with_no_eligible_backup_waits(ctx, spec, patch_obj):
    ctx.kueue.get_fallback_targets.return_value = []

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    assert "Waiting for admission in cluster pool pool" in patch_obj.status["message"]
    assert "phase" not in patch_obj.status
    assert ctx.kueue.update_workload_targets.call_args.args[2] == []
    ctx.kueue.delete_workload.assert_not_called()


def test_skips_placement_change_after_reservation(ctx, spec, patch_obj):
    ctx.kueue.get_workload_or_none.return_value["status"]["conditions"] = [
        {"type": "QuotaReserved", "status": "True"}
    ]

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    ctx.kueue.update_workload_targets.assert_not_called()
    ctx.kueue.get_fallback_targets.assert_not_called()


def test_reconciles_again_after_conflict(ctx, spec, patch_obj):
    ctx.kueue.update_workload_targets.side_effect = [False, True]

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})
    assert not patch_obj.status
    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    assert patch_obj.status["conditions"][0]["reason"] == "PrimaryClusterUnavailable"
    ctx.kueue.delete_workload.assert_not_called()


@pytest.mark.parametrize(
    ("placement", "assigned", "admitted"),
    [
        ({"nodeSelector": {CLUSTER_LABEL: "primary"}}, "primary", True),
        ({"nodeSelector": {CLUSTER_LABEL: "primary"}}, "backup", False),
        ({"affinity": KueueClient._pool_affinity(["backup"])}, "backup", True),
        ({"affinity": KueueClient._pool_affinity(["backup"])}, "outside", False),
    ],
)
def test_admission_checks_active_placement(
    ctx, spec, patch_obj, placement, assigned, admitted
):
    ctx.kueue.get_workload_or_none.return_value = {
        "spec": {"podSets": [{"template": {"spec": placement}}]},
        "status": {
            "conditions": [{"type": "Admitted", "status": "True"}],
            "admission": {
                "podSetAssignments": [
                    {
                        "flavors": {
                            CLUSTER_SLOT_RESOURCE: assigned,
                            "fournos/gpu-a100": assigned,
                        }
                    }
                ]
            },
        },
    }
    lifecycle.reconcile_pending(spec | {"exclusive": True}, "job", {}, patch_obj, {})

    if admitted:
        assert patch_obj.status["phase"] == Phase.ADMITTED
        assert patch_obj.status["cluster"] == assigned
        assert patch_obj.meta["labels"][LABEL_EXCLUSIVE_CLUSTER] == assigned
    else:
        assert patch_obj.status["phase"] == Phase.FAILED
        ctx.kueue.delete_workload.assert_called_once_with("job")
    ctx.kueue.update_workload_targets.assert_not_called()
    ctx.kueue.get_fallback_targets.assert_not_called()
