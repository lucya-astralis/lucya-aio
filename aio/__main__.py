# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""python -m aio: make the networks and Lucent, say where to go, then serve
the API for Lucent."""

from __future__ import annotations

import logging
import os
import sys

import threading
import time
from datetime import datetime

from . import seal, secrets
from .backup import Backups
from .api import create_app
from .config import settings
from .docker import Docker, DockerError
from .stack import Stack


def main() -> int:
    # times in backups and on the system page in the host's zone (TZ), not UTC
    os.environ.setdefault("TZ", settings.tz)
    if hasattr(time, "tzset"):                    # not on every platform's build
        time.tzset()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log = logging.getLogger("aio")
    if settings.backup_password and len(settings.backup_password) < seal.PASSWORD_MIN:
        print(f"LUCYA_BACKUP_PASSWORD ist zu kurz: mindestens {seal.PASSWORD_MIN} Zeichen.", file=sys.stderr)
        return 1
    docker = Docker(settings.socket)
    try:
        docker.ping()
    except Exception as e:
        print(f"Docker ist nicht erreichbar über {settings.socket}: {e}\n"
              "Starte den Helfer mit -v /var/run/docker.sock:/var/run/docker.sock.", file=sys.stderr)
        return 1
    values = secrets.load(settings.data_dir)
    stack = Stack(docker, backups=Backups(docker))
    try:
        stack.boot(values["token"], values["setup_code"])
    except DockerError as e:
        print(f"Lucent ließ sich nicht anlegen: {e}", file=sys.stderr)
        return 1
    log.info("")
    log.info("  Lucent läuft auf Port %s dieses Rechners.", settings.lucent_port)
    log.info("  Öffne http://<dieser-rechner>:%s/setup", settings.lucent_port)
    if settings.reachable_from_afar():
        log.warning("  Achtung: Lucent ist aus dem Netz erreichbar (%s) und spricht selbst kein TLS. Passwörter gehen",
                    settings.lucent_bind)
        log.warning("  dann lesbar über die Leitung. Besser LUCYA_BIND=127.0.0.1 und ein Reverse-Proxy mit TLS davor.")
    log.info("  Sicherungen: %s", settings.backups if stack.backups.available()
             else "keine (für Sicherungen -v lucya-backups:/backups beim docker run)")
    if stack.backups.available() and not settings.backup_password:
        log.info("  Sie sind nicht verschlüsselt und enthalten die Schlüssel aller Tools (LUCYA_BACKUP_PASSWORD).")
    # the code follows once Lucent says whether it still needs one
    threading.Thread(target=stack.greet, args=(values,), daemon=True, name="greet").start()

    def clock():
        while True:
            try:
                stack.tick(datetime.now())
            except Exception as e:                      # the clock keeps going
                log.warning("Zeitplan: %s", e)
            time.sleep(30)
    threading.Thread(target=clock, daemon=True, name="clock").start()
    # the published catalogue: new kinds of tools without a new helper
    threading.Thread(target=stack.refresh_catalogue, daemon=True, name="catalogue").start()
    import uvicorn
    uvicorn.run(create_app(stack, values["token"]), host="0.0.0.0", port=settings.api_port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
