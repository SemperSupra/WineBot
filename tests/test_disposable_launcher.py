"""Execute the host launcher against a closed fake provider, never real Docker."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/sempersupra/winebot@sha256:" + "0" * 64
LOCAL_IMAGE = "sha256:" + "a" * 64
SOURCE = "b" * 40


@pytest.fixture
def launcher(tmp_path):
    executable_dir = tmp_path / "bin"
    executable_dir.mkdir()
    calls = tmp_path / "docker-calls.jsonl"
    state = tmp_path / "provider.json"
    state.write_text(json.dumps({"next": 1, "containers": {}, "volumes": {}}))
    docker = executable_dir / "docker"
    docker.write_text(
        "#!" + sys.executable + "\n" + r"""import fcntl
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
state_path = Path(os.environ['WB_TEST_PROVIDER'])
lock = open(str(state_path) + '.lock', 'w')
fcntl.flock(lock, fcntl.LOCK_EX)
with open(os.environ['WB_TEST_DOCKER_LOG'], 'a', encoding='utf-8') as stream:
    stream.write(json.dumps(args) + '\n')
data = json.loads(state_path.read_text())
def done(code=0, output=None):
    state_path.write_text(json.dumps(data))
    if output is not None:
        print(output)
    sys.exit(code)
def allocate(name, image, labels, running=False):
    identity = format(data['next'], '064x')
    data['next'] += 1
    data['containers'][identity] = {
        'name': name, 'image': image, 'labels': labels, 'running': running,
        'actual_image': image if image.startswith('sha256:') else 'sha256:' + 'c' * 64,
    }
    return identity
def replace_reservation(phase):
    fault = os.environ.get('WB_TEST_RESERVATION_REPLACE', '')
    if not fault.endswith(':' + phase):
        return
    kind = fault.split(':', 1)[0]
    key = next((key for key, item in data['containers'].items()
                if item['labels'].get('io.winebot.control.kind') == kind), None)
    if key is not None and not data.get('reservation_replaced'):
        item = data['containers'].pop(key)
        new_key = allocate(item['name'], item['image'], dict(item['labels']))
        data['reservation_replaced'] = new_key
if args[:2] == ['compose', 'version'] or args[:1] == ['pull']:
    done()
if args[:2] == ['image', 'inspect']:
    if args[args.index('--format') + 1] == '{{.Id}}':
        done(output=args[-1] if args[-1].startswith('sha256:') else 'sha256:' + 'c' * 64)
    if '.Id' in args[args.index('--format') + 1]:
        if os.environ.get('WB_TEST_LOCAL_MISSING') == '1':
            done(1)
        done(output=os.environ.get('WB_TEST_LOCAL_ID', args[-1]) + ' ' + os.environ.get('WB_TEST_LOCAL_SOURCE', 'b' * 40))
    done(output='WINEBOT_RUNTIME_MODE=' + os.environ.get('WB_TEST_LOCAL_MODE', 'runtime'))
if args[:1] == ['run']:
    if args[-3:] != ['wine', 'sha256:' + 'a' * 64, '--version'] or '--pull' not in args or args[args.index('--pull') + 1] != 'never':
        done(97)
    done(output=os.environ.get('WB_TEST_LOCAL_VERSION', 'wine-11.0'))
if args[:1] == ['create']:
    name = args[args.index('--name') + 1]
    if any(item['name'] == name for item in data['containers'].values()):
        done(1)
    if name.endswith('-control-operation') and os.environ.get('WB_TEST_OP_ENTERED'):
        state_path.write_text(json.dumps(data))
        fcntl.flock(lock, fcntl.LOCK_UN)
        Path(os.environ['WB_TEST_OP_ENTERED']).touch()
        deadline = time.monotonic() + 20
        while not Path(os.environ['WB_TEST_OP_RELEASE']).exists():
            if time.monotonic() > deadline:
                sys.exit(96)
            time.sleep(0.01)
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(state_path.read_text())
        if any(item['name'] == name for item in data['containers'].values()):
            done(1)
    labels = dict(args[i + 1].split('=', 1) for i, arg in enumerate(args) if arg == '--label')
    done(output=allocate(name, args[-1], labels))
if args[:1] == ['rm']:
    if args[1] not in data['containers']:
        done(1)
    if data['containers'][args[1]]['running']:
        done(1)
    del data['containers'][args[1]]
    done()
if args[:2] == ['volume', 'create']:
    data['volumes'].setdefault(args[-1], {})
    done(output=args[-1])
if args[:2] == ['volume', 'inspect']:
    replace_reservation('before')
    if args[-1] not in data['volumes']:
        done(1)
    if '--format' in args:
        template = args[args.index('--format') + 1]
        if 'Driver' in template:
            done(output='local')
        if 'Options' in template:
            done(output='null')
        if 'Mountpoint' in template:
            done(output='/synthetic-volumes/' + args[-1])
        done(97)
    done()
