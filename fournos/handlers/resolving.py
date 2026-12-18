"""Resolving handler — reconcile_resolving.

Covers the Resolving phase: launching a resolve Job that patches
the FournosJob spec with hardware and secretRefs, validating the results,
and creating the Kueue Workload to transition into Pending.
"""

from __future__ import annotations

import logging

from kubernetes import client

from fournos.core.constants import Phase
from fournos.core.kueue import ClusterPoolError, is_retryable_api_error
from fournos.core.labels import job_annotations, job_labels
from fournos.core.resolve import ResolveClient
from fournos.core.tekton import ANNOTATION_RESOLVE_IMAGE
from fournos.state import ctx

from .status import (
    COND_RESOLVED,
    COND_WORKLOAD_ADMITTED,
    owner_ref,
    set_condition,
    set_terminal_phase,
)

logger = logging.getLogger(__name__)


def _resolve_failed(patch, conditions, name, message, *, reason, cond_message=None):
    """Set phase=Failed with a Resolved=False condition."""
    set_terminal_phase(patch, Phase.FAILED, message)
    set_condition(
        patch,
        conditions,
        COND_RESOLVED,
        "False",
        reason,
        cond_message or message,
    )
    logger.error("Job %s: %s", name, message)


def _retry_pool_resolution(
    spec, conditions, patch, exc: client.exceptions.ApiException
) -> bool:
    """Keep a pool job in Resolving for the next reconcile."""
    if not spec.get("clusterPool") or not is_retryable_api_error(exc):
        return False
    message = "Waiting for the Kueue API. Fournos will retry."
    patch.status["message"] = message
    set_condition(
        patch, conditions, COND_RESOLVED, "False", "KueueUnavailable", message
    )
    return True


# ---------------------------------------------------------------------------
# Sub-steps
# ---------------------------------------------------------------------------


def _ensure_resolve_job(spec, name, conditions, patch, body):
    """Create the resolve Job if it doesn't exist yet.

    The resolve image is read from the ``fournos.dev/resolve-image``
    annotation on the Tekton Pipeline referenced by ``spec.pipeline``.

    Returns the existing Job dict, or None if the Job was just created
    (or a 409 race was hit) — the caller should return and wait for the
    next reconcile tick.  Returns ``False`` on fatal creation failure
    (patch already set to Failed).
    """
    job = ctx.resolve.get_job_or_none(name)
    if job is not None:
        return job

    pipeline_name = spec.get("pipeline", "fournos-full")
    try:
        pipeline = ctx.tekton.get_pipeline(pipeline_name)
    except client.exceptions.ApiException as exc:
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Failed to fetch Pipeline '{pipeline_name}': {exc.reason}",
            reason="PipelineNotFound",
        )
        return False

    annotations = pipeline.get("metadata", {}).get("annotations") or {}
    resolve_image = annotations.get(ANNOTATION_RESOLVE_IMAGE)
    if not resolve_image:
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Pipeline '{pipeline_name}' is missing the "
            f"'{ANNOTATION_RESOLVE_IMAGE}' annotation",
            reason="MissingResolveImage",
        )
        return False

    try:
        ctx.resolve.create_job(
            name=name,
            owner_ref=owner_ref(body),
            image=resolve_image,
            labels=job_labels(spec),
            annotations=job_annotations(spec),
        )
    except client.exceptions.ApiException as exc:
        if exc.status == 409:
            logger.info("Job %s: resolve Job already exists (409)", name)
            return None
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Failed to create resolve Job: {exc.reason}",
            reason="CreateFailed",
        )
        return False

    set_condition(
        patch,
        conditions,
        COND_RESOLVED,
        "False",
        "Resolving",
        "Resolve Job created, waiting for completion",
    )
    patch.status["message"] = "Resolving job requirements"
    logger.info("Job %s: created resolve Job", name)
    return None


