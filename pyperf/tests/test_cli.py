import unittest

import pyperf
from pyperf import _cli as cli


class CLITests(unittest.TestCase):
    def test_format_result(self):
        run = pyperf.Run([1.0, 1.5, 2.0],
                         warmups=[(1, 3.0)],
                         metadata={'name': 'mybench'},
                         collect_metadata=False)
        bench = pyperf.Benchmark([run])
        self.assertEqual(cli.format_result_value(bench),
                         '1.50 sec +- 0.50 sec')
        self.assertEqual(cli.format_result(bench),
                         'Mean +- std dev: 1.50 sec +- 0.50 sec')

    def test_format_stats_with_different_loop_counts(self):
        runs = [
            pyperf.Run([1.0, 1.1, 1.2],
                       metadata={'name': 'bench', 'loops': loops,
                                 'inner_loops': 2},
                       collect_metadata=False)
            for loops in (3, 4)
        ]
        lines = []
        cli.format_stats(pyperf.Benchmark(runs), lines)
        self.assertIn(
            'Loop iterations per value: 7.0 (average) '
            '(3.5 outer-loops (average) x 2 inner-loops)',
            lines)

    def test_format_result_calibration(self):
        run = pyperf.Run([], warmups=[(100, 1.0)],
                         metadata={'name': 'bench', 'loops': 100},
                         collect_metadata=False)
        bench = pyperf.Benchmark([run])
        self.assertEqual(cli.format_result_value(bench),
                         '<calibration: 100 loops>')
        self.assertEqual(cli.format_result(bench),
                         'Calibration: 100 loops')
        self.assertRaises(ValueError, bench.median)


if __name__ == "__main__":
    unittest.main()
