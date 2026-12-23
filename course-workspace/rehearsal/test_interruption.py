"""The classroom gate must retain failure and never infer cleanup from an exit code."""
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import verify_interruption as gate


class InterruptionControls(unittest.TestCase):
    def trial(self):
        fixture = object.__new__(gate.Trial)
        fixture.socket = 'unix:///fixture'
        fixture.instance = 'synthetic'
        fixture.image = 'sha256:' + 'e' * 64
        fixture.report = {'stage': 'setup', 'cleanup_verified': False}
        fixture.docker = Mock()
        fixture.controls = {}
        return fixture

    def test_optimized_python_cannot_run_or_touch_docker(self):
        result = subprocess.run([sys.executable, '-O', str(Path(gate.__file__)), '--image', 'sha256:' + 'e' * 64,
                                 '--output', '/dev/null'], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('require assertions', result.stderr)

    def test_name_collision_prevents_any_effect(self):
        trial = self.trial()
        with patch.object(gate, 'inventory', return_value=({}, {}, {'existing'})):
            with self.assertRaises(AssertionError):
                gate.run_trial(trial)
        self.assertFalse(trial.docker.mock_calls)

    def test_setup_refusal_survives_successful_cleanup(self):
        trial = self.trial()
        trial.setup = Mock(side_effect=ValueError('setup failed'))
        with patch.object(gate, 'inventory', return_value=({}, {}, set())):
            with self.assertRaises(ValueError):
                gate.run_trial(trial)
        self.assertTrue(trial.report['cleanup_verified'])
        self.assertNotEqual(trial.report['stage'], 'complete')

    def test_leftover_after_cleanup_cannot_pass(self):
        trial = self.trial()
        trial.setup = Mock()
        trial.exercise = Mock()
        empty = ({}, {}, set())
        with patch.object(gate, 'inventory', side_effect=[empty, empty, ({}, {'remaining':'id'}, set())]):
            with self.assertRaisesRegex(RuntimeError, 'cleanup_unverified'):
                gate.run_trial(trial)
        self.assertFalse(trial.report['cleanup_verified'])
        self.assertEqual(trial.report['remaining'], [0, 1, 0])

    def test_unowned_container_never_removed_and_other_cleanup_attempted(self):
        trial = self.trial()
        candidate = Mock(attrs={'Name': '/synthetic-hub', 'Image': trial.image})
        trial.docker.containers.get.return_value = candidate
        trial.controls['synthetic-hub'] = 'original-id'
        trial.remove_network = Mock()
        trial.remove_volume = Mock()
        resources = ({'synthetic-hub': ('replacement', 'running')}, {'bridge':'network-id'}, {'home'})
        with patch.object(gate, 'inventory', side_effect=[resources, ({}, {}, set())]):
            self.assertFalse(trial.cleanup())
        candidate.remove.assert_not_called()
        trial.remove_network.assert_called_once_with('bridge', 'network-id')
        trial.remove_volume.assert_called_once_with('home')

    def test_wrong_home_binding_is_preserved(self):
        trial = self.trial()
        trial.root = Path('/synthetic')
        trial.homes = {'bob': trial.root/'homes/home'}
        item = SimpleNamespace(remove=Mock(), attrs={
            'Labels': {gate.INSTANCE: trial.instance, gate.KIND: 'home'},
            'Options': {'type':'none', 'o':'bind', 'device':'/other/home'}})
        trial.docker.volumes.get.return_value = item
        with self.assertRaises(AssertionError):
            trial.remove_volume('home')
        item.remove.assert_not_called()

    def test_independent_inventory_includes_never_started_and_stopped(self):
        replies = ['synthetic-one a created\nsynthetic-two b exited\n', 'bridge id\n', 'home\n']
        with patch.object(gate.subprocess, 'run', side_effect=[SimpleNamespace(stdout=s) for s in replies]) as run:
            rows, nets, volumes = gate.inventory('unix:///fixture', 'synthetic')
        self.assertIn('-a', run.call_args_list[0].args[0])
        self.assertEqual(rows, {'synthetic-one': ('a','created'), 'synthetic-two': ('b','exited')})
        self.assertEqual(nets, {'bridge':'id'})
        self.assertEqual(volumes, {'home'})

    def test_stalled_probe_renews_lease_then_stops_at_deadline(self):
        trial = self.trial()
        trial.dispatcher = Mock()
        with patch.object(gate.subprocess, 'Popen') as popen, patch.object(gate, 'heartbeat') as beat, \
                patch.object(gate.time, 'monotonic', side_effect=[0, 2, 90]):
            proc = popen.return_value.__enter__.return_value
            proc.poll.return_value = None
            proc.communicate.side_effect = subprocess.TimeoutExpired('docker', 2)
            with self.assertRaisesRegex(TimeoutError, 'probe_deadline'):
                trial.notebook('alice', 'id')
            self.assertEqual(beat.call_count, 2)
            proc.kill.assert_called_once()

    def test_probe_failure_is_not_a_saved_notebook(self):
        trial = self.trial()
        trial.dispatcher = Mock()
        with patch.object(gate.subprocess, 'Popen') as popen, patch.object(gate, 'heartbeat'):
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 54
            proc.communicate.return_value = (b'', None)
            with self.assertRaisesRegex(RuntimeError, 'notebook_probe_failed'):
                trial.notebook('alice', 'id', 'save')
            self.assertEqual(trial.report['probe_exit'], 54)

    def test_non_internal_network_refused_before_hub(self):
        trial = self.trial()
        trial.docker.networks.create.return_value.attrs = {'Internal': False}
        with self.assertRaisesRegex(RuntimeError, 'network_not_internal'):
            trial.setup()
        trial.docker.containers.create.assert_not_called()

    def test_control_with_published_port_cannot_start(self):
        trial = self.trial()
        control = trial.docker.containers.create.return_value
        control.attrs = {'HostConfig': {'PortBindings': {'8081/tcp': [{}]}}}
        with self.assertRaisesRegex(RuntimeError, 'published_control_port'):
            trial.control('hub', ['python'], {})
        control.start.assert_not_called()
        self.assertEqual(trial.controls['synthetic-hub'], control.id)
