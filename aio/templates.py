# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""What each container of the stack looks like. This file is the boundary:
whoever can talk to the helper can make exactly these containers, with the
values checked in clean(), and nothing else. No privileged mode, no host
network, no capabilities, no host folders; one named volume for the data.

A tool is reached by Lucent at http://<kind>:<port> on the network `lucya`
(the alias is the kind), and pairs with Lucent at http://lucent:8060 on the
same network: no call between them leaves the machine.
"""

from __future__ import annotations

import base64
import dataclasses
import ipaddress
import json
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import settings

LABEL = "systems.lucya.aio"
LUCENT_INTERNAL = "http://lucent:8060"
ROLES = ("reader", "editor", "admin")
_CODE = re.compile(r"^[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}$")
_SECONDS = 1_000_000_000


class Invalid(ValueError):
    """A value Lucent sent that the helper does not accept; the message says why."""


@dataclass(frozen=True)
class Tool:
    kind: str
    name: str
    port: int                # inside the container, fixed by its image
    data: str                # where it keeps its data, inside the container
    module: str = ""         # `python -m <module> --lucent-join …`; the kind when empty
    description: str = ""    # one line: the store's "summary"
    suggested: bool = True   # ticked in Lucent's first setup (a tool for one website is not)
    # what Lucent's store page shows; the helper only passes it on
    details: str = ""
    category: str = ""
    publisher: str = ""
    homepage: str = ""
    icon: str = ""

    def join_argv(self, code: str, ui_url: str, role: str) -> list[str]:
        return ["python", "-m", self.module or self.kind, "--lucent-join", LUCENT_INTERNAL, code,
                "--ui-url", ui_url, "--base-url", self.base_url, "--role", role]

    def leave_argv(self) -> list[str]:
        """Forget the old pairing, before pairing again: Fila and strata
        refuse a join while they hold one, arca overwrites it."""
        return ["python", "-m", self.module or self.kind, "--lucent-leave"]

    @property
    def base_url(self) -> str:
        return f"http://{self.kind}:{self.port}"


@dataclass(frozen=True)
class Aperture(Tool):
    """The photo tool: two ports (Aperture, and the public gallery on 8000),
    the photos from a host folder, and a CLI of its own."""
    gallery: int = 8000

    def join_argv(self, code: str, ui_url: str, role: str) -> list[str]:
        # no --role: Aperture has one operator, whoever Lucent signs in
        return ["python", "-m", "aperture.cli", "lucent", "join", LUCENT_INTERNAL, code,
                "--ui-url", ui_url, "--base-url", self.base_url]

    def leave_argv(self) -> list[str]:
        return ["python", "-m", "aperture.cli", "lucent", "leave"]


# ---- the catalogue: which tools the helper may make -----------------------------
# Aperture is code (two ports, a host folder, a CLI of its own). Every other
# tool is a line of data — kind, name, port, data folder, join module — so a
# new one needs no new helper:
#
#   1. aio/catalogue.json, shipped with the helper;
#   2. the store's catalogue (LUCYA_CATALOGUE_URL, store.lucya.systems),
#      fetched on start-up and with every update check, kept in
#      /data/catalogue.json;
#   3. /data/catalogue.d/*.json on this host, for one's own tools.
#
# Later ones win per kind; of a tool that is shipped here, an unsigned 2. only
# changes the words and the mark. Whatever the source, a tool's image is still
# `<LUCYA_REGISTRY><kind>:<channel>` and its container just as hardened: a
# catalogue names what to make, never how.

APERTURE = Aperture("aperture", "Aperture", 8090, "/data", description="Fotos und Galerie", suggested=False)
SHIPPED = Path(__file__).with_name("catalogue.json")
CATALOGUE_MAX = 64 * 1024
_KIND = re.compile(r"^[a-z][a-z0-9]{1,30}$")
_MODULE = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*){0,3}$")
RESERVED = {"lucent", "aio", "aperture", "images", "backup", "backups"}


def tool_of(entry) -> Tool:
    """One catalogue line, checked. Raises Invalid with the reason."""
    if not isinstance(entry, dict):
        raise Invalid("ein Eintrag ist kein Objekt")
    kind = entry.get("kind")
    if not isinstance(kind, str) or not _KIND.fullmatch(kind) or kind in RESERVED:
        raise Invalid(f"unbrauchbare Tool-Art {kind!r}")
    name = entry.get("name") or kind
    if not isinstance(name, str) or len(name) > 60 or any(ord(ch) < 32 for ch in name):
        raise Invalid(f"{kind}: unbrauchbarer Name")
    port = entry.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise Invalid(f"{kind}: der Port ist eine Zahl von 1 bis 65535")
    data = entry.get("data", "/data")
    if not isinstance(data, str) or not data.startswith("/") or ".." in data.split("/") or len(data) > 100:
        raise Invalid(f"{kind}: der Datenordner ist ein absoluter Pfad")
    module = entry.get("module", "") or ""
    if not isinstance(module, str) or (module and not _MODULE.fullmatch(module)):
        raise Invalid(f"{kind}: unbrauchbares Modul {module!r}")
    # the store says "summary" (one line) and "description" (paragraphs); a
    # catalogue of its own may say "description" for the one line
    short = entry.get("summary") if "summary" in entry else entry.get("description", "")
    if not isinstance(short, str) or len(short) > 200:
        raise Invalid(f"{kind}: die Kurzbeschreibung ist zu lang")
    description = short
    suggested = entry.get("suggested", True)
    if not isinstance(suggested, bool):
        raise Invalid(f"{kind}: suggested ist true oder false")
    return Tool(kind, name, port, posixpath.normpath(data), module, description, suggested, **_shown(entry))


def _shown(entry: dict) -> dict:
    """The store's words and mark, checked for size and shape only: Lucent
    rebuilds the icon from an allow-list before it shows it (icons.py)."""
    def text(v, cap):
        return v.strip() if isinstance(v, str) and len(v) <= cap else ""
    # beside a "summary", "description" is the store's paragraphs
    details = entry.get("description", "") if "summary" in entry else entry.get("details", "")
    out = {"details": text(details, 2000), "category": text(entry.get("category", ""), 40),
           "publisher": text(entry.get("publisher", ""), 60)}
    home = entry.get("homepage", "")
    out["homepage"] = home if isinstance(home, str) and home.startswith("https://") and len(home) <= 200 else ""
    icon = entry.get("icon", "")
    out["icon"] = icon if isinstance(icon, str) and icon.lstrip().startswith("<svg") \
        and len(icon.encode()) <= 16 * 1024 else ""
    return out


def tools_of(text: str) -> list[Tool]:
    """Every usable line of a catalogue file; a broken line is left out, a
    broken file gives nothing (and the other sources still count)."""
    try:
        doc = json.loads(text)
    except ValueError:
        return []
    entries = doc.get("tools") if isinstance(doc, dict) else doc
    out = []
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("kind") == "aperture":
            out.append(dataclasses.replace(APERTURE, **_shown(entry),
                                           description=str(entry.get("summary") or APERTURE.description)[:200]))
            continue
        try:
            out.append(tool_of(entry))
        except Invalid:
            continue
    return out


def _read(path: Path) -> str:
    try:
        if path.stat().st_size > CATALOGUE_MAX:
            return ""
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def catalogue_files() -> list[Path]:
    local = sorted((settings.data_dir / "catalogue.d").glob("*.json")) \
        if (settings.data_dir / "catalogue.d").is_dir() else []
    return [SHIPPED, settings.data_dir / "catalogue.json", *local]


def published() -> Path:
    return settings.data_dir / "catalogue.json"


def signed_by_the_store(text: str, signature: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(settings.catalogue_key, validate=True))
        key.verify(base64.b64decode(signature.strip(), validate=True), text.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError):
        return False


def _from_the_store() -> tuple[str, bool]:
    """The published catalogue as kept here, and whether its signature was
    checked. With a key, one without a good signature is none."""
    text = _read(published())
    if not settings.catalogue_key:
        return text, False
    ok = signed_by_the_store(text, _read(published().with_suffix(".sig")))
    return (text, True) if ok else ("", False)


def load_catalogue() -> dict[str, Tool]:
    found: dict[str, Tool] = {}
    for path in catalogue_files():
        store = path == published()
        text, signed = _from_the_store() if store else (_read(path), True)
        for t in tools_of(text):
            if not signed and t.kind in found:
                # nobody vouches for this file but the server it came from: of a tool
                # the helper brings itself it may change what is shown, not what is made
                t = dataclasses.replace(t, port=found[t.kind].port, data=found[t.kind].data, module=found[t.kind].module)
            found[t.kind] = t
    # Aperture stays the helper's code; a catalogue gives it only its words and mark
    shown = found.pop("aperture", APERTURE)
    return {**found, "aperture": shown if isinstance(shown, Aperture) else APERTURE}


class _Catalogue(Mapping):
    """TOOLS as before (`kind in TOOLS`, `TOOLS[kind]`, iterating), read
    afresh from the catalogue files whenever one of them changed."""

    def __init__(self):
        self._stamp = None
        self._tools: dict[str, Tool] = {}

    def _now(self) -> dict[str, Tool]:
        stamp = []
        for p in (*catalogue_files(), published().with_suffix(".sig")):
            try:
                st = p.stat()
                stamp.append((str(p), st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append((str(p), None, None))
        stamp = (settings.catalogue_key, *stamp)
        if stamp != self._stamp:
            self._tools, self._stamp = load_catalogue(), stamp
        return self._tools

    def __getitem__(self, kind: str) -> Tool:
        return self._now()[kind]

    def __iter__(self):
        return iter(self._now())

    def __len__(self) -> int:
        return len(self._now())


TOOLS = _Catalogue()


def _updated(text: str) -> str:
    try:
        return str(json.loads(text).get("updated", ""))
    except (ValueError, AttributeError):
        return ""


def store_published(text: str, signature: str = "") -> int:
    """The published catalogue, kept for the next start; how many tools it
    names. A file that names none is not kept (a broken download), and with
    LUCYA_CATALOGUE_KEY none that is not signed or older than the one here."""
    if len(text.encode("utf-8")) > CATALOGUE_MAX:
        raise Invalid("Der Katalog ist zu groß.")
    found = tools_of(text)
    if not found:
        raise Invalid("Der Katalog nennt kein brauchbares Tool.")
    if settings.catalogue_key:
        if not signed_by_the_store(text, signature):
            raise Invalid("Der Katalog trägt keine gültige Unterschrift (LUCYA_CATALOGUE_KEY).")
        if _updated(text) < _updated(_from_the_store()[0]):
            raise Invalid("Der Katalog ist älter als der, den der Helfer schon hat.")
    path = published()
    path.parent.mkdir(parents=True, exist_ok=True)
    for file, what in ((path.with_suffix(".sig"), signature), (path, text)):
        tmp = file.with_name(file.name + ".tmp")
        tmp.write_bytes(what.encode("utf-8"))            # as signed: no line ends of this system
        tmp.replace(file)
    return len(found)


def ports_of(values: dict) -> set[int]:
    """Every host port a tool's values hold."""
    return {p for p in (values.get("port"), values.get("gallery_port")) if p}


