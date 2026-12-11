"""Benchmark Center job entry point: python scripts/benchcenter_run.py <request.json>
Started by benchcenter.api as a manager job; see benchcenter/runner.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from benchcenter import runner  # noqa: E402

if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('usage: benchcenter_run.py <request.json>')
    runner.main(sys.argv[1])
