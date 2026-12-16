#!/usr/bin/env python3
"""Upgrade an existing EV Orchestrator Compose installation. Python 3.9+, standard library."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from inspect import getsource
from pathlib import Path

REPO = "supsi-dacd-isaac/ev-orchestrator"
IMAGE = "ghcr.io/" + REPO
RELEASE_FILE = "docker-compose-deployment.yml"
ARTIFACTS = "/app/app/services/ev_forecast/artifacts"
OLD = "60106b51983da266bdd418851a6b35784c94730e81c4e7b4eb4025241075b0cf"
RC3_TEMPLATE = "2c253ee0d8c05b299864cc4ed940ce47bc1bfb8cef838d1548710a7927b0cf9c"
TEMPLATE = "020b0bc73fcdd9353d67312d3ac9b6059da3237b61d2f719df1ffbfba1f6d615"
API, BEAT, WORKER, TRAIN = "orchestrator", "celery_beat", "celery_worker", "forecast_training"
APPS = (API, WORKER, TRAIN, BEAT)
OLD_APPS = (API, WORKER, BEAT)
SCHEMA = "python", "-m", "app.db.migrate", "--check"
GUIDE = f"https://github.com/{REPO}/blob/main/docs/imp-upgrade.md"


class Stop(Exception):
    """An actionable message safe for terminal output."""


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def docker(*args, data=None, source=None, dest=None, timeout=120, tag=None, cwd=None):
    # Compose diagnostics can contain credentials, including expanded database URLs.
    result = subprocess.run(
        ["docker", *args],
        check=False,
        cwd=cwd,
        input=data,
        stdin=source if data is None else None,
        stdout=dest or subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env={**os.environ, "EV_ORCHESTRATOR_TAG": tag} if tag else None,
    )
    if result.returncode:
        raise Stop(f"Docker {args[0]} failed. Inspect the local service status and logs.")
    return result.stdout.decode().strip() if dest is None else None


def version(tag):
    m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(?:-rc\.([1-9]\d*))?", tag, re.ASCII)
    require(m, "Expected a versioned release tag such as v0.3.0.")
    return (*map(int, m.groups()[:3]), int(m[4]) if m[4] else float("inf"))


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=25) as response:
            return response.read()
    except OSError as error:
        raise Stop("Cannot fetch the release. Check the published tag and GitHub access.") from error


def resolve_tag(requested, allow_rc):
    """Resolve once so every subsequent step uses the same published version."""
    latest = requested == "latest"
    candidate = not latest and "-rc." in requested
    if not latest:
        require(version(requested) >= version("v0.3.0-rc.4"), "This upgrade requires RC4 or newer.")
        require(allow_rc or not candidate, "Pre-release. Use --allow-rc only for isolated tests.")
    endpoint = "latest" if latest else f"tags/{requested}"
    try:
        meta = json.loads(fetch(f"https://api.github.com/repos/{REPO}/releases/{endpoint}"))
    except ValueError as error:
        raise Stop("Cannot read GitHub release metadata.") from error
    require(
        isinstance(meta, dict)
        and isinstance(meta.get("tag_name"), str)
        and meta.get("draft") is False
        and meta.get("prerelease") is candidate,
        "Unexpected release metadata.",
    )
    tag = meta["tag_name"]
    if latest:
        require("-rc." not in tag, "Expected a stable release from GitHub.")
        version(tag)
    else:
        require(tag == requested, "Unexpected release metadata.")
    return tag


def template(tag):
    require(version(tag) >= version("v0.3.0-rc.4"), "This upgrade requires RC4 or newer.")
    raw = fetch(f"https://raw.githubusercontent.com/{REPO}/{tag}/{RELEASE_FILE}")
    require(
        hashlib.sha256(raw).hexdigest() == TEMPLATE,
        "This release has a different template. Use its matching upgrade tool.",
    )
    return raw.decode()


def replacement(current, target, legacy):
    # Whitelist the two known templates, including simple host port edits and old image pins.
    current = current.replace("\r\n", "\n")
    if legacy:
        current = re.sub(
            r"(?m)^(    image: " + re.escape(IMAGE) + r")(?::[\w.-]+)?(?:@sha256:[a-f0-9]{64})?$",
            r"\1:latest",
            current,
        )
    for port in (5432, 6379, 8000):
        default = f'      - "{port}:{port}"'
        match = re.search(rf'(?m)^      - ["\x27]?(?:[\d.]+:)?\d+:{port}["\x27]?$', current)
        if match:
            target = target.replace(default, match[0])
            current = current.replace(match[0], default)
    require(
        hashlib.sha256(current.encode()).hexdigest() in ({OLD} if legacy else {RC3_TEMPLATE, TEMPLATE}),
        "Local edits to the deployment template need manual review. No files replaced.",
    )
    return target.encode()


def pin(raw, tag):
    version(tag)  # Reject symbolic references even if a caller missed resolution.
    text = raw.decode()
    key = "EV_ORCHESTRATOR_TAG"
    assignment = re.compile(rf"(?m)^[ \t]*(?:export[ \t]+)?{key}[ \t]*=[^\r\n]*")
    require(len(assignment.findall(text)) <= 1, f"Duplicate {key} entries in .env.")
    entry = key + "=" + tag
    if assignment.search(text):
        return assignment.sub(entry, text).encode()
    newline = "\r\n" if "\r\n" in text else "\n"
    return (text + ("" if text.endswith("\n") else newline) + entry + newline).encode()


def write_atomic(path, raw):
    stat = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fchown(out.fileno(), stat.st_uid, stat.st_gid)
            os.fchmod(out.fileno(), stat.st_mode & 0o777)
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def inspect(*ids):
    return json.loads(docker("inspect", *ids))


def service(container):
    return container["Config"]["Labels"]["com.docker.compose.service"]


@dataclass(frozen=True)
class Deployment:
    project: str
    directory: Path
    files: tuple[Path, ...]

    @property
    def env(self):
        return self.directory / ".env"

    @classmethod
    def from_labels(cls, labels):
        project = labels.get("com.docker.compose.project", "")
        directory = Path(labels.get("com.docker.compose.project.working_dir", ""))
        config = labels.get("com.docker.compose.project.config_files", "")
        require(
            re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project)
            and directory.is_absolute()
            and ".." not in directory.parts
            and config,
            "Incomplete Compose metadata. Check the Docker context and the original Compose project.",
        )
        # Keep Compose's original file order. Never search the caller's directory for a substitute.
        files = tuple(directory / name for name in config.split(","))
        require(
            len(set(files)) == len(files)
            and all(p.parent == directory and p.suffix.lower() in {".yml", ".yaml"} for p in files),
            f"Project {project} needs distinct local YAML files in {directory}. Check the original -f options.",
        )
        env = labels.get("com.docker.compose.project.environment_file")
        require(
            not env or directory / env == directory / ".env",
            f"Project {project} uses a custom environment file. Follow the manual upgrade procedure.",
        )
        return cls(project, directory, files)

    def validate_files(self):
        for path in (self.env, *self.files):
            require(
                path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
                f"Expected a regular file at {path}. Check the paths on the original Docker host.",
            )
        require(not os.environ.get("EV_ORCHESTRATOR_TAG"), "Unset EV_ORCHESTRATOR_TAG in this shell first.")
        require(
            os.access(self.directory, os.W_OK) and os.access(Path.home(), os.W_OK),
            "The deployment directory and backup location must be writable.",
        )


def discover(project=None):
    require(
        "--wait-timeout" in docker("compose", "up", "--help"),
        "Install a recent Docker Compose v2 with --wait-timeout support.",
    )
    ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.service={API}").split()
    candidates = []
    for c in inspect(*ids) if ids else []:
        labels = c["Config"]["Labels"]
        if project is not None and labels.get("com.docker.compose.project") != project:
            continue
        if labels.get("com.docker.compose.oneoff", "").lower() == "true":
            continue
        ref = c["Config"]["Image"]
        if ref != IMAGE and not ref.startswith((IMAGE + ":", IMAGE + "@")):
            continue
        candidates.append(c)
    require(
        candidates,
        "No matching EV Orchestrator Compose service found. Check the project name, Docker context "
        "and host with 'docker compose ls -a'.",
    )
    if len(candidates) > 1 and project is None:
        local = [
            c
            for c in candidates
            if c["Config"]["Labels"].get("com.docker.compose.project.working_dir") == str(Path.cwd())
        ]
        if local:
            candidates = local
    names = sorted({c["Config"]["Labels"].get("com.docker.compose.project", "?") for c in candidates})
    require(len(names) == 1, f"Multiple EV projects ({', '.join(names)}). Select one with --project NAME.")
    require(
        len(candidates) == 1,
        f"Multiple orchestrator containers in {names[0]}. Check replicas and stopped containers.",
    )
    api = candidates[0]
    deployment = Deployment.from_labels(api["Config"]["Labels"])
    require(
        api["State"]["Running"] and not api["State"]["Restarting"],
        f"The orchestrator service in {deployment.project} is stopped or restarting. Check its status before upgrading.",
    )
    require(
        deployment.directory.is_dir(),
        f"Compose directory {deployment.directory} is unavailable. Run on the original Docker host.",
    )
    return deployment


def source_issues(conn, metadata, legacy):
    """Executed inside the running API against its own models, including on v0.2.3."""
    from sqlalchemy import UniqueConstraint
    from sqlalchemy import inspect as reflect

    if conn.exec_driver_sql("SELECT current_schema()").scalar_one() != "public":
        return ["expected the public schema"]
    issues = []
    inspector = reflect(conn)
    if legacy:
        for name in ("ev_schema_migrations", "forecast_history_snapshots", "forecast_operations"):
            if inspector.has_table(name, schema="public"):
                issues.append(f"unexpected {name} on v0.2.3")

    def sql_type(t):
        return t.compile(dialect=conn.dialect)

    options = {"schema": "public", "filter_names": list(metadata.tables)}
    columns = inspector.get_multi_columns(**options)
    pks = inspector.get_multi_pk_constraint(**options)
    uniques = inspector.get_multi_unique_constraints(**options)
    fks = inspector.get_multi_foreign_keys(**options)
    for name, table in metadata.tables.items():
        key = ("public", name)
        if key not in columns:
            issues.append(f"missing table {name}")
            continue
        actual = {c["name"]: c for c in columns[key]}
        for col in table.columns:
            path = f"{name}.{col.name}"
            found = actual.get(col.name)
            if not found:
                issues.append(f"missing {path}")
                continue
            # The September SQL migrations and create_all produced these two variants.
            expected, observed = sql_type(col.type), sql_type(found["type"])
            if expected != observed and not (
                path == "system_errors.error_message" and (expected, observed) == ("VARCHAR", "TEXT")
            ):
                issues.append(f"incompatible type for {path}")
            if found["nullable"] != col.nullable and not (
                path == "actions.correction_applied" and found["nullable"]
            ):
                issues.append(f"unexpected nullability for {path}")
        for col in actual.values():
            if col["name"] not in table.columns and not col["nullable"] and col["default"] is None:
                issues.append(f"extra required column in {name}")
        if pks[key]["constrained_columns"] != list(table.primary_key.columns.keys()):
            issues.append(f"unexpected primary key on {name}")
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint) and not any(
                u["column_names"] == list(constraint.columns.keys()) for u in uniques[key]
            ):
                issues.append(f"missing unique constraint on {name}")
        for fk in table.foreign_key_constraints:
            if not any(
                entry["constrained_columns"] == list(fk.column_keys)
                and entry["referred_schema"] in (None, "public")
                and entry["referred_table"] == fk.referred_table.name
                and entry["referred_columns"] == [e.column.name for e in fk.elements]
                and entry["options"].get("ondelete") == fk.ondelete
                and entry["options"].get("onupdate") == fk.onupdate
                for entry in fks[key]
            ):
                issues.append(f"unexpected foreign key on {name}")
    if legacy:
        # Avoid taking over a partially migrated forecast installation.
        for name, new in {
            "forecast_jobs": {
                "options",
                "active_version_id",
                "legacy_config",
                "last_result",
                "next_retrain_at",
            },
            "ev_pilot_forecast_timeseries": {"forecast_context"},
        }.items():
            if any(c["name"] in new for c in columns.get(("public", name), [])):
                issues.append(f"partial migration of {name}")
    return issues


def inspect_source(legacy):
    """Run version-specific checks using the installed API's database role."""
    import json

    from app.db.session import engine
    from app.models import Base

    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '15s'")
        issues = source_issues(conn, Base.metadata, legacy)
        if (
            legacy
            and not issues
            and not conn.exec_driver_sql("""
            SELECT has_schema_privilege('public', 'CREATE')
                AND bool_and(pg_has_role(relowner, 'USAGE'))
            FROM pg_class WHERE oid IN ('public.forecast_jobs'::regclass,
                                        'public.ev_pilot_forecast_timeseries'::regclass)
        """).scalar_one()
        ):
            issues.append("migration role lacks schema or table permissions")
        print(json.dumps(issues))


