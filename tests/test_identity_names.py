"""Name editing and browser checks use temporary data and loopback HTTP only."""
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from openpyxl import Workbook

import confirmations
import documents
import ein
from pdf_fixture import pdf_bytes
from server import Handler
from workspace import Store


class NameFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ssn-name-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = Store(self.directory)
        self.book = Workbook()
        self.book.active.append(["Example Marie", "Alpha", "Example Street", "Example City", "HI", "96819",
                                 "000-00-0101", "2001-01-01"])
        self.content = self.workbook_bytes(self.book)
        self.imported = documents.import_file(self.store, "hissn", "headerless.xlsx", self.content)
        with self.store.db() as db:
            self.sheet = db.execute("SELECT sheet_id FROM hissn_records").fetchone()[0]

    @staticmethod
    def workbook_bytes(book):
        output = io.BytesIO()
        book.save(output)
        return output.getvalue()

    def info(self):
        return documents.identity_name(self.store, self.sheet, 1)

    def edit(self, **changes):
        info = self.info()
        data = {key: info[key] for key in documents.NAME_FIELDS}
        data.update(revision=info["revision"], **changes)
        return documents.update_identity_name(self.store, self.sheet, 1, data)

    def add_shipment(self):
        book = Workbook()
        book.active.append([v[0] for v in documents.FIELDS["fedex"].values()])
        book.active.append(["2025550100" if key == "phone" else "original" if key == "order_status" else None
                            for key in documents.FIELDS["fedex"]])
        documents.import_file(self.store, "fedex", "shipment.xlsx", self.workbook_bytes(book))

    def associated(self):
        self.add_shipment()
        return documents.associate_first(self.store, str(uuid.uuid4()))

    def http_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.store, server.worker = self.store, Mock()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.http = build_opener(ProxyHandler({}))
        self.base = "http://127.0.0.1:" + str(server.server_port)
        return server


