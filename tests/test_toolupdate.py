"""Official installer maintenance uses fake runners only, with no network or installed CLIs."""
import hashlib
import json
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from acctsw import toolupdate as U
from acctsw.util import iso


URLS = {
    'claude': ('https://downloads.claude.ai/claude-code-releases/latest',  # default channel
               'https://claude.ai/install.sh', '/bin/bash'),
    'codex': ('https://releases.openai.com/codex/channels/latest',
              'https://chatgpt.com/codex/install.sh', '/bin/sh'),
}
CURL = ['/usr/bin/curl', '-fsSL', '--proto', '=https', '--tlsv1.2']


def latest_body(tool, version='2.0'):
    return version + '\n' if tool == 'claude' else json.dumps({'tag_name': 'rust-v' + version})


class Runner:
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        assert self.outputs, f'unexpected command: {argv}'
        result = self.outputs.pop(0)
        if callable(result):
            result = result(argv, kw)
        if isinstance(result, Exception):
            raise result
        code, result = result if isinstance(result, tuple) else (0, result)
        return SimpleNamespace(returncode=code, stdout=result, stderr='secret installer output')


class Layout:
    def __init__(self, home):
        self.home = home
        self.versions = {'claude': '1.0', 'codex': '1.0'}
        self.set('codex', '1.0')

    def entry(self, tool):
        return str(self.home / '.local/bin' / tool)

    def resolved(self, tool):
        version = self.versions[tool]
        if tool == 'claude':
            return self.home / '.local/share/claude/versions' / version
        return self.home / '.codex/packages/standalone/releases' / (version + '-aarch64-apple-darwin') / 'bin/codex'

    def set(self, tool, version):
        self.versions[tool] = version
        if tool == 'codex':
            package = self.resolved(tool).parent.parent / 'codex-package.json'
            package.parent.mkdir(parents=True, exist_ok=True)
            package.write_text(json.dumps({'version': version}))
        return ''

    def deps(self, runner, tools=('codex',)):
        return dict(runner=runner, home=self.home,
                    which=lambda tool: self.entry(tool) if tool in tools else None,
                    realpath=lambda entry: str(self.resolved(Path(entry).name)))


@pytest.fixture
def layout(tmp_path):
    return Layout(tmp_path / 'user')


@pytest.mark.parametrize('tool', ['claude', 'codex'])
def test_official_layout_is_managed_with_fake_home_and_realpath(layout, tool, monkeypatch):
    deps = layout.deps(Runner(), (tool,))
    assert U.install_method(tool, deps['which'](tool), realpath=deps['realpath'], home=layout.home) == 'official'
    monkeypatch.setattr(U.Path, 'home', classmethod(lambda cls: layout.home))
    assert U.install_method(tool, layout.entry(tool), realpath=deps['realpath']) == 'official'


@pytest.mark.parametrize('tool,resolved', [
    ('claude', '/opt/homebrew/Caskroom/claude-code/2.1.0/claude'),
    ('claude', '/usr/local/Caskroom/claude-code@latest/2.1.0/claude'),
    ('claude', '/opt/homebrew/Cellar/claude-code/2.1.0/bin/claude'),
    ('codex', '/usr/local/Cellar/codex/0.179.0/bin/codex'),
    ('codex', '/opt/homebrew/Caskroom/codex/0.179.0/bin/codex'),
    ('claude', '/custom/lib/node_modules/@anthropic-ai/claude-code/cli.js'),
    ('codex', '/custom/lib/node_modules/@openai/codex/bin/codex.js'),
    ('codex', '/work/app/node_modules/@openai/codex/bin/codex.js'),
    ('codex', '/Users/a/.npm/_npx/0f1e/node_modules/@openai/codex/bin/codex.js'),
    ('codex', '/work/app/node_modules/x/lib/node_modules/@openai/codex/bin/codex.js'),
    ('claude', '/opt/homebrew/bin/claude'),
    ('codex', '/opt/homebrew/bin/codex'),
    ('claude', '/custom/bin/claude'),
    ('codex', '/custom/bin/codex'),
    ('claude', '/Users/other/.local/share/claude/versions/2.1.0'),
    ('codex', '/Users/other/.codex/packages/standalone/releases/0.179.0-target/bin/codex'),
])
def test_unmanaged_layouts_run_nothing(ctx, layout, tool, resolved):
    runner = Runner()
    deps = dict(runner=runner, home=layout.home, which=lambda name: layout.entry(tool) if name == tool else None,
                realpath=lambda _: resolved)
    assert U.install_method(tool, layout.entry(tool), home=layout.home, realpath=deps['realpath']) is None
    assert U.check(tool, **deps) is None
    assert U.upgrade(tool, **deps) is False
    U.run_updates(ctx, **deps)
    assert runner.calls == []
    record = ctx.load_state().data['tool_updates'][tool]
    assert record['method'] is None and record['error'] is None


