"""Quiet maintenance through the official Claude Code and Codex install scripts only.

Only installs made by those scripts in their default home layouts are managed. Homebrew, npm
and other installs are never touched. Commands, paths, home and time are injectable; no CLI is
invoked and no store lock is held during installation. Failed checks also reserve six hours.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from . import context, procenv
from .util import iso, now, parse_iso

CHECK_INTERVAL_S = 6 * 3600
CHECK_TIMEOUT_S = 60
UPGRADE_TIMEOUT_S = 15 * 60
LEASE_S = UPGRADE_TIMEOUT_S + 60
_VERSION = re.compile(r'\d+(?:\.\d+)+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?')
_OFFICIAL = {
    'claude': ('https://downloads.claude.ai/claude-code-releases/',
               'https://claude.ai/install.sh', '/bin/bash'),
    'codex': ('https://releases.openai.com/codex/channels/latest',
              'https://chatgpt.com/codex/install.sh', '/bin/sh'),
}
_CURL = ['/usr/bin/curl', '-fsSL', '--proto', '=https', '--tlsv1.2']
_ENV_KEEP = frozenset({
    'HOME', 'USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    'SSL_CERT_FILE', 'CURL_CA_BUNDLE', 'DO_NOT_TRACK',
})


class ToolUpdateError(Exception):
    pass


def _claude_channel(home):
    """Claude Code's own release channel setting; the installer is told it explicitly.

    Without an argument the script installs its own default channel, which need not be the one the
    check compared against: a mismatch would reinstall every six hours without ever finishing.
    """
    try:
        settings = json.loads((home / '.claude' / 'settings.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'latest'
    channel = settings.get('autoUpdatesChannel') if isinstance(settings, dict) else None
    return channel if channel in ('stable', 'latest') else 'latest'


def _managed_path(tool, binary_path, *, realpath, home):
    if tool not in _OFFICIAL or not binary_path:
        return None
    if Path(binary_path) != home / '.local' / 'bin' / tool:
        return None
    resolved = Path(realpath(binary_path))
    root = (home / '.local/share/claude/versions' if tool == 'claude'
            else home / '.codex/packages/standalone/releases')
    try:
        parts = resolved.relative_to(root).parts
    except ValueError:
        return None
    if not parts or '..' in parts:
        return None
    if tool == 'claude':
        return resolved if len(parts) == 1 and _VERSION.fullmatch(parts[0]) else None
    return resolved if len(parts) > 1 else None


def install_method(tool, binary_path, *, realpath=os.path.realpath, home=None):
    """Recognize the official installers' default entrypoint and resolved layout, without commands."""
    home = Path.home() if home is None else Path(home)
    return 'official' if _managed_path(tool, binary_path, realpath=realpath, home=home) else None


def _release_version(release):
    # Separate supported Rust targets before parsing prerelease/build identifiers. For other
    # target names only the leading dotted version is unambiguous; metadata remains authoritative.
    match = re.fullmatch(rf'({_VERSION.pattern})-(?:aarch64|x86_64)-[^/]+', release)
    if match:
        return match[1]
    match = re.fullmatch(r'(\d+(?:\.\d+)+)-[^/]+', release)
    return match[1] if match else None


def path_version(resolved):
    """Version hints for restart identity, including installs maintained outside this app."""
    match = re.search(r'/packages/standalone/releases/([^/]+)/', str(resolved))
    if match:
        return _release_version(match[1])
    match = re.search(r'/(?:Caskroom|Cellar)/[^/]+/([^/]+)', str(resolved))
    version = match[1] if match else Path(resolved).name
    return version if _VERSION.fullmatch(version) else None


def _version_key(version):
    release, _, _build = version.partition('+')
    core, _, prerelease = release.partition('-')
    numbers = [int(n) for n in core.split('.')]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    pre = tuple((0, int(part)) if part.isdigit() else (1, part)
                for part in prerelease.split('.')) if prerelease else ()
    return tuple(numbers), not bool(prerelease), pre


def _installed_version(tool, resolved, home):
    if tool == 'claude':
        return resolved.name
    root = home / '.codex/packages/standalone/releases'
    release = root / resolved.relative_to(root).parts[0]
    try:
        metadata = json.loads((release / 'codex-package.json').read_text(encoding='utf-8'))
        version = metadata.get('version') if isinstance(metadata, dict) else None
    except (OSError, ValueError):
        version = None
    if isinstance(version, str) and _VERSION.fullmatch(version):
        return version
    version = _release_version(release.name)
    if version is None:
        raise ToolUpdateError('cannot read installed codex version')
    return version