def check_source(api, legacy):
    # Keep upgrade.py standalone. Only the API container needs SQLAlchemy.
    code = getsource(source_issues) + getsource(inspect_source) + f"inspect_source({legacy!r})\n"
    data = code.encode()
    result = docker("exec", "-i", api, "python", "-B", "-", data=data, timeout=60)
    issues = json.loads(result.splitlines()[-1])
    require(not issues, "Source schema needs manual review. " + ", ".join(issues[:8]))
    if not legacy:
        docker("exec", api, *SCHEMA)


def inventory(container):
    sql = """
        SELECT json_build_object(
          'owners', (SELECT count(*) FROM owners),
          'pilots', (SELECT count(*) FROM pilot),
          'chargers', (SELECT count(*) FROM chargers),
          'sessions', (SELECT count(*) FROM charging_sessions),
          'points', (SELECT count(*) FROM ev_pilot_forecast_timeseries),
          'actions', (SELECT count(*) FROM actions),
          'pilot_ids', (SELECT md5(string_agg(id::text, ',' ORDER BY id)) FROM pilot),
          'policies', (SELECT md5(string_agg(row(id,control_algorithm,control_policy)::text,
                                             ',' ORDER BY id)) FROM chargers),
          'jobs', (SELECT md5(string_agg(row(id,id_pilot,kind,enabled,predict_periodicity_minutes)::text,
                                         ',' ORDER BY id)) FROM forecast_jobs)
        )"""
    return json.loads(
        docker(
            "exec",
            "-i",
            container,
            "sh",
            "-ec",
            'psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
            data=sql.encode(),
            timeout=300,
        )
    )


