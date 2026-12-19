import os.path
import sys
import unittest
from unittest import mock

from pyperf.tests import get_output


class CPUQuotaTests(unittest.TestCase):
    def show(self, quota):
        from pyperf._system import CPUQuota

        system = mock.Mock()
        with mock.patch('pyperf._collect_metadata.get_cgroup_cpu_quota',
                        return_value=quota):
            CPUQuota(system).show()
        return system

    def test_no_quota(self):
        system = self.show(None)
        system.log_state.assert_not_called()
        system.advice.assert_not_called()

    def test_quota(self):
        system = self.show(1.5)
        system.log_state.assert_called_once_with('CPU quota: 1.5 CPUs')
        system.advice.assert_called_once()


class SystemTests(unittest.TestCase):
    def test_show(self):
        args = [sys.executable, '-m', 'pyperf', 'system', 'show']
        proc = get_output(args)

        regex = ('(Run "%s -m pyperf system tune" to tune the system configuration to run benchmarks'
                 '|OK! System ready for benchmarking'
                 '|WARNING: no operation available for your platform)'
                 % os.path.basename(sys.executable))
        self.assertRegex(proc.stdout, regex, msg=proc)

        # The return code is either 0 if the system is tuned or 2 if the
        # system isn't
        # Also it can return 1 if /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
        # is not available
        self.assertIn(proc.returncode, (0, 1, 2), msg=proc)


if __name__ == "__main__":
    unittest.main()
