import json
import unittest
from unittest.mock import Mock

import ein


class NavigationTransportTests(unittest.TestCase):
    def transport(self, response):
        transport = ein.DevTools.__new__(ein.DevTools)
        transport.sequence = 0
        transport.socket = Mock()
        transport.socket.recv.return_value = json.dumps(dict(id=1, **response))
        return transport

    def test_navigation_error_is_detected_before_the_native_error_document_loads(self):
        for response in [dict(result={'errorText': 'net::ERR_INTERNET_DISCONNECTED'}),
                         dict(error={'code': -32000, 'message': 'net::ERR_EMPTY_RESPONSE'})]:
            with self.subTest(response=response), self.assertRaises(ein.NetworkError):
                self.transport(response).call('Page.navigate', {'url': 'https://sa.www4.irs.gov/applyein/'})

    def test_certificate_navigation_failure_remains_a_non_retryable_error(self):
        response = dict(result={'errorText': 'net::ERR_CERT_AUTHORITY_INVALID'})
        with self.assertRaises(ein.BrowserError) as caught:
            self.transport(response).call('Page.navigate', {'url': 'https://sa.www4.irs.gov/applyein/'})
        self.assertNotIsInstance(caught.exception, ein.NetworkError)


class PageNetworkTests(unittest.TestCase):
    def page(self, url, text):
        page = ein.Page.__new__(ein.Page)
        page.snapshot = Mock(return_value={'url': url, 'text': text, 'errors': [], 'controls': []})
        return page

    def test_native_error_page_and_official_page_report_retryable_transport_errors(self):
        for url in ('chrome-error://chromewebdata/', 'https://sa.www4.irs.gov/applyein/'):
            with self.subTest(url=url), self.assertRaisesRegex(ein.NetworkError, 'ERR_EMPTY_RESPONSE'):
                self.page(url, 'This page is not working. ERR_EMPTY_RESPONSE').ready()

    def test_other_site_certificate_error_and_challenge_are_not_network_retries(self):
        for url, text, expected in [
            ('https://example.org/', 'ERR_EMPTY_RESPONSE', ein.BrowserError),
            ('https://sa.www4.irs.gov/applyein/', 'ERR_CERT_AUTHORITY_INVALID', ein.BrowserError),
            ('https://sa.www4.irs.gov/applyein/', 'Verify you are human', ein.NeedsInput),
        ]:
            with self.subTest(url=url, text=text), self.assertRaises(expected) as caught:
                self.page(url, text).ready()
            self.assertNotIsInstance(caught.exception, ein.NetworkError)