def check_bindings(name, cfg, container):
    # An edited site file must not silently publish a previously private port.
    running = {
        (key, binding["HostIp"], binding["HostPort"])
        for key, group in (container["HostConfig"]["PortBindings"] or {}).items()
        for binding in group or []
    }
    planned = {
        (f"{p['target']}/{p.get('protocol', 'tcp')}", p.get("host_ip", ""), str(p.get("published", "")))
        for p in cfg.get("ports", [])
    }
    require(planned == running, f"Port bindings for {name} differ from the running installation.")


def pin_image(tag):
    ref = f"{IMAGE}:{tag}"
    docker("pull", ref, timeout=1800)
    info = json.loads(docker("image", "inspect", ref))[0]
    require(
        info["Config"]["Labels"]["org.opencontainers.image.version"] == tag
        and any(d.startswith(IMAGE + "@sha256:") for d in info["RepoDigests"]),
        "The downloaded image does not match the requested release.",
    )
    return info["Id"]


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_dump(path, postgres, expected):
    # A fresh anonymous volume, no published ports, no network, no live credentials.
    scratch = docker(
        "run",
        "-d",
        "--rm",
        "--network",
        "none",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-e",
        "POSTGRES_USER=postgres",
        "-e",
        "POSTGRES_DB=postgres",
        postgres,
    )
    try:
        docker(
            "exec",
            scratch,
            "sh",
            "-ec",
            "until pg_isready -h 127.0.0.1 -U postgres -d postgres -q; do sleep 1; done",
            timeout=90,
        )
        with path.open("rb") as stream:
            docker(
                "exec",
                "-i",
                scratch,
                "pg_restore",
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "-U",
                "postgres",
                "-d",
                "postgres",
                source=stream,
                timeout=3600,
            )
        require(inventory(scratch) == expected, "The restored backup differs from the running database.")
    finally:
        docker("rm", "-f", "-v", scratch)


