import time

from fournos.core.kueue import KueueClient
from tests.conftest import create_job


def test_kueue_admits_the_same_workload_only_on_a_named_compatible_fallback(k8s):
    name = "test-fallback-placement"
    fallback_clusters = ["cluster-2", "cluster-4"]
    # Keep the operator's GC from removing the manually controlled Workload.
    job = create_job(
        k8s,
        name,
        {
            "shutdown": "Stop",
            "exclusive": False,
            "cluster": "cluster-3",
            "fallbackClusters": fallback_clusters,
        },
    )
    assert job["spec"]["fallbackClusters"] == fallback_clusters
    kueue = KueueClient(k8s)
    # cluster-3 has H200s only. Both cluster-1 and cluster-2 offer A100s, but
    # only cluster-2 is on the fallback list. cluster-4 also has only H200s.
    workload = kueue.create_workload(
        name=name, gpu_type="a100", gpu_count=1, exclusive=False, cluster="cluster-3"
    )
    uid = workload["metadata"]["uid"]

    deadline = time.monotonic() + 20
    while not kueue.update_workload_targets(workload, fallback_clusters):
        assert time.monotonic() < deadline, workload
        time.sleep(0.5)
        workload = kueue.get_workload(name)

    while not kueue.is_admitted(workload):
        assert time.monotonic() < deadline, workload
        time.sleep(0.5)
        workload = kueue.get_workload(name)

    assert workload["metadata"]["uid"] == uid
    assert kueue.get_assigned_flavor(workload) == "cluster-2"
