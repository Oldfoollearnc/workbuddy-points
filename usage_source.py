# -*- coding: utf-8 -*-
"""
WorkBuddy 真实用量数据源

数据来源（本机，只读）
----------------------
1. %USERPROFILE%\\.workbuddy\\projects\\<project>\\<session>.jsonl
   每次模型调用的 providerData.rawUsage.credit = 该次真实积分消耗，
   同时带 model / timestamp / cwd / usage(totalTokens) / 工具名。
2. %USERPROFILE%\\.workbuddy\\workbuddy.db  session_usage 表
   credit_json: {conversationRequestId: credit}，用于校验与补全。

余额说明
--------
本机记录只有"消耗"，没有账号额度余额。因此额度由使用者在设置里填写
（总额度 + 周期起止），可用余额 = 总额度 - 周期内累计消耗；未配置时
界面显示"本周期消耗"而不是编造一个余额。
"""
import datetime as dt
import html
import json
import os
import threading
import time
from collections import defaultdict

import hashlib

import app_paths
import fsutil
import data_source
import logutil

HOME = os.path.expanduser("~")
# 数据目录不再写死：由 data_source 解析（手动指定 > 环境变量 > 自动探测）
# 这样在公司电脑上把数据放在 D 盘或网络盘时也能读到，见 docs/本地数据源方案.md
CONFIG_PATH = app_paths.data_path("points_config.json")
CACHE_PATH = app_paths.data_path(".cache", "usage.json")
# 本机台账：每天一行（消耗 / 次数），只增不减。
# 为什么要它：本机消耗读的是 WorkBuddy 的会话 JSONL，那批文件被清理或换机后历史就没了；
# 自己记一份，才不会出现"上个月明明用了 8000 分，现在只剩 3000"。
LEDGER_PATH = app_paths.data_path("usage-ledger.json")
# 项目别名：会话目录名（cwd 的 basename）→ 自定义显示名。
# 只影响展示与聚合时的分组名，原始 JSONL 一个字节都不动。
ALIAS_PATH = app_paths.data_path("aliases.json")
LOG_PATH = app_paths.data_path("logs", "app.log")
# v5：缓存从"聚合结果快照"改成"按文件的逐笔记录 + 已读字节偏移"。
# 这样 refresh 只需要从上次读到的位置往后读新增字节，不用每次重扫全部会话文件。
CACHE_VER = 6


def log(msg):
    logutil.log(LOG_PATH, msg, "usage")


_ledger_lock = threading.Lock()


def _load_aliases():
    """读项目别名表 {原名: 显示名}。坏了就当没有，不影响取数。"""
    try:
        d = fsutil.load_json(ALIAS_PATH, {}) or {}
        return {str(k): str(v) for k, v in d.items() if k and v}
    except Exception:
        return {}


def _merge_ledger(by_day, by_day_req, now):
    """把本次聚合到的每日消耗并进本机台账，返回台账里的 {日期: {points, calls}}。

    只增不减：同一天这次算出来的值比历史小（分页失败、缓存半截），保留大的那个。
    没有变化就不写盘，避免每 30 秒刷新一次都落一次 IO。
    """
    with _ledger_lock:
        led = fsutil.load_json(LEDGER_PATH, {}) or {}
        if not isinstance(led, dict):
            led = {}
        days = led.get("days") if isinstance(led.get("days"), dict) else {}
        # 「清空台账」不是删文件：留一个 resetAt，之后只记这一天及以后的数据，
        # 否则下一次刷新会立刻用 JSONL 把历史重建回来，等于没清。
        reset_at = str(led.get("resetAt") or "")
        changed = False
        if reset_at:
            kept = {k: v for k, v in days.items()
                    if isinstance(k, str) and k >= reset_at and isinstance(v, dict)}
            if len(kept) != len(days):
                days = kept
                changed = True
        for d, v in by_day.items():
            key = d.isoformat()
            if reset_at and key < reset_at:
                continue
            old = days.get(key) or {}
            old_pts = float(old.get("points") or 0)
            old_calls = int(old.get("calls") or 0)
            pts = round(max(old_pts, float(v or 0)), 2)
            calls = max(old_calls, int(by_day_req.get(d, 0)))
            if pts != old_pts or calls != old_calls:
                days[key] = {"points": pts, "calls": calls}
                changed = True
        if changed:
            led["days"] = days
            led["updated"] = now.strftime("%Y-%m-%d %H:%M:%S")
            try:
                fsutil.save_json(LEDGER_PATH, led)
            except Exception as e:
                log(f"ledger save failed: {e}")
        return days


def clear_ledger():
    """清空本机台账历史：留 resetAt，只保留今天起的数据（与后台合并共用锁）。"""
    with _ledger_lock:
        reset_at = dt.date.today().isoformat()
        fsutil.save_json(LEDGER_PATH, {"days": {}, "resetAt": reset_at})
        return reset_at


def ledger_info():
    """给设置页看的台账概况。"""
    with _ledger_lock:
        led = fsutil.load_json(LEDGER_PATH, {}) or {}
    if not isinstance(led, dict):
        led = {}
    days = led.get("days") if isinstance(led.get("days"), dict) else {}
    reset_at = str(led.get("resetAt") or "")
    if reset_at:
        days = {k: v for k, v in days.items() if isinstance(k, str) and k >= reset_at}
    size = 0
    try:
        size = os.path.getsize(LEDGER_PATH)
    except OSError:
        pass
    return {"days": len(days), "bytes": size,
            "first": min(days) if days else "", "last": max(days) if days else "",
            "updated": led.get("updated") or "", "path": LEDGER_PATH}

MODEL_NAMES = {
    "deepseek-v4.1-flash": "DeepSeek-V4.1-Flash",
    "deepseek-v3.2": "DeepSeek-V3.2",
    "hy3": "混元 Hy3",
    "hunyuan": "混元",
    "claude-sonnet-4.5": "Claude Sonnet 4.5",
    "claude-opus-4.1": "Claude Opus 4.1",
    "gpt-5": "GPT-5",
    "gemini-2.5-pro": "Gemini 2.5 Pro",
}