def clean(kind: str, body: dict) -> dict:
    """The values Lucent may choose for a tool, checked: host port, the host
    address it is published on, where a browser opens it."""
    if kind not in TOOLS:
        raise Invalid(f"Unbekanntes Tool `{kind}`.")
    port = body.get("port", TOOLS[kind].port)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise Invalid("Der Port ist eine Zahl von 1 bis 65535.")
    if port == settings.lucent_port:
        raise Invalid(f"Port {port} hat Lucent.")
    bind = str(body.get("bind", "0.0.0.0")).strip()
    try:
        ipaddress.ip_address(bind)
    except ValueError:
        raise Invalid("Die Bind-Adresse ist eine IP-Adresse, etwa 0.0.0.0 oder 127.0.0.1.")
    ui_url = clean_url(body.get("ui_url"))
    values = {"port": port, "bind": bind, "ui_url": ui_url}
    if kind == "aperture":
        gallery = body.get("gallery_port", TOOLS[kind].gallery)
        if not isinstance(gallery, int) or isinstance(gallery, bool) or not 1 <= gallery <= 65535:
            raise Invalid("Der Port der Galerie ist eine Zahl von 1 bis 65535.")
        if gallery in (port, settings.lucent_port):
            raise Invalid(f"Port {gallery} ist schon vergeben.")
        values.update(gallery_port=gallery, photos=clean_photos(body.get("photos")))
    return values


