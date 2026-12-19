import io
import json
import os
import types
import unittest
from unittest.mock import patch

import membership


def stat_result(mode, uid=0, gid=1234):
    return types.SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid)


class FakeApi:
    """Records calls and replays queued (status, body) pairs."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, path, token, payload=None):
        self.calls.append((method, path, token, payload))
        if not self.responses:
            raise AssertionError(f'unexpected call {method} {path}')
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class MembershipTests(unittest.TestCase):
    def verify(self, responses, login='member-one', org='cloudhouse-org'):
        api = FakeApi(responses)
        with patch.object(membership, '_call', api), \
                patch.object(membership, 'load_token', return_value='credential-token'):
            try:
                membership.verify_member(org, login)
                return None, api
            except (membership.Denied, membership.Unavailable) as exc:
                return exc, api

    def test_member_is_allowed(self):
        error, api = self.verify([(200, b'[]'), (204, b'')])
        self.assertIsNone(error)
        self.assertEqual([call[1] for call in api.calls],
                         ['/orgs/cloudhouse-org/members?per_page=1',
                          '/orgs/cloudhouse-org/members/member-one'])

    def test_non_member_is_denied(self):
        error, _ = self.verify([(200, b'[]'), (404, b'{"message":"Not Found"}')])
        self.assertIsInstance(error, membership.Denied)

    def test_outside_collaborator_is_denied(self):
        # An outside collaborator has repository access but is not an organization
        # member, so the members endpoint answers 404 and the review must not run.
        error, _ = self.verify([(200, b'[]'), (404, b'{"message":"Not Found"}')],
                               login='outside-helper')
        self.assertIsInstance(error, membership.Denied)
        self.assertIn('outside-helper', str(error))

    def test_credential_without_member_visibility_fails_closed(self):
        error, _ = self.verify([(403, b'{"message":"Forbidden"}')])
        self.assertIsInstance(error, membership.Unavailable)

    def test_unexpected_membership_status_fails_closed(self):
        for status in (401, 403, 500, 302):
            error, _ = self.verify([(200, b'[]'), (status, b'')])
            self.assertIsInstance(error, membership.Unavailable, status)

    def test_unreachable_api_fails_closed(self):
        error, _ = self.verify([membership.Unavailable('network down')])
        self.assertIsInstance(error, membership.Unavailable)

    def test_invalid_login_is_denied_without_api_calls(self):
        api = FakeApi([])
        with patch.object(membership, '_call', api), \
                patch.object(membership, 'load_token', return_value='credential-token'):
            for login in ('', 'bad login', 'a' * 40, 'name/../other', None):
                with self.assertRaises(membership.Denied):
                    membership.verify_member('cloudhouse-org', login)
        self.assertEqual(api.calls, [])


class CredentialTests(unittest.TestCase):
    def read(self, text, mode=0o640, dir_mode=0o750, uid=0, link=False):
        stats = {'/etc/cloudhouse-review': stat_result(dir_mode | 0o040000, uid),
                 '/etc/cloudhouse-review/membership-credential': stat_result(mode | 0o100000, uid)}
        if link:
            stats['/etc/cloudhouse-review/membership-credential'] = stat_result(0o120777, uid)
        with patch.object(membership.os, 'lstat', side_effect=lambda path: stats[path]), \
                patch.object(membership, '_group_name', return_value='cloudhouse-review'), \
                patch('builtins.open', return_value=io.StringIO(text)):
            return membership._read_credential()

    def test_token_credential_is_accepted(self):
        self.assertEqual(self.read('token=ghp_examplecredentialvalue12345\n').strip(),
                         'token=ghp_examplecredentialvalue12345')

    def test_application_credential_is_accepted(self):
        text = 'app_id=12345\n-----BEGIN RSA PRIVATE KEY-----\nkey\n-----END RSA PRIVATE KEY-----\n'
        self.assertIn('BEGIN RSA PRIVATE KEY', self.read(text))

    def test_unsafe_paths_fail_closed(self):
        for kwargs in ({'link': True}, {'uid': 1000}, {'mode': 0o644}, {'dir_mode': 0o755}):
            with self.assertRaises(membership.Unavailable, msg=str(kwargs)):
                self.read('token=ghp_examplecredentialvalue12345\n', **kwargs)

    def test_unreadable_credential_fails_closed(self):
        with patch.object(membership.os, 'lstat', side_effect=FileNotFoundError('missing')):
            with self.assertRaises(membership.Unavailable):
                membership._read_credential()

    def test_parsing_rejects_ambiguous_and_malformed_credentials(self):
        cases = [
            'token=ghp_examplecredentialvalue12345\napp_id=1\n',
            'token=short\n',
            'app_id=abc\n-----BEGIN RSA PRIVATE KEY-----\nk\n-----END RSA PRIVATE KEY-----\n',
            'app_id=12345\n',
            '\n',
        ]
        for text in cases:
            with patch.object(membership, '_read_credential', return_value=text):
                with self.assertRaises(membership.Unavailable, msg=text):
                    membership.load_token('cloudhouse-org')


class InstallationTokenTests(unittest.TestCase):
    key = '-----BEGIN RSA PRIVATE KEY-----\nkey\n-----END RSA PRIVATE KEY-----\n'

    def load(self, responses):
        api = FakeApi(responses)
        with patch.object(membership, '_read_credential', return_value='app_id=42\n' + self.key), \
                patch.object(membership, '_app_jwt', return_value='signed-jwt'), \
                patch.object(membership, '_call', api):
            return membership.load_token('cloudhouse-org'), api

    def test_installation_token_is_narrowed_to_members_read(self):
        token, api = self.load([
            (200, json.dumps([{'id': 99, 'account': {'login': 'CloudHouse-Org'}}]).encode()),
            (201, json.dumps({'token': 'ghs_installation'}).encode()),
        ])
        self.assertEqual(token, 'ghs_installation')
        self.assertEqual(api.calls[1][0], 'POST')
        self.assertEqual(api.calls[1][3], {'permissions': {'members': 'read'}})

    def test_missing_or_duplicate_installation_fails_closed(self):
        for body in ([], [{'id': 1, 'account': {'login': 'other'}}],
                     [{'id': 1, 'account': {'login': 'cloudhouse-org'}},
                      {'id': 2, 'account': {'login': 'cloudhouse-org'}}]):
            with self.assertRaises(membership.Unavailable):
                self.load([(200, json.dumps(body).encode())])

    def test_token_request_failure_fails_closed(self):
        with self.assertRaises(membership.Unavailable):
            self.load([
                (200, json.dumps([{'id': 99, 'account': {'login': 'cloudhouse-org'}}]).encode()),
                (422, b'{"message":"members permission is not granted"}'),
            ])


class MainTests(unittest.TestCase):
    def run_main(self, error):
        env = {'OCR_REPOSITORY': 'cloudhouse-org/repo', 'OCR_AUTHOR': 'member-one',
               'GITHUB_OUTPUT': '', 'GITHUB_STEP_SUMMARY': ''}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(membership, 'verify_member', side_effect=error):
            return membership.main()

    def test_member_reports_eligible(self):
        self.assertEqual(self.run_main(None), 0)

    def test_non_member_skips_without_failing(self):
        self.assertEqual(self.run_main(membership.Denied('not a member')), 0)

    def test_unverifiable_membership_fails_the_job(self):
        self.assertEqual(self.run_main(membership.Unavailable('no credential')), 1)

    def test_invalid_repository_is_rejected(self):
        with patch.dict(os.environ, {'OCR_REPOSITORY': 'no-slash', 'OCR_AUTHOR': 'member-one'}, clear=True):
            self.assertEqual(membership.main(), 2)


if __name__ == '__main__':
    unittest.main()
