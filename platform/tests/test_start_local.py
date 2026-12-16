from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import Mock, patch


START = Path(__file__).resolve().parents[2] / "scripts" / "start-local.py"


class StartLocalTests(unittest.TestCase):
    def setUp(self):
        self.start = runpy.run_path(str(START))["start"]
        self.calls = []

    def test_monitoring_failure_keeps_core_startup_and_passes_diagnostic(self):
        def run(command, **options):
            self.calls.append((command, options))
            if "--deploy-only" in command:
                raise subprocess.CalledProcessError(1, command, stderr="Grafana 未就绪")

        with patch.dict(self.start.__globals__, run=run, configure_metrics=lambda _: None), \
                patch.object(Path, "is_file", return_value=True):
            self.start("demo", 8000, None, False)
            command, options = self.calls[-1]
            self.assertIn("uvicorn", command)
            self.assertEqual(options["env"]["KUBELAB_OBSERVABILITY_STARTUP_ERROR"], "Grafana 未就绪")

    def test_core_failure_stops_before_observability_and_uvicorn(self):
        failure = subprocess.CalledProcessError(1, ["minikube", "start"])
        run = Mock(side_effect=failure)
        with patch.dict(self.start.__globals__, run=run):
            with self.assertRaises(subprocess.CalledProcessError):
                self.start("demo", 8000, None, False)
        run.assert_called_once()