@pytest.mark.parametrize('tool', ['claude', 'codex'])
@pytest.mark.parametrize('entry', ['/custom/bin/{tool}', '/opt/homebrew/bin/{tool}', None])
def test_official_target_requires_default_entrypoint(layout, tool, entry):
    runner = Runner()
    deps = dict(home=layout.home, runner=runner, which=lambda _: entry.format(tool=tool) if entry else None,
                realpath=lambda _: str(layout.resolved(tool)))
    assert U.check(tool, **deps) is None
    assert U.upgrade(tool, **deps) is False
    assert runner.calls == []


@pytest.mark.parametrize('tool,suffix', [
    ('claude', '.local/share/claude/versions/garbage'),
    ('claude', '.local/share/claude/versions/2.1.0/bin/claude'),
    ('codex', '.codex/packages/standalone/releases-evil/1.0-target/bin/codex'),
    ('codex', '.codex/packages/standalone/releases/1.0-target'),
    ('codex', '.codex/packages/standalone/releases/../other/bin/codex'),
])
def test_invalid_or_outside_layout_is_not_managed(layout, tool, suffix):
    runner = Runner()
    deps = layout.deps(runner, (tool,))
    deps['realpath'] = lambda _: str(layout.home / suffix)
    assert U.check(tool, **deps) is None
    assert U.upgrade(tool, **deps) is False
    assert not runner.calls


@pytest.mark.parametrize('tool', ['claude', 'codex'])
def test_check_reads_official_latest_endpoint(layout, tool):
    runner = Runner(latest_body(tool, '2.1.352' if tool == 'claude' else '0.179.0'))
    layout.set(tool, '0.1.0')
    checked = U.check(tool, **layout.deps(runner, (tool,)))
    assert checked == U.Checked('0.1.0', '2.1.352' if tool == 'claude' else '0.179.0',
                                target='latest' if tool == 'claude' else None)
    (argv, kw), = runner.calls
    assert argv == [*CURL, '--max-time', '30', URLS[tool][0]]
    assert kw['timeout'] == U.CHECK_TIMEOUT_S and kw['stdin'] == subprocess.DEVNULL


@pytest.mark.parametrize('metadata', [None, b'not JSON', b'\xff', b'{}', b'{"version": false}', b'{"version": "bad"}'])
def test_codex_version_falls_back_to_release_name(layout, metadata):
    package = layout.resolved('codex').parent.parent / 'codex-package.json'
    if metadata is None:
        package.unlink()
    else:
        package.write_bytes(metadata)
    checked = U.check('codex', **layout.deps(Runner(latest_body('codex'))))
    assert checked.installed == '1.0'


def test_codex_metadata_version_takes_precedence_over_directory(layout):
    package = layout.resolved('codex').parent.parent / 'codex-package.json'
    package.write_text('{"version": "2.0-beta.2+build"}')
    checked = U.check('codex', **layout.deps(Runner(latest_body('codex'))))
    assert checked.installed == '2.0-beta.2+build' and checked.available


def test_codex_prerelease_directory_fallback_preserves_version(layout):
    layout.set('codex', '2.0-beta.2+build')
    (layout.resolved('codex').parent.parent / 'codex-package.json').unlink()
    checked = U.check('codex', **layout.deps(Runner(latest_body('codex'))))
    assert checked.installed == '2.0-beta.2+build' and checked.available


