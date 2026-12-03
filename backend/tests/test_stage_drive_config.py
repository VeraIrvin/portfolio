import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "stage-drive-config.py"


def test_credential_staging_keeps_only_selected_remote_and_does_not_replace(tmp_path: Path) -> None:
    source = tmp_path / "source.ini"
    source.write_text(
        '[sample]\ntype = drive\nscope = drive.readonly\ntoken = {"refresh_token":"synthetic-value"}\n'
        '[another]\ntype = drive\ntoken = {"refresh_token":"other-synthetic-value"}\n', encoding="utf-8",
    )
    source.chmod(0o600)
    target = tmp_path / "credentials"
    target.mkdir(mode=0o700)
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        uid, gid = 10001, 10001
        os.chown(target, uid, gid)
    cmd = [sys.executable, str(SCRIPT), str(source), "sample", str(target), "--uid", str(uid), "--gid", str(gid)]
    result = subprocess.run(cmd, check=True, capture_output=True, text=True)
    config = target / "rclone.conf"
    original = config.read_text(encoding="utf-8")
    assert "[sample]" in original and "[another]" not in original
    assert config.stat().st_mode & 0o777 == 0o600
    assert "synthetic-value" not in result.stdout + result.stderr
    with source.open("a", encoding="utf-8") as stream:
        stream.write("another_setting = changed\n")
    rerun = subprocess.run(cmd, capture_output=True, text=True)
    assert rerun.returncode == 1 and "not overwritten" in rerun.stderr
    assert config.read_text(encoding="utf-8") == original


def test_credential_staging_rejects_broader_scope_without_revealing_token(tmp_path: Path) -> None:
    source = tmp_path / "source.ini"
    source.write_text('[sample]\ntype = drive\nscope = drive\ntoken = {"refresh_token":"synthetic-value"}\n')
    source.chmod(0o600)
    target = tmp_path / "credentials"
    target.mkdir(mode=0o700)
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        uid, gid = 10001, 10001
        os.chown(target, uid, gid)
    result = subprocess.run([
        sys.executable, str(SCRIPT), str(source), "sample", str(target), "--uid", str(uid), "--gid", str(gid),
    ], capture_output=True, text=True)
    assert result.returncode == 1
    assert "synthetic-value" not in result.stdout + result.stderr
    assert not list(target.iterdir())