TOOL_GROUPS = {
    "Read": "文件读取", "Write": "文件写入", "Edit": "文件编辑", "MultiEdit": "文件编辑",
    "Bash": "命令执行", "PowerShell": "命令执行", "Glob": "文件检索", "Grep": "内容检索",
    "WebSearch": "联网检索", "WebFetch": "网页抓取",
    "ImageGen": "图像生成", "VideoGen": "视频生成", "present_files": "文件交付",
    "Agent": "子任务编排", "TaskCreate": "任务管理", "Skill": "技能调用",
    "__default__": "工具调用",
}

TONE_ORDER = ["c1", "c2", "c3", "c4", "c5", "c6"]


def _load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}

    def _f(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    def _i(v):
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    # 逐字段容错：cover_days 坏了不能把额度/周期一起清成 0
    return {
        "total": _f(cfg.get("total")),
        "cycle_start": str(cfg.get("cycle_start") or ""),
        "cycle_end": str(cfg.get("cycle_end") or ""),
        "cover_days": _i(cfg.get("cover_days")),
    }


def save_config(total, cycle_start, cycle_end):
    keep = _load_config()
    cfg = {"total": float(total or 0), "cycle_start": cycle_start or "",
           "cycle_end": cycle_end or "", "cover_days": keep.get("cover_days") or 0}
    # 原子写：这个文件会被后台每次聚合的 _load_config() 读，
    # 直接 open(w) 先截断，读端正好落到中间就会把额度当 0（本周期已用瞬间归零）。
    fsutil.save_json(CONFIG_PATH, cfg, indent=2)
    return cfg


def save_cover_days(days):
    """统计覆盖天数：0 = 全部记录；N = 只聚合最近 N 天（额度周期不受影响）。"""
    cfg = _load_config()
    try:
        days = max(0, int(days or 0))
    except (TypeError, ValueError):
        days = 0
    out = {"total": cfg["total"], "cycle_start": cfg["cycle_start"],
           "cycle_end": cfg["cycle_end"], "cover_days": days}
    fsutil.save_json(CONFIG_PATH, out, indent=2)     # 同 save_config：不能被读端看到半截
    return out


def _friendly_model(raw):
    if not raw:
        return "未知模型"
    key = raw.lower()
    if key in MODEL_NAMES:
        return MODEL_NAMES[key]
    return raw[0].upper() + raw[1:]


def _tool_group(name, typ, role):
    if not name:
        return "对话生成" if role == "assistant" else "其他调用"
    return TOOL_GROUPS.get(name, TOOL_GROUPS["__default__"])


def _mix(points_map, total):
    """按消耗排序并补充占比"""
    items = sorted(points_map.items(), key=lambda kv: -kv[1])
    out = []
    for i, (name, val) in enumerate(items):
        out.append({
            "name": name,
            "points": round(val, 2),
            "share": (val / total) if total else 0,
            "tone": TONE_ORDER[i % len(TONE_ORDER)],
        })
    return out


def _head_sig(path, n=4096):
    """文件头指纹：读前 4KB 做哈希，用来区分"末尾追加"和"整文件被重写"。

    mtime/size 都相同或变大，也可能是压缩、备份覆盖、客户端重建文件；
    这时候 offset 已经不在行边界，继续增量读会丢掉前半段记录。
    512 字节太短：首行是一条带长 prompt 的事件时，头和正文前半段几乎不变，
    重写后指纹照样相同，还是会被当成"追加"。
    """
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read(n)).hexdigest()[:16]
    except Exception:
        return ""


def _at_line_start(path, offset):
    """快照里的读取偏移是否仍在行首。

    文件被重写但高位不变时，head 指纹可能没变；
    从旧 offset 继续读会从半截 JSON 开始，这一小步能把它拦住。
    """
    if offset <= 0:
        return True
    try:
        with open(path, "rb") as f:
            f.seek(offset - 1)
            return f.read(1) == b"\n"
    except OSError:
        return False


def _scan_file(path, offset=0):
    """从 offset 起增量解析一个 jsonl，返回 (records, 新偏移)。

    只消费到最后一个换行符为止：会话正在写入时最后一行可能只写了一半，
    留在下一轮再读，避免把半截 JSON 当损坏行永久跳过。
    """
    base = max(0, int(offset or 0))
    try:
        with open(path, "rb") as f:
            f.seek(base)
            buf = f.read()
    except OSError as e:
        log(f"read {path} failed: {e}")
        return [], base
    if not buf:
        return [], base
    end = buf.rfind(b"\n")
    if end < 0:
        return [], base                     # 只有半行，等下次

    out = []
    for raw in buf[:end + 1].split(b"\n"):
        # 两段字节预筛都在 C 层完成，绝大多数对话/工具输出行不必进 json.loads
        if not raw or b'"credit"' not in raw or b'"rawUsage"' not in raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            continue
        pd = obj.get("providerData") or {}
        ru = pd.get("rawUsage") or {}
        if "credit" not in ru:
            continue
        ts = obj.get("timestamp")
        if not ts:
            continue
        try:
            ts = int(float(ts))
        except (TypeError, ValueError):
            continue                    # 时间戳格式不认识：跳过这一条，别让整次扫描崩掉
        try:
            credit = float(ru.get("credit") or 0)
        except (TypeError, ValueError):
            credit = 0.0
        usage = pd.get("usage") or {}
        tokens = usage.get("totalTokens") or ru.get("total_tokens") or 0
        try:
            tokens = int(float(tokens or 0))
        except (TypeError, ValueError):
            tokens = 0
        model = pd.get("model") or ""
        tool = obj.get("name") or ""
        # 去重键：优先 messageId / id，缺失时退回"内容指纹"。
        # 旧实现 mid 为 None 时，第一条之后的所有无 id 记录都会被判成重复丢掉。
        mid = pd.get("messageId") or obj.get("id") or "%s|%s|%s|%s" % (ts, model, credit, tool)
        out.append({
            "mid": str(mid),
            "ts": ts,
            "credit": credit,
            "model": model,
            "tokens": tokens,
            "cwd": obj.get("cwd") or "",
            "tool": tool,
            "type": obj.get("type") or "",
            "role": obj.get("role") or "",
        })
    return out, base + end + 1