def _check_job_finished(job, name, conditions, patch):
    """Check whether the resolve Job has finished.

    Returns ``True`` if the Job succeeded.  Returns ``None`` if still
    running.  Returns ``False`` and sets Failed on the patch if the
    Job failed.
    """
    job_status = ResolveClient.get_job_status(job)

    if job_status == "running":
        logger.info("Job %s: resolve Job still running", name)
        return None

    if job_status == "failed":
        message = ResolveClient.get_job_message(job) or "Resolve Job failed"
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Resolution failed: {message}",
            reason="Failed",
            cond_message=message,
        )
        return False

    return True


def _resolve_hardware(
    spec,
    name,
    conditions,
    patch,
) -> tuple[str | None, int | None]:
    """Determine and validate GPU requirements from the FournosJob spec.

    The resolve Job populates ``spec.hardware`` when absent. Pool-only GPU jobs
    have their GPU type checked against pool quota before Workload creation.
    Other GPU jobs are checked against the GPU types known to Kueue here.

    A GPU job admitted through Kueue must name a cluster or cluster pool.
    Jobs without GPU hardware need only cluster-slot resources when queued.

    Returns:
        (gpu_type, gpu_count): On success.  ``gpu_type`` is ``None``
            and ``gpu_count`` is ``0`` for exclusive-only jobs.
        (None, None): Resolution has stopped for this reconcile. The job status
            describes the validation failure or temporary Kueue error.
    """
    hardware = spec.get("hardware") or {}
    gpu_type = hardware.get("gpuType")
    gpu_count = hardware.get("gpuCount", 0)

    exclusive_lock = spec["exclusive"] and spec.get("cluster")

    if not gpu_type or not gpu_count:
        if spec.get("clusterPool"):
            return None, 0
        if not exclusive_lock:
            # Hardware is optional for non-exclusive jobs (including clusterless)
            logger.info(
                "Job %s: non-exclusive job without hardware — "
                "Workload will only request cluster-slot resources",
                name,
            )
            return None, 0

        logger.warning(
            "Job %s: exclusive cluster lock without hardware — "
            "Workload will only request cluster-slot resources "
            "(resolve Job may not have populated spec.hardware)",
            name,
        )
        return None, 0

    if not (spec.get("clusterless") or spec.get("cluster") or spec.get("clusterPool")):
        _resolve_failed(
            patch,
            conditions,
            name,
            "Jobs requesting GPUs through Kueue must set spec.cluster or spec.clusterPool",
            reason="MissingClusterTarget",
        )
        return None, None

    if spec.get("clusterPool") and not spec.get("cluster"):
        return gpu_type, gpu_count

    try:
        known_gpu_types = ctx.kueue.list_gpu_types()
    except client.exceptions.ApiException as exc:
        if _retry_pool_resolution(spec, conditions, patch, exc):
            return None, None
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Failed to list GPU types: {exc.reason}",
            reason="InvalidGPUType",
            cond_message=f"Kueue API error: {exc.reason}",
        )
        return None, None
    if not known_gpu_types:
        _resolve_failed(
            patch,
            conditions,
            name,
            "No GPU types configured",
            reason="InvalidGPUType",
            cond_message="No GPU types found in any ClusterQueue",
        )
        logger.error("Job %s: no GPU types found in any ClusterQueue", name)
        return None, None
    if gpu_type not in known_gpu_types:
        _resolve_failed(
            patch,
            conditions,
            name,
            f"GPU type '{gpu_type}' not available. "
            f"Valid types: {', '.join(sorted(known_gpu_types))}",
            reason="InvalidGPUType",
            cond_message=f"GPU type '{gpu_type}' not available",
        )
        return None, None

    return gpu_type, gpu_count


def _validate_secret_refs(spec, name, conditions, patch):
    """Validate secretRefs from the FournosJob spec against Vault secrets.

    Returns ``True`` on success (including when there are no secretRefs),
    or ``False`` if validation failed (patch already set to Failed).
    """
    secret_refs = spec.get("secretRefs") or []
    if not secret_refs:
        return True

    try:
        ctx.registry.resolve_secret_refs(secret_refs)
    except KeyError as exc:
        msg = str(exc).strip("'\"")
        _resolve_failed(
            patch,
            conditions,
            name,
            msg,
            reason="SecretRefNotFound",
        )
        return False

    return True


