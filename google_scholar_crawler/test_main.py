"""No network access: ensure bad responses cannot masquerade as fresh statistics."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from main import (
    ScholarError,
    build_manual_profile,
    fetch_profile,
    fetch_profile_serpapi,
    main,
    parse_profile,
    parse_serpapi_profile,
    write_results,
)


def serpapi_payload(citations=(120, 118), h_index=(6, 6), i10_index=(3, 3), year='2021'):
    return {
        "search_metadata": {"status": "Success"},
        "author": {"name": "Xinhai Chang"},
        "cited_by": {
            "table": [
                {"citations": {"all": citations[0], f"since_{year}": citations[1]}},
                {"h_index": {"all": h_index[0], f"since_{year}": h_index[1]}},
                {"i10_index": {"all": i10_index[0], f"since_{year}": i10_index[1]}},
            ]
        },
    }


def json_response(payload=None, status=200):
    resp = Mock(status_code=status)
    resp.json.return_value = payload if payload is not None else serpapi_payload()
    return resp


def profile(values=(62, 62, 5, 5, 1, 1)):
    rows = ''.join(
        f'<tr><td>{label}</td><td class="gsc_rsb_std">{values[i*2]}</td>'
        f'<td class="gsc_rsb_std">{values[i*2+1]}</td></tr>'
        for i, label in enumerate(('Citations', 'h-index', 'i10-index')))
    return f'<div id="gsc_prf_in">Xinhai Chang</div><table id="gsc_rsb_st">{rows}</table>'


def response(html=None, status=200, url='https://scholar.google.com/citations?user=test&hl=en'):
    return Mock(content=(html if html is not None else profile()).encode(), status_code=status, url=url)


class ProfileTests(unittest.TestCase):
    def test_all_time_values_are_not_confused_with_recent_values(self):
        data = parse_profile(profile(('1,234', 456, 18, 7, 25, 3)), 'test')
        self.assertEqual((data['citedby'], data['hindex'], data['i10index']), (1234, 18, 25))
        self.assertEqual((data['citedby5y'], data['hindex5y']), (456, 7))

    def test_actual_zero_metrics_are_valid(self):
        self.assertEqual(parse_profile(profile((0,)*6), 'test')['hindex'], 0)

    def test_missing_or_malformed_metrics_fail_instead_of_defaulting_to_zero(self):
        for html in ('<html>Consent required</html>', profile().replace('gsc_rsb_std', 'changed'),
                     profile(('-', 0, 0, 0, 0, 0)), profile().replace('h-index', 'unexpected')):
            with self.subTest(html=html), self.assertRaises(ScholarError):
                parse_profile(html, 'test')

    def test_captcha_is_rejected(self):
        with self.assertRaisesRegex(ScholarError, 'CAPTCHA'):
            parse_profile('<form id="captcha-form"></form>' + profile(), 'test')

    def test_valid_fetch_is_one_request_and_generates_success_timestamp(self):
        client = Mock()
        client.get.return_value = response()
        data = fetch_profile('test', client)
        self.assertEqual(client.get.call_count, 1)
        self.assertIn('updated', data)
        self.assertEqual(client.get.call_args.kwargs['timeout'], (10, 20))

    def test_blocked_responses_fail_without_retry(self):
        for code in (403, 429):
            client = Mock()
            client.get.return_value = response(status=code)
            with self.assertRaisesRegex(ScholarError, str(code)):
                fetch_profile('test', client)
            self.assertEqual(client.get.call_count, 1)

    @patch('main.time.sleep')
    def test_network_timeouts_are_bounded(self, sleep):
        client = Mock()
        client.get.side_effect = requests.Timeout()
        with self.assertRaises(ScholarError):
            fetch_profile('test', client)
        self.assertEqual(client.get.call_count, 2)
        sleep.assert_called_once_with(5)

    def test_redirect_to_different_profile_is_rejected(self):
        client = Mock()
        client.get.return_value = response(url='https://scholar.google.com/citations?user=other')
        with self.assertRaises(ScholarError):
            fetch_profile('test', client)

    def test_invalid_id_is_rejected_before_request(self):
        client = Mock()
        with self.assertRaises(ScholarError):
            fetch_profile('https://example.com/', client)
        client.get.assert_not_called()

    def test_output_contract_matches_homepage(self):
        with tempfile.TemporaryDirectory() as directory:
            data = dict(parse_profile(profile(), 'test'), updated='2026-09-24T00:00:00+00:00')
            write_results(data, Path(directory))
            saved = json.loads((Path(directory)/'gs_data.json').read_text())
            self.assertEqual(saved, data)
            badge = json.loads((Path(directory)/'gs_data_shieldsio.json').read_text())
            self.assertEqual(badge['message'], '62')

    def test_failed_run_preserves_previous_file_and_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'gs_data.json'
            old = '{"citedby":60,"hindex":4,"updated":"2026-09-22"}'
            path.write_text(old)
            with patch.dict('os.environ', {'GOOGLE_SCHOLAR_ID': 'test'}, clear=True), \
                 patch('sys.argv', ['main.py', '--output-dir', directory]), \
                 patch('main.fetch_profile', side_effect=ScholarError('blocked')):
                self.assertEqual(main(), 1)
            self.assertEqual(path.read_text(), old)

    def test_serpapi_parser_handles_dynamic_since_year(self):
        data = parse_serpapi_profile(serpapi_payload(citations=(128, 125), h_index=(6, 5), i10_index=(3, 2), year='2022'), 'test')
        self.assertEqual(data['name'], 'Xinhai Chang')
        self.assertEqual((data['citedby'], data['citedby5y']), (128, 125))
        self.assertEqual((data['hindex'], data['hindex5y']), (6, 5))
        self.assertEqual((data['i10index'], data['i10index5y']), (3, 2))
        self.assertEqual(data['source'], 'serpapi-google-scholar')

    def test_serpapi_parser_rejects_errors_and_incomplete_payloads(self):
        bad_payloads = [
            {"error": "Invalid API key"},
            {"author": {"name": ""}, "cited_by": {"table": []}},
            {"author": {"name": "Xinhai Chang"}, "cited_by": {"table": [{"citations": {"all": 10}}]}},
            serpapi_payload(citations=('bad', 10)),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(ScholarError):
                parse_serpapi_profile(payload, 'test')

    def test_serpapi_fetch_uses_expected_params_and_fails_fast_on_401_429(self):
        client = Mock()
        client.get.return_value = json_response()
        data = fetch_profile_serpapi('NVxBzq4AAAAJ', 'secret-key', client)
        self.assertEqual(client.get.call_count, 1)
        self.assertEqual(client.get.call_args.kwargs['params']['engine'], 'google_scholar_author')
        self.assertEqual(client.get.call_args.kwargs['params']['author_id'], 'NVxBzq4AAAAJ')
        self.assertEqual(data['citedby'], 120)
        self.assertIn('updated', data)

        for code in (401, 429):
            bad_client = Mock()
            bad_client.get.return_value = json_response(status=code)
            with self.assertRaisesRegex(ScholarError, str(code)):
                fetch_profile_serpapi('NVxBzq4AAAAJ', 'secret-key', bad_client)
            self.assertEqual(bad_client.get.call_count, 1)

    def test_main_prefers_serpapi_when_api_key_present(self):
        with tempfile.TemporaryDirectory() as directory:
            expected = dict(parse_serpapi_profile(serpapi_payload(), 'test'), updated='2026-12-07T00:00:00+00:00')
            with patch.dict('os.environ', {'GOOGLE_SCHOLAR_ID': 'test', 'SERPAPI_API_KEY': 'k'}, clear=True), \
                 patch('sys.argv', ['main.py', '--output-dir', directory]), \
                 patch('main.fetch_profile_serpapi', return_value=expected) as mock_serp, \
                 patch('main.fetch_profile') as mock_direct:
                self.assertEqual(main(), 0)
            mock_serp.assert_called_once_with('test', 'k')
            mock_direct.assert_not_called()
            saved = json.loads((Path(directory)/'gs_data.json').read_text())
            self.assertEqual(saved['citedby'], 120)

    def test_manual_mode_writes_validated_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict('os.environ', {'GOOGLE_SCHOLAR_ID': 'test'}, clear=True), \
                 patch('sys.argv', ['main.py', '--output-dir', directory, '--manual',
                                    '--citedby', '105', '--hindex', '6', '--i10index', '2']):
                self.assertEqual(main(), 0)
            saved = json.loads((Path(directory)/'gs_data.json').read_text())
            self.assertEqual((saved['citedby'], saved['hindex'], saved['i10index']), (105, 6, 2))
            self.assertEqual(saved['source'], 'google-scholar-manual')
            self.assertIn('updated', saved)

        with self.assertRaises(ScholarError):
            build_manual_profile('test', citedby='-1', hindex='5')


if __name__ == '__main__':
    unittest.main()
