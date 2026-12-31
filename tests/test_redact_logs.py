import json
import os
import time

from scripts import redact_logs


def test_redacts_real_secrets_only_and_leaves_open_logs(tmp_path, capsys):
    dev, logs = tmp_path / "dev", tmp_path / "logs"
    (dev / "x").mkdir(parents=True)
    logs.mkdir()
    (dev / "x" / ".env").write_text("API_KEY=zzTOPsecret9999\nPOSTGRES_PASSWORD=postgres\nSESSIONS_FILE=sessions.json\n"
                                    "SFTPGO_PASSIVE_IP=203.0.113.77\n")
    line = json.dumps({"a": "zzTOPsecret9999 postgresql sessions.json 203.0.113.77"}) + "\r\n"
    old = time.time() - 9999
    for name in ("done.jsonl", "held.jsonl", "fresh.jsonl"):
        (logs / name).write_bytes(line.encode())
        if name != "fresh.jsonl":
            os.utime(logs / name, (old, old))
    args = ["--logs", str(logs), "--dev", str(dev)]
    with open(logs / "held.jsonl", "a"):
        redact_logs.main([*args, "--apply"])
    out = capsys.readouterr().out
    assert "zzTOP" not in out and "redacted 1 files; skipped 2 in use" in out
    assert "held.jsonl (holds API_KEY)" in out and "fresh.jsonl (holds API_KEY)" in out
    assert (logs / "done.jsonl").read_bytes() == line.replace("zzTOPsecret9999", "[REDACTED:API_KEY]").encode()
    assert (logs / "held.jsonl").read_bytes() == line.encode()
    assert abs((logs / "done.jsonl").stat().st_mtime - old) < 1


def test_open_files_survives_a_slow_lsof(monkeypatch, tmp_path):
    import subprocess

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("lsof", 60)
    monkeypatch.setattr(redact_logs.subprocess, "run", slow)
    assert redact_logs.open_files(tmp_path) == set()