class IdentityNameTests(NameFixture, unittest.TestCase):
    def test_legacy_names_are_not_split_and_originals_survive_edits_reimports_and_restart(self):
        info = self.info()
        self.assertEqual((info["first_name"], info["middle_name"], info["last_name"]), ("Example Marie", "", "Alpha"))
        originals = dict(first_name="Example Marie", middle_name="", last_name="Alpha")
        self.assertEqual(info["original"], originals)
        self.edit(first_name="Example", middle_name="Marie")
        self.edit(first_name="Example Marie", middle_name="")
        duplicate = documents.import_file(self.store, "hissn", "renamed.xlsx", self.content)
        self.assertTrue(duplicate["duplicate"])
        self.store = Store(self.directory)
        self.assertEqual(self.info()["original"], originals)
        self.assertEqual(self.info()["revision"], 2)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT header_row FROM document_sheets").fetchone()[0], 0)

    def test_optional_middle_column_is_mapped_by_header_and_preserved_exactly(self):
        book = Workbook()
        fields = list(reversed(documents.FIELDS["hissn"]))
        book.active.append([documents.FIELDS["hissn"][key][0] for key in fields] + ["Middle name", "备注"])
        values = dict(first_name="  Anne Marie  ", last_name="O'Example", street="Example Street", city="Example City",
                      state="HI", postal_code="96819", ssn="000-00-0102", birth_date="2001-01-01")
        book.active.append([values[key] for key in fields] + ["  J  ", "extra"])
        imported = documents.import_file(self.store, "hissn", "explicit-middle.xlsx", self.workbook_bytes(book))
        shown = documents.preview(self.store, imported["id"], None, 1)
        fields = dict(zip((c["field_key"] for c in shown["columns"]), shown["rows"][0]))
        self.assertEqual(fields["middle_name"], "  J  ")
        self.assertEqual(fields["extra_10"], "extra")
        info = documents.identity_name(self.store, shown["sheet_id"], 2)
        self.assertEqual(info["original"], dict(first_name="  Anne Marie  ", middle_name="  J  ", last_name="O'Example"))
        self.assertNotIn(values["ssn"], json.dumps(info))
        self.assertEqual(sum(c["field_key"] == "middle_name" for c in shown["columns"]), 1)

    def test_old_database_migration_preserves_imported_names_and_does_not_overwrite_originals(self):
        with self.store.db(True) as db:
            for name in reversed(documents.NAME_COLUMNS):
                db.execute("ALTER TABLE hissn_records DROP COLUMN " + name)
        self.store = Store(self.directory)
        self.assertEqual(self.info()["original"], dict(first_name="Example Marie", middle_name="", last_name="Alpha"))
        self.edit(first_name="Example", middle_name="Marie")
        self.store = Store(self.directory)
        self.assertEqual(self.info()["first_name"], "Example")
        self.assertEqual(self.info()["middle_name"], "Marie")
        self.assertEqual(self.info()["original"]["first_name"], "Example Marie")
        with self.store.db() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_invalid_edits_and_stale_versions_do_not_change_original_or_current_names(self):
        self.edit(first_name="Example", middle_name="Marie")
        saved = self.info()
        base = {key: saved[key] for key in documents.NAME_FIELDS}
        base["revision"] = saved["revision"]
        invalid = [{**base, "first_name": ""}, {**base, "last_name": "  "}, {**base, "middle_name": "X" * 36},
                   {**base, "middle_name": "A\nB"}, {**base, "middle_name": 3}, {**base, "revision": True},
                   {**base, "original_first_name": "overwrite"}, {**base, "ssn": "000-00-9999"}]
        for data in invalid:
            with self.subTest(keys=list(data)), self.assertRaises(documents.DocumentError):
                documents.update_identity_name(self.store, self.sheet, 1, data)
        with self.assertRaises(documents.NameConflict):
            documents.update_identity_name(self.store, self.sheet, 1, {**base, "revision": 0})
        self.assertEqual(self.info(), saved)

    def test_saved_names_do_not_queue_or_reset_a_failed_application_or_phone_association(self):
        application = self.associated()
        documents.record_application_result(self.store, application["id"], "失败", error="fixture rejection")
        with self.store.db() as db:
            before = tuple(db.execute("SELECT * FROM ein_applications").fetchone())
            shipment_before = tuple(db.execute("SELECT * FROM fedex_shipments").fetchone())
        self.edit(first_name="Example", middle_name="Marie")
        with self.store.db() as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM ein_applications").fetchone()), before)
            self.assertEqual(tuple(db.execute("SELECT * FROM fedex_shipments").fetchone()), shipment_before)
            self.assertEqual(db.execute("SELECT count(*) FROM windows").fetchone()[0], 0)
            row = db.execute("SELECT application_phone,application_status FROM hissn_records").fetchone()
            self.assertEqual(tuple(row), (application["phone"], "失败"))

    def test_active_successful_and_submitted_names_are_readonly(self):
        application = self.associated()
        for state, error, submitted in [("pending", "", ""), ("running", "", ""), ("uncertain", "check", ""),
                                         ("succeeded", "", ""), ("failed", "failed", "submitted")]:
            with self.store.db(True) as db:
                db.execute("UPDATE ein_applications SET state=?,error=?,submitted_at=? WHERE id=?",
                           (state, error, submitted, application["id"]))
            with self.subTest(state=state):
                self.assertFalse(self.info()["editable"])
                with self.assertRaises(documents.NameConflict):
                    self.edit(first_name="Example", middle_name="Marie")
        with self.store.db(True) as db:
            db.execute("UPDATE ein_applications SET state='pending',error='needs input',submitted_at='' WHERE id=?", (application["id"],))
        self.assertTrue(self.edit(first_name="Example", middle_name="Marie")["editable"])

    def test_http_save_returns_original_names_and_never_signals_the_worker(self):
        server = self.http_server()
        path = self.base + f"/api/data/hissn/{self.sheet}/1/name"
        with self.http.open(path) as response:
            original = json.load(response)
        payload = dict(first_name="Example", middle_name="Marie", last_name="Alpha", revision=original["revision"])
        request = Request(path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with self.http.open(request) as response:
            updated = json.load(response)
        self.assertEqual(updated["middle_name"], "Marie")
        self.assertEqual(updated["original"], original["original"])
        with self.assertRaises(HTTPError) as failure:
            self.http.open(request)
        self.assertEqual(failure.exception.code, 409)
        server.worker.signal.set.assert_not_called()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ein_applications").fetchone()[0], 0)

    def test_workflow_uses_separate_names_and_full_name_for_review_assignment_and_pdf(self):
        self.edit(first_name="Example", middle_name="Marie")
        with self.store.db() as db:
            identity = dict(db.execute("SELECT * FROM hissn_records").fetchone())
        name = "EXAMPLE MARIE ALPHA"
        page = Mock(start_url="http://localhost/applyein/")
        page.ready.return_value = dict(url="http://localhost/applyein/einAssignment", text=(
            "Successfully assigned\nEIN assigned 00-0000000\nLegal name " + name +
            "\nExample Street 96819 2025550100 0101 Honolulu INTERNET SALES STARTED A NEW BUSINESS December2026"))
        submitting = Mock()
        result = ein.workflow(page, identity, dict(phone="2025550100"), dict(ein.DEFAULTS, county="Honolulu"), Mock(), submitting)
        self.assertEqual(result, "00-0000000")
        for field, value in [("responsibleFirstName", "EXAMPLE"), ("responsibleMiddleName", "MARIE"),
                             ("responsibleLastName", "ALPHA"), ("dbaNameInput", name)]:
            page.fill.assert_any_call(field, value, by_name=True)
        submitting.assert_called_once_with()
        confirmations.validate_pdf(pdf_bytes(name + " EIN 00-0000000"), result, name)
        with self.assertRaises(confirmations.ConfirmationError):
            confirmations.validate_pdf(pdf_bytes("EXAMPLE OTHER ALPHA EIN 00-0000000"), result, name)
        self.assertEqual(confirmations.name_of(identity), ein.business_name(identity))

    def test_local_retry_after_name_edit_keeps_pair_and_regenerates_full_business_name(self):
        self.add_shipment()
        with patch("keychain.save", return_value="fictional-secret"):
            self.store.configure(dict(protocol="http", proxy="proxy.test:8080:test:example", url="https://sa.www4.irs.gov/applyein/",
                                      api_port=50325, group_id="0", revision=0))
        def payload():
            return dict(request_id=str(uuid.uuid4()), revision=1, kind="hissn", rows=[[self.sheet, 1]],
                        options=dict(ein.DEFAULTS, county="Honolulu"))
        app_id = ein.queue_batch(self.store, payload())["ids"][0]
        with self.store.db() as db:
            original_pair = tuple(db.execute("SELECT hissn_sheet_id,hissn_source_row,fedex_sheet_id,fedex_source_row,phone,window_id FROM ein_applications").fetchone())
        documents.record_application_result(self.store, app_id, "失败", error="synthetic failure")
        self.store.mark(original_pair[-1], "done")
        self.edit(first_name="Example", middle_name="Marie")
        self.assertEqual(ein.queue_batch(self.store, payload())["ids"], [app_id])
        with self.store.db() as db:
            self.assertEqual(tuple(db.execute("SELECT hissn_sheet_id,hissn_source_row,fedex_sheet_id,fedex_source_row,phone,window_id FROM ein_applications").fetchone()), original_pair)
            self.assertEqual(db.execute("SELECT business_name FROM hissn_records").fetchone()[0], "EXAMPLE MARIE ALPHA")

    def test_local_success_writes_full_name_and_attaches_matching_middle_name_pdf(self):
        self.edit(first_name="Example", middle_name="Marie")
        self.add_shipment()
        with patch("keychain.save", return_value="fictional-secret"):
            self.store.configure(dict(protocol="http", proxy="proxy.test:8080:test:example", url="https://sa.www4.irs.gov/applyein/",
                                      api_port=50325, group_id="0", revision=0))
        app_id = ein.queue_batch(self.store, dict(request_id=str(uuid.uuid4()), revision=1, kind="hissn",
            rows=[[self.sheet, 1]], options=dict(ein.DEFAULTS, county="Honolulu")))["ids"][0]
        with self.store.db() as db:
            window_id = db.execute("SELECT window_id FROM ein_applications WHERE id=?", (app_id,)).fetchone()[0]
        path = self.directory / "confirmations" / str(app_id) / "synthetic.pdf"
        path.parent.mkdir(parents=True)
        content = pdf_bytes("EXAMPLE MARIE ALPHA EIN 00-0000000")
        path.write_bytes(content)
        page = Mock()
        page.ready.return_value = dict(url="http://localhost/applyein/einAssignment",
            text="Successfully assigned\nEIN assigned 00-0000000\nLegal name EXAMPLE MARIE ALPHA")
        page.download.return_value = path
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, window_id, {}, Mock(return_value=page))
        with self.store.db() as db:
            application = confirmations.application(db, app_id)
            self.assertEqual(application["middle_name"], "Marie")
            self.assertEqual(application["state"], "succeeded")
            self.assertTrue(application["confirmation_path"])
        self.assertEqual(confirmations.read_confirmation(self.store, app_id), content)
        shown = documents.document_data(self.store, "hissn", 1)["groups"][0]
        fields = dict(zip((c["field_key"] for c in shown["columns"]), shown["rows"][0]))
        self.assertEqual((fields["business_name"], fields["application_status"]), ("EXAMPLE MARIE ALPHA", "成功"))
        self.assertTrue(shown["applications"]["1"]["confirmation_available"])


CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@unittest.skipUnless(CHROME.is_file(), "Chrome is required for the local name editor check")
class IdentityNameBrowserTests(NameFixture, unittest.TestCase):
    def test_name_editor_round_trip_preserves_originals_without_starting_application(self):
        server = self.http_server()
        profile = self.directory / "browser"
        log = (self.directory / "chrome.log").open("w")
        self.addCleanup(log.close)
        process = subprocess.Popen([str(CHROME), "--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + str(profile),
            "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--disable-extensions", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1", "about:blank"],
            stdout=log, stderr=log)
        def stop():
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self.addCleanup(stop)
        active = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 15
        while not active.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertTrue(active.exists(), "Isolated Chrome must start")
        port = int(active.read_text().splitlines()[0])
        with self.http.open(Request(f"http://127.0.0.1:{port}/json/new?" + self.base + "/", method="PUT")) as response:
            target = json.load(response)
        page = ein.DevTools(target["webSocketDebuggerUrl"])
        self.addCleanup(page.close)
        page.call("Page.navigate", dict(url=self.base + "/#data/hissn"))
        def evaluate(expression):
            result = page.call("Runtime.evaluate", dict(expression=expression, returnByValue=True, awaitPromise=True))
            self.assertNotIn("exceptionDetails", result)
            return result.get("result", {}).get("value")
        def wait_for(expression):
            until = time.monotonic() + 12
            while time.monotonic() < until:
                if evaluate(expression):
                    return
                time.sleep(.05)
            self.fail("Local name editor did not reach expected state: " + expression + " | " +
                      str(evaluate("({url:location.href,text:document.body?.innerText})")))
        wait_for("!!document.querySelector('.identity-name-edit')")
        self.assertTrue(evaluate("Array.from(document.querySelectorAll('#data-hissn th')).some(e => e.textContent === '中间名')"))
        evaluate("document.querySelector('.identity-name-edit').click()")
        wait_for("document.querySelector('#identity-name-dialog').open")
        self.assertEqual(evaluate("document.querySelector('#identity-first-name').value"), "Example Marie")
        self.assertEqual(evaluate("document.querySelector('#identity-middle-name').value"), "")
        evaluate("document.querySelector('#identity-first-name').value='Example';document.querySelector('#identity-middle-name').value='Marie';document.querySelector('#identity-name-save').click()")
        wait_for("!document.querySelector('#identity-name-dialog').open && document.querySelector('#data-hissn').getAttribute('aria-busy') === 'false'")
        self.assertEqual(self.info()["middle_name"], "Marie")
        evaluate("document.querySelector('.identity-name-edit').click()")
        wait_for("document.querySelector('#identity-name-dialog').open")
        self.assertEqual(evaluate("document.querySelector('#identity-original-first').textContent"), "Example Marie")
        self.assertEqual(evaluate("document.querySelector('#identity-middle-name').value"), "Marie")
        evaluate("document.querySelector('#identity-name-dialog .close').click()")
        server.worker.signal.set.assert_not_called()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM windows").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM ein_applications").fetchone()[0], 0)
