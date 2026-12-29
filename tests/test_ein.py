import io
import json
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from openpyxl import Workbook

import documents
import ein
from adspower import Worker
from server import Handler
from workspace import Store


class EinTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        patcher = patch("keychain.save", return_value="test-secret-reference")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store.configure(dict(protocol="http", proxy="proxy.test:8080:test:example", url="https://sa.www4.irs.gov/applyein/",
                                  api_port=50325, group_id="0", revision=0))
        self.import_rows("hissn", [["Example " + str(n), "Test", "Example Street", "Example City", "HI", "96819",
                                    f"000-00-{1000+n:04d}", "2001-01-01"] for n in range(3)])
        fields = list(documents.FIELDS["fedex"])
        self.import_rows("fedex", [[{"phone": f"202555010{n}", "order_status": "原运单状态"}.get(key)
                                    for key in fields] for n in range(4)])
        with self.store.db() as db:
            self.fedex_sheet = db.execute("SELECT sheet_id FROM fedex_shipments LIMIT 1").fetchone()[0]
        self.options = dict(ein.DEFAULTS, role="owner", county="Honolulu")

    def import_rows(self, kind, rows):
        book = Workbook()
        book.active.append([labels[0] for labels in documents.FIELDS[kind].values()])
        for row in rows:
            book.active.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        documents.import_file(self.store, kind, kind + ".xlsx", buffer.getvalue())

    def payload(self, rows=(2,), **kwargs):
        return dict(request_id=str(uuid.uuid4()), revision=1,
                    rows=[[self.fedex_sheet, row] for row in rows], options=self.options, **kwargs)

    def application(self, application_id):
        with self.store.db() as db:
            return dict(db.execute("SELECT * FROM ein_applications WHERE id=?", (application_id,)).fetchone())

    def pdf(self, application_id):
        directory = self.store.path.parent / "confirmations" / str(application_id)
        directory.mkdir(parents=True, exist_ok=True)
        file = directory / "CP_575_G.pdf"
        file.write_bytes(b"%PDF-1.4\nTest fixture only\n%%EOF\n")
        return file

    def test_selected_shipments_receive_distinct_first_available_identities_and_uppercase_names(self):
        payload = self.payload((3, 2))
        result = ein.queue_batch(self.store, payload)
        replay = ein.queue_batch(self.store, payload)
        self.assertEqual(result["ids"], replay["ids"])
        self.assertTrue(replay["duplicate"])
        applications = [self.application(i) for i in result["ids"]]
        self.assertEqual([a["hissn_source_row"] for a in applications], [2, 3])
        self.assertEqual([a["phone"] for a in applications], ["2025550101", "2025550100"])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM windows").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT business_name FROM hissn_records ORDER BY source_row LIMIT 1").fetchone()[0], "EXAMPLE 0 TEST")
        with self.assertRaises(documents.DocumentError):
            ein.queue_batch(self.store, self.payload((3,)))

    def test_identity_shortage_rolls_back_the_entire_batch(self):
        with self.assertRaisesRegex(documents.DocumentError, "数量不足"):
            ein.queue_batch(self.store, self.payload((2, 3, 4, 5)))
        with self.store.db() as db:
            for table in ("windows", "ein_applications", "ein_batches"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records WHERE application_phone<>''").fetchone()[0], 0)

    def test_missing_designee_is_reported_and_retry_preserves_the_pair(self):
        payload = self.payload()
        payload["options"] = dict(ein.DEFAULTS)
        application_id = ein.queue_batch(self.store, payload)["ids"][0]
        application = self.application(application_id)
        factory = Mock()
        ein.run_for_window(self.store, application["window_id"], {}, factory)
        factory.assert_not_called()
        paused = self.application(application_id)
        self.assertEqual(paused["state"], "pending")
        self.assertIn("代理人", paused["error"])
        retried = ein.queue_batch(self.store, self.payload())["ids"][0]
        self.assertEqual(retried, application_id)
        self.assertEqual(self.application(retried)["hissn_source_row"], application["hissn_source_row"])

    def test_success_records_ein_name_phone_and_pdf_in_the_same_identity(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        page = Mock()
        page.download.return_value = self.pdf(application_id)
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        shown = documents.document_data(self.store, "hissn", 1)["groups"][0]
        fields = dict(zip((c["field_key"] for c in shown["columns"]), shown["rows"][0]))
        self.assertEqual((fields["application_phone"], fields["application_status"], fields["ein"], fields["business_name"]),
                         ("2025550100", "成功", "00-0000000", "EXAMPLE 0 TEST"))
        self.assertEqual(fields["confirmation_file"], f"confirmations/{application_id}/CP_575_G.pdf")
        self.assertEqual(ein.confirmation_file(self.store, application_id), page.download.return_value.resolve())
        page.click.assert_called_once_with("Exit Application")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT order_status,application_status FROM fedex_shipments WHERE source_row=2").fetchone()[:],
                             ("原运单状态", "成功"))

    def test_ambiguous_submission_preserves_blank_results_and_blocks_reapplication(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        def interrupted(page, identity, app, options, update, submitting):
            submitting()
            raise ein.BrowserError("测试断线")
        with patch("ein.workflow", side_effect=interrupted):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=Mock()))
        self.assertEqual(self.application(application_id)["state"], "uncertain")
        with self.assertRaises(documents.DocumentError):
            ein.queue_batch(self.store, self.payload())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT application_status FROM hissn_records WHERE source_row=2").fetchone()[0], "")
        Store(self.store.path.parent).recover()
        self.assertEqual(self.application(application_id)["state"], "uncertain")

    def test_confirmation_retry_downloads_without_submitting_a_second_application(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        page = Mock()
        page.download.side_effect = ein.BrowserError("测试下载失败")
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        self.assertEqual(self.application(application_id)["state"], "succeeded")
        self.store.mark(application["window_id"], "done")
        ein.queue_download(self.store, application_id)
        downloaded = Mock()
        downloaded.download.return_value = self.pdf(application_id)
        with patch("ein.workflow") as apply:
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=downloaded))
        apply.assert_not_called()
        self.assertTrue(self.application(application_id)["confirmation_path"])

    def test_county_lookup_reports_ambiguous_zip_codes(self):
        (self.store.path.parent / "county-zcta2020.txt").write_text(
            '\ufeff"GEOID_ZCTA5_20"|"NAMELSAD_COUNTY_20"\n"96819"|"Honolulu County"\n"00123"|"One County"\n"00123"|"Two County"\n')
        self.assertEqual(ein.county_from_zip(self.store.path.parent, "96819"), "Honolulu")
        self.assertEqual(ein.county_from_zip(self.store.path.parent, "96819-1234"), "Honolulu")
        with self.assertRaises(ein.NeedsInput):
            ein.county_from_zip(self.store.path.parent, "00123")

    def test_confirmation_cannot_point_outside_the_download_directory(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        outside = self.store.path.parent / "outside.pdf"
        outside.write_bytes(b"%PDF-1.4")
        with self.store.db(True) as db:
            db.execute("UPDATE ein_applications SET confirmation_path='outside.pdf' WHERE id=?", (application_id,))
        with self.assertRaises(documents.DocumentError):
            ein.confirmation_file(self.store, application_id)

    def test_http_entry_points_return_updated_records_and_openable_pdf(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.store, server.worker = self.store, Mock()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        http = build_opener(ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        request = Request(base + "/api/applications", data=json.dumps(self.payload()).encode(),
                          headers={"Content-Type": "application/json"})
        with http.open(request) as response:
            self.assertEqual(response.status, 202)
            application_id = json.load(response)["ids"][0]
        application = self.application(application_id)
        page = Mock()
        page.download.return_value = self.pdf(application_id)
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        with http.open(base + "/api/data/hissn") as response:
            data = json.load(response)
        self.assertEqual(data["groups"][0]["applications"]["2"]["ein"], "00-0000000")
        with http.open(base + f"/api/applications/{application_id}/confirmation") as response:
            self.assertEqual(response.headers.get_content_type(), "application/pdf")
            self.assertTrue(response.read().startswith(b"%PDF-"))
        with self.assertRaises(HTTPError) as missing:
            http.open(base + "/api/applications/999/confirmation")
        self.assertEqual(missing.exception.code, 400)

    def test_window_failure_updates_both_linked_records(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        ein.window_failure(self.store, application["window_id"], "failed", "测试代理错误")
        with self.store.db() as db:
            for table in ("hissn_records", "fedex_shipments"):
                self.assertEqual(db.execute(f"SELECT application_status FROM {table} WHERE source_row=2").fetchone()[0], "失败")

    def test_download_retry_restores_assignment_tabs_and_preserves_the_current_page(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        self.store.mark(application["window_id"], "done", profile_id="test-profile", profile_no="6")
        ein.queue_download(self.store, application_id)
        worker = Worker(self.store)
        worker.call = Mock(side_effect=[{}, {"debug_port": "12345"}])
        with patch("keychain.read", return_value=""), patch("adspower.open_start_page") as open_page, patch("ein.run_for_window") as run:
            worker.execute(self.store.claim())
        start = worker.call.call_args_list[1]
        self.assertEqual(start.args[2]["last_opened_tabs"], "1")
        open_page.assert_not_called()
        run.assert_called_once()

    def test_restart_reports_unfinished_confirmation_download_and_preserves_the_ein(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        self.store.mark(application["window_id"], "done")
        self.store.recover()
        recovered = self.application(application_id)
        self.assertEqual((recovered["state"], recovered["ein"]), ("succeeded", "00-0000000"))
        self.assertIn("确认信", recovered["error"])
        ein.queue_download(self.store, application_id)
        self.assertEqual(self.application(application_id)["error"], "")
