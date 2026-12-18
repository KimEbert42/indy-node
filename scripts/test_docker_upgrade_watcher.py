"""
Exercises docker_upgrade_watcher.py against a *real* docker/docker-compose
daemon - the watcher's whole job is orchestrating `docker compose`, so
mocking subprocess.run would just test the mock. Requires a docker socket:

    docker build -f Dockerfile.test-upgrade-watcher -t indy-node-upgrade-watcher-test:local .
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
        indy-node-upgrade-watcher-test:local \
        python3 -m pytest -l -vv scripts/test_docker_upgrade_watcher.py

See indy-node/CLAUDE.md for the equivalent pattern used to test
Upgrader's own (now-removed) in-node docker orchestration.

The "node" being upgraded is a trivial alpine placeholder, not the real
indy-node image - these tests only check `docker inspect`'s container
state/image and the watcher's own upgrade_log parsing / statefile, never
anything node-protocol-specific.
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import docker_upgrade_watcher as watcher  # noqa: E402

CONTAINER_NAME = 'indy-node'


def _run(*args, **kwargs):
    kwargs.setdefault('capture_output', True)
    kwargs.setdefault('text', True)
    kwargs.setdefault('timeout', 60)
    return subprocess.run(list(args), **kwargs)


def _docker_available():
    try:
        return _run('docker', 'info').returncode == 0
    except Exception:
        return False


requires_real_docker = pytest.mark.skipif(
    not _docker_available(),
    reason='no docker socket available (mount /var/run/docker.sock to run this)')


def _build_fake_image(tag, dockerfile_body):
    build_dir = tempfile.mkdtemp(prefix='fake-node-build-')
    try:
        with open(os.path.join(build_dir, 'Dockerfile'), 'w') as f:
            f.write(dockerfile_body)
        result = _run('docker', 'build', '-t', tag, build_dir, timeout=120)
        assert result.returncode == 0, 'failed to build {}: {}'.format(tag, result.stderr)
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


@pytest.fixture(scope='module')
def fake_node_images():
    images = {
        'v1': 'fake-node-watcher-test:v1',
        'v2': 'fake-node-watcher-test:v2',
        'crash': 'fake-node-watcher-test:crash',
    }
    _build_fake_image(images['v1'], 'FROM alpine:3.19\nCMD ["sleep", "3600"]\n')
    _build_fake_image(images['v2'], 'FROM alpine:3.19\nLABEL fake_node_version=2\nCMD ["sleep", "3600"]\n')
    _build_fake_image(images['crash'], 'FROM alpine:3.19\nCMD ["sh", "-c", "exit 1"]\n')
    yield images
    for tag in images.values():
        _run('docker', 'rmi', '-f', tag)


@pytest.fixture
def compose_project(fake_node_images):
    project_dir = tempfile.mkdtemp(prefix='fake-node-compose-')
    compose_path = os.path.join(project_dir, 'docker-compose.yaml')

    with open(compose_path, 'w') as f:
        f.write(
            'services:\n'
            '  indy-node:\n'
            '    image: {}\n'
            '    container_name: {}\n'
            '    pull_policy: never\n'
            '    restart: "no"\n'.format(fake_node_images['v1'], CONTAINER_NAME)
        )
    _run('docker', 'compose', '--project-directory', project_dir, 'up', '-d', 'indy-node', timeout=30)

    yield project_dir

    _run('docker', 'compose', '--project-directory', project_dir, 'down', '-t', '1', timeout=30)
    _run('docker', 'rmi', '-f', 'indy-node-rollback')
    shutil.rmtree(project_dir, ignore_errors=True)


def _write_upgrade_log(path, rows):
    with open(path, 'w', newline='') as f:
        csv.writer(f, delimiter='\t').writerows(rows)


def _started_row(upgrade_id, image_name):
    return ['2026-11-24 00:00:00.000000', 'started', '2026-11-24 00:00:00+00:00',
            '1.2.3', upgrade_id, 'indy-node', image_name]


def _make_args(upgrade_log, compose_dir, state_file, health_timeout=15):
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docker-upgrade.sh')
    return watcher.parse_args([
        '--upgrade-log', upgrade_log,
        '--compose-dir', compose_dir,
        '--state-file', state_file,
        '--upgrade-script', script_path,
        '--health-timeout', str(health_timeout),
        '--once',
    ])


def _running_image(container_name=CONTAINER_NAME):
    result = _run('docker', 'inspect', '--format', '{{.Config.Image}}', container_name)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _container_state(container_name=CONTAINER_NAME):
    result = _run('docker', 'inspect', '--format', '{{.State.Status}}', container_name)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def test_find_pending_upgrade_ignores_resolved(tmp_path):
    log = str(tmp_path / 'upgrade_log')
    _write_upgrade_log(log, [
        _started_row('id-1', 'img:v1'),
        ['2026-11-24 00:01:00.000000', 'succeeded', '2026-11-24 00:00:00+00:00',
         '1.2.3', 'id-1', 'indy-node', 'img:v1'],
        _started_row('id-2', 'img:v2'),
    ])
    pending = watcher.find_pending_upgrade(log)
    assert pending == {'upgrade_id': 'id-2', 'image_name': 'img:v2'}


def test_find_pending_upgrade_no_file(tmp_path):
    assert watcher.find_pending_upgrade(str(tmp_path / 'missing')) is None


@requires_real_docker
def test_watcher_performs_swap_happy_path(fake_node_images, compose_project):
    project_dir = compose_project
    assert _running_image() == fake_node_images['v1']

    upgrade_log = os.path.join(project_dir, 'upgrade_log')
    state_file = os.path.join(project_dir, 'watcher-state.json')
    _write_upgrade_log(upgrade_log, [_started_row('id-1', fake_node_images['v2'])])

    args = _make_args(upgrade_log, project_dir, state_file)
    watcher.poll_once(args, watcher.load_handled_ids(state_file))

    assert _running_image() == fake_node_images['v2']
    assert _container_state() == 'running'
    assert 'id-1' in watcher.load_handled_ids(state_file)


@requires_real_docker
def test_watcher_rolls_back_on_health_check_failure(fake_node_images, compose_project):
    project_dir = compose_project
    assert _running_image() == fake_node_images['v1']

    upgrade_log = os.path.join(project_dir, 'upgrade_log')
    state_file = os.path.join(project_dir, 'watcher-state.json')
    _write_upgrade_log(upgrade_log, [_started_row('id-1', fake_node_images['crash'])])

    args = _make_args(upgrade_log, project_dir, state_file, health_timeout=6)
    watcher.poll_once(args, watcher.load_handled_ids(state_file))

    assert _running_image() == fake_node_images['v1']
    assert _container_state() == 'running'
    assert 'id-1' in watcher.load_handled_ids(state_file)


@requires_real_docker
def test_watcher_pull_failure_leaves_container_untouched(compose_project):
    project_dir = compose_project

    upgrade_log = os.path.join(project_dir, 'upgrade_log')
    state_file = os.path.join(project_dir, 'watcher-state.json')
    missing_image = 'indy-node-watcher-test-nonexistent:does-not-exist'
    _write_upgrade_log(upgrade_log, [_started_row('id-1', missing_image)])

    args = _make_args(upgrade_log, project_dir, state_file)
    watcher.poll_once(args, watcher.load_handled_ids(state_file))

    assert _container_state() == 'running'
    assert 'id-1' in watcher.load_handled_ids(state_file)
    # compose file must be reverted to the original image, not left pointing
    # at the unreachable one
    with open(os.path.join(project_dir, 'docker-compose.yaml')) as f:
        assert missing_image not in f.read()


@requires_real_docker
def test_watcher_does_not_reswap_already_handled_upgrade_id(fake_node_images, compose_project):
    project_dir = compose_project

    upgrade_log = os.path.join(project_dir, 'upgrade_log')
    state_file = os.path.join(project_dir, 'watcher-state.json')
    with open(state_file, 'w') as f:
        json.dump({'handled': ['id-1']}, f)
    _write_upgrade_log(upgrade_log, [_started_row('id-1', fake_node_images['v2'])])

    args = _make_args(upgrade_log, project_dir, state_file)
    watcher.poll_once(args, watcher.load_handled_ids(state_file))

    # id-1 was already marked handled before this poll - no swap should run
    assert _running_image() == fake_node_images['v1']
