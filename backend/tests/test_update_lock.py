import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "update_module", Path(__file__).resolve().parents[2] / "scripts/update.py"
)
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)


def test_update_waits_on_writer_without_interrupting_it_and_timeout_is_bounded(tmp_path):
    path = tmp_path / "writer.lock"
    script = 'import fcntl,sys,time\nf=open(sys.argv[1],"a")\nfcntl.flock(f,fcntl.LOCK_EX)\nprint("ready",flush=True)\ntime.sleep(.3)'
    child = subprocess.Popen([sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(RuntimeError, match="writer_busy"):
            with update.quiescent_writer(path, timeout=0.01):
                raise AssertionError("must still be locked")
        assert child.poll() is None
        with update.quiescent_writer(path, timeout=3):
            pass
        assert child.wait(timeout=3) == 0
        with update.quiescent_writer(path, timeout=0.1):
            pass
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=3)