def test_codex_without_either_valid_version_is_an_error_before_commands(ctx, layout):
    layout.versions['codex'] = 'garbage'
    runner = Runner()
    with pytest.raises(U.ToolUpdateError, match='cannot read installed codex version'):
        U.check('codex', **layout.deps(runner))
    U.run_updates(ctx, **layout.deps(runner))
    assert ctx.load_state().data['tool_updates']['codex']['error'] == 'cannot read installed codex version'
    assert runner.calls == []


@pytest.mark.parametrize('tool,payload', [
    ('claude', ''), ('claude', 'garbage'), ('claude', '2.0 extra'), ('claude', 'v2.0'),
    ('claude', '2.0\n3.0'), ('codex', 'garbage'), ('codex', 'null'), ('codex', '[]'),
    ('codex', '{}'), ('codex', '{"tag_name": 2}'), ('codex', '{"tag_name": "v2.0"}'),
    ('codex', '{"tag_name": "rust-vbad"}'), ('codex', '{"tag_name": "rust-v2.0 extra"}'),
])
def test_bad_latest_records_error_without_install(ctx, layout, tool, payload):
    runner = Runner(payload)
    U.run_updates(ctx, **layout.deps(runner, (tool,)))
    record = ctx.load_state().data['tool_updates'][tool]
    assert record['error'] == f'invalid {tool} latest version data'
    assert record['updated_at'] is None and len(runner.calls) == 1


@pytest.mark.parametrize('installed,latest,wanted', [
    ('2.0', '2.0', False), ('2.0', '1.9', False), ('1.9', '2.0', True),
    ('2.0.0-beta.1', '1.9.0', False), ('2.0.0', '2.0.0-beta.1', False),
    ('2.0.0-beta.1', '2.0.0', True), ('2.0.0-beta.2', '2.0.0-beta.10', True),
    ('1.0.0+build1', '1.0.0+build2', False), ('1.0', '1.0.0', False),
    ('2.9', '2.10', True), ('2.0-beta', '2.0-beta.1', True),
])
def test_latest_version_comparison(installed, latest, wanted):
    assert U.Checked(installed, latest).available is wanted


@pytest.mark.parametrize('tool', ['claude', 'codex'])
@pytest.mark.parametrize('latest', ['1.0', '0.9'])
def test_equal_or_older_latest_never_runs_installer(ctx, layout, tool, latest):
    runner = Runner(latest_body(tool, latest))
    U.run_updates(ctx, **layout.deps(runner, (tool,)))
    assert len(runner.calls) == 1
    assert U.upgrade(tool, checked=U.Checked('1.0', latest), **layout.deps(Runner(), (tool,))) is False


@pytest.mark.parametrize('tool', ['claude', 'codex'])
def test_upgrade_without_a_prior_check_checks_before_installing(layout, tool):
    runner = Runner(latest_body(tool), '', lambda *_: layout.set(tool, '2.0'))
    assert U.upgrade(tool, **layout.deps(runner, (tool,)))
    assert len(runner.calls) == 3 and runner.calls[0][0][-1] == URLS[tool][0]


@pytest.mark.parametrize('tool', ['claude', 'codex'])
@pytest.mark.parametrize('current', ['2.0', '3.0'])
def test_an_external_update_after_check_is_not_reinstalled_or_downgraded(layout, tool, current):
    layout.set(tool, current)
    runner = Runner()
    assert not U.upgrade(tool, checked=U.Checked('1.0', '2.0'), **layout.deps(runner, (tool,)))
    assert runner.calls == []


