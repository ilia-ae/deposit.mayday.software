#!/usr/bin/env python3
"""Run site checks locally, sign their immutable evidence, verify, then publish main."""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import ci_attestation as V


def git(*args, data=None, env=None):
    result = subprocess.run(['git', '-C', str(ROOT), *args], input=data, capture_output=True, env=env)
    if result.returncode:
        raise RuntimeError('Git operation failed: ' + args[0] + ' (exit ' + str(result.returncode) + ')')
    return result.stdout


def clean():
    return not git('status', '--porcelain', '--untracked-files=normal').strip()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_bytes(V.json_bytes(value))
    temp.replace(path)


def source():
    value = git('rev-parse', 'HEAD').decode().strip()
    return {'sha': value, 'tree': {'sha': git('rev-parse', value + '^{tree}').decode().strip()}}


def policy():
    raw = (ROOT / V.POLICY).read_bytes()
    document = V.load_json(raw)
    return V.validate_policy(raw, document['repository'], V.digest(raw)), raw


def allowed():
    return (ROOT / '.ci/allowed_signers').read_text()


def verify_git_signature(commit):
    with tempfile.TemporaryDirectory(prefix='site-ci-trust-') as directory:
        path = Path(directory) / 'allowed'
        path.write_text(allowed())
        # Verification only: explicitly use OpenSSH, never a hardware-signing helper.
        git('-c', 'gpg.ssh.program=ssh-keygen', '-c', 'gpg.ssh.allowedSignersFile=' + str(path),
            'verify-commit', commit)


def local_validate(folder, expected_source=None):
    report = V.load_json((folder / 'report.json').read_bytes())
    actual = source()
    V.require(actual['sha'] == (expected_source or report['source']) and clean(), 'Source changed or became dirty')
    document, raw = policy()
    return V.validate_report(report, actual, raw, lambda path: (folder / path).read_bytes(),
                             document['repository'], V.digest(raw))


def run(folder):
    V.require(os.environ.get('GITHUB_ACTIONS') != 'true', 'Project checks are local only; never run them in Actions')
    V.require(clean(), 'Commit all intended source changes before local CI')
    actual = source()
    verify_git_signature(actual['sha'])
    document, raw = policy()
    folder.mkdir(parents=True, exist_ok=False)
    # Reports are private local files until explicitly signed and published.
    folder.chmod(0o700)
    tools = {}
    for name, command in [('node', ['node', '--version']), ('npm', ['npm', '--version']),
                          ('git', ['git', '--version']), ('python', [sys.executable, '--version'])]:
        tools[name] = subprocess.check_output(command, text=True).strip()
    report = {'schema': 1, 'repository': document['repository'], 'source': actual['sha'],
        'tree': actual['tree']['sha'], 'policy_sha256': V.digest(raw), 'clean': True,
        'started_at': dt.datetime.now(dt.timezone.utc).isoformat(), 'finished_at': None,
        'host': {'system': platform.system(), 'release': platform.release(), 'machine': platform.machine()},
        'tools': tools, 'steps': [], 'artifacts_sha256': None}
    failed = False
    try:
        for step in document['steps']:
            log = folder / ('logs/' + step['id'] + '.log')
            log.parent.mkdir(exist_ok=True)
            print('LOCAL ' + document['repository'] + ': ' + step['id'], flush=True)
            start = time.monotonic()
            code, status = None, 'error'
            with log.open('wb') as output:
                process = subprocess.Popen(step['command'], cwd=ROOT / step['cwd'], stdout=output,
                    stderr=subprocess.STDOUT, start_new_session=True,
                    env={**os.environ, 'CI': 'true', 'WRANGLER_SEND_METRICS': 'false'})
                try:
                    code = process.wait(timeout=step['timeout'])
                    status = 'passed' if code == 0 else 'failed'
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    os.killpg(process.pid, signal.SIGTERM)
                    try: process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL); process.wait()
                    status = 'timeout'
            content = log.read_bytes()
            report['steps'].append({key: step[key] for key in ['id', 'cwd', 'command']} | {
                'status': status, 'returncode': code, 'duration_ms': round((time.monotonic() - start) * 1000),
                'log_sha256': V.digest(content), 'log_bytes': len(content)})
            save(folder / 'report.json', report)
            print('  ' + status + ' (' + str(round(time.monotonic() - start, 1)) + ' s)', flush=True)
            if status != 'passed':
                failed = True
                break
        artifacts = []
        if not failed:
            for prefix in document['artifacts']:
                base = ROOT / prefix
                V.require(base.is_dir(), 'Required build output is missing: ' + prefix)
                for path in sorted(base.rglob('*')):
                    V.require(not path.is_symlink(), 'Build output contains a symlink')
                    if path.is_file():
                        content = path.read_bytes()
                        artifacts.append({'path': path.relative_to(ROOT).as_posix(),
                                          'bytes': len(content), 'sha256': V.digest(content)})
            artifacts.sort(key=lambda row: row['path'])
            raw_artifacts = V.json_bytes(artifacts)
            (folder / 'artifacts.json').write_bytes(raw_artifacts)
            report['artifacts_sha256'] = V.digest(raw_artifacts)
    finally:
        report['finished_at'] = dt.datetime.now(dt.timezone.utc).isoformat()
        report['clean'] = clean() and source() == actual
        save(folder / 'report.json', report)
    V.require(not failed, 'Local CI failed; inspect its private logs. No successful evidence was signed.')
    local_validate(folder)
    print('All mandatory local checks passed for ' + actual['sha'], flush=True)


