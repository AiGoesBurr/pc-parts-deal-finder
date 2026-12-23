from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_all_workflows_are_valid_yaml():
    paths = sorted(WORKFLOWS.glob("*.yml"))
    assert paths
    for path in paths:
        assert isinstance(
            yaml.safe_load(path.read_text(encoding="utf-8")), dict
        ), path.name


def test_scrape_workflow_serializes_publish_runs():
    workflow = _workflow("scrape.yml")
    assert workflow["concurrency"] == {
        "group": "scrape",
        "cancel-in-progress": False,
    }


def test_observability_issue_is_only_closed_when_verified():
    text = (WORKFLOWS / "observability.yml").read_text(encoding="utf-8")
    assert "set_verified(False)" in text
    assert "set_verified(True)" in text
    close_step = _workflow("observability.yml")["jobs"]["latency"]["steps"][-1]
    assert close_step["name"] == "Close resolved observability issue"
    condition = close_step["if"]
    assert "success()" in condition
    assert "steps.check.outputs.verified == 'true'" in condition


def test_dast_no_longer_defaults_to_the_suspended_render_origin():
    security = (WORKFLOWS / "security.yml").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "dast_smoke.py").read_text(encoding="utf-8")
    assert "pc-parts-an-deals.onrender.com" not in security
    assert "pc-parts-an-deals.onrender.com" not in script
    assert "ORIGIN_URL is not configured" in script
