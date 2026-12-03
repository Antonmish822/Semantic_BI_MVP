#!/usr/bin/env python3
"""One-time operator baseline initialization; never exposed through forced SSH."""
import argparse
import fcntl
import os
from pathlib import Path
from runpy import run_path
import sys
import json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('environment', choices=('dev', 'prod'))
    parser.add_argument('--reconcile', action='store_true',
                        help='explicitly allow aligning existing containers to the current env')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Run as root on the VPS')
    receiver = run_path('/usr/local/sbin/semantic-bi-receive-dev')
    profile = receiver[args.environment + '_profile']()
    profile.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (profile.state / 'deploy.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            controller = receiver['Controller'](profile, receiver['run'],
                                                receiver['check_database_access'], receiver['wait_ready'])
            print(json.dumps(controller.bootstrap(reconcile=args.reconcile), sort_keys=True))
    except Exception as error:
        print(str(error) if isinstance(error, receiver['ConfigurationError']) else
              'Baseline initialization failed; diagnostics suppressed to protect secrets', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
