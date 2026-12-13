# Some suites execute on import and need isolated processes. Run python3 -m tests.
import glob
import os

_KEEP = {"test_regressions.py", "test_local_trigger_data.py", "test_callout_review_fixes.py",
         "test_review_boundaries.py", "test_engine_contracts.py", "test_connection_recovery.py"}

collect_ignore = [
    os.path.basename(p)
    for p in glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_*.py"))
    if os.path.basename(p) not in _KEEP
]
