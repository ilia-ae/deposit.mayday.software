#!/usr/bin/env python3
"""Local regression tests for the evidence trust boundary; never a cloud test job."""
import base64
import copy
import datetime as dt
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('site_ci_verifier', Path(__file__).with_name('ci_attestation.py'))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_verifier_runner import matches_result


class EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix='site-ci-test-keys-')
        cls.key = Path(cls.directory.name) / 'throwaway'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(cls.key)], check=True)
        cls.allowed = V.PRINCIPAL + ' namespaces="git" ' + cls.key.with_suffix('.pub').read_text()

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.repository = 'ilia-ae/example-site'
        self.source_sha, self.evidence_sha = '1' * 40, '2' * 40
        self.policy = {'schema': 1, 'repository': self.repository, 'steps': [
            {'id': 'lint', 'cwd': '.', 'command': ['npm', 'run', 'lint'], 'timeout': 60},
            {'id': 'build', 'cwd': '.', 'command': ['npm', 'run', 'build'], 'timeout': 60}],
            'artifacts': ['dist/browser']}
        self.raw_policy = V.json_bytes(self.policy)
        self.log = b'Checks passed locally.\n'
        self.files = {'logs/lint.log': self.log, 'logs/build.log': self.log,
            'artifacts.json': V.json_bytes([{'path': 'dist/browser/index.html', 'bytes': 10, 'sha256': 'a' * 64}])}
        now = dt.datetime.now(dt.timezone.utc)
        self.report = {'schema': 1, 'repository': self.repository, 'source': self.source_sha,
            'tree': '3' * 40, 'policy_sha256': V.digest(self.raw_policy), 'clean': True,
            'started_at': (now - dt.timedelta(minutes=2)).isoformat(), 'finished_at': now.isoformat(),
            'host': {'system': 'Darwin', 'machine': 'arm64'}, 'tools': {'node': 'v24'},
            'steps': [{k: step[k] for k in ['id', 'cwd', 'command']} | {'status': 'passed', 'returncode': 0,
                'duration_ms': 10, 'log_sha256': V.digest(self.log), 'log_bytes': len(self.log)} for step in self.policy['steps']],
            'artifacts_sha256': V.digest(self.files['artifacts.json'])}
        self.source = self.commit(self.source_sha, '3' * 40, [])

    def commit(self, sha, tree, parents):
        payload = ('tree ' + tree + '\n' + ''.join('parent ' + p + '\n' for p in parents)
            + 'author Fixture <test@example.invalid> 1 +0000\ncommitter Fixture <test@example.invalid> 1 +0000\n\nFixture\n')
        signature = subprocess.check_output(['ssh-keygen', '-Y', 'sign', '-q', '-f', str(self.key), '-n', 'git'], input=payload.encode()).decode()
        return {'sha': sha, 'tree': {'sha': tree}, 'parents': [{'sha': p} for p in parents],
                'verification': {'verified': True, 'reason': 'valid', 'payload': payload, 'signature': signature}}

    def validate(self):
        return V.validate_report(self.report, self.source, self.raw_policy, self.files.__getitem__,
                                 self.repository, V.digest(self.raw_policy))

    def remote(self):
        files = self.files | {'report.json': V.json_bytes(self.report)}
        blobs, entries = {}, []
        for path, content in files.items():
            blob = V.object_sha('blob', content)
            blobs[blob] = {'sha': blob, 'encoding': 'base64', 'content': base64.b64encode(content).decode()}
            entries.append({'path': path, 'type': 'blob', 'mode': '100644', 'sha': blob, 'size': len(content)})
        evidence = self.commit(self.evidence_sha, '4' * 40, [self.source_sha])
        raw = self.raw_policy
        endpoints = {'git/commits/' + self.source_sha: self.source,
            'git/commits/' + self.evidence_sha: evidence,
            'compare/main...' + self.source_sha: {'status': 'ahead'},
            'git/trees/' + '4' * 40 + '?recursive=1': {'sha': '4' * 40, 'truncated': False,
                'tree': entries + [{'path': 'logs', 'type': 'tree', 'sha': '5' * 40}]},
            'contents/' + V.POLICY + '?ref=' + self.source_sha: {'sha': V.object_sha('blob', raw),
                'encoding': 'base64', 'content': base64.b64encode(raw).decode()}}
        endpoints.update({'git/blobs/' + sha: blob for sha, blob in blobs.items()})
        return endpoints

    def verify_remote(self, endpoints=None, allowed=None):
        return V.verify_remote(self.source_sha, self.evidence_sha, self.repository,
            allowed if allowed is not None else self.allowed, V.digest(self.raw_policy),
            (endpoints or self.remote()).__getitem__)

    def test_complete_signed_report_is_accepted(self):
        self.assertEqual(self.verify_remote()['source'], self.source_sha)

    def test_source_replay_is_rejected(self):
        self.report['source'] = '9' * 40
        with self.assertRaises(ValueError): self.validate()

    def test_tree_and_repository_replay_are_rejected(self):
        for field, value in [('tree', '8' * 40), ('repository', 'ilia-ae/another')]:
            with self.subTest(field=field):
                original = self.report[field]; self.report[field] = value
                with self.assertRaises(ValueError): self.validate()
                self.report[field] = original

    def test_failed_timeout_and_boolean_exit_codes_are_rejected(self):
        for status, code in [('failed', 1), ('timeout', None), ('passed', False), ('passed', 1)]:
            self.report['steps'][0].update(status=status, returncode=code)
            with self.subTest(status=status, code=code), self.assertRaises(ValueError): self.validate()

    def test_missing_duplicate_and_reordered_checks_are_rejected(self):
        original = copy.deepcopy(self.report['steps'])
        for steps in [original[:1], original[::-1], [original[0], original[0]]]:
            self.report['steps'] = steps
            with self.assertRaises(ValueError): self.validate()

    def test_substituted_command_is_rejected(self):
        self.report['steps'][0]['command'] = ['true']
        with self.assertRaises(ValueError): self.validate()

    def test_altered_and_missing_logs_are_rejected(self):
        self.files['logs/lint.log'] = b'forged'
        with self.assertRaises(ValueError): self.validate()
        del self.files['logs/lint.log']
        with self.assertRaises(KeyError): self.validate()

    def test_artifact_manifest_change_and_path_traversal_are_rejected(self):
        self.files['artifacts.json'] += b' '
        with self.assertRaises(ValueError): self.validate()
        self.files['artifacts.json'] = V.json_bytes([{'path': '../index.html', 'bytes': 2, 'sha256': 'a' * 64}])
        self.report['artifacts_sha256'] = V.digest(self.files['artifacts.json'])
        with self.assertRaises(ValueError): self.validate()

    def test_stale_future_and_dirty_evidence_are_rejected(self):
        original = copy.deepcopy(self.report)
        for change in [{'clean': False}, {'finished_at': (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat()},
                       {'finished_at': (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()}]:
            self.report = original | change
            with self.assertRaises(ValueError): self.validate()

    def test_unsigned_and_wrong_parent_evidence_are_rejected(self):
        for change in [{'parents': []}, {'verification': {'verified': False}}]:
            endpoints = self.remote()
            endpoints['git/commits/' + self.evidence_sha].update(change)
            with self.assertRaises(ValueError): self.verify_remote(endpoints)

    def test_untrusted_signer_is_rejected_even_if_github_says_verified(self):
        wrong = self.allowed.replace(V.PRINCIPAL, 'different-principal')
        with self.assertRaises(ValueError): self.verify_remote(allowed=wrong)

    def test_forged_signature_payload_and_tree_metadata_are_rejected(self):
        endpoints = self.remote()
        endpoints['git/commits/' + self.evidence_sha]['verification']['payload'] += 'forgery'
        with self.assertRaises(ValueError): self.verify_remote(endpoints)
        endpoints = self.remote()
        endpoints['git/commits/' + self.evidence_sha]['tree']['sha'] = '9' * 40
        with self.assertRaises(ValueError): self.verify_remote(endpoints)

    def test_changed_policy_cannot_weaken_the_pinned_policy(self):
        changed = V.json_bytes(self.policy | {'steps': self.policy['steps'][:1]})
        with self.assertRaises(ValueError): V.validate_policy(changed, self.repository, V.digest(self.raw_policy))

    def test_divergent_source_extra_files_and_symlinks_are_rejected(self):
        endpoints = self.remote(); endpoints['compare/main...' + self.source_sha]['status'] = 'diverged'
        with self.assertRaises(ValueError): self.verify_remote(endpoints)
        self.files['unexpected.py'] = b'print("do not execute")'
        with self.assertRaises(ValueError): self.verify_remote()
        del self.files['unexpected.py']
        endpoints = self.remote()
        endpoints['git/trees/' + '4' * 40 + '?recursive=1']['tree'][0]['mode'] = '120000'
        with self.assertRaises(ValueError): self.verify_remote(endpoints)

    def test_duplicate_json_keys_and_corrupt_git_blobs_are_rejected(self):
        with self.assertRaises(ValueError): V.load_json(b'{"schema":1,"schema":1}')
        blob = {'sha': '1' * 40, 'encoding': 'base64', 'content': base64.b64encode(b'wrong').decode()}
        with self.assertRaises(ValueError): V.decode_blob(blob, '1' * 40)

    def test_check_identity_survives_github_url_rewriting(self):
        workflow = {'id': 123, 'html_url': 'https://github.com/owner/repo/actions/runs/123'}
        check = {'external_id': self.evidence_sha, 'app': {'slug': 'github-actions'},
                 'status': 'completed', 'details_url': 'https://github.com/owner/repo/runs/456',
                 'output': {'summary': 'Verified\n\nWorkflow run: 123'}}
        self.assertTrue(matches_result(check, workflow, self.evidence_sha))
        for changed in [{'external_id': '9' * 40}, {'app': {'slug': 'another-app'}},
                        {'status': 'in_progress'}, {'output': {'summary': 'Workflow run: 1234'}}]:
            self.assertFalse(matches_result(check | changed, workflow, self.evidence_sha))


if __name__ == '__main__':
    unittest.main(verbosity=2)
