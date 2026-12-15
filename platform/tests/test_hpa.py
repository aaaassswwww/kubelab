from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from app.automation.hpa import HpaConfig, HpaController
from app.cluster.resources import ClusterError, managed_labels


class HpaControllerTests(unittest.TestCase):
    def setUp(self):
        self.deployment = client.V1Deployment(
            metadata=client.V1ObjectMeta(
                name="demo", uid="deployment-uid", resource_version="5", labels=managed_labels("demo"),
            ),
            spec=client.V1DeploymentSpec(
                selector=client.V1LabelSelector(match_labels={"app": "demo"}),
                template=client.V1PodTemplateSpec(spec=client.V1PodSpec(containers=[
                    client.V1Container(name="web", resources=client.V1ResourceRequirements(
                        requests={"memory": "64Mi"}, limits={"cpu": "60m"},
                    )),
                    client.V1Container(name="logger", resources=client.V1ResourceRequirements(
                        requests={"cpu": "25m"},
                    )),
                ])),
            ),
        )
        self.resources = SimpleNamespace(namespace="kubelab", apps=Mock(), autoscaling=Mock(), metrics=Mock())
        self.list_hpas = self.resources.autoscaling.list_namespaced_horizontal_pod_autoscaler
        self.list_hpas.return_value = SimpleNamespace(items=[])
        self.controller = HpaController(self.resources)

    def test_enable_fills_only_missing_cpu_and_respects_a_lower_limit(self):
        self.assertFalse(self.controller.status(self.deployment).enabled)
        self.assertTrue(self.controller.configure(self.deployment, HpaConfig()))
        patch = self.resources.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(patch["metadata"]["resourceVersion"], "5")
        self.assertEqual(patch["spec"]["template"]["spec"]["containers"], [
            {"name": "web", "resources": {"requests": {"cpu": "60m"}}},
        ])
        create = self.resources.autoscaling.create_namespaced_horizontal_pod_autoscaler.call_args.args[1]
        self.assertEqual(create["apiVersion"], "autoscaling/v2")
        self.assertEqual(create["metadata"]["ownerReferences"][0]["uid"], "deployment-uid")
        self.assertEqual(create["spec"]["metrics"][0]["resource"]["target"]["averageUtilization"], 50)

    def test_update_uses_existing_version_and_reports_controller_conditions(self):
        autoscaler = SimpleNamespace(
            metadata=client.V1ObjectMeta(name="demo", resource_version="7", labels=managed_labels("demo")),
            spec=SimpleNamespace(
                scale_target_ref=client.V2CrossVersionObjectReference(api_version="apps/v1", kind="Deployment", name="demo"),
                min_replicas=1, max_replicas=4,
                metrics=[client.V2MetricSpec(type="Resource", resource=client.V2ResourceMetricSource(
                    name="cpu", target=client.V2MetricTarget(type="Utilization", average_utilization=50),
                ))],
            ),
            status=client.V2HorizontalPodAutoscalerStatus(
                desired_replicas=1, current_replicas=1,
                conditions=[client.V2HorizontalPodAutoscalerCondition(type="ScalingActive", status="False")],
                current_metrics=[client.V2MetricStatus(type="Resource", resource=client.V2ResourceMetricStatus(
                    name="cpu", current=client.V2MetricValueStatus(average_utilization=331, average_value="331m"),
                ))],
            ),
        )
        self.list_hpas.return_value.items = [autoscaler]
        self.resources.metrics.list_namespaced_custom_object.side_effect = ApiException(status=503)
        inactive = self.controller.status(self.deployment)
        self.assertEqual(inactive.state, "暂未生效")
        self.assertIsNone(inactive.cpu_utilization)
        self.assertIsNone(inactive.cpu_average_millicores)
        self.assertIn("metrics-server", self.controller.metrics_warning())

        for able_reason, limit_reason, expected in (
            ("ScaleDownStabilized", "TooManyReplicas", "等待缩容"),
            ("ReadyForNewScale", "TooManyReplicas", "扩容受副本上限限制"),
            ("ReadyForNewScale", "TooFewReplicas", "缩容受副本下限限制"),
        ):
            with self.subTest(able_reason=able_reason, limit_reason=limit_reason):
                autoscaler.status.conditions = [
                    client.V2HorizontalPodAutoscalerCondition(type="AbleToScale", status="True", reason=able_reason),
                    client.V2HorizontalPodAutoscalerCondition(type="ScalingActive", status="True"),
                    client.V2HorizontalPodAutoscalerCondition(type="ScalingLimited", status="True", reason=limit_reason),
                ]
                state = self.controller.status(self.deployment)
                self.assertEqual(state.state, expected)
                self.assertEqual(state.cpu_utilization, 331)
                self.assertEqual(state.cpu_average_millicores, 331)

        self.assertFalse(self.controller.configure(self.deployment, HpaConfig(), keep_existing=True))
        self.resources.autoscaling.patch_namespaced_horizontal_pod_autoscaler.assert_not_called()
        self.resources.apps.patch_namespaced_deployment.assert_not_called()

        self.assertFalse(self.controller.configure(self.deployment, HpaConfig(2, 5, 120)))
        patch = self.resources.autoscaling.patch_namespaced_horizontal_pod_autoscaler.call_args.args[2]
        self.assertEqual(patch["metadata"]["resourceVersion"], "7")
        self.assertEqual(patch["spec"]["minReplicas"], 2)
        self.assertEqual(patch["spec"]["maxReplicas"], 5)
        self.assertEqual(patch["spec"]["metrics"][0]["resource"]["target"]["averageUtilization"], 120)
        self.resources.autoscaling.create_namespaced_horizontal_pod_autoscaler.assert_not_called()

    def test_rejects_another_autoscaler_targeting_this_app(self):
        self.list_hpas.return_value.items = [SimpleNamespace(
            metadata=client.V1ObjectMeta(name="manual-hpa"),
            spec=SimpleNamespace(scale_target_ref=client.V2CrossVersionObjectReference(
                api_version="apps/v1", kind="Deployment", name="demo",
            )),
        )]
        with self.assertRaisesRegex(ClusterError, "manual-hpa"):
            self.controller.configure(self.deployment, HpaConfig())
        self.resources.apps.patch_namespaced_deployment.assert_not_called()

    def test_rejects_inverted_replica_bounds(self):
        with self.assertRaises(ClusterError):
            HpaConfig(4, 2, 50)
