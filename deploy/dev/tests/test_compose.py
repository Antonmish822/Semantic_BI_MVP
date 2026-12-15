"""Verify deployed service mounts using the rendered Compose configuration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[3]


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI is not installed")
class DeploymentComposeChecks(unittest.TestCase):
    def test_dashboard_release_store_is_shared_by_ontology_and_analytics(self):
        for profile in ("dev", "prod"):
            with self.subTest(profile=profile):
                environment = {
                    **os.environ,
                    "CRM_MONITOR_ENV_FILE": str(ROOT / ".env.example"),
                    "DEV_RELEASE_SHA": "a" * 40,
                    "PROD_RELEASE_SHA": "a" * 40,
                }
                result = subprocess.run(
                    ["docker", "compose", "--env-file", str(ROOT / ".env.example"),
                     "-f", str(ROOT / "compose.yaml"),
                     "-f", str(ROOT / "deploy" / profile / "compose.override.yaml"),
                     "config", "--format", "json"],
                    cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8",
                    check=True, timeout=30,
                )
                services = json.loads(result.stdout)["services"]
                mounts = {}
                for name in ("ontology-service", "analytics-service"):
                    volumes = services[name]["volumes"]
                    release_mounts = [volume for volume in volumes
                                      if volume["target"] == "/app/dashboard-releases"]
                    self.assertEqual(len(release_mounts), 1, f"{profile}: {name} has no release store")
                    mounts[name] = release_mounts[0]
                writer = mounts["ontology-service"]
                reader = mounts["analytics-service"]
                self.assertEqual(writer["type"], "volume")
                self.assertEqual(writer["source"], reader["source"])
                self.assertFalse(writer.get("read_only", False))
                self.assertTrue(reader["read_only"])
                self.assertTrue(any(volume["target"] == "/app/ontologies"
                                    for volume in services["ontology-service"]["volumes"]))


if __name__ == "__main__":
    unittest.main()