def clean_photos(value) -> str:
    """A host folder for the photos: only one of LUCYA_ALLOWED_PATHS, or
    below one. Never a path Lucent makes up."""
    if not settings.allowed_paths:
        raise Invalid("Der Helfer hat keine Ordner freigegeben: LUCYA_ALLOWED_PATHS beim docker run setzen.")
    raw = str(value or "").strip()
    path = posixpath.normpath(raw) if raw.startswith("/") else ""
    if not path or ".." in raw.split("/"):
        raise Invalid("Der Fotoordner ist ein absoluter Pfad.")
    if photos_root(path):
        return path
    raise Invalid(f"{path} ist nicht freigegeben. Freigegeben: {', '.join(settings.allowed_paths)}.")


def photos_root(path: str) -> str | None:
    """The released folder this one is or lies in; the closest one."""
    return max((r for r in settings.allowed_paths if path == r or path.startswith(r.rstrip("/") + "/")),
               key=len, default=None)


def clean_url(value) -> str:
    value = str(value or "").strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise Invalid("Die Adresse beginnt mit http:// oder https:// und nennt einen Rechner.")
    return value


def clean_join(body: dict) -> tuple[str, str, bool]:
    code = str(body.get("code", "")).strip()
    if not _CODE.match(code):
        raise Invalid("Das ist kein Kopplungscode (XXXX-XXXX-XXXX).")
    role = body.get("role", "editor")
    if role not in ROLES:
        raise Invalid("Die Rolle ist reader, editor oder admin.")
    again = body.get("again", False)
    if not isinstance(again, bool):
        raise Invalid("again ist true oder false.")
    return code, role, again