if args[:1] == ['ps']:
    filters = [args[i + 1] for i, arg in enumerate(args) if arg == '--filter']
    if any(f.startswith('volume=') for f in filters):
        if os.environ.get('WB_TEST_INVENTORY_FAIL') == '1':
            done(42)
        if os.environ.get('WB_TEST_LATE_VOLUME_USER') and not any(
            item['name'] == 'late-fixture' for item in data['containers'].values()
        ):
            existing = next(item for item in data['containers'].values() if item['running'])
            late_image = existing['image']
            if os.environ['WB_TEST_LATE_VOLUME_USER'] == 'wrong-image':
                late_image = late_image[:-1] + '1'
            allocate('late-fixture', late_image, dict(existing['labels']), running=True)
        done(output='\n'.join(
            key for key, item in data['containers'].items()
            if item['labels'].get('com.docker.compose.service') == 'winebot'
        ))
    if any(f.startswith('label=com.docker.compose.project=') for f in filters):
        replace_reservation('stop-before')
    selected = []
    for key, item in data['containers'].items():
        keep = True
        for entry in filters:
            if entry.startswith('name=^/'):
                keep &= item['name'] == entry[len('name=^/'):-1]
            elif entry.startswith('label='):
                label, value = entry[len('label='):].split('=', 1)
                keep &= item['labels'].get(label) == value
            else:
                done(97)
        if keep:
            selected.append(key)
    done(output='\n'.join(selected))
if args[:1] == ['inspect']:
    item = data['containers'].get(args[-1])
    if item is None:
        done(1)
    template = args[args.index('--format') + 1]
    labels = item['labels']
    if template == '{{.Config.User}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.Privileged}}':
        scope = item.get('scope')
        if scope is None:
            done(97)
        done(output=' '.join(scope['identity']))
    if template == '{{range .Mounts}}{{printf "%s|%s|%s|%t\\n" .Type .Name .Destination .RW}}{{end}}':
        scope = item.get('scope')
        if scope is None or os.environ.get('WB_TEST_STARTED_SCOPE') == 'scope-inspect-failed':
            done(42)
        done(output='\n'.join('|'.join(row) for row in scope['mounts']))
    if 'io.winebot.control.owner' in template:
        done(output=' '.join([
            labels.get('io.winebot.control.owner', ''),
            labels.get('io.winebot.control.kind', ''),
            labels.get('io.winebot.control.project', ''),
            labels.get('io.winebot.control.location', ''),
            str(item['running']).lower(),
        ]))
    if template == '{{.Image}}':
        done(output=item['actual_image'])
    if '{{.Image}}' in template and '.Config.Image' in template:
        done(output=' '.join([
            item['actual_image'], item['image'], labels.get('com.docker.compose.project', ''),
            labels.get('com.docker.compose.service', ''),
        ]))
    if '{{.Image}}' in template:
        done(output=' '.join([
            item['actual_image'], labels.get('com.docker.compose.project', ''),
            labels.get('com.docker.compose.service', ''), str(item['running']).lower(),
            item.get('health', 'healthy' if item['running'] else 'none'),
            str(item.get('exit_code', 0)),
        ]))
    if '.Config.Image' in template:
        done(output=' '.join([
            item['image'], labels.get('com.docker.compose.project', ''),
            labels.get('com.docker.compose.service', ''),
        ]))
    if '.State.Running' in template:
        done(output=str(item['running']).lower())
    if 'com.docker.compose.project' in template:
        done(output=labels.get('com.docker.compose.project', ''))
    done(97)
if args[:1] == ['exec']:
    done(42 if os.environ.get('WB_TEST_QUIESCE_FAIL') == '1' else 0)
if args[:1] in (['stop'], ['kill']):
    failure = 'WB_TEST_STOP_FAIL' if args[0] == 'stop' else 'WB_TEST_KILL_FAIL'
    if os.environ.get(failure) == '1':
        done(42)
    item = data['containers'].get(args[-1])
    if item is None:
        done(1)
    item['running'] = False
    replace_reservation('stop-after')
    done()
