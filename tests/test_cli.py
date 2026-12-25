import re
import shutil

import pytest

from restore_drill import cli
from restore_drill.demo import CHECKS, build


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return build(tmp_path_factory.mktemp("cli") / "demo", orders=300)


def test_demo_tells_the_whole_story(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["demo", "--orders", "300"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"10:00 +NOT USABLE", out)
    assert out.count("integrity and foreign key checks pass") == 1
    assert re.search(r"Newest usable: .*08-00", out)
    assert re.search(r"Restore time, measured: [\d.]+ s", out)
    assert re.search(r"Data loss, simulated: 4 h \d+ min, \d+ orders", out)
    assert "unchanged" in out
    # It can be repeated, and it does not remove what it did not make.
    assert cli.main(["demo", "--orders", "300"]) == 0
    (tmp_path / "demo" / "made-by-drill").unlink()
    (tmp_path / "demo" / "mine.txt").write_text("keep")
    assert cli.main(["demo"]) == 2
    assert (tmp_path / "demo" / "mine.txt").read_text() == "keep"


def test_verify_exits_by_what_it_found(built, tmp_path, capsys):
    args = ["verify", str(built.backups), "--checks", str(CHECKS)]
    assert cli.main(args) == 0
    assert cli.main([*args, "--at", "2026-03-02T12:00", "--max-loss", "300"]) == 0
    assert cli.main([*args, "--at", "2026-03-02T12:00", "--max-loss", "60"]) == 1
    assert "more than 60 minutes" in capsys.readouterr().out
    folder = tmp_path / "bad"
    folder.mkdir()
    shutil.copy(built.backups / "shop-2026-03-02T10-00.sql.gz", folder)
    assert cli.main(["verify", str(folder), "--checks", str(CHECKS)]) == 1
    assert "No usable backup" in capsys.readouterr().out


def test_a_loss_before_the_backup_does_not_count_as_no_loss(built, capsys):
    args = ["verify", str(built.backups), "--checks", str(CHECKS), "--max-loss", "60"]
    assert cli.main([*args, "--at", "2026-03-02T07:30"]) == 0
    out = capsys.readouterr().out
    assert "Left out, named after 2026-03-02 07:30:00: 4" in out
    assert re.search(r"Newest usable: .*07-00", out)
    assert re.search(r"Data loss at 2026-03-02 07:30:00: 3\d min", out)
    assert cli.main([*args, "--at", "2026-03-02T05:30"]) == 1
    out = capsys.readouterr().out
    assert "Left out, named after 2026-03-02 05:30:00: 6" in out
    assert "No usable backup" in out


def test_a_backup_that_cannot_be_read_is_not_judged(built, tmp_path, capsys):
    path = tmp_path / "shop-2026-03-02T08-00.sql.gz"
    shutil.copy(built.backups / path.name, path)
    path.chmod(0)
    assert cli.main(["verify", str(tmp_path), "--checks", str(CHECKS)]) == 2
    assert f"Permission denied: '{path}'" in capsys.readouterr().err


def test_verify_refuses_what_it_cannot_judge(built, tmp_path, capsys):
    (tmp_path / "empty").mkdir()
    (tmp_path / "odd").mkdir()
    (tmp_path / "odd" / "backup.sql.gz").write_bytes(b"x")
    for args in (
        [str(tmp_path / "empty"), "--checks", str(CHECKS)],
        [str(tmp_path / "none"), "--checks", str(CHECKS)],
        [str(tmp_path / "odd"), "--checks", str(CHECKS)],
        [str(built.backups), "--checks", str(tmp_path / "none.toml")],
        [str(built.backups), "--checks", str(CHECKS), "--at", "noon"],
        [str(built.backups), "--checks", str(CHECKS), "--at", "2026-03-02T12:00Z"],
        [str(built.backups), "--checks", str(CHECKS), "--max-loss", "60"],
    ):
        assert cli.main(["verify", *args]) == 2
        assert "restore-drill:" in capsys.readouterr().err