def sign(folder):
    report = local_validate(folder)
    verify_git_signature(report['source'])
    files = {'report.json': (folder / 'report.json').read_bytes(),
             'artifacts.json': (folder / 'artifacts.json').read_bytes()}
    for step in report['steps']:
        path = 'logs/' + step['id'] + '.log'
        files[path] = (folder / path).read_bytes()
    with tempfile.TemporaryDirectory(prefix='site-ci-index-') as directory:
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(directory) / 'index')}
        entries = []
        for path, content in sorted(files.items()):
            V.require(len(content) <= V.MAX_BLOB, 'Evidence file exceeds size limit')
            blob = git('hash-object', '-w', '--stdin', data=content).decode().strip()
            entries.append('100644 ' + blob + '\t' + path + '\n')
        git('update-index', '--index-info', data=''.join(entries).encode(), env=env)
        tree = git('write-tree', env=env).decode().strip()
        sign_env = {**os.environ, 'YK_SIGN_NOTE': 'Подпись отчёта локальных проверок сайта '
                    + report['repository'] + ' для ' + report['source'][:12]}
        evidence = git('commit-tree', '-S', tree, '-p', report['source'],
                       data=('Local CI evidence for ' + report['source'] + '\n').encode(), env=sign_env).decode().strip()
    verify_git_signature(evidence)
    save(folder / 'certificate.json', {'source': report['source'], 'evidence': evidence})
    print('Signed evidence ' + evidence, flush=True)
    return evidence


def push_ref(value, destination):
    # GitHub HTTPS avoids additional SSH/card-authentication sessions.
    git('-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential',
        'push', 'origin', value + ':' + destination)


def publish(folder, promote=True):
    report = local_validate(folder)
    certificate = V.load_json((folder / 'certificate.json').read_bytes())
    V.require(certificate['source'] == report['source'], 'Certificate belongs to another source')
    verify_git_signature(certificate['evidence'])
    push_ref(certificate['evidence'], 'refs/heads/ci-evidence/' + certificate['evidence'])
    from ci_verifier_runner import verify
    verify(report['repository'], report['source'], certificate['evidence'], folder)
    if promote:
        local_validate(folder)
        push_ref(report['source'], 'refs/heads/main')
        print('Published verified main; native Cloudflare will build and deploy it.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['run', 'sign', 'publish', 'verify'])
    parser.add_argument('--report-dir', required=True, type=Path)
    parser.add_argument('--verify-only', action='store_true', help='Publish evidence and verify without changing main')
    args = parser.parse_args()
    folder = args.report_dir.resolve()
    # Allow .git storage or a separate private output directory, never tracked site content.
    git_dir = Path(git('rev-parse', '--absolute-git-dir').decode().strip())
    V.require(ROOT not in folder.parents or git_dir == folder or git_dir in folder.parents,
              'Keep evidence outside the source tree or under its .git directory')
    if args.command == 'run': run(folder)
    elif args.command == 'sign': sign(folder)
    elif args.command == 'publish': publish(folder, not args.verify_only)
    else: local_validate(folder); print('Local report data and log hashes verified')


if __name__ == '__main__':
    try: main()
    except Exception as error:
        print('Local CI stopped: ' + str(error), file=sys.stderr)
        sys.exit(1)
