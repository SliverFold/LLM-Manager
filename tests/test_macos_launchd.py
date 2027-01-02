"""Test the generated files without invoking launchctl or either runtime."""
import os
import plistlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'macos_launchd.py'
render = runpy.run_path(str(SCRIPT))['render']


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve() / 'A & B'
        self.python = self.repo / '.venv/bin/python'
        self.node = self.repo / 'node'
        self.server = self.repo / 'frontend/.next/standalone/server.js'
        for path in (self.python, self.node, self.server, self.repo / 'app.py'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.python.chmod(0o700)
        self.node.chmod(0o700)

    def test_backend(self):
        job = plistlib.loads(render(self.repo, 'backend'))
        self.assertEqual(job['ProgramArguments'], [str(self.python), str(self.repo / 'app.py')])
        self.assertEqual(job['WorkingDirectory'], str(self.repo))
        self.assertEqual(job['EnvironmentVariables'], {
            'HOST': '127.0.0.1', 'PORT': '9000', 'PYTHONUNBUFFERED': '1',
            'LLM_MANAGER_CONFIG_DIR': str(self.repo / 'config'),
        })

    def test_frontend(self):
        job = plistlib.loads(render(self.repo, 'frontend', self.node))
        self.assertEqual(job['ProgramArguments'], [str(self.node), str(self.server)])
        self.assertEqual(job['WorkingDirectory'], str(self.server.parent))
        self.assertEqual(job['EnvironmentVariables'], {
            'HOSTNAME': '127.0.0.1', 'PORT': '3000', 'NODE_ENV': 'production',
        })

    def test_distinct_login_jobs_without_restart_loops(self):
        for component in ('backend', 'frontend'):
            job = plistlib.loads(render(self.repo, component, self.node))
            self.assertEqual(job['Label'], 'com.github.sliverfold.llm-manager.' + component)
            self.assertTrue(job['RunAtLoad'])
            self.assertNotIn('KeepAlive', job)

    def test_missing_build_and_invalid_runtimes(self):
        self.server.unlink()
        with self.assertRaisesRegex(ValueError, 'entry point'):
            render(self.repo, 'frontend', self.node)
        with self.assertRaisesRegex(ValueError, 'absolute'):
            render(self.repo, 'frontend', Path('node'))
        self.python.unlink()
        with self.assertRaisesRegex(ValueError, 'runtime'):
            render(self.repo, 'backend')

    def test_existing_security_settings_are_not_silently_ignored(self):
        config = self.repo / 'config'
        config.mkdir()
        (config / 'security.env').touch()
        for component in ('backend', 'frontend'):
            with self.assertRaisesRegex(ValueError, 'security.env'):
                render(self.repo, component, self.node)

    def test_cli_refuses_custom_settings_without_printing_values(self):
        for key in ('MANAGER_TOKEN', 'LLM_MANAGER_CONFIG_DIR'):
            result = subprocess.run(
                [sys.executable, '-I', str(SCRIPT), 'backend'],
                env={**os.environ, key: 'test-only-value'}, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b'')
            self.assertIn(b'unsupported', result.stderr)
            self.assertNotIn(b'test-only-value', result.stderr)

    @unittest.skipIf(os.name == 'nt', 'symlink creation may require privileges')
    def test_preserves_venv_symlink(self):
        self.python.unlink()
        self.python.symlink_to(self.node)
        job = plistlib.loads(render(self.repo, 'backend'))
        self.assertEqual(job['ProgramArguments'][0], str(self.python))
