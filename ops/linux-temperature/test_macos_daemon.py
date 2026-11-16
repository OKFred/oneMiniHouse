import copy
import pathlib
import plistlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


script = pathlib.Path(__file__).with_name('install-macos-daemon.sh').read_text()
body = script.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
installer = {'__name__': 'macos_daemon_installer'}
with patch.dict(sys.modules, {'pwd': types.ModuleType('pwd'), 'grp': types.ModuleType('grp')}):
    exec(compile(body, 'install-macos-daemon.sh', 'exec'), installer)
LABEL = installer['LABEL']


class Launchctl:
    def __init__(self):
        self.calls = []
        self.loaded = {'gui/501': True, 'system': False}
        self.disabled = {'gui/501': False, 'system': False}
        self.fail_once = None
        self.uid = 501
        self.bootout_delay = 0
        self.stopping = {}

    def run(self, args, check=True):
        self.calls.append(args)
        if self.fail_once and args[1:1+len(self.fail_once)] == self.fail_once:
            self.fail_once = None
            raise subprocess.CalledProcessError(1, args)
        code, output = 0, ''
        if args[0] == '/usr/bin/plutil':
            plistlib.loads(pathlib.Path(args[-1]).read_bytes())
        elif args[0] == '/bin/ps':
            output = str(self.uid if args[-1] == '2345' else 501)+' 20\n'
        elif args[0] == '/bin/launchctl':
            action, target = args[1:3]
            if action == 'print-disabled':
                output = 'disabled services = {\n "'+LABEL+'" => '+('disabled' if self.disabled[target] else 'enabled')+'\n}\n'
            elif action == 'bootstrap':
                if self.disabled[target] or self.stopping:
                    code = 5
                else:
                    self.loaded[target] = True
            else:
                domain = target.rsplit('/', 1)[0]
                if action == 'print':
                    if domain in self.stopping:
                        if self.stopping[domain] == 0:
                            self.loaded[domain] = False
                            del self.stopping[domain]
                        else:
                            self.stopping[domain] -= 1
                    code = 0 if self.loaded[domain] else 113
                    state = 'SIGTERMed' if domain in self.stopping else 'running'
                    pid = 2345 if domain == 'system' else 1234
                    output = target+' = {\n state = '+state+'\n pid = '+str(pid)+'\n}\n' if code == 0 else ''
                elif action == 'bootout':
                    if self.bootout_delay:
                        self.stopping[domain] = self.bootout_delay
                    else:
                        self.loaded[domain] = False
                elif action in ('disable', 'enable'):
                    self.disabled[domain] = action == 'disable'
                else:
                    raise AssertionError(args)
        else:
            raise AssertionError(args)
        if check and code:
            raise subprocess.CalledProcessError(code, args)
        return types.SimpleNamespace(returncode=code, stdout=output, stderr='')


