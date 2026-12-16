from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from kubernetes import client

from app.cluster.resources import ClusterError, managed_labels
from app.cluster.rollout import (
    CHANGE_CAUSE, REVISION_ANNOTATION, RESTARTED_AT, RolloutController,
)


def deployment(image="demo:v1", *, resource_version="5", generation=2, annotations=None,
               paused=False, status=None, containers=None):
    if containers is None:
        containers = [
            SimpleNamespace(name="http", image=image),
            SimpleNamespace(name="sidecar", image="sidecar:v1"),
        ]
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="demo", uid="dep-uid", labels=managed_labels("demo"),
            annotations=annotations if annotations is not None else {REVISION_ANNOTATION: "2"},
            resource_version=resource_version, generation=generation, deletion_timestamp=None,
        ),
        spec=SimpleNamespace(
            replicas=2, paused=paused,
            template=SimpleNamespace(spec=SimpleNamespace(containers=containers)),
        ),
        status=status,
    )


def ready_status(**changes):
    values = {
        "observed_generation": 2, "updated_replicas": 2, "ready_replicas": 2,
        "available_replicas": 2, "replicas": 2, "conditions": [],
    }
    values.update(changes)
    return SimpleNamespace(**values)


def template(image, *, cause=None):
    annotations = {CHANGE_CAUSE: cause} if cause else None
    return client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(labels=managed_labels("demo"), annotations=annotations),
        spec=client.V1PodSpec(containers=[client.V1Container(
            name="http", image=image,
            env=[client.V1EnvVar(name="MODE", value="demo")],
        )]),
    )


def replica_set(number, image, *, owner_uid="dep-uid", ready=0, desired=0, cause=None,
                pod_template=None, created_at=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=f"demo-{number}", uid=f"rs-{number}",
            annotations={REVISION_ANNOTATION: str(number)},
            owner_references=[SimpleNamespace(kind="Deployment", uid=owner_uid)],
            creation_timestamp=created_at,
        ),
        spec=SimpleNamespace(
            replicas=desired,
            template=pod_template if pod_template is not None else template(image, cause=cause),
        ),
        status=SimpleNamespace(ready_replicas=ready),
    )