def _forwarded(bind: str, gateways: list[str]) -> str:
    # bound to loopback, a proxy on the host is in front, and it arrives from
    # the network's gateway, not 127.0.0.1: believe X-Forwarded-* from there,
    # not from the other containers on the network. Otherwise nothing
    # forwards, except what LUCYA_TRUSTED_PROXIES names.
    host = gateways if ipaddress.ip_address(bind).is_loopback else []
    return ",".join(dict.fromkeys(["127.0.0.1", *host, *settings.trusted_proxies]))


def _hardened(image: str, kind: str, config: dict, env: dict, mounts: list[dict],
              ports: dict[int, int], bind: str, test: list[str] | None = None) -> dict:
    """ports: {port in the container: port on the host}, all on `bind`."""
    health = {"Interval": 30 * _SECONDS, "StartPeriod": 60 * _SECONDS,
              "StartInterval": 2 * _SECONDS, "Timeout": 5 * _SECONDS, "Retries": 3}
    if test:                    # an image without a check of its own gets one
        health["Test"] = test
    return {
        "Image": image,
        "Env": [f"{k}={v}" for k, v in env.items()],
        "Labels": {LABEL: settings.prefix, f"{LABEL}.kind": kind,
                   f"{LABEL}.config": json.dumps(config, sort_keys=True)},
        "ExposedPorts": {f"{p}/tcp": {} for p in ports},
        # inherit the image's test, but look every 2 s while starting, so
        # "ready" comes in seconds, not after the first 30-second interval
        "Healthcheck": health,
        "HostConfig": {
            "PortBindings": {f"{p}/tcp": [{"HostIp": bind, "HostPort": str(h)}] for p, h in ports.items()},
            "Mounts": mounts,
            "RestartPolicy": {"Name": "unless-stopped"},
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
            "Privileged": False,
            "NetworkMode": settings.network,
        },
        "NetworkingConfig": {"EndpointsConfig": {settings.network: {"Aliases": [kind]}}},
    }


