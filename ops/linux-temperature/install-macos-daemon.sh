#!/bin/sh
# Move only this installed collector into the system domain, retaining its user.
set -eu
[ "$(uname -s)" = Darwin ] || { echo 'macOS required' >&2; exit 69; }
[ "$(id -u)" = 0 ] || { echo 'Run with sudo; the collector itself remains unprivileged' >&2; exit 77; }
[ "$#" = 1 ] || { echo 'Usage: sudo sh install-macos-daemon.sh LOGIN_USER' >&2; exit 64; }
/usr/bin/python3 -I -B - "$1" <<'PY'
import grp
import json
import os
import pathlib
import plistlib
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time

LABEL = 'org.one-minihouse.temperature'
LAUNCHCTL = '/bin/launchctl'


def command(args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=15)


def build_daemon(agent, user, group):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,31}', user.pw_name) or user.pw_uid < 500 or user.pw_gid <= 0:
        raise ValueError('An existing ordinary login user is required')
    home = pathlib.Path(user.pw_dir)
    if not home.is_absolute() or home == pathlib.Path('/'):
        raise ValueError('An absolute non-root home directory is required')
    base = home/'Library/Application Support/one-minihouse-temperature'
    arguments = agent.get('ProgramArguments')
    allowed_python = {str(base/'venv/bin/python'), str(base/'venv/bin/python3')}
    if not isinstance(arguments, list) or not arguments or arguments[0] not in allowed_python:
        raise ValueError('The existing dedicated virtual environment is required')
    expected = {'Label': LABEL, 'ProgramArguments': [arguments[0], '-I', '-B', str(base/'program/macos_agent.py'),
                '--config', str(base/'config.json'), '--data', str(base/'data')],
                'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10, 'ProcessType': 'Background',
                'LowPriorityIO': True, 'Nice': 10, 'Umask': 0o077,
                'StandardOutPath': str(base/'logs/agent.log'), 'StandardErrorPath': str(base/'logs/agent-error.log')}
    if agent != expected:
        raise ValueError('Existing LaunchAgent differs from the dedicated collector template')
    return {**agent, 'UserName': user.pw_name, 'GroupName': group,
            'WorkingDirectory': str(home),
            'EnvironmentVariables': {'HOME': str(home), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}}


def owned(path, uid, directory=False, private=False):
    if path.is_symlink():
        raise ValueError('A managed path is a symlink: '+str(path))
    value = path.stat()
    if value.st_uid != uid or (not stat.S_ISDIR(value.st_mode) if directory else not stat.S_ISREG(value.st_mode)):
        raise ValueError('Unexpected owner or file type: '+str(path))
    if value.st_mode & (0o077 if private else 0o022):
        raise ValueError('Unsafe managed path permissions: '+str(path))


def disabled(domain, run):
    value = run([LAUNCHCTL, 'print-disabled', domain]).stdout
    if not isinstance(value, str) or not re.search(r'(?m)^[ \t]*disabled services[ \t]*=[ \t]*\{', value) or not value.rstrip().endswith('}'):
        raise ValueError('Unreadable launchctl disabled-services response')
    found = re.findall(r'(?m)^[ \t]*"'+re.escape(LABEL)+r'"[ \t]*=>[ \t]*([^\r\n]*)$', value)
    if not found and '"'+LABEL+'"' not in value:
        return False
    if len(found) != 1:
        raise ValueError('Ambiguous collector disabled state')
    state = found[0].strip().rstrip(',').strip()
    if state not in ('true', 'false', 'disabled', 'enabled'):
        raise ValueError('Unknown collector disabled state')
    return state in ('true', 'disabled')


def service_info(service, run):
    result = run([LAUNCHCTL, 'print', service], check=False)
    if result.returncode == 113:
        return None
    if result.returncode != 0:
        raise RuntimeError('Unable to inspect collector service: '+service+'; exit='+str(result.returncode))
    first = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ''
    canonical = re.fullmatch(r'((?:system|(?:gui|user|login|session|pid)/[0-9]+)/'+re.escape(LABEL)+r')[ \t]*=[ \t]*\{', first)
    if canonical is None:
        raise ValueError('Unrecognized collector service response')
    return result if canonical.group(1) == service else None


def loaded(service, run):
    return service_info(service, run) is not None


def wait_removed(service, run):
    deadline = time.monotonic()+20
    while True:
        current = service_info(service, run)
        if current is None:
            return
        if time.monotonic() >= deadline:
            print(current.stdout, file=sys.stderr, flush=True)
            raise RuntimeError('Collector service was not removed within 20 seconds: '+service)
        time.sleep(0.1)


