"""Offline checks for the standalone operator tool. No running Docker engine required."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from scripts import upgrade as u

TAG = "v0.3.0-rc.4"
FILE = Path(u.RELEASE_FILE)
ENV = Path(".env")


@pytest.mark.parametrize("tag", ["", "v0.3", "v0.3.0-rc.2", "v0.3.0/../main", TAG])
def test_reject_unapproved_targets_before_network(tag, monkeypatch):
    monkeypatch.setattr(u, "fetch", lambda url: pytest.fail("unexpected network request"))
    with pytest.raises(u.Stop):
        u.resolve_tag(tag, False)


def test_check_release_metadata_and_pinned_template(monkeypatch):
    tag = "v0.3.0"
    meta = {"tag_name": tag, "draft": False, "prerelease": False}
    raw = FILE.read_bytes()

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
    result = u.replacement(source, FILE.read_text(), True)
    assert b"127.0.0.1:9000:8000" in result
    assert u.replacement(result.decode(), FILE.read_text(), False) == result
    with pytest.raises(u.Stop, match="manual review"):
        u.replacement(source + "another_service: {}\n", FILE.read_text(), True)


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
    FILE.write_bytes(b"old compose")
    ENV.write_bytes(b"old environment")
    tool = u.Upgrade.__new__(u.Upgrade)
    tool.deployment = u.Deployment("example", tmp_path, (tmp_path / FILE,))
    tool.old = {s: {"Id": s} for s in u.OLD_APPS}
    tool.apps = u.OLD_APPS
    tool.originals = {ENV: ENV.read_bytes(), FILE: FILE.read_bytes()}
    tool.files = {ENV: b"new environment", FILE: b"new compose"}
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
        assert FILE.read_bytes() == tool.files[FILE]
    else:
        assert actions[-1] == "start"
        assert all(p.read_bytes() == content for p, content in tool.originals.items())


def test_new_template_requires_a_tag_and_rc3_can_upgrade():
    current = FILE.read_bytes()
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
    template = FILE.read_bytes()
    monkeypatch.chdir(tmp_path)
    FILE.write_bytes(template)
    ENV.write_bytes(b"EXAMPLE=1\n")
    monkeypatch.setattr(u, "discover", lambda project: u.Deployment("example", tmp_path, (tmp_path / FILE,)))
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
            assert url == f"https://raw.githubusercontent.com/{u.REPO}/{target}/{FILE}"
            return template

        def docker(*args):
            assert args == ("image", "inspect", "local-image")
            labels = {"org.opencontainers.image.version": current}
            return json.dumps(
                [{"RepoDigests": [u.IMAGE + "@sha256:" + "1" * 64], "Config": {"Labels": labels}}]
            )

        legacy = current == "v0.2.3"
        if legacy:
            FILE.write_bytes(b"legacy template")
            monkeypatch.setattr(u, "OLD", hashlib.sha256(FILE.read_bytes()).hexdigest())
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
    monkeypatch.setattr(
        u.Upgrade, "apply", lambda self: applied.append((self.tag, self.files[self.deployment.env]))
    )
    u.main()
    assert "v0.2.3 -> v0.3.0" in capsys.readouterr().out
    assert len(requests) == 2
    assert applied == ([("v0.3.0", b"EXAMPLE=1\nEV_ORCHESTRATOR_TAG=v0.3.0\n")] if mode == "apply" else [])
    assert ENV.read_bytes() == b"EXAMPLE=1\n"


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


def api_container(root, name="imp", config="compose.yaml", image=u.IMAGE + ":latest"):
    return {
        "Config": {
            "Image": image,
            "Labels": {
                "com.docker.compose.service": u.API,
                "com.docker.compose.project": name,
                "com.docker.compose.project.working_dir": str(root),
                "com.docker.compose.project.config_files": config,
            },
        },
        "State": {"Running": True, "Restarting": False},
    }


def install_discovery(monkeypatch, containers):
    def docker(*args):
        if args == ("compose", "up", "--help"):
            return "--wait-timeout"
        assert args == ("ps", "-aq", "--filter", "label=com.docker.compose.service=orchestrator")
        return " ".join(str(i) for i in range(len(containers)))

    monkeypatch.setattr(u, "docker", docker)
    monkeypatch.setattr(u, "inspect", lambda *ids: [containers[int(i)] for i in ids])


@pytest.mark.parametrize("name", ["compose.yaml", "docker-compose.yml", "imp custom.yml", u.RELEASE_FILE])
def test_discover_uses_original_paths_and_preview_from_other_directory(tmp_path, monkeypatch, name):
    root = tmp_path / "site"
    root.mkdir()
    base = root / name
    override = root / "ports.yaml"
    for path in (root / ".env", base, override):
        path.write_text("example")
    monkeypatch.chdir(tmp_path)
    (tmp_path / u.RELEASE_FILE).write_text("unrelated")
    install_discovery(monkeypatch, [api_container(root, config=f"{base},ports.yaml")])
    deployment = u.discover()
    deployment.validate_files()
    assert deployment.files == (base, override)
    tool = u.Upgrade.__new__(u.Upgrade)
    tool.tag, tool.deployment = TAG, deployment
    tool.files = {base: b"preview"}
    calls = []
    monkeypatch.setattr(u, "docker", lambda *args, **kw: calls.append((args, kw)))
    tool.compose("ps", "-aq")
    tool.compose("config", preview=True)
    for ix, (args, kw) in enumerate(calls):
        assert args[:11] == (
            "compose",
            "--project-directory",
            str(root),
            "-p",
            "imp",
            "--env-file",
            str(root / ".env"),
            "-f",
            "-" if ix else str(base),
            "-f",
            str(override),
        )
        assert kw["cwd"] == root
        assert kw["data"] == (b"preview" if ix else None)
    assert (tmp_path / u.RELEASE_FILE).read_text() == "unrelated"


def test_multiple_projects_require_unique_local_or_explicit_selection(monkeypatch, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    first, second = (
        api_container(tmp_path),
        api_container(other, "test", image=u.IMAGE + "@sha256:" + "1" * 64),
    )
    install_discovery(monkeypatch, [first, second])
    with pytest.raises(u.Stop, match=r"imp, test.*--project"):
        u.discover()
    monkeypatch.chdir(tmp_path)
    assert u.discover().project == "imp"
    assert u.discover("test").directory == other
    with pytest.raises(u.Stop, match="No matching"):
        u.discover("missing")
    install_discovery(monkeypatch, [first, first])
    with pytest.raises(u.Stop, match="Multiple orchestrator"):
        u.discover("imp")


def test_never_guess_from_directory_or_other_services(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    FILE.touch()
    ENV.touch()
    oneoff = api_container(tmp_path)
    oneoff["Config"]["Labels"]["com.docker.compose.oneoff"] = "True"
    for cases in ([], [oneoff], [api_container(tmp_path, image="unrelated:latest")]):
        install_discovery(monkeypatch, cases)
        with pytest.raises(u.Stop, match="No matching"):
            u.discover()
    stopped = api_container(tmp_path)
    stopped["State"]["Running"] = False
    install_discovery(monkeypatch, [stopped])
    with pytest.raises(u.Stop, match="stopped"):
        u.discover()


@pytest.mark.parametrize(
    "config", ["", "other.txt", "../other.yml", "base.yml,base.yml", "base.yml,/other.yml"]
)
def test_reject_unknown_or_external_files(tmp_path, monkeypatch, config):
    install_discovery(monkeypatch, [api_container(tmp_path, config=config)])
    with pytest.raises(u.Stop, match="metadata|YAML"):
        u.discover()


def test_no_fallback_to_another_file_or_symlink(monkeypatch, tmp_path):
    (tmp_path / u.RELEASE_FILE).touch()
    (tmp_path / ".env").touch()
    install_discovery(monkeypatch, [api_container(tmp_path)])
    d = u.discover()
    with pytest.raises(u.Stop, match="compose.yaml"):
        d.validate_files()
    d.files[0].symlink_to(tmp_path / u.RELEASE_FILE)
    with pytest.raises(u.Stop, match="compose.yaml"):
        d.validate_files()


def test_inconsistent_container_metadata_fails(tmp_path, monkeypatch):
    api = api_container(tmp_path)
    tool = u.Upgrade.__new__(u.Upgrade)
    tool.deployment = u.Deployment.from_labels(api["Config"]["Labels"])
    monkeypatch.setattr(tool, "compose", lambda *args: "id")
    monkeypatch.setattr(u, "inspect", lambda *ids: [api])
    assert tool.running()[u.API] == api
    api["Config"]["Labels"]["com.docker.compose.project.config_files"] = "different.yaml"
    with pytest.raises(u.Stop, match="different Compose"):
        tool.running()


def test_lock_targets_detected_deployment(installation, monkeypatch, tmp_path):
    installation("v0.2.3", "v0.3.0", "--check")
    caller = tmp_path / "downloads"
    caller.mkdir()
    monkeypatch.chdir(caller)
    lock = u.os.open(tmp_path, u.os.O_RDONLY)
    try:
        u.fcntl.flock(lock, u.fcntl.LOCK_EX | u.fcntl.LOCK_NB)
        with pytest.raises(u.Stop, match="Another upgrade"):
            u.main()
    finally:
        u.os.close(lock)


def test_retry_starting_workers_but_stop_on_missing_queue(monkeypatch):
    replies = iter([[], ["scheduler"], ["celery", "scheduler"]])
    monkeypatch.setattr(u.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(u, "queues", lambda worker: next(replies, ["scheduler"]))
    u.wait_for_queues("worker", ["celery", "scheduler"])
    with pytest.raises(u.Stop, match="Celery consumers"):
        u.wait_for_queues("worker", ["celery", "scheduler"])


def test_custom_env_file_and_missing_metadata_fail_closed(tmp_path):
    labels = api_container(tmp_path)["Config"]["Labels"]
    labels["com.docker.compose.project.environment_file"] = str(tmp_path / "other.env")
    with pytest.raises(u.Stop, match="custom environment file"):
        u.Deployment.from_labels(labels)
    del labels["com.docker.compose.project.working_dir"]
    with pytest.raises(u.Stop, match="metadata"):
        u.Deployment.from_labels(labels)
