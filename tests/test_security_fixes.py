# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""What the audit found (AUDIT N10, N12, N20), so that it stays fixed."""
import json
import os
import subprocess
import sys

import pytest

from aio import templates
from aio.config import settings

from conftest import TOKEN

APERTURE = {"port": 8090, "gallery_port": 8000, "ui_url": "http://x.test:8090", "photos": "/srv/fotos/2026/berlin"}


def tool(fake, kind):
    return next(c for c in fake.containers.values() if c["Name"] == f"/lucya-{kind}")


# ---- a link in a released folder does not lead out of it (N20) ----------------------
def look(root, rel):
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", templates.PHOTOS_CHECK, str(root), rel], capture_output=True, text=True, encoding="utf-8")
    return r.returncode, r.stderr


def test_the_check_takes_folders_and_refuses_links(tmp_path):
    root, outside = tmp_path / "fotos", tmp_path / "etc"
    (root / "2026" / "berlin").mkdir(parents=True)
    (outside / "berlin").mkdir(parents=True)
    (root / "datei").write_text("x")
    assert look(root, "2026/berlin") == (0, "")
    assert look(root, "2027")[0] == 1 and look(root, "datei")[0] == 1
    try:
        os.symlink(outside, root / "urlaub", target_is_directory=True)
    except OSError:
        pytest.skip("this environment does not allow creating symlinks")
    for rel in ("urlaub", "urlaub/berlin"):                        # the last part, or one on the way
        code, said = look(root, rel)
        assert code == 1 and "Symlink" in said


def checks(fake):
    return [b for b in fake.oneoffs if b["Labels"].get("systems.lucya.aio.oneoff") == "aperture-photos"]


def test_the_folder_is_looked_at_before_aperture_is_made(fake, api):
    api.put("/tools/aperture", json=APERTURE)
    [body] = checks(fake)
    hc = body["HostConfig"]
    assert hc["Mounts"] == [{"Type": "bind", "Source": "/srv/fotos", "Target": "/check", "ReadOnly": True}]
    assert hc["NetworkMode"] == "none" and hc["CapDrop"] == ["ALL"] and hc["ReadonlyRootfs"]
    assert body["Cmd"][-2:] == ["/check", "2026/berlin"]
    assert [c["Name"] for c in fake.containers.values()] == ["/lucya-aperture"]
    api.put("/tools/aperture", json={**APERTURE, "port": 8091})
    assert len(checks(fake)) == 3                                  # before and after the old one went


def test_a_refused_folder_leaves_what_runs(fake, stack, api):
    api.put("/tools/aperture", json=APERTURE)
    before = tool(fake, "aperture")["Id"]
    fake.oneoff_code = 1
    api.put("/tools/aperture", json={**APERTURE, "photos": "/srv/fotos/urlaub"})
    assert stack.jobs["aperture"]["step"] == "error" and "Fotoordner" in stack.jobs["aperture"]["error"]
    assert tool(fake, "aperture")["Id"] == before and tool(fake, "aperture")["State"]["Running"]


def test_the_released_folder_itself_needs_no_look(fake, api):
    settings.allowed_paths = ["/srv/fotos", "/srv/fotos/nas"]
    api.put("/tools/aperture", json={**APERTURE, "photos": "/srv/fotos/nas"})
    assert checks(fake) == [] and tool(fake, "aperture")["State"]["Running"]


# ---- X-Forwarded-* only from the host itself (N12) ------------------------------------
def believed(fake, kind):
    return dict(e.split("=", 1) for e in tool(fake, kind)["body"]["Env"])["FORWARDED_ALLOW_IPS"]


@pytest.mark.parametrize("ipam, hosts", [
    ([{"Subnet": "172.18.0.0/16", "Gateway": "172.18.0.1"}], "127.0.0.1,172.18.0.1"),
    ([{"Subnet": "172.18.0.0/16", "Gateway": "172.18.0.1/16"}, {"Subnet": "fd00:1::/64", "Gateway": "fd00:1::1"}], "127.0.0.1,172.18.0.1,fd00:1::1"),
    ([{"Subnet": "10.9.0.0/24"}], "127.0.0.1,10.9.0.1"),
    (None, "127.0.0.1")])
def test_behind_loopback_only_the_hosts_proxy_is_believed(fake, stack, api, ipam, hosts):
    fake.ipam, settings.lucent_bind = ipam, "127.0.0.1"
    stack.boot(TOKEN, "X")
    for kind, more in (("fila", {}), ("aperture", {"gallery_port": 8000, "photos": "/srv/fotos"})):
        api.put(f"/tools/{kind}", json={"port": 8100 + len(kind), "bind": "127.0.0.1", "ui_url": "https://x.example", **more})
        assert believed(fake, kind) == hosts
    assert believed(fake, "lucent") == hosts


def test_open_to_the_network_nobody_is_believed_unless_named(fake, api, monkeypatch):
    from aio import config
    api.put("/tools/fila", json={"port": 8085, "ui_url": "http://x.test"})
    assert believed(fake, "fila") == "127.0.0.1"
    monkeypatch.setenv("LUCYA_TRUSTED_PROXIES", "172.18.0.9, 10.0.0.0/24")
    settings.trusted_proxies = config.Settings().trusted_proxies
    api.put("/tools/fila", json={"port": 8086, "ui_url": "http://x.test"})
    assert believed(fake, "fila") == "127.0.0.1,172.18.0.9,10.0.0.0/24"
    monkeypatch.setenv("LUCYA_TRUSTED_PROXIES", "*")
    with pytest.raises(ValueError):
        config.Settings()