def tool_body(kind: str, values: dict, gateways: list[str]) -> dict:
    if kind == "aperture":
        return aperture_body(values, gateways)
    t = TOOLS[kind]
    env = {"TZ": settings.tz, "FORWARDED_ALLOW_IPS": _forwarded(values["bind"], gateways)}
    mounts = [{"Type": "volume", "Source": settings.volume(kind), "Target": t.data}]
    return _hardened(settings.image(kind), kind, values, env, mounts, {t.port: values["port"]}, values["bind"])


def aperture_body(values: dict, gateways: list[str]) -> dict:
    """As Aperture's own compose.yaml, with the photos from the one host
    folder that was checked against LUCYA_ALLOWED_PATHS. Read-write: the
    album and gallery settings live as files next to the photos. It starts
    only with a password (stack.py sets one before the first start)."""
    t = TOOLS["aperture"]
    env = {"TZ": settings.tz, "FORWARDED_ALLOW_IPS": _forwarded(values["bind"], gateways),
           "APERTURE_ROLE": "all", "PHOTOS_DIR": "/photos", "THUMBS_DIR": "/thumbnails",
           "PREVIEWS_DIR": "/previews", "DATA_DIR": "/data", "APERTURE_BIND": "0.0.0.0",
           "APERTURE_ENABLED": "1", "APERTURE_ALLOW_OPEN": "0"}
    mounts = [{"Type": "bind", "Source": values["photos"], "Target": "/photos"},
              {"Type": "volume", "Source": settings.volume("aperture"), "Target": "/data"},
              {"Type": "volume", "Source": settings.volume("aperture", "thumbnails"), "Target": "/thumbnails"},
              {"Type": "volume", "Source": settings.volume("aperture", "previews"), "Target": "/previews"}]
    test = ["CMD", "python", "-c", "import urllib.request; "
            f"urllib.request.urlopen('http://127.0.0.1:{t.port}/api/health', timeout=3)"]
    return _hardened(settings.image("aperture"), "aperture", values, env, mounts,
                     {t.port: values["port"], t.gallery: values["gallery_port"]}, values["bind"], test)


# clean_photos() sees only the name. A link in a released folder (Aperture may
# write there) could still lead anywhere on the host, and Docker follows it.
# The helper has no view of the host's folders, so a container looks.
PHOTOS_CHECK = '''
import os, stat, sys
path = sys.argv[1]
for part in sys.argv[2].split("/"):
    path += "/" + part
    shown = path[len(sys.argv[1]) + 1:]
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        sys.exit(f"{shown} gibt es im freigegebenen Ordner nicht.")
    except OSError as e:
        sys.exit(f"{shown} laesst sich nicht pruefen ({e.strerror}).")
    if stat.S_ISLNK(mode):
        sys.exit(f"{shown} ist ein Verweis (Symlink). Seinen Zielordner in LUCYA_ALLOWED_PATHS freigeben und direkt nennen.")
    if not stat.S_ISDIR(mode):
        sys.exit(f"{shown} ist kein Ordner.")
'''


