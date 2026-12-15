from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.cluster.resources import ClusterError, managed_labels
from app.cluster.rollout import RolloutController, RolloutPolicy


def deployment(*, strategy=None, min_ready_seconds=None, progress_deadline_seconds=None,
               resource_version="5", labels=None, deleting=False):
    if labels is None:
        labels = managed_labels("demo")
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="demo", uid="dep-uid", labels=labels,
            resource_version=resource_version, deletion_timestamp="now" if deleting else None,
        ),
        spec=SimpleNamespace(
            strategy=strategy, min_ready_seconds=min_ready_seconds,
            progress_deadline_seconds=progress_deadline_seconds,
        ),
    )


def rolling(max_surge="25%", max_unavailable="25%"):
    return SimpleNamespace(
        type="RollingUpdate",
        rolling_update=SimpleNamespace(max_surge=max_surge, max_unavailable=max_unavailable),
    )


class RolloutPolicyTests(unittest.TestCase):
    def setUp(self):
        self.resources = SimpleNamespace(namespace="kubelab", apps=Mock())
        self.controller = RolloutController(self.resources)

    def test_policy_reads_defaults_and_normalizes_values(self):
        policy = self.controller.policy(deployment())
        self.assertEqual(
            (policy.max_surge, policy.max_unavailable, policy.min_ready_seconds,
             policy.progress_deadline_seconds, policy.strategy_type),
            ("25%", "25%", 0, 600, "RollingUpdate"),
        )

        policy = self.controller.policy(deployment(
            strategy=rolling(max_surge=1, max_unavailable="050%"),
            min_ready_seconds=5, progress_deadline_seconds=120,
        ))
        self.assertEqual(
            (policy.max_surge, policy.max_unavailable, policy.min_ready_seconds,
             policy.progress_deadline_seconds),
            (1, "50%", 5, 120),
        )

        recreate = self.controller.policy(deployment(
            strategy=SimpleNamespace(type="Recreate", rolling_update=None),
        ))
        self.assertEqual(recreate.strategy_type, "Recreate")
        self.assertEqual((recreate.max_surge, recreate.max_unavailable), ("25%", "25%"))

    def test_configure_policy_patches_only_strategy_fields_with_version(self):
        self.controller.configure_policy(deployment(), RolloutPolicy("1", "50%", 5, 120))
        args, kwargs = self.resources.apps.patch_namespaced_deployment.call_args
        self.assertEqual(args[:2], ("demo", "kubelab"))
        self.assertEqual(args[2], {
            "metadata": {"resourceVersion": "5"},
            "spec": {
                "strategy": {
                    "type": "RollingUpdate",
                    "rollingUpdate": {"maxSurge": 1, "maxUnavailable": "50%"},
                },
                "minReadySeconds": 5,
                "progressDeadlineSeconds": 120,
            },
        })
        self.assertEqual(kwargs["_content_type"], "application/strategic-merge-patch+json")

    def test_policy_validation_normalizes_and_rejects_invalid_values(self):
        policy = RolloutPolicy(" 002 ", "025%", 0, 600)
        self.assertEqual((policy.max_surge, policy.max_unavailable), (2, "25%"))

        invalid = [
            {"max_surge": -1},
            {"max_surge": True},
            {"max_surge": "101%"},
            {"max_surge": "abc"},
            {"max_surge": ""},
            {"max_surge": "25 %"},
            {"max_surge": 2_147_483_648},
            {"max_unavailable": -1},
            {"max_unavailable": "101%"},
            {"max_surge": 0, "max_unavailable": "0%"},
            {"max_surge": "0%", "max_unavailable": 0},
            {"min_ready_seconds": -1},
            {"min_ready_seconds": True},
            {"progress_deadline_seconds": 0},
            {"min_ready_seconds": 10, "progress_deadline_seconds": 10},
            {"progress_deadline_seconds": 2_147_483_648},
            {"strategy_type": ""},
        ]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(ClusterError) as raised:
                RolloutPolicy(**fields)
            self.assertEqual(raised.exception.status_code, 422)

    def test_configure_rejects_same_policy_non_rolling_and_unmanaged(self):
        current = deployment(
            strategy=rolling(max_surge=1, max_unavailable="50%"),
            min_ready_seconds=5, progress_deadline_seconds=120,
        )
        with self.assertRaisesRegex(ClusterError, "相同"):
            self.controller.configure_policy(current, RolloutPolicy("1", "50%", 5, 120))
        with self.assertRaises(ClusterError) as raised:
            self.controller.configure_policy(
                deployment(strategy=SimpleNamespace(type="Recreate", rolling_update=None)),
                RolloutPolicy("1", "50%", 5, 120),
            )
        self.assertEqual(raised.exception.status_code, 409)
        with self.assertRaises(ClusterError) as raised:
            self.controller.configure_policy(
                deployment(), RolloutPolicy("1", "50%", 5, 120, strategy_type="Recreate"),
            )
        self.assertEqual(raised.exception.status_code, 409)
        with self.assertRaisesRegex(ClusterError, "不归 KubeLab 管理"):
            self.controller.configure_policy(
                deployment(labels={"app.kubernetes.io/name": "demo"}),
                RolloutPolicy("1", "50%", 5, 120),
            )
        with self.assertRaisesRegex(ClusterError, "正在删除"):
            self.controller.configure_policy(
                deployment(deleting=True), RolloutPolicy("1", "50%", 5, 120),
            )
        self.resources.apps.patch_namespaced_deployment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