def _ensure_workload(spec, name, body, gpu_type, gpu_count) -> bool:
    owner = owner_ref(body)
    cluster = spec.get("cluster")
    pool = spec.get("clusterPool")
    pool_only = bool(pool) and not cluster

    # Creation may have succeeded before the Pending status patch was saved.
    # Reuse its placement even if pool membership or quota has since changed.
    if pool_only and ctx.kueue.get_owned_workload_or_none(name, owner["uid"]):
        return True

    try:
        ctx.kueue.create_workload(
            name=name,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            cluster=cluster,
            cluster_pool=pool,
            exclusive=spec["exclusive"],
            priority=spec.get("priority"),
            owner_ref=owner,
            labels=job_labels(spec),
            annotations=job_annotations(spec),
        )
    except ClusterPoolError:
        if not pool_only or not ctx.kueue.get_owned_workload_or_none(
            name, owner["uid"]
        ):
            raise
    except client.exceptions.ApiException as exc:
        if exc.status != 409:
            raise
        if pool:
            # Only resume this job's own Workload. If it is being deleted,
            # wait for the next reconcile to create a replacement.
            return ctx.kueue.get_owned_workload_or_none(name, owner["uid"]) is not None
    return True


def _create_workload_and_transition(
    spec, name, conditions, patch, body, gpu_type, gpu_count
):
    """Ensure the Kueue Workload exists before transitioning to Pending."""
    try:
        if not _ensure_workload(spec, name, body, gpu_type, gpu_count):
            return
    except ClusterPoolError as exc:
        _resolve_failed(patch, conditions, name, str(exc), reason="InvalidClusterPool")
        return
    except (ValueError, TypeError) as exc:
        message = str(exc)
        set_terminal_phase(patch, Phase.FAILED, message)
        set_condition(
            patch,
            conditions,
            COND_RESOLVED,
            "False",
            "InvalidPriority",
            message,
        )
        return
    except client.exceptions.ApiException as exc:
        if _retry_pool_resolution(spec, conditions, patch, exc):
            return
        _resolve_failed(
            patch,
            conditions,
            name,
            f"Failed to create Workload: {exc.reason}",
            reason="WorkloadFailed",
            cond_message=f"Workload creation failed: {exc.reason}",
        )
        return

    set_condition(
        patch,
        conditions,
        COND_RESOLVED,
        "True",
        "Resolved",
        "Resolution complete",
    )
    set_condition(
        patch,
        patch.status["conditions"],
        COND_WORKLOAD_ADMITTED,
        "False",
        "Pending",
        "Workload created, waiting for Kueue admission",
    )
    patch.status["phase"] = Phase.PENDING
    patch.status["message"] = "Workload created, waiting for Kueue admission"
    logger.info("Job %s: resolved, created Workload, phase=Pending", name)


# ---------------------------------------------------------------------------
# Top-level reconciler
# ---------------------------------------------------------------------------


def reconcile_resolving(spec, name, status, patch, body):
    conditions = list(status.get("conditions") or [])

    job = _ensure_resolve_job(spec, name, conditions, patch, body)
    if job is None or job is False:
        return

    if not _check_job_finished(job, name, conditions, patch):
        return

    gpu_type, gpu_count = _resolve_hardware(spec, name, conditions, patch)
    if gpu_count is None:
        return

    if not _validate_secret_refs(spec, name, conditions, patch):
        return

    clusterless = spec.get("clusterless", False)
    if clusterless:
        # Skip Kueue entirely for clusterless jobs - go directly to Admitted phase
        patch.status["phase"] = Phase.ADMITTED
        patch.status["cluster"] = "[clusterless]"
        patch.status["message"] = "Clusterless job ready for execution"
        set_condition(
            patch,
            conditions,
            COND_WORKLOAD_ADMITTED,
            "True",
            "ClusterlessAdmitted",
            "Clusterless job bypassed Kueue admission",
        )
        logger.info("Job %s: clusterless job bypassing Kueue, phase=Admitted", name)
    else:
        _create_workload_and_transition(
            spec, name, conditions, patch, body, gpu_type, gpu_count
        )