def stop_service(service, run):
    result = run([LAUNCHCTL, 'bootout', service], check=False)
    if result.returncode != 0 and loaded(service, run):
        raise RuntimeError('Unable to unload collector service: '+service+'; exit='+str(result.returncode))
    # bootout returns before a SIGTERMed process disappears from its domain.
    wait_removed(service, run)


def service_state(gui, run):
    return {'gui_loaded': loaded(gui+'/'+LABEL, run), 'system_loaded': loaded('system/'+LABEL, run),
            'gui_disabled': disabled(gui, run), 'system_disabled': disabled('system', run)}


def stage(path, content, mode=0o644):
    fd, filename = tempfile.mkstemp(prefix='.'+LABEL+'-', suffix='.plist', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.chmod(filename, mode)
        os.chown(filename, 0, 0)
        return pathlib.Path(filename)
    except BaseException:
        os.unlink(filename)
        raise


def running_identity(service, uid, gid, run):
    for _ in range(25):
        result = service_info(service, run)
        found = re.search(r'(?m)^\s*pid = (\d+)\s*$', result.stdout) if result else None
        if found:
            process = run(['/bin/ps', '-o', 'uid=', '-o', 'gid=', '-p', found.group(1)], check=False)
            if process.returncode == 0:
                actual = process.stdout.split()
                if actual != [str(uid), str(gid)]:
                    raise RuntimeError('Collector process identity is not the selected ordinary user')
                return int(found.group(1))
        time.sleep(0.2)
    raise RuntimeError('Collector did not reach a running state: '+service)


def migrate(user, daemon, agent_path, daemon_path, run=command):
    gui = 'gui/'+str(user.pw_uid)
    gui_service, system_service = gui+'/'+LABEL, 'system/'+LABEL
    initial = service_state(gui, run)
    print(json.dumps({'event': 'migration_before', **initial}), flush=True)
    gui_loaded, system_loaded = initial['gui_loaded'], initial['system_loaded']
    gui_disabled, system_disabled = initial['gui_disabled'], initial['system_disabled']
    previous = daemon_path.read_bytes() if daemon_path.exists() else None
    previous_mode = stat.S_IMODE(daemon_path.stat().st_mode) if previous is not None else 0o644
    content = plistlib.dumps(daemon)
    if previous == content and system_loaded and not gui_loaded and gui_disabled and not system_disabled:
        pid = running_identity(system_service, user.pw_uid, user.pw_gid, run)
        return {'changed': False, 'service': system_service, 'pid': pid, 'uid': user.pw_uid, 'gid': user.pw_gid,
                'initial_state': initial, 'final_state': initial}
    staged = stage(daemon_path, content)
    gui_bootout_requested = False
    try:
        run(['/usr/bin/plutil', '-lint', str(staged)])
        try:
            if gui_loaded:
                gui_bootout_requested = True
                stop_service(gui_service, run)
            run([LAUNCHCTL, 'disable', gui_service])
            if system_loaded:
                stop_service(system_service, run)
            os.replace(staged, daemon_path)
            run([LAUNCHCTL, 'enable', system_service])
            run([LAUNCHCTL, 'bootstrap', 'system', str(daemon_path)])
            pid = running_identity(system_service, user.pw_uid, user.pw_gid, run)
            final = service_state(gui, run)
            if final != {'gui_loaded': False, 'system_loaded': True, 'gui_disabled': True, 'system_disabled': False}:
                raise RuntimeError('Collector service states do not match the migration target: '+json.dumps(final))
        except BaseException as error:
            failures = []
            try:
                if loaded(system_service, run):
                    stop_service(system_service, run)
                if previous is None:
                    if daemon_path.exists():
                        daemon_path.unlink()
                else:
                    restore = stage(daemon_path, previous, previous_mode)
                    os.replace(restore, daemon_path)
                if system_loaded:
                    run([LAUNCHCTL, 'enable', system_service])
                    run([LAUNCHCTL, 'bootstrap', 'system', str(daemon_path)])
                    running_identity(system_service, user.pw_uid, user.pw_gid, run)
                run([LAUNCHCTL, 'disable' if system_disabled else 'enable', system_service])
            except BaseException as rollback:
                failures.append(type(rollback).__name__)
            try:
                if gui_loaded and gui_bootout_requested:
                    wait_removed(gui_service, run)
                if gui_loaded and not loaded(gui_service, run):
                    run([LAUNCHCTL, 'enable', gui_service])
                    run([LAUNCHCTL, 'bootstrap', gui, str(agent_path)])
                    running_identity(gui_service, user.pw_uid, user.pw_gid, run)
                run([LAUNCHCTL, 'disable' if gui_disabled else 'enable', gui_service])
            except BaseException as rollback:
                failures.append(type(rollback).__name__)
            restored = None
            try:
                restored = service_state(gui, run)
                if restored != initial:
                    failures.append('service_state_mismatch')
            except BaseException as rollback:
                failures.append(type(rollback).__name__)
            evidence = '; initial='+json.dumps(initial)+'; restored='+json.dumps(restored)
            if failures:
                raise RuntimeError('Migration failed; rollback requires inspection: '+','.join(failures)+evidence) from error
            raise RuntimeError('Migration failed; previous plist and service states restored'+evidence) from error
        return {'changed': True, 'service': system_service, 'pid': pid, 'uid': user.pw_uid, 'gid': user.pw_gid,
                'initial_state': initial, 'final_state': final}
    finally:
        if staged.exists():
            staged.unlink()


def main(username):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,31}', username):
        raise ValueError('Invalid login user name')
    user = pwd.getpwnam(username)
    group = grp.getgrgid(user.pw_gid).gr_name
    home = pathlib.Path(user.pw_dir)
    base = home/'Library/Application Support/one-minihouse-temperature'
    agent_path = home/'Library/LaunchAgents'/(LABEL+'.plist')
    daemon_path = pathlib.Path('/Library/LaunchDaemons')/(LABEL+'.plist')
    owned(home, user.pw_uid, directory=True)
    for path in [base, base/'program', base/'data', base/'logs', base/'venv', base/'venv/bin']:
        owned(path, user.pw_uid, directory=True)
    for path in [agent_path, base/'config.json', base/'mqtt_password', base/'program/agent.py', base/'program/macos_agent.py']:
        owned(path, user.pw_uid, private=True)
    for suffix in ('', '-wal', '-shm'):
        path = base/'data'/('outbox.sqlite'+suffix)
        if path.exists():
            owned(path, user.pw_uid)
    owned(daemon_path.parent, 0, directory=True)
    agent = plistlib.loads(agent_path.read_bytes())
    daemon = build_daemon(agent, user, group)
    if daemon_path.exists():
        owned(daemon_path, 0)
        prior = plistlib.loads(daemon_path.read_bytes())
        if prior.get('Label') != LABEL or prior.get('UserName') != username or prior.get('GroupName') != group:
            raise ValueError('Existing system plist belongs to a different service identity')
    config = json.loads((base/'config.json').read_text())
    if config['mqtt']['password_file'] != str(base/'mqtt_password') or not 0 < (base/'mqtt_password').stat().st_size <= 4096:
        raise ValueError('Existing restricted MQTT password file is required')
    if config.get('macmon_path') not in ('/opt/homebrew/bin/macmon', '/usr/local/bin/macmon'):
        raise ValueError('Unexpected macmon path')
    python = daemon['ProgramArguments'][0]
    as_user = ['/usr/bin/sudo', '-u', username, '-H', '--']
    command(as_user+[python, '-I', '-B', str(base/'program/macos_agent.py'), '--config', str(base/'config.json'), '--check'])
    command(as_user+[python, '-I', '-B', '-c', 'from paho.mqtt.client import CallbackAPIVersion; assert CallbackAPIVersion.VERSION2'])
    command(as_user+[config['macmon_path'], '--version'])
    log_paths = [base/'logs/agent.log', base/'logs/agent-error.log']
    for path in log_paths:
        if path.exists():
            owned(path, user.pw_uid)
    # launchd opens stdout/stderr before launching; create absent files as the user.
    create_logs = 'import os,sys\nfor path in sys.argv[1:]:\n fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)\n os.close(fd)'
    command(as_user+[python, '-I', '-B', '-c', create_logs]+[str(path) for path in log_paths])
    for path in log_paths:
        owned(path, user.pw_uid)
    result = migrate(user, daemon, agent_path, daemon_path)
    print(json.dumps({**result, 'user': username, 'group': group, 'gui_disabled': True,
                      'configuration_or_data_changed': False, 'root_collector': False}, indent=2))
    print('LaunchDaemon is active as the original user. FileVault must unlock the startup volume before macOS can start it.')


if __name__ == '__main__':
    main(sys.argv[1])
PY