@pytest.mark.parametrize('tool', ['claude', 'codex'])
def test_newer_runs_exact_download_then_interpreter_with_private_cwd_and_env(layout, tool, monkeypatch):
    seat_proxy = 'http://acctsw:seat-secret@127.0.0.1:1234'
    parent = dict(HOME='/wrong-home', USER='user', LOGNAME='user', SHELL='/bin/zsh',
                  TMPDIR='/tmp', LANG='en_US.UTF-8', LC_ALL='C', LC_CTYPE='UTF-8',
                  HTTP_PROXY='http://user-proxy', http_proxy='http://user-proxy-lower',
                  HTTPS_PROXY=seat_proxy, https_proxy=seat_proxy, ALL_PROXY=seat_proxy, all_proxy=seat_proxy,
                  NO_PROXY='localhost', no_proxy='localhost', SSL_CERT_FILE='/user/cert.pem',
                  CURL_CA_BUNDLE='/user/curl.pem', CODEX_HOME='/seats/codex', CLAUDE_CONFIG_DIR='/seats/claude',
                  CODEX_INSTALL_DIR='/other/bin', CODEX_RELEASE='bad', CODEX_UPDATE_FOO='1',
                  CODEX_INSTALL_IF_FOO='1', CODEX_NON_INTERACTIVE='wrong',
                  SUDO_ASKPASS='/secret/helper', PYTHONHOME='/frozen', PYTHONPATH='/frozen',
                  PATH='/opt/homebrew/bin:/custom/bin', BASH_ENV='/secret/startup', ENV='/secret/startup',
                  HOMEBREW_NO_INSTALL_CLEANUP='1', UNRELATED_SECRET='secret')
    monkeypatch.setattr(os, 'environ', parent)
    expected_env = {key: parent[key] for key in ('USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'LANG', 'LC_ALL',
                     'LC_CTYPE', 'HTTP_PROXY', 'http_proxy', 'NO_PROXY', 'no_proxy', 'SSL_CERT_FILE', 'CURL_CA_BUNDLE')}
    expected_env.update(HOME=str(layout.home), PATH=f'{layout.home}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin', DO_NOT_TRACK='1')
    if tool == 'codex':
        expected_env['CODEX_NON_INTERACTIVE'] = '1'
    def download(argv, kw):
        script = Path(argv[-2])
        assert script.parent == Path(kw['cwd'])
        assert stat.S_IMODE(script.parent.stat().st_mode) == 0o700
        script.write_text('complete fake script')
        return ''
    def install(argv, kw):
        assert Path(argv[1]).read_text() == 'complete fake script'
        return layout.set(tool, '2.0')
    runner = Runner(download, install)
    assert U.upgrade(tool, checked=U.Checked('1.0', '2.0'), **layout.deps(runner, (tool,)))
    (argv, curl_kw), (install_argv, install_kw) = runner.calls
    script = argv[-2]
    assert argv == [*CURL, '--max-time', '120', '-o', script, URLS[tool][1]]
    assert install_argv == [URLS[tool][2], script, *(['latest'] if tool == 'claude' else [])]
    for kw, timeout in [(curl_kw, 120), (install_kw, U.UPGRADE_TIMEOUT_S)]:
        assert kw == dict(capture_output=True, text=True, encoding='utf-8', errors='replace',
                          timeout=timeout, stdin=subprocess.DEVNULL, env=expected_env, cwd=str(Path(script).parent))
    assert not Path(script).parent.exists()
    assert parent['HTTPS_PROXY'] == seat_proxy


def test_user_network_environment_is_preserved_and_seat_marker_restored(layout, monkeypatch):
    proxy = 'http://acctsw:secret@127.0.0.1:1234'
    parent = {key: f'user-{key}' for key in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy',
              'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy', 'SSL_CERT_FILE', 'CURL_CA_BUNDLE')}
    expected = dict(parent)
    parent['HTTPS_PROXY'] = proxy
    parent['ACCTSW_SEAT_ENV'] = json.dumps({'HTTPS_PROXY': {
        'original': expected['HTTPS_PROXY'], 'digest': hashlib.sha256(proxy.encode()).hexdigest()}})
    monkeypatch.setattr(os, 'environ', parent)
    runner = Runner(latest_body('codex'))
    U.check('codex', **layout.deps(runner))
    env = runner.calls[0][1]['env']
    assert env == dict(expected, HOME=str(layout.home),
                       PATH=f'{layout.home}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin',
                       DO_NOT_TRACK='1', CODEX_NON_INTERACTIVE='1')


