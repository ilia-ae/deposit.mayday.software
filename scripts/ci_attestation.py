#!/usr/bin/env python3
"""Verify signed local-CI evidence as Git data; never execute the tested source."""
import argparse
import base64
import datetime as dt
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

CHECK = 'local-ci/verified'
PRINCIPAL = 'site-local-ci'
POLICY = '.ci/local-ci.json'
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
STEP = re.compile(r'[a-z][a-z0-9-]{0,63}')
MAX_BLOB = 2 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(value):
    require(isinstance(value, str) and SHA.fullmatch(value), 'Expected a full Git SHA')
    return value


def digest(content):
    return hashlib.sha256(content).hexdigest()


def object_sha(kind, content):
    return hashlib.sha1(kind.encode() + b' ' + str(len(content)).encode() + b'\0' + content,
                        usedforsecurity=False).hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + '\n').encode()


def load_json(raw):
    require(len(raw) <= MAX_BLOB, 'JSON exceeds the size limit')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda _: require(False, 'Non-finite JSON number'))


def safe_path(value):
    require(isinstance(value, str) and value and len(value) <= 512
            and not any(ord(c) < 32 for c in value) and '\\' not in value,
            'Invalid evidence path')
    path = PurePosixPath(value)
    require(not path.is_absolute() and all(p not in {'.', '..', ''} for p in value.split('/')),
            'Unsafe evidence path')
    return value


def validate_policy(raw, repository, pinned_hash):
    require(DIGEST.fullmatch(pinned_hash or '') and digest(raw) == pinned_hash,
            'Policy differs from the independently pinned policy')
    policy = load_json(raw)
    require(isinstance(policy, dict) and set(policy) == {'schema', 'repository', 'steps', 'artifacts'}
            and policy['schema'] == 1 and policy['repository'] == repository, 'Wrong local CI policy')
    steps = policy['steps']
    require(isinstance(steps, list) and 0 < len(steps) <= 32, 'No mandatory checks or too many checks')
    seen = set()
    for step in steps:
        require(isinstance(step, dict) and set(step) == {'id', 'cwd', 'command', 'timeout'},
                'Invalid policy step')
        require(isinstance(step['id'], str) and STEP.fullmatch(step['id']) and step['id'] not in seen,
                'Duplicate or invalid check ID')
        seen.add(step['id'])
        if step['cwd'] != '.':
            safe_path(step['cwd'])
        require(isinstance(step['command'], list) and step['command']
                and all(isinstance(arg, str) and arg and '\0' not in arg for arg in step['command']),
                'Invalid check command')
        require(type(step['timeout']) is int and 1 <= step['timeout'] <= 3600, 'Invalid check timeout')
    require(isinstance(policy['artifacts'], list) and policy['artifacts'], 'No mandatory build artifacts')
    for path in policy['artifacts']:
        safe_path(path)
    return policy