def _monthday_to_date(md, today):
    """把 "MM-DD" 还原成日期：跨年时按"不晚于今天"推断年份。"""
    try:
        m, d = (int(x) for x in str(md).split("-"))
    except (TypeError, ValueError):
        return None
    for y in (today.year, today.year - 1):
        try:
            cand = dt.date(y, m, d)
        except ValueError:
            return None
        if cand <= today:
            return cand
    return None


class UsageService:
    def __init__(self):
        self._data = None
        self._lock = threading.Lock()
        # 构建锁：主窗与小窗各自每 60 秒调一次 refresh_usage，两个 js_api 线程
        # 会同时 _build_safe 扫同一个目录、互相覆盖缓存。拿不到就复用现有结果。
        self._build_lock = threading.Lock()
        self._thread = None
        self._started_at = 0
        self._rev = 0
        self._agg_sig = None
        self._file_sig = None
        self.source = data_source.resolve()   # 最近一次解析到的数据目录

    # ---------- 对外 ----------

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._build_safe, name="usage", daemon=True)
        self._thread.start()

    def get(self, wait=12):
        deadline = time.time() + wait
        while time.time() < deadline:
            with self._lock:
                if self._data is not None:
                    return self._data
            time.sleep(0.05)
        # 超时：返回空壳，避免界面卡死
        with self._lock:
            return self._data or self._empty()

    def refresh(self):
        # 不再 force：_build 内部按文件 (mtime,size) 增量读，只有变动的文件才重新解析。
        # 以前这里强制全量重扫，127MB 会话目录每次约 0.6s，且随历史线性变慢。
        # 用户主动刷新（保存配置/别名）：尽量等当前构建结束，
        # 不要拿上一次的旧数据当成“已生效”。
        self._build_safe(wait=5)
        return self.get(3)

    def get_since(self, rev=None):
        """按版本号取数据：前端 60 秒刷新时，没变化就只回一个很小的 unchanged。"""
        data = self.get(3)
        if rev is not None:
            try:
                if int(rev) == int((data.get("meta") or {}).get("rev") or -1):
                    return {"unchanged": True,
                            "rev": (data.get("meta") or {}).get("rev")}
            except Exception:
                pass
        return data

    def refresh_since(self, rev=None):
        self._build_safe(wait=5)
        return self.get_since(rev)

    def clear_cache(self):
        """删掉解析缓存（.cache/usage.json）：换过数据目录、或缓存与记录对不上时用。

        删完不必自己重建，下一次 refresh() 发现缓存不在就会全量读一遍（会慢 1 秒左右）。
        """
        try:
            # 清掉内存里的快捷缓存签名，下一次刷新才会真正重扫并重建磁盘缓存
            self._agg_sig = None
            self._file_sig = None
            if os.path.exists(CACHE_PATH):
                os.remove(CACHE_PATH)
                return True
            return False
        except Exception:
            return False

    def cache_size(self):
        try:
            return os.path.getsize(CACHE_PATH)
        except Exception:
            return 0

    # ---------- 构建 ----------

    def _build_safe(self, force=False, wait=0):
        got = (self._build_lock.acquire(timeout=wait) if wait > 0
               else self._build_lock.acquire(blocking=False))
        if not got:
            # 已经有一次构建在跑（另一个窗口刚触发）：直接返回现有结果，
            # 让调用方 get() 去等那一次，别两倍 IO 扫同一个目录。
            log("build skipped: another build in progress")
            return
        try:
            try:
                data = self._build(force)
            except Exception as e:
                data = self._empty()
                data["meta"]["error"] = str(e)
            with self._lock:
                self._data = data
        finally:
            self._build_lock.release()

    def _empty(self):
        now = dt.datetime.now()
        daily = []
        for i in range(29, -1, -1):
            d = now.date() - dt.timedelta(days=i)
            daily.append({"date": d.strftime("%m-%d"),
                          "weekday": "日一二三四五六"[d.isoweekday() % 7],
                          "consumed": 0, "earned": 0, "balance": 0, "calls": 0, "tokens": 0})
        src = getattr(self, "source", None) or {}
        return {
            "meta": {"now": now.isoformat(), "updated": now.strftime("%H:%M"),
                     "updatedFull": now.strftime("%m-%d %H:%M"), "nowHour": now.hour,
                     "rev": getattr(self, "_rev", 0),
                     "source": "local", "records": 0, "days": 0, "error": None,
                     "coverDays": 0, "recordsTotal": 0, "daysTotal": 0,
                     "sourcePath": src.get("home") or "", "sourceKind": "none",
                     "sourceNote": src.get("note") or ""},
            "account": {"total": 0, "used": 0, "available": 0, "usedPct": 0,
                        "configured": False, "plan": "本机用量", "id": "本机记录",
                        "cycleEnd": now.isoformat()},
            "today": {"consumed": 0, "earned": 0, "requests": 0, "tokens": 0,
                      "avgPerRequest": 0, "deltaPct": 0},
            "hourly": [{"hour": h, "label": f"{h:02d}:00", "points": 0, "requests": 0,
                        "tokens": 0, "isFuture": h > now.hour, "isNow": h == now.hour} for h in range(24)],
            "models": [], "models30": [], "tasks": [], "projects": [], "projects7": [],
            "daily": daily, "dailyAll": [],
            "week": [{"date": "", "weekday": "", "total": 0, "values": [0, 0, 0, 0, 0], "isToday": i == 6} for i in range(7)],
            "heat": [], "heatMax": 1, "ledger": [], "recent": [], "insights": [],
            "avg7": 0, "daysLeft": 0, "peakHour": 0, "peakPoints": 0,
            "modelDefs": [], "taskDefs": [], "runOutDate": now.isoformat(),
            "ledgerTodayTotal": 0, "pctOfQuota": 0,
        }

    def _build(self, force=False):
        # 每次构建都重新解析数据目录：用户可能在设置里刚换了目录
        self.source = data_source.resolve()
        projects = self.source.get("projects") or ""
        files = []
        if projects and os.path.isdir(projects):
            for root, _dirs, names in os.walk(projects):
                for n in names:
                    if n.endswith(".jsonl"):
                        p = os.path.join(root, n)
                        try:
                            st = os.stat(p)
                        except OSError as e:
                            log(f"stat {p} failed: {e}")
                            continue
                        files.append((p, st.st_mtime, st.st_size))
        files.sort()

        now = dt.datetime.now()

        def _stamp(path):
            try:
                return os.path.getmtime(path)
            except OSError:
                return 0

        # 聚合签名：目录/日期/小时/配置/别名没变才算同一份结果。
        agg_sig = (self.source.get("home"), now.date().isoformat(), now.hour,
                   _stamp(CONFIG_PATH), _stamp(ALIAS_PATH))
        files_key = tuple(files)
        # 热路径：内存里已有结果，文件 stat 签名也没变 → 不必再读几 MB 的磁盘缓存 JSON。
        if (not force and self._data is not None
                and self._agg_sig == agg_sig
                and getattr(self, "_file_sig", None) == files_key):
            out = dict(self._data)
            meta = dict(out.get("meta") or {})
            meta["updated"] = now.strftime("%H:%M")
            meta["updatedFull"] = now.strftime("%m-%d %H:%M")
            meta["cached"] = True
            out["meta"] = meta
            return out

        cache = None if force else self._load_cache()
        if cache is not None and cache.get("home") != self.source["home"]:
            cache = None                     # 换过数据目录，旧缓存作废
        prev = (cache or {}).get("files") or {}
        stats, merged = {}, {}
        dirty = cache is None
        tail_reads = 0

        for path, mtime, size in files:
            ent = prev.get(path)
            if ent and ent.get("size") == size and abs(float(ent.get("mtime") or 0) - mtime) < 1e-6:
                # 文件没动过：直接复用上次的逐笔
                recs, offset = ent.get("records") or [], int(ent.get("offset") or 0)
                sig = ent.get("head") or _head_sig(path)
                if not ent.get("head") and sig:
                    dirty = True          # 旧缓存缺指纹：顺手补写一次，下次才能校验
            elif (ent and size >= int(ent.get("size") or 0)
                  and int(ent.get("offset") or 0) <= size
                  and mtime >= float(ent.get("mtime") or 0)):
                # 常见路径：会话文件只在末尾追加 → 只读新增的那一段。
                # 但"变长"不等于"追加"：客户端压缩/重写、或用备份覆盖时长度也可能变大，
                # 此时 offset 已不在行边界，从那里读会从半截 JSON 开始，前半段永远丢。
                # 所以先比一下文件头部指纹，变了就整文件重扫。
                sig = _head_sig(path)
                # 没有旧指纹也算"可能变了"：宁可整文件重扫一次，也不要从半行开始读
                if ((sig and ent.get("head") != sig)
                        or not _at_line_start(path, int(ent.get("offset") or 0))):
                    recs, offset = _scan_file(path, 0)
                    dirty = True
                else:
                    tail, offset = _scan_file(path, int(ent.get("offset") or 0))
                    recs = (ent.get("records") or []) + tail
                    dirty = True
                    tail_reads += 1
            else:
                # 被截断 / 被重写 / 首次见：整文件重扫
                recs, offset = _scan_file(path, 0)
                sig = _head_sig(path)
                dirty = True
            stats[path] = {"mtime": mtime, "size": size, "offset": offset,
                           "records": recs,
                           # 指纹读取失败时保留旧值，别写个空串进去导致这个文件以后永不校验
                           "head": sig or (ent or {}).get("head") or ""}
            for r in recs:
                merged.setdefault(r["mid"], r)      # 同一 message 可能跨文件重复
        if set(stats) != set(prev):
            dirty = True

        # 聚合签名没变 + 文件没变 → 直接复用上一次聚合（上面已覆盖内存热路径，
        # 这里兜底：首次从磁盘缓存加载后文件全部未变的情况）。
        if not dirty and self._data and self._agg_sig == agg_sig:
            out = dict(self._data)
            meta = dict(out.get("meta") or {})
            meta["updated"] = now.strftime("%H:%M")
            meta["updatedFull"] = now.strftime("%m-%d %H:%M")
            meta["cached"] = True
            out["meta"] = meta
            return out

        records = sorted(merged.values(), key=lambda r: r["ts"])
        if not records and self.source.get("hasDb"):
            # JSONL 完全没有（公司策略清理 / 换机）时，用 workbuddy.db 的会话汇总兜底
            data = self._from_db(data_source.db_summary(self.source))
        else:
            data = self._aggregate(records)
        data = self._ensure_shape(data)
        self._rev += 1
        data["meta"]["rev"] = self._rev
        data["meta"]["cached"] = not dirty
        self._agg_sig = agg_sig
        self._file_sig = files_key
        if dirty:
            try:
                fsutil.save_json(CACHE_PATH,
                                 {"ver": CACHE_VER, "home": self.source["home"], "files": stats})
            except Exception as e:
                log(f"cache write error: {e}")
        if tail_reads:
            log(f"incremental scan: {tail_reads} 个文件追加读取，共 {len(records)} 条记录")
        return data

    def _load_cache(self):
        """读缓存；结构/版本不符直接丢弃（返回 None）。损坏的缓存不该让程序起不来。"""
        cache = None
        for attempt in range(3):
            try:
                with open(CACHE_PATH, encoding="utf-8") as f:
                    cache = json.load(f)
                break
            except FileNotFoundError:
                return None
            except Exception as e:
                # 撞上写端正在替换文件时会读到半截，隔一会儿重读通常就正常了
                if attempt == 2:
                    log(f"cache read error: {e}")
                    return None
                time.sleep(0.05)
        if not isinstance(cache, dict) or cache.get("ver") != CACHE_VER:
            return None
        if not isinstance(cache.get("files"), dict):
            return None
        return cache

    def _ensure_shape(self, data):
        """把返回值补齐到和 `_empty()` 同一套字段。

        以前 `_empty()` 与 `_aggregate()` 是两份各自维护的结构，漏一个键，
        前端那个数字就变 undefined。这里以 `_empty()` 当唯一模板补缺，
        以后新增字段只改一处。
        """
        blank = self._empty()
        for k, v in blank.items():
            if k == "meta":
                data.setdefault("meta", {})
                for mk, mv in v.items():
                    data["meta"].setdefault(mk, mv)
            else:
                data.setdefault(k, v)
        return data

    @staticmethod
    def _scan(files):
        """全量扫描（测试与兜底用；生产路径走 _scan_file 增量读）。"""
        out = []
        for path, _mtime, _size in files:
            recs, _off = _scan_file(path, 0)
            out.extend(recs)
        out.sort(key=lambda r: r["ts"])
        return out

    # ---------- 聚合 ----------

    def _aggregate(self, records):
        now = dt.datetime.now()
        today = now.date()
        cfg = _load_config()
        aliases = _load_aliases()

        def proj_name(rec):
            """项目显示名：目录名查别名表，查不到就用目录名。"""
            base = os.path.basename(rec["cwd"].rstrip("\\/")) or "未归类"
            return aliases.get(base, base)

        # 统计窗口（设置 → 数据源 → 覆盖天数）：只聚合最近 N 天，
        # 但"周期已用额度"必须按全部记录算，否则窗口一变可用余额就失真。
        all_records = records
        cover_days = int(cfg.get("cover_days") or 0)
        # 每条记录只做一次时区换算 / 模型名 / 项目名 / 工具分组，后面所有窗口共用。
        # 之前十几个循环各自 fromtimestamp + 查表，1.4 万条记录要 0.25s，纯属重复算。
        prepared = []
        for r in all_records:
            t = dt.datetime.fromtimestamp(r["ts"] / 1000)
            x = dict(r)
            x["_dt"] = t
            x["_d"] = t.date()
            x["_h"] = t.hour
            x["_model"] = _friendly_model(r["model"])
            x["_proj"] = proj_name(r)
            x["_tool"] = _tool_group(r["tool"], r["type"], r["role"])
            prepared.append(x)
        if cover_days > 0:
            cutoff = today - dt.timedelta(days=cover_days - 1)
            records = [r for r in prepared if r["_d"] >= cutoff]
        else:
            records = prepared
        all_days = {r["_d"] for r in prepared}

        by_day = defaultdict(float)
        by_day_req = defaultdict(int)
        by_day_tok = defaultdict(int)
        for r in records:
            d = r["_d"]
            by_day[d] += r["credit"]
            by_day_req[d] += 1
            by_day_tok[d] += r["tokens"]

        yest_day = today - dt.timedelta(days=1)
        today_recs = [r for r in records if r["_d"] == today]
        yest_recs = [r for r in records if r["_d"] == yest_day]

        today_credit = sum(r["credit"] for r in today_recs)
        # 同比卡到"此刻"：昨天同一时刻之前的累计。拿今天到现在的消耗比昨天全天，
        # 早上 8 点永远显示 -90%，那个百分比既不准也没用。
        yest_cut = (now - dt.timedelta(days=1)).timestamp() * 1000
        yest_credit = sum(r["credit"] for r in yest_recs if r["ts"] <= yest_cut)
        today_tokens = sum(r["tokens"] for r in today_recs)
        today_reqs = len(today_recs)

        hourly_buckets = [[] for _ in range(24)]
        by_model = defaultdict(float)
        by_model_calls = defaultdict(int)
        by_tool = defaultdict(float)
        by_proj = defaultdict(float)
        models_today = {}
        purposes_today = {}
        projects_today = {}
        top_call = None
        for r in today_recs:
            hourly_buckets[r["_h"]].append(r)
            name = r["_model"]
            by_model[name] += r["credit"]
            by_model_calls[name] += 1
            by_tool[r["_tool"]] += r["credit"]
            by_proj[r["_proj"]] += r["credit"]
            e = models_today.setdefault(name, {"name": name, "points": 0.0, "calls": 0})
            e["points"] += r["credit"]
            e["calls"] += 1
            key = (r.get("purpose") or "会话").strip() or "会话"
            e = purposes_today.setdefault(key, {"name": key, "points": 0.0, "calls": 0})
            e["points"] += r["credit"]
            e["calls"] += 1
            p = r["_proj"]
            e = projects_today.setdefault(p, {"name": p, "points": 0.0, "calls": 0, "tokens": 0})
            e["points"] += r["credit"]
            e["calls"] += 1
            e["tokens"] += r.get("tokens") or 0
            if top_call is None or r["credit"] > top_call["credit"]:
                top_call = r

        hourly = []
        for h in range(24):
            rs = hourly_buckets[h]
            hourly.append({
                "hour": h,
                "label": f"{h:02d}:00",
                "points": round(sum(x["credit"] for x in rs), 2),
                "requests": len(rs),
                "tokens": sum(x["tokens"] for x in rs),
                "isFuture": h > now.hour,
                "isNow": h == now.hour,
            })

        peak = max(hourly, key=lambda x: x["points"]) if hourly else hourly[0]

        models = _mix(by_model, today_credit)
        # 调用次数：今日消耗构成按"次数"拆环图，积分占比只作参考
        for m in models:
            m["calls"] = by_model_calls.get(m["name"], 0)
        projects = _mix(by_proj, today_credit)

        # 一次遍历算完 7 天 / 30 天 / 本月 / 全部四档项目窗口，
        # 以及 30 天模型、近 7 天调用类型与模型序列、模型/项目深层聚合。
        proj_acc = {"7": defaultdict(float), "30": defaultdict(float),
                    "month": defaultdict(float), "all": defaultdict(float)}
        week_tools = defaultdict(float)
        week_models = defaultdict(float)
        by_model30 = defaultdict(lambda: {"points": 0.0, "calls": 0, "tokens": 0})
        models_deep = {}
        proj_deep = {}
        for r in records:
            c = r["credit"]
            d = r["_d"]
            m = r["_model"]
            p = r["_proj"]
            days_ago = (today - d).days
            proj_acc["all"][p] += c
            if days_ago < 7:
                proj_acc["7"][p] += c
                week_tools[r["_tool"]] += c
                week_models[m] += c
            if days_ago < 30:
                proj_acc["30"][p] += c
                it = by_model30[m]
                it["points"] += c
                it["calls"] += 1
                it["tokens"] += r["tokens"]
            if (d.year, d.month) == (today.year, today.month):
                proj_acc["month"][p] += c
            e = models_deep.setdefault(m, {"name": m, "points": 0.0, "calls": 0,
                                           "freeCalls": 0, "first": r["ts"], "last": r["ts"]})
            e["points"] += c
            e["calls"] += 1
            if c <= 0:
                e["freeCalls"] += 1
            e["first"] = min(e["first"], r["ts"])
            e["last"] = max(e["last"], r["ts"])
            pe = proj_deep.setdefault(p, {"name": p, "points": 0.0, "calls": 0,
                                          "days": set(), "models": defaultdict(float)})
            pe["points"] += c
            pe["calls"] += 1
            pe["days"].add(d)
            pe["models"][m] += c
        ranked = sorted(week_tools.items(), key=lambda kv: -kv[1])
        top_tools = [k for k, _v in ranked[:5]]
        task_defs = [{"key": k, "name": k, "tone": TONE_ORDER[i % len(TONE_ORDER)]}
                     for i, k in enumerate(top_tools + (["其他"] if len(ranked) > 5 else []))]

        def group_of(name):
            return name if name in top_tools else "其他"

        grouped_today = defaultdict(float)
        for name, v in by_tool.items():
            grouped_today[group_of(name)] += v
        tasks = _mix(grouped_today, today_credit)

        # 近 30 天
        daily = []
        for i in range(29, -1, -1):
            d = today - dt.timedelta(days=i)
            daily.append({
                "date": d.strftime("%m-%d"),
                "weekday": "日一二三四五六"[d.isoweekday() % 7],
                "consumed": round(by_day.get(d, 0), 2),
                "earned": 0,
                "calls": by_day_req.get(d, 0),
                "tokens": by_day_tok.get(d, 0),
            })

        # 近 30 天 × 模型（模型使用量卡片的本机兜底口径，含调用次数与 Token）
        models30 = [{"name": k, "points": round(v["points"], 2), "calls": v["calls"], "tokens": v["tokens"]}
                    for k, v in sorted(by_model30.items(), key=lambda kv: -kv[1]["points"])]

        # 余额：以配置额度为准
        configured = cfg["total"] > 0
        cycle_start = cfg["cycle_start"]
        cycle_end = cfg["cycle_end"]
        used_in_cycle = 0.0
        if cycle_start:
            try:
                sd = dt.datetime.strptime(cycle_start, "%Y-%m-%d").date()
                used_in_cycle = sum(r["credit"] for r in prepared if sd <= r["_d"] <= today)
            except ValueError:
                used_in_cycle = sum(r["credit"] for r in prepared)
        else:
            used_in_cycle = sum(r["credit"] for r in prepared)
        available = max(0.0, cfg["total"] - used_in_cycle) if configured else 0.0
        used_pct = (used_in_cycle / cfg["total"]) if configured and cfg["total"] else 0.0

        running = available
        for i in range(len(daily) - 1, -1, -1):
            daily[i]["balance"] = round(running, 2)
            running += daily[i]["consumed"]

        # 近 7 日（不含今日）均值
        prev7 = [by_day.get(today - dt.timedelta(days=i), 0) for i in range(1, 8)]
        avg7 = sum(prev7) / 7 if prev7 else 0
        days_left = (available / avg7) if (configured and avg7 > 0) else 0
        run_out = now + dt.timedelta(days=days_left) if days_left else now

        # 项目构成：7 天 / 30 天 / 本月三档。
        # 一个账号可能两台机器都在用，云端逐笔没有机器标识，只有本机能回答
        # "这台机器花了多少" —— 所以项目排行固定按本机记录算，只是换了窗口。
        def proj_window(agg):
            total = round(sum(agg.values()), 2)
            top = sorted(agg.items(), key=lambda kv: -kv[1])[:5]
            top_names = {name for name, _v in top}
            folded = defaultdict(float)
            for name, v in agg.items():
                folded[name if name in top_names else "其他项目"] += v
            return {"items": _mix(folded, sum(folded.values())), "total": total,
                    "projects": len(agg)}

        pw7 = proj_window(proj_acc["7"])
        projects7 = pw7["items"]
        pw30 = proj_window(proj_acc["30"])
        pw_month = proj_window(proj_acc["month"])

        # 全部项目名（不折叠、不截断）：设置页的别名列表要能看到所有项目，
        # 而排行只保留 Top 5 + 其他项目，不能拿它当全量。
        by_proj_all = proj_acc["all"]
        project_names = [k for k, _v in sorted(by_proj_all.items(), key=lambda kv: -kv[1])]
        projects_all = [{"name": k, "points": round(v, 2)}
                        for k, v in sorted(by_proj_all.items(), key=lambda kv: -kv[1])]

        # 近 7 天模型序列（模型是计费主体，归因 100% 准确）
        top_models = [k for k, v in sorted(week_models.items(), key=lambda kv: -kv[1]) if v > 0][:5]
        model_defs = [{"key": k, "name": k, "tone": TONE_ORDER[i % len(TONE_ORDER)]}
                      for i, k in enumerate(top_models)]

        def m_of(name):
            return name if name in top_models else "其他"

        week_vals = {}
        for r in records:
            d = r["_d"]
            if (today - d).days < 7:
                vals = week_vals.setdefault(d, defaultdict(float))
                vals[m_of(r["_model"])] += r["credit"]

        week = []
        for i in range(6, -1, -1):
            d = today - dt.timedelta(days=i)
            vals = week_vals.get(d) or {}
            total_d = sum(vals.values())
            week.append({
                "date": d.strftime("%m-%d"),
                "weekday": "日一二三四五六"[d.isoweekday() % 7],
                "total": round(total_d, 2),
                "values": [round(vals.get(k, 0), 2) for k in top_models],
                "isToday": i == 0,
            })

        # 逐日 × 小时 热力：行是具体日期（带星期），不再是"周一周二"这种
        # 聚合行 —— 30 天里的"周一"其实是 4 个不同的日子，没法对应。
        def _day_heat(days=None, month=False):
            if month:
                start = today.replace(day=1)
            elif days:
                start = today - dt.timedelta(days=days - 1)
            else:
                start = today - dt.timedelta(days=29)
            rows = []
            idx = {}
            k = start
            while k <= today:
                row = {"date": k.strftime("%m-%d"),
                       "wd": "一二三四五六日"[k.weekday()],
                       "hours": [0.0] * 24}
                rows.append(row)
                idx[k] = row
                k += dt.timedelta(days=1)
            for r in records:
                d = r["_d"]
                # 用完整日期而不是 MM-DD 查表：去年同月同日不能被算进今年这一格
                row = idx.get(d)
                if row is None:
                    continue
                row["hours"][r["_h"]] += r["credit"]
            for r in rows:
                r["hours"] = [round(v, 2) for v in r["hours"]]
            return rows

        # 热力：项目 × 小时（项目取 cwd，归因同样精确）
        heat_projects = [n for n, v in sorted(by_proj.items(), key=lambda kv: -kv[1]) if v > 0][:5]
        heat_set = set(heat_projects)
        heat_cells = {name: [0.0] * 24 for name in heat_projects}
        for r in today_recs:
            if r["_proj"] in heat_set:
                heat_cells[r["_proj"]][r["_h"]] += r["credit"]
        heat = []
        for name in heat_projects:
            row = [round(v, 2) for v in heat_cells[name]]
            heat.append({"name": name, "tone": "c1", "values": row, "points": round(sum(row), 2)})
        for i, row in enumerate(heat):
            row["tone"] = TONE_ORDER[i % len(TONE_ORDER)]
        heat_max = max([max(r["values"] or [0]) for r in heat] or [1]) or 1

        # 流水（最近 240 条）
        # 为什么要这么多：云端一小时才同步一次，界面上的"实时"靠"最后 N 条本机逐笔"补足最近这一段，
        # 条数太少会在高强度使用时补不全（一次对话可能产生几十条模型调用）。
        ledger = []
        for r in sorted(records, key=lambda x: -x["ts"])[:240]:
            ledger.append({
                "id": str(r["ts"]) + r["model"],
                "time": r["_dt"].strftime("%Y-%m-%dT%H:%M:%S"),
                "type": "consume",
                "points": round(r["credit"], 2),
                "model": r["_model"],
                "task": r["_tool"],
                "project": r["_proj"],
                "tokens": r["tokens"],
                "requests": 1,
                "tone": "c1",
            })

        data_start = min(by_day.keys()).strftime("%Y-%m-%d") if by_day else today.strftime("%Y-%m-%d")

        # 本机台账：比 JSONL 更长寿的一份账（只增不减）
        ledger_days = _merge_ledger(by_day, by_day_req, now)
        if ledger_days:
            total_all = round(sum(float(x.get("points") or 0) for x in ledger_days.values()), 2)
            days_all = len(ledger_days)
            first_all = min(ledger_days)
        else:
            total_all = round(sum(r["credit"] for r in all_records), 2)
            days_all = len(all_days)
            first_all = min(all_days).strftime("%Y-%m-%d") if all_days else ""

        # 全量按天（台账口径，跨年保留）：本机消耗卡的「自选区间」要用它。
        # daily 只有最近 30 天，选一个月前的区间就没数据可查了。
        daily_all = [{"date": k, "points": round(float(v.get("points") or 0), 2),
                      "calls": int(v.get("calls") or 0)}
                     for k, v in sorted((ledger_days or {}).items())]
        if not daily_all:
            daily_all = [{"date": d.isoformat(), "points": round(v, 2),
                          "calls": by_day_req.get(d, 0)} for d, v in sorted(by_day.items())]

        # 最近 72 小时逐笔时间线：[毫秒时间戳, 积分]
        # 用途：云端余额是"上次同步那一刻"的快照，减去这段时间本地又花掉的量，
        # 才是此刻真实的可用积分（云端入账有延迟，单靠余额会偏高）。
        recent_cut = int(time.time() - 72 * 3600) * 1000
        recent = [[int(r["ts"]), round(r["credit"], 4)] for r in all_records if r["ts"] >= recent_cut]
        recent.sort(key=lambda x: x[0])

        insights = []
        if today_credit > 0:
            top = models[0] if models else None
            insights.append({
                "icon": "i-bolt",
                "title": "今日消耗已发生",
                "text": f"今日累计 <b>{today_credit:.2f} 分</b>，共 <b>{today_reqs}</b> 次调用；"
                        f"峰值时段 <b>{peak['hour']:02d}:00</b>，占今日 <b>{(peak['points'] / today_credit * 100):.1f}%</b>。",
            })
            if top:
                insights.append({
                    "icon": "i-chart",
                    "title": "模型消耗结构",
                    "text": f"<b>{html.escape(str(top['name']), quote=False)}</b> 占今日 <b>{top['share'] * 100:.1f}%</b>（{top['points']:.2f} 分），"
                            f"今日共涉及 <b>{len(tasks)}</b> 类调用。",
                })
        else:
            insights.append({"icon": "i-clock", "title": "今日暂无消耗",
                             "text": "本机记录中今天还没有积分消耗，发起一次对话后即可看到实时用量。"})
        if configured:
            insights.append({
                "icon": "i-clock",
                "title": "额度可用性",
                "text": f"周期内已用 <b>{used_in_cycle:.2f} / {cfg['total']:.0f} 分</b>，"
                        f"按近 7 日均值 <b>{avg7:.2f} 分/天</b> 估算，约可再用 <b>{days_left:.1f} 天</b>。",
            })
        else:
            insights.append({
                "icon": "i-info",
                "title": "额度来自云端",
                "text": "本机只记录消耗、不含账户余额。到「设置 → 账号额度」填写总额度与周期，即可显示可用积分与预估天数。",
            })

        return {
            "meta": {
                "now": now.isoformat(),
                "updated": now.strftime("%H:%M"),
                "updatedFull": now.strftime("%m-%d %H:%M"),
                "nowHour": now.hour,
                "source": "local",
                "records": len(records),
                "days": len(by_day),
                "coverDays": cover_days,
                "recordsTotal": len(all_records),
                "daysTotal": len(all_days),
                "firstDay": data_start,
                "error": None,
                "sourcePath": getattr(self, "source", {}).get("home") or "",
                "sourceKind": "jsonl",
                "sourceNote": getattr(self, "source", {}).get("note") or "",
                # 机器名：多机共用同一账号时，界面要能说清"这是哪台机器的账"
                "machine": os.environ.get("COMPUTERNAME") or "",
            },
            "account": {
                "total": round(cfg["total"], 2),
                "used": round(used_in_cycle, 2),
                "available": round(available, 2),
                "usedPct": round(used_pct, 4),
                "configured": configured,
                "plan": "本机用量",
                "id": "本机记录",
                "cycleEnd": cycle_end or "",
                "cycleStart": cycle_start or "",
            },
            "today": {
                "consumed": round(today_credit, 2),
                "earned": 0,
                "requests": today_reqs,
                "tokens": today_tokens,
                "avgPerRequest": round(today_credit / today_reqs, 2) if today_reqs else 0,
                "deltaPct": round((today_credit / yest_credit - 1) * 100, 1) if yest_credit else 0,
            },
            "hourly": hourly,
            "peakHour": peak["hour"],
            "peakPoints": peak["points"],
            "models": models,
            "models30": models30,
            "modelDefs": model_defs,
            "tasks": tasks,
            "taskDefs": task_defs,
            "projects": projects,
            "projects7": projects7,
            "projects7Total": pw7["total"],
            "projects30": pw30["items"],
            "projects30Total": pw30["total"],
            "projectsMonth": pw_month["items"],
            "projectsMonthTotal": pw_month["total"],
            "projectNames": project_names,
            "projectsAll": projects_all,
            # 浮层详情：界面看不到的那一层
            "modelsToday": sorted(
                ({"name": v["name"], "points": round(v["points"], 2), "calls": v["calls"]}
                 for v in models_today.values()), key=lambda x: -x["points"]),
            "purposesToday": sorted(
                ({"name": v["name"], "points": round(v["points"], 2), "calls": v["calls"]}
                 for v in purposes_today.values()), key=lambda x: -x["points"]),
            "projectsToday": sorted(
                ({"name": v["name"], "points": round(v["points"], 2), "calls": v["calls"],
                  "tokens": v["tokens"]}
                 for v in projects_today.values()), key=lambda x: -x["points"]),
            "topCall": ({"time": dt.datetime.fromtimestamp(top_call["ts"] / 1000).strftime("%H:%M"),
                         "model": _friendly_model(top_call["model"]),
                         "points": round(top_call["credit"], 2),
                         "project": proj_name(top_call)} if top_call else None),
            "modelsDeep": sorted(
                ({"name": v["name"], "points": round(v["points"], 2), "calls": v["calls"],
                  "freeCalls": v["freeCalls"],
                  "first": dt.datetime.fromtimestamp(v["first"] / 1000).strftime("%Y-%m-%d"),
                  "last": dt.datetime.fromtimestamp(v["last"] / 1000).strftime("%Y-%m-%d")}
                 for v in models_deep.values()), key=lambda x: -x["points"]),
            "projectsDeep": sorted(
                ({"name": v["name"], "points": round(v["points"], 2), "calls": v["calls"],
                  "days": len(v["days"]),
                  "topModel": (max(v["models"].items(), key=lambda kv: kv[1])[0] if v["models"] else "")}
                 for v in proj_deep.values()), key=lambda x: -x["points"]),
            "dayHeat": {"7": _day_heat(days=7), "30": _day_heat(days=30),
                        "month": _day_heat(month=True)},
            # 本机全量：有多台机器同用一个账号时，这张"这台机器花了多少"只能由本机回答
            "totalAll": total_all,
            "daysAll": days_all,
            "firstDayAll": first_all,
            "ledgerDays": len(ledger_days),
            "daily": daily,
            "dailyAll": daily_all,
            "week": week,
            "heat": heat,
            "heatMax": heat_max,
            "ledger": ledger,
            "recent": recent,
            "ledgerTodayTotal": round(today_credit, 2),
            "avg7": round(avg7, 2),
            "daysLeft": round(days_left, 1),
            "runOutDate": run_out.strftime("%Y-%m-%d"),
            "insights": insights,
            "pctOfQuota": round((today_credit / cfg["total"]), 4) if configured and cfg["total"] else 0,
        }

    def _from_db(self, summary):
        """JSONL 缺失时的兜底：按 workbuddy.db 的会话汇总折算每日用量。

        口径：数据库只有"会话最后更新时间"，没有逐笔时间，只能按最后更新日归档。
        因此结果必须标注为「数据库估算」，不能当作精确流水展示。
        """
        data = self._empty()
        if not isinstance(summary, dict):
            summary = {}
        if summary.get("ok") is False:
            err = str(summary.get("error") or "读取 workbuddy.db 失败")[:160]
            data["meta"].update({"source": "db", "sourceKind": "db",
                                 "sourcePath": self.source.get("db") or "",
                                 "sourceNote": err, "error": err})
            data["insights"] = [{"icon": "i-alert", "title": "数据库读取失败",
                                 "text": "已尝试用 <b>workbuddy.db</b> 兜底，但快照读取失败：" + html.escape(err, quote=False)
                                         + "。请检查数据库是否被占用，或到「设置 → 数据源」重新选择目录。"}]
            return data
        by_day = {}
        for rec in (summary.get("daily") or []):
            raw = str(rec.get("date") or "")
            d = None
            if len(raw) >= 10:
                try:
                    d = dt.date.fromisoformat(raw[:10])
                except ValueError:
                    d = None
            if d is None and raw:
                d = _monthday_to_date(raw, dt.date.today())
            if d:
                by_day[d] = rec
        today = dt.date.today()
        today_pts, today_calls = 0.0, 0
        for item in data["daily"]:
            d = _monthday_to_date(item["date"], today)
            rec = by_day.get(d) if d else None
            if not rec:
                continue
            item["consumed"] = rec["points"]
            item["calls"] = rec["calls"]
            item["tokens"] = 0
            if d == today:
                today_pts, today_calls = rec["points"], rec["calls"]
        data["today"].update({
            "consumed": round(today_pts, 2),
            "requests": today_calls,
            "avgPerRequest": round(today_pts / today_calls, 2) if today_calls else 0,
        })
        data["meta"].update({
            "source": "db",
            "sourceKind": "db",
            "sourcePath": self.source.get("db") or "",
            "sourceNote": "未找到 JSONL 明细，已按 workbuddy.db 的会话汇总估算（仅日级）",
            "records": 0,
            "days": len(by_day),
        })
        data["insights"] = [{
            "icon": "i-info",
            "title": "正在使用数据库估算",
            "text": "没有找到会话 JSONL 明细，已改用 <b>workbuddy.db</b> 的会话汇总："
                    "只能给出<b>按天</b>的量，无法拆到模型与项目。"
                    "若数据在别的目录，请到「设置 → 数据源」重新选择。",
        }]
        return data