@pytest.mark.parametrize('stage,result,error', [
    ('check', (22, 'secret'), 'curl exited with status 22'),
    ('download', (22, 'partial secret script'), 'curl exited with status 22'),
    ('download', subprocess.TimeoutExpired('curl', 120), 'TimeoutExpired during tool maintenance'),
    ('install', (7, 'secret'), 'sh exited with status 7'),
    ('install', subprocess.TimeoutExpired('sh', 900), 'TimeoutExpired during tool maintenance'),
    ('verify', '', 'installer finished but codex is still 1.0'),
])
def test_failures_record_quietly_throttle_and_remove_temp(ctx, layout, stage, result, error):
    outputs = [result] if stage == 'check' else [latest_body('codex'), result] if stage == 'download' else [latest_body('codex'), '', result]
    runner = Runner(*outputs)
    notices = []
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner))
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner))
    record = ctx.load_state().data['tool_updates']['codex']
    assert record['error'] == error and record['updated_at'] is None
    assert notices == [] and len(runner.calls) == len(outputs)
    assert not U.installation_in_progress(ctx.load_state().data, 'codex')
    for argv, _ in runner.calls:
        if '-o' in argv:
            assert not Path(argv[-2]).parent.exists()


@pytest.mark.parametrize('tool', ['claude', 'codex'])
@pytest.mark.parametrize('after', ['1.5', '3.0'])
def test_post_install_requires_exact_expected_version(ctx, layout, tool, after):
    runner = Runner(latest_body(tool), '', lambda *_: layout.set(tool, after))
    notices = []
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner, (tool,)))
    record = ctx.load_state().data['tool_updates'][tool]
    assert record['error'] == f'installer finished but {tool} is still {after}'
    assert record['updated_at'] is None and notices == []
    assert not Path(runner.calls[1][0][-2]).parent.exists()


def test_post_install_unreadable_version_cleans_up_and_does_not_notify(ctx, layout):
    def install(*_):
        layout.versions['codex'] = 'garbage'
        return ''
    runner = Runner(latest_body('codex'), '', install)
    notices = []
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner))
    assert ctx.load_state().data['tool_updates']['codex']['error'] == 'cannot read installed codex version'
    assert notices == [] and not Path(runner.calls[1][0][-2]).parent.exists()


@pytest.mark.parametrize('tool', ['claude', 'codex'])
def test_successful_maintenance_throttles_and_keeps_state(ctx, layout, tool):
    stamp = [datetime(2026, 11, 20, tzinfo=timezone.utc)]
    runner = Runner(latest_body(tool), '', lambda *_: layout.set(tool, '2.0'))
    deps = dict(layout.deps(runner, (tool,)), clock=lambda: stamp[0])
    notices = []
    U.run_updates(ctx, notify=notices.append, **deps)
    record = ctx.load_state().data['tool_updates'][tool]
    assert record == {'checked_at': iso(stamp[0]), 'installed': '2.0', 'latest': '2.0',
                      'method': 'official', 'error': None, 'updated_at': iso(stamp[0])}
    assert notices == [f'{"claude code" if tool == "claude" else tool} updated to 2.0']
    U.run_updates(ctx, notify=notices.append, **deps)
    assert len(runner.calls) == 3
    stamp[0] += timedelta(hours=6)
    runner.outputs.append(latest_body(tool))
    U.run_updates(ctx, **deps)
    assert len(runner.calls) == 4
    assert ctx.load_state().data['tool_updates'][tool]['updated_at'] == record['updated_at']


def test_full_run_only_uses_system_curl_and_official_interpreters(ctx, layout):
    runner = Runner(latest_body('claude'), '', lambda *_: layout.set('claude', '2.0'),
                    latest_body('codex'), '', lambda *_: layout.set('codex', '2.0'))
    notices = []
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner, ('claude', 'codex')))
    assert [argv[0] for argv, _ in runner.calls] == [
        '/usr/bin/curl', '/usr/bin/curl', '/bin/bash', '/usr/bin/curl', '/usr/bin/curl', '/bin/sh']
    assert notices == ['claude code updated to 2.0', 'codex updated to 2.0']
    assert all(not any('brew' in arg or 'npm' in arg for arg in argv) for argv, _ in runner.calls)


