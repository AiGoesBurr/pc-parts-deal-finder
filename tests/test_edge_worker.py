import shutil
import subprocess
from pathlib import Path

import pytest


def test_edge_cache_worker_passes_node_behavior_tests():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parent.parent
    test_file = root / "cloudflare" / "edge-cache-worker.test.mjs"
    result = subprocess.run(
        [node, "--test", str(test_file)],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
