#!/usr/bin/env python3
"""
Reference Option B watcher: polls an indy-node's `upgrade_log` for a Docker
image upgrade the node has scheduled-and-started, and performs the actual
`docker compose` swap from outside the node's own container.

See ai/plans/current/20261124-docker-upgrade-option-b-watcher.md (indy-node
repo) for the full design. In short: indy-node's own process and image never
call `docker` and never hold /var/run/docker.sock - this script is meant to
run as its own, operator-owned container (see Dockerfile.upgrade-watcher and
docker-compose.upgrade-watcher.example.yaml), mounting:

  - the node's `indy-data` volume, READ-ONLY, so it can read `upgrade_log`
  - the compose project directory, read-write, so it can rewrite `image:`
  - /var/run/docker.sock, so it can run `docker compose`/`docker inspect`
  - its OWN separate volume for `--state-file`, so a restart doesn't re-act
    on an upgrade_id it already handled

It deliberately does not import anything from indy_node/indy_common/plenum -
this is meant to be a small, independent image, not dependent on the node's
own (much heavier) dependency tree. It parses the upgrade_log's tab-delimited
rows itself; the format (ts, ev_type, when, version, upgrade_id, pkg_name,
image_name) is written by indy_node.server.action_log.ActionLog and is
treated here as a stable-enough-to-parse append-only log, not re-derived from
that module.

This script never talks back to the node - the node verifies success/failure
of the swap itself, on its own next restart, by comparing its own
INDY_NODE_IMAGE_REF against the upgrade txn's image (see
indy_node/server/upgrader.py:_did_docker_upgrade_succeed).
"""
import argparse
import csv
import json
import logging
import os
import subprocess
import sys
import time

RESOLVED_EVENTS = ('succeeded', 'failed', 'cancelled')

logging.basicConfig(
    level=os.environ.get('LOG_LEVEL', 'INFO'),
    format='%(asctime)s %(levelname)s %(message)s',
)
logger = logging.getLogger('docker_upgrade_watcher')


def find_pending_upgrade(upgrade_log_path):
    """
    Returns {'upgrade_id': ..., 'image_name': ...} for the most recent
    'started' row that names a Docker image and has no later row (any event
    type) recording the same upgrade_id as resolved - or None if there's
    nothing pending.
    """
    if not os.path.isfile(upgrade_log_path):
        return None

    rows = []
    with open(upgrade_log_path, newline='') as f:
        for row in csv.reader(f, delimiter='\t'):
            if row:
                rows.append(row)

    resolved_ids = set()
    for row in rows:
        if len(row) > 4 and row[1] in RESOLVED_EVENTS:
            resolved_ids.add(row[4])

    for row in reversed(rows):
        if len(row) < 7 or row[1] != 'started':
            continue
        upgrade_id, image_name = row[4], row[6]
        if not image_name or upgrade_id in resolved_ids:
            continue
        return {'upgrade_id': upgrade_id, 'image_name': image_name}
    return None


def load_handled_ids(state_file):
    try:
        with open(state_file) as f:
            return set(json.load(f).get('handled', []))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def mark_handled(state_file, upgrade_id, handled_ids):
    handled_ids.add(upgrade_id)
    tmp = state_file + '.tmp'
    os.makedirs(os.path.dirname(state_file) or '.', exist_ok=True)
    with open(tmp, 'w') as f:
        json.dump({'handled': sorted(handled_ids)}, f)
    os.replace(tmp, state_file)


def perform_swap(upgrade_script, image_name, upgrade_entry, compose_dir, health_timeout):
    logger.info("Starting swap to %s via %s", image_name, upgrade_script)
    result = subprocess.run(
        [upgrade_script, image_name, upgrade_entry, compose_dir, str(health_timeout)],
        capture_output=True, text=True,
    )
    for line in result.stdout.splitlines():
        logger.info("[docker-upgrade.sh] %s", line)
    for line in result.stderr.splitlines():
        logger.warning("[docker-upgrade.sh] %s", line)
    if result.returncode == 0:
        logger.info("Swap to %s completed (script exit 0)", image_name)
    else:
        logger.error("Swap to %s failed (script exit %d)", image_name, result.returncode)
    return result.returncode == 0


def poll_once(args, handled_ids):
    pending = find_pending_upgrade(args.upgrade_log)
    if pending is None:
        logger.debug("No pending Docker upgrade")
        return
    upgrade_id, image_name = pending['upgrade_id'], pending['image_name']
    if upgrade_id in handled_ids:
        logger.debug("upgrade_id %s already handled, skipping", upgrade_id)
        return

    logger.info("Detected pending Docker upgrade %s -> %s", upgrade_id, image_name)
    perform_swap(args.upgrade_script, image_name, args.upgrade_entry,
                 args.compose_dir, args.health_timeout)
    # Marked handled regardless of outcome: this watcher does not retry a
    # swap it already attempted for a given upgrade_id. A stuck/failed swap
    # needs operator attention (same as the old in-node mechanism did on
    # unrecoverable failure); clear the id from --state-file to force a retry.
    mark_handled(args.state_file, upgrade_id, handled_ids)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--upgrade-log', default=os.environ.get(
        'UPGRADE_LOG_PATH',
        '/var/lib/indy/{}/data/{}/upgrade_log'.format(
            os.environ.get('NETWORK_NAME', 'sandbox'),
            os.environ.get('NODE_NAME', ''))))
    p.add_argument('--compose-dir', default=os.environ.get('COMPOSE_PROJECT_DIR', '/opt/indy-node'))
    p.add_argument('--upgrade-entry', default=os.environ.get('UPGRADE_ENTRY', 'indy-node'))
    p.add_argument('--health-timeout', type=int, default=int(os.environ.get('HEALTH_TIMEOUT', '30')))
    p.add_argument('--poll-interval', type=float, default=float(os.environ.get('POLL_INTERVAL', '10')))
    p.add_argument('--state-file', default=os.environ.get('STATE_FILE', '/var/lib/indy-upgrade-watcher/state.json'))
    p.add_argument('--upgrade-script', default=os.environ.get(
        'UPGRADE_SCRIPT',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docker-upgrade.sh')))
    p.add_argument('--once', action='store_true', help='Run a single poll iteration and exit (for tests)')
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    handled_ids = load_handled_ids(args.state_file)
    logger.info("Watching %s (poll every %ss)", args.upgrade_log, args.poll_interval)

    if args.once:
        poll_once(args, handled_ids)
        return 0

    while True:
        try:
            poll_once(args, handled_ids)
        except Exception:
            logger.exception("Error while polling for a pending upgrade")
        time.sleep(args.poll_interval)


if __name__ == '__main__':
    sys.exit(main())
