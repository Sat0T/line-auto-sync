"""A bounded management-only heartbeat; no LINE, database, or network access."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
import time

PURPOSE = 'management-only'
WORK_SECONDS = 30
HARD_SECONDS = 45
STOP_UPPER_SECONDS = 50
INTERVAL_SECONDS = 5


def stamp():
    return datetime.now(timezone(timedelta(hours=9))).isoformat(timespec='microseconds')


def new_json(path, value):
    with os.fdopen(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
        json.dump(value, out, sort_keys=True)
        out.write('\n'); out.flush(); os.fsync(out.fileno())


def read_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise RuntimeError('management_file_not_verified')
    return json.loads(path.read_text(encoding='utf-8'))


def event(base, phase):
    path = base / 'management.jsonl'
    with os.fdopen(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND |
                           getattr(os, 'O_NOFOLLOW', 0), 0o600), 'a') as out:
        out.write(json.dumps({'at_jst': stamp(), 'event': phase}) + '\n')
        out.flush(); os.fsync(out.fileno())


def expected_plan(helper):
    return {'version': 1, 'purpose': PURPOSE, 'work_seconds': WORK_SECONDS,
            'hard_seconds': HARD_SECONDS, 'stop_upper_seconds': STOP_UPPER_SECONDS,
            'interval_seconds': INTERVAL_SECONDS, 'external_send': False, 'line_access': False,
            'helper_sha256': hashlib.sha256(helper.read_bytes()).hexdigest()}


def check_plan(base):
    helper = base / 'tools/management_probe.py'
    if base.is_symlink() or (base / 'tools').is_symlink() or helper.is_symlink() or not helper.is_file():
        raise RuntimeError('management_helper_not_verified')
    plan = read_json(base / 'plan.json')
    if plan != expected_plan(helper):
        raise RuntimeError('management_plan_changed')
    return plan


def prepare(base):
    if base.exists() or base.is_symlink():
        raise RuntimeError('new_management_base_required')
    base.mkdir(mode=0o700)
    (base / 'tools').mkdir(mode=0o700)
    helper = base / 'tools/management_probe.py'
    with helper.open('xb') as out:
        out.write(Path(__file__).read_bytes())
    new_json(base / 'plan.json', expected_plan(helper))
    label = 'com.sat0t.line-auto-sync.' + base.name.removeprefix('las-')
    spec = {'Label': label, 'UserName': 'mobile', 'RunAtLoad': True, 'KeepAlive': False,
            'Umask': 0o077, 'ExitTimeOut': 5, 'EnvironmentVariables': {'HOME': '/var/mobile'},
            'ProgramArguments': ['/var/jb/usr/bin/python3', str(helper), 'supervise', '--base', str(base)]}
    with (base / 'worker.plist').open('xb') as out:
        out.write(plistlib.dumps(spec))
    event(base, 'prepared')
    return {'prepared': True, 'purpose': PURPOSE, 'started': False, 'external_send': False}


def status(base):
    check_plan(base)
    finished = read_json(base / 'finished.json') if (base / 'finished.json').exists() else None
    return {'purpose': PURPOSE, 'supervisor_started': (base / 'supervisor-started.json').exists(),
            'worker_started': (base / 'worker-started.json').exists(),
            'stop_requested': (base / 'stop-request.json').exists(), 'finished': finished,
            'window': read_json(base / 'run-window.json') if (base / 'run-window.json').exists() else None,
            'external_send': False, 'line_access': False}


def arm(base):
    check_plan(base)
    if any((base / name).exists() for name in ('stop-request.json', 'supervisor-started.json', 'finished.json')):
        raise RuntimeError('management_run_already_claimed_or_stopped')
    now = time.time()
    new_json(base / 'run-window.json', {'purpose': PURPOSE, 'armed_at_jst': stamp(),
             'started_epoch': now, 'worker_deadline_epoch': now + WORK_SECONDS,
             'hard_deadline_epoch': now + HARD_SECONDS, 'stop_upper_epoch': now + STOP_UPPER_SECONDS})
    event(base, 'armed')
    return {'armed': True, 'purpose': PURPOSE, 'started': False}


def window(base):
    value = read_json(base / 'run-window.json')
    start = value.get('started_epoch')
    if (value.get('purpose') != PURPOSE or type(start) not in (int, float)
            or not all(type(value.get(key)) in (int, float) and
                       abs(value[key] - start - seconds) < 0.001 for key, seconds in
                       (('worker_deadline_epoch', WORK_SECONDS), ('hard_deadline_epoch', HARD_SECONDS),
                        ('stop_upper_epoch', STOP_UPPER_SECONDS)))):
        raise RuntimeError('management_run_window_changed')
    return value


def stop(base):
    check_plan(base)
    marker = base / 'stop-request.json'
    if marker.exists() or marker.is_symlink():
        read_json(marker)
    else:
        new_json(marker, {'at_jst': stamp(), 'purpose': PURPOSE})
    return {'stop_requested': True, 'purpose': PURPOSE, 'external_send': False}


def worker(base):
    check_plan(base)
    expires = window(base)['worker_deadline_epoch']
    new_json(base / 'worker-started.json', {'at_jst': stamp(), 'purpose': PURPOSE})
    stopping = False
    def requested(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, requested)
    signal.signal(signal.SIGINT, requested)
    deadline = time.monotonic() + WORK_SECONDS
    next_tick = time.monotonic()
    event(base, 'worker_started')
    while (not stopping and not (base / 'stop-request.json').exists()
           and time.monotonic() < deadline and time.time() < expires):
        now = time.monotonic()
        if now >= next_tick:
            event(base, 'heartbeat')
            next_tick = now + INTERVAL_SECONDS
        time.sleep(min(0.1, max(0, deadline - now)))
    reason = 'stop_requested' if stopping or (base / 'stop-request.json').exists() else 'deadline'
    new_json(base / 'worker-finished.json', {'at_jst': stamp(), 'reason': reason})
    event(base, 'worker_stopped_' + reason)


def end_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=2)


def supervise(base):
    check_plan(base)
    expires = window(base)['hard_deadline_epoch']
    new_json(base / 'supervisor-started.json', {'at_jst': stamp(), 'purpose': PURPOSE})
    stopping = False
    def requested(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, requested)
    signal.signal(signal.SIGINT, requested)
    deadline = time.monotonic() + HARD_SECONDS
    child = None
    reason = 'launch_failed'
    try:
        if (base / 'stop-request.json').exists():
            reason = 'stop_requested'
        elif time.time() >= expires:
            reason = 'hard_deadline'
        else:
            child = subprocess.Popen([sys.executable, str(base / 'tools/management_probe.py'),
                                      'worker', '--base', str(base)], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            reason = 'worker_finished'
            while child.poll() is None:
                if (stopping or (base / 'stop-request.json').exists()
                        or time.monotonic() >= deadline or time.time() >= expires):
                    reason = 'stop_requested' if stopping or (base / 'stop-request.json').exists() else 'hard_deadline'
                    break
                time.sleep(0.1)
            if child.poll() is not None:
                if child.returncode != 0:
                    reason = 'worker_failed'
                elif (base / 'worker-finished.json').exists():
                    reason = read_json(base / 'worker-finished.json')['reason']
    finally:
        end_child(child)
        new_json(base / 'finished.json', {'at_jst': stamp(), 'purpose': PURPOSE,
                                        'state': 'stopped', 'reason': reason,
                                        'worker_exit': child.returncode if child else None})
        event(base, 'supervisor_stopped_' + reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'arm', 'supervise', 'worker', 'status', 'stop'))
    parser.add_argument('--base', required=True, type=Path)
    args = parser.parse_args()
    if getattr(os, 'getuid', lambda: None)() != 501:
        raise RuntimeError('mobile_login_required')
    if not re.fullmatch(r'/var/mobile/las-management-[a-z0-9-]{1,40}', str(args.base)):
        raise RuntimeError('dedicated_management_base_required')
    os.umask(0o077)
    result = globals()[args.action](args.base)
    if result is not None:
        print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'management_only': True, 'error': type(error).__name__,
                          'automatic_retry': False}), file=sys.stderr)
        raise SystemExit(1)