def test_one_tool_failure_does_not_stop_the_other(ctx, layout):
    runner = Runner((22, 'secret'), latest_body('codex'), '', lambda *_: layout.set('codex', '2.0'))
    notices = []
    U.run_updates(ctx, notify=notices.append, **layout.deps(runner, ('claude', 'codex')))
    assert ctx.load_state().data['tool_updates']['claude']['error'] == 'curl exited with status 22'
    assert notices == ['codex updated to 2.0']


def test_setting_off_does_no_work_and_is_rechecked_before_upgrade(ctx, layout):
    state = ctx.load_state()
    assert state.settings()['update_tools'] is True
    state.set_setting('update_tools', False)
    state.save()
    def never(*a, **kw):
        pytest.fail('setting off still resolved/ran a tool')
    U.run_updates(ctx, runner=never, which=never)
    state.set_setting('update_tools', True)
    state.save()
    def check_then_disable(*a, **kw):
        with ctx.locked():
            fresh = ctx.load_state()
            fresh.set_setting('update_tools', False)
            fresh.set_setting('theme', 'dark')
            fresh.save()
        return latest_body('codex')
    runner = Runner(check_then_disable)
    U.run_updates(ctx, **layout.deps(runner))
    assert len(runner.calls) == 1
    assert ctx.load_state().settings()['theme'] == 'dark'
    assert ctx.load_state().data['tool_updates']['codex']['updated_at'] is None


@pytest.mark.parametrize('fail', [False, True])
def test_install_lease_and_unlocked_commands(ctx, layout, fail):
    class LeaseRunner(Runner):
        def __call__(self, argv, **kw):
            assert not ctx._store_lock_held()
            leased = U.installation_in_progress(ctx.load_state().data, 'codex')
            assert leased is ('-o' in argv or argv[0] == '/bin/sh')
            return super().__call__(argv, **kw)
    runner = LeaseRunner(latest_body('codex'), '', (1, '') if fail else lambda *_: layout.set('codex', '2.0'))
    U.run_updates(ctx, **layout.deps(runner))
    assert len(runner.calls) == 3
    assert not U.installation_in_progress(ctx.load_state().data, 'codex')


def test_timeout_kills_the_installer_process_group(tmp_path):
    import sys, time
    marker = tmp_path / 'helper-finished'
    helper = tmp_path / 'helper.py'
    helper.write_text(f"import time\ntime.sleep(1.5)\nopen({str(marker)!r}, 'w').close()\n")
    installer = tmp_path / 'installer.py'
    installer.write_text(f"import subprocess, sys, time\n"
                         f"subprocess.Popen([sys.executable, {str(helper)!r}])\n"
                         f"time.sleep(30)\n")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        U._run_tree([sys.executable, str(installer)], timeout=0.5, text=True)
    assert time.monotonic() - started < 5
    time.sleep(2.0)
    assert not marker.exists()  # the installer's helper died with it


def test_runner_starts_a_new_process_session(monkeypatch):
    seen = []
    class Process:
        returncode = 0
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def communicate(self, *, timeout):
            assert timeout == U.UPGRADE_TIMEOUT_S
            return 'output', 'error'
    def popen(argv, **kwargs):
        seen.append((argv, kwargs))
        return Process()
    monkeypatch.setattr(U.subprocess, 'Popen', popen)
    result = U._run_tree(['/bin/sh', '/fake/install.sh'], timeout=U.UPGRADE_TIMEOUT_S,
                         capture_output=True, stdin=subprocess.DEVNULL, env={'HOME': '/fake'}, cwd='/fake')
    assert result.returncode == 0
    assert seen == [(['/bin/sh', '/fake/install.sh'], dict(start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        env={'HOME': '/fake'}, cwd='/fake'))]


