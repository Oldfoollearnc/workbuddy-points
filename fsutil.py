# -*- coding: utf-8 -*-
"""文件写入的小工具。

只解决一件事：**别让"写文件写到一半"被读到**。

`open(path, "w")` 会立刻把目标文件截断成 0 字节，接着 `json.dump` 是分块写的。
本地刷新和定时扫描是两条线程，读的那一刻很可能正好落在中间，于是读到
`{"ver": 5, "home": "C:\\..."` 这样的半截 JSON —— 日志里的
`cache read error: Expecting ',' delimiter` 就是这么产生的。

做法：写到同目录的唯一临时文件，`fsync` 落盘，再 `os.replace` 原子替换。
Windows 上同卷的 `os.replace` 是原子的，读到的要么是旧文件、要么是新文件。
同一路径的写入再用进程内锁串行化，避免两个线程互相踩同一个 .tmp。
"""
import json
import os
import tempfile
import threading
import time

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _path_lock(path):
    key = os.path.abspath(path)
    if os.name == "nt":
        key = key.lower()
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def save_json(path, data, indent=None):
    """原子写 JSON。失败会抛异常，由调用方决定是否吞掉。"""
    with _path_lock(path):
        folder = os.path.dirname(path) or "."
        os.makedirs(folder, exist_ok=True)
        # 先整串序列化再写：json.dump 走纯 Python 的 iterencode，写 3.7MB 的用量缓存
        # 要近半秒；json.dumps 在无缩进时走 C 编码器，快近一个数量级。
        text = json.dumps(data, ensure_ascii=False, indent=indent)
        fd, tmp = tempfile.mkstemp(
            prefix=os.path.basename(path) + ".", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass          # 某些网络盘不支持 fsync，忽略即可
            # Windows 上如果目标文件正被读（Python 的 open 不带 FILE_SHARE_DELETE），
            # os.replace 会抛 PermissionError。读只持续几毫秒，重试几次就过去了。
            for _ in range(6):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    time.sleep(0.03)
            # 极端情况：一直被占用。退回直接覆盖 —— 宁可冒着被读到半截的风险，
            # 也不能让这次的数据完全不落盘（读端本身有解析失败兜底）。
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def load_json(path, default=None, retries=2):
    """读 JSON；文件不存在或损坏都返回 default。

    偶发解析失败多半是"写端正好在替换文件"，隔几十毫秒重读一次通常就好了
    （Windows 上写端口按 `os.replace` 失败时会退回直接覆盖，那一瞬间可能被读端撞上）。
    """
    for attempt in range(retries + 1):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except Exception:
            if attempt >= retries:
                return default
            time.sleep(0.05)
