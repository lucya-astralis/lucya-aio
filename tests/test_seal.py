# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""Encrypted backups: what reaches /backups, and the way back."""
import io
import subprocess
import sys
import tarfile

import pytest

from aio import seal
from aio.backup import OPENED, RESTORE, SNAPSHOT
from aio.config import settings

PW = "ein langes passwort"


def _seal(path, data, name="arca", step=100_000):
    with open(path, "wb") as f:
        s = seal.Sealer(f, PW, name)
        for i in range(0, len(data), step):
            s.write(data[i:i + step])
        s.finish()


@pytest.mark.parametrize("size", [0, 1, seal.CHUNK - 1, seal.CHUNK, seal.CHUNK + 1, 2 * seal.CHUNK, 2 * seal.CHUNK + 77])
def test_what_goes_in_comes_out(tmp_path, size):
    data = bytes(i * 7 % 251 for i in range(1000)) * (size // 1000 + 1)
    p = tmp_path / "a.enc"
    _seal(p, data[:size])
    assert b"".join(seal.opened(p, PW, "arca")) == data[:size] and seal.plain_size(p) == size


def test_nothing_can_be_changed_moved_or_cut_off(tmp_path):
    p, bad = tmp_path / "a.enc", tmp_path / "b.enc"
    _seal(p, b"x" * (3 * seal.CHUNK))
    raw, c = p.read_bytes(), seal.CHUNK + seal.TAG
    one, two, three = (raw[seal.HEAD + i * c:seal.HEAD + (i + 1) * c] for i in range(3))
    head = raw[:seal.HEAD]
    flipped = bytearray(raw)
    flipped[seal.HEAD + c + 5] ^= 1
    for broken in (head + one + two, head + two + one + three, head + one + three, head + one, head, b"",
                   raw[:-1], raw + b"x", bytes(flipped), b"PK" + raw[2:]):
        bad.write_bytes(broken)
        with pytest.raises(seal.SealError):
            seal.check(bad, PW, "arca")
    seal.check(p, PW, "arca")
    for pw, name in ((PW + "x", "arca"), (PW, "lucent"), ("", "arca")):
        with pytest.raises(seal.SealError):
            seal.check(p, pw, name, whole=False)


@pytest.fixture()
def with_self(fake, stack):
    fake.containers["me"] = {"Id": "me", "Name": "/lucya-aio", "Image": "x", "State": {"Running": True},
                             "Config": {"Image": "x", "Labels": {}, "Env": []},
                             "Mounts": [{"Type": "volume", "Name": "lucya-backups", "Source": "/x", "Destination": "/backups"}]}
    settings.self_id, settings.backup_password = "me", PW
    return stack


def _backup(fake, stack, api, data):
    fake.exec_out["snapshot"] = (0, data, b"-")
    api.put("/tools/arca", json={"port": 8070, "ui_url": "http://nas:8070"})
    api.post("/backup")
    return stack.backups.list()[0]


def test_with_a_password_only_sealed_archives_reach_the_disk(fake, with_self, api, tmp_path):
    data = b"SECRET-KEY" * 1000
    run = _backup(fake, with_self, api, data)
    folder = tmp_path / "backups" / run["name"]
    assert "arca.tar.gz.enc" in {f.name for f in folder.iterdir()} and not list(folder.glob("*.gz"))
    assert not any(b"SECRET" in f.read_bytes() for f in folder.iterdir())
    assert run["encrypted"] and run["size"] > len(data) and run["kinds"] == ["arca"]
    st = api.get("/state")
    assert st.json()["backup"]["encrypted"] is True and PW not in st.text


def test_a_sealed_archive_goes_back_through_the_tools_own_volume(fake, with_self, api):
    data = b"\x1f\x8b" + b"archive" * 300_000
    run = _backup(fake, with_self, api, data)
    fake.exec_out["snapshot"] = (0, b"now", b"-")
    assert api.post(f"/backups/{run['name']}/restore", json={"kinds": ["arca"]}).status_code == 202
    assert api.get("/state").json()["tools"][0] is not None and with_self.jobs["arca"]["result"]["outcome"] == "restored"
    (name, running, folder, raw), = fake.put
    assert (name, running, folder) == ("/lucya-arca-restore", False, "/data")
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        assert tar.getnames() == [OPENED] and tar.extractfile(OPENED).read() == data
    assert fake.oneoffs[-1]["Cmd"][-2:] == [f"/data/{OPENED}", "/data"]
    assert PW not in str(fake.oneoffs) + str(fake.containers)


def test_a_wrong_password_or_a_damaged_archive_touches_nothing(fake, with_self, api, tmp_path):
    run = _backup(fake, with_self, api, b"z" * (2 * seal.CHUNK))
    settings.backup_password = "ein anderes passwort"
    r = api.post(f"/backups/{run['name']}/restore", json={"kinds": ["arca"]})
    assert r.status_code == 422 and "Passwort" in r.json()["detail"]
    settings.backup_password = PW
    p = tmp_path / "backups" / run["name"] / "arca.tar.gz.enc"
    p.write_bytes(p.read_bytes()[:-1])
    stops = [c for c in fake.calls if c[1].endswith("/stop")]
    api.post(f"/backups/{run['name']}/restore", json={"kinds": ["arca"]})
    assert with_self.jobs["arca"]["result"]["outcome"] == "failed" and fake.put == []
    assert [c for c in fake.calls if c[1].endswith("/stop")] == stops


def test_an_older_plain_archive_still_goes_back(fake, with_self, api):
    settings.backup_password = ""
    run = _backup(fake, with_self, api, b"plain")
    settings.backup_password = PW
    api.post(f"/backups/{run['name']}/restore", json={"kinds": ["arca"]})
    assert fake.oneoffs[-1]["Cmd"][-2:] == [f"/backups/{run['name']}/arca.tar.gz", "/data"] and fake.put == []


def _python(script, *args, **kw):
    return subprocess.run([sys.executable, "-c", script, *map(str, args)], capture_output=True, timeout=30, **kw)


def test_the_opened_archive_is_gone_after_unpacking_and_never_backed_up(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir(), dst.mkdir()
    (src / "secret.key").write_text("k")
    (src / OPENED).write_text("left over")
    made = _python(SNAPSHOT, src)
    assert made.returncode == 0, made.stderr
    (dst / OPENED).write_bytes(made.stdout)
    (dst / "old").write_text("old")
    done = _python(RESTORE, dst / OPENED, dst)
    assert done.returncode == 0, done.stderr
    assert [p.name for p in dst.iterdir()] == ["secret.key"]


def test_an_archive_that_is_refused_goes_too_and_the_data_stays(tmp_path):
    with tarfile.open(tmp_path / OPENED, "w:gz") as tar:
        info = tarfile.TarInfo("../out")
        tar.addfile(info, io.BytesIO())
    (tmp_path / "old").write_text("old")
    done = _python(RESTORE, tmp_path / OPENED, tmp_path)
    assert done.returncode != 0 and b"refused" in done.stderr
    assert [p.name for p in tmp_path.iterdir()] == ["old"]
