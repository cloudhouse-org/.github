#!/usr/bin/env python3
"""Confirm that a pull request author is a member of the owning organization.

This runs only on the trusted review runner. Outside collaborators are not
organization members, so they are denied. Any condition that cannot be
verified denies the review as well.
"""
import base64
import grp
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

API = 'https://api.github.com'
CREDENTIAL_DIR = '/etc/cloudhouse-review'
CREDENTIAL_PATH = '/etc/cloudhouse-review/membership-credential'
CREDENTIAL_GROUP = 'cloudhouse-review'
ACCOUNT = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$')
TOKEN = re.compile(r'^[A-Za-z0-9_.\-]{20,}$')
APP_ID = re.compile(r'^[0-9]{1,20}$')


class Denied(Exception):
    """The author is verifiably not an organization member."""


class Unavailable(Exception):
    """Membership could not be verified, so the review must not run."""


def _group_name(gid):
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError as exc:
        raise Unavailable(f'unknown credential group {gid}') from exc


def _check_credential_paths(directory, path):
    try:
        dir_st = os.lstat(directory)
        file_st = os.lstat(path)
    except OSError as exc:
        raise Unavailable(f'membership credential is not installed: {exc}') from exc
    if stat.S_ISLNK(dir_st.st_mode) or stat.S_ISLNK(file_st.st_mode):
        raise Unavailable('membership credential path is a symbolic link')
    if not stat.S_ISDIR(dir_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
        raise Unavailable('membership credential path has an unexpected type')
    if dir_st.st_uid != 0 or file_st.st_uid != 0:
        raise Unavailable('membership credential must be owned by root')
    if _group_name(dir_st.st_gid) != CREDENTIAL_GROUP or _group_name(file_st.st_gid) != CREDENTIAL_GROUP:
        raise Unavailable(f'membership credential must belong to the {CREDENTIAL_GROUP} group')
    if stat.S_IMODE(dir_st.st_mode) != 0o750 or stat.S_IMODE(file_st.st_mode) != 0o640:
        raise Unavailable('membership credential permissions must be 0750 on the directory and 0640 on the file')


def _read_credential(path=CREDENTIAL_PATH):
    _check_credential_paths(os.path.dirname(path) or CREDENTIAL_DIR, path)
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            text = handle.read()
    except OSError as exc:
        raise Unavailable(f'membership credential is not readable: {exc}') from exc
    if not text.strip():
        raise Unavailable('membership credential is empty')
    return text


def _parse_credential(text):
    values, key, in_key = {}, [], False
    for line in text.splitlines():
        if line.startswith('-----BEGIN'):
            in_key = True
        if in_key:
            key.append(line)
            if line.startswith('-----END'):
                in_key = False
            continue
        if line.startswith('#') or '=' not in line:
            continue
        name, _, value = line.partition('=')
        values[name.strip()] = value.strip()
    return values, '\n'.join(key)


def _call(method, path, token, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(API + path, data=data, method=method, headers={
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'Content-Type': 'application/json',
        'User-Agent': 'cloudhouse-ocr-membership',
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unavailable(f'GitHub API is unreachable: {exc}') from exc


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _app_jwt(app_id, private_key):
    issued = int(time.time())
    header = _b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    payload = _b64(json.dumps({'iat': issued - 60, 'exp': issued + 540, 'iss': app_id},
                               separators=(',', ':')).encode())
    signing_input = f'{header}.{payload}'.encode()
    handle = tempfile.NamedTemporaryFile('w', suffix='.pem', delete=False)
    try:
        handle.write(private_key if private_key.endswith('\n') else private_key + '\n')
        handle.close()
        os.chmod(handle.name, 0o600)
        signature = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', handle.name],
                                   input=signing_input, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise Unavailable(f'could not sign the application token: {exc}') from exc
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    return f'{header}.{payload}.{_b64(signature)}'


def _installation_token(app_id, private_key, org):
    jwt = _app_jwt(app_id, private_key)
    status, body = _call('GET', f'/orgs/{org}/installations?per_page=100', jwt)
    if status != 200:
        raise Unavailable(f'cannot list organization installations (HTTP {status})')
    try:
        installations = json.loads(body)
    except ValueError as exc:
        raise Unavailable('installation list response is not valid JSON') from exc
    matches = [item for item in installations
               if (item.get('account') or {}).get('login', '').lower() == org.lower()]
    if len(matches) != 1:
        raise Unavailable('the application is not installed exactly once on the organization')
    status, body = _call('POST', f'/app/installations/{matches[0]["id"]}/access_tokens', jwt,
                         {'permissions': {'members': 'read'}})
    if status != 201:
        raise Unavailable(f'cannot mint a members-only installation token (HTTP {status})')
    try:
        return json.loads(body)['token']
    except (ValueError, KeyError, TypeError) as exc:
        raise Unavailable('installation token response is not usable') from exc


def load_token(org, path=CREDENTIAL_PATH):
    values, private_key = _parse_credential(_read_credential(path))
    token, app_id = values.get('token'), values.get('app_id')
    if token and (app_id or private_key):
        raise Unavailable('membership credential mixes a token with application settings')
    if token:
        if not TOKEN.fullmatch(token):
            raise Unavailable('membership credential token is malformed')
        return token
    if app_id and private_key:
        if not APP_ID.fullmatch(app_id):
            raise Unavailable('membership credential application id is malformed')
        return _installation_token(app_id, private_key, org)
    raise Unavailable('membership credential has neither a token nor an application id with a private key')


def verify_member(org, login, path=CREDENTIAL_PATH):
    if not isinstance(login, str) or not ACCOUNT.fullmatch(login):
        raise Denied('the pull request author is not a valid account name')
    token = load_token(org, path)
    status, _ = _call('GET', f'/orgs/{org}/members?per_page=1', token)
    if status != 200:
        raise Unavailable(f'the credential cannot read organization members (HTTP {status})')
    status, _ = _call('GET', f'/orgs/{org}/members/{login}', token)
    if status == 204:
        return
    if status == 404:
        raise Denied(f'{login} is not a member of {org}')
    raise Unavailable(f'membership lookup returned HTTP {status}')


def _report(eligible, reason):
    summary = f'OCR membership: eligible={eligible} reason={reason}'
    print(summary)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(f'eligible={eligible}\nreason={reason}\n')
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write(f'{summary}\n')


def main():
    repository = os.environ.get('OCR_REPOSITORY', '')
    author = os.environ.get('OCR_AUTHOR', '')
    org = repository.split('/')[0] if '/' in repository else ''
    if not ACCOUNT.fullmatch(org):
        print(f'invalid repository owner: {repository!r}', file=sys.stderr)
        return 2
    try:
        verify_member(org, author)
    except Denied as exc:
        _report('false', f'author_not_organization_member: {exc}')
        return 0
    except Unavailable as exc:
        _report('false', f'membership_unverifiable: {exc}')
        print(f'OCR membership verification failed: {exc}', file=sys.stderr)
        return 1
    _report('true', 'eligible')
    return 0


if __name__ == '__main__':
    sys.exit(main())
