#!/usr/bin/env python3
"""One local, isolated, one-job Actions verifier; no hosted minutes or project code."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from ci_attestation import API, CHECK, require, sha

IMAGE = 'local-ci-signature-verifier:2.338.2'


def matches_result(check, workflow, evidence):
    # GitHub rewrites details_url for checks created by the Actions application.
    # Bind the result to the exact run ID in its verifier-written summary instead.
    summary = check.get('output', {}).get('summary') or ''
    return (check.get('external_id') == evidence
        and check.get('app', {}).get('slug') == 'github-actions'
        and check.get('status') == 'completed'
        and re.search(r'^Workflow run: ' + str(workflow['id']) + r'$', summary, re.MULTILINE) is not None)


def verify(repository, source, evidence, output):
    sha(source); sha(evidence)
    require(os.environ.get('GITHUB_ACTIONS') != 'true', 'Start the verifier from the local publisher only')
    output = Path(output)
    attempt = uuid.uuid4().hex
    name = 'site-ci-verify-' + attempt
    title = 'Signed local CI ' + evidence + ' / ' + attempt
    require(subprocess.run(['docker', 'image', 'inspect', IMAGE], capture_output=True).returncode == 0,
            'Prepare the local verifier image: docker build -t ' + IMAGE + ' -f .ci/Dockerfile.verifier .')
    api = API(repository)
    process = None
    dispatched = False
    result = None
    try:
        registration = api('actions/runners/registration-token', method='POST')['token']
        configure = ('cp -R /opt/actions/. /runner/ && read -r ACTIONS_RUNNER_INPUT_TOKEN && export ACTIONS_RUNNER_INPUT_TOKEN && '
            './config.sh --unattended --ephemeral --url https://github.com/' + repository +
            ' --name ' + name + ' --labels site-ci-verifier,attempt-' + attempt +
            ' --work /work --disableupdate && unset ACTIONS_RUNNER_INPUT_TOKEN && exec ./run.sh')
        argv = ['docker', 'run', '-i', '--name', name, '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--read-only', '--pids-limit', '256', '--memory', '3g',
            '--tmpfs', '/tmp:uid=1001,gid=1001', '--tmpfs', '/home/runner:uid=1001,gid=1001',
            '--tmpfs', '/runner:exec,uid=1001,gid=1001,size=1073741824',
            '--tmpfs', '/work:uid=1001,gid=1001,size=1073741824', IMAGE, '/bin/sh', '-c', configure]
        with (output / 'github-verifier.log').open('wb') as log:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
            # Registration credential crosses stdin only. No host paths, Docker socket,
            # signing key, production credential or project checkout enters the container.
            process.stdin.write((registration + '\n').encode()); process.stdin.close()
            del registration
            dispatched = True
            api('actions/workflows/local-ci-verify.yml/dispatches', {
                'ref': 'main', 'inputs': {'source_sha': source, 'evidence_sha': evidence, 'attempt_id': attempt}})
            deadline = time.monotonic() + 420
            while time.monotonic() < deadline:
                runs = api('actions/workflows/local-ci-verify.yml/runs?event=workflow_dispatch&per_page=50')['workflow_runs']
                own = [run for run in runs if run.get('display_title') == title]
                if own and own[0]['status'] == 'completed':
                    workflow = own[0]
                    checks = api('commits/' + source + '/check-runs?check_name=local-ci%2Fverified&filter=all')['check_runs']
                    match = [check for check in checks if matches_result(check, workflow, evidence)]
                    require(workflow['conclusion'] == 'success' and len(match) == 1
                            and match[0]['conclusion'] == 'success', 'GitHub rejected the signed local CI evidence')
                    result = {'repository': repository, 'source': source, 'evidence': evidence,
                        'check_url': match[0]['html_url'], 'workflow_run_id': workflow['id'],
                        'workflow_url': workflow['html_url'], 'conclusion': 'success',
                        'verified_at': dt.datetime.now(dt.timezone.utc).isoformat()}
                    (output / 'github-verification.json').write_text(json.dumps(result, indent=2) + '\n')
                    print(json.dumps(result), flush=True)
                    try: process.wait(timeout=30)
                    except subprocess.TimeoutExpired: pass
                    break
                if process.poll() is not None:
                    raise RuntimeError('One-job verifier stopped; inspect the private github-verifier.log')
                time.sleep(5)
            require(result is not None, 'GitHub signature verification timed out; main was not published')
    finally:
        subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if process is not None:
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired: process.terminate(); process.wait(timeout=15)
        try:
            runners = api('actions/runners')['runners']
            for runner in runners:
                if runner['name'] == name:
                    api('actions/runners/' + str(runner['id']), method='DELETE')
            runs = []
            if dispatched:
                rows = api('actions/workflows/local-ci-verify.yml/runs?event=workflow_dispatch&per_page=50')['workflow_runs']
                for row in rows:
                    if row.get('display_title') == title:
                        runs.append(row['id'])
                        if row['status'] != 'completed':
                            api('actions/runs/' + str(row['id']) + '/cancel', method='POST')
            (output / 'github-verifier-cleanup.json').write_text(json.dumps({
                'runner_name': name, 'attempt_id': attempt, 'workflow_runs': runs,
                'cleaned_at': dt.datetime.now(dt.timezone.utc).isoformat()}, indent=2) + '\n')
        finally:
            api.close()
    return result