@dataclass(frozen=True)
class Checked:
    installed: str
    latest: str
    method: str = 'official'
    target: str | None = None  # the argument the official script gets (Claude's channel)

    @property
    def available(self):
        return _version_key(self.latest) > _version_key(self.installed)


def _run_tree(argv, *, timeout, **kwargs):
    """subprocess.run, killing the installer's entire process group on timeout, including helpers."""
    with subprocess.Popen(argv, start_new_session=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **{k: v for k, v in kwargs.items()
                                                     if k != 'capture_output'}) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _environment(tool, home):
    env = procenv.harden_env()
    procenv.shed_seat_env(env)
    env = {key: value for key, value in env.items() if key in _ENV_KEEP}
    env.update(HOME=str(home), PATH=f'{home}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin')
    if tool == 'codex':
        env['CODEX_NON_INTERACTIVE'] = '1'
    return env


def _run(argv, timeout, runner, *, tool, home, cwd=None):
    result = runner(argv, capture_output=True, text=True, encoding='utf-8', errors='replace',
                    timeout=timeout, stdin=subprocess.DEVNULL, env=_environment(tool, home), cwd=cwd)
    if result.returncode != 0:
        # Never persist arbitrary installer output, which may contain secrets.
        raise ToolUpdateError(f'{Path(argv[0]).name} exited with status {result.returncode}')
    return result.stdout


def check(tool, *, binary_path=None, runner=_run_tree, which=context.which_tool,
          realpath=os.path.realpath, home=None):
    home = Path.home() if home is None else Path(home)
    binary = binary_path if binary_path is not None else which(tool)
    resolved = _managed_path(tool, binary, realpath=realpath, home=home)
    if resolved is None:
        return None
    installed = _installed_version(tool, resolved, home)
    target = _claude_channel(home) if tool == 'claude' else None
    url = _OFFICIAL[tool][0] + (target or '')
    raw = _run([*_CURL, '--max-time', '30', url], CHECK_TIMEOUT_S, runner, tool=tool, home=home)
    try:
        if tool == 'claude':
            latest = raw.strip()
        else:
            data = json.loads(raw)
            tag = data.get('tag_name') if isinstance(data, dict) else None
            latest = tag[len('rust-v'):] if isinstance(tag, str) and tag.startswith('rust-v') else ''
        if not _VERSION.fullmatch(latest):
            raise ValueError('invalid version')
    except (ValueError, TypeError) as exc:
        raise ToolUpdateError(f'invalid {tool} latest version data') from exc
    return Checked(installed, latest, target=target)


def upgrade(tool, *, checked=None, binary_path=None, runner=_run_tree,
            which=context.which_tool, realpath=os.path.realpath, home=None):
    home = Path.home() if home is None else Path(home)
    binary = binary_path if binary_path is not None else which(tool)
    resolved = _managed_path(tool, binary, realpath=realpath, home=home)
    if resolved is None:
        return False
    if checked is None:
        checked = check(tool, binary_path=binary, runner=runner, which=which,
                        realpath=realpath, home=home)
    if checked.method != 'official':
        raise ToolUpdateError('installer changed since check')
    installed = _installed_version(tool, resolved, home)
    if _version_key(checked.latest) <= _version_key(installed):
        return False
    _, url, interpreter = _OFFICIAL[tool]
    # TemporaryDirectory uses mkdtemp (0700). Only a completed download can reach the interpreter.
    with tempfile.TemporaryDirectory(prefix='acctsw-tool-') as tmp:
        script = str(Path(tmp) / 'install.sh')
        _run([*_CURL, '--max-time', '120', '-o', script, url], 120, runner,
             tool=tool, home=home, cwd=tmp)
        target = checked.target or (_claude_channel(home) if tool == 'claude' else None)
        _run([interpreter, script, *([target] if target else [])],
             UPGRADE_TIMEOUT_S, runner, tool=tool, home=home, cwd=tmp)
        resolved = _managed_path(tool, binary, realpath=realpath, home=home)
        installed = _installed_version(tool, resolved, home) if resolved is not None else 'unknown'
        if installed != checked.latest:
            raise ToolUpdateError(f'installer finished but {tool} is still {installed}')
    return True


