#!/bin/sh
# Install a per-user LaunchAgent; activation is deliberately separate.
set -eu
[ "$(uname -s)" = Darwin ] || { echo 'macOS required' >&2; exit 69; }
[ "$(id -u)" != 0 ] || { echo 'Run as the login user, without sudo' >&2; exit 77; }
[ "$#" = 3 ] || { echo 'Usage: install-macos.sh CONFIG_JSON MQTT_PASSWORD_FILE VENV_PYTHON' >&2; exit 64; }
for item in "$1" "$2" "$3"; do
  case "$item" in /*) ;; *) echo 'All paths must be absolute' >&2; exit 64 ;; esac
done
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
umask 077
"$3" -I -B - "$src" "$1" "$2" "$3" <<'PY'
import datetime
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile

source, config_path, password_path, python = map(pathlib.Path, sys.argv[1:])
subprocess.run([str(python), '-I', '-B', str(source/'macos_agent.py'), '--config', str(config_path), '--check'], check=True)
subprocess.run([str(python), '-I', '-B', '-c', 'from paho.mqtt.client import CallbackAPIVersion; assert CallbackAPIVersion.VERSION2'], check=True)
if config_path.stat().st_size > 65536:
    raise ValueError('Configuration exceeds limit')
config = json.loads(config_path.read_text())
if not os.access(config['macmon_path'], os.X_OK):
    raise ValueError('Selected macmon executable is unavailable')
password = password_path.read_bytes()
if not password.strip() or len(password) > 4096:
    raise ValueError('A nonempty MQTT password file of at most 4096 bytes is required')
home = pathlib.Path.home()
base = home/'Library/Application Support/one-minihouse-temperature'
program = base/'program'
data = base/'data'
logs = base/'logs'
label = 'org.one-minihouse.temperature'
plist_path = home/'Library/LaunchAgents'/(label+'.plist')
service = 'gui/'+str(os.getuid())+'/'+label
for existing_service in (service, 'system/'+label):
    loaded = subprocess.run(['/bin/launchctl', 'print', existing_service], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if loaded.returncode == 0:
        raise RuntimeError('Collector is loaded. Run launchctl bootout '+existing_service+' with the appropriate permissions before updating; no files changed.')
destinations = [(source/'agent.py', program/'agent.py'), (source/'macos_agent.py', program/'macos_agent.py')]
managed = [dest for _, dest in destinations]+[base/'config.json', base/'mqtt_password', plist_path]
for path in [base, program, data, logs, *managed]:
    if path.is_symlink():
        raise ValueError('Refusing a symlink in the managed installation')
for path in [base, program, data, logs]:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
plist_path.parent.mkdir(parents=True, exist_ok=True)
existing = [path for path in managed if path.exists()]
backup = None
if existing:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    backup = base/'backups'/stamp
    backup.mkdir(mode=0o700, parents=True)
    for path in existing:
        name = 'launchagent.plist' if path == plist_path else str(path.relative_to(base))
        target = backup/name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(path, target)
        target.chmod(0o600)

def atomic_write(path, content):
    fd, temporary = tempfile.mkstemp(prefix='.install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

config['mqtt']['password_file'] = str(base/'mqtt_password')
for source_file, target in destinations:
    atomic_write(target, source_file.read_bytes())
atomic_write(base/'config.json', (json.dumps(config, indent=2)+'\n').encode())
atomic_write(base/'mqtt_password', password)
plist = {'Label': label, 'ProgramArguments': [str(python), '-I', '-B', str(program/'macos_agent.py'),
         '--config', str(base/'config.json'), '--data', str(data)],
         'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10, 'ProcessType': 'Background',
         'LowPriorityIO': True, 'Nice': 10, 'Umask': 0o077,
         'StandardOutPath': str(logs/'agent.log'), 'StandardErrorPath': str(logs/'agent-error.log')}
atomic_write(plist_path, plistlib.dumps(plist))
subprocess.run(['/usr/bin/plutil', '-lint', str(plist_path)], check=True)
print('Installed; LaunchAgent is NOT started. Existing data and credentials remain local.')
if backup:
    print('Previous managed files: '+str(backup))
print('After scoped MQTT authorization and ingestion are ready:')
print('launchctl enable '+service)
print('launchctl bootstrap gui/'+str(os.getuid())+' "'+str(plist_path)+'"')
PY
