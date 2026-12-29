"""Run every test in its own process, several at a time: python3 -B -m tests.run_parallel"""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def test_ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_ids(item)
        else:
            yield item.id()


def run(identifier):
    result = subprocess.run([sys.executable, "-B", "-m", "unittest", identifier], cwd=ROOT,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return identifier, result


def main():
    identifiers = sorted(test_ids(unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))))
    failures = 0
    with ThreadPoolExecutor(max(2, min(6, (os.cpu_count() or 2) // 2))) as pool:
        for identifier, result in pool.map(run, identifiers):
            if result.returncode:
                failures += 1
                print(f"FAIL {identifier}\n{result.stdout}{result.stderr}")
    print(f"{len(identifiers) - failures}/{len(identifiers)} tests passed.")
    return int(bool(failures) or not identifiers)


if __name__ == "__main__":
    sys.exit(main())
