import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_converter_compose_restart_policy():
    if shutil.which("docker") is None:
        pytest.skip("Docker Compose is not installed")
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(Path(__file__).resolve().parents[1] / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    service = json.loads(result.stdout)["services"]["converter"]
    assert service["restart"] == "unless-stopped"
    assert service["network_mode"] == "none"
