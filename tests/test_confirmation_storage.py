import hashlib
import io
import json
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

import confirmations
import documents
import ein
from pdf_fixture import pdf_bytes
from workspace import Store


class StorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name))
        for kind, rows in (("hissn", [["Example", "Alpha", "Test Street", "Test City", "HI", "96819", "000-00-0101", "2001-01-01"]]),
                           ("fedex", [["2025550100" if key == "phone" else None for key in documents.FIELDS["fedex"]]])):
            book = Workbook()
            book.active.append([labels[0] for labels in documents.FIELDS[kind].values()])
            for row in rows:
                book.active.append(row)
            output = io.BytesIO()
            book.save(output)
            documents.import_file(self.store, kind, kind + ".xlsx", output.getvalue())
        self.app = documents.associate_first(self.store, str(uuid.uuid4()))["id"]
        documents.record_application_result(self.store, self.app, "成功", ein="00-0000000")
        self.path = self.store.path.parent / "confirmations" / str(self.app) / "fixture.pdf"
        self.path.parent.mkdir(parents=True)
        self.content = pdf_bytes("EXAMPLE ALPHA EIN 00-0000000")
        self.path.write_bytes(self.content)
        self.files, self.keys, self.requests = {}, [], []
        self.mode = "ok"
        outer = self

        class StorageHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.keys.append(self.path)
                outer.requests.append(dict(self.headers))
                key = self.path.rsplit("/", 1)[1]
                outer.files[key] = body
                if outer.mode == "lost-response":
                    self.connection.shutdown(2)
                    return
                receipt = dict(file_id=key, sha256=hashlib.sha256(body).hexdigest(), size=len(body), durable=True)
                if outer.mode == "bad-receipt":
                    receipt["sha256"] = "0" * 64
                if outer.mode == "not-durable":
                    receipt["durable"] = False
                if outer.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/forbidden")
                    self.end_headers()
                    return
                payload = json.dumps(receipt).encode()
                self.send_response(201)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                outer.requests.append(dict(method="GET", path=self.path))
                data = outer.files[self.path.rsplit("/", 1)[1]]
                if outer.mode == "tamper":
                    data = pdf_bytes("EXAMPLE ALPHA EIN 00-0000009")
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), StorageHandler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.http.server_port}/confirmations"
        patcher = patch("keychain.read", return_value="fictional-storage-token")
        patcher.start()
        self.addCleanup(patcher.stop)

    def upload(self):
        with self.store.db() as db:
            row = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (self.app,)).fetchone()
            return dict(row) if row else None

    def configure(self):
        with patch("keychain.save", return_value="fictional-reference"):
            confirmations.configure(self.store, self.endpoint, "fictional-storage-token")

    def attach(self):
        ein.attach_confirmation(self.store, self.app, self.path)

    def test_unconfigured_files_wait_until_server_is_configured(self):
        self.attach()
        self.assertEqual(self.upload()["state"], "unconfigured")
        self.assertFalse(confirmations.process_one(self.store))
        self.assertEqual(confirmations.read_confirmation(self.store, self.app), self.content)
        self.configure()
        self.assertEqual(self.upload()["state"], "pending")
        self.assertTrue(confirmations.process_one(self.store))
        self.assertEqual(self.upload()["state"], "stored")
        with self.store.db() as db:
            value = db.execute("SELECT confirmation_file FROM hissn_records").fetchone()[0]
        self.assertEqual(value, "server:" + self.upload()["file_id"])
        self.attach()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT confirmation_file FROM hissn_records").fetchone()[0], value)
        self.path.unlink()
        self.assertEqual(confirmations.read_confirmation(self.store, self.app), self.content)
        shown = documents.document_data(self.store, "hissn", 1)["groups"][0]["applications"]["2"]
        self.assertTrue(shown["confirmation_available"])
        self.assertFalse(shown["confirmation_local_available"])
        self.assertNotIn("fictional-storage-token", json.dumps(shown))

    def test_lost_response_retries_same_object_and_preserves_ein_success(self):
        self.configure()
        self.attach()
        self.mode = "lost-response"
        confirmations.process_one(self.store)
        self.assertEqual(self.upload()["state"], "failed")
        self.assertGreater(self.upload()["next_retry"], 0)
        self.assertFalse(confirmations.process_one(self.store))
        self.store.recover()
        self.mode = "ok"
        confirmations.queue_upload(self.store, self.app)
        confirmations.process_one(self.store)
        self.assertEqual(self.upload()["state"], "stored")
        self.assertEqual(len(set(self.keys)), 1)
        self.assertEqual(len(self.files), 1)
        self.assertEqual(self.upload()["attempts"], 2)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT state,ein FROM ein_applications").fetchone()[:], ("succeeded", "00-0000000"))

    def test_invalid_receipts_and_redirects_never_associate_a_server_file(self):
        self.configure()
        self.attach()
        for mode in ("bad-receipt", "not-durable", "redirect"):
            self.mode = mode
            confirmations.queue_upload(self.store, self.app)
            confirmations.process_one(self.store)
            self.assertEqual((self.upload()["state"], self.upload()["file_id"]), ("failed", ""))
            with self.store.db() as db:
                self.assertFalse(db.execute("SELECT confirmation_file FROM hissn_records").fetchone()[0].startswith("server:"))
        self.assertNotIn("/forbidden", self.keys)

    def test_restart_recovers_inflight_upload_and_duplicate_requests_only_upload_once(self):
        self.configure()
        self.attach()
        with self.store.db(True) as db:
            db.execute("UPDATE confirmation_uploads SET state='uploading'")
        self.store.recover()
        self.assertEqual(self.upload()["state"], "failed")
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: confirmations.queue_upload(self.store, self.app), range(2)))
            results = list(pool.map(lambda _: confirmations.process_one(self.store), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(self.keys), 1)

    def test_server_tampering_and_local_tampering_are_rejected(self):
        self.configure()
        self.attach()
        self.path.write_bytes(pdf_bytes("WRONG APPLICANT EIN 00-0000001"))
        with self.assertRaises(confirmations.ConfirmationError):
            confirmations.read_confirmation(self.store, self.app)
        self.path.write_bytes(self.content)
        confirmations.process_one(self.store)
        self.mode = "tamper"
        with self.assertRaises(confirmations.ConfirmationError):
            confirmations.read_confirmation(self.store, self.app)

    def test_file_from_other_application_or_unreadable_pdf_is_not_attached(self):
        other = self.path.parent.parent / "other" / "copy.pdf"
        other.parent.mkdir()
        other.write_bytes(self.content)
        with self.assertRaises(ein.BrowserError):
            ein.attach_confirmation(self.store, self.app, other)
        self.path.write_bytes(b"%PDF-1.4\ninvalid\n%%EOF")
        with self.assertRaises(confirmations.ConfirmationError):
            self.attach()

    def test_remote_configuration_rejects_credentials_and_plaintext_remote_transport(self):
        for endpoint in ("http://remote.example/files", "https://user:password@server.example/files", "https://server.example/files?token=secret"):
            with self.assertRaises(confirmations.ConfirmationError):
                confirmations.configure(self.store, endpoint)