def validate_report(report, source, policy_raw, read, repository, pinned_hash, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    policy = validate_policy(policy_raw, repository, pinned_hash)
    required = {'schema', 'repository', 'source', 'tree', 'policy_sha256', 'clean',
                'started_at', 'finished_at', 'host', 'tools', 'steps', 'artifacts_sha256'}
    require(isinstance(report, dict) and set(report) == required and report['schema'] == 1,
            'Wrong evidence schema or fields')
    require(report['repository'] == repository and report['source'] == source['sha']
            and report['tree'] == source['tree']['sha'], 'Evidence belongs to another source or repository')
    require(report['clean'] is True and report['policy_sha256'] == digest(policy_raw),
            'Dirty source or changed check policy')
    started, finished = (dt.datetime.fromisoformat(report[key]) for key in ['started_at', 'finished_at'])
    require(started.tzinfo is not None and finished.tzinfo is not None
            and started <= finished <= now + dt.timedelta(minutes=5)
            and now - finished <= dt.timedelta(hours=48)
            and finished - started <= dt.timedelta(hours=12), 'Stale or invalid evidence timestamps')
    require(isinstance(report['host'], dict) and isinstance(report['tools'], dict)
            and report['host'].get('system') and report['host'].get('machine')
            and all(isinstance(v, str) and len(v) <= 512 for v in report['tools'].values()),
            'Missing or invalid local environment information')
    steps = report['steps']
    require(isinstance(steps, list) and len(steps) == len(policy['steps']), 'Missing or extra check results')
    for step, expected in zip(steps, policy['steps']):
        require(isinstance(step, dict) and set(step) == {'id', 'cwd', 'command', 'status', 'returncode',
                'duration_ms', 'log_sha256', 'log_bytes'}, 'Malformed check result')
        require(all(step[k] == expected[k] for k in ['id', 'cwd', 'command']),
                'Missing, duplicate, reordered or substituted check')
        require(step['status'] == 'passed' and type(step['returncode']) is int and step['returncode'] == 0,
                'A mandatory local check did not pass')
        require(type(step['duration_ms']) is int and 0 <= step['duration_ms'] <= expected['timeout'] * 1000 + 1000,
                'Invalid check duration')
        content = read('logs/' + step['id'] + '.log')
        require(type(step['log_bytes']) is int and len(content) == step['log_bytes']
                and len(content) <= MAX_BLOB and digest(content) == step['log_sha256'], 'Missing or altered check log')
    raw = read('artifacts.json')
    require(digest(raw) == report['artifacts_sha256'], 'Altered artifact manifest')
    artifacts = load_json(raw)
    require(isinstance(artifacts, list) and 0 < len(artifacts) <= 20000, 'No build artifacts')
    paths = []
    for item in artifacts:
        require(isinstance(item, dict) and set(item) == {'path', 'bytes', 'sha256'}, 'Invalid artifact entry')
        paths.append(safe_path(item['path']))
        require(type(item['bytes']) is int and item['bytes'] >= 0
                and isinstance(item['sha256'], str) and DIGEST.fullmatch(item['sha256']), 'Invalid artifact digest')
    require(paths == sorted(set(paths)), 'Duplicate or unordered artifacts')
    for prefix in policy['artifacts']:
        require(any(path.startswith(prefix + '/') for path in paths), 'Missing required artifact group')
    return report


class API:
    """One authenticated connection; credentials are never printed or passed in argv."""
    def __init__(self, repository, token=None):
        require(re.fullmatch(r'ilia-ae/[A-Za-z0-9_.-]+', repository), 'Unexpected repository')
        self.repository = repository
        if token is None:
            token = os.environ.get('GH_TOKEN')
        if not token:
            token = subprocess.check_output(['gh', 'auth', 'token'], text=True).strip()
        self.connection = http.client.HTTPSConnection('api.github.com', timeout=45)
        self.headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json',
                        'User-Agent': 'signed-local-ci-verifier'}

    def __call__(self, path, data=None, method=None):
        method = method or ('POST' if data is not None else 'GET')
        self.connection.request(method, '/repos/' + self.repository + '/' + path,
                                body=None if data is None else json.dumps(data), headers=self.headers)
        response = self.connection.getresponse()
        raw = response.read(12 * 1024 * 1024 + 1)
        require(len(raw) <= 12 * 1024 * 1024, 'GitHub response exceeds size limit')
        if response.status not in {200, 201, 202, 204}:
            raise RuntimeError('GitHub API HTTP ' + str(response.status) + ' at ' + path.split('?')[0])
        return json.loads(raw) if raw else None

    def close(self):
        self.connection.close()


def decode_blob(blob, expected_sha):
    require(blob.get('sha') == expected_sha and blob.get('encoding') == 'base64', 'Unexpected Git blob')
    content = base64.b64decode(''.join(blob['content'].split()), validate=True)
    require(len(content) <= MAX_BLOB and object_sha('blob', content) == expected_sha, 'Git blob hash mismatch')
    return content


def verify_commit(commit, allowed_signers):
    verification = commit['verification']
    require(verification.get('verified') is True and verification.get('reason') == 'valid',
            'GitHub did not verify the commit signature')
    signature = verification.get('signature') or ''
    require(len(signature) < 16384 and re.fullmatch(
        r'-----BEGIN SSH SIGNATURE-----\n[A-Za-z0-9+/=\n]+-----END SSH SIGNATURE-----\n?', signature),
        'Invalid SSH commit signature')
    payload = verification.get('payload') or ''
    headers = payload.split('\n\n', 1)[0].splitlines()
    require([x for x in headers if x.startswith('tree ')] == ['tree ' + commit['tree']['sha']]
            and [x for x in headers if x.startswith('parent ')] == ['parent ' + p['sha'] for p in commit['parents']],
            'Signature payload does not bind the returned Git objects')
    require(allowed_signers.strip(), 'No independently configured allowed signer')
    with tempfile.TemporaryDirectory(prefix='site-ci-verify-') as folder:
        path = Path(folder)
        (path / 'allowed').write_text(allowed_signers + '\n')
        (path / 'signature').write_text(signature)
        result = subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', str(path / 'allowed'),
            '-I', PRINCIPAL, '-n', 'git', '-s', str(path / 'signature')], input=payload.encode(), capture_output=True)
        require(result.returncode == 0, 'Commit was not signed by the pinned local CI key')


