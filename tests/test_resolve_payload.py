import pytest

from fournos.core.constants import ANNOTATION_ORIGINAL_OWNER
from fournos.core.resolve import ResolveClient


@pytest.fixture(autouse=True)
def _clean_around_test():
    """Override the integration cleanup fixture; this test uses only a fake client."""


class FakeBatchClient:
    def __init__(self):
        self.body = None

    def create_namespaced_job(self, *, namespace, body):
        self.body = body

        class _Result:
            def to_dict(self):
                return body

        return _Result()


OWNER_REF = {
    "apiVersion": "fournos.dev/v1",
    "kind": "FournosJob",
    "name": "my-job",
    "uid": "abc-123",
}


def test_annotations_propagated_to_both_metadata_locations(monkeypatch):
    annotations = {ANNOTATION_ORIGINAL_OWNER: "fournos-dashboard/scheduler"}
    api = FakeBatchClient()
    rc = ResolveClient(api)

    monkeypatch.setattr(
        "fournos.core.resolve._RESOLVE_JOB_TEMPLATE",
        _minimal_template(),
    )

    rc.create_job(
        name="my-job",
        owner_ref=OWNER_REF,
        image="registry/resolve:latest",
        annotations=annotations,
    )

    job_meta = api.body["metadata"]
    pod_meta = api.body["spec"]["template"]["metadata"]

    assert job_meta["annotations"] == annotations
    assert pod_meta["annotations"] == annotations


def test_empty_annotations_omitted_from_both_metadata_locations(monkeypatch):
    api = FakeBatchClient()
    rc = ResolveClient(api)

    monkeypatch.setattr(
        "fournos.core.resolve._RESOLVE_JOB_TEMPLATE",
        _minimal_template(),
    )

    rc.create_job(
        name="my-job",
        owner_ref=OWNER_REF,
        image="registry/resolve:latest",
        annotations={},
    )

    job_meta = api.body["metadata"]
    pod_meta = api.body["spec"]["template"]["metadata"]

    assert "annotations" not in job_meta
    assert "annotations" not in pod_meta


def test_none_annotations_omitted_from_both_metadata_locations(monkeypatch):
    api = FakeBatchClient()
    rc = ResolveClient(api)

    monkeypatch.setattr(
        "fournos.core.resolve._RESOLVE_JOB_TEMPLATE",
        _minimal_template(),
    )

    rc.create_job(
        name="my-job",
        owner_ref=OWNER_REF,
        image="registry/resolve:latest",
    )

    job_meta = api.body["metadata"]
    pod_meta = api.body["spec"]["template"]["metadata"]

    assert "annotations" not in job_meta
    assert "annotations" not in pod_meta


def _minimal_template():
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "spec": {
            "backoffLimit": 0,
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "resolve",
                            "env": [
                                {"name": "FJOB_NAME"},
                                {"name": "FOURNOS_WORKLOAD_NAMESPACE"},
                            ],
                        }
                    ],
                }
            },
        },
    }
