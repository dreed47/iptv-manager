"""Runs the whole test suite in about half a minute instead of several.

The streaming tests in test_engine.py play a channel in real time, so they mostly wait.
Each of them gets its own process, and every other test file gets one, all side by side.

    python tests/run_fast.py
"""
import os
import re
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ONE_BY_ONE = {"test_engine"}


def every_test(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from every_test(item)
        else:
            yield item.id()


def run(job: str) -> tuple[str, int, int, str]:
    """The job, its exit status, how many tests ran, and what it printed."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([HERE, ROOT])}
    done = subprocess.run([sys.executable, "-m", "unittest", job], cwd=ROOT, env=env, text=True,
                          errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    ran = re.findall(r"^Ran (\d+) tests? in", done.stdout, re.M)
    return job, done.returncode, int(ran[-1]) if ran else 0, done.stdout


def main() -> int:
    started = time.monotonic()
    os.chdir(ROOT)
    sys.path.insert(0, ROOT)
    tests = list(every_test(unittest.defaultTestLoader.discover(HERE, top_level_dir=HERE)))
    # A set, so a file that can't be imported becomes one failing job of its own.
    jobs = {t if t.split(".")[0] in ONE_BY_ONE else t.split(".")[0] for t in tests
            if not t.startswith("unittest.")}
    broken = [t for t in tests if t.startswith("unittest.")]
    with ThreadPoolExecutor(max_workers=max(8, len(jobs))) as pool:
        results = list(pool.map(run, sorted(jobs)))
    failed = [r for r in results if r[1] != 0]
    for job, _, _, output in failed:
        print(f"===== {job}\n{output}")
    for test in broken:
        print(f"Could not load: {test}")
    ran = sum(r[2] for r in results)
    ok = not failed and not broken and ran == len(tests)
    print(f"Ran {ran} of {len(tests)} tests in {time.monotonic() - started:.0f} s: "
          f"{'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
