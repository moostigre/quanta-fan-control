"""Regression coverage for independent CPU-package control and BMC identity."""
import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_controller import controller as fan, IDENTITY, ROOT


class PackageControlTests(unittest.TestCase):
    def setUp(self):
        fan.stop = False
        self.raw = json.loads((ROOT / 'config/quanta-fan-control.base.json').read_text())
        self.config = fan.validate_config(self.raw)
        self.temps = {
            'CPU0 Temp': 40, 'CPU1 Temp': 35, 'PCH Temp': 40,
            'Ambient_Temp': 20, 'BP_Temp': 25, 'Inlet_Temp': 30, 'Exhaust_Temp': 35,
        }
        self.sensors = {name: dict(value=value, unit='degrees C', status='ok')
                        for name, value in self.temps.items()}
        self.sensors.update({name: dict(value=4200, unit='RPM', status='ok')
                             for name in self.config['required_fans']})

    def test_cpu_only_defaults_to_package_control_and_can_opt_out(self):
        self.assertTrue(fan.package_control(self.config))
        self.assertFalse(fan.package_control(dict(self.config, cpu_package_control=False)))
        self.assertFalse(fan.package_control(dict(self.config, cpu_only=False)))
        with self.assertRaisesRegex(ValueError, 'cpu_package_control'):
            fan.validate_config(dict(self.raw, cpu_package_control='false'))

    def test_cpu_banks_are_independent_and_outer_fans_stay_at_idle(self):
        allocator = fan.PackageFans()
        targets = allocator.targets(self.config, {'0': [55, 55], '1': [30, 30]},
                                    {'CPU0 Temp': 55, 'CPU1 Temp': 30}, 0)
        self.assertEqual(targets, {1: 1, 2: 10, 3: 10, 4: 1, 5: 1, 6: 1})
        self.assertEqual(allocator.status()['cpu_packages']['0']['normal_fans'], [2, 3])
        self.assertEqual(allocator.status()['cpu_packages']['1']['normal_fans'], [5, 4])

    def test_near_emergency_uses_package_peak_without_dilution(self):
        allocator = fan.PackageFans()
        targets = allocator.targets(self.config, {'0': [64, 30], '1': [30, 30]},
                                    {'CPU0 Temp': 30, 'CPU1 Temp': 30}, 0)
        self.assertGreaterEqual(targets[2], 100 * 2 / 3)
        self.assertEqual(targets[2], targets[3])
        self.assertEqual(allocator.urgent_fans, {2, 3})
        self.assertEqual([targets[i] for i in (1, 4, 5, 6)], [1] * 4)

    def test_emergency_runs_all_six_fans_at_full_speed(self):
        allocator = fan.PackageFans()
        targets = allocator.targets(self.config, {'0': [40, 40], '1': [30, 30]},
                                    self.temps, 0, emergency=True)
        self.assertEqual(targets, {i: 100 for i in range(1, 7)})
        self.assertTrue(allocator.status()['fan_stages_active'][2])

    def test_check_accepts_both_firmware_versions_without_fan_writes(self):
        for version in ('7.54', '7.76'):
            with self.subTest(version=version), \
                 patch.object(fan, 'read_config', return_value=self.config), \
                 patch.object(fan, 'command', return_value=(
                     IDENTITY.replace('7.54', version).replace('12882', '12882 (0x3252)')
                 )) as command, \
                 patch.object(fan, 'read_sensors', return_value=self.sensors), \
                 patch.object(fan, 'core_temperatures', return_value=(
                     40, 100, [40, 40, 35, 35], {'0': [40, 40], '1': [35, 35]}
                 )) as readings, \
                 patch('sys.argv', ['controller', '--check']), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                fan.main()
                result = json.loads(output.getvalue())
                self.assertEqual(result['faults'], [])
                self.assertEqual(set(result['cpu_packages']), {'0', '1'})
                readings.assert_called_once_with(by_package=True)
                command.assert_called_once_with('mc', 'info')

    def test_check_rejects_unknown_firmware_and_other_hardware(self):
        for identity in (
            IDENTITY.replace('7.54', '7.77'),
            IDENTITY.replace('7.54', '7.760'),
            IDENTITY.replace('7244', '7245'),
            IDENTITY.replace('12882', '12883'),
        ):
            with self.subTest(identity=identity), \
                 patch.object(fan, 'read_config', return_value=self.config), \
                 patch.object(fan, 'command', return_value=identity) as command, \
                 patch.object(fan, 'read_sensors') as sensors, \
                 patch('sys.argv', ['controller', '--check']):
                with self.assertRaisesRegex(RuntimeError, 'restricted to verified'):
                    fan.main()
                sensors.assert_not_called()
                command.assert_called_once_with('mc', 'info')

    def test_package_mode_sensor_fault_commands_full_speed_and_restores_auto(self):
        broken = copy.deepcopy(self.sensors)
        broken['SYS_FAN2-1']['value'] = 0

        def end_cycle(*args):
            fan.stop = True
            return 0

        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / 'status.json'
            with patch.object(fan, 'read_config', return_value=self.config), \
                 patch.object(fan, 'command', return_value=IDENTITY), \
                 patch.object(fan, 'read_sensors', side_effect=[self.sensors, broken]), \
                 patch.object(fan, 'core_temperatures', return_value=(
                     40, 100, [40, 40, 35, 35], {'0': [40, 40], '1': [35, 35]}
                 )), \
                 patch.object(fan.CPULoad, 'sample', return_value=0), \
                 patch.object(fan, 'STATE', str(status)), \
                 patch.object(fan, 'ControlServer') as control, \
                 patch.object(fan, 'manual', return_value=100) as manual, \
                 patch.object(fan, 'automatic') as automatic, \
                 patch.object(fan, 'remaining_delay', side_effect=end_cycle), \
                 patch.object(fan, 'notify'), patch('signal.signal'), \
                 patch('sys.argv', ['controller']), contextlib.redirect_stdout(io.StringIO()):
                control.return_value.overrides = {}
                control.return_value.poll.return_value = ([], set())
                fan.main()
                manual.assert_called_once_with(100)
                automatic.assert_called_once()
            result = json.loads(status.read_text())
            self.assertEqual(result['fan_control_mode'], 'per_package')
            self.assertIn('fan failure: SYS_FAN2-1', result['faults'])
            self.assertEqual(set(result['fan_duty_percent'].values()), {100})
            self.assertEqual(set(result['fan_raw'].values()), {63})
