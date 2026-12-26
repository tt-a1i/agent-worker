"""Run the unittest suite in separate processes so mocks can change process state."""
import io
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def run_group(group):
    # Print each group's output together so concurrent tracebacks stay readable.
    log = io.StringIO()
    result = unittest.TextTestRunner(stream=log, verbosity=2).run(unittest.TestSuite(group))
    return log.getvalue(), result.testsRun, len(result.skipped), result.wasSuccessful()


def main():
    start = time.monotonic()
    loader = unittest.TestLoader()
    tests = list(cases(loader.discover(str(Path(__file__).resolve().parent))))
    if loader.errors:
        raise SystemExit("\n".join(loader.errors))
    if not tests:
        raise SystemExit("No tests discovered")
    # Extra groups keep workers busy while other groups wait on real timeouts.
    workers = min(6, len(tests))
    groups = min(workers * 3, len(tests))
    passed = True
    count = skipped = 0
    print(f"Python {sys.version.split()[0]}: {len(tests)} tests, {workers} processes", flush=True)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(run_group, tests[i::groups]) for i in range(groups)]
        for job in as_completed(jobs):
            log, ran, skips, ok = job.result()
            sys.stderr.write(log)
            count += ran
            skipped += skips
            passed &= ok
    print(f"Ran {count} of {len(tests)} tests in {time.monotonic() - start:.3f}s (skipped={skipped})")
    return 0 if passed and count == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