def photos_check_body(photos: str) -> dict | None:
    """A one-off container that looks whether the way from the released
    folder to the photos is made of folders only; None when they are the same.
    It sees the released folder read-only and has no network."""
    root = photos_root(photos)
    if root is None:
        raise Invalid(f"{photos} ist nicht freigegeben.")
    if photos == root:
        return None
    return {
        "Image": settings.image("aperture"),
        "Entrypoint": ["python"],
        "Cmd": ["-c", PHOTOS_CHECK, "/check", posixpath.relpath(photos, root)],
        "Labels": {f"{LABEL}.oneoff": "aperture-photos"},
        "HostConfig": {"Mounts": [{"Type": "bind", "Source": root, "Target": "/check", "ReadOnly": True}],
                       "NetworkMode": "none", "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                       "ReadonlyRootfs": True, "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=16m"},
                       "Privileged": False},
    }


def aperture_password_body(password: str) -> dict:
    """A one-off container: Aperture's image, its data volume, no network,
    sets the operator password and ends. Aperture refuses to start on a
    network without one, and without one it would be open to anyone who
    reaches it. People sign in through Lucent; this is the way in when
    Lucent is not there."""
    script = ("import os; from aperture.console import security; "
              "security.set_password(os.environ.pop('APERTURE_PASSWORD'))")
    return {
        "Image": settings.image("aperture"),
        "Cmd": ["python", "-c", script],
        "Env": ["DATA_DIR=/data", f"APERTURE_PASSWORD={password}"],
        "Labels": {f"{LABEL}.oneoff": "aperture-password"},
        "HostConfig": {"Mounts": [{"Type": "volume", "Source": settings.volume("aperture"), "Target": "/data"}],
                       "NetworkMode": "none", "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                       "ReadonlyRootfs": True, "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=16m"},
                       "Privileged": False},
    }


def lucent_body(token: str, setup_code: str, gateways: list[str]) -> dict:
    values = {"port": settings.lucent_port, "bind": settings.lucent_bind}
    env = {"TZ": settings.tz, "FORWARDED_ALLOW_IPS": _forwarded(values["bind"], gateways),
           "LUCENT_AIO_URL": f"http://lucya-aio:{settings.api_port}", "LUCENT_AIO_TOKEN": token,
           "LUCENT_SETUP_CODE": setup_code}
    mounts = [{"Type": "volume", "Source": settings.volume("lucent"), "Target": "/data"},
              {"Type": "volume", "Source": settings.volume("lucent", "site"), "Target": "/site"}]
    return _hardened(settings.image("lucent"), "lucent", values, env, mounts, {8060: values["port"]},
                     values["bind"])


def restore_body(kind: str, image: str, backups_mount: dict, archive: str, script: str) -> dict:
    """A one-off container to put an archive back: the tool's own image and
    user (only it owns its files), its data volume, the backups read-only,
    no network. archive: its path in there."""
    mount = {"Type": backups_mount["Type"], "Target": "/backups", "ReadOnly": True,
             "Source": backups_mount.get("Name") or backups_mount["Source"]}
    return {
        "Image": image,
        "Entrypoint": ["python"],
        "Cmd": ["-c", script, archive, "/data"],
        "Labels": {f"{LABEL}.oneoff": f"restore-{kind}"},
        "HostConfig": {"Mounts": [{"Type": "volume", "Source": settings.volume(kind), "Target": "/data"}, mount],
                       "NetworkMode": "none", "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                       "ReadonlyRootfs": True, "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
                       "Privileged": False},
    }


def mine() -> str:
    """The label filter for this helper's containers. The label's value is
    the helper's prefix: two helpers on one host (a test beside the real
    stack) each see only their own."""
    return f"{LABEL}={settings.prefix}"


def config_of(container: dict) -> dict:
    """The values a managed container was made with, from its label."""
    try:
        return json.loads((container.get("Labels") or container.get("Config", {}).get("Labels") or {})
                          .get(f"{LABEL}.config", "{}"))
    except ValueError:
        return {}
