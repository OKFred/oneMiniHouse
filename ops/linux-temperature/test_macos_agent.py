import copy
import json
import math
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import macos_agent as macos


class MacAgentTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path(__file__).with_name('config.macos.example.json').read_text())

    def test_config_reuses_common_guards_and_rejects_foreign_sources(self):
        macos.validate(self.config)
        self.assertNotIn('sensors', self.config)
        config = copy.deepcopy(self.config)
        config['macmon_path'] = '/usr/local/bin/macmon'
        macos.validate(config)
        for key, value in [('macmon_path', 'macmon'), ('macmon_path', '/tmp/macmon'),
                           ('sensors', []), ('gpu', {}), ('interval_seconds', True),
                           ('queue', {'max_age_days': 8, 'max_rows': 100})]:
            config = copy.deepcopy(self.config)
            config[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                macos.validate(config)
        for key, value in [('url', 'mqtt://broker.example.com'), ('password_file', 'relative-file')]:
            config = copy.deepcopy(self.config)
            config['mqtt'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                macos.validate(config)

    def test_only_overall_cpu_and_gpu_are_extracted(self):
        output = json.dumps({'timestamp': '2026-01-01T00:00:00+00:00',
                             'temp': {'cpu_temp_avg': 54.25, 'gpu_temp_avg': 50.5},
                             'cpu_power': 99, 'cpu_core_1_temperature_c': 140})
        self.assertEqual(macos.parse_reading(output),
                         ({'cpu_temperature_c': 54.25, 'gpu_temperature_c': 50.5}, []))
        self.assertEqual(macos.parse_reading('{"temp":{"cpu_temp_avg":0.5,"gpu_temp_avg":150}}'),
                         ({'cpu_temperature_c': 0.5, 'gpu_temperature_c': 150}, []))

    def test_zero_missing_and_invalid_values_do_not_replace_valid_peer(self):
        for invalid in [None, 0, -1, 150.01, True, False, '55', math.nan, math.inf, -math.inf]:
            output = json.dumps({'temp': {'cpu_temp_avg': invalid, 'gpu_temp_avg': 48}})
            with self.subTest(invalid=invalid):
                self.assertEqual(macos.parse_reading(output),
                                 ({'gpu_temperature_c': 48}, ['cpu_temperature_c']))
        self.assertEqual(macos.parse_reading('{"temp":{}}'),
                         ({}, ['cpu_temperature_c', 'gpu_temperature_c']))
        for output in ('{}', '[]', 'null', '{"temp":[]}', 'invalid',
                       '{"temp":{}}\n{"temp":{}}', 'x'*65537):
            with self.subTest(output=output[:40]), self.assertRaises(ValueError):
                macos.parse_reading(output)

    def test_fixed_one_shot_read_keeps_time_and_source_contract(self):
        result = SimpleNamespace(stdout='{"temp":{"cpu_temp_avg":53.25,"gpu_temp_avg":47}}')
        with patch.object(macos.subprocess, 'run', return_value=result) as command:
            sample, smart, state, smart_batch, gpu, gpu_batch = macos.collect_samples(self.config)
        command.assert_called_once_with(['/opt/homebrew/bin/macmon', 'pipe', '-s', '1', '-i', '1000'],
                                        check=True, capture_output=True, text=True, timeout=5,
                                        env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
        self.assertEqual((smart, smart_batch, gpu, gpu_batch), (None, None, None, None))
        self.assertEqual(sample['schema_version'], 2)
        self.assertTrue(sample['read_time_utc'].endswith('Z'))
        self.assertIsNone(sample['sample_time_utc'])
        self.assertEqual(sample['observation_kind'], 'direct_read')
        self.assertEqual(sample['source'], {'driver': 'macos-temperature-mqtt',
                                          'temperature_source': 'macmon', 'missing_metrics': []})
        self.assertEqual(sample['metrics'], {'cpu_temperature_c': 53.25, 'gpu_temperature_c': 47})
        self.assertEqual(state['quality'], 'ok')

    def test_failures_publish_no_zero_or_stale_measurement(self):
        errors = [subprocess.TimeoutExpired('macmon', 5), subprocess.CalledProcessError(1, 'macmon'),
                  FileNotFoundError('macmon')]
        for error in errors:
            with self.subTest(error=type(error).__name__), patch.object(macos.subprocess, 'run', side_effect=error):
                sample, _, state, _, _, _ = macos.collect_samples(self.config)
            self.assertEqual(sample['metrics'], {})
            self.assertEqual(state['quality'], 'degraded')
            self.assertIsNone(state['read_time_utc'])
            self.assertEqual(state['source']['macmon_error'], 'macmon_read_failed')
        with patch.object(macos.subprocess, 'run', return_value=SimpleNamespace(stdout='{"temp":{"cpu_temp_avg":55,"gpu_temp_avg":0}}')):
            sample, _, state, _, _, _ = macos.collect_samples(self.config)
        self.assertEqual(sample['metrics'], {'cpu_temperature_c': 55})
        self.assertEqual(state['quality'], 'degraded')
        self.assertEqual(state['source']['missing_metrics'], ['gpu_temperature_c'])

    def run_one_iteration(self, directory, collected, injected):
        class Stop:
            stopped = False

            def is_set(self):
                return self.stopped

            def set(self):
                self.stopped = True

            def wait(self, timeout):
                self.stopped = True

        stop = Stop()
        transport = SimpleNamespace(client=SimpleNamespace(is_connected=lambda: False), close=Mock())
        chosen = Mock(return_value=collected)
        with patch.object(macos.core.threading, 'Event', return_value=stop), \
             patch.object(macos.core.threading, 'Thread'), \
             patch.object(macos.core.signal, 'signal'), \
             patch.object(macos.core, 'Transport', return_value=transport), \
             patch.object(macos.core, 'log'), \
             patch.object(macos.core, 'collect_all_samples', return_value=collected) as original:
            config = macos.validate(copy.deepcopy(self.config))
            macos.core.run(config, Path(directory), collector=chosen if injected else None)
            (chosen if injected else original).assert_called_once_with(config)
            (original if injected else chosen).assert_not_called()
        transport.close.assert_called_once()

    def test_collector_hook_and_default_both_use_existing_durable_outbox(self):
        for injected in (True, False):
            with self.subTest(injected=injected), tempfile.TemporaryDirectory() as directory:
                with patch.object(macos.subprocess, 'run', return_value=SimpleNamespace(stdout='{"temp":{"cpu_temp_avg":52,"gpu_temp_avg":46}}')):
                    collected = macos.collect_samples(self.config)
                self.run_one_iteration(directory, collected, injected)
                box = macos.core.Outbox(Path(directory)/'outbox.sqlite', self.config['queue'])
                saved = box.first()
                self.assertEqual(json.loads(saved[1])['metrics'], {'cpu_temperature_c': 52, 'gpu_temperature_c': 46})
                self.assertEqual(json.loads(saved[1])['source']['driver'], 'macos-temperature-mqtt')
                with self.assertRaises(ValueError):
                    box.ack(saved[0], 135)
                self.assertEqual(box.first(), saved)
                box.close()
                box = macos.core.Outbox(Path(directory)/'outbox.sqlite', self.config['queue'])
                self.assertEqual(box.first(), saved)
                box.ack(saved[0], 0)
                self.assertIsNone(box.first())
                box.close()

    def test_all_missing_updates_state_without_empty_telemetry(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(macos.subprocess, 'run', return_value=SimpleNamespace(stdout='{"temp":{"cpu_temp_avg":0,"gpu_temp_avg":0}}')):
                collected = macos.collect_samples(self.config)
            self.run_one_iteration(directory, collected, True)
            box = macos.core.Outbox(Path(directory)/'outbox.sqlite', self.config['queue'])
            self.assertIsNone(box.first())
            state = json.loads(box.state())
            self.assertEqual(state['quality'], 'degraded')
            self.assertIsNone(state['read_time_utc'])
            box.close()


if __name__ == '__main__':
    unittest.main()