if args[:1] == ['compose']:
    config = dict(line.split('=', 1) for line in Path(args[args.index('--env-file') + 1]).read_text().splitlines())
    project = config['WINEBOT_PROJECT_NAME']
    if 'up' in args:
        # Let a different actual launcher process stop while startup is active.
        # Create the late workload only after the stop attempt has returned.
        if os.environ.get('WB_TEST_UP_ENTERED'):
            state_path.write_text(json.dumps(data))
            fcntl.flock(lock, fcntl.LOCK_UN)
            Path(os.environ['WB_TEST_UP_ENTERED']).touch()
            deadline = time.monotonic() + 20
            while not Path(os.environ['WB_TEST_UP_RELEASE']).exists():
                if time.monotonic() > deadline:
                    sys.exit(96)
                time.sleep(0.01)
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = json.loads(state_path.read_text())
        # Repeated successful up reuses an existing service in the fake.
        existing = [key for key, item in data['containers'].items()
                    if item['labels'].get('com.docker.compose.project') == project
                    and item['labels'].get('com.docker.compose.service') == 'winebot']
        labels = {'com.docker.compose.project': project, 'com.docker.compose.service': 'winebot'}
        cid = existing[0] if existing else allocate(
            project + '-winebot-1', config['WINEBOT_RUNTIME_IMAGE'], labels, running=True)
        for service in ('ingress', 'state-init'):
            if not any(item['labels'].get('com.docker.compose.project') == project
                       and item['labels'].get('com.docker.compose.service') == service
                       for item in data['containers'].values()):
                allocate(project + '-' + service + '-1', config['WINEBOT_RUNTIME_IMAGE'],
                         dict(labels, **{'com.docker.compose.service': service}),
                         running=service == 'ingress')
        scope_fault = os.environ.get('WB_TEST_STARTED_SCOPE')
        targets = {
            'PREFIX': '/wineprefix', 'HOME': '/home/winebot', 'CONFIG': '/config',
            'USERDATA': '/userdata', 'ARTIFACT': '/artifacts', 'SHARED': '/winebot-shared',
        }
        init_targets = {
            'PREFIX': '/state/prefix', 'HOME': '/state/home', 'CONFIG': '/state/config',
            'USERDATA': '/state/userdata', 'ARTIFACT': '/state/artifacts', 'SHARED': '/state/shared',
        }
        scopes = {}
        for item in data['containers'].values():
            if item['labels'].get('com.docker.compose.project') != project:
                continue
            service = item['labels'].get('com.docker.compose.service')
            mapping = targets if service == 'winebot' else init_targets if service == 'state-init' else {}
            scope = {
                'identity': ['0:0' if service == 'state-init' else '1000:1000', 'true', 'false'],
                'mounts': [['volume', config['WINEBOT_' + suffix + '_VOLUME'], destination, 'true']
                           for suffix, destination in mapping.items()],
            }
            if service == 'winebot':
                scope['mounts'].append(['tmpfs', '', '/tmp', 'true'])
            item['scope'] = scope
            scopes[service] = scope
        runtime_scope = scopes['winebot']
        mounts = runtime_scope['mounts']
        if scope_fault == 'wrong-volume':
            mounts[0][1] = 'foreign-prefix'
        elif scope_fault == 'missing-mount':
            mounts.pop(0)
        elif scope_fault == 'wrong-target':
            mounts[0][2] = '/wrong-prefix'
        elif scope_fault == 'readonly-volume':
            mounts[0][3] = 'false'
        elif scope_fault == 'duplicate-target':
            mounts.append(list(mounts[0]))
        elif scope_fault == 'foreign-bind':
            mounts.append(['bind', '', '/var/run/docker.sock', 'true'])
        elif scope_fault == 'unexpected-tmpfs':
            mounts.append(['tmpfs', '', '/userdata-other', 'true'])
        elif scope_fault == 'ingress-mount':
            scopes['ingress']['mounts'].append(list(mounts[0]))
        elif scope_fault == 'init-wrong-volume':
            scopes['state-init']['mounts'][0][1] = 'foreign-prefix'
        elif scope_fault == 'root-user':
            runtime_scope['identity'][0] = '0:0'
        elif scope_fault == 'mutable-root':
            runtime_scope['identity'][1] = 'false'
        elif scope_fault == 'privileged-runtime':
            runtime_scope['identity'][2] = 'true'
        if scope_fault in ('missing-ingress', 'missing-init', 'failed-init', 'unhealthy-ingress'):
            service = 'ingress' if scope_fault.endswith('ingress') else 'state-init'
            target = next(key for key, item in data['containers'].items()
                          if item['labels'].get('com.docker.compose.project') == project
                          and item['labels'].get('com.docker.compose.service') == service)
            if scope_fault.startswith('missing-'):
                del data['containers'][target]
            elif scope_fault == 'failed-init':
                data['containers'][target]['exit_code'] = 1
            else:
                data['containers'][target]['health'] = 'unhealthy'
        if os.environ.get('WB_TEST_STARTED_SCOPE') == 'wrong-actual-image':
            data['containers'][cid]['actual_image'] = 'sha256:' + 'd' * 64
        if os.environ.get('WB_TEST_STARTED_SCOPE') == 'duplicate-service':
            allocate(project + '-unexpected', config['WINEBOT_RUNTIME_IMAGE'], labels, running=True)
        if os.environ.get('WB_TEST_STARTED_SCOPE') == 'not-running':
            data['containers'][cid]['running'] = False
        replace_reservation('after')
        done()
    if 'down' in args:
        data['containers'] = {
            key: item for key, item in data['containers'].items()
            if item['labels'].get('com.docker.compose.project') != project
        }
        done()
    if 'ps' in args:
        done()
    done(97)
