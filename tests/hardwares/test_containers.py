import pytest
from kubernetes import config
from kubernetes.client import CoreV1Api
from kubernetes.client import CustomObjectsApi
from kubernetes.client import V1Namespace
from kubernetes.client import V1NamespaceList
from kubernetes.client import V1ObjectMeta
from kubernetes.client import V1Pod
from kubernetes.client import V1PodList

from tracarbon import HardwareInfo
from tracarbon.hardwares.containers import Container
from tracarbon.hardwares.containers import Kubernetes
from tracarbon.hardwares.containers import Pod


@pytest.mark.parametrize(
    ("cpu_usage", "memory_usage", "expected_cpu", "expected_memory"),
    [
        ("1000000000n", "1048576Ki", 0.125, 0.125),
        ("1000000u", "1024Mi", 0.125, 0.125),
        ("1000m", "1Gi", 0.125, 0.125),
        ("1", "1073741824", 0.125, 0.125),
        ("0.5", "1G", 0.0625, 1000000000 / (8 * 1024**3)),
        ("1e0", "1073741824e0", 0.125, 0.125),
        ("0", "0", 0.0, 0.0),
        (0.25, 0.5, 0.25, 0.5),
        (1, 1, 1.0, 1.0),
    ],
)
def test_container_normalizes_kubernetes_quantities(mocker, cpu_usage, memory_usage, expected_cpu, expected_memory):
    mocker.patch.object(HardwareInfo, "get_number_of_cores", return_value=8)
    mocker.patch.object(HardwareInfo, "get_memory_total", return_value=8 * 1024**3)

    container = Container(name="worker", cpu_usage=cpu_usage, memory_usage=memory_usage)

    assert (container.cpu_usage, container.memory_usage) == pytest.approx((expected_cpu, expected_memory))


def test_get_pods_usage(mocker, monkeypatch, caplog):
    monkeypatch.delenv("NODE_NAME", raising=False)
    monkeypatch.delenv("TRACARBON_KUBERNETES_NODE_NAME", raising=False)
    return_value = {
        "kind": "PodMetricsList",
        "apiVersion": "metrics.k8s.io/v1beta1",
        "metadata": {},
        "items": [
            {
                "metadata": {
                    "name": "grafana-5745b58656-8q4q8",
                    "namespace": "default",
                    "creationTimestamp": "2023-01-09T08:01:49Z",
                    "labels": {
                        "app.kubernetes.io/instance": "grafana",
                        "app.kubernetes.io/name": "grafana",
                        "pod-template-hash": "5745b58656",
                    },
                },
                "timestamp": "2023-01-09T08:01:44Z",
                "window": "15s",
                "containers": [
                    {
                        "name": "grafana",
                        "usage": {"cpu": "1000m", "memory": "500Mi"},
                    }
                ],
            },
            {
                "metadata": {
                    "name": "shorty-5469f85799-n4k2x",
                    "namespace": "default",
                    "creationTimestamp": "2023-01-09T08:01:49Z",
                    "labels": {
                        "app.kubernetes.io/instance": "shorty",
                        "app.kubernetes.io/name": "shorty",
                        "pod-template-hash": "5469f85799",
                    },
                },
                "timestamp": "2023-01-09T08:01:31Z",
                "window": "18s",
                "containers": [{"name": "shorty", "usage": {"cpu": "380444n", "memory": "3304Ki"}}],
            },
            {
                "metadata": {
                    "name": "subnet-router",
                    "namespace": "default",
                    "creationTimestamp": "2023-01-09T08:01:49Z",
                    "labels": {"app": "tailscale"},
                },
                "timestamp": "2023-01-09T08:01:35Z",
                "window": "15s",
                "containers": [
                    {
                        "name": "tailscale",
                        "usage": {"cpu": "14016200n", "memory": "14912Ki"},
                    }
                ],
            },
        ],
    }
    number_of_cores = 2
    mocker.patch.object(HardwareInfo, "get_number_of_cores", return_value=number_of_cores)
    memory_total = 1000000000
    mocker.patch.object(HardwareInfo, "get_memory_total", return_value=memory_total)
    list_cluster_custom_object = mocker.patch.object(
        CustomObjectsApi, "list_cluster_custom_object", return_value=return_value
    )
    list_namespace = mocker.patch.object(CoreV1Api, "list_namespace")
    mocker.patch.object(config, "load_kube_config", return_value=None)
    pods_usage_expected = [
        Pod(
            name="grafana-5745b58656-8q4q8",
            namespace="default",
            containers=[Container(name="grafana", cpu_usage=0.5, memory_usage=0.524288)],
        ),
        Pod(
            name="shorty-5469f85799-n4k2x",
            namespace="default",
            containers=[Container(name="shorty", cpu_usage=0.000190222, memory_usage=0.003383296)],
        ),
        Pod(
            name="subnet-router",
            namespace="default",
            containers=[Container(name="tailscale", cpu_usage=0.0070081, memory_usage=0.015269888)],
        ),
    ]

    kubernetes = Kubernetes()
    pods_usage = list(kubernetes.get_pods_usage())

    assert pods_usage == pods_usage_expected
    list_cluster_custom_object.assert_called_once_with(group="metrics.k8s.io", version="v1beta1", plural="pods")
    list_namespace.assert_not_called()
    assert caplog.text.count("NODE_NAME is not set") == 1


