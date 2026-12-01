"""Fixed owner-UID dependency recipes and persistent, bounded repair progress."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import select
import signal
import shutil
import subprocess
import sys
import tempfile
import time

PACKAGE = Path('/etc/codex/extensions/browser-package')
BIN = Path('/runtime/codex/bin')
IMAGEGEN = Path('/etc/codex/bin/hnm-imagegen')
MODEL = Path('/runtime/codex/model.json')
BROWSERS = ('chromium', 'chromium-browser', 'google-chrome', 'microsoft-edge')


def run(command, timeout=30, env=None):
    process = None
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env=env, start_new_session=True)
        deadline = time.monotonic() + timeout
        result = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                return False, b''
            chunk = os.read(process.stdout.fileno(), 65537 - len(result))
            if not chunk:
                return process.wait(timeout=max(.1, deadline - time.monotonic())) == 0, bytes(result)
            result.extend(chunk)
            if len(result) > 65536:
                return False, b''
    except (OSError, subprocess.SubprocessError):
        return False, b''
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            process.stdout.close()


def node_ready():
    executable = shutil.which('node')
    if not executable:
        return False
    success, value = run([executable, '--version'], timeout=5)
    try:
        return success and int(value.decode().strip().lstrip('v').split('.')[0]) >= 22
    except (ValueError, UnicodeError):
        return False


def browser_ready(root=None):
    for name in BROWSERS:
        executable = shutil.which(name)
        if not executable:
            continue
        fingerprint = str(Path(executable).resolve()) + ':' + str(Path(executable).stat().st_mtime_ns)
        if (PACKAGE / 'manifest.json').is_file():
            fingerprint += ':' + str((PACKAGE / 'manifest.json').stat().st_mtime_ns)
        proof = root / 'browser-capability.json' if root else None
        if proof and proof.is_file() and not proof.is_symlink() and proof.stat().st_size < 4096:
            try:
                previous = json.loads(proof.read_text())
                if previous.get('fingerprint') == fingerprint and 0 <= time.time() - previous['checkedAt'] < 3600:
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        success, value = run([executable, '--headless', '--no-sandbox', '--disable-dev-shm-usage',
                              '--dump-dom', 'data:text/html,<title>hnm-browser-ready</title>'], timeout=15)
        if success and b'<title>hnm-browser-ready</title>' in value:
            if proof:
                descriptor, temporary = tempfile.mkstemp(prefix='.browser-', dir=root)
                with os.fdopen(descriptor, 'w') as output:
                    json.dump({'fingerprint': fingerprint, 'checkedAt': time.time()}, output)
                os.replace(temporary, proof)
            return True
    return False


def image_ready(root):
    try:
        proof = root / 'image-capability.json'
        if proof.is_symlink() or proof.stat().st_size > 4096 or not IMAGEGEN.is_file():
            return False
        value = json.loads(proof.read_text())
        return (value.get('fingerprint') == hashlib.sha256(MODEL.read_bytes()).hexdigest()
                and value.get('ok') is True and 0 <= time.time() - value['checkedAt'] < 86400)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def check_image(root):
    if image_ready(root):
        return True
    success, output = run([sys.executable, str(IMAGEGEN), '--check'], timeout=150)
    return success and image_ready(root)


def save(root, value):
    descriptor, name = tempfile.mkstemp(prefix='.repair-', dir=root)
    try:
        with os.fdopen(descriptor, 'w') as output:
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, root / 'dependency-repair.json')
    finally:
        Path(name).unlink(missing_ok=True)


def progress(root):
    target = root / 'dependency-repair.json'
    try:
        if target.is_symlink() or target.stat().st_size > 16384:
            return None
        value = json.loads(target.read_text())
        if value.get('state') in ('queued', 'running') and time.time() - value.get('updatedAt', 0) > 600:
            value.update(state='failed', message='处理进程已中断或超时，请重试。')
        return value
    except (OSError, ValueError, TypeError):
        return None


def start(root, helper):
    previous = progress(root)
    if previous and previous.get('state') in ('queued', 'running'):
        return previous
    value = {'state': 'queued', 'message': '正在检查并准备当前容器的依赖…', 'steps': [], 'updatedAt': time.time()}
    save(root, value)
    try:
        subprocess.Popen([sys.executable, '-I', '-B', str(helper), '--repair-dependencies'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    except OSError:
        value.update(state='failed', message='无法启动依赖处理，请重试。')
        save(root, value)
    return value


def enable_browser():
    try:
        manifest = json.loads((PACKAGE / 'manifest.json').read_text())
        if manifest.get('architecture') != platform.machine() or not (PACKAGE / 'usr/lib/chromium/chromium').is_file():
            return False
        BIN.mkdir(parents=True, exist_ok=True)
        launcher = BIN / 'chromium'
        content = '#!/bin/sh\nexec /usr/local/bin/python -I -B /etc/codex/extensions/dependencies.py --browser "$@"\n'
        if launcher.exists() or launcher.is_symlink():
            if launcher.is_symlink() or launcher.read_text() != content:
                return False
        else:
            descriptor = os.open(launcher, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
            with os.fdopen(descriptor, 'w') as output:
                output.write(content)
        return browser_ready()
    except (OSError, ValueError, TypeError):
        return False


def enable_node():
    try:
        executable = PACKAGE / 'node'
        if not executable.is_file():
            return False
        success, version = run([str(executable), '--version'], timeout=5)
        if not success or int(version.decode().strip().lstrip('v').split('.')[0]) < 22:
            return False
        BIN.mkdir(parents=True, exist_ok=True)
        target = BIN / 'node'
        content = '#!/bin/sh\nexec /etc/codex/extensions/browser-package/node "$@"\n'
        if target.exists() or target.is_symlink():
            return False
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
        with os.fdopen(descriptor, 'w') as output:
            output.write(content)
        return node_ready()
    except (OSError, ValueError, UnicodeError):
        return False


def repair(root, items):
    descriptor = os.open(root / 'dependency-repair.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        value = {'state': 'running', 'message': '正在检查依赖…', 'steps': [], 'updatedAt': time.time()}
        active = [item for item in items if item.get('enabled')]
        recipes = []
        if any(item['name'] == 'design-taste-frontend' for item in active):
            recipes.extend([('Node.js 22+', lambda: node_ready() or enable_node(), 'Node.js 22+ 自动准备失败，请联系平台维护运行依赖包。'),
                            ('浏览器', lambda: browser_ready() or enable_browser(), '浏览器启用或启动检查失败，请重试；持续失败请联系平台维护依赖包。')])
        if any(item['name'].startswith('imagegen-') for item in active):
            recipes.append(('图像生成', lambda: check_image(root),
                            '当前上游图像生成验证未通过，请检查已应用模型的生图支持、授权和额度。'))
        try:
            for name, recipe, failure in recipes:
                step = {'name': name, 'state': 'running', 'message': '正在检查并处理…'}
                value['steps'].append(step)
                value.update(message='正在处理：' + name, updatedAt=time.time())
                save(root, value)
                success = recipe()
                step.update(state='completed' if success else 'unresolved', message='已验证可用' if success else failure)
                value['updatedAt'] = time.time()
                save(root, value)
            unresolved = any(step['state'] != 'completed' for step in value['steps'])
            value.update(state='failed' if unresolved else 'completed',
                         message='部分依赖尚未解决，请查看下方原因后重试。' if unresolved else '依赖已处理并验证完成。', updatedAt=time.time())
        except Exception:
            value.update(state='failed', message='依赖处理未完成，请重试；已完成的部分会保留。', updatedAt=time.time())
        save(root, value)


def launch_browser():
    environment = dict(os.environ)
    libraries = [PACKAGE / path for path in ('usr/lib/x86_64-linux-gnu', 'usr/lib/x86_64-linux-gnu/pulseaudio',
                                             'usr/lib/aarch64-linux-gnu', 'usr/lib/aarch64-linux-gnu/pulseaudio', 'usr/lib/chromium')]
    environment['LD_LIBRARY_PATH'] = ':'.join(str(path) for path in libraries)
    environment['FONTCONFIG_PATH'] = str(PACKAGE / 'etc/fonts')
    environment['FONTCONFIG_FILE'] = '/etc/codex/extensions/browser-fonts.conf'
    environment['GSETTINGS_SCHEMA_DIR'] = str(PACKAGE / 'usr/share/glib-2.0/schemas')
    executable = PACKAGE / 'usr/lib/chromium/chromium'
    os.execve(executable, [str(executable), '--no-sandbox', '--disable-dev-shm-usage', *sys.argv[2:]], environment)


if __name__ == '__main__' and sys.argv[1:2] == ['--browser']:
    launch_browser()