def verify_remote(source_sha, evidence_sha, repository, allowed_signers, pinned_hash, request):
    sha(source_sha); sha(evidence_sha)
    commit = request('git/commits/' + evidence_sha)
    require(commit['sha'] == evidence_sha and [p['sha'] for p in commit['parents']] == [source_sha],
            'Evidence commit has the wrong source parent')
    verify_commit(commit, allowed_signers)
    source = request('git/commits/' + source_sha)
    require(source['sha'] == source_sha, 'Unexpected source commit')
    verify_commit(source, allowed_signers)
    comparison = request('compare/main...' + source_sha)
    require(comparison.get('status') in {'ahead', 'identical'}, 'Source is stale or diverges from production main')
    tree = request('git/trees/' + commit['tree']['sha'] + '?recursive=1')
    require(tree['sha'] == commit['tree']['sha'] and not tree.get('truncated'), 'Invalid evidence tree')
    rows = tree['tree']
    require(len(rows) <= 40 and all(row['type'] == 'tree' or
            (row['type'] == 'blob' and row['mode'] == '100644') for row in rows), 'Unexpected evidence object')
    blobs = {row['path']: row for row in rows if row['type'] == 'blob'}
    cache = {}
    def read(path):
        if path not in cache:
            row = blobs.get(path)
            require(row is not None and row.get('size', MAX_BLOB + 1) <= MAX_BLOB, 'Missing or oversized evidence file')
            cache[path] = decode_blob(request('git/blobs/' + row['sha']), row['sha'])
        return cache[path]
    policy_row = request('contents/' + POLICY + '?ref=' + source_sha)
    policy = decode_blob(policy_row, policy_row['sha'])
    report = load_json(read('report.json'))
    validate_report(report, source, policy, read, repository, pinned_hash)
    expected = {'report.json', 'artifacts.json'} | {'logs/' + step['id'] + '.log' for step in report['steps']}
    require(set(blobs) == expected and {r['path'] for r in rows if r['type'] == 'tree'} == {'logs'},
            'Unexpected files in the signed report tree')
    return report


def publish_result(request, source, evidence, passed, message):
    repository = os.environ['GITHUB_REPOSITORY']
    run_id = os.environ['GITHUB_RUN_ID']
    url = 'https://github.com/' + repository + '/actions/runs/' + run_id
    return request('check-runs', {'name': CHECK, 'head_sha': source, 'external_id': evidence,
        'status': 'completed', 'conclusion': 'success' if passed else 'failure', 'details_url': url,
        'output': {'title': 'Signed local CI verified' if passed else 'Local CI evidence rejected',
                   'summary': message + '\n\nEvidence commit: ' + evidence + '\nWorkflow run: ' + run_id}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True)
    parser.add_argument('--evidence', required=True)
    args = parser.parse_args()
    sha(args.source); sha(args.evidence)
    repository = os.environ['GITHUB_REPOSITORY']
    request = API(repository)
    try:
        passed = False
        try:
            report = verify_remote(args.source, args.evidence, repository,
                os.environ.get('LOCAL_CI_ALLOWED_SIGNERS', ''), os.environ.get('LOCAL_CI_POLICY_SHA256', ''), request)
            passed = True
            message = (str(len(report['steps'])) + ' mandatory checks passed locally; source ' + args.source
                       + ', tree ' + report['tree'] + '. Every log and the artifact manifest match the signed Git tree.')
        except Exception as error:
            message = type(error).__name__ + ': ' + str(error)[:600]
        publish_result(request, args.source, args.evidence, passed, message)
        print(message)
        return 0 if passed else 1
    finally:
        request.close()


if __name__ == '__main__':
    sys.exit(main())
