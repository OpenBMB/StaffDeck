import os
import plistlib
import runpy
import signal
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(('arch', 'node_arch', 'identity'), [
    ('arm64', 'arm64', ''),
    ('x86_64', 'x64', 'Developer ID Application: Example'),
])
def test_stage_computer_use_helper_with_staffdeck_identity(tmp_path, monkeypatch, arch,
                                                         node_arch, identity):
    stage = runpy.run_path(str(ROOT / 'packaging/stage_computer_use.py'))['stage_native_helper']
    native = tmp_path / 'node_modules/@deepseek-ai/dsh-cua-macos/native/bin'
    for platform in ('arm64', 'x64'):
        contents = native / f'darwin-{platform}/generation/DSH Computer Use.app/Contents'
        (contents / 'Resources').mkdir(parents=True)
        (contents / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable': 'dsh-cua-native'}))
        (contents / 'CodeResources').touch()
        (contents / 'Resources/LICENSE.cua-driver').touch()
    invocations = []
    monkeypatch.setenv('MAC_SIGN_ID', identity)
    monkeypatch.setattr(subprocess, 'run', lambda args, *, check: invocations.append(args))

    stage(tmp_path, arch)

    helper = tmp_path / 'StaffDeck Computer Use.app'
    metadata = plistlib.loads((helper / 'Contents/Info.plist').read_bytes())
    assert metadata == {
        'CFBundleExecutable': 'dsh-cua-native',
        'CFBundleName': 'StaffDeck Computer Use',
        'CFBundleDisplayName': 'StaffDeck Computer Use',
        'CFBundleIdentifier': 'ai.staffdeck.desktop.computer-use',
    }
    assert (helper / 'Contents/Resources/LICENSE.cua-driver').is_file()
    assert not (helper / 'Contents/CodeResources').exists()
    assert not native.exists()
    verify = ['codesign', '--verify', '--deep', '--strict']
    upstream = native / f'darwin-{node_arch}/generation/DSH Computer Use.app'
    assert invocations[0] == [*verify, str(upstream)]
    assert invocations[1][:5] == ['codesign', '--force', '--sign', identity or '-',
                                   '--preserve-metadata=entitlements']
    assert invocations[1][-1] == str(helper)
    assert invocations[2] == [*verify, str(helper)]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX packaging lifecycle')
def test_packaged_app_smoke_bounds_shutdown_of_an_unresponsive_child(tmp_path):
    app = tmp_path / 'App/Contents/MacOS'
    app.mkdir(parents=True)
    server = app / 'staffdeck'
    server.write_text(textwrap.dedent('''\
        #!/usr/bin/env python3
        import http.server, os, signal
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        class Health(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
            def log_message(self, *args): pass
        http.server.HTTPServer(('127.0.0.1', int(os.environ['ULTRARAG_PORT'])), Health).serve_forever()
    '''))
    server.chmod(0o755)
    process = subprocess.Popen(
        ['bash', str(ROOT / 'packaging/smoke_macos_app.sh'), str(app.parents[1])],
        env={**os.environ, 'TMPDIR': str(tmp_path)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=25)
        assert process.returncode == 0, output
        assert 'health check passed' in output
        assert 'exceeded the shutdown grace period' in output
        assert not list(tmp_path.glob('staffdeck-macos-smoke.*'))
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
