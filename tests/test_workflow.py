import concurrent.futures
import io
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from adspower import AdsError, Client, Indeterminate, KernelInstalling, Worker, open_start_page
from workspace import Conflict, Invalid, Store, parse_proxy


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        self.values = {}
        def save(_, value):
            ref = str(uuid.uuid4())
            self.values[ref] = value
            return ref
        for method, implementation in (("save", save), ("read", lambda ref: self.values.get(ref, ""))):
            mock = patch("keychain." + method, side_effect=implementation)
            mock.start()
            self.addCleanup(mock.stop)
        self.config = dict(protocol="http", proxy="p.test:8080:acct_c_US:example:pass",
                           url="https://example.org/document", api_port=50325, group_id="22", revision=0)
        self.store.configure(self.config)
        self.worker = Worker(self.store)
        self.worker.call = Mock()
        patcher = patch("adspower.open_start_page")
        self.open_page = patcher.start()
        self.addCleanup(patcher.stop)

    def reserve(self, request_id=None):
        return self.store.reserve(request_id or str(uuid.uuid4()), self.store.overview()["revision"])

    def row(self, job_id):
        with self.store.db() as db:
            return dict(db.execute("SELECT * FROM windows WHERE id=?", (job_id,)).fetchone())

    def test_concurrent_allocation_and_duplicate_submission(self):
        shared = str(uuid.uuid4())
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(self.reserve, [shared] * 6 + [None] * 8))
        self.assertEqual(len(set(ids[:6])), 1)
        rows = self.store.records()["rows"]
        self.assertEqual(len(rows), 9)
        self.assertEqual({r["session"] for r in rows}, {""})
        self.assertEqual({(r["host"], r["port"], r["username"]) for r in rows},
                         {("p.test", "8080", "acct_c_US")})
        self.assertEqual(len(set(r["name"] for r in rows)), 9)
        self.assertNotIn("example:pass", str(rows) + str(self.store.settings()))
        self.assertNotIn("secret", rows[0])
        self.assertTrue(self.store.overview()["proxy_configured"])
        self.assertNotIn("next_session", self.store.overview())

    def test_success_and_missing_serial_lookup(self):
        jid = self.reserve()
        self.worker.call.side_effect = [{}, {"profile_id": "abc"}, {"list": [{"profile_id": "abc", "profile_no": "9"}]}, {}]
        self.worker.execute(self.store.claim())
        job = self.row(jid)
        self.assertEqual((job["state"], job["profile_id"], job["profile_no"]), ("done", "abc", "9"))
        data = self.worker.call.call_args_list[1].args[2]
        self.assertEqual(data["group_id"], "22")
        self.assertEqual(data["tabs"], [self.config["url"]])
        self.assertEqual(data["fingerprint_config"]["random_ua"]["ua_system_version"], ["Mac OS X"])
        self.assertEqual(data["fingerprint_config"]["screen_resolution"], "1440_900")
        self.open_page.assert_called_once_with({}, self.config["url"])
        self.assertEqual(data["user_proxy_config"]["proxy_user"], "acct_c_US")
        self.assertEqual(data["user_proxy_config"]["proxy_password"], "example:pass")

    def test_launch_failure_reuses_profile(self):
        jid = self.reserve()
        self.worker.call.side_effect = [{}, {"profile_id": "a", "profile_no": "3"}, AdsError("test"), {"status": "Inactive"}]
        self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)["state"], "failed")
        self.store.retry(jid)
        self.worker.call.reset_mock()
        self.worker.call.side_effect = [{}, {}]
        self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)["state"], "done")
        self.assertEqual([c.args[1] for c in self.worker.call.call_args_list], ["/status", "/api/v2/browser-profile/start"])

    def test_kernel_install_waits_and_retries_only_the_created_profile(self):
        jid = self.reserve()
        starts = []
        def call(client, path, body=None, timeout=15):
            if path.endswith('/create'):
                return {'profile_id': 'kernel-profile', 'profile_no': '42'}
            if path.endswith('/start'):
                starts.append(body.copy())
                if len(starts) == 1:
                    raise KernelInstalling('等待内核')
                self.assertEqual(self.row(jid)['state'], 'waiting_kernel')
            return {}
        self.worker.call.side_effect = call
        with patch('adspower.time.sleep') as sleep:
            self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)['state'], 'done')
        self.assertEqual(starts, [{'profile_id': 'kernel-profile', 'last_opened_tabs': '0'}] * 2)
        self.assertEqual(sum(c.args[1].endswith('/create') for c in self.worker.call.call_args_list), 1)
        sleep.assert_called_once_with(10)

    def test_kernel_wait_times_out_with_the_same_profile_available_for_retry(self):
        jid = self.reserve()
        clock = [0]
        def call(client, path, body=None, timeout=15):
            if path.endswith('/create'):
                return {'profile_id': 'kernel-profile', 'profile_no': '42'}
            if path.endswith('/start'):
                raise KernelInstalling('等待内核')
            return {}
        self.worker.call.side_effect = call
        with patch('adspower.KERNEL_WAIT_SECONDS', 2), patch('adspower.KERNEL_POLL_SECONDS', 1), \
                patch('adspower.time.monotonic', side_effect=lambda: clock[0]), \
                patch('adspower.time.sleep', side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            self.worker.execute(self.store.claim())
        job = self.row(jid)
        self.assertEqual((job['state'], job['profile_id']), ('failed', 'kernel-profile'))
        self.assertIn('等待超时', job['error'])
        self.store.retry(jid)
        self.assertEqual(self.store.claim()['profile_id'], 'kernel-profile')

    def test_restart_requeues_a_kernel_wait_without_losing_the_profile(self):
        jid = self.reserve()
        self.store.mark(jid, 'waiting_kernel', profile_id='kernel-profile', profile_no='42')
        self.store.recover()
        self.assertEqual((self.row(jid)['state'], self.row(jid)['profile_id']), ('queued', 'kernel-profile'))

    def test_ambiguous_create_recovers_by_exact_name(self):
        jid = self.reserve()
        self.worker.call.side_effect = [{}, Indeterminate("test")]
        self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)["state"], "uncertain")
        self.store.retry(jid)
        self.worker.call.side_effect = [{}, {"list": []}]
        self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)["state"], "uncertain")
        self.store.retry(jid)
        self.worker.call.side_effect = [{}, {"list": [{"name": self.row(jid)["name"], "profile_id": "a", "profile_no": "8"}]}, {}]
        self.worker.execute(self.store.claim())
        self.assertEqual(self.row(jid)["state"], "done")
        self.assertEqual(sum(c.args[1].endswith("/create") for c in self.worker.call.call_args_list), 1)

    def test_settings_snapshots_and_literal_usernames(self):
        first = self.reserve()
        self.store.configure(dict(self.config, revision=1, proxy="p.test:8080:acct_c_US:replacement",
                                  url="https://example.org/new"))
        second = self.reserve()
        first_row, second_row = self.row(first), self.row(second)
        self.assertEqual(first_row["url"], self.config["url"])
        self.assertEqual(self.values[first_row["secret"]], "example:pass")
        self.assertEqual((first_row["username"], second_row["username"]), ("acct_c_US", "acct_c_US"))
        self.assertEqual(second_row["session"], "")
        self.assertEqual(self.values[second_row["secret"]], "replacement")
        self.store.configure(dict(self.config, revision=2,
                                  proxy="p.test:8080:acct-sessid-s002-ttl-5:example:pass"))
        for _ in range(2):
            self.assertEqual(self.row(self.reserve())["username"], "acct-sessid-s002-ttl-5")
        with self.assertRaises(Conflict):
            self.store.reserve(str(uuid.uuid4()), 1)
        with self.assertRaises(Invalid):
            self.store.configure(dict(self.config, revision=3, proxy="p.test:80:invalid user:pass"))

    def test_unconfigured_proxy_cannot_create_window(self):
        with self.store.db(True) as db:
            db.execute("UPDATE settings SET secret=''")
        self.assertFalse(self.store.overview()["proxy_configured"])
        with self.assertRaises(Invalid):
            self.reserve()

    def test_legacy_database_migration_preserves_history_and_allows_shared_proxy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "workspace.sqlite3"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE settings (
                        id INTEGER PRIMARY KEY CHECK(id=1), host TEXT, port TEXT,
                        username TEXT, secret TEXT, protocol TEXT, url TEXT,
                        api_port INTEGER, api_secret TEXT, revision INTEGER
                    );
                    INSERT INTO settings VALUES(1,'p.test','8080','acct-sessid-s002',
                        'historical-secret','http','https://example.org/',50325,'api-secret',4);
                    CREATE TABLE sequences(namespace TEXT PRIMARY KEY,last_number TEXT NOT NULL);
                    INSERT INTO sequences VALUES('legacy-template','003');
                    CREATE TABLE windows (
                        id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE,
                        session TEXT NOT NULL, host TEXT NOT NULL, port TEXT NOT NULL, username TEXT NOT NULL,
                        secret TEXT NOT NULL, protocol TEXT NOT NULL, url TEXT NOT NULL,
                        profile_id TEXT UNIQUE, profile_no TEXT, state TEXT NOT NULL,
                        error TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, updated TEXT NOT NULL,
                        UNIQUE(host,port,username)
                    );
                    CREATE INDEX windows_state_id ON windows(state,id);
                """)
                db.execute("INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    37, str(uuid.uuid4()), 'SSN-HISTORY', 's003', 'p.test', '8080', 'acct-sessid-s003',
                    'historical-secret', 'http', 'https://example.org/old', 'old-profile', '88',
                    'done', '', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:01+00:00'))
                db.row_factory = sqlite3.Row
                historical = dict(db.execute("SELECT * FROM windows").fetchone())
            migrated = Store(Path(directory))
            with migrated.db() as db:
                self.assertEqual(dict(db.execute("SELECT * FROM windows WHERE id=37").fetchone()),
                                 dict(historical, group_id=None))
            first = migrated.reserve(str(uuid.uuid4()), 4)
            second = migrated.reserve(str(uuid.uuid4()), 4)
            self.assertNotEqual(first, second)
            reopened = Store(Path(directory))
            with reopened.db() as db:
                rows = db.execute("SELECT username,session FROM windows WHERE id IN (?,?)", (first, second)).fetchall()
                self.assertEqual([tuple(r) for r in rows], [('acct-sessid-s002', ''), ('acct-sessid-s002', '')])
                self.assertEqual(db.execute("SELECT last_number FROM sequences").fetchone()[0], '003')
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], 'ok')
                unique_columns = {
                    tuple(row['name'] for row in db.execute('PRAGMA index_info("' + index['name'] + '")'))
                    for index in db.execute('PRAGMA index_list(windows)') if index['unique']
                }
                self.assertEqual(unique_columns, {('request_id',), ('name',), ('profile_id',)})

    def test_interrupted_create_marked_for_matching(self):
        jid = self.reserve()
        self.store.mark(jid, "creating")
        self.store.recover()
        self.assertEqual(self.row(jid)["state"], "uncertain")
        self.assertIsNone(self.store.claim())


class KernelResponseTests(unittest.TestCase):
    def test_pending_installation_is_distinguished_from_install_failure(self):
        for message, expected in [('SunBrowser 157 is being installed', KernelInstalling),
                                  ('Browser kernel is downloading', KernelInstalling),
                                  ('浏览器内核正在下载', KernelInstalling),
                                  ('Failed installing browser kernel', AdsError)]:
            with self.subTest(message=message), patch('adspower.build_opener') as opener:
                opener.return_value.open.return_value = io.BytesIO(json.dumps({'code': -1, 'msg': message}).encode())
                with self.assertRaises(expected) as caught:
                    Client(50325, '').call('/api/v2/browser-profile/start', {'profile_id': 'test'})
                self.assertIs(type(caught.exception), expected)


class ProxyFormatTests(unittest.TestCase):
    def test_both_proxy_formats_preserve_password_and_username(self):
        cases = [
            ('Proxy.Example:10063:acct_c_US:pass:with@symbol', 'acct_c_US', 'pass:with@symbol'),
            ('acct_c_US:pass:with@symbol@Proxy.Example:10063', 'acct_c_US', 'pass:with@symbol'),
            ('Proxy.Example:10063:acct-sessid-s002:pass', 'acct-sessid-s002', 'pass'),
        ]
        for raw, username, password in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_proxy(raw), ('proxy.example', '10063', username, password))

    def test_invalid_proxy_addresses_are_rejected(self):
        for raw in ['', 'missing', 'p.test:0:acct:pass', 'acct:pass@p.test:65536',
                    'acct:pass@bad/host:80', 'p.test:80:bad user:pass']:
            with self.subTest(raw=raw), self.assertRaises(Invalid):
                parse_proxy(raw)


class StartPageTests(unittest.TestCase):
    def test_missing_target_is_opened_in_same_browser(self):
        url = "https://example.org/path?a=1&b=2"
        profile = {"ws": {"selenium": "127.0.0.1:49999"}}
        with patch("adspower.build_opener") as opener, patch("adspower.time.sleep"):
            transport = opener.return_value.open
            transport.side_effect = [io.BytesIO(b"[]") for _ in range(3)] + [
                io.BytesIO(b'{"id":"new-tab","type":"page"}')]
            open_start_page(profile, url)
            req = transport.call_args.args[0]
            self.assertEqual(req.method, "PUT")
            self.assertEqual(req.full_url, "http://127.0.0.1:49999/json/new?https%3A%2F%2Fexample.org%2Fpath%3Fa%3D1%26b%3D2")

    def test_existing_target_is_reused(self):
        url = "https://example.org/"
        with patch("adspower.build_opener") as opener:
            transport = opener.return_value.open
            transport.return_value = io.BytesIO(json.dumps([{"type": "page", "url": url}]).encode())
            open_start_page({"debug_port": "49999"}, url)
            transport.assert_called_once_with("http://127.0.0.1:49999/json/list", timeout=5)
