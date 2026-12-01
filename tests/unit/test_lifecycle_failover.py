from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fournos.core.constants import CLUSTER_SLOT_RESOURCE, LABEL_EXCLUSIVE_CLUSTER, Phase
from fournos.handlers import lifecycle


@pytest.fixture
def ctx(monkeypatch):
    ctx = SimpleNamespace(kueue=Mock(), registry=Mock())
    ctx.kueue.list_flavors.return_value = {"primary", "backup", "backup-2"}
    ctx.kueue.update_workload_targets.return_value = True
    ctx.kueue.get_workload_or_none.return_value = {
        "status": {
            "conditions": [
                {
                    "reason": "Pending",
                    "message": f"Insufficient {CLUSTER_SLOT_RESOURCE}",
                }
            ]
        }
    }
    ctx.registry.is_unreachable.return_value = True
    monkeypatch.setattr(lifecycle, "ctx", ctx)
    monkeypatch.setattr(
        lifecycle, "_find_exclusive_locker", Mock(return_value="other-job")
    )
    return ctx


@pytest.fixture
def spec():
    return {
        "cluster": "primary",
        "exclusive": False,
        "executionEngine": {"forge": {}},
        "fallbackClusters": ["backup", "backup-2"],
    }


@pytest.fixture
def patch_obj():
    return SimpleNamespace(status={}, meta={}, spec={})


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"cluster": None}, "fallbackClusters requires a cluster"),
        ({"lockOnly": True}, "fallbackClusters requires a cluster"),
        ({"clusterless": True}, "fallbackClusters requires a cluster"),
        ({"fallbackClusters": ["primary"]}, "must exclude the primary"),
        ({"fallbackClusters": ["missing"]}, "Fallback clusters not found: missing"),
    ],
)
def test_rejects_invalid_fallback_configuration(
    ctx, spec, patch_obj, overrides, message
):
    lifecycle.on_create(spec | overrides, "job", "ns", {}, patch_obj, {})

    assert patch_obj.status["phase"] == Phase.FAILED
    assert message in patch_obj.status["message"]


def test_accepts_named_alternatives(ctx, spec, patch_obj):
    lifecycle.on_create(spec, "job", "ns", {}, patch_obj, {})

    assert patch_obj.status["phase"] == Phase.RESOLVING


def test_uses_only_named_alternatives_on_outage(ctx, spec, patch_obj):
    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    ctx.kueue.update_workload_targets.assert_called_once_with(
        ctx.kueue.get_workload_or_none.return_value, ["backup", "backup-2"]
    )
    assert patch_obj.status["conditions"][0]["reason"] == "ClusterUnreachable"
    ctx.kueue.delete_workload.assert_not_called()
    ctx.kueue.create_workload.assert_not_called()


def test_omitted_fallbacks_keep_the_pin_during_an_outage(ctx, spec, patch_obj):
    del spec["fallbackClusters"]

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    assert ctx.kueue.update_workload_targets.call_args.args[1] == ["primary"]
    assert patch_obj.status["message"] == "Waiting for cluster primary to recover"


def test_reachable_primary_stays_pinned_even_with_slot_contention(ctx, spec, patch_obj):
    ctx.registry.is_unreachable.return_value = False

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    assert ctx.kueue.update_workload_targets.call_args.args[1] == ["primary"]
    assert "exclusively locked" in patch_obj.status["message"]


def test_skips_placement_change_after_reservation(ctx, spec, patch_obj):
    ctx.kueue.get_workload_or_none.return_value["status"]["conditions"] = [
        {"type": "QuotaReserved", "status": "True"}
    ]

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    ctx.kueue.update_workload_targets.assert_not_called()
    ctx.registry.is_unreachable.assert_not_called()


def test_reconciles_again_after_conflict(ctx, spec, patch_obj):
    ctx.kueue.update_workload_targets.side_effect = [False, True]

    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})
    assert not patch_obj.status
    lifecycle.reconcile_pending(spec, "job", {}, patch_obj, {})

    assert patch_obj.status["conditions"][0]["reason"] == "ClusterUnreachable"
    ctx.kueue.delete_workload.assert_not_called()


@pytest.mark.parametrize("assigned", ["backup", "outside"])
def test_only_authorized_admissions_can_start(ctx, spec, patch_obj, assigned):
    ctx.kueue.get_workload_or_none.return_value = {
        "status": {
            "conditions": [{"type": "Admitted", "status": "True"}],
            "admission": {
                "podSetAssignments": [{"flavors": {CLUSTER_SLOT_RESOURCE: assigned}}]
            },
        }
    }
    lifecycle.reconcile_pending(spec | {"exclusive": True}, "job", {}, patch_obj, {})

    if assigned == "backup":
        assert patch_obj.status["phase"] == Phase.ADMITTED
        assert patch_obj.status["cluster"] == assigned
        assert patch_obj.meta["labels"][LABEL_EXCLUSIVE_CLUSTER] == assigned
    else:
        assert patch_obj.status["phase"] == Phase.FAILED
        ctx.kueue.delete_workload.assert_called_once_with("job")
    ctx.kueue.update_workload_targets.assert_not_called()