def installation_in_progress(data, tool, *, clock=now):
    """An installer may have replaced its entrypoint before finishing the rest of its files."""
    records = data.get('tool_updates')
    record = records.get(tool) if isinstance(records, dict) else None
    stamp = record.get('installing_until') if isinstance(record, dict) else None
    until = parse_iso(stamp) if isinstance(stamp, str) else None
    if until is None:
        return False
    left = (until - clock()).total_seconds()
    # A lease further out than one install could ever take was written before a clock correction:
    # it is abandoned, and must not hold restarts back for the size of the clock error.
    return 0 < left <= LEASE_S


def _records(state):
    """tool_updates as a dict, recreated if a stale writer dropped it."""
    records = state.data.get('tool_updates')
    if not isinstance(records, dict):
        records = state.data['tool_updates'] = {}
    return records


def _record(state, tool):
    records = _records(state)
    if not isinstance(records.get(tool), dict):
        records[tool] = {}
    return records[tool]


def run_updates(ctx, *, runner=_run_tree, clock=now, which=context.which_tool,
                realpath=os.path.realpath, home=None, notify=None):
    """Reserve under the store lock, then check/install outside it. Failures stay in state only."""
    for tool in ('claude', 'codex'):
        at = clock()
        with ctx.locked():
            state = ctx.load_state()
            if not state.settings().get('update_tools', True):
                return
            previous = _record(state, tool)
            stamp = previous.get('checked_at')
            checked_at = parse_iso(stamp) if isinstance(stamp, str) else None
            # A check stamped in the future came from a clock that has since been corrected.
            if checked_at and 0 <= (at - checked_at).total_seconds() < CHECK_INTERVAL_S:
                continue
            record = {key: previous.get(key) for key in
                      ('installed', 'latest', 'method', 'error', 'updated_at')}
            record.update(checked_at=iso(at), error=None)
            _records(state)[tool] = record
            state.save()
        upgraded = False
        try:
            binary = which(tool)
            method = install_method(tool, binary, realpath=realpath, home=home)
            record.update(method=method)
            found = check(tool, binary_path=binary, runner=runner, which=which,
                          realpath=realpath, home=home) if binary else None
            if found:
                record.update(installed=found.installed, latest=found.latest)
                if found.available:
                    # A settings click during a slow check takes effect before installation.
                    with ctx.locked():
                        fresh = ctx.load_state()
                        enabled = fresh.settings().get('update_tools', True)
                        if enabled:
                            # A short lease survives an app crash without blocking sessions forever.
                            _record(fresh, tool)['installing_until'] = iso(
                                clock() + timedelta(seconds=LEASE_S))
                            fresh.save()
                    if enabled:
                        upgraded = upgrade(tool, checked=found, binary_path=binary, runner=runner,
                                           which=which, realpath=realpath, home=home)
                        if upgraded:
                            record.update(installed=found.latest, updated_at=iso(clock()))
        except Exception as exc:
            record['error'] = (str(exc) if isinstance(exc, ToolUpdateError)
                               else f'{type(exc).__name__} during tool maintenance')
        try:
            with ctx.locked():
                state = ctx.load_state()
                _records(state)[tool] = record
                state.save()
        except Exception:
            pass  # one tool's bookkeeping failure must not stop the other tool's maintenance
        if upgraded and notify:
            try:
                notify(f'{"claude code" if tool == "claude" else tool} updated to {record["installed"]}')
            except Exception:
                pass  # A notification failure must not repeat a successful installation.


_WORKER_LOCK = threading.Lock()


def start_updates(ctx, *, notify=None, thread_factory=threading.Thread, worker=run_updates):
    """Timer entry point: one daemon worker, reserved before launch, never from usage polling."""
    if not _WORKER_LOCK.acquire(blocking=False):
        return False
    try:
        if not ctx.load_state().settings().get('update_tools', True):
            _WORKER_LOCK.release()
            return False
        def work():
            try:
                worker(ctx, notify=notify)
            except Exception:
                pass  # Maintenance never produces an alert, even when the store is unavailable.
            finally:
                _WORKER_LOCK.release()
        thread_factory(target=work, daemon=True).start()
        return True
    except Exception:
        _WORKER_LOCK.release()
        return False
