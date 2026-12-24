# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""What a catalogue from the network may change, with and without a signature."""
import base64
import io
import json
import urllib.request

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aio import templates
from aio.config import settings
from aio.templates import TOOLS, Invalid


def _doc(updated="2026-12-01T00:00:00+00:00", **arca):
    return json.dumps({"version": 1, "updated": updated, "tools": [
        {"kind": "arca", "name": "arca", "port": 8070, "summary": "Neu.", **arca},
        {"kind": "wiki", "name": "Wiki", "port": 8100, "summary": "Ganz neu."}]})


@pytest.fixture()
def key(fake):
    k = Ed25519PrivateKey.generate()
    settings.catalogue_key = base64.b64encode(k.public_key().public_bytes_raw()).decode()
    return lambda text: base64.b64encode(k.sign(text.encode())).decode()


def test_unsigned_it_changes_words_but_not_what_is_made(fake):
    before = TOOLS["arca"]
    templates.store_published(_doc(port=9999, data="/etc", module="timeit"))
    now = TOOLS["arca"]
    assert now.description == "Neu." and (now.port, now.data, now.module) == (before.port, before.data, before.module)
    assert TOOLS["wiki"].port == 8100                                  # a new tool still comes from the store


def test_ones_own_catalogue_on_this_host_still_decides(fake, tmp_path):
    (tmp_path / "catalogue.d").mkdir()
    (tmp_path / "catalogue.d" / "own.json").write_text(json.dumps([{"kind": "arca", "port": 9001}]))
    assert TOOLS["arca"].port == 9001


def test_signed_it_may_change_everything(key):
    text = _doc(port=9999)
    templates.store_published(text, key(text))
    assert TOOLS["arca"].port == 9999 and "wiki" in TOOLS


def test_with_a_key_nothing_unsigned_counts(key, tmp_path):
    text = _doc()
    for bad in ("", "x", "AAAA", key(text + " ")):
        with pytest.raises(Invalid, match="Unterschrift"):
            templates.store_published(text, bad)
    (tmp_path / "catalogue.json").write_text(text)                     # kept from before the key was set
    assert "wiki" not in TOOLS and "arca" in TOOLS
    settings.catalogue_key = "kein schluessel"
    with pytest.raises(Invalid):
        templates.store_published(text, key(text))


def test_an_older_signed_one_does_not_come_back(key):
    new, old = _doc("2026-12-02T00:00:00+00:00"), _doc("2026-12-01T00:00:00+00:00", port=1)
    templates.store_published(new, key(new))
    with pytest.raises(Invalid, match="älter"):
        templates.store_published(old, key(old))
    templates.store_published(new, key(new))
    assert TOOLS["arca"].port == 8070


def test_the_helper_fetches_the_signature_only_with_a_key(stack, monkeypatch, key):
    text, asked = _doc(), []

    def urlopen(req, timeout):
        asked.append(req.full_url)
        return io.BytesIO((key(text) if req.full_url.endswith(".sig") else text).encode())
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    settings.catalogue_url = "https://store.test/v1/catalogue.json"
    assert stack.refresh_catalogue() is None and "wiki" in TOOLS
    assert asked == ["https://store.test/v1/catalogue.json", "https://store.test/v1/catalogue.json.sig"]
    settings.catalogue_key = ""
    asked.clear()
    assert stack.refresh_catalogue() is None and len(asked) == 1