class DaemonInstallerTests(unittest.TestCase):
    def fixture(self, directory):
        home = pathlib.Path(directory)/'home'
        home.mkdir()
        base = home/'Library/Application Support/one-minihouse-temperature'
        base.mkdir(parents=True)
        user = types.SimpleNamespace(pw_name='example', pw_uid=501, pw_gid=20, pw_dir=str(home))
        agent = {'Label': LABEL, 'ProgramArguments': [str(base/'venv/bin/python'), '-I', '-B',
                 str(base/'program/macos_agent.py'), '--config', str(base/'config.json'), '--data', str(base/'data')],
                 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10, 'ProcessType': 'Background',
                 'LowPriorityIO': True, 'Nice': 10, 'Umask': 0o077,
                 'StandardOutPath': str(base/'logs/agent.log'), 'StandardErrorPath': str(base/'logs/agent-error.log')}
        agent_path = home/'agent.plist'
        agent_path.write_bytes(plistlib.dumps(agent))
        daemon_path = pathlib.Path(directory)/'daemon.plist'
        sentinel = base/'outbox.sqlite'
        sentinel.write_bytes(b'existing SQLite data must stay unchanged')
        return user, agent, agent_path, daemon_path, sentinel

    def migrate(self, user, daemon, agent_path, daemon_path, launchctl):
        with patch.object(installer['os'], 'chown', create=True) as owner, patch('builtins.print'):
            result = installer['migrate'](user, daemon, agent_path, daemon_path, run=launchctl.run)
        for call in owner.call_args_list:
            self.assertEqual(call.args[1:], (0, 0))
            self.assertNotEqual(call.args[0], str(agent_path))
        return result

    def test_disabled_parser_understands_real_macos_words_and_older_bools(self):
        for value, expected in [('enabled', False), ('disabled', True), ('false', False), ('true', True)]:
            response = 'disabled services = {\n "other-example" => disabled\n "'+LABEL+'" => '+value+'\n}\n'
            run = lambda *args, **kwargs: types.SimpleNamespace(stdout=response)
            with self.subTest(value=value):
                self.assertEqual(installer['disabled']('gui/501', run), expected)
        run = lambda *args, **kwargs: types.SimpleNamespace(stdout='disabled services = {\n "other-example" => disabled\n}\n')
        self.assertFalse(installer['disabled']('gui/501', run))

    def test_disabled_parser_fails_closed_on_unknown_or_malformed_target(self):
        responses = ['disabled services = {\n "'+LABEL+'" => unknown\n}\n',
                     'disabled services = {\n "'+LABEL+'" => \n}\n',
                     'disabled services = {\n "'+LABEL+'" = enabled\n}\n',
                     'disabled services = {\n "'+LABEL+'" => enabled\n "'+LABEL+'" => disabled\n}\n',
                     'domain unavailable', '']
        for response in responses:
            run = lambda *args, **kwargs: types.SimpleNamespace(stdout=response)
            with self.subTest(response=response), self.assertRaises(ValueError):
                installer['disabled']('gui/501', run)

    def test_template_preserves_unprivileged_account_and_explicit_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, _, _, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            self.assertEqual(daemon['UserName'], 'example')
            self.assertEqual(daemon['GroupName'], 'staff')
            self.assertEqual(daemon['ProgramArguments'], agent['ProgramArguments'])
            self.assertEqual(daemon['EnvironmentVariables'], {'HOME': user.pw_dir, 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            for field, value in [('UserName', 'root'), ('EnvironmentVariables', {'PYTHONPATH': '/tmp'})]:
                wrong = {**agent, field: value}
                with self.subTest(field=field), self.assertRaises(ValueError):
                    installer['build_daemon'](wrong, user, 'staff')
            wrong = copy.deepcopy(agent)
            wrong['ProgramArguments'][0] = '/usr/bin/python3'
            with self.assertRaises(ValueError):
                installer['build_daemon'](wrong, user, 'staff')
            user.pw_uid = 0
            with self.assertRaises(ValueError):
                installer['build_daemon'](agent, user, 'staff')

    def test_success_disables_gui_preserves_data_and_repeat_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, sentinel = self.fixture(directory)
            original_agent, original_data = agent_path.read_bytes(), sentinel.read_bytes()
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            report = self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertTrue(report['changed'])
            self.assertEqual(report['uid'], 501)
            self.assertEqual(launchctl.loaded, {'gui/501': False, 'system': True})
            self.assertEqual(launchctl.disabled, {'gui/501': True, 'system': False})
            self.assertEqual(plistlib.loads(daemon_path.read_bytes()), daemon)
            self.assertEqual(agent_path.read_bytes(), original_agent)
            self.assertEqual(sentinel.read_bytes(), original_data)
            calls = [args[1:3] for args in launchctl.calls]
            self.assertLess(next(i for i, call in enumerate(calls) if call[0] == '-lint'), calls.index(['bootout', 'gui/501/'+LABEL]))
            self.assertLess(calls.index(['disable', 'gui/501/'+LABEL]), calls.index(['bootstrap', 'system']))
            launchctl.calls.clear()
            with patch.dict(installer, {'stage': lambda *_: self.fail('Idempotent migration staged a file')}):
                report = self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertFalse(report['changed'])
            self.assertFalse(any(args[1] in ('bootstrap', 'bootout', 'enable', 'disable') for args in launchctl.calls))

    def test_failed_bootstrap_rolls_back_original_gui_without_data_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, sentinel = self.fixture(directory)
            original = (agent_path.read_bytes(), sentinel.read_bytes())
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.fail_once = ['bootstrap', 'system']
            with self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertFalse(daemon_path.exists())
            self.assertEqual(launchctl.loaded, {'gui/501': True, 'system': False})
            self.assertEqual(launchctl.disabled, {'gui/501': False, 'system': False})
            self.assertEqual((agent_path.read_bytes(), sentinel.read_bytes()), original)

    def test_wrong_running_uid_rolls_back_instead_of_accepting_root(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.uid = 0
            with self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertFalse(daemon_path.exists())
            self.assertEqual(launchctl.loaded, {'gui/501': True, 'system': False})

    def test_rollback_restores_loaded_but_disabled_gui_job(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.disabled['gui/501'] = True
            launchctl.fail_once = ['bootstrap', 'system']
            with self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertEqual(launchctl.loaded, {'gui/501': True, 'system': False})
            self.assertEqual(launchctl.disabled, {'gui/501': True, 'system': False})

    def test_failed_system_update_restores_previous_system_plist_and_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, sentinel = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            previous = plistlib.dumps({**daemon, 'Nice': 9})
            daemon_path.write_bytes(previous)
            launchctl = Launchctl()
            launchctl.loaded = {'gui/501': False, 'system': True}
            launchctl.disabled = {'gui/501': True, 'system': False}
            launchctl.fail_once = ['bootstrap', 'system']
            with self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertEqual(daemon_path.read_bytes(), previous)
            self.assertEqual(launchctl.loaded, {'gui/501': False, 'system': True})
            self.assertEqual(launchctl.disabled, {'gui/501': True, 'system': False})
            self.assertEqual(sentinel.read_bytes(), b'existing SQLite data must stay unchanged')

    def test_failed_lint_changes_no_service_or_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.fail_once = ['-lint']
            with self.assertRaises(subprocess.CalledProcessError):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertFalse(daemon_path.exists())
            self.assertEqual(launchctl.loaded, {'gui/501': True, 'system': False})
            self.assertFalse(any(args[1] in ('bootstrap', 'bootout', 'enable', 'disable') for args in launchctl.calls))

    def test_rollback_checks_actual_state_after_successful_bootstrap_exit(self):
        class NoGuiBootstrap(Launchctl):
            def run(self, args, check=True):
                if args[1:3] == ['bootstrap', 'gui/501']:
                    self.calls.append(args)
                    return types.SimpleNamespace(returncode=0, stdout='', stderr='')
                return super().run(args, check)

        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = NoGuiBootstrap()
            launchctl.fail_once = ['bootstrap', 'system']
            with patch.object(installer['time'], 'sleep'), self.assertRaisesRegex(RuntimeError, 'rollback requires inspection: .*service_state_mismatch'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertFalse(launchctl.loaded['gui/501'])

    def test_initially_unloaded_gui_is_reported_and_not_claimed_running(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.loaded['gui/501'] = False
            launchctl.fail_once = ['bootstrap', 'system']
            with self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored.*"gui_loaded": false'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertEqual(launchctl.loaded, {'gui/501': False, 'system': False})

    def test_async_bootout_waits_until_gui_job_is_really_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.bootout_delay = 2
            with patch.object(installer['time'], 'sleep'):
                report = self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertTrue(report['changed'])
            self.assertEqual(launchctl.loaded, {'gui/501': False, 'system': True})
            self.assertFalse(launchctl.stopping)
            stop = next(i for i, args in enumerate(launchctl.calls) if args[1:3] == ['bootout', 'gui/501/'+LABEL])
            start = next(i for i, args in enumerate(launchctl.calls) if args[1:3] == ['bootstrap', 'system'])
            checks = [args for args in launchctl.calls[stop+1:start] if args[1:3] == ['print', 'gui/501/'+LABEL]]
            self.assertGreaterEqual(len(checks), 3)

    def test_rollback_waits_for_async_system_removal_before_gui_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            user, agent, agent_path, daemon_path, _ = self.fixture(directory)
            daemon = installer['build_daemon'](agent, user, 'staff')
            launchctl = Launchctl()
            launchctl.bootout_delay = 2
            launchctl.uid = 0
            with patch.object(installer['time'], 'sleep'), self.assertRaisesRegex(RuntimeError, 'previous plist and service states restored'):
                self.migrate(user, daemon, agent_path, daemon_path, launchctl)
            self.assertEqual(launchctl.loaded, {'gui/501': True, 'system': False})
            self.assertFalse(launchctl.stopping)

    def test_service_lookup_checks_canonical_domain_and_fails_closed(self):
        gui = 'gui/501/'+LABEL
        for prefix, expected in [(gui, True), ('system/'+LABEL, False)]:
            run = lambda *args, **kwargs: types.SimpleNamespace(returncode=0, stdout=prefix+' = {\n state = running\n}\n')
            with self.subTest(prefix=prefix):
                self.assertEqual(installer['loaded'](gui, run), expected)
        run = lambda *args, **kwargs: types.SimpleNamespace(returncode=113, stdout='')
        self.assertFalse(installer['loaded'](gui, run))
        run = lambda *args, **kwargs: types.SimpleNamespace(returncode=0, stdout='unrecognized output')
        with self.assertRaises(ValueError):
            installer['loaded'](gui, run)
        run = lambda *args, **kwargs: types.SimpleNamespace(returncode=1, stdout='permission denied')
        with self.assertRaises(RuntimeError):
            installer['loaded'](gui, run)

    def test_wait_removed_has_deadline_and_prints_last_readonly_state(self):
        launchctl = Launchctl()
        launchctl.stopping['gui/501'] = 10
        with patch.object(installer['time'], 'monotonic', side_effect=[0, 21]), \
             patch('builtins.print') as diagnostic, \
             self.assertRaisesRegex(RuntimeError, 'not removed within 20 seconds'):
            installer['wait_removed']('gui/501/'+LABEL, launchctl.run)
        self.assertIn('SIGTERMed', diagnostic.call_args.args[0])
        self.assertTrue(launchctl.loaded['gui/501'])


if __name__ == '__main__':
    unittest.main()
