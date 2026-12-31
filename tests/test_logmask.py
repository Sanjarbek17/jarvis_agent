import subprocess
import sys
from pathlib import Path

from core import logmask

HERE = Path(__file__).resolve().parent.parent


def test_mask_and_pipe(tmp_path):
    (tmp_path / "dev" / "x").mkdir(parents=True)
    (tmp_path / "dev" / "x" / ".env").write_text("MY_SECRET=zzTOPsecret9999\nDEBUG=true\n")
    tab = logmask.table(tmp_path / "dev")
    assert logmask.mask('{"a": "zzTOPsecret9999 true"}\n', tab) == '{"a": "[REDACTED:MY_SECRET] true"}\n'
    r = subprocess.run([sys.executable, str(HERE / "scripts" / "mask_pipe.py"), "--", "sh", "-c",
                        "echo zzTOPsecret9999; exit 3"], capture_output=True, text=True, env={"HOME": str(tmp_path)})
    assert r.returncode == 3 and r.stdout == "[REDACTED:MY_SECRET]\n"
