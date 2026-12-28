import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bb_mini.board.server import render_board
from bb_mini.evidence import cleanup_evidence
from bb_mini.store import WorkflowError, load_attempts

CLI = Path(__file__).resolve().parents[1] / 'bb'


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.command('new', 'T-1', '--title', 'Proof', '--description', 'Evidence test', '--acceptance', 'Checked')
        self.command('start', 'T-1', '--worker', 'fixture')
        self.folder = Path(self.command('evidence-dir', 'T-1', '1').stdout.strip())

    def command(self, *args, success=True):
        result = subprocess.run([CLI, '--root', self.root, *args], capture_output=True, text=True, timeout=10)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def test_pass_requires_existing_owned_evidence_and_snapshot_is_honest(self):
        options = ['finish', 'T-1', '--attempt', '1', '--result', 'PASS', '--summary', 'Verified',
                   '--check', 'Tests passed', '--reference', 'commit']
        error = self.command(*options, success=False)
        self.assertIn('evidence', error.stderr)
        outside = self.root / 'outside.txt'
        outside.write_text('do not delete')
        self.command(*options, '--evidence', str(outside), success=False)
        self.command(*options, '--evidence', '../outside.txt', success=False)
        (self.folder / 'empty.txt').touch()
        self.assertIn('empty', self.command(*options, '--evidence', 'empty.txt', success=False).stderr)
        (self.folder / 'empty.txt').unlink()
        (self.folder / 'proof.txt').write_text('Tests: PASS')
        self.command(*options, '--evidence', str(self.folder / 'proof.txt'))
        metadata = json.loads((self.root / 'handoffs/T-1/H-1.md').read_text().splitlines()[1])
        self.assertEqual(metadata['evidence'], ['managed:proof.txt'])
        html = render_board(self.root)
        self.assertIn('not embedded in this snapshot', html)
        self.assertNotIn('Tests: PASS', html)
        self.assertEqual(outside.read_text(), 'do not delete')

    def test_live_preview_range_and_declared_file_boundary(self):
        (self.folder / 'proof.png').write_bytes(bytes.fromhex('89504e470d0a1a0a') + b'fixture')
        (self.folder / 'clip.webm').write_bytes(b'0123456789')
        self.command('finish', 'T-1', '--attempt', '1', '--result', 'PASS', '--summary', 'Verified',
                     '--check', 'Passed', '--reference', 'commit', '--evidence', 'proof.png', '--evidence', 'clip.webm')
        process = subprocess.Popen([CLI, '--root', self.root, 'serve', '--port', '0'], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.terminate())
        line = process.stdout.readline()
        self.assertIn('Board available at', line)
        url = line.strip().split()[-1]
        with urlopen(url) as response:
            html = response.read().decode()
        self.assertIn('<img loading=', html)
        self.assertIn('<video controls', html)
        endpoint = url + '/worker-evidence?ticket=T-1&attempt=1&index=1'
        with urlopen(Request(endpoint, headers={'Range': 'bytes=2-5'})) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b'2345')
            self.assertEqual(response.headers['Content-Range'], 'bytes 2-5/10')
        with self.assertRaises(HTTPError) as invalid:
            urlopen(url + '/worker-evidence?ticket=T-1&attempt=1&index=9')
        self.assertEqual(invalid.exception.code, 404)
        (self.folder / 'clip.webm').unlink()
        (self.folder / 'clip.webm').symlink_to(self.root / 'tickets/T-1.md')
        with self.assertRaises(HTTPError) as symlink:
            urlopen(endpoint)
        self.assertEqual(symlink.exception.code, 404)
        process.terminate()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()

    def test_cleanup_refuses_unreported_files_and_keeps_other_project_files(self):
        (self.folder / 'proof.txt').write_text('evidence')
        (self.folder / 'unreported.txt').write_text('preserve me')
        outside = self.root / 'outside.txt'
        outside.write_text('project data')
        self.command('finish', 'T-1', '--attempt', '1', '--result', 'PASS', '--summary', 'Verified',
                     '--check', 'Passed', '--reference', 'commit', '--evidence', 'proof.txt')
        with self.assertRaisesRegex(WorkflowError, 'Unreported files'):
            cleanup_evidence(self.root, load_attempts(self.root, 'T-1'))
        self.assertTrue((self.folder / 'proof.txt').exists())
        (self.folder / 'unreported.txt').unlink()
        cleanup_evidence(self.root, load_attempts(self.root, 'T-1'))
        self.assertFalse((self.folder / 'proof.txt').exists())
        self.assertEqual(outside.read_text(), 'project data')
        self.assertIn('evidence_cleaned_at', json.loads((self.root / 'handoffs/T-1/H-1.md').read_text().splitlines()[1]))
        self.assertIn('removed after verified merge', render_board(self.root, live=True))

    def test_cleanup_rejects_symlinks_without_touching_the_target(self):
        proof = self.folder / 'proof.txt'
        proof.write_text('evidence')
        outside = self.root / 'outside.txt'
        outside.write_text('project data')
        self.command('finish', 'T-1', '--attempt', '1', '--result', 'PASS', '--summary', 'Verified',
                     '--check', 'Passed', '--reference', 'commit', '--evidence', 'proof.txt')
        (self.folder / 'unexpected').symlink_to(outside)
        with self.assertRaisesRegex(WorkflowError, 'symlink'):
            cleanup_evidence(self.root, load_attempts(self.root, 'T-1'))
        self.assertEqual(outside.read_text(), 'project data')
        self.assertEqual(proof.read_text(), 'evidence')

    def test_blocked_report_remains_possible_when_evidence_storage_is_broken(self):
        self.command('new', 'T-2', '--title', 'Blocked', '--description', 'Evidence failure', '--acceptance', 'Checked')
        self.command('start', 'T-2', '--worker', 'fixture')
        external = self.root / 'outside-directory'
        external.mkdir()
        (self.root / '.evidence/T-2').symlink_to(external, target_is_directory=True)
        self.command('finish', 'T-2', '--attempt', '1', '--result', 'BLOCKED', '--summary', 'Cannot create evidence',
                     '--blocker', 'Evidence storage is unavailable')
        record = json.loads((self.root / 'handoffs/T-2/H-1.md').read_text().splitlines()[1])
        self.assertEqual(record['result'], 'BLOCKED')
        self.assertEqual(record['evidence'], [])

    def test_fail_also_requires_evidence(self):
        result = self.command('finish', 'T-1', '--attempt', '1', '--result', 'FAIL', '--summary', 'Check failed', success=False)
        self.assertIn('requires evidence', result.stderr)
        (self.folder / 'failed.log').write_text('Actual failed check output')
        self.command('finish', 'T-1', '--attempt', '1', '--result', 'FAIL', '--summary', 'Check failed',
                     '--evidence', 'failed.log')


if __name__ == '__main__':
    unittest.main()
