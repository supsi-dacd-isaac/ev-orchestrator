"""Offline checks for the standalone operator tool. No running Docker engine required."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from scripts import upgrade as u

TAG = "v0.3.0-rc.4"


@pytest.mark.parametrize("tag", ["", "v0.3", "v0.3.0-rc.2", "v0.3.0/../main", TAG])
def test_reject_unapproved_targets_before_network(tag, monkeypatch):
    monkeypatch.setattr(u, "fetch", lambda url: pytest.fail("unexpected network request"))
    with pytest.raises(u.Stop):
        u.resolve_tag(tag, False)


def test_check_release_metadata_and_pinned_template(monkeypatch):
    tag = "v0.3.0"
    meta = {"tag_name": tag, "draft": False, "prerelease": False}
    raw = u.FILE.read_bytes()

    def fetch(url):
        return json.dumps(meta).encode() if "api.github.com" in url else raw

    monkeypatch.setattr(u, "fetch", fetch)
    assert u.resolve_tag(tag, False) == tag
    assert u.template(tag) == raw.decode()
    raw += b"# unexpected change"
    with pytest.raises(u.Stop, match="different template"):
        u.template(tag)
    meta["prerelease"] = True
    with pytest.raises(u.Stop, match="metadata"):
        u.resolve_tag(tag, False)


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


@pytest.mark.parametrize(
    "response",
    [
        b"not JSON",
        b"null",
        b"{}",
        b'{"tag_name":"v0.3.0","prerelease":false}',
        b'{"tag_name":"v0.3.0","draft":true,"prerelease":false}',
        b'{"tag_name":"v0.3.0","draft":false,"prerelease":true}',
        b'{"tag_name":"v0.3.0-rc.4","draft":false,"prerelease":false}',
        b'{"tag_name":"latest","draft":false,"prerelease":false}',
        b'{"tag_name":"v0.3.0/../main","draft":false,"prerelease":false}',
    ],
)
def test_latest_rejects_invalid_release_even_with_allow_rc(monkeypatch, response):
    monkeypatch.setattr(u, "fetch", lambda url: response)
    with pytest.raises(u.Stop):
        u.resolve_tag("latest", True)


def test_exact_candidate_still_requires_matching_tag(monkeypatch):
    def fetch(url):
        assert "/releases/tags/" in url
        return json.dumps({"tag_name": TAG, "draft": False, "prerelease": True}).encode()

    monkeypatch.setattr(u, "fetch", fetch)
    assert u.resolve_tag(TAG, True) == TAG
    with pytest.raises(u.Stop, match="metadata"):
        u.resolve_tag("v0.3.0-rc.5", True)


def test_never_pin_a_symbolic_tag():
    with pytest.raises(u.Stop):
        u.pin(b"", "latest")


@pytest.fixture
def installation(tmp_path, monkeypatch):
    """Exercise the real CLI, version checks and file preparation without a Docker daemon."""
    template = u.FILE.read_bytes()
    monkeypatch.chdir(tmp_path)
    u.FILE.write_bytes(template)
    u.ENV.write_bytes(b"EXAMPLE=1\n")
    monkeypatch.setattr(u, "discover", lambda: ("example", []))
    monkeypatch.setattr(u.Upgrade, "check_config", lambda self: None)
    monkeypatch.setattr(u, "check_source", lambda api, legacy: None)
    monkeypatch.setattr(u, "inventory", lambda db: {"owners": 1})
    monkeypatch.setattr(u.os, "umask", lambda mode: None)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("unexpected prompt"))
    monkeypatch.setattr(u.Upgrade, "apply", lambda self: pytest.fail("unexpected upgrade"))

    def configure(current, target, *args):
        requests = []

        def fetch(url):
            requests.append(url)
            if url == f"https://api.github.com/repos/{u.REPO}/releases/latest":
                return json.dumps({"tag_name": target, "prerelease": False, "draft": False}).encode()
            assert url == f"https://raw.githubusercontent.com/{u.REPO}/{target}/{u.FILE}"
            return template

        def docker(*args):
            assert args == ("image", "inspect", "local-image")
            labels = {"org.opencontainers.image.version": current}
            return json.dumps([{"RepoDigests": [u.IMAGE + "@sha256:" + "1" * 64], "Config": {"Labels": labels}}])

        legacy = current == "v0.2.3"
        if legacy:
            u.FILE.write_bytes(b"legacy template")
            monkeypatch.setattr(u, "OLD", hashlib.sha256(u.FILE.read_bytes()).hexdigest())
        apps = u.OLD_APPS if legacy else u.APPS
        containers = {s: {"Id": s, "Image": "local-image"} for s in (*apps, "db", "redis")}
        monkeypatch.setattr(u.Upgrade, "running", lambda self: containers)
        monkeypatch.setattr(u, "fetch", fetch)
        monkeypatch.setattr(u, "docker", docker)
        monkeypatch.setattr(sys, "argv", ["upgrade.py", "latest", *args])
        return requests

    return configure


@pytest.mark.parametrize("mode", ["check", "cancel", "apply"])
def test_latest_uses_one_resolved_tag(installation, monkeypatch, capsys, mode):
    requests = installation("v0.2.3", "v0.3.0", *(["--check"] if mode == "check" else []))
    applied = []
    if mode != "check":
        monkeypatch.setattr("builtins.input", lambda prompt: "UPGRADE" if mode == "apply" else "no")
    monkeypatch.setattr(u.Upgrade, "apply", lambda self: applied.append((self.tag, self.files[u.ENV])))
    u.main()
    assert "v0.2.3 -> v0.3.0" in capsys.readouterr().out
    assert len(requests) == 2
    assert applied == ([("v0.3.0", b"EXAMPLE=1\nEV_ORCHESTRATOR_TAG=v0.3.0\n")] if mode == "apply" else [])
    assert u.ENV.read_bytes() == b"EXAMPLE=1\n"


def test_latest_on_legacy_before_stable_release(installation, capsys):
    requests = installation("v0.2.3", "v0.2.3")
    u.main()
    assert "Already running" in capsys.readouterr().out
    assert len(requests) == 1


def test_latest_on_current_release_verifies_without_upgrade(installation, monkeypatch):
    installation("v0.3.0", "v0.3.0", "--check")
    verified = []
    monkeypatch.setattr(u.Upgrade, "verify", lambda self, image: verified.append(image))
    u.main()
    assert verified == ["local-image"]


def test_latest_never_downgrades(installation):
    requests = installation(TAG, "v0.2.3")
    with pytest.raises(u.Stop, match="Downgrades"):
        u.main()
    assert len(requests) == 1