def queues(worker, drain=False):
    # Only counts and queue names leave the worker. Task arguments may be private.
    code = """
import json
from app.celery_apps.worker import celery_app
control = celery_app.control.inspect(timeout=2)
if DRAIN:
    print(json.dumps([sum(map(len, (method() or {'missing':[1]}).values()))
                      for method in (control.active, control.reserved, control.scheduled)]))
else:
    print(json.dumps(sorted(q['name'] for queues in (control.active_queues() or {}).values()
                            for q in queues)))
"""
    return json.loads(docker("exec", worker, "python", "-c", f"DRAIN={drain}\n" + code, timeout=40))


def wait_for_queues(worker, expected):
    for _ in range(12):
        if queues(worker) == sorted(expected):
            return
        time.sleep(2)
    raise Stop("Unexpected Celery consumers. Check the worker and scheduler logs.")


class Upgrade:
    def __init__(self, tag, deployment):
        self.tag = tag
        self.deployment = deployment
        deployment.validate_files()
        self.originals = {p: p.read_bytes() for p in (deployment.env, *deployment.files)}
        self.old = self.running()
        require({API, WORKER, BEAT, "db", "redis"} <= self.old.keys(), "The stack is incomplete.")
        self.db = self.old["db"]["Id"]
        self.worker = self.old[WORKER]["Id"]
        self.previous = self.old[API]["Image"]
        image = json.loads(docker("image", "inspect", self.previous))[0]
        self.digests = [r for r in image["RepoDigests"] if r.startswith(IMAGE + "@sha256:")]
        self.current = (image["Config"].get("Labels") or {}).get("org.opencontainers.image.version", "")
        legacy = self.current == "v0.2.3"
        require(
            self.digests and (legacy or version(self.current) >= version("v0.3.0-rc.3")),
            "Unsupported source image.",
        )
        print(f"Project {deployment.project} in {deployment.directory}: {self.current} -> {tag}", flush=True)
        require(version(self.current) <= version(tag), "Installed version is newer. Downgrades are disabled.")
        self.apps = OLD_APPS if legacy else APPS
        require(
            set(self.old) == {*self.apps, "db", "redis"}
            and all(self.old[s]["Image"] == self.previous for s in self.apps),
            "Mixed images or extra services. Review the running installation.",
        )
        self.backup = None

    def prepare(self):
        legacy = self.current == "v0.2.3"
        target = template(self.tag)
        env, base = self.deployment.env, self.deployment.files[0]
        self.files = {
            env: pin(self.originals[env], self.tag),
            base: replacement(self.originals[base].decode(), target, legacy),
        }
        self.check_config()
        check_source(self.old[API]["Id"], legacy)
        self.before = inventory(self.db)
        require(self.before["owners"], "Empty installation. Check the project and database.")

    def compose(self, *args, preview=False, timeout=120):
        deployment = self.deployment
        base, *overrides = deployment.files
        flags = [
            "compose",
            "--project-directory",
            str(deployment.directory),
            "-p",
            deployment.project,
            "--env-file",
            str(deployment.env),
            "-f",
            "-" if preview else str(base),
        ]
        for f in overrides:
            flags.extend(["-f", str(f)])
        return docker(
            *flags,
            *args,
            cwd=deployment.directory,
            data=self.files[base] if preview else None,
            tag=self.tag if preview else None,
            timeout=timeout,
        )

    def running(self):
        ids = self.compose("ps", "-aq").split()
        require(ids, "No running services.")
        containers = inspect(*ids)
        require(
            all(c["State"]["Running"] and not c["State"]["Restarting"] for c in containers),
            "Start and check all current services before upgrading.",
        )
        result = {service(c): c for c in containers}
        require(len(result) == len(ids), "Multiple replicas need a manual upgrade.")
        for c in result.values():
            labels = c["Config"]["Labels"]
            require(
                Deployment.from_labels(labels) == self.deployment,
                "Services were started with different Compose projects, directories or files.",
            )
        return result

    def check_config(self):
        old = json.loads(self.compose("config", "--format", "json"))
        new = json.loads(self.compose("config", "--format", "json", preview=True))
        services = new["services"]
        require(
            set(services) == {*APPS, "db", "redis"} and set(old["services"]) == set(self.old),
            "Unexpected Compose services.",
        )
        for name, container in self.old.items():
            source = old["services"][name]
            check_bindings(name, source, container)
            env = dict(item.split("=", 1) for item in container["Config"]["Env"])
            # The database keeps running across upgrades. It never consumes the app tag.
            require(
                all(
                    env.get(k) == v
                    for k, v in source.get("environment", {}).items()
                    if not (name == "db" and k == "EV_ORCHESTRATOR_TAG")
                ),
                f"Running {name} settings differ from the local files.",
            )
            require(
                source.get("ports") == services[name].get("ports")
                and source.get("networks") == services[name].get("networks"),
                f"Port or network change detected for {name}.",
            )
        require(
            not services[TRAIN].get("ports")
            and services[TRAIN].get("networks") == services[WORKER].get("networks"),
            "The training worker must share the inference worker's network.",
        )
        for name in APPS:
            cfg = services[name]
            env = cfg["environment"]
            require(
                cfg["image"] == f"{IMAGE}:{self.tag}" and "build" not in cfg,
                f"An image override prevents updating {name}.",
            )
            require(
                env["DATABASE_URL"] == old["services"][API]["environment"]["DATABASE_URL"]
                and env["CELERY_BROKER_URL"] == "redis://redis:6379/0"
                and env.get("CELERY_PURGE_ON_START", "").lower().strip() not in ("true", "yes", "on", "1"),
                "Custom database, broker or queue purging needs manual review.",
            )
            require(
                all(
                    env.get(k) == old["services"][API]["environment"].get(k)
                    for k in ("AUTH_SECRET_KEY", "EV_SECRETS_KEY")
                ),
                "The release configuration changes a signing or encryption key.",
            )
            if name != API:
                require(
                    cfg.get("depends_on", {}).get(API, {}).get("condition") == "service_healthy",
                    "A local override bypasses API readiness.",
                )
        for name, path, users in (
            ("db", "/var/lib/postgresql/data", ["db"]),
            (WORKER, ARTIFACTS, [API, WORKER, TRAIN]),
        ):
            mounts = [
                m["Name"]
                for m in self.old[name]["Mounts"]
                if m["Destination"] == path and m["Type"] == "volume"
            ]
            for owner in users:
                wanted = [
                    new["volumes"][v["source"]]["name"]
                    for v in services[owner].get("volumes", [])
                    if v["target"] == path and v["type"] == "volume" and not v.get("read_only")
                ]
                require(len(mounts) == 1 and mounts == wanted, f"Unexpected storage for {owner}.")

    def unchanged(self):
        self.deployment.validate_files()
        require(
            all(p.read_bytes() == data for p, data in self.originals.items()),
            "Deployment files changed during the upgrade.",
        )

    def save(self):
        self.backup = b = Path(tempfile.mkdtemp(prefix="ev-before-upgrade.", dir=Path.home()))
        print("Private backup directory:", b)
        for path, raw in self.originals.items():
            (b / path.name).write_bytes(raw)
        (b / "image-id").write_text(self.previous + "\n")
        (b / "images.json").write_text(json.dumps(self.digests))
        (b / "project.json").write_text(
            json.dumps({"name": self.deployment.project, "files": [p.name for p in self.deployment.files]})
        )
        self.before = inventory(self.db)
        with (b / "database.dump").open("xb") as stream:
            docker(
                "exec",
                self.db,
                "sh",
                "-ec",
                'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
                dest=stream,
                timeout=3600,
            )
        with (b / "artifacts.tgz").open("xb") as stream:
            docker(
                "run",
                "--rm",
                "--network",
                "none",
                "--volumes-from",
                self.worker + ":ro",
                self.previous,
                "tar",
                "-czf",
                "-",
                "-C",
                ARTIFACTS,
                ".",
                dest=stream,
                timeout=3600,
            )
        with tarfile.open(b / "artifacts.tgz", "r:gz") as tar:
            for member in tar:
                if member.isfile():
                    with tar.extractfile(member) as stream:
                        while stream.read(1024 * 1024):
                            pass
        sums = {f: checksum(f) for f in b.iterdir()}
        (b / "SHA256SUMS").write_text("".join(f"{s}  {p.name}\n" for p, s in sums.items()))
        print("Restoring the dump to an isolated temporary PostgreSQL container...")
        verify_dump(b / "database.dump", self.old["db"]["Image"], self.before)
        require(all(checksum(p) == s for p, s in sums.items()), "Backup checksum mismatch.")

    def pause(self):
        docker("stop", "-t", "120", self.old[BEAT]["Id"], self.old[API]["Id"], timeout=280)
        for _ in range(12):
            if queues(self.worker, drain=True) == [0, 0, 0]:
                break
        else:
            raise Stop("Workers are busy or unavailable. Retry during an idle window.")
        workers = [self.old[s]["Id"] for s in self.apps if s in (WORKER, TRAIN)]
        docker("stop", "-t", "120", *workers, timeout=280)
        stopped = inspect(*(self.old[s]["Id"] for s in self.apps))
        require(
            all(not c["State"]["Running"] and c["State"]["ExitCode"] in (0, 143) for c in stopped),
            "Unexpected service exit. Check in-flight work.",
        )
        require(
            docker(
                "exec",
                self.old["redis"]["Id"],
                "redis-cli",
                "exists",
                "celery",
                "scheduler",
                "forecast_training",
                "unacked",
                "unacked_index",
            )
            == "0",
            "Queued or unacknowledged work remains.",
        )

    def verify(self, image):
        live = self.running()
        require(
            live["db"]["Id"] == self.db and all(live[s]["Image"] == image for s in APPS),
            "Unexpected running database or application image.",
        )
        require(live[API]["State"].get("Health", {}).get("Status") == "healthy", "API health check failed.")
        docker("exec", live[API]["Id"], *SCHEMA)
        wait_for_queues(live[WORKER]["Id"], ("celery", "forecast_training", "scheduler"))

    def up(self, *names):
        # Keep the live PostgreSQL and Redis containers in place.
        self.compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "180",
            *names,
            timeout=240,
        )

    def apply(self):
        print("Downloading and checking the release image before downtime...")
        image = pin_image(self.tag)
        # A newly started stack can answer the API probe before both Celery workers are ready.
        expected = ["celery", "scheduler"]
        if TRAIN in self.apps:
            expected.append("forecast_training")
        wait_for_queues(self.worker, expected)
        self.unchanged()
        require(
            {k: c["Id"] for k, c in self.old.items()} == {k: c["Id"] for k, c in self.running().items()},
            "Running containers changed.",
        )
        check_source(self.old[API]["Id"], TRAIN not in self.apps)
        print("Pausing the API and scheduler, then draining workers...")
        written = []
        try:
            self.pause()
            self.save()
            self.unchanged()
            require(inventory(self.db) == self.before, "Data changed during backup.")
            for path, content in self.files.items():
                write_atomic(path, content)
                written.append(path)
            cfg = json.loads(self.compose("config", "--format", "json"))
            require(
                all(cfg["services"][s]["image"] == f"{IMAGE}:{self.tag}" for s in APPS),
                "A local setting changed the release tag.",
            )
            require(
                json.loads(docker("image", "inspect", f"{IMAGE}:{self.tag}"))[0]["Id"] == image,
                "Image changed during backup.",
            )
        except BaseException:
            print("Upgrade not started. Restoring the original services.")
            for path in reversed(written):
                write_atomic(path, self.originals[path])
            docker("start", *(self.old[s]["Id"] for s in self.apps))
            raise

        print("Starting the API and checking automatic migrations...")
        try:
            self.up(API)
            require(self.compose("ps", "-q", "db") == self.db, "The database container changed.")
            self.compose("exec", "-T", API, *SCHEMA)
            require(inventory(self.db) == self.before, "Database inventory changed after migration.")
            print("Starting inference, training and scheduling...")
            self.up(WORKER, TRAIN)
            self.up(BEAT)
            self.verify(image)
        except BaseException:
            print("Migration may have committed. Keep callers paused. No automatic database restore.")
            print("Use the manual recovery section and backup", self.backup)
            self.compose("stop", "-t", "120", BEAT, API, WORKER, TRAIN, timeout=540)
            raise
        print(f"Verified {self.tag}: API, schema, data inventory and three Celery queues.")
        print("Check the site login and pilot settings, resume clients and retain the backup.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="latest for the current stable GitHub release, or an exact published tag")
    parser.add_argument("--check", action="store_true", help="Inspect only, no pull, stop or changes")
    parser.add_argument("--allow-rc", action="store_true", help="Allow a release candidate for testing")
    parser.add_argument("--project", help="Select a Docker Compose project by its exact name")
    args = parser.parse_args()
    os.umask(0o077)
    deployment = discover(args.project)
    print(f"Detected Compose project {deployment.project} in {deployment.directory}", flush=True)
    print("Compose files:", ", ".join(p.name for p in deployment.files), flush=True)
    lock = os.open(deployment.directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Stop("Another upgrade is checking or changing this deployment.") from exc
        tag = resolve_tag(args.tag, args.allow_rc)
        if args.tag == "latest":
            print(f"Latest stable release on GitHub: {tag}", flush=True)
        upgrade = Upgrade(tag, deployment)
        # v0.2.3 predates the deployment template and three-queue verification below.
        if upgrade.current == tag == "v0.2.3":
            print("Already running the latest stable release. No changes.")
            return
        upgrade.prepare()
        print(
            "Current inventory:",
            ", ".join(f"{n} {k}" for k, n in upgrade.before.items() if isinstance(n, int)),
        )
        if upgrade.current == tag:
            upgrade.verify(upgrade.previous)
            print("Already installed and verified. No changes.")
            return
        if args.check:
            print("Preflight passed. No changes.")
            return
        print("This will pause services, back up data, update Compose and the version in .env,")
        print("then migrate and restart. Pause external callers and protect separate weights first.")
        if input("Type UPGRADE to proceed: ").strip() != "UPGRADE":
            print("Cancelled. No changes.")
            return
        upgrade.apply()
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - never log secrets from subprocesses
        reason = str(exc) if isinstance(exc, Stop) else type(exc).__name__
        status = (
            "Preflight stopped. No changes were made."
            if "--check" in sys.argv
            else "Upgrade stopped. Check service status before resuming clients."
        )
        print(f"{status} {reason}\n{GUIDE}", file=sys.stderr)
        sys.exit(1)