# Refuse unmodeled calls; this fake cannot hide a new provider operation.
done(97)
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    sync = executable_dir / "sync"
    sync.write_text('#!/bin/sh\n[ "${WB_TEST_SYNC_FAIL:-0}" != 1 ] || exit 42\nexec /usr/bin/sync "$@"\n')
    sync.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("WINEBOT_")}
    env.update({
        "PATH": str(executable_dir) + os.pathsep + os.environ["PATH"],
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "WB_TEST_DOCKER_LOG": str(calls),
        "WB_TEST_PROVIDER": str(state),
    })

    def command(action, options):
        return ["bash", str(ROOT / "scripts/bin/winebot-runtime"), action, "--name", "fixture", *options]

    def run(*options, action="start", inventory_failure=False, overrides=None, background=False):
        current_env = dict(env)
        if inventory_failure:
            current_env["WB_TEST_INVENTORY_FAIL"] = "1"
        current_env.update(overrides or {})
        if background:
            return subprocess.Popen(command(action, options), env=current_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return subprocess.run(
            command(action, options), env=current_env, capture_output=True,
            text=True, timeout=25, check=False,
        )

    def read_calls():
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def configuration():
        return tmp_path / "state/winebot/fixture/runtime.env"

    def provider():
        return json.loads(state.read_text())

    return SimpleNamespace(
        run=run, calls=read_calls, config=configuration, provider=provider,
        env=env, docker=docker, root=tmp_path,
    )


def up_calls(launcher):
    return [call for call in launcher.calls() if call[:1] == ["compose"] and "up" in call]


def test_local_image_requires_explicit_source_and_no_registry_access(launcher):
    assert launcher.run("--image", LOCAL_IMAGE).returncode != 0
    assert launcher.run("--local-image", LOCAL_IMAGE).returncode != 0
    assert launcher.calls() == []
    started = launcher.run("--local-image", LOCAL_IMAGE, "--source-revision", SOURCE)
    assert started.returncode == 0, started.stderr
    assert all(call[0] != "pull" for call in launcher.calls())
    assert len(up_calls(launcher)) == 1
    assert "--no-build" in up_calls(launcher)[0]
    assert up_calls(launcher)[0][up_calls(launcher)[0].index("--pull") + 1] == "never"
    before = launcher.config().read_bytes()
    assert launcher.run(action="stop").returncode == 0
    assert launcher.run().returncode == 0
    assert launcher.config().read_bytes() == before
    assert all(call[0] != "pull" for call in launcher.calls())


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"WB_TEST_LOCAL_MISSING": "1"}, "local_image_unavailable"),
    ({"WB_TEST_LOCAL_ID": "sha256:" + "c" * 64}, "local_image_identity_mismatch"),
    ({"WB_TEST_LOCAL_SOURCE": "d" * 40}, "local_image_identity_mismatch"),
    ({"WB_TEST_LOCAL_MODE": "instrumented"}, "image_mode_mismatch"),
    ({"WB_TEST_LOCAL_VERSION": "wine-10.0"}, "local_wine_version_floor"),
    ({"WB_TEST_LOCAL_VERSION": "unknown"}, "local_wine_version_invalid"),
])
def test_local_image_admission_refuses_mismatch(launcher, overrides, reason):
    result = launcher.run("--local-image", LOCAL_IMAGE, "--source-revision", SOURCE, overrides=overrides)
    assert result.returncode != 0 and "stage=" + reason in result.stderr
    assert up_calls(launcher) == []
    assert not launcher.provider()["containers"]
    assert not launcher.provider()["volumes"]
    assert all(call[0] != "pull" for call in launcher.calls())


def test_failed_volume_inventory_prevents_compose_start(launcher):
    result = launcher.run("--image", IMAGE, inventory_failure=True)
    assert any(call[:1] == ["ps"] and any("volume=" in arg for arg in call) for call in launcher.calls())
    assert result.returncode != 0
    assert "stage=volume_user_inventory_unavailable" in result.stderr
    assert up_calls(launcher) == []
    assert "WineBot ready:" not in result.stdout


def test_unpinned_image_is_rejected_before_any_docker_call(launcher):
    result = launcher.run("--image", "ghcr.io/sempersupra/winebot:stable")
    assert result.returncode != 0
    assert "stage=image_digest_required" in result.stderr
    assert launcher.calls() == []
    assert "WineBot ready:" not in result.stdout


@pytest.mark.parametrize(("options", "reason"), [
    (("--mode", "instrumented"), "mode_change_requires_new_instance"),
    (("--visual", "cv"), "visual_change_requires_new_instance"),
    (("--api-port", "8001"), "port_change_requires_new_instance"),
    (("--viewer-port", "6081"), "port_change_requires_new_instance"),
])
def test_explicit_persisted_option_conflict_is_rejected_before_provider(launcher, options, reason):
    first = launcher.run("--image", IMAGE)
    assert first.returncode == 0, first.stderr
    assert "WineBot ready:" in first.stdout
    previous_calls = launcher.calls()
    assert up_calls(launcher)
    second = launcher.run(*options)
    assert second.returncode != 0
    assert "stage=" + reason in second.stderr
    assert launcher.calls() == previous_calls
    assert "WineBot ready:" not in second.stdout


def test_second_private_root_cannot_take_over_same_instance(launcher):
    first = launcher.run("--image", IMAGE)
    assert first.returncode == 0, first.stderr
    original_credentials = launcher.config().read_bytes()
    original_provider = launcher.provider()
    previous_up = up_calls(launcher)
    second = launcher.run("--image", IMAGE, overrides={"XDG_STATE_HOME": str(launcher.root / "foreign-state")})
    assert second.returncode != 0
    assert "stage=owner_mismatch" in second.stderr
    assert launcher.provider() == original_provider
    assert launcher.config().read_bytes() == original_credentials
    assert up_calls(launcher) == previous_up


