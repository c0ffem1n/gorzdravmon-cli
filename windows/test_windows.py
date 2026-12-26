"""Run Windows tests, reusing the Linux-neutral synthetic portal fixtures."""
import runpy
from pathlib import Path
import main  # Import Windows entrypoint first; fixtures import the same module.

HERE = Path(__file__).resolve().parent
for test in ("test_schedule.py", "test_autobook.py"):
    runpy.run_path(str(HERE.parent / test), run_name="__main__")
runpy.run_path(str(HERE / "test_patient.py"), run_name="__main__")
