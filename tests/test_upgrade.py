"""Offline checks for the standalone operator tool. No running Docker engine required."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts import upgrade as u

TAG = "v0.3.0-rc.4"


@pytest.mark.parametrize("tag", ["latest", "", "v0.3", "v0.3.0-rc.2", "v0.3.0/../main", TAG])
def test_reject_unapproved_targets_before_network(tag, monkeypatch):
    monkeypatch.setattr(u, "fetch", lambda url: pytest.fail("unexpected network request"))
    with pytest.raises(u.Stop):
        u.template(tag, False)


def test_check_release_metadata_and_pinned_template(monkeypatch):
    tag = "v0.3.0"
    meta = {"tag_name": tag, "draft": False, "prerelease": False}
    raw = u.FILE.read_bytes()

    def fetch(url):
        return json.dumps(meta).encode() if "api.github.com" in url else raw

    monkeypatch.setattr(u, "fetch", fetch)
    assert u.template(tag, False) == raw.decode()
    raw += b"# unexpected change"
    with pytest.raises(u.Stop, match="different template"):
        u.template(tag, False)
    meta["prerelease"] = True
    with pytest.raises(u.Stop, match="metadata"):
        u.template(tag, False)


def test_preserve_ports_and_reject_custom_template(monkeypatch):
    original = f'services:\n    image: {u.IMAGE}:latest\n      - "8000:8000"\n'
    monkeypatch.setattr(u, "OLD", hashlib.sha256(original.encode()).hexdigest())
    source = original.replace(":latest", "@sha256:" + "a" * 64).replace("8000:8000", "127.0.0.1:9000:8000")
    result = u.replacement(source, u.FILE.read_text(), True)
    assert b"127.0.0.1:9000:8000" in result
    assert u.replacement(result.decode(), u.FILE.read_text(), False) == result
    with pytest.raises(u.Stop, match="manual review"):
        u.replacement(source + "another_service: {}\n", u.FILE.read_text(), True)


def test_port_drift_aborts():
    cfg = {"ports": [{"target": 8000, "published": "9000"}]}
    container = {"HostConfig": {"PortBindings": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9000"}]}}}
    with pytest.raises(u.Stop, match="Port bindings"):
        u.check_bindings(u.API, cfg, container)
    cfg["ports"][0]["host_ip"] = "127.0.0.1"
    u.check_bindings(u.API, cfg, container)


@pytest.mark.parametrize(
    "extra", [b"", b"EV_ORCHESTRATOR_TAG=latest\r\n", b"export EV_ORCHESTRATOR_TAG='v0.2.3'"]
)
def test_pin_only_tag_and_preserve_private_file(tmp_path, extra):
    original = b"# local\r\nKEY='a b $#'\r\n"
    p = tmp_path / ".env"
    p.write_bytes(original + extra)
    p.chmod(0o600)
    updated = u.pin(p.read_bytes(), TAG)
    u.write_atomic(p, updated)
    assert p.read_bytes().startswith(original)
    assert p.stat().st_mode & 0o777 == 0o600
    assert updated.count(b"EV_ORCHESTRATOR_TAG=") == 1
    assert u.pin(updated, TAG) == updated
    with pytest.raises(u.Stop, match="Duplicate"):
        u.pin(updated + b"\nEV_ORCHESTRATOR_TAG=latest", TAG)


@pytest.mark.parametrize("phase", ["backup", "configuration", "startup"])
def test_failure_restarts_old_only_before_migration(monkeypatch, tmp_path, phase):
    monkeypatch.chdir(tmp_path)
    u.FILE.write_bytes(b"old compose")
    u.ENV.write_bytes(b"old environment")
    tool = u.Upgrade.__new__(u.Upgrade)
    tool.old = {s: {"Id": s} for s in u.OLD_APPS}
    tool.apps = u.OLD_APPS
    tool.originals = {u.ENV: u.ENV.read_bytes(), u.FILE: u.FILE.read_bytes()}
    tool.files = {u.ENV: b"new environment", u.FILE: b"new compose"}
    tool.tag, tool.db, tool.worker = TAG, "db", u.WORKER
    tool.before = {}
    tool.backup = Path("backup")
    actions = []

    def fail(at):
        if phase == at:
            raise u.Stop("injected failure")

    def compose(action, *args, **kwargs):
        actions.append(action)
        fail("configuration")
        return json.dumps({"services": {s: {"image": f"{u.IMAGE}:{TAG}"} for s in u.APPS}})

    def docker(action, *args, **kwargs):
        actions.append(action)
        return '[{"Id":"target"}]'

    monkeypatch.setattr(u, "docker", docker)
    monkeypatch.setattr(u, "pin_image", lambda _: "target")
    monkeypatch.setattr(u, "check_source", lambda *args: actions.append("preflight"))
    monkeypatch.setattr(u, "queues", lambda _: ["celery", "scheduler"])
    monkeypatch.setattr(u, "inventory", lambda _: {})
    monkeypatch.setattr(tool, "running", lambda: tool.old)
    monkeypatch.setattr(tool, "pause", lambda: actions.append("pause"))
    monkeypatch.setattr(tool, "save", lambda: fail("backup"))
    monkeypatch.setattr(tool, "compose", compose)
    monkeypatch.setattr(tool, "up", lambda *args: fail("startup"))
    with pytest.raises(u.Stop, match="injected"):
        tool.apply()
    assert actions.index("preflight") < actions.index("pause")
    if phase == "startup":
        assert actions[-1] == "stop" and "start" not in actions
        assert u.FILE.read_bytes() == tool.files[u.FILE]
    else:
        assert actions[-1] == "start"
        assert all(p.read_bytes() == content for p, content in tool.originals.items())


def test_new_template_requires_a_tag_and_rc3_can_upgrade():
    current = u.FILE.read_bytes()
    assert b":-latest" not in current
    assert b"EV_ORCHESTRATOR_TAG:?" in current
    previous = current.replace(b":?Set EV_ORCHESTRATOR_TAG to the approved release", b":-latest")
    assert u.replacement(previous.decode(), current.decode(), False) == current


def test_read_only_probe_runs_in_installed_api_and_rejects_drift(monkeypatch):
    def docker(*args, data, timeout):
        assert args == ("exec", "-i", "api", "python", "-B", "-")
        compile(data, "probe", "exec")
        assert b"SET TRANSACTION READ ONLY" in data
        assert b"inspect_source(True)" in data
        return '["missing pilot.policy_signals"]'

    monkeypatch.setattr(u, "docker", docker)
    with pytest.raises(u.Stop, match="missing pilot.policy_signals"):
        u.check_source("api", True)


def test_release_publishes_only_the_requested_tag():
    import yaml

    workflow = yaml.safe_load(Path(".github/workflows/publish-docker.yml").read_text())
    steps = workflow["jobs"]["build-and-push"]["steps"]
    meta = next(step["with"] for step in steps if step.get("id") == "meta")
    assert meta["flavor"] == "latest=false"
    assert meta["tags"].strip() == "type=raw,value=${{ github.event.release.tag_name }}"
    assert steps[-1]["with"]["tags"] == "${{ steps.meta.outputs.tags }}"