def test_uvicorn_reads_the_list_so(fake):
    from uvicorn.middleware.proxy_headers import _TrustedHosts
    t = _TrustedHosts("127.0.0.1,172.18.0.1,10.0.0.0/24")
    assert "172.18.0.1" in t and "10.0.0.7" in t and "172.18.0.5" not in t


# ---- the setup code is in the log only while it is needed (N10) ------------------------
def said(caplog):
    text = "\n".join(r.getMessage() for r in caplog.records)
    caplog.clear()
    return text


def test_the_code_is_said_until_lucent_is_set_up(fake, stack, tmp_path, caplog):
    from aio import secrets
    caplog.set_level("INFO", "aio")
    values = secrets.load(tmp_path)
    old = values["setup_code"]
    stack.boot(values["token"], old)
    answers = iter([None, None, True])                             # Lucent needs a moment
    values = stack.greet(values, probe=lambda: next(answers))
    assert old in said(caplog) and values["setup_code"] == old

    values = stack.greet(values, probe=lambda: False)              # set up since
    assert old not in said(caplog)
    assert values["setup_code"] != old and secrets.load(tmp_path) == values
    again = stack.greet(values, probe=lambda: False)
    assert again == values                                         # not a new one at every start
    stack.greet(values, probe=lambda: None, tries=2)               # no answer: known to be over
    text = said(caplog)
    assert old not in text and values["setup_code"] not in text


def test_a_lucent_that_starts_afresh_gets_and_says_the_new_code(fake, stack, tmp_path, caplog):
    from aio import secrets
    caplog.set_level("INFO", "aio")
    values = secrets.load(tmp_path)
    old = values["setup_code"]
    stack.boot(values["token"], old)
    values = stack.greet(values, probe=lambda: False)
    said(caplog)
    stack.greet(values, probe=lambda: True)                        # its data put back to before the setup
    assert old in said(caplog)                                     # the code this container knows
    fake.containers.clear()
    values = secrets.load(tmp_path)
    stack.boot(values["token"], values["setup_code"])
    stack.greet(values, probe=lambda: True)
    text = said(caplog)
    assert values["setup_code"] in text and old not in text


def test_without_an_answer_a_first_start_still_says_the_code(fake, stack, tmp_path, caplog):
    from aio import secrets
    caplog.set_level("INFO", "aio")
    values = secrets.load(tmp_path)
    stack.boot(values["token"], values["setup_code"])
    assert stack.greet(values, probe=lambda: None, tries=2) == values
    assert values["setup_code"] in said(caplog)


@pytest.mark.parametrize("status, waiting", [(200, True), (303, False), (500, None), (None, None)])
def test_what_lucents_answer_means(monkeypatch, status, waiting):
    import httpx
    from aio import stack as mod

    def get(url, **kw):
        if status is None:
            raise httpx.ConnectError("no")
        return httpx.Response(status, headers={"location": "/"} if status == 303 else {})
    monkeypatch.setattr(mod.httpx, "get", get)
    assert mod._setup_page() is waiting


# ---- what a backup of one tool may push out ---------------------------------------------------

def test_backups_before_updates_never_push_out_one_of_everything(stack, tmp_path):
    root = tmp_path / "backups"
    stack.backups.set_schedule(False, "03:30", 2)

    def run(name, **meta):
        (root / name).mkdir()
        (root / name / "backup.json").write_text(json.dumps({"ok": True, **meta}))
    run("2026-01-01_030000", why="täglich")                                   # before "full" was written
    run("2026-01-02_030000", why="von Hand", full=True)
    for i in range(5):
        run(f"2026-01-03_03000{i}", why="vor dem Update von arca", **({"full": False} if i % 2 else {}))
    stack.backups.prune()
    assert sorted(p.name for p in root.iterdir()) == [
        "2026-01-01_030000", "2026-01-02_030000", "2026-01-03_030003", "2026-01-03_030004"]


def test_a_backup_says_whether_it_holds_everything(fake, stack, api, tmp_path):
    api.put("/tools/arca", json={"port": 8070, "ui_url": "http://nas:8070"})
    api.post("/backup")
    fake.images["arca:aio"] = "sha256:" + "f" * 64
    api.post("/tools/arca/update")
    metas = [json.loads(p.read_text()) for p in sorted((tmp_path / "backups").glob("*/backup.json"))]
    assert sorted((m["why"], m["full"]) for m in metas) == [("von Hand", True), ("vor dem Update von arca", False)]


@pytest.mark.parametrize("bind, afar", [("0.0.0.0", True), ("192.168.1.5", True), ("::", True), ("127.0.0.1", False), ("::1", False)])
def test_the_helper_knows_when_lucent_is_open_to_the_network(bind, afar):
    from aio.config import Settings
    assert Settings(lucent_bind=bind).reachable_from_afar() is afar