def test_get_pods_usage_filters_by_node_name(mocker):
    return_value = {
        "kind": "PodMetricsList",
        "apiVersion": "metrics.k8s.io/v1beta1",
        "metadata": {},
        "items": [
            {
                "metadata": {
                    "name": "grafana-5745b58656-8q4q8",
                    "namespace": "default",
                },
                "timestamp": "2023-01-09T08:01:44Z",
                "window": "15s",
                "containers": [{"name": "grafana", "usage": {"cpu": "9559630n", "memory": "22244Ki"}}],
            },
            {
                "metadata": {
                    "name": "shorty-5469f85799-n4k2x",
                    "namespace": "default",
                },
                "timestamp": "2023-01-09T08:01:31Z",
                "window": "18s",
                "containers": [{"name": "shorty", "usage": {"cpu": "14016200n", "memory": "14912Ki"}}],
            },
        ],
    }
    number_of_cores = 2
    mocker.patch.object(HardwareInfo, "get_number_of_cores", return_value=number_of_cores)
    memory_total = 1000000000
    mocker.patch.object(HardwareInfo, "get_memory_total", return_value=memory_total)
    list_cluster_custom_object = mocker.patch.object(
        CustomObjectsApi, "list_cluster_custom_object", return_value=return_value
    )
    list_namespace = mocker.patch.object(CoreV1Api, "list_namespace")
    list_pod_for_all_namespaces = mocker.patch.object(
        CoreV1Api,
        "list_pod_for_all_namespaces",
        return_value=V1PodList(
            items=[
                V1Pod(metadata=V1ObjectMeta(name="grafana-5745b58656-8q4q8", namespace="default")),
                V1Pod(metadata=V1ObjectMeta(name="shorty-5469f85799-n4k2x", namespace="elsewhere")),
            ]
        ),
    )
    mocker.patch.object(config, "load_kube_config", return_value=None)

    kubernetes = Kubernetes(node_name="node-a")
    pods_usage = list(kubernetes.get_pods_usage())

    assert pods_usage == [
        Pod(
            name="grafana-5745b58656-8q4q8",
            namespace="default",
            containers=[Container(name="grafana", cpu_usage=0.004779815, memory_usage=0.022777856)],
        )
    ]
    list_pod_for_all_namespaces.assert_called_once_with(field_selector="spec.nodeName=node-a")
    list_cluster_custom_object.assert_called_once()
    list_namespace.assert_not_called()


def test_get_pods_usage_of_one_namespace_lists_only_that_namespace(mocker):
    mocker.patch.object(HardwareInfo, "get_number_of_cores", return_value=2)
    mocker.patch.object(HardwareInfo, "get_memory_total", return_value=1000000000)
    list_namespaced_custom_object = mocker.patch.object(
        CustomObjectsApi,
        "list_namespaced_custom_object",
        return_value={
            "items": [
                {
                    "metadata": {"name": "worker", "namespace": "default"},
                    "containers": [{"name": "app", "usage": {"cpu": "1000m", "memory": "500M"}}],
                }
            ]
        },
    )
    mocker.patch.object(
        CoreV1Api,
        "list_namespace",
        return_value=V1NamespaceList(items=[V1Namespace(metadata=V1ObjectMeta(name="default"))]),
    )
    list_namespaced_pod = mocker.patch.object(
        CoreV1Api,
        "list_namespaced_pod",
        return_value=V1PodList(items=[V1Pod(metadata=V1ObjectMeta(name="worker", namespace="default"))]),
    )
    mocker.patch.object(config, "load_kube_config", return_value=None)

    assert list(Kubernetes(node_name="node-a").get_pods_usage(namespace="default")) == [
        Pod(name="worker", namespace="default", containers=[Container(name="app", cpu_usage=0.5, memory_usage=0.5)])
    ]
    list_namespaced_pod.assert_called_once_with(namespace="default", field_selector="spec.nodeName=node-a")
    list_namespaced_custom_object.assert_called_once_with(
        group="metrics.k8s.io", version="v1beta1", namespace="default", plural="pods"
    )


def test_kubernetes_uses_node_name_from_env(mocker, monkeypatch, caplog):
    mocker.patch.object(config, "load_kube_config", return_value=None)
    monkeypatch.setenv("NODE_NAME", "node-a")
    monkeypatch.delenv("TRACARBON_KUBERNETES_NODE_NAME", raising=False)

    kubernetes = Kubernetes()

    assert kubernetes.node_name == "node-a"
    assert "NODE_NAME is not set" not in caplog.text


def test_kubernetes_leaves_the_host_application_on_its_own_cluster(mocker, tmp_path):
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text(
        """
        current-context: tracarbon
        contexts: [{name: tracarbon, context: {cluster: tracarbon, user: tracarbon}}]
        clusters: [{name: tracarbon, cluster: {server: "https://tracarbon"}}]
        users: [{name: tracarbon, user: {}}]
        """
    )
    mocker.patch("kubernetes.config.kube_config.KUBE_CONFIG_DEFAULT_LOCATION", str(kubeconfig))
    host_application_cluster = CoreV1Api().api_client.configuration.host

    kubernetes = Kubernetes()

    assert kubernetes.api.api_client.configuration.host == "https://tracarbon"
    assert kubernetes._core_api.api_client.configuration.host == "https://tracarbon"
    assert CoreV1Api().api_client.configuration.host == host_application_cluster