def test_scheduler_has_one_worker_and_releases_reservation_on_failure(ctx):
    queued, notices = [], []
    class Thread:
        def __init__(self, *, target, daemon):
            assert daemon
            queued.append(target)
        def start(self):
            pass
    def failed(*a, **kw):
        raise OSError('quiet failure')
    assert U.start_updates(ctx, thread_factory=Thread, worker=failed, notify=notices.append)
    assert not U.start_updates(ctx, thread_factory=Thread, worker=failed)
    queued.pop()()
    assert U.start_updates(ctx, thread_factory=Thread, worker=lambda *a, **k: None)
    queued.pop()()
    state = ctx.load_state()
    state.set_setting('update_tools', False)
    state.save()
    assert not U.start_updates(ctx, thread_factory=Thread, worker=failed)
    assert queued == notices == []


def test_future_lease_and_check_stamps_do_not_block_after_a_clock_correction(ctx):
    at = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    far = iso(at + timedelta(days=1))
    data = {'tool_updates': {'codex': {'installing_until': far}}}
    assert U.installation_in_progress(data, 'codex', clock=lambda: at) is False
    data['tool_updates']['codex']['installing_until'] = iso(at + timedelta(minutes=5))
    assert U.installation_in_progress(data, 'codex', clock=lambda: at) is True
    state = ctx.load_state()
    state.data['tool_updates'] = {'claude': {'checked_at': far}, 'codex': {'checked_at': far}}
    state.save()
    seen = []
    U.run_updates(ctx, runner=Runner(), clock=lambda: at, which=lambda n: seen.append(n) or None)
    assert 'claude' in seen and 'codex' in seen  # future stamps don't suppress the check


def test_a_stale_save_dropping_tool_updates_does_not_abort_maintenance(ctx):
    dropped = []
    def which(name):
        # A stale whole-state save (e.g. an unlocked writer) erases the map mid-run, once.
        if not dropped:
            dropped.append(name)
            state = ctx.load_state()
            state.data.pop('tool_updates', None)
            state.save()
        return None
    U.run_updates(ctx, runner=Runner(), which=which)
    records = ctx.load_state().data['tool_updates']
    assert set(records) == {'claude', 'codex'}


def test_abandoned_install_lease_expires():
    stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
    data = {'tool_updates': {'codex': {'installing_until': iso(stamp + timedelta(seconds=1))}}}
    assert U.installation_in_progress(data, 'codex', clock=lambda: stamp)
    assert not U.installation_in_progress(data, 'codex', clock=lambda: stamp + timedelta(seconds=2))


@pytest.mark.parametrize('settings,channel', [
    (None, 'latest'), ('not JSON', 'latest'), ('[]', 'latest'), ('{}', 'latest'),
    ('{"autoUpdatesChannel": "stable"}', 'stable'), ('{"autoUpdatesChannel": "latest"}', 'latest'),
    ('{"autoUpdatesChannel": "nightly; rm -rf /"}', 'latest'),
])
def test_claude_check_and_install_use_the_same_channel(layout, settings, channel):
    # The script's own default channel may differ from what the check compared against: the
    # installer is always told the channel that was checked, or it would reinstall forever.
    if settings is not None:
        (layout.home / '.claude').mkdir(parents=True)
        (layout.home / '.claude/settings.json').write_text(settings)
    layout.set('claude', '1.0')
    def download(argv, kw):
        Path(argv[-2]).write_text('script')
        return ''
    runner = Runner('2.0\n', download, lambda argv, kw: layout.set('claude', '2.0'))
    deps = layout.deps(runner, ('claude',))
    checked = U.check('claude', **deps)
    assert checked.target == channel
    assert U.upgrade('claude', checked=checked, **deps)
    (check_argv, _), _, (install_argv, _) = runner.calls
    assert check_argv[-1] == 'https://downloads.claude.ai/claude-code-releases/' + channel
    assert install_argv[2:] == [channel]


def test_codex_installer_gets_no_arguments(layout):
    def download(argv, kw):
        Path(argv[-2]).write_text('script')
        return ''
    runner = Runner(latest_body('codex'), download, lambda argv, kw: layout.set('codex', '2.0'))
    deps = layout.deps(runner, ('codex',))
    assert U.upgrade('codex', checked=U.check('codex', **deps), **deps)
    assert runner.calls[-1][0] == ['/bin/sh', runner.calls[-1][0][1]]