def test_copied_config_in_another_private_root_does_not_share_authority(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    copied = launcher.root / "copied-state/winebot/fixture"
    copied.mkdir(parents=True)
    config = copied / "runtime.env"
    config.write_bytes(launcher.config().read_bytes())
    config.chmod(0o600)
    before = launcher.provider()
    second = launcher.run(overrides={"XDG_STATE_HOME": str(launcher.root / "copied-state")})
    assert second.returncode != 0 and "stage=owner_mismatch" in second.stderr
    assert launcher.provider() == before


@pytest.mark.parametrize("mismatch", ["image", "actual-image", "service"])
def test_start_refuses_unexpected_same_project_container(launcher, mismatch):
    assert launcher.run("--image", IMAGE).returncode == 0
    state_path = Path(launcher.env["WB_TEST_PROVIDER"])
    before = launcher.provider()
    workload = next(item for item in before["containers"].values() if item["running"])
    if mismatch == "image":
        workload["image"] = IMAGE[:-1] + "1"
    elif mismatch == "actual-image":
        workload["actual_image"] = "sha256:" + "d" * 64
    else:
        workload["labels"]["com.docker.compose.service"] = "unexpected"
    state_path.write_text(json.dumps(before))
    previous_up = up_calls(launcher)
    previous_calls = len(launcher.calls())
    rejected = launcher.run()
    assert rejected.returncode != 0
    assert "stage=project_identity_mismatch" in rejected.stderr
    assert up_calls(launcher) == previous_up
    assert "WineBot ready:" not in rejected.stdout
    assert launcher.provider()["volumes"] == before["volumes"]
    assert launcher.provider()["containers"] == before["containers"]
    for call in launcher.calls()[previous_calls:]:
        assert call[0] not in ("stop", "kill", "exec")
        assert not (call[0] == "compose" and "down" in call)


@pytest.mark.parametrize(("service", "fault"), [
    ("winebot", "wrong-volume"), ("winebot", "wrong-target"),
    ("winebot", "root-user"), ("winebot", "foreign-bind"),
    ("ingress", "unexpected-volume"), ("state-init", "readonly-volume"),
])
def test_start_refuses_preexisting_scope_mismatch_before_volume_or_compose(launcher, service, fault):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    workload = next(item for item in before["containers"].values()
                    if item["labels"].get("com.docker.compose.service") == service)
    scope = workload["scope"]
    if fault == "wrong-volume":
        scope["mounts"][0][1] = "foreign-prefix"
    elif fault == "wrong-target":
        scope["mounts"][0][2] = "/wrong-prefix"
    elif fault == "root-user":
        scope["identity"][0] = "0:0"
    elif fault == "foreign-bind":
        scope["mounts"].append(["bind", "", "/var/run/docker.sock", "true"])
    elif fault == "unexpected-volume":
        scope["mounts"].append(["volume", "foreign-prefix", "/foreign", "true"])
    elif fault == "readonly-volume":
        scope["mounts"][0][3] = "false"
    Path(launcher.env["WB_TEST_PROVIDER"]).write_text(json.dumps(before))
    previous_up = up_calls(launcher)
    previous_calls = len(launcher.calls())
    rejected = launcher.run()
    assert rejected.returncode != 0
    assert "stage=project_scope_mismatch" in rejected.stderr
    assert "WineBot ready:" not in rejected.stdout
    assert up_calls(launcher) == previous_up
    after = launcher.provider()
    assert after["containers"] == before["containers"]
    assert after["volumes"] == before["volumes"]
    for call in launcher.calls()[previous_calls:]:
        assert call[0] not in ("stop", "kill", "exec", "volume")
        assert not (call[0] == "compose" and "down" in call)


@pytest.mark.parametrize("service", ["winebot", "ingress", "state-init"])
def test_start_refuses_duplicate_preexisting_service_before_volume_or_compose(launcher, service):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    source = next(item for item in before["containers"].values()
                  if item["labels"].get("com.docker.compose.service") == service)
    duplicate_cid = "f" * 64
    assert duplicate_cid not in before["containers"]
    before["containers"][duplicate_cid] = dict(source, name="duplicate-fixture")
    Path(launcher.env["WB_TEST_PROVIDER"]).write_text(json.dumps(before))
    previous_up = up_calls(launcher)
    previous_calls = len(launcher.calls())
    rejected = launcher.run()
    assert rejected.returncode != 0
    assert "stage=project_service_duplicate" in rejected.stderr
    assert "WineBot ready:" not in rejected.stdout
    assert up_calls(launcher) == previous_up
    after = launcher.provider()
    assert after["containers"] == before["containers"]
    assert after["volumes"] == before["volumes"]
    for call in launcher.calls()[previous_calls:]:
        assert call[0] not in ("stop", "kill", "exec", "volume")
        assert not (call[0] == "compose" and "down" in call)
        assert not (call[0] == "rm" and duplicate_cid in call)


@pytest.mark.parametrize(("late_kind", "reason"), [
    ("same-image", "volume_user_not_preflighted"),
    ("wrong-image", "foreign_volume_user"),
])
def test_start_refuses_late_same_project_volume_user(launcher, late_kind, reason):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    prior_up = up_calls(launcher)
    previous_calls = len(launcher.calls())
    rejected = launcher.run(overrides={"WB_TEST_LATE_VOLUME_USER": late_kind})
    assert rejected.returncode != 0
    assert "stage=" + reason in rejected.stderr
    assert "WineBot ready:" not in rejected.stdout
    assert up_calls(launcher) == prior_up
    after = launcher.provider()
    assert after["volumes"] == before["volumes"]
    assert all(after["containers"][cid] == item for cid, item in before["containers"].items())
    assert any(item["name"] == "late-fixture" and item["running"] for item in after["containers"].values())
    for call in launcher.calls()[previous_calls:]:
        assert call[0] not in ("stop", "kill", "exec")
        assert not (call[0] == "compose" and "down" in call)


def test_start_refuses_owner_image_drift(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    marker = next(item for item in before["containers"].values()
                  if item["labels"].get("io.winebot.control.kind") == "owner")
    marker["actual_image"] = "sha256:" + "d" * 64
    Path(launcher.env["WB_TEST_PROVIDER"]).write_text(json.dumps(before))
    prior_up = up_calls(launcher)
    rejected = launcher.run()
    assert rejected.returncode != 0 and "stage=owner_image_identity_mismatch" in rejected.stderr
    assert up_calls(launcher) == prior_up
    assert launcher.provider() == before


def test_stop_refuses_wrong_actual_image_despite_matching_requested_reference(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    cid = next(key for key, item in before["containers"].items() if item["running"])
    before["containers"][cid]["actual_image"] = "sha256:" + "d" * 64
    Path(launcher.env["WB_TEST_PROVIDER"]).write_text(json.dumps(before))
    prior_calls = len(launcher.calls())
    rejected = launcher.run(action="stop")
    assert rejected.returncode != 0 and "stage=termination_unknown_restart_blocked" in rejected.stderr
    assert launcher.provider()["containers"][cid] == before["containers"][cid]
    assert launcher.provider()["volumes"] == before["volumes"]
    for call in launcher.calls()[prior_calls:]:
        assert not (call[0] in ("stop", "kill", "exec") and cid in call)
        assert not (call[0] == "compose" and "down" in call)
    assert "stage=admission_blocked" in launcher.run().stderr


@pytest.mark.parametrize("kind", ["owner", "stop"])
@pytest.mark.parametrize("phase", ["stop-before", "stop-after"])
def test_stop_refuses_replaced_reservation(launcher, kind, phase):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    foreign_id = "f" * 64
    foreign = {
        "name": "unrelated-fixture",
        "image": IMAGE,
        "actual_image": "sha256:" + "c" * 64,
        "labels": {
            "com.docker.compose.project": "unrelated",
            "com.docker.compose.service": "winebot",
        },
        "running": True,
    }
    before["containers"][foreign_id] = foreign
    Path(launcher.env["WB_TEST_PROVIDER"]).write_text(json.dumps(before))
    offset = len(launcher.calls())
    rejected = launcher.run(action="stop", overrides={
        "WB_TEST_RESERVATION_REPLACE": kind + ":" + phase,
    })
    assert rejected.returncode != 0
    assert "stage=termination_unknown_restart_blocked" in rejected.stderr
    state = launcher.provider()
    assert state["reservation_replaced"] in state["containers"]
    assert state["containers"][foreign_id] == foreign
    assert state["volumes"] == before["volumes"]
    assert (launcher.config().parent / "admission.blocked").is_dir()
    assert (launcher.config().parent / "stop.requested").is_dir()
    calls = launcher.calls()[offset:]
    assert not any(call[0] == "rm" for call in calls)
    assert not any(call[0] == "compose" and "down" in call for call in calls)
    assert not any(call[0] in ("stop", "kill", "exec") and foreign_id in call for call in calls)
    if phase == "stop-before":
        assert not any(call[0] in ("stop", "kill", "exec") for call in calls)
    else:
        assert sum(call[0] == "stop" for call in calls) == 1
    assert "stage=admission_blocked" in launcher.run().stderr


def test_stop_persistence_failure_does_not_suppress_engine_termination(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    stopped = launcher.run(action="stop", overrides={"WB_TEST_SYNC_FAIL": "1"})
    assert stopped.returncode != 0
    assert "stage=stop_latch_unknown_restart_blocked" in stopped.stderr
    assert any(call[:1] == ["stop"] for call in launcher.calls())
    assert not any(item["running"] for item in launcher.provider()["containers"].values())
    assert "stage=admission_blocked" in launcher.run().stderr


def test_failed_wine_quiesce_still_terminates_and_blocks_restart(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    before = launcher.provider()
    workload = next(key for key, item in before["containers"].items() if item["running"])
    stopped = launcher.run(action="stop", overrides={"WB_TEST_QUIESCE_FAIL": "1"})
    assert stopped.returncode != 0
    assert "stage=stopped_unclean_restart_blocked" in stopped.stderr
    calls = launcher.calls()
    assert any(call[:1] == ["exec"] and call[1] == workload for call in calls)
    assert any(call[:1] == ["stop"] and call[-1] == workload for call in calls)
    assert workload not in launcher.provider()["containers"]
    assert launcher.provider()["volumes"] == before["volumes"]
    assert (launcher.config().parent / "admission.blocked").is_dir()
    assert any(item["labels"].get("io.winebot.control.kind") == "stop" for item in launcher.provider()["containers"].values())
    prior_up = up_calls(launcher)
    restarted = launcher.run()
    assert restarted.returncode != 0 and "stage=admission_blocked" in restarted.stderr
    assert up_calls(launcher) == prior_up


def test_engine_stop_failure_uses_exact_cid_kill_fallback(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    workload = next(key for key, item in launcher.provider()["containers"].items() if item["running"])
    stopped = launcher.run(action="stop", overrides={"WB_TEST_STOP_FAIL": "1", "WB_TEST_QUIESCE_FAIL": "1"})
    assert stopped.returncode != 0
    assert "stage=stopped_unclean_restart_blocked" in stopped.stderr
    assert any(call == ["kill", workload] for call in launcher.calls())
    assert workload not in launcher.provider()["containers"]


def test_unconfirmed_engine_termination_keeps_stop_and_admission_blocked(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    stopped = launcher.run(action="stop", overrides={"WB_TEST_STOP_FAIL": "1", "WB_TEST_KILL_FAIL": "1"})
    assert stopped.returncode != 0
    assert "stage=termination_unknown_restart_blocked" in stopped.stderr
    assert any(item["running"] for item in launcher.provider()["containers"].values())
    assert not any(call[:1] == ["compose"] and "down" in call for call in launcher.calls())
    assert "stage=admission_blocked" in launcher.run().stderr


def test_clean_stop_preserves_owner_and_volumes_for_saved_name_restart(launcher):
    assert launcher.run("--image", IMAGE).returncode == 0
    first = launcher.provider()
    credentials = launcher.config().read_bytes()
    stopped = launcher.run(action="stop")
    assert stopped.returncode == 0, stopped.stderr
    remaining = launcher.provider()
    assert remaining["volumes"] == first["volumes"] and len(remaining["volumes"]) == 6
    assert len(remaining["containers"]) == 1
    assert next(iter(remaining["containers"].values()))["labels"]["io.winebot.control.kind"] == "owner"
    assert not (launcher.config().parent / "stop.requested").exists()
    restarted = launcher.run()
    assert restarted.returncode == 0, restarted.stderr
    assert launcher.config().read_bytes() == credentials
    assert len(up_calls(launcher)) == 2


def test_stop_during_start_latches_then_kills_late_scoped_workload(launcher):
    entered, release = launcher.root / "up-entered", launcher.root / "up-release"
    starting = launcher.run("--image", IMAGE, background=True, overrides={
        "WB_TEST_UP_ENTERED": str(entered), "WB_TEST_UP_RELEASE": str(release),
    })
    try:
        deadline = time.monotonic() + 15
        while not entered.exists():
            assert starting.poll() is None, starting.communicate()
            assert time.monotonic() < deadline, "startup did not reach the controlled provider operation"
            time.sleep(0.01)
        stopped = launcher.run(action="stop")
        assert stopped.returncode != 0
        assert "stage=stop_pending_start_restart_blocked" in stopped.stderr
        assert "operation_in_progress" not in stopped.stderr
        assert (launcher.config().parent / "stop.requested").is_dir()
        release.touch()
        stdout, stderr = starting.communicate(timeout=15)
        assert starting.returncode != 0
        assert "stage=start_interrupted_restart_blocked" in stderr
        assert "WineBot ready:" not in stdout
        assert not any(item["running"] for item in launcher.provider()["containers"].values())
        assert any(call[:1] == ["stop"] for call in launcher.calls()), "late runtime must receive host termination"
        prior_up = up_calls(launcher)
        assert "stage=admission_blocked" in launcher.run().stderr
        assert up_calls(launcher) == prior_up
    finally:
        release.touch()
        if starting.poll() is None:
            starting.kill()
            starting.communicate(timeout=5)


def test_stop_before_operation_reservation_prevents_late_admission(launcher):
    entered, release = launcher.root / "op-entered", launcher.root / "op-release"
    starting = launcher.run("--image", IMAGE, background=True, overrides={
        "WB_TEST_OP_ENTERED": str(entered), "WB_TEST_OP_RELEASE": str(release),
    })
    try:
        deadline = time.monotonic() + 15
        while not entered.exists():
            assert starting.poll() is None, starting.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not any(item["labels"].get("io.winebot.control.kind") == "operation" for item in launcher.provider()["containers"].values())
        stopped = launcher.run(action="stop")
        assert stopped.returncode != 0
        assert "stage=stop_pending_start_restart_blocked" in stopped.stderr
        release.touch()
        stdout, stderr = starting.communicate(timeout=15)
        assert starting.returncode != 0 and "stage=admission_blocked" in stderr
        assert "WineBot ready:" not in stdout
        assert up_calls(launcher) == [], "a start predating STOP must not submit a late Compose admission"
        assert "stage=admission_blocked" in launcher.run().stderr
    finally:
        release.touch()
        if starting.poll() is None:
            starting.kill()
            starting.communicate(timeout=5)


def test_lost_start_reservation_is_not_automatically_stolen(launcher):
    entered, release = launcher.root / "crash-entered", launcher.root / "crash-release"
    starting = launcher.run("--image", IMAGE, background=True, overrides={
        "WB_TEST_UP_ENTERED": str(entered), "WB_TEST_UP_RELEASE": str(release),
    })
    try:
        deadline = time.monotonic() + 15
        while not entered.exists():
            assert starting.poll() is None, starting.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        # Kill the owning launcher only; its provider effect is deliberately
        # ambiguous. The daemon-side operation reservation must survive.
        starting.kill()
        release.touch()
        starting.communicate(timeout=15)
        prior_up = up_calls(launcher)
        again = launcher.run()
        assert again.returncode != 0
        assert "stage=operation_reserved_or_unknown" in again.stderr
        assert up_calls(launcher) == prior_up
        assert any(item["labels"].get("io.winebot.control.kind") == "operation" for item in launcher.provider()["containers"].values())
    finally:
        release.touch()
        if starting.poll() is None:
            starting.kill()
            starting.communicate(timeout=5)


@pytest.fixture
def readiness(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "winebot_runtime_ready_test", ROOT / "scripts/diagnostics/runtime-ready.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "Path", lambda _path: SimpleNamespace(read_text=lambda: "synthetic-token\n"))
    return module


@pytest.mark.parametrize(("body", "expected"), [
    ({"status": "ok", "invariants_ok": True}, 0),
    ({"status": "degraded", "invariants_ok": True}, 1),
    ({"status": "ok", "invariants_ok": False}, 1),
    ({"status": "ok", "invariants_ok": "true"}, 1),
    ({"status": "ok"}, 1),
    (["not-a-health-object"], 1),
])
def test_readiness_checks_http_200_payload_not_only_reachability(readiness, monkeypatch, capsys, body, expected):
    response = io.BytesIO(json.dumps(body).encode())
    response.status = 200

    def open_health(request, timeout):
        assert request.full_url == "http://127.0.0.1:8000/health"
        assert request.get_header("X-api-key") == "synthetic-token"
        assert timeout == 7
        return response

    monkeypatch.setattr(readiness.urllib.request, "urlopen", open_health)
    assert readiness.main() == expected
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_readiness_service_failure_is_closed_and_never_echoed(readiness, monkeypatch, capsys):
    def unavailable(*_args, **_kwargs):
        raise OSError("SYNTHETIC_PRIVATE_SERVICE_DETAIL")

    monkeypatch.setattr(readiness.urllib.request, "urlopen", unavailable)
    assert readiness.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("kind", ["owner", "operation"])
@pytest.mark.parametrize("phase", ["before", "after"])
def test_start_refuses_replaced_reservation(launcher, kind, phase):
    rejected = launcher.run("--image", IMAGE, overrides={
        "WB_TEST_RESERVATION_REPLACE": kind + ":" + phase,
    })
    assert rejected.returncode != 0
    assert "stage=reservation_continuity_unknown_restart_blocked" in rejected.stderr
    assert "WineBot ready:" not in rejected.stdout
    state = launcher.provider()
    replacement = state["reservation_replaced"]
    assert replacement in state["containers"]
    assert (launcher.config().parent / "admission.blocked").is_dir()
    assert len(up_calls(launcher)) == (1 if phase == "after" else 0)
    assert not any(call[0] in ("stop", "kill", "exec", "rm") for call in launcher.calls())
    assert not any(call[0] == "compose" and "down" in call for call in launcher.calls())
    assert "stage=admission_blocked" in launcher.run().stderr


@pytest.mark.parametrize("mismatch", [
    "wrong-actual-image", "duplicate-service", "not-running", "missing-ingress",
    "missing-init", "failed-init", "unhealthy-ingress",
    "wrong-volume", "missing-mount", "wrong-target", "readonly-volume",
    "duplicate-target", "foreign-bind", "unexpected-tmpfs", "ingress-mount",
    "init-wrong-volume", "root-user", "mutable-root", "privileged-runtime",
    "scope-inspect-failed",
])
def test_unverified_started_scope_does_not_grant_ready_or_retry(launcher, mismatch):
    result = launcher.run("--image", IMAGE, overrides={"WB_TEST_STARTED_SCOPE": mismatch})
    assert result.returncode != 0
    assert "stage=started_scope_unknown_restart_blocked" in result.stderr
    assert "WineBot ready:" not in result.stdout
    assert (launcher.config().parent / "admission.blocked").is_dir()
    assert any(item["labels"].get("io.winebot.control.kind") == "operation"
               for item in launcher.provider()["containers"].values())
    assert not any(call[0] in ("stop", "kill", "exec") for call in launcher.calls())
    assert not any(call[0] == "compose" and "down" in call for call in launcher.calls())
    before = up_calls(launcher)
    assert "stage=admission_blocked" in launcher.run().stderr
    assert up_calls(launcher) == before
