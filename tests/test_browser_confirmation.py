"""Exercise actual Chrome download events using a local fixture, never the IRS."""
import json
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener

import ein
from pdf_fixture import pdf_bytes

CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@unittest.skipUnless(CHROME.is_file(), "Chrome is required for the isolated browser regression")
class BrowserDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="ssn-browser-regression-")
        cls.directory = Path(cls.temporary.name)
        cls.log = (cls.directory / "chrome.log").open("w")
        cls.process = subprocess.Popen([str(CHROME), "--headless=new", "--remote-debugging-port=0",
            "--user-data-dir=" + str(cls.directory / "profile"), "--window-size=1440,900", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--disable-extensions", "--no-proxy-server", "about:blank"], stdout=cls.log, stderr=cls.log)
        active = cls.directory / "profile/DevToolsActivePort"
        deadline = time.monotonic() + 20
        while not active.exists() and time.monotonic() < deadline and cls.process.poll() is None:
            time.sleep(.1)
        if not active.exists():
            cls.tearDownClass()
            raise RuntimeError("Isolated Chrome did not start")
        cls.port = int(active.read_text().splitlines()[0])
        cls.http = build_opener(ProxyHandler({}))
        cls.chrome_url = f"http://127.0.0.1:{cls.port}"
        cls.content = pdf_bytes("EXAMPLE ALPHA EIN 00-0000000")
        cls.download_enabled = True
        cls.download_count = 0

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/letter"):
                    cls.download_count += 1
                    body = cls.content
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Disposition", 'attachment; filename="CP_575.pdf"')
                else:
                    action = 'location.href="/letter"' if cls.download_enabled else "return false"
                    body = ('<html><body>Successfully assigned<br>EIN assigned 00-0000000<br>Legal name EXAMPLE ALPHA<br>'
                            '<button onclick=\'' + action + '\'>Download EIN Confirmation Letter (PDF)</button></body></html>').encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        threading.Thread(target=cls.fixture.serve_forever, daemon=True).start()
        cls.origin = f"http://localhost:{cls.fixture.server_port}"
        with cls.http.open(Request(cls.chrome_url + "/json/new?" + cls.origin + "/einAssignment", method="PUT")) as response:
            cls.target = json.load(response)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "fixture"):
            cls.fixture.shutdown()
            cls.fixture.server_close()
        if hasattr(cls, "process"):
            cls.process.terminate()
            try:
                cls.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait(timeout=5)
        cls.log.close()
        cls.temporary.cleanup()

    def setUp(self):
        patcher = patch("ein.OFFICIAL_HOST", "localhost")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = ein.Page(dict(debug_port=self.port))
        self.addCleanup(self.page.close)
        self.__class__.download_enabled = True

    def navigate(self):
        self.page.call("Page.navigate", dict(url=self.origin + "/einAssignment"))
        self.page.ready("EXAMPLE ALPHA")

    def test_download_requires_a_new_completed_event_and_uses_an_isolated_directory(self):
        self.navigate()
        output = self.directory / "downloads"
        output.mkdir(exist_ok=True)
        stale = output / "OLD.pdf"
        stale.write_bytes(pdf_bytes("OLD LETTER EIN 00-0000009"))
        fresh = self.page.download(output, timeout=8)
        self.assertNotEqual(fresh, stale)
        self.assertEqual(fresh.read_bytes(), self.content)
        self.assertNotEqual(fresh.parent, output)
        self.assertEqual(stale.read_bytes(), pdf_bytes("OLD LETTER EIN 00-0000009"))
        self.assertEqual(fresh.stat().st_mode & 0o777, 0o600)

    def test_existing_pdf_is_rejected_when_current_button_does_not_start_a_download(self):
        self.__class__.download_enabled = False
        self.navigate()
        output = self.directory / "no-download"
        output.mkdir(exist_ok=True)
        stale = output / "OLD.pdf"
        stale.write_bytes(self.content)
        before = self.download_count
        with self.assertRaisesRegex(ein.BrowserError, "超时"):
            self.page.download(output, timeout=.5)
        self.assertEqual(self.download_count, before)
        self.assertEqual(list(output.iterdir()), [stale])
