import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch, call

MODULE = Path(__file__).resolve().parents[1] / 'deployment/device_ingress/return_route.py'
spec = importlib.util.spec_from_file_location('device_return_route', MODULE)
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)

class DeviceReturnRouteTests(unittest.TestCase):
    def setUp(self):
        self.config = {'interface': 'enp4s0', 'localAddress': '10.88.2.10/16', 'gateway': '10.88.0.2'}

    def test_marks_only_confirmed_router_to_device_port(self):
        rules = route.render(self.config, '58:67:08:fd:e6:a8')
        self.assertIn('iifname "enp4s0" ether saddr 58:67:08:fd:e6:a8', rules)
        self.assertIn('ip daddr 10.88.2.10 tcp dport 23989 ct direction original', rules)
        self.assertIn('ip saddr 10.88.2.10 tcp sport 23989 ct direction reply ct mark 0x484e0002', rules)
        self.assertNotIn('flush ruleset', rules)
        # Router NAT happens before the host; host conntrack has no DNAT status.
        self.assertNotIn('ct status dnat', rules)

    def test_rejects_untrusted_or_wrong_subnet_gateways(self):
        for gateway in ('8.8.8.8', '10.89.0.2', '10.88.2.10'):
            with self.subTest(gateway=gateway), self.assertRaises(ValueError):
                route.validate({**self.config, 'gateway': gateway})
        with self.assertRaises(ValueError): route.render(self.config, 'not-a-mac')

    def test_reserved_table_is_specific_to_device_ingress(self):
        self.assertEqual(route.ROUTE_TABLE, '23989')
        self.assertEqual(route.PREFERENCE, '12389')
        self.assertEqual(route.MARK, '0x484e0002')

    def test_network_recovers_after_backoff_without_more_retries(self):
        failures = [route.subprocess.CalledProcessError(2, ['ip', 'route']),
                    RuntimeError('Return gateway neighbor is unresolved'),
                    route.subprocess.TimeoutExpired(['ping'], 3)]
        with patch.object(route, 'apply', side_effect=[*failures, None]) as apply, \
                patch.object(route.time, 'sleep') as sleep, patch('builtins.print'):
            route.apply_with_retry(self.config)
        self.assertEqual(sleep.call_args_list, [call(1), call(3), call(5)])
        self.assertEqual(apply.call_count, 4)

    def test_long_outage_keeps_retrying_every_minute(self):
        with patch.object(route, 'apply', side_effect=[OSError('network unavailable')] * 10 + [None]) as apply, \
                patch.object(route.time, 'sleep') as sleep, patch('builtins.print'):
            route.apply_with_retry(self.config)
        self.assertEqual(sleep.call_args_list, [call(n) for n in (1, 3, 5, 10, 20, 40, 60, 60, 60, 60)])
        self.assertEqual(apply.call_count, 11)

    def test_healthy_network_starts_without_waiting(self):
        with patch.object(route, 'apply') as apply, patch.object(route.time, 'sleep') as sleep:
            route.apply_with_retry(self.config)
        apply.assert_called_once_with(self.config)
        sleep.assert_not_called()

    def test_invalid_config_is_not_retried(self):
        with patch.object(route, 'apply') as apply, patch.object(route.time, 'sleep') as sleep:
            with self.assertRaises(ValueError):
                route.apply_with_retry({**self.config, 'gateway': '8.8.8.8'})
        apply.assert_not_called()
        sleep.assert_not_called()

    def test_operator_interrupt_is_not_retried(self):
        with patch.object(route, 'apply', side_effect=KeyboardInterrupt), patch.object(route.time, 'sleep') as sleep:
            with self.assertRaises(KeyboardInterrupt):
                route.apply_with_retry(self.config)
        sleep.assert_not_called()

if __name__ == '__main__': unittest.main()
