"""Exercise the local HTML with disposable test keys only."""

import os
import secrets
import tempfile
from pathlib import Path

import pyrage
from playwright.sync_api import sync_playwright

with sync_playwright() as pw, tempfile.TemporaryDirectory() as d:
    b = pw.chromium.launch(executable_path=os.getenv("GATE_TEST_CHROMIUM"))
    page = b.new_page(viewport={"width": 360, "height": 760})
    errors = []
    net = []
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    page.on("request", lambda r: net.append(r.url.split(":")[0]))
    page.goto(Path(__file__).resolve().with_name("Gate-Key.html").as_uri())
    pwd = secrets.token_urlsafe(24)
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    page.fill("#pass", pwd)
    with page.expect_download(timeout=4000) as res:
        page.click("#make")
    path = Path(d) / res.value.suggested_filename
    res.value.save_as(path)
    assert len(path.read_bytes()) == 86
    page.reload()

    def check(path, phrase, ok):
        page.set_input_files("#file", path)
        page.fill("#pass", phrase)
        page.click("#verify")
        page.locator("#verify:enabled").wait_for(timeout=4000)
        assert page.is_visible("#ok") == ok, page.inner_text("#note")

    check(path, pwd + "x", False)
    tmp = Path(d) / "bad.gatekey"
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    tmp.write_bytes(data)
    check(tmp, pwd, False)
    check(path, pwd, True)
    pub = page.input_value("#pub")
    assert path.stem.endswith(pub[-10:])
    page.click("summary")
    page.fill("#pass", pwd)
    with page.expect_download(timeout=4000) as res:
        page.click("#open")
    secret = pyrage.x25519.Identity.from_str(res.value.path().read_text().strip())
    assert pub == str(secret.to_public())
    blob = pyrage.encrypt(b"g988", [pyrage.x25519.Recipient.from_str(pub)])
    assert pyrage.decrypt(blob, [secret]) == b"g988"
    print("PASS, wrong pass, corrupted file, reload, public match, age round trip", net, errors)
    assert set(net) == {"file"} and not errors
    b.close()