class RolloutControllerTests(unittest.TestCase):
    def setUp(self):
        self.resources = SimpleNamespace(namespace="kubelab", apps=Mock())
        self.list_sets = self.resources.apps.list_namespaced_replica_set
        self.list_sets.return_value = SimpleNamespace(items=[])
        self.controller = RolloutController(self.resources)

    def test_status_lists_only_owned_revisions_newest_first(self):
        created = datetime(2026, 12, 15, 8, 30, tzinfo=timezone.utc)
        self.list_sets.return_value.items = [
            replica_set(1, "demo:v1", cause="初始版本", created_at=created),
            replica_set(2, "demo:v2", ready=2, desired=2, cause="更新镜像为 demo:v2"),
            replica_set(2, "foreign:v9", owner_uid="other-deployment"),
        ]
        state = self.controller.status(deployment(status=ready_status()))
        self.assertEqual(state.state, "已稳定")
        self.assertEqual(state.current_revision, 2)
        self.assertEqual([revision.number for revision in state.revisions], [2, 1])
        current, previous = state.revisions
        self.assertTrue(current.current)
        self.assertEqual(current.image, "demo:v2")
        self.assertEqual(current.change_cause, "更新镜像为 demo:v2")
        self.assertFalse(previous.current)
        self.assertEqual(previous.image, "demo:v1")
        self.assertEqual(previous.change_cause, "初始版本")
        self.assertIn("2026-12-15", previous.created_at)

    def test_status_reports_progress_failure_pause_and_sync_states(self):
        cases = [
            (ready_status(updated_replicas=1, ready_replicas=1, available_replicas=1, replicas=2),
             "滚动更新中"),
            (ready_status(ready_replicas=0, available_replicas=0), "等待 Pod 就绪"),
            (None, "等待控制器同步"),
            (ready_status(observed_generation=1), "等待控制器同步"),
            (ready_status(observed_generation=1, conditions=[
                SimpleNamespace(type="Progressing", status="False", message="previous generation failed"),
                SimpleNamespace(type="ReplicaFailure", status="True", message="previous replica error"),
            ]), "等待控制器同步"),
            (ready_status(conditions=[SimpleNamespace(type="Progressing", status="False",
                                                      message="progress deadline exceeded")]),
             "更新失败"),
            (ready_status(conditions=[SimpleNamespace(type="ReplicaFailure", status="True",
                                                      message="quota exceeded")]),
             "更新失败"),
        ]
        for status, expected in cases:
            with self.subTest(expected=expected, status=status):
                state = self.controller.status(deployment(status=status))
                self.assertEqual(state.state, expected)
                if expected in {"更新失败", "等待控制器同步"}:
                    self.assertTrue(state.hint)
        paused = self.controller.status(deployment(paused=True, status=ready_status()))
        self.assertEqual(paused.state, "已暂停")

    def test_update_image_patches_only_primary_container_with_version(self):
        self.controller.update_image(deployment(), "demo:v2")
        args, kwargs = self.resources.apps.patch_namespaced_deployment.call_args
        self.assertEqual(args[:2], ("demo", "kubelab"))
        patch = args[2]
        self.assertEqual(patch["metadata"]["resourceVersion"], "5")
        self.assertEqual(patch["spec"]["template"]["spec"]["containers"],
                         [{"name": "http", "image": "demo:v2"}])
        self.assertEqual(patch["spec"]["template"]["metadata"]["annotations"][CHANGE_CAUSE],
                         "更新镜像为 demo:v2")
        self.assertEqual(kwargs["_content_type"], "application/strategic-merge-patch+json")

        for image in ("", " demo:v2", "demo: v2"):
            with self.subTest(image=image), self.assertRaises(ClusterError) as raised:
                self.controller.update_image(deployment(), image)
            self.assertEqual(raised.exception.status_code, 422)
        with self.assertRaisesRegex(ClusterError, "相同"):
            self.controller.update_image(deployment("demo:v1"), "demo:v1")
        self.assertEqual(self.resources.apps.patch_namespaced_deployment.call_count, 1)

        with self.assertRaises(ClusterError) as raised:
            self.controller.update_image(deployment(containers=[]), "demo:v2")
        self.assertEqual(raised.exception.status_code, 409)

    def test_restart_only_changes_template_annotations(self):
        stamp = self.controller.restart(deployment())
        self.assertTrue(stamp)
        patch = self.resources.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(patch["metadata"]["resourceVersion"], "5")
        annotations = patch["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(annotations[RESTARTED_AT], stamp)
        self.assertEqual(annotations[CHANGE_CAUSE], "滚动重启")
        self.assertNotIn("spec", patch["spec"]["template"])

    def test_rollback_restores_owned_template_and_rejects_invalid_targets(self):
        old_template = template("demo:v1")
        self.list_sets.return_value.items = [
            replica_set(1, "demo:v1", pod_template=old_template, cause="初始版本"),
            replica_set(2, "demo:v2", ready=2, desired=2),
        ]
        self.controller.rollback(deployment(), 1)
        patch = self.resources.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(patch["metadata"]["resourceVersion"], "5")
        restored = patch["spec"]["template"]
        self.assertEqual(restored["spec"]["containers"][0]["image"], "demo:v1")
        self.assertEqual(restored["spec"]["containers"][0]["env"],
                         [{"name": "MODE", "value": "demo"}])
        self.assertEqual(restored["metadata"]["annotations"][CHANGE_CAUSE], "回滚到修订版本 1")
        self.assertEqual(
            self.resources.apps.patch_namespaced_deployment.call_args.kwargs["_content_type"],
            "application/strategic-merge-patch+json",
        )

        with self.assertRaises(ClusterError) as raised:
            self.controller.rollback(deployment(), 2)
        self.assertEqual(raised.exception.status_code, 409)
        with self.assertRaises(ClusterError) as raised:
            self.controller.rollback(deployment(), 9)
        self.assertEqual(raised.exception.status_code, 404)
        for invalid in (0, -1, True):
            with self.subTest(invalid=invalid), self.assertRaises(ClusterError) as raised:
                self.controller.rollback(deployment(), invalid)
            self.assertEqual(raised.exception.status_code, 422)

        empty_template = SimpleNamespace(
            metadata=SimpleNamespace(annotations=None),
            spec=SimpleNamespace(containers=[]),
        )
        self.list_sets.return_value.items = [
            replica_set(1, "demo:v1", pod_template=empty_template),
            replica_set(2, "demo:v2", ready=2, desired=2),
        ]
        with self.assertRaises(ClusterError) as raised:
            self.controller.rollback(deployment(), 1)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.resources.apps.patch_namespaced_deployment.call_count, 1)

    def test_rollback_ignores_revision_owned_by_another_deployment(self):
        self.list_sets.return_value.items = [
            replica_set(1, "demo:v1", owner_uid="other-deployment"),
            replica_set(2, "demo:v2", ready=2, desired=2),
        ]
        with self.assertRaises(ClusterError) as raised:
            self.controller.rollback(deployment(), 1)
        self.assertEqual(raised.exception.status_code, 404)
        self.resources.apps.patch_namespaced_deployment.assert_not_called()

    def test_mutations_refuse_unmanaged_deployment(self):
        foreign = deployment()
        foreign.metadata.labels = {"app.kubernetes.io/name": "demo"}
        for operation in (
            lambda: self.controller.update_image(foreign, "demo:v2"),
            lambda: self.controller.restart(foreign),
            lambda: self.controller.rollback(foreign, 1),
            lambda: self.controller.status(foreign),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(ClusterError, "不归 KubeLab 管理"):
                operation()


if __name__ == "__main__":
    unittest.main()
