"""Background downloads of the supported Whisper models."""
import atexit
import os
import shutil
import subprocess
import sys
import threading
import uuid
from portable_paths import source_dir

_lock = threading.RLock()
_tasks = {}


def _size(path):
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _refresh(task):
    proc = task['_process']
    if task['state'] == 'downloading' and proc.poll() is not None:
        task['state'] = ('cancelled' if task['_cancelled'] else
                         'done' if proc.returncode == 0 else 'failed')
        task['message'] = ('下载完成' if task['state'] == 'done' else
                           '已取消，可重试续传' if task['state'] == 'cancelled' else
                           '下载失败，请查看 ' + task.get('logFile', '下载日志') + ' 后重试')
    return {k: v for k, v in task.items() if not k.startswith('_')} | {
        'bytes': _size(task['_path'])}


def status():
    with _lock:
        return [_refresh(t) for t in _tasks.values()]


def start(root, model, jobs, path_is_safe):
    catalog = {m['id']: m for m in jobs.WHISPER_MODEL_CATALOG}
    if not isinstance(model, str) or model not in catalog:
        raise ValueError('不支持的模型')
    root = os.path.abspath(root)
    target = os.path.join(root, 'models', 'faster-whisper-' + model)
    script = os.path.join(source_dir(root), 'download_model.py')
    if not path_is_safe(root, target):
        raise ValueError('模型目录包含符号链接或目录联接')
    if os.path.isdir(target):
        for base, dirs, files in os.walk(target, followlinks=False):
            for name in dirs + files:
                if not path_is_safe(root, os.path.join(base, name)):
                    raise ValueError('模型目录包含符号链接或目录联接')
    if not os.path.isfile(script):
        raise ValueError('找不到模型下载脚本')
    with _lock:
        for task in _tasks.values():
            if _refresh(task)['state'] == 'downloading':
                raise ValueError('已有模型正在下载，请等待完成或取消')
        existing = _tasks.get(model)
        if existing and _refresh(existing)['state'] == 'downloading':
            raise ValueError('该模型正在下载')
        if jobs._model_complete(target, model):
            raise ValueError('该模型已下载完整')
        free = shutil.disk_usage(root).free
        required = max(0, catalog[model]['minBytes'] - _size(target)) + 512 * 1024**2
        if free < required:
            raise ValueError('磁盘空间不足，请释放空间后重试')
        python = (sys.executable if os.environ.get('CLASSNOTE_CODE_ROOT') else
                  os.path.join(root, '.venv', 'Scripts', 'python.exe'))
        if not os.path.isfile(python):
            python = sys.executable
        log_dir = os.path.join(root, '.cache', 'model-downloads')
        log_rel = os.path.join('.cache', 'model-downloads', model + '-' + uuid.uuid4().hex + '.log')
        log_path = os.path.join(root, log_rel)
        if not path_is_safe(root, log_path):
            raise ValueError('下载日志目录包含链接')
        os.makedirs(log_dir, exist_ok=True)
        with open(log_path, 'xb') as log:
            proc = subprocess.Popen([python, '-u', script, '--model', model, '--out', target],
                                    cwd=root, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        task = {'model': model, 'state': 'downloading', 'message': '正在下载，可稍后刷新查看',
                'logFile': log_rel,
                'totalBytes': catalog[model]['minBytes'],
                '_process': proc, '_path': target, '_cancelled': False}
        _tasks[model] = task
        return _refresh(task)


def cancel(model):
    if not isinstance(model, str):
        raise ValueError('不支持的模型')
    with _lock:
        task = _tasks.get(model)
        if not task or _refresh(task)['state'] != 'downloading':
            raise ValueError('该模型没有正在运行的下载')
        task['_cancelled'] = True
        task['_process'].terminate()
        return _refresh(task)


@atexit.register
def _stop_downloads():
    with _lock:
        for task in _tasks.values():
            proc = task['_process']
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                    except OSError:
                        pass


def delete(root, model, jobs, path_is_safe):
    catalog = {m["id"] for m in jobs.WHISPER_MODEL_CATALOG}
    if not isinstance(model, str) or model not in catalog:
        raise ValueError("不支持的模型")
    root = os.path.abspath(root)
    target = os.path.join(root, "models", "faster-whisper-" + model)
    with _lock:
        for task in _tasks.values():
            if task["model"] == model and _refresh(task)["state"] == "downloading":
                raise ValueError("模型正在下载，请先取消下载")
        with jobs._LOCK:
            if not path_is_safe(root, target):
                raise ValueError("模型目录包含符号链接或目录联接")
            if not os.path.isdir(target):
                raise ValueError("模型目录不存在")
            for base, dirs, files in os.walk(target, followlinks=False):
                for name in dirs + files:
                    if not path_is_safe(root, os.path.join(base, name)):
                        raise ValueError("模型目录包含符号链接或目录联接")
            target_real = os.path.normcase(os.path.realpath(target))
            for record in jobs._JOBS.values():
                if record.get("state") not in (jobs.STATE_QUEUED, jobs.STATE_RUNNING):
                    continue
                selected = record.get("_model") or jobs._configured_whisper_model(root)
                selected_path = os.path.normcase(os.path.realpath(
                    jobs._model_path(record.get("_root") or root, selected)))
                if selected_path == target_real:
                    raise ValueError("模型正在被排队或运行中的任务使用")
            shutil.rmtree(target)
            _tasks.pop(model, None)
    return {"deleted": True, "model": model}
