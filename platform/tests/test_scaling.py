from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.cluster.resources import ClusterError, managed_labels
from app.cluster.scaling import MAX_REPLICAS, ScaleController


def deployment(replicas=2, *, resource_version="5", labels=None, deleting=False):
    if labels is None:
        labels = managed_labels("demo")
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="demo", uid="dep-uid", labels=labels,
            resource_version=resource_version, deletion_timestamp="now" if deleting else None,
        ),
        spec=SimpleNamespace(replicas=replicas),
        status=SimpleNamespace(replicas=2, ready_replicas=1, available_replicas=1),
    )


def hpa(name, target="demo", kind="Deployment"):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(scale_target_ref=SimpleNamespace(kind=kind, name=target)),
    )


class ScaleControllerTests(unittest.TestCase):
    def setUp(self):
        self.resources = SimpleNamespace(namespace="kubelab", apps=Mock(), autoscaling=Mock())
        self.list_hpas = self.resources.autoscaling.list_namespaced_horizontal_pod_autoscaler
        self.list_hpas.return_value = SimpleNamespace(items=[])
        self.controller = ScaleController(self.resources)

    def test_status_reports_replicas_and_hpa_hint(self):
        state = self.controller.status(deployment())
        self.assertEqual(
            (state.desired_replicas, state.current_replicas, state.ready_replicas,
             state.available_replicas, state.hpa_name, state.hint),
            (2, 2, 1, 1, None, None),
        )
        self.list_hpas.return_value.items = [
            hpa("other", target="another"),
            hpa("other-kind", kind="StatefulSet"),
            hpa("custom-hpa"),
        ]
        state = self.controller.status(deployment())
        self.assertEqual(state.hpa_name, "custom-hpa")
        self.assertIn("custom-hpa", state.hint)

        self.list_hpas.return_value.items = []
        self.assertEqual(self.controller.status(deployment(None)).desired_replicas, 1)

    def test_scale_patches_only_replicas_with_resource_version(self):
        self.controller.scale(deployment(), 3)
        args, kwargs = self.resources.apps.patch_namespaced_deployment.call_args
        self.assertEqual(args[:2], ("demo", "kubelab"))
        self.assertEqual(args[2], {"metadata": {"resourceVersion": "5"}, "spec": {"replicas": 3}})
        self.assertEqual(kwargs["_content_type"], "application/strategic-merge-patch+json")

    def test_scale_rejects_invalid_values_before_writing(self):
        for replicas in (0, -1, True, "3", MAX_REPLICAS + 1):
            with self.subTest(replicas=replicas), self.assertRaises(ClusterError) as raised:
                self.controller.scale(deployment(), replicas)
            self.assertEqual(raised.exception.status_code, 422)
        with self.assertRaisesRegex(ClusterError, "已是"):
            self.controller.scale(deployment(), 2)
        self.resources.apps.patch_namespaced_deployment.assert_not_called()

    def test_scale_rejects_hpa_managed_and_unmanaged_deployment(self):
        self.list_hpas.return_value.items = [hpa("custom-hpa")]
        with self.assertRaises(ClusterError) as raised:
            self.controller.scale(deployment(), 3)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("custom-hpa", str(raised.exception))

        self.list_hpas.return_value.items = []
        with self.assertRaisesRegex(ClusterError, "不归 KubeLab 管理"):
            self.controller.scale(deployment(labels={"app.kubernetes.io/name": "demo"}), 3)
        with self.assertRaisesRegex(ClusterError, "正在删除"):
            self.controller.scale(deployment(deleting=True), 3)
        self.resources.apps.patch_namespaced_deployment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
