"""Local, self-contained launcher; owns only processes it creates."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import webbrowser

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / 'cloud_director'
OPENER = build_opener(ProxyHandler({}))


def read_json(url):
    try:
        with OPENER.open(url, timeout=3) as response:
            value = json.load(response)
            return value if isinstance(value, dict) else None
    except (URLError, OSError, ValueError):
        return None


def free_port():
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))
        return server.getsockname()[1]


def environment():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('PYTHON', 'CONDA', 'VIRTUAL_ENV'))}
    env.update(PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1',
               NO_PROXY='127.0.0.1,localhost')
    env['PATH'] = str(ROOT / 'tools/ffmpeg/bin') + os.pathsep + env.get('PATH', '')
    env['FFMPEG_BINARY'] = str(ROOT / 'tools/ffmpeg/bin/ffmpeg.exe')
    env['FFPROBE_BINARY'] = str(ROOT / 'tools/ffmpeg/bin/ffprobe.exe')
    env['IMAGEIO_FFMPEG_EXE'] = env['FFMPEG_BINARY']
    return env


def comfy_command(port, cpu=False):
    command = [str(ROOT / 'python_embeded/python.exe'), '-B', '-s',
               str(ROOT / 'ComfyUI/main.py'), '--windows-standalone-build',
               '--listen', '127.0.0.1', '--port', str(port), '--disable-auto-launch']
    return command + (['--cpu'] if cpu else [])


def wait_ready(url, process, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('服务提前退出，请查看 cloud_director/logs 日志。')
        result = read_json(url)
        if result is not None:
            return result
        time.sleep(0.5)
    raise RuntimeError('等待服务超时，请查看 cloud_director/logs 日志。')


def verify_identity(info):
    if Path(info.get('package_root', '')).resolve() != ROOT:
        raise RuntimeError('服务包根目录不匹配，拒绝连接其他安装。')


def main():
    processes, handles = [], []
    try:
        logs = APP / 'logs'
        logs.mkdir(exist_ok=True)
        env = environment()
        comfy_port, app_port = free_port(), free_port()
        while app_port == comfy_port:
            app_port = free_port()
        comfy_url = f'http://127.0.0.1:{comfy_port}'
        app_url = f'http://127.0.0.1:{app_port}'
        env.update(COMFY_URL=comfy_url, PORT=str(app_port))
        handle = (logs / 'comfyui.log').open('ab')
        handles.append(handle)
        print('正在启动随包 ComfyUI，首次启动请耐心等待。', flush=True)
        process = subprocess.Popen(comfy_command(comfy_port), cwd=ROOT, env=env,
                                   stdout=handle, stderr=subprocess.STDOUT)
        processes.append(process)
        verify_identity(wait_ready(comfy_url + '/cloud-director-package', process, 600))
        wait_ready(comfy_url + '/system_stats', process, 60)
        handle = (logs / 'web.log').open('ab')
        handles.append(handle)
        process = subprocess.Popen([str(ROOT / 'python_embeded/python.exe'), '-B', '-s', '-u',
                                    str(APP / 'backend.py')], cwd=ROOT, env=env,
                                   stdout=handle, stderr=subprocess.STDOUT)
        processes.append(process)
        info = wait_ready(app_url + '/api/status', process, 60)
        verify_identity(info)
        if not info.get('connected') or info.get('comfyUrl') != comfy_url:
            raise RuntimeError('Web 后端连接身份验证失败。')
        webbrowser.open(app_url)
        print('云导台已就绪：' + app_url, flush=True)
        print('请保留此窗口。按 Ctrl+C 仅关闭本窗口启动的服务。', flush=True)
        while all(p.poll() is None for p in processes):
            time.sleep(1)
        raise RuntimeError('子服务已退出，请查看日志。')
    except KeyboardInterrupt:
        print('\n正在关闭本次启动的服务。')
        return 0
    except (OSError, RuntimeError) as exc:
        print('启动失败：' + str(exc))
        return 1
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=15)
        for handle in handles:
            handle.close()


if __name__ == '__main__':
    sys.exit(main())
