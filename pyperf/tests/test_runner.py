import collections
import os.path
import pstats
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import ExitStack
from unittest import mock

import pyperf
from pyperf import tests
from pyperf._hooks import HookBase
from pyperf._utils import create_pipe, MS_WINDOWS, shell_quote


def check_args(loops, a, b):
    if a != 1:
        raise ValueError
    if b != 2:
        raise ValueError
    # number of loops => number of seconds
    return loops


Result = collections.namedtuple('Result', 'runner bench stdout')


class TestRunner(unittest.TestCase):
    def create_runner(self, args, **kwargs):
        # hack to be able to create multiple instances per process
        pyperf.Runner._created.clear()

        runner = pyperf.Runner(**kwargs)
        # disable CPU affinity to not pollute stdout
        runner._cpu_affinity = lambda: None
        runner.parse_args(args)
        return runner

    def exec_runner(self, *args, **kwargs):
        def fake_timer():
            t = fake_timer.value
            fake_timer.value += 1.0
            return t
        fake_timer.value = 0.0

        def fake_get_clock_info(clock):
            class ClockInfo:
                implementation = 'fake_clock'
                resolution = 1.0
            return ClockInfo()

        name = kwargs.pop('name', 'bench')
        time_func = kwargs.pop('time_func', None)

        runner = self.create_runner(args, **kwargs)

        with mock.patch('time.perf_counter', fake_timer):
            with mock.patch('time.get_clock_info', fake_get_clock_info):
                with tests.capture_stdout() as stdout:
                    with tests.capture_stderr() as stderr:
                        if time_func:
                            bench = runner.bench_time_func(name, time_func)
                        else:
                            bench = runner.bench_func(name, check_args, None, 1, 2)

        stdout = stdout.getvalue()
        stderr = stderr.getvalue()
        if '--stdout' not in args:
            self.assertEqual(stderr, '')

        # check bench_time_func() bench
        self.assertIsInstance(bench, pyperf.Benchmark)
        self.assertEqual(bench.get_name(), name)
        self.assertEqual(bench.get_nrun(), 1)

        return Result(runner, bench, stdout)

    def test_worker(self):
        result = self.exec_runner('--worker', '-l1', '-w1')
        self.assertRegex(result.stdout,
                         r'^bench: Mean \+- std dev: 1\.00 sec \+- 0\.00 sec\n$')

    def test_debug_single_value(self):
        result = self.exec_runner('--debug-single-value', '--worker')
        self.assertEqual(result.bench.get_nvalue(), 1)

    def test_profile_time_func(self):
        with tempfile.NamedTemporaryFile('wb+') as tmp:
            name = tmp.name
        args = ['--worker', '-l1', '-w1', '--profile', name]
        runner = self.create_runner(args)

        def time_func(loops):
            return 1.0

        runner.bench_time_func('bench1', time_func)

        try:
            s = pstats.Stats(name)
            assert len(s.get_stats_profile().func_profiles)
        finally:
            if os.path.isfile(name):
                os.unlink(name)

    def test_profile_func(self):
        with tempfile.NamedTemporaryFile('wb+') as tmp:
            name = tmp.name
        args = ['--worker', '-l1', '-w1', '--profile', name]
        runner = self.create_runner(args)

        def external():
            return [1] * 1000

        def func():
            external()
            return 1.0

        runner.bench_func('bench1', func)

        try:
            import pstats
            s = pstats.Stats(name)
            assert len(s.get_stats_profile().func_profiles)
        finally:
            if os.path.isfile(name):
                os.unlink(name)

    def test_pipe(self):
        rpipe, wpipe = create_pipe()
        with rpipe:
            with wpipe:
                arg = wpipe.to_subprocess()
                # Don't close the file descriptor, it is closed by
                # the Runner class
                wpipe._fd = None

                result = self.exec_runner('--pipe', str(arg),
                                          '--worker', '-l1', '-w1')

            with rpipe.open_text() as rfile:
                bench_json = rfile.read()

        self.assertEqual(bench_json,
                         tests.benchmark_as_json(result.bench))

    def test_pipe_with_timeout(self):
        rpipe, wpipe = create_pipe()
        with rpipe:
            with wpipe:
                arg = wpipe.to_subprocess()
                # Don't close the file descriptor, it is closed by
                # the Runner class
                wpipe._fd = None

                result = self.exec_runner('--pipe', str(arg),
                                          '--worker', '-l1', '-w1')

            # Mock the select to make the read pipeline not ready
            with mock.patch('pyperf._utils.select.select',
                            return_value=(False, False, False)):
                with self.assertRaises(TimeoutError) as cm:
                    rpipe.read_text(timeout=0.1)
                self.assertEqual(str(cm.exception),
                         'Timed out after 0.1 seconds')

            # Mock the select to make the read pipeline ready
            with mock.patch('pyperf._utils.select.select',
                            return_value=(True, False, False)):
                bench_json = rpipe.read_text(timeout=0.1)
                self.assertEqual(bench_json.rstrip(),
                                 tests.benchmark_as_json(result.bench).rstrip())

    def test_json_exists(self):
        with tempfile.NamedTemporaryFile('wb+') as tmp:

            with tests.capture_stdout() as stdout:
                try:
                    self.create_runner(['--worker', '-l1', '-w1',
                                        '--output', tmp.name])
                except SystemExit as exc:
                    self.assertEqual(exc.code, 1)

            self.assertEqual('ERROR: The JSON file %r already exists'
                             % tmp.name,
                             stdout.getvalue().rstrip())

    def test_verbose_metadata(self):
        result = self.exec_runner('--worker', '-l1', '-w1',
                                  '--verbose', '--metadata')
        self.assertRegex(result.stdout,
                         r'^'
                         r'(?:Warmup [0-9]+: 1\.00 sec \(loops: [0-9]+, raw: 1\.00 sec\)\n)+'
                         r'\n'
                         r'(?:Value [0-9]+: 1\.00 sec\n)+'
                         r'\n'
                         r'Metadata:\n'
                         r'(?:- .*\n)+'
                         r'\n'
                         r'bench: Mean \+- std dev: 1\.00 sec \+- 0\.00 sec\n$')

    def test_loops_calibration(self):
        def time_func(loops):
            # number of iterations => number of microseconds
            return loops * 1e-6

        result = self.exec_runner('--worker', '--calibrate-loops',
                                  '-v', time_func=time_func)

        for run in result.bench.get_runs():
            self.assertEqual(run.get_total_loops(), 2 ** 17)

        expected = textwrap.dedent('''
            Warmup 1: 1.00 us (loops: 1, raw: 1.00 us)
            Warmup 2: 1.00 us (loops: 2, raw: 2.00 us)
            Warmup 3: 1.00 us (loops: 4, raw: 4.00 us)
            Warmup 4: 1.00 us (loops: 8, raw: 8.00 us)
            Warmup 5: 1.00 us (loops: 16, raw: 16.0 us)
            Warmup 6: 1.00 us (loops: 32, raw: 32.0 us)
            Warmup 7: 1.00 us (loops: 64, raw: 64.0 us)
            Warmup 8: 1.00 us (loops: 128, raw: 128 us)
            Warmup 9: 1.00 us (loops: 256, raw: 256 us)
            Warmup 10: 1.00 us (loops: 512, raw: 512 us)
            Warmup 11: 1.00 us (loops: 1024, raw: 1.02 ms)
            Warmup 12: 1.00 us (loops: 2048, raw: 2.05 ms)
            Warmup 13: 1.00 us (loops: 4096, raw: 4.10 ms)
            Warmup 14: 1.00 us (loops: 8192, raw: 8.19 ms)
            Warmup 15: 1.00 us (loops: 2^14, raw: 16.4 ms)
            Warmup 16: 1.00 us (loops: 2^15, raw: 32.8 ms)
            Warmup 17: 1.00 us (loops: 2^16, raw: 65.5 ms)
            Warmup 18: 1.00 us (loops: 2^17, raw: 131 ms)

        ''').strip()
        self.assertIn(expected, result.stdout)

    def test_loops_calibration_min_time(self):
        def time_func(loops):
            # number of iterations => number of microseconds
            return loops * 1e-6

        result = self.exec_runner('--worker', '--calibrate-loops',
                                  '--min-time', '0.001',
                                  time_func=time_func)
        for run in result.bench.get_runs():
            self.assertEqual(run.get_total_loops(), 2 ** 10)

    def test_json_file(self):
        with tests.temporary_directory() as tmpdir:
            filename = os.path.join(tmpdir, 'test.json')

            result = self.exec_runner('--worker', '-l1', '-w1',
                                      '--output', filename)

            loaded = pyperf.Benchmark.load(filename)
            tests.compare_benchmarks(self, loaded, result.bench)

    def test_time_func_zero(self):
        runner = self.create_runner(['--worker', '-l1', '-w1'])

        def time_func(loops):
            return 0

        with self.assertRaises(ValueError) as cm:
            runner.bench_time_func('bench', time_func)
        self.assertEqual(str(cm.exception),
                         'benchmark function returned zero')

    def test_calibration_zero(self):
        runner = self.create_runner(['--worker', '--calibrate-loops'])

        def time_func(loops):
            return 0

        with self.assertRaises(SystemExit):
            with tests.capture_stdout() as stdout:
                runner.bench_time_func('bench', time_func)
        self.assertIn('ERROR: failed to calibrate the number of loops',
                      stdout.getvalue())

    def check_calibrate_loops(self, runner, time_func, warmups):
        with tests.capture_stdout():
            bench = runner.bench_time_func('bench', time_func)

        runs = bench.get_runs()
        self.assertEqual(len(runs), 1)
        run = runs[0]

        self.assertEqual(run.warmups, warmups)

    def test_calibrate_loops(self):
        args = ['--worker', '-w0', '-n2', '--min-time=1.0',
                '--calibrate-loops']
        runner = self.create_runner(args)

        def time_func(loops):
            if loops < 8:
                return 0.5
            else:
                return 1.0
        time_func.step = 0

        warmups = (
            (1, 0.5),
            (2, 0.5 / 2),
            (4, 0.5 / 4),

            # warmup 1: dt >= min_time
            (8, 1.0 / 8),
            # warmup 2
            (8, 1.0 / 8))
        self.check_calibrate_loops(runner, time_func, warmups)

    def test_calibrate_loops_jit(self):
        args = ['--worker', '-w0', '-n2', '--min-time=1.0',
                '--calibrate-loops']
        runner = self.create_runner(args)

        # Simulate PyPy JIT: running the same function becomes faster
        # after 2 values while running warmup values
        def time_func(loops):
            if loops < 16:
                return 0

            time_func.step += 1
            if time_func.step == 1:
                return 3.0
            elif time_func.step == 2:
                return 0.5
            else:
                return 1.0
        time_func.step = 0

        warmups = (
            # first calibration values are zero
            (1, 0.0),
            (2, 0.0),
            (4, 0.0),
            (8, 0.0),

            # warmup 1: first non-zero calibration value
            (16, 3.0 / 16),

            # warmup 2: JIT triggered, dt < min_time,
            # double number of loops
            (16, 0.5 / 16),
            # warmup 3
            (32, 1.0 / 32))
        self.check_calibrate_loops(runner, time_func, warmups)

    def test_recalibrate_loops_jit(self):
        args = ['--worker', '-w0', '-n2', '--min-time=1.0',
                '--recalibrate-loops', '--loops=16']
        runner = self.create_runner(args)

        # Simulate PyPy JIT: running the same function becomes faster
        # after 2 values while running warmup values
        def time_func(loops):
            time_func.step += 1
            if time_func.step == 1:
                return 1.0
            elif time_func.step == 2:
                return 0.5
            else:
                return 1.0
        time_func.step = 0

        warmups = (
            # warmup 1
            (16, 1.0 / 16),
            # warmup 2: JIT optimized code, dt < min_time
            # double the number of loops
            (16, 0.5 / 16),
            # warmup 3, new try with loops x 2
            (32, 1.0 / 32))
        self.check_calibrate_loops(runner, time_func, warmups)

    def test_loops_power(self):
        # test 'x^y' syntax for loops
        runner = self.create_runner(['--loops', '2^8'])
        self.assertEqual(runner.args.loops, 256)

    def check_two_benchmarks(self, task=None):
        args = ['--worker', '--loops=1', '-w0', '-n3']
        if task is not None:
            args.append('--worker-task=%s' % task)
        runner = self.create_runner(args)

        def time_func(loops):
            return 1.0

        def time_func2(loops):
            return 2.0

        with tests.capture_stdout():
            bench1 = runner.bench_time_func('bench1', time_func)
            bench2 = runner.bench_time_func('bench2', time_func2)

        return (bench1, bench2)

    def test_two_benchmarks(self):
        bench1, bench2 = self.check_two_benchmarks()

        self.assertEqual(bench1.get_name(), 'bench1')
        self.assertEqual(bench1.get_values(), (1.0, 1.0, 1.0))
        self.assertEqual(bench2.get_name(), 'bench2')
        self.assertEqual(bench2.get_values(), (2.0, 2.0, 2.0))

    def test_worker_task(self):
        bench1, bench2 = self.check_two_benchmarks(task=0)
        self.assertEqual(bench1.get_name(), 'bench1')
        self.assertEqual(bench1.get_values(), (1.0, 1.0, 1.0))
        self.assertIs(bench2, None)

        bench1, bench2 = self.check_two_benchmarks(task=1)
        self.assertIs(bench1, None)
        self.assertEqual(bench2.get_name(), 'bench2')
        self.assertEqual(bench2.get_values(), (2.0, 2.0, 2.0))

        bench1, bench2 = self.check_two_benchmarks(task=2)
        self.assertIs(bench1, None)
        self.assertIs(bench2, None)

    def test_show_name(self):
        result = self.exec_runner('--worker', '-l1', '-w1', name='NAME')
        self.assertRegex(result.stdout,
                         r'^NAME: Mean \+- std dev: 1\.00 sec \+- 0\.00 sec\n$')

        result = self.exec_runner('--worker', '-l1', '-w1', name='NAME', show_name=False)
        self.assertRegex(result.stdout,
                         r'^Mean \+- std dev: 1\.00 sec \+- 0\.00 sec\n$')

    def test_compare_to(self):
        def time_func(loops):
            return 1.0

        def abs_executable(python):
            return python

        run = pyperf.Run([1.5],
                         metadata={'name': 'name'},
                         collect_metadata=False)
        bench = pyperf.Benchmark([run])
        suite = pyperf.BenchmarkSuite([bench])

        with ExitStack() as cm:
            def popen(*args, **kw):
                mock_popen = mock.Mock()
                mock_popen.wait.return_value = 0
                return mock_popen

            mock_subprocess = cm.enter_context(mock.patch('pyperf._manager.subprocess'))
            mock_subprocess.Popen.side_effect = popen

            cm.enter_context(mock.patch('pyperf._runner.abs_executable',
                             side_effect=abs_executable))
            cm.enter_context(mock.patch('pyperf._manager._load_suite_from_pipe',
                                        return_value=suite))

            args = ["--python=python3.8", "--compare-to=python3.6", "--min-time=5",
                    "-p1", "-w3", "-n7", "-l11"]
            runner = self.create_runner(args)
            with tests.capture_stdout():
                runner.bench_time_func('name', time_func)

            def popen_call(python):
                args = [python, mock.ANY, '--worker',
                        '--pipe', mock.ANY, '--worker-task=0',
                        '--values', '7', '--min-time', '5.0',
                        '--loops', '11', '--warmups', '3']
                kw = {}
                if MS_WINDOWS:
                    kw['close_fds'] = False
                else:
                    kw['pass_fds'] = mock.ANY
                return mock.call(args, env=mock.ANY, **kw)

            call1 = popen_call('python3.6')
            call2 = popen_call('python3.8')
            mock_subprocess.Popen.assert_has_calls([call1, call2])

    def test_parse_args_twice_error(self):
        args = ["--worker", '-l1', '-w1']
        runner = self.create_runner(args)
        with self.assertRaises(RuntimeError):
            runner.parse_args(args)

    def test_is_worker(self):
        for args, expected in (([], False), (['--worker', '-l1', '-w0'], True)):
            for parsed in (False, True):
                with self.subTest(args=args, parsed=parsed):
                    pyperf.Runner._created.clear()
                    runner = pyperf.Runner()
                    if parsed:
                        runner.parse_args(args)
                    with mock.patch.object(sys, 'argv', ['benchmark.py'] + args):
                        self.assertIs(runner.is_worker(), expected)
                        namespace = runner.args
                        self.assertIs(runner.is_worker(), expected)
                        self.assertIs(runner.args, namespace)

    def test_is_worker_guards_benchmark_suite(self):
        source = textwrap.dedent('''
            import pyperf

            def noop():
                pass

            runner = pyperf.Runner(values=1, processes=1, loops=1, warmups=0)
            benchmarks = [runner.bench_func('first', noop),
                          runner.bench_func('second', noop)]
            if not runner.is_worker():
                suite = pyperf.BenchmarkSuite(benchmarks)
                print('suite: ' + ', '.join(suite.get_benchmark_names()))
        ''')
        with tests.temporary_file(suffix='.py') as filename:
            with open(filename, 'w', encoding='utf-8') as script:
                script.write(source)
            result = tests.get_output([sys.executable, filename, '--quiet'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count('suite: first, second'), 1)

    def test_duplicated_named(self):
        def time_func(loops):
            return 1.0

        runner = self.create_runner('-l1 -w0 -n1 --worker'.split())
        with tests.capture_stdout():
            runner.bench_time_func('optim', time_func)
            with self.assertRaises(ValueError) as cm:
                runner.bench_time_func('optim', time_func)

        self.assertEqual(str(cm.exception),
                         "duplicated benchmark name: 'optim'")

    def test_bench_command(self):
        args = [sys.executable, '-c', 'pass']

        runner = self.create_runner('-l1 -w0 -n1 --worker'.split())
        with tests.capture_stdout():
            bench = runner.bench_command('bench', args)

        self.assertEqual(bench.get_metadata()['command'],
                         ' '.join(map(shell_quote, args)))

    def test_hook_command(self):
        args = [sys.executable, '-c', 'pass']

        runner = self.create_runner('-l1 -w0 -n1 --worker --hook _test_hook'.split())
        with tests.capture_stdout():
            bench = runner.bench_command('bench', args)

        self.assertEqual(bench.get_metadata()['command'],
                         ' '.join(map(shell_quote, args)))
        self.assertEqual(bench.get_metadata()["hooks"],
                         "_test_hook")

    def test_custom_hook(self):
        class State:
            inited = 0
            entered = 0
            exited = 0

        s = State()

        class CustomHook(HookBase):
            name = "custom_hook"

            @staticmethod
            def load():
                return lambda: CustomHook(s)

            def __init__(self, state):
                self.state = state
                self.state.inited += 1

            def __enter__(self):
                self.state.entered += 1

            def __exit__(self, _exc_type, _exc_value, _traceback):
                self.state.exited += 1

            def teardown(self, metadata):
                metadata[self.name] = "done"

        args = '-l1 -w0 -n1 --worker --verbose --hook custom_hook'.split()
        runner = self.create_runner(args, hooks=[CustomHook])
        def time_func(loops):
            return 1.0

        bench = runner.bench_time_func('bench1', time_func)
        self.assertEqual(bench.get_metadata()["hooks"], CustomHook.name)
        self.assertEqual(bench.get_metadata()[CustomHook.name], "done")
        self.assertEqual(s.inited, 1)
        self.assertEqual(s.entered, 1)
        self.assertEqual(s.exited, 1)

    def test_single_instance(self):
        runner1 = self.create_runner([])   # noqa
        with self.assertRaises(RuntimeError):
            runner2 = pyperf.Runner()   # noqa

    def test_no_script_file_sets_program_args_none(self):
        for argv0 in ('', '-c', '-'):
            with (
                self.subTest(argv0=argv0),
                mock.patch.object(sys, 'argv', [argv0]),
            ):
                runner = self.create_runner([])
                self.assertIsNone(runner._program_args)

        # Explicit program_args is preserved even without a script file
        with mock.patch.object(sys, 'argv', ['']):
            runner = self.create_runner([], program_args=('-m', 'custom'))
            self.assertEqual(runner._program_args, ('-m', 'custom'))

        # Missing __main__.__file__ also disables default script re-execution
        fake_main = mock.Mock(spec=[])
        with (
            mock.patch.object(sys, 'argv', ['interactive']),
            mock.patch.dict(sys.modules, {'__main__': fake_main}),
        ):
            runner = self.create_runner([])
            self.assertIsNone(runner._program_args)

    def test_timeit_in_python_c_and_repl(self):
        with tests.temporary_directory() as tmpdir:
            out_json = os.path.join(tmpdir, 'out.json')
            code = textwrap.dedent('''
                import pyperf
                r = pyperf.Runner(values=2, processes=1, loops=1, warmups=0,
                                  metadata={'runner_meta': 'yes'})
                r.timeit('first', 'x = 1 + 1',
                         setup='a = 1\\nb = 2',
                         teardown='del a',
                         inner_loops=2,
                         duplicate=2,
                         metadata={'bench_meta': 'ok'})
                r.timeit('-neg', ['-x', '-1'],
                         setup='-1; x = 1',
                         teardown='-1')
            ''')
            result = tests.get_output([sys.executable, '-c', code, '--output', out_json])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('first: Mean +- std dev:', result.stdout)
            self.assertIn('-neg: Mean +- std dev:', result.stdout)

            suite = pyperf.BenchmarkSuite.load(out_json)
            self.assertEqual(suite.get_benchmark_names(), ['first', '-neg'])
            meta = suite.get_benchmark('first').get_metadata()
            self.assertEqual(meta['runner_meta'], 'yes')
            self.assertEqual(meta['bench_meta'], 'ok')
            self.assertEqual(meta['inner_loops'], 4)
            self.assertEqual(meta['timeit_duplicate'], 2)

        # Piped stdin simulates REPL (sys.argv[0] == '') and 'python -' (sys.argv[0] == '-')
        repl_code = (
            "import pyperf\n"
            "r = pyperf.Runner(values=2, processes=1, loops=1, warmups=0)\n"
            "r.timeit('repl_one', '1 + 1')\n"
            "r.timeit('repl_two', 'sorted(s, key=f)', "
            "setup='f = lambda x: x; s = list(range(10))')\n"
        )
        for cmd in ([sys.executable], [sys.executable, '-']):
            with self.subTest(cmd=cmd):
                proc = subprocess.run(
                    cmd, input=repl_code, capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn('repl_one: Mean +- std dev:', proc.stdout)
                self.assertIn('repl_two: Mean +- std dev:', proc.stdout)

    def test_no_script_file_errors_and_in_process(self):
        # bench_func, bench_async_func, and timeit(globals=...) raise clear RuntimeError
        # without --in-process when no script file exists
        cases = [
            "r.bench_func('f', lambda: 1 + 1)",
            "async def f(): return 1\nr.bench_async_func('af', f)",
            "r.timeit('g', 'x + 1', globals={'x': 1})",
            # After a delegated timeit() call, _program_args must be restored to None
            "r.timeit('ok', '1 + 1')\nr.bench_func('after', lambda: 1 + 1)",
        ]
        for snippet in cases:
            with self.subTest(snippet=snippet):
                code = (
                    "import pyperf\n"
                    "r = pyperf.Runner(values=2, processes=1, loops=1, warmups=0)\n"
                    + snippet
                )
                proc = tests.get_output([sys.executable, '-c', code])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('RuntimeError', proc.stderr)
                self.assertIn('--in-process', proc.stderr)

        # With --in-process, bench_func and timeit(globals=...) succeed in python -c
        in_proc_code = textwrap.dedent('''
            import pyperf
            r = pyperf.Runner(values=2, processes=1, loops=1, warmups=0)
            r.bench_func('f', lambda: 1 + 1)
            r.timeit('g', 'x + 1', globals={'x': 1})
        ''')
        proc = tests.get_output([sys.executable, '-c', in_proc_code, '--in-process'])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('f: Mean +- std dev:', proc.stdout)
        self.assertIn('g: Mean +- std dev:', proc.stdout)


class TestRunnerCPUAffinity(unittest.TestCase):
    def create_runner(self, args, **kwargs):
        # hack to be able to create multiple instances per process
        pyperf.Runner._created.clear()
        runner = pyperf.Runner(**kwargs)
        runner.parse_args(args)
        return runner

    def test_cpu_affinity_args(self):
        runner = self.create_runner(['-v', '--affinity=3,7'])

        with mock.patch('pyperf._runner.set_cpu_affinity') as mock_setaffinity:
            with tests.capture_stdout() as stdout:
                runner._cpu_affinity()

        self.assertEqual(runner.args.affinity, '3,7')
        self.assertEqual(stdout.getvalue(),
                         'Pin process to CPUs: 3,7\n')
        mock_setaffinity.assert_called_once_with([3, 7])

    def test_cpu_affinity_isolcpus(self):
        runner = self.create_runner(['-v'])

        with mock.patch('pyperf._runner.set_cpu_affinity') as mock_setaffinity:
            with mock.patch('pyperf._runner.get_isolated_cpus', return_value=[1, 2]):
                with tests.capture_stdout() as stdout:
                    runner._cpu_affinity()

        self.assertEqual(runner.args.affinity, '1-2')
        self.assertEqual(stdout.getvalue(),
                         'Pin process to isolated CPUs: 1-2\n')
        mock_setaffinity.assert_called_once_with([1, 2])

    def test_cpu_affinity_no_isolcpus(self):
        runner = self.create_runner(['-v'])

        with mock.patch('pyperf._runner.set_cpu_affinity') as mock_setaffinity:
            with mock.patch('pyperf._runner.get_isolated_cpus', return_value=None):
                runner._cpu_affinity()

        self.assertFalse(runner.args.affinity)
        self.assertEqual(mock_setaffinity.call_count, 0)


if __name__ == "__main__":
    unittest.main()
