"""Missing Windows root certificates are repaired before installer downloads."""
import contextlib
import io
import ssl
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import windows_certificates as certificates

URL = 'https://files.pythonhosted.org/packages/a.whl'


def certificate_error():
    error = ssl.SSLCertVerificationError('certificate verify failed')
    error.verify_message = 'unable to get local issuer certificate'
    return error


class Prepare(unittest.TestCase):
    def prepare(self, results, answer=''):
        self.output, results = io.StringIO(), iter(results)
        with mock.patch.object(certificates, 'rejected', side_effect=lambda url: next(results)), \
                mock.patch.object(certificates, 'ask_windows', return_value=answer) as ask, \
                contextlib.redirect_stdout(self.output):
            failed = certificates.prepare([URL, URL + '2', None, 'http://example.com/a'])
        return failed, ask

    def test_trusted_host_does_not_start_windows_check(self):
        failed, ask = self.prepare([None])
        self.assertEqual(failed, [])
        ask.assert_not_called()

    def test_missing_root_is_repaired_once_per_host(self):
        failed, ask = self.prepare([certificate_error(), None])
        self.assertEqual(failed, [])
        ask.assert_called_once_with(URL)

    def test_still_rejected_host_is_explained(self):
        failed, _ = self.prepare([certificate_error(), certificate_error()], 'trust failure')
        self.assertEqual(failed, ['files.pythonhosted.org'])
        self.assertIn('trust failure', self.output.getvalue())


class Rejected(unittest.TestCase):
    def check(self, error):
        with mock.patch('urllib.request.urlopen', side_effect=error):
            return certificates.rejected(URL)

    def test_only_certificate_errors_count(self):
        error = certificate_error()
        self.assertIs(self.check(urllib.error.URLError(error)), error)
        self.assertIsNone(self.check(urllib.error.URLError(OSError('offline'))))
        self.assertIsNone(self.check(urllib.error.HTTPError(URL, 404, 'x', {}, io.BytesIO())))
        self.assertIsNone(self.check(TimeoutError()))


if __name__ == '__main__':
    unittest.main()
