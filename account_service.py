# -*- coding: utf-8 -*-
"""
WorkBuddy 账号积分 · 联网取数服务（最终版）

实测结论（2026-10-21）
----------------------
1. 网页登录拿到的是"控制台会话"，`/v2/*` 永远 401（要客户端 OAuth Bearer）；
   但 `billing/meter/*` 接受该会话，**前提是页面刚加载过**（会话按页面刷新）。
2. 正确姿势：把登录窗导航到 `www.workbuddy.cn/profile/plans-usage` → 等加载完成
   → 在页面内 POST 四个只读接口，拿回余额/分组/积分包/逐笔明细。
3. 登录检测用 GET `/console/accounts`（200 即已登录），不能用 `/v2/accounts`。

数据接口
--------
- POST /billing/meter/get-user-resource-summary          {}                        → TotalCredits / CreditGroups / 套餐名
- POST /billing/meter/get-user-resource-free-packages     {PackageCodes,...}         → 赠送/奖励积分包（含有效期）
- POST /billing/meter/get-user-resource-paid-packages     {PackageCodes,...}         → 付费积分包
- POST /billing/meter/get-user-request-usage              {startTime,endTime,...}    → 云端逐笔扣费明细

只读、不写、不下单；登录态只存在应用自己的 WebView2 profile。
"""
import datetime as dt
import hashlib
import json
import os
import threading
import time

import app_paths
import fsutil
import dpapi
import logutil

try:
    import urllib.request
    import websocket  # websocket-client，pywebview 依赖里已带
except Exception:  # pragma: no cover
    websocket = None

# 凭证与缓存一律写在可写数据目录（安装版 = %APPDATA%\WorkBuddyPoints），
# 绝不放程序目录：Program Files 无写权限，且凭证不该跟着安装目录走。
BASE = app_paths.data_dir()
LOG_DIR = os.path.join(BASE, "logs")
PROBE_LOG = os.path.join(LOG_DIR, "api-probe.log")
CACHE = os.path.join(BASE, "account.json")
COOKIE_FILE = os.path.join(BASE, "session.bin")
LOGOUT_MARKER = os.path.join(BASE, "logout.pending")
# WebView2 自己的 Cookie 库（desktop.py 里 private_mode=False + storage_path=数据目录/.webview-profile）。
# 只用于会话过期时的只读诊断：能分清"服务端不认了"还是"本地 Cookie 早没了"。
COOKIE_DB = os.path.join(BASE, ".webview-profile", "EBWebView", "Default", "Network", "Cookies")
CDP_PORT = 9333
COOKIE_DOMAINS = ("workbuddy.cn", "codebuddy.cn", "qq.com", "tencent.com")


def _cookie_domain_ok(domain):
    """域名归属判断：evilworkbuddy.cn 不能被当成 workbuddy.cn。"""
    host = str(domain or "").strip().lower().lstrip(".")
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in COOKIE_DOMAINS)

LOGIN_URL = ("https://www.workbuddy.cn/login?platform=agents&state=0"
             "&redirect_uri=https%3A%2F%2Fwww.workbuddy.cn%2Fapp")
ORIGINS = ["https://www.workbuddy.cn", "https://www.codebuddy.cn"]
PROFILE_PATH = "/profile/plans-usage"
PROFILE_URL = ORIGINS[0] + PROFILE_PATH
CONSOLE_CHECK = "/console/accounts"

SYNC_JS = r"""
(async () => {
  // 每个请求都有超时：网络卡住时不要让 Python 侧干等 45 秒。
  const req = async (p, opt, ms) => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), ms || 15000);
    try {
      const r = await fetch(p, Object.assign({ credentials: 'include' }, opt || {}, { signal: ctl.signal }));
      let j = null;
      try { j = await r.json(); } catch (e) {}
      return { status: r.status, json: j };
    } finally {
      clearTimeout(timer);
    }
  };
  const post = (p, body, ms) => req(p, {
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json', 'x-client-platform': 'web' },
    body: JSON.stringify(body || {}),
  }, ms);
  const pad = n => String(n).padStart(2, '0');
  const ds = d => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  const now = new Date();
  const today = ds(now);
  const out = { at: Date.now(), href: location.href };
  try {
    // 汇总、逐笔、身份互不依赖：并行起跑，少等两个往返。
    // 免费包/付费包需要 summary 里的 PackageCodes，等汇总回来再并行。
    const summaryP = post('/billing/meter/get-user-resource-summary', {});
    const identityP = req('/console/accounts', { headers: { accept: 'application/json' } })
      .then(r => r.json).catch(() => null);

    const usageP = (async () => {
      // 增量扫描：起始日由 Python 根据缓存里最新一天推算（见 _usage_since）
      const from = (window.__wbSince) || ds(new Date(now.getTime() - 29 * 86400000));
      // 逐页取全（此前只取第 1 页，导致日历只剩两天数据）。
      // 每页 500、最多 40 页（=2 万条）：重度账号也能拉完一个完整窗口；
      // 真正超预算时记一个 truncated，Python 侧会写日志而不是静默少算。
      let page = 1, all = [], total = 0;
      while (page <= 40) {
        const r = await post('/billing/meter/get-user-request-usage', {
          startTime: from + ' 00:00:00', endTime: today + ' 23:59:59',
          pageNum: page, pageSize: 500 });
        if (r.status !== 200) {
          // 失败页之前已经拿到的页不能丢：把累计的 all 放进 json 一起带回 Python
          return { status: r.status, json: { data: { data: all, total: total || all.length } },
                   rows: all.length, total: total || all.length, failed: true };
        }
        const dd = (r.json && r.json.data) || {};
        total = dd.total || 0;
        all = all.concat(dd.data || []);
        if (all.length >= total) break;
        page += 1;
      }
      return { status: 200, json: { data: { data: all, total: total } },
               rows: all.length, total: total };
    })();

    out.summary = await summaryP;
    const sm = (out.summary.json && out.summary.json.data) || {};
    const codes = (sm.Packages || []).map(p => p.PackageCode).filter(Boolean);
    const [free, paid] = await Promise.all([
      post('/billing/meter/get-user-resource-free-packages', {
        PageNumber: 1, PageSize: 200, Status: [0],
        SlicePeriodStartTime: today + ' 00:00:00', SlicePeriodEndTime: today + ' 23:59:59',
        PackageCodes: codes }),
      post('/billing/meter/get-user-resource-paid-packages', {
        PageNumber: 1, PageSize: 20, Status: [0, 3], PackageCodes: codes, NeedRenewInfo: true }),
    ]);
    out.free = free;
    out.paid = paid;

    const usage = await usageP;
    out.usage = usage;
    out.usageTotal = usage.total || 0;
    out.usageTruncated = (usage.total || 0) > (usage.rows || 0);
    out.usageFailed = !!usage.failed;
    out.identity = await identityP;
    out.ok = out.summary.status === 200 && !!(out.summary.json && out.summary.json.data);
    if (out.usageFailed) out.error = 'usage status=' + usage.status;
  } catch (e) {
    out.error = String(e).slice(0, 200);
    out.ok = false;
  }
  window.__wbBill = out;
})();
"""


def cdp_enabled():
    """是否允许本进程开 CDP 调试端口。

    默认关闭：`--remote-debugging-port` + `--remote-allow-origins=*` 意味着**同机任意
    进程**都能连上 WebView2 读走全部 Cookie，生产环境没有任何理由常开。
    只有开发期需要 tools/live.py 截图、或要导出 session.bin 时，
    显式设 `WB_CDP=1` 才打开。
    """
    return os.environ.get("WB_CDP") == "1"


def _log(msg):
    logutil.log(PROBE_LOG, msg, "api")


_EPOCH_1601 = 11644473600.0     # 1601-01-01 → 1970-01-01 的秒数；Chromium 的 expires_utc 以 1601 起算


def _left_text(expire_utc):
    """Chromium 的 expires_utc（1601 年起的微秒数）→ 人话。"""
    try:
        left = int(expire_utc or 0) / 1e6 - _EPOCH_1601 - time.time()
    except Exception:
        return "?"
    if left <= 0:
        return "已过期"
    if left > 86400:
        return "%d天" % int(left // 86400)
    return "%d小时" % max(1, int(left // 3600))


def _cookie_diag(win=None):
    """同步判定过期时打一条：本地 Cookie 到底还在不在、什么时候到期。

    光看"401"分不清两种完全不同的故障：Cookie 还在且没过期 → 服务端不认了（被踢 /
    风控），只能重扫；Cookie 没了或已过期 → profile 没落盘（storage_path 不对 / 被清理），
    重扫也会反复。只取 name / expires_utc —— value 是凭证，一个字都不能进日志。

    库被浏览器独占、路径不存在、字段改名，在 Windows 上都是常态，任何异常一律折成
    "?"：诊断不能把 sync 的失败路径再抛一次，否则"同步失败"会变成"程序崩了"。
    immutable=1 让 SQLite 不理会 WebView2 持有的排他锁，代价是可能读到稍旧的一版。
    """
    # 优先用 WebView2 自己报告的 Cookie：SQLite 库运行时被独占，
    # 旧实现在每台机器上都只能得到 "unable to open database file"。
    if win is not None:
        try:
            from email.utils import parsedate_to_datetime
            got = {}
            for c in (win.get_cookies() or []):
                for name, m in c.items():
                    if str(name) not in ("session", "KEYCLOAK_SESSION"):
                        continue
                    exp = 0
                    try:
                        d = parsedate_to_datetime(str(m.get("expires") or ""))
                        exp = d.timestamp() if d else 0
                    except Exception:
                        exp = 0
                    got[str(name)] = exp
            if got:
                parts = []
                for name in ("session", "KEYCLOAK_SESSION"):
                    if name not in got:
                        parts.append("%s=缺失" % name)
                    else:
                        left = got[name] - time.time()
                        parts.append("%s=%s" % (
                            name, "session" if not got[name] else
                            ("已过期" if left <= 0 else
                             ("%d天" % int(left // 86400) if left > 86400
                              else "%d小时" % max(1, int(left // 3600))))))
                return "cookies " + " ".join(parts)
        except Exception as e:
            return "cookies=? (webview: %s)" % str(e)[:40]

    try:
        import sqlite3
        import urllib.parse
        uri = "file:%s?mode=ro&immutable=1" % urllib.parse.quote(
            COOKIE_DB.replace("\\", "/"), safe="/:")
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "select name, max(expires_utc) from cookies where host_key='www.workbuddy.cn' "
                "and name in ('session','KEYCLOAK_SESSION') group by name").fetchall()
        finally:
            con.close()
    except Exception as e:
        return "cookies=? (%s)" % str(e)[:40]
    got = {n: exp for n, exp in rows}
    out = []
    for name in ("session", "KEYCLOAK_SESSION"):
        out.append("%s=%s" % (name, _left_text(got[name]) if name in got else "缺失"))
    return "cookies " + " ".join(out)


def _num(v):
    try:
        return float(v)
    except Exception:
        return 0.0


def _date(s):
    if not s:
        return ""
    return str(s)[5:10] if len(str(s)) >= 10 else str(s)


def _probe_sources(bill):
    """来源探针：确认云端逐笔到底带不带客户端标识（`client`）。

    为什么要探：同一账号既跑 WorkBuddy 也跑 CodeBuddy，两者共用一个积分池。
    如果逐笔里有 `client`，就能把"消耗"拆到客户端；没有的话界面就不该显示拆分，
    否则只能靠猜。这个结论必须来自一次真实响应，不能写在纸上。

    只记结构不记内容：字段名集合 + `client` 取值的条数分布，
    不写请求时间、不写单笔金额（那些已经在 account.json 里，日志再抄一份只会更难读）。
    """
    try:
        rows = ((((bill.get("usage") or {}).get("json") or {}).get("data") or {}).get("data")) or []
        if not rows:
            _log("probe sources: usage rows empty")
            return
        keys, clients, by_model, by_purpose = set(), {}, {}, {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            keys.update(r.keys())
            c = str(r.get("client") or "")
            clients[c] = clients.get(c, 0) + 1
            if c:
                m = str(r.get("model") or "")
                by_model[(c, m)] = by_model.get((c, m), 0) + 1
                p = str(r.get("agentPurpose") or "")
                by_purpose[(c, p)] = by_purpose.get((c, p), 0) + 1
        _log("probe sources: rows=%d keys=%s" % (len(rows), ",".join(sorted(keys))))
        _log("probe sources: client=%s" % json.dumps(clients, ensure_ascii=False, sort_keys=True))
        if by_model:
            _log("probe sources: client×model=%s" % json.dumps(
                {"%s|%s" % k: v for k, v in sorted(by_model.items())}, ensure_ascii=False))
        if by_purpose:
            _log("probe sources: client×purpose=%s" % json.dumps(
                {"%s|%s" % k: v for k, v in sorted(by_purpose.items())}, ensure_ascii=False))
    except Exception as e:
        _log("probe sources failed: %s" % e)


def purge_pending_cookies():
    """下次启动时清掉 WebView2 profile 里的 httpOnly Cookie。

    注销时页面脚本删不掉 httpOnly，而此时 profile 被浏览器占着；
    先留一个标记，下次启动（窗口还没创建）时直接从 Cookie 库里删行。
    只删登录域，不动 localStorage，用户偏好不会丢。
    """
    if not os.path.exists(LOGOUT_MARKER):
        return 0
    if not os.path.exists(COOKIE_DB):
        _clear_logout_marker()
        return 0
    try:
        import sqlite3
        con = sqlite3.connect(COOKIE_DB, timeout=2)
        try:
            sql = "DELETE FROM cookies WHERE " + " OR ".join(
                ["host_key = ? OR host_key LIKE ?"] * len(COOKIE_DOMAINS))
            params = []
            for d in COOKIE_DOMAINS:
                params += [d, "%." + d]
            cur = con.execute(sql, params)
            n = cur.rowcount
            con.commit()
        finally:
            con.close()
        _clear_logout_marker()
        _log("logout: purged %s httpOnly cookies on startup" % n)
        return n
    except Exception as e:
        _log("logout: purge pending cookies skipped: %s" % e)
        return 0


def _clear_logout_marker():
    try:
        if os.path.exists(LOGOUT_MARKER):
            os.remove(LOGOUT_MARKER)
    except OSError:
        pass


class AccountService:
    def __init__(self):
        self.win = None
        self.lock = threading.Lock()
        self.interval_min = 60
        self._stop = False
        self._last_check = None
        self._syncing = False
        self._sync_lock = threading.Lock()   # 定时轮询与手动同步可能撞车，用锁而不是布尔判断
        # 用户正在扫码登录：这期间任何后台导航（try_restore / sync 重试）都必须让路，
        # 否则会把刚渲染好的二维码整页刷掉 —— 用户看到的就是"二维码刚出来又刷新"。
        self._login_active = False
        self._login_at = 0.0
        # 登录会话代数：每开一次登录窗 +1，watcher 只认自己那一代。
        # 以前每点一次「连接账号」就多起一个 _watch_login，几个线程同时探活、
        # 互相抢窗口、叠加请求，而且旧线程退出时会把新一轮的 _login_active 抹掉。
        self._login_gen = 0
        # 会话过期时通知桌面端自动弹登录窗。没有这个回调就退回"顶部提示 + 用户自己点"。
        # _expired_notified 保证一次过期只弹一次，同步成功后复位。
        self.on_expired = None
        self.on_synced = None            # 同步成功：让所有窗口立刻刷新
        self.on_status = None            # 状态变化：只更新状态条，不重拉 1500 条明细
        self.on_login_detected = None    # 扫码成功、准备同步：给用户一个进度提示
        self._expired_notified = False
        self._cookie_lock = threading.Lock()
        self.state = {
            "status": "disconnected",   # disconnected | logining | connected | expired | error
            "user": None,
            "cloud": None,
            "packages": [],
            "daily": [],
            "cloudWeek": None,
            "cloudModels": [],
            "cloudClients": {},
            # 是否已经为旧缓存补拉过一次完整窗口（补 client）。补过就不再全量拉。
            "clientSeeded": False,
            "usageRows": [],
            "usageBase": [],
            "lastSync": None,
            "lastError": None,
            # 服务端 session Cookie 的到期时间（只用于界面提醒，不参与鉴权）
            "sessionExpiresAt": None,
            # 接口可能被服务端改掉：非登录类失败连续多次就置位，界面提示"先看看有没有新版本"。
            # 单次失败只当网络抖动，连续 3 次才下结论。
            "failStreak": 0,
            "suspect": False,
            "interval": 60,
            "origin": "",
            # 用户显式「退出登录」后置 False：下次启动不再自动回填会话。
            # 没有它的话，退出登录只是清了内存，重启后 try_restore 又把账号连回来了。
            "autoLogin": True,
        }
        self._load_cache()

    # ---------------- 缓存 ----------------

    def _load_cache(self):
        try:
            d = fsutil.load_json(CACHE)
            if d is None:
                raise FileNotFoundError(CACHE)
            for k in ("status", "user", "cloud", "packages", "daily", "cloudWeek", "cloudModels", "cloudClients", "clientSeeded", "usageRows", "usageBase", "lastSync", "sessionExpiresAt", "interval", "origin", "autoLogin"):
                if k in d:
                    self.state[k] = d[k]
            self.interval_min = 60 if d.get("interval") is None else max(0, int(d.get("interval")))
        except Exception:
            pass

    def _save_cache(self):
        try:
            # 原子写：这个文件上百 KB，直接 open(w) 截断再写，别的线程读到半截会解析失败
            fsutil.save_json(CACHE, {k: self.state[k] for k in
                           ("status", "user", "cloud", "packages", "daily", "cloudWeek", "cloudModels", "cloudClients", "clientSeeded", "usageRows", "usageBase", "lastSync", "sessionExpiresAt", "interval", "origin", "autoLogin")},
                           indent=2)
        except Exception:
            pass

    # ---------------- 窗口 ----------------

    def attach(self, win):
        self.win = win

    def open_login(self):
        if not self.win:
            return {"ok": False, "error": "登录窗口不可用"}
        _clear_logout_marker()      # 重新登录：不能在下次启动把新 Cookie 清掉
        try:
            # 已经在登录页、这次登录会话还活着、且刚打开不久：直接亮窗口，不再 load_url。
            # 以前每次点「连接账号」都整页重载一次，二维码渲染完就被下一次加载顶掉。
            # 900 秒而不是 120 秒：用户常常扫码中途切走再点回来，120 秒一到就重载，
            # 等于把他的二维码撕了重发；二维码真失效时页面内自带刷新按钮。
            # _login_active 读的是上一次的值：只有"同一个登录会话"才复用，取消/超时后必须重开。
            href = self._href()
            reuse = (self._login_active and ("/login" in href)
                     and (time.time() - self._login_at < 900))
            # 代数 +1：老 watcher 下一轮就发现"我已经不是当前这一代"，自己退出。
            self._login_gen += 1
            gen = self._login_gen
            self._login_active = True
            self._login_at = time.time()
            self.win.show()
            if reuse:
                _log("open_login: 复用已打开的登录页，不重新加载")
            else:
                # force=True：上面刚把 _login_active 置 True，不强制的话这一步会被自己的守卫挡掉
                self._nav(LOGIN_URL, wait=2.0, force=True)
            threading.Timer(1.0, self._install_hook).start()
            with self.lock:
                self.state["status"] = "logining"
                self.state["autoLogin"] = True     # 用户主动登录 → 恢复开机自动回填
            self._fire_status()
            threading.Thread(target=self._watch_login, args=(gen,), daemon=True).start()
            return {"ok": True}
        except Exception as e:
            self._login_active = False
            return {"ok": False, "error": str(e)}

    def cancel_login(self):
        """登录窗被用户关掉：停止登录态跟踪，别让后台还占着窗口导航。"""
        self._login_gen += 1        # 让正在跑的那个 watcher 下一轮自行退出，别再对着隐藏窗口探活
        self._login_active = False
        # 用户主动取消时不要把 UI 永远卡在“等待登录”；
        # 已有云端数据时保持原状态，没有时回到未连接。
        with self.lock:
            if self.state.get("status") == "logining":
                # 有云端缓存时回到 connected，别把界面永远卡在"等待登录"
                self.state["status"] = "connected" if self.state.get("cloud") else "disconnected"
        self._fire_status()
        _log("login cancelled by user")

    def _install_hook(self):
        """新窗口一律拦在本窗口内，避免回调被外部浏览器接走。"""
        js = """
        (() => {
          if (window.__wbHooked) return;
          window.__wbHooked = true;
          window.open = function (url) { if (url) location.href = String(url); return null; };
          const fix = () => { try { document.querySelectorAll('a[target="_blank"]').forEach(a => a.target = '_self'); } catch (e) {} };
          document.addEventListener('click', e => {
            const a = e.target && e.target.closest ? e.target.closest('a[target="_blank"]') : null;
            if (a && a.href) { e.preventDefault(); location.href = a.href; }
          }, true);
          fix(); setInterval(fix, 1500);
        })();
        """
        try:
            self.win.evaluate_js(js)
        except Exception:
            pass

    def _watch_login(self, gen=None, timeout=14400):
        """不打断用户当前页面：只检测当前页所在域的登录状态；
        同步阶段再自动切到有会话的那个域。

        gen：本线程属于哪一代登录会话。每轮开头先核对自己是否已被新会话取代，
        过期立刻退出 —— 否则同一时间会有多个 watcher 一起探活、一起抢窗口。

        速度：登录页只做一次 POST，轮询从 5 秒降到 1.2 秒；超过 90 秒没变化就
        退到 2.5 秒，避免用户把窗口晾在那里时白打请求。
        """
        if gen is None:
            gen = self._login_gen
        deadline = time.time() + timeout
        started = time.time()
        detected = False
        last_hook = 0.0
        try:
            while time.time() < deadline and not self._stop:
                if gen != self._login_gen:
                    _log("watch login: 已有新的登录会话，本线程退出")
                    return
                elapsed = time.time() - started
                # 前 60 秒快轮询（1.5 秒级），之后逐步退避，别对一个晾着的登录页
                # 每 1.2 秒打一次 billing 接口。
                time.sleep(1.5 if elapsed < 60 else (3.5 if elapsed < 600 else 10.0))
                if time.time() - last_hook > 15:
                    last_hook = time.time()
                    self._install_hook()
                st = self._console_status()
                if st != self._last_check:
                    self._last_check = st
                    _log(f"watch console={st} href={self._href()}")
                if st == 200:
                    _log("login detected (billing 200)")
                    # 关键顺序：先告诉界面"登录成功、正在同步"，再留窗同步；
                    # 同步成功才隐藏窗口。以前是先 hide() 再同步，用户看到窗没了、
                    # 界面却要等 7-8 秒才更新，很像"扫码没成功"。
                    if not detected:
                        detected = True
                        try:
                            if self.on_login_detected:
                                self.on_login_detected()
                        except Exception as e:
                            _log(f"on_login_detected failed: {e}")
                    res = None
                    for _ in range(10):
                        # force_nav=True：这一刻页面还停在 /login，必须允许导航到 /profile，
                        # 否则 billing 接口不认这个会话（扫码成功后唯一需要强制导航的地方）。
                        res = self.sync(force_nav=True, wait=8)
                        if res.get("ok"):
                            try:
                                self.win.hide()
                            except Exception:
                                pass
                            return
                        if gen != self._login_gen or not self._login_active:
                            _log("login cancelled during sync retry")
                            return
                        if not res.get("busy"):
                            break
                        _log("sync after login busy, retry in 1.5s")
                        time.sleep(1.5)
                    _log("sync after login failed: %s" % ((res or {}).get("error") or "unknown"))
                    try:
                        self.win.show()
                    except Exception:
                        pass
                    with self.lock:
                        self.state["status"] = "logining"
                    try:
                        if self.on_status:
                            self.on_status(self.meta_snapshot())
                    except Exception:
                        pass
            _log("watch timeout")
        finally:
            # 只有当前这一代才有权复位：老线程退出时若把 _login_active 抹成 False，
            # 新一轮登录刚打开就会被后台同步导航走，二维码又被刷掉。
            if gen == self._login_gen:
                self._login_active = False
                changed = False
                with self.lock:
                    if self.state.get("status") == "logining" and not self.state.get("cloud"):
                        self.state["status"] = "disconnected"
                        changed = True
                if changed:
                    self._fire_status()

    def _href(self):
        try:
            return (self.win.evaluate_js("location.href") or "")[:110]
        except Exception:
            return ""

    def _nav(self, url, wait=4.0, force=False):
        """优先用 pywebview 原生导航（稳定），失败再退回页面内跳转。

        force=True 只给两个地方用：用户主动打开登录页（open_login），
        以及扫码成功后那一次必须的同步（_watch_login → sync(force_nav=True)）。
        其余所有后台导航在扫码期间一律让路 —— 登录页被整页重载，二维码就重画，
        用户看到的就是"二维码刚出来又刷新"。
        """
        if self._login_active and not force:
            _log("nav skipped: 正在扫码登录，不打断当前页面 (%s)" % str(url)[:70])
            return False
        try:
            self.win.load_url(url)
            # load_url 只是发起导航；等 loaded 事件比固定睡 4.5 秒快得多。
            # 测试里的假窗口没有 events，退回一个很小的固定等待。
            loaded = getattr(getattr(self.win, "events", None), "loaded", None)
            if loaded is not None and hasattr(loaded, "wait"):
                loaded.wait(max(0.0, wait))
            elif wait:
                time.sleep(min(wait, 1.5))
            time.sleep(0.12)
            return True
        except Exception as e:
            _log(f"load_url failed: {e}")
            return self._goto(url, wait)

    def _goto(self, url, wait=4.0):
        try:
            self.win.evaluate_js("location.href=%s" % json.dumps(url))
        except Exception as e:
            _log(f"goto error: {e}")
            return False
        time.sleep(wait)
        try:
            for _ in range(20):
                if (self.win.evaluate_js("document.readyState") or "") == "complete":
                    break
                time.sleep(0.4)
        except Exception:
            pass
        return True

    def _on_origin(self, origin):
        """隐藏窗口当前是否已经停在这个域里——同源 fetch 不需要重新加载页面。"""
        try:
            href = self.win.evaluate_js("location.href") or ""
        except Exception:
            return False
        # 必须比较完整 origin：startswith 会把
        # https://www.workbuddy.cn.evil.com 也当成同源。
        try:
            from urllib.parse import urlsplit
            h, o = urlsplit(str(href)), urlsplit(str(origin))
            return (h.scheme.lower(), h.netloc.lower()) == (o.scheme.lower(), o.netloc.lower())
        except Exception:
            return False

    def _current_path(self):
        try:
            return self.win.evaluate_js("location.pathname") or ""
        except Exception:
            return ""

    def _console_status(self):
        """真正的登录判定：在当前页面 POST 一次积分汇总。
        返回 200 说明会话可用于 billing 接口（登录页会返回 401）。"""
        if not self.win:
            return -1
        js = ("window.__wbC=0;"
              "(function(){"
              "var ctl=typeof AbortController!=='undefined'?new AbortController():null;"
              "var tm=ctl?setTimeout(function(){try{ctl.abort()}catch(e){}},6000):0;"
              "fetch('/billing/meter/get-user-resource-summary',{method:'POST',credentials:'include',"
              "headers:{'content-type':'application/json',accept:'application/json','x-client-platform':'web'},"
              "body:'{}',signal:ctl?ctl.signal:undefined}).then(function(r){clearTimeout(tm);window.__wbC=r.status;return r.status})"
              ".catch(function(){clearTimeout(tm);window.__wbC=-1;return -1});"
              "})()")
        try:
            self.win.evaluate_js(js)
            for _ in range(18):
                time.sleep(0.1)
                v = self.win.evaluate_js("window.__wbC||0")
                if v:
                    return int(v)
        except Exception:
            pass
        return -1

    # ---------------- 登录态持久化（CDP） ----------------

    def _cdp_tabs(self):
        if websocket is None or not cdp_enabled():
            return []
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % CDP_PORT, timeout=3) as r:
                return json.load(r)
        except Exception:
            return []

    def _cdp_ws(self):
        for t in self._cdp_tabs():
            if t.get("type") == "page" and ("workbuddy.cn" in t.get("url", "") or "codebuddy.cn" in t.get("url", "")):
                try:
                    return websocket.create_connection(t["webSocketDebuggerUrl"], timeout=8)
                except Exception:
                    continue
        return None

    @staticmethod
    def _cookie_expiry_ts(value):
        """把 Cookie 的 expires（HTTP 日期或 epoch）转成时间戳；失败返回 0。"""
        if not value:
            return 0
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        try:
            s = str(value)
            # Chromium 对 session cookie 常写 "Mon, 01 Jan 0001"；它不是"已过期"，
            # 只是没有持久到期时间，恢复时应当照常写入。
            if "0001" in s:
                return 0
            from email.utils import parsedate_to_datetime
            d = parsedate_to_datetime(s)
            return d.timestamp() if d else 0
        except Exception:
            return 0

    def _cookies_from_window(self):
        """从当前 WebView2 窗口读 Cookie（不依赖 CDP）。"""
        if not self.win:
            return []
        try:
            raw = self.win.get_cookies() or []
        except Exception as e:
            _log(f"get_cookies failed: {e}")
            return []
        out = []
        for c in raw:
            try:
                items = c.items()
            except Exception:
                continue
            for name, m in items:
                domain = str(m.get("domain") or "")
                if not _cookie_domain_ok(domain):
                    continue
                try:
                    out.append({
                        "name": str(name),
                        "value": m.value,
                        "domain": domain,
                        "path": str(m.get("path") or "/"),
                        "expires": str(m.get("expires") or ""),
                        "secure": bool(m.get("secure")),
                        "httpOnly": bool(m.get("httponly")),
                        "sameSite": str(m.get("samesite") or ""),
                    })
                except Exception:
                    continue
        return out

    def _note_session_expiry(self, cookies):
        """记录 session Cookie 的到期时间，供界面提前提醒。"""
        best = 0
        for c in cookies:
            if str(c.get("name") or "") != "session":
                continue
            best = max(best, self._cookie_expiry_ts(c.get("expires")))
        if best:
            with self.lock:
                self.state["sessionExpiresAt"] = dt.datetime.fromtimestamp(best).strftime("%Y-%m-%d %H:%M")
            try:
                self._save_cache()
            except Exception:
                pass
        return best

    def save_session(self):
        """把登录 Cookie 加密备份到 session.bin。

        生产态不开 CDP 也能保存：WebView2 的 CookieManager 通过 pywebview 的
        get_cookies() 暴露出来，读到的是当前同源页面的全部 Cookie（含 httpOnly）。
        这样 profile 被清理、关机时没来得及落盘、或升级后路径变化时，还有一份
        可恢复的登录态；服务端 7 天硬过期仍然无法绕过。
        """
        with self._cookie_lock:
            if self.state.get("autoLogin") is False:
                _log("save_session skipped: 已退出登录")
                return False
            keep = []
            if cdp_enabled():
                ws = self._cdp_ws()
                if ws:
                    try:
                        ws.send(json.dumps({"id": 1, "method": "Network.getAllCookies", "params": {}}))
                        while True:
                            r = json.loads(ws.recv())
                            if r.get("id") == 1:
                                cookies = (r.get("result") or {}).get("cookies") or []
                                break
                        keep = [c for c in cookies
                                if _cookie_domain_ok(c.get("domain"))]
                    except Exception as e:
                        _log(f"save_session cdp error: {e}")
                    finally:
                        try:
                            ws.close()
                        except Exception:
                            pass
            if not keep:
                keep = self._cookies_from_window()
            if not keep:
                _log("save_session: no cookies")
                return False
            try:
                exp = self._note_session_expiry(keep)
                dpapi.save_json(COOKIE_FILE, {
                    "at": time.time(), "cookies": keep,
                    "sessionExpiresAt": self.state.get("sessionExpiresAt"),
                })
                _log("save_session: %d cookies, session expires %s"
                     % (len(keep), self.state.get("sessionExpiresAt") or "unknown"))
                return True
            except Exception as e:
                _log(f"save_session error: {e}")
                return False

    def _restore_cookies_native(self, cookies):
        """用 WebView2 CookieManager 回填 Cookie（生产态，无需 CDP 端口）。"""
        native = getattr(self.win, "native", None) if self.win else None
        webview = getattr(native, "webview", None) if native else None
        if not webview:
            _log("restore_session: WebView2 control unavailable")
            return False
        try:
            from System import Action
            valid = []
            now = time.time()
            for c in cookies:
                exp = self._cookie_expiry_ts(c.get("expires"))
                if exp and exp < now:
                    continue
                valid.append(c)

            def _add():
                # CoreWebView2 只能在 UI 线程访问：manager 必须在 Invoke 内部取，
                # 否则会抛 "CoreWebView2 can only be accessed from the UI thread"。
                core = webview.CoreWebView2
                if not core:
                    return
                manager = core.CookieManager
                for c in valid:
                    try:
                        ck = manager.CreateCookie(
                            str(c.get("name") or ""), str(c.get("value") or ""),
                            str(c.get("domain") or ""), str(c.get("path") or "/"))
                        if c.get("httpOnly"):
                            ck.IsHttpOnly = True
                        if c.get("secure"):
                            ck.IsSecure = True
                        manager.AddOrUpdateCookie(ck)
                    except Exception as e:
                        _log(f"restore cookie failed: {e}")

            native.Invoke(Action(_add))
            time.sleep(0.35)
            _log("restore_session: set %d cookies via WebView2" % len(valid))
            return bool(valid)
        except Exception as e:
            _log(f"restore_session native error: {e}")
            return False

    def restore_session(self):
        """启动时回填 Cookie；成功后无需再次扫码。

        只有 profile 里的会话确实失效时才应该调用，避免用旧备份覆盖新 Cookie。
        """
        if not os.path.exists(COOKIE_FILE):
            return False
        try:
            data = dpapi.load_json(COOKIE_FILE)
            cookies = data.get("cookies") or []
        except Exception as e:
            _log(f"restore_session read error: {e}")
            return False
        if not cookies:
            return False
        if cdp_enabled():
            ws = self._cdp_ws()
            if not ws:
                _log("restore_session: no cdp tab")
                return False
            n = 0
            try:
                for c in cookies:
                    params = {k: c.get(k) for k in
                              ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "expires")}
                    params = {k: v for k, v in params.items() if v not in (None, "")}
                    if params.get("expires") and self._cookie_expiry_ts(params["expires"]) < time.time():
                        continue
                    ws.send(json.dumps({"id": 100 + n, "method": "Network.setCookie", "params": params}))
                    n += 1
                time.sleep(0.6)
                _log(f"restore_session: set {n} cookies via CDP")
                return n > 0
            except Exception as e:
                _log(f"restore_session cdp error: {e}")
                return False
            finally:
                try:
                    ws.close()
                except Exception:
                    pass
        return self._restore_cookies_native(cookies)

    def _sync_cooling(self):
        """距上次成功同步是否还没到间隔。

        为什么要有它：以前每次启动都无条件 sync 一遍，一天开五次机就是五次全量拉取
        （汇总 + 免费包 + 付费包 + 多页逐笔 + 身份）。这类接口按频率风控，
        开得越勤越容易被限流，限流之后连手动同步都难。
        用户手动点「同步」不走这里，永远能立刻拉。
        """
        try:
            mins = int(self.interval_min)
        except Exception:
            mins = 60
        if mins <= 0:
            return True          # 设为「仅手动」：启动时一次都不打
        if self.state.get("status") != "connected" or not self.state.get("cloud"):
            return False         # 没有可用缓存，必须同步一次
        last = self.state.get("lastSync")
        if not last:
            return False
        try:
            lt = dt.datetime.strptime(str(last), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return False
        return (dt.datetime.now() - lt).total_seconds() < mins * 60

    def try_restore(self):
        """启动时调用：登录态来自 WebView2 持久化 profile，能同步就同步。

        Cookie 本来就跟 profile 一起落盘，所以不再依赖 CDP 回填；
        只有开发态（WB_CDP=1）才额外把 session.bin 里的 Cookie 灌一次。
        """
        if not self.state.get("autoLogin", True):
            _log("try_restore skipped: 用户已退出登录")
            return False
        # 先判再睡：以前是 sleep(2.0) 之后才判，这 2 秒里用户点了登录窗，
        # 醒来照样往下走，第一次导航已经发出去了 —— 拦不住，等于没拦。
        if self._login_active:
            _log("try_restore skipped: 用户正在扫码登录，别去动他的窗口")
            return False
        # 备份里记着 session Cookie 的硬到期时间：已经过期就别再拿旧数据装正常，
        # 直接进过期态并弹一次登录，避免用户盯着几天前的余额。
        exp_text = self.state.get("sessionExpiresAt")
        if exp_text:
            try:
                exp = dt.datetime.strptime(str(exp_text), "%Y-%m-%d %H:%M")
                if exp < dt.datetime.now():
                    with self.lock:
                        self.state["status"] = "expired"
                        self.state["lastError"] = "登录会话已过期（服务端 7 天硬过期）"
                    self._save_cache()
                    self._fire_status()
                    if not self._expired_notified and self.on_expired:
                        self._expired_notified = True
                        threading.Thread(target=self._fire_expired, daemon=True).start()
                    _log("try_restore: session expired at %s" % exp_text)
                    return False
            except Exception:
                pass
        time.sleep(2.0)
        # 睡的这 2 秒里用户也可能刚点开登录窗：再确认一次，省得白等 4.5 秒导航
        if self._login_active:
            _log("try_restore skipped: 用户刚打开登录窗")
            return False
        # profile 被清理、关机太急没落盘、或升级换了 UserDataFolder 时，
        # 先回填上一次同步成功时备份的 Cookie。只有没有备份/开发态 CDP 才跳过。
        # 这一步不依赖当前页面是否已加载，CookieManager 可以直接写域 Cookie。
        if not cdp_enabled() and os.path.exists(COOKIE_FILE):
            self.restore_session()
            if self._login_active:
                _log("try_restore aborted after cookie restore")
                return False
        # 冷却期内一次网络请求都不打 —— 那就连页面都不用导。
        # 以前是先 sleep 2s + 导航 /app 等 3.5s，才来判断冷却，启动白等 5.5 秒。
        # 但"上次判定已过期"必须例外：轮询已经跳过 expired 不再重试，这里再按冷却跳过，
        # 就再没有任何人去探一次了 —— 界面会一直卡在"登录已失效"，只能手动点。
        if self._sync_cooling() and self.state.get("status") != "expired":
            # 开发态（CDP）还有一份 Cookie 在 session.bin 里：不回填的话，
            # 紧随其后的自动签到会 401。生产态 profile 自带持久 Cookie，不必多导一次页面。
            if cdp_enabled() and os.path.exists(COOKIE_FILE):
                self._nav(ORIGINS[0] + PROFILE_PATH, wait=4.5)
                if not self._login_active:
                    self.restore_session()
            _log("try_restore: 距上次同步不足 %s 分钟，直接用缓存，跳过主动同步" % self.interval_min)
            return bool(self.state.get("cloud"))

        # 需要同步：直接导到 profile 页。billing 接口要的就是"页面刚加载过这里"，
        # 以前先导 /app 再导这里，等于多等一次整页加载。
        self._nav(ORIGINS[0] + PROFILE_PATH, wait=6.0)
        if self._login_active:
            _log("try_restore aborted: 用户开始扫码登录")
            return False
        # profile 里的 Cookie 可能因为关机太急/升级/清理而没落盘；
        # 只有现场探测确实失效时才用 session.bin 覆盖，避免拿旧备份盖掉新会话。
        if os.path.exists(COOKIE_FILE) and self._console_status() in (401, 403):
            _log("try_restore: profile session invalid, trying session.bin")
            if self.restore_session():
                self._nav(ORIGINS[0] + PROFILE_PATH, wait=5.0)
        elif cdp_enabled() and os.path.exists(COOKIE_FILE):
            self.restore_session()

        res = self.sync(wait=6)
        if res.get("busy"):
            _log("try_restore: sync busy, retry in 1.5s")
            time.sleep(1.5)
            res = self.sync(wait=4)
        _log(f"try_restore sync ok={res.get('ok')} error={res.get('error') or ''}")
        return bool(res.get("ok"))

    # ---------------- 同步 ----------------

    def sync(self, force_nav=False, wait=0):
        if not self.win:
            return {"ok": False, "error": "no window"}
        # 扫码期间后台同步一律让路：页面停在 /login，任何导航都会把二维码刷掉，
        # 而 fetch 也只会拿到 401 —— 白打一轮、写一条 auth 日志、还会把状态错标成"过期"，
        # 进而触发 on_expired 再弹一次登录窗（又是导航，二维码又重画）。
        # force_nav=True 只由 _watch_login 在探到 200 之后传入。
        if self._login_active and not force_nav:
            return {"ok": False, "error": "正在扫码登录，完成后会自动同步",
                    "state": self.snapshot(), "login": True}
        try:
            got = (self._sync_lock.acquire(timeout=max(0.0, float(wait)))
                   if wait and float(wait) > 0 else self._sync_lock.acquire(blocking=False))
        except Exception:
            got = self._sync_lock.acquire(blocking=False)
        if not got:
            _log("sync skipped: another sync/checkin/task is holding the page lock")
            return {"ok": False, "state": self.snapshot(), "busy": True, "retryAfter": 2}
        self._syncing = True
        t0 = time.time()
        try:
            bill = None
            last_err = ""
            used_origin = ""
            for origin in ORIGINS:
                for attempt in range(2):
                    # 页面已经在这个域里就直接发请求，不再每次同步都整页重载一遍
                    # （一次重载要拉 HTML/JS/CSS，几百 KB，纯属白花）。
                    # 兜底：第一次拿不到数据时，重试会强制导航一次再试。
                    # 扫码成功那一瞬间页面还停在 /login，此时直接 fetch 会 401：
                    # billing 接口要求页面刚加载过 /profile/plans-usage 才认这个会话。
                    # 进入 sync 之后用户才点开登录窗（TOCTOU）：立刻收工，别在登录页上打接口。
                    # 这一句是"二维码被刷掉"最常见的真实时序 —— 用户点开登录窗的同时，
                    # 30 秒轮询正好醒来，need_nav 因为 "/login in href" 成立而导航。
                    if self._login_active and not force_nav:
                        _log("sync aborted: 用户开始扫码登录")
                        return {"ok": False, "error": "正在扫码登录，完成后会自动同步",
                                "state": self.snapshot(), "login": True}
                    need_nav = ((attempt > 0) or (not self._on_origin(origin))
                                or ("/login" in self._href()))
                    if need_nav:
                        self._nav(origin + PROFILE_PATH, wait=6.0, force=force_nav)
                    else:
                        time.sleep(0.15)

                    since = self._usage_since()
                    self.win.evaluate_js("window.__wbBill=null; window.__wbSince=%s;" % json.dumps(since))
                    self.win.evaluate_js(SYNC_JS)
                    raw = None
                    # 每页 500 条最多 40 页，慢网下 9 秒会把正常拉取误判成失败。
                    for _ in range(90):
                        time.sleep(0.5)
                        try:
                            raw = self.win.evaluate_js("JSON.stringify(window.__wbBill||null)")
                        except Exception:
                            raw = None
                        if raw and raw not in ("null", "undefined"):
                            break
                    bill = json.loads(raw) if raw and raw != "null" else None
                    if bill and bill.get("ok"):
                        used_origin = origin
                        break
                    last_err = "%s: %s" % (origin, (bill or {}).get("error") or (
                        "summary status=%s" % (((bill or {}).get("summary") or {}).get("status"))))
                    _log(f"sync attempt {origin} #{attempt + 1} failed: {last_err}")
                if bill and bill.get("ok"):
                    break

            if not bill or not bill.get("ok"):
                raise RuntimeError(last_err or "接口未返回数据")

            _probe_sources(bill)
            if bill.get("usageFailed"):
                _log("sync: usage request failed (%s), using cached rows if any"
                     % (bill.get("error") or "unknown"))
            if bill.get("usageTruncated"):
                _log("sync: usage rows truncated at page limit 40x500 (超重账号)")
            mapped = self._map(bill, self.state.get("usageBase") or self.state.get("usageRows") or [])

            # —— 降级保护 ——
            # 接口字段改名/分页失效时，最伤人的不是报错，而是"看起来同步成功、数字全变 0"。
            # 这里做两件事：明显不合理的新值不覆盖旧值，并打上 stale 标记让界面说明。
            prev = (self.state.get("cloud") or {})
            fresh = mapped["cloud"]
            stale_note = ""
            try:
                old_avail = prev.get("available") or 0
                new_rows = mapped.get("usageRows") or []
                # 只有字段缺失才算异常。服务端明确返回 0 是"真的用完了"，
                # 沿用旧余额会让人永远看不到余量为 0。
                if old_avail > 0 and not fresh.get("availableKnown", True):
                    fresh["available"] = old_avail
                    fresh["total"] = prev.get("total") or fresh.get("total") or 0
                    fresh["used"] = prev.get("used") or 0
                    stale_note = "云端余额字段缺失，沿用上次数据"
                elif (prev.get("used", 0) > 0 and not new_rows
                      and fresh.get("cycleStartText") == prev.get("cycleStartText")
                      and (fresh.get("used") or 0) >= (prev.get("used") or 0)):
                    # 新周期开始（起点变了或已用归零）时不能沿用上个周期的明细。
                    mapped["usageRows"] = self.state.get("usageRows") or []
                    mapped["usageBase"] = self.state.get("usageBase") or self.state.get("usageRows") or []
                    mapped["daily"] = self.state.get("daily") or []
                    stale_note = "本次没有取到逐笔明细，沿用上次数据"
            except Exception as e:
                _log(f"degrade check error: {e}")
            if stale_note:
                fresh["stale"] = stale_note
                _log("sync degraded: %s" % stale_note)

            with self.lock:
                self.state.update({
                    "status": "connected",
                    "cloud": fresh,
                    "packages": mapped["packages"],
                    "daily": mapped["daily"],
                    "cloudWeek": mapped.get("cloudWeek"),
                    "cloudModels": mapped.get("cloudModels") or [],
                    "cloudClients": mapped.get("cloudClients") or {},
                    "clientSeeded": True,       # 本次已是完整窗口：下次回增量
                    "usageRows": mapped.get("usageRows") or [],
                    # usageRows 只给界面看；这份不限 1500，专用于下次增量合并。
                    "usageBase": mapped.get("usageBase") or mapped.get("usageRows") or [],
                    "user": mapped["user"],
                    "lastSync": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "lastError": None,
                    "softFail": None,
                    "failStreak": 0,
                    "suspect": False,
                    "origin": used_origin,
                })
            self._expired_notified = False      # 连上了：下次过期可以再提醒一次
            _clear_logout_marker()
            self._save_cache()
            threading.Thread(target=self.save_session, daemon=True).start()
            threading.Thread(target=self._fire_status, daemon=True).start()
            threading.Thread(target=self._fire_synced, daemon=True).start()
            _log(f"sync ok available={mapped['cloud'].get('available')} "
                 f"groups={len(mapped['packages'])} daily={len(mapped['daily'])} "
                 f"took={time.time() - t0:.1f}s")
            return {"ok": True, "state": self.snapshot()}
        except Exception as e:
            msg = str(e)
            # 只有"会话不可用"才算过期。网络抖动 / 接口超时也判成过期的话，
            # 界面会一直显示"登录已失效"，用户只能重新扫码 —— 这是误判，不是事实。
            auth_like = any(k in msg for k in ("401", "403", "登录", "会话"))
            with self.lock:
                had_cloud = bool(self.state.get("cloud"))
                if auth_like:
                    self.state["status"] = "expired"
                elif had_cloud:
                    # 断网 / 超时 / 接口 5xx 不该把界面打回"未连接"：
                    # 上次的云端数据仍然有效，继续用，只是标明"这一轮没取到"。
                    # 以前无条件置 error，结果 60 分钟轮询直接停摆，只能手动重启。
                    self.state["status"] = "connected"
                    self.state["softFail"] = msg[:120]
                else:
                    self.state["status"] = "error"
                self.state["lastError"] = msg[:120]
                if not auth_like:
                    streak = int(self.state.get("failStreak") or 0) + 1
                    self.state["failStreak"] = streak
                    # 非公开接口最容易"悄悄改字段"：报错能看见，字段改了却可能返回 200 空数据。
                    # 连续 3 次非登录类失败，就在界面上提示去检查版本，别让人一直重试。
                    self.state["suspect"] = streak >= 3
            self._save_cache()
            threading.Thread(target=self._fire_status, daemon=True).start()
            _log(f"sync failed ({'auth' if auth_like else 'transient'}, "
                 f"{time.time() - t0:.1f}s): {e}")
            if auth_like:
                # 光看"401"分不清两种完全不同的故障：
                #   Cookie 还在且没过期 → 服务端不认了（被踢 / 风控），只能重扫；
                #   Cookie 没了或已过期 → profile 没落盘（storage_path 不对 / 被清理），重扫也可能反复。
                # 这行日志就是给下一次排障用的，所以必须无条件打印，且绝不能抛异常。
                _log("sync auth diag: " + _cookie_diag(self.win))
            # 过期就主动弹登录窗：一次过期只弹一次，同步成功后在上面复位。
            # 注意必须放在 self.lock 之外 —— open_login 自己也要拿这把锁。
            # 扫码后的 force_nav 同步失败时不要再弹登录窗：
            # 那会把刚扫好的页面又拉回二维码，用户只能重扫。
            if (auth_like and not self._expired_notified and self.on_expired
                    and not self._login_active):
                self._expired_notified = True
                threading.Thread(target=self._fire_expired, daemon=True).start()
            return {"ok": False, "error": msg, "state": self.snapshot()}
        finally:
            self._syncing = False
            self._sync_lock.release()

    def revalidate(self):
        """签到/任务接口报 401 时做一次真实复核，避免误判或静默过期。

        返回 True 表示会话仍然可用；False 表示已确认失效（会触发一次 on_expired）。
        只发一次只读 summary，不写任何数据。
        """
        if self._login_active or not self.win:
            return bool(self.state.get("status") == "connected")
        st = self._console_status()
        if st in (401, 403):
            with self.lock:
                self.state["status"] = "expired"
                self.state["lastError"] = "登录已过期（HTTP %s）" % st
            self._save_cache()
            threading.Thread(target=self._fire_status, daemon=True).start()
            if not self._expired_notified and self.on_expired:
                self._expired_notified = True
                threading.Thread(target=self._fire_expired, daemon=True).start()
            _log("revalidate -> expired (confirmed %s)" % st)
            return False
        if st == 200:
            recovered = False
            with self.lock:
                if self.state.get("status") == "expired":
                    self.state["status"] = "connected"
                    self.state["lastError"] = None
                    recovered = True
            if recovered:
                self._expired_notified = False
                self._save_cache()
                threading.Thread(target=self._fire_status, daemon=True).start()
            return True
        return bool(self.state.get("status") == "connected")

    def _fire_expired(self):
        try:
            self.on_expired()
        except Exception as e:
            _log(f"on_expired callback failed: {e}")

    def _fire_synced(self):
        try:
            if self.on_synced:
                self.on_synced()
        except Exception as e:
            _log(f"on_synced callback failed: {e}")

    def _fire_status(self):
        try:
            if self.on_status:
                self.on_status(self.meta_snapshot())
        except Exception as e:
            _log(f"on_status callback failed: {e}")

    def meta_snapshot(self):
        """轻量状态：前端轮询只拿这几个字段，不重复搬 1500 条 usageRows。"""
        with self.lock:
            return {
                "status": self.state.get("status"),
                "lastSync": self.state.get("lastSync"),
                "lastError": self.state.get("lastError"),
                "softFail": self.state.get("softFail"),
                "suspect": self.state.get("suspect"),
                "failStreak": self.state.get("failStreak"),
                "interval": self.state.get("interval"),
                "autoLogin": self.state.get("autoLogin"),
                "sessionExpiresAt": self.state.get("sessionExpiresAt"),
                "busy": self._syncing,
            }

    def _usage_since(self):
        """增量扫描起点（保护账号，避免每次都全量拉 30 天）。

        规则：
        - 有缓存：从"缓存里最新一天 - 2 天"开始（覆盖跨天延迟入账），最多回看 30 天；
        - 缓存断档超过 25 天：说明很久没同步，回退成完整 30 天；
        - 无缓存：完整 30 天。
        已经过去的日期账单不会变，重复拉只会增加请求量，没有信息增量。
        """
        today = dt.date.today()
        full = (today - dt.timedelta(days=29)).isoformat()
        # 补过一次完整窗口就够了，用 clientSeeded 记住。
        # 不能拿"还有没有空 client"当判据：服务端有些历史行永远不带 client（实测 13 条），
        # 那样每次同步都会退化成 30 天全量，正好撞上要避开的频率风控。
        base_rows = self.state.get("usageBase") or self.state.get("usageRows") or []
        if not self.state.get("clientSeeded") and any(
                not r.get("client") for r in base_rows):
            return full
        days = [d.get("date") for d in (self.state.get("daily") or []) if d.get("date")]
        if not days:
            return full
        try:
            last = dt.date.fromisoformat(max(days))
        except Exception:
            return full
        if (today - last).days > 25:
            return full
        start = last - dt.timedelta(days=2)
        return max(full, start.isoformat())

    def _map(self, bill, prev_rows=None):
        sm = ((bill.get("summary") or {}).get("json") or {}).get("data") or {}
        available_raw = sm.get("TotalCredits")
        available = _num(available_raw)
        groups = sm.get("CreditGroups") or []
        packages = []
        for g in groups:
            packages.append({
                "kind": g.get("Kind") or "",
                "name": g.get("Name") or g.get("Kind") or "",
                "total": _num(g.get("CycleTotalCapacity")),
                "remain": _num(g.get("CycleRemainCapacity")),
                "used": _num(g.get("CycleUsedCapacity")),
            })
        total = sum(p["total"] for p in packages) or available
        used = sum(p["used"] for p in packages)

        # 有效期：仍有余额的积分包里最早的到期时间（最先过期的最该关注）。
        # 周期起点不能简单取所有包的最小值：套餐会同时带回上一周期的旧包，
        # 取 min 会把对账窗口拉回上一周期，界面就会显示"逐笔与已用差 340%"这种假告警。
        expiries, starts = [], []
        active_starts, active_ends = [], []
        today_iso = dt.date.today().isoformat()
        for src in (bill.get("free"), bill.get("paid")):
            accs = (((src or {}).get("json") or {}).get("data") or {}).get("Accounts") or []
            for a in accs:
                remain = _num(a.get("CycleCapacityRemainPrecise")
                              or a.get("CycleCapacityRemain")
                              or a.get("CapacityRemain") or 0)
                capacity = _num(a.get("CycleTotalCapacity") or a.get("CycleCapacity") or 0)
                start = str(a.get("CycleStartTime") or "")[:19]
                end = str(a.get("CycleEndTime") or "")[:19]
                if start:
                    starts.append(start)
                # 只把"今天仍在有效期内"的包算进当前周期：
                # end 为空视为长期有效；end 已过则属于上一周期。
                if start and start[:10] > today_iso:
                    continue
                if end and end[:10] < today_iso:
                    continue
                # 没有结束时间的包视为当前周期（可能已经用尽，但仍参与周期起点）；
                # 有结束时间且今天已过的包才是上一周期，必须排除。
                # 否则两周期的包混在一起，对账窗口会凭空多出 300%+。
                if remain > 0 or capacity > 0 or not end:
                    if start:
                        active_starts.append(start)
                    if end:
                        active_ends.append(end)
                if remain <= 0:
                    continue
                if end and end[:10] >= today_iso:
                    expiries.append(end)
        expire_at = min(expiries) if expiries else ""
        # 当前周期取有效包里最早的起点（套餐基础包通常最早；后买的加量包不会把窗口拉晚）。
        cycle_start = (min(active_starts) if active_starts
                       else (min(starts) if starts else ""))[:10]
        cycle_end = (max(active_ends) if active_ends else "")[:10]

        # ---- 逐笔：归一化 + 与缓存合并 ----
        # 增量扫描只拉"上次之后"的窗口，因此必须把新数据并进缓存，否则视图会缺历史。
        #
        # 去重有**两把键**：
        #   1) requestId —— 同一条记录的重复拉取；
        #   2) 内容键（秒级时间 + 模型 + 积分 + 用途）—— 云端会把同一笔请求
        #      在不同次返回里生成不同的 requestId（实测 10-20 整天几乎每笔都成对出现），
        #      只按 id 去重会让日历/趋势的每日合计凭空多出 60%+。
        #      校验：周期内逐笔合计 2369.92，账号自报"已用"1416.39；按内容去重后 1453.96。
        raw_rows = ((((bill.get("usage") or {}).get("json") or {}).get("data") or {}).get("data")) or []
        merged = {}
        seen_content = {}

        def _add(t, credit, model, purpose, rid, client):
            key = (t, model, round(credit, 4), purpose)
            seen_rid = seen_content.get(key)
            if seen_rid is not None:
                # 同一条记录重复返回：这次若能拿到来源就补上。
                # 旧缓存里的行没有 client，只按内容去重会让它们永远显示"未标注"。
                if client and not merged[seen_rid].get("client"):
                    merged[seen_rid]["client"] = client
                return
            seen_content[key] = rid
            merged[rid] = {"requestTime": t, "credit": credit,
                           "model": model, "agentPurpose": purpose, "client": client}

        for r in (prev_rows or []):
            t = str(r.get("t") or r.get("requestTime") or "")[:19]
            if not t:
                continue
            rid = r.get("id") or r.get("requestId") or "%s|%s|%s" % (t, r.get("model"), r.get("credit"))
            _add(t, _num(r.get("credit")), str(r.get("model") or ""),
                 str(r.get("purpose") or r.get("agentPurpose") or ""), rid,
                 str(r.get("client") or ""))
        for r in raw_rows:
            t = str(r.get("requestTime") or "")[:19]
            if not t:
                continue
            rid = str(r.get("requestId") or "%s|%s|%s" % (t, r.get("model"), r.get("credit")))
            _add(t, _num(r.get("credit")), str(r.get("model") or ""),
                 str(r.get("agentPurpose") or ""), rid,
                 str(r.get("client") or ""))

        cutoff = (dt.date.today() - dt.timedelta(days=29)).isoformat()
        rows_all = [v for v in merged.values() if str(v.get("requestTime") or "")[:10] >= cutoff]
        rows_all.sort(key=lambda x: x["requestTime"], reverse=True)

        # 服务端可能同时带回上一周期和本周期的积分包。若只按最早起点算，
        # 会把上一周期的消耗算进"本周期逐笔"，对账差额虚高数倍。
        # 用账号自报的 used 反推：哪个起点之后的逐笔合计最接近 used，哪个就是当前周期。
        candidates = sorted(set(active_starts))
        if used > 0 and len(candidates) > 1:
            def _sum_since(start):
                d = start[:10]
                return sum(_num(r.get("credit")) for r in rows_all
                           if str(r.get("requestTime") or "")[:10] >= d)
            best = min(candidates, key=lambda s: abs(_sum_since(s) - used))
            if best[:10] != cycle_start:
                _log("cycle start refined: %s -> %s (candidates=%d: %s used=%.2f)"
                     % (cycle_start, best[:10], len(candidates),
                        ",".join(c[:10] for c in candidates[-8:]), used))
                cycle_start = best[:10]

        # 聚合一律用全量。以前先把 rows 截断到 1500 条再算 daily，
        # 重度账号第 30 天那一头会被静默砍掉，日历/趋势与"已用"永远对不上。
        daily = {}
        # 按来源（客户端）聚合：余额/额度/周期是账号级的，拆不了；
        # 能拆的只有"消耗"这条线。聚合必须在这里做 —— usageRows 有 1500 条上限，
        # 前端拿它过滤算日历，重度账号会悄悄少掉历史。
        client_agg = {}
        for r in rows_all:
            t = str(r.get("requestTime") or "")[:10]
            if not t:
                continue
            credit = _num(r.get("credit"))
            rec = daily.setdefault(t, {"points": 0.0, "calls": 0})
            rec["points"] = round(rec["points"] + credit, 2)
            rec["calls"] += 1

            cid = str(r.get("client") or "")
            ca = client_agg.setdefault(cid, {"points": 0.0, "calls": 0, "days": {}, "models": {}})
            ca["points"] = round(ca["points"] + credit, 2)
            ca["calls"] += 1
            day = ca["days"].setdefault(t, {"date": t, "points": 0.0, "calls": 0})
            day["points"] = round(day["points"] + credit, 2)
            day["calls"] += 1
            m = str(r.get("model") or "未知模型")
            ms = ca["models"].setdefault(m, {"points": 0.0, "calls": 0})
            ms["points"] = round(ms["points"] + credit, 2)
            ms["calls"] += 1

        cloud_clients = {}
        for cid, ca in client_agg.items():
            cloud_clients[cid] = {
                "points": ca["points"],
                "calls": ca["calls"],
                "days": [ca["days"][k] for k in sorted(ca["days"])],
                "models": [{"name": k, "points": round(v["points"], 2), "calls": v["calls"]}
                           for k, v in sorted(ca["models"].items(), key=lambda kv: -kv[1]["points"])],
            }

        # 逐笔明细（云端口径）：换一台电脑登录同一账号，看到的也是这一份。
        # 只在这里限量 —— account.json 不能无限长，但统计口径不受这个上限影响。
        usage_rows = []
        for rid, v in merged.items():
            t = v["requestTime"]
            if t[:10] < cutoff:
                continue
            usage_rows.append({"id": rid, "t": t, "credit": round(v["credit"], 4),
                               "model": v["model"], "purpose": v["agentPurpose"],
                               "client": v["client"]})
        usage_base = list(usage_rows)
        usage_base.sort(key=lambda x: x["t"], reverse=True)
        usage_rows = usage_base[:1500]

        # 账号身份（昵称/头像/手机号）
        ident = {}
        try:
            accs = (((bill.get("identity") or {}).get("data") or {}).get("accounts")) or []
            if accs:
                a0 = accs[0]
                ident = {
                    "nickname": a0.get("nickname") or "",
                    "avatar": a0.get("avatarUrl") or "",
                    "phone": a0.get("phoneNumber") or "",
                    # UID / UIN 不落盘：本地任何地方都不展示它们，
                    # 只留一个不可逆哈希用于区分账号（多账号功能会用到这个哈希）。
                    "uidHash": hashlib.sha256(
                        str(a0.get("uid") or "").encode("utf-8")).hexdigest()[:16],
                    "accountType": a0.get("type") or "",
                }
        except Exception:
            pass

        # 云端按天 × 模型（用于近 7 天堆叠，优先于本地估算）
        by_day_model = {}
        for r in rows_all:
            t = str(r.get("requestTime") or "")[:10]
            m = str(r.get("model") or "未知模型")
            if not t:
                continue
            by_day_model.setdefault(t, {})
            by_day_model[t][m] = round(by_day_model[t].get(m, 0) + _num(r.get("credit")), 2)
        model_totals = {}
        for d, mv in by_day_model.items():
            for m, v in mv.items():
                model_totals[m] = round(model_totals.get(m, 0) + v, 2)
        cloud_models = [k for k, _v in sorted(model_totals.items(), key=lambda kv: -kv[1])]

        # 近 30 天 × 模型（含调用次数）：模型使用量卡片的云端口径
        model_stats = {}
        for r in rows_all:
            m = str(r.get("model") or "未知模型")
            st = model_stats.setdefault(m, {"points": 0.0, "calls": 0})
            st["points"] += _num(r.get("credit"))
            st["calls"] += 1
        cloud_models_detail = [{"name": k, "points": round(v["points"], 2), "calls": v["calls"]}
                               for k, v in sorted(model_stats.items(), key=lambda kv: -kv[1]["points"])]
        cloud_week = []
        for i in range(6, -1, -1):
            day = (dt.date.today() - dt.timedelta(days=i)).strftime("%Y-%m-%d")
            mv = by_day_model.get(day, {})
            cloud_week.append({
                "date": day[5:],
                "weekday": "日一二三四五六"[(dt.date.today() - dt.timedelta(days=i)).isoweekday() % 7],
                "values": [round(mv.get(m, 0), 2) for m in cloud_models],
                "total": round(sum(mv.values()), 2),
                "isToday": i == 0,
            })

        # 对账：逐笔合计 vs 账号自报"周期已用"，**只在同一个周期内比**。
        # 踩过的坑：29 天窗口里包含周期开始前的消耗，会让差额从 2.4% 虚高到 9.4%。
        cycle_from = (cycle_start or "")[:10]
        rows_cycle = [r for r in rows_all
                      if not cycle_from or str(r.get("requestTime") or "")[:10] >= cycle_from]
        rows_sum = round(sum(_num(r.get("credit")) for r in rows_cycle), 2)
        drift = round(rows_sum - used, 2) if used > 0 else 0.0
        drift_pct = round(drift / used, 4) if used > 0 else 0.0
        # 逐笔接口默认只拉最近 29 天；周期起点更早时，逐笔必然覆盖不全，
        # 此时不能拿它和"云端已用"对账，界面也不该展示差额。
        coverage_start = (dt.date.today() - dt.timedelta(days=29)).isoformat()
        coverage_complete = bool(cycle_from and cycle_from >= coverage_start)
        reconcile = {
            "used": round(used, 2),
            "rowsSum": rows_sum,
            "drift": drift,
            "driftPct": drift_pct,
            "cycleStart": cycle_from,
            "coverageStart": coverage_start,
            "coverageComplete": coverage_complete,
        }

        # 云端返回的到底是"逐笔调用"还是"聚合后的计费记录"？
        # 实测 10-21 起全部落在 5 分钟整点上（秒=00 且分钟是 5 的倍数），
        # 更早的记录是分钟级 —— 说明服务端已改为按「5 分钟 × 模型」聚合。
        # 判定只看**今天**：KPI 展示的是今天的笔数，历史混粒度不影响今天的标签。
        def _is_bucket(t):
            s = str(t or "")
            try:
                return s[17:19] == "00" and int(s[14:16]) % 5 == 0
            except (ValueError, IndexError):
                return False

        today_s = dt.date.today().isoformat()
        today_rows = [r for r in rows_cycle if str(r.get("requestTime") or "")[:10] == today_s]
        bucket_n = sum(1 for r in today_rows if _is_bucket(r.get("requestTime")))
        count_kind = "bucket" if today_rows and bucket_n / len(today_rows) >= 0.8 else "request"

        return {
            "user": dict({"plan": sm.get("SubscriptionPackageName") or "",
                          "paid": bool(sm.get("IsPaidUser"))}, **ident),
            "cloudWeek": {"models": cloud_models, "days": cloud_week},
            "cloudModels": cloud_models_detail,
            "cloudClients": cloud_clients,
            "usageRows": usage_rows,
            # 用于下一次增量合并的全量基数；不限 1500，
            # 否则超重账号每次同步都会丢掉最早几天的明细。
            "usageBase": usage_base,
            "cloud": {
                "available": round(available, 2),
                "availableKnown": available_raw is not None,
                "total": round(total, 2),
                "used": round(used, 2),
                "rowsSum": rows_sum,
                "drift": drift,
                "driftPct": drift_pct,
                "countKind": count_kind,
                "cycleRows": len(rows_cycle),
                "expireAtText": _date(expire_at),
                "cycleStartText": cycle_start,
                "cycleEndText": cycle_end,
                "reconcile": reconcile,
                "source": "billing/meter",
            },
            "packages": packages,
            "daily": [{"date": k, "points": v["points"], "calls": v["calls"]}
                      for k, v in sorted(daily.items())][-90:],
        }

    # ---------------- 轮询 / 设置 ----------------

    def start_polling(self):
        def loop():
            while not self._stop:
                time.sleep(30)
                # 会话已过期 / 用户正在扫码：一律不碰窗口，等用户动作。
                # 以前过期后每 30 秒还 sync 一次，永远 401；而 sync 里 "/login in href"
                # 会反复把登录页导到 /profile，站点 302 回来，二维码就这么被刷掉了。
                # 恢复是自动的：_watch_login 扫码成功后会写 status=connected + lastSync，
                # 下一个 30 秒 tick 这两个条件都不成立，轮询自然接上。
                # 注意只跳过 expired，不能把 logining 也加进来 —— cancel_login() 不改 status，
                # logining 没有任何出口，跳了就会永久停摆。
                st = self.state.get("status")
                if st == "expired" or self._login_active:
                    continue
                # 门槛用"有没有云端数据"而不是"状态是不是 connected"：
                # 一次网络失败会把状态改成 error，用状态判断就再也不重试了。
                # 但刚登录后第一次同步就失败时云数据还是空的，这里放行 error，
                # 让它按间隔自动重试；没登录（disconnected/logining）仍然不动。
                if self.state.get("cloud") is None and st != "error":
                    continue
                if self.interval_min <= 0:        # 0 = 仅手动，不做任何自动请求
                    continue
                last = self.state.get("lastSync")
                due = True
                if last:
                    try:
                        due = (dt.datetime.now() - dt.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() >= self.interval_min * 60
                    except Exception:
                        due = True
                if due:
                    try:
                        self.sync()
                    except Exception:
                        pass
        threading.Thread(target=loop, daemon=True).start()

    def set_interval(self, minutes):
        try:
            iv = max(0, int(minutes))
        except Exception:
            iv = 60
        self.interval_min = iv          # 0 表示"仅手动"，不能被折叠成 60
        with self.lock:
            self.state["interval"] = self.interval_min
        self._save_cache()
        self._fire_status()
        return {"ok": True, "interval": self.interval_min}

    def logout(self):
        """断开账号：清数据、删会话存档、关闭自动回填，并尽力清掉 profile 里的 Cookie。

        与正在进行的同步互斥：否则同步结束后会把账号数据又写回内存/缓存。
        httpOnly Cookie 当前页面删不掉：留一个标记，下次启动时从 Cookie 库里清掉。
        """
        got = self._sync_lock.acquire(timeout=15)
        if not got:
            # 正在同步时不能清空：同步完成后会把账号数据重新写回并删掉 logout 标记。
            return {"ok": False, "busy": True,
                    "error": "正在同步云端数据，大约几秒后再退出登录",
                    "state": self.snapshot()}
        try:
            with self.lock:
                self.state.update({"status": "disconnected", "user": None, "cloud": None,
                                   "packages": [], "daily": [], "cloudWeek": None, "cloudModels": [],
                                   "cloudClients": {}, "clientSeeded": False,
                                   # usageRows 也要清：否则退出登录后流水页还挂着上一个账号的逐笔记录
                                   "usageRows": [],
                                   "usageBase": [],
                                   "lastSync": None, "lastError": None,
                                   "softFail": None, "failStreak": 0, "suspect": False,
                                   "sessionExpiresAt": None, "autoLogin": False})
                keep = {k: self.state[k] for k in ("interval", "autoLogin")}
            # 与同步完成后的 save_session 线程互斥：否则刚删掉的 session.bin
            # 可能被后台线程重新写回来。
            with self._cookie_lock:
                try:
                    if os.path.exists(COOKIE_FILE):
                        os.remove(COOKIE_FILE)
                        _log("logout: session.bin removed")
                except Exception as e:
                    _log(f"logout: remove session failed {e}")
                try:
                    with open(LOGOUT_MARKER, "w", encoding="utf-8") as f:
                        f.write("1")
                except Exception as e:
                    _log(f"logout: write marker failed {e}")
            # 缓存只留设置项，账号数据不留在磁盘上。
            try:
                fsutil.save_json(CACHE, keep, indent=2)
            except Exception as e:
                _log(f"logout: write cache failed {e}")
            self._clear_profile_cookies()
            self._fire_status()
            return {"ok": True}
        finally:
            if got:
                self._sync_lock.release()

    def _clear_profile_cookies(self):
        """尽力清掉登录窗所在域的 Cookie。

        httpOnly 的 Cookie 由浏览器保护，脚本删不掉（会在过期后自然失效），
        但至少把可删的都删掉、localStorage 清空，避免下次打开登录窗还是已登录态。
        """
        if not self.win:
            return
        js = """
        (() => {
          document.cookie.split(';').forEach(c => {
            const n = (c.split('=')[0] || '').trim();
            if (n) document.cookie = n + '=;expires=Thu, 01 Jan 1970 00:00:00 GMT;path=/';
          });
          try { localStorage.clear(); sessionStorage.clear(); } catch (e) {}
        })();
        """
        try:
            self.win.evaluate_js(js)
            _log("logout: profile cookies cleared (best effort)")
        except Exception as e:
            _log(f"logout: clear cookies failed {e}")

    def probe(self):
        return self.sync()

    def snapshot(self):
        with self.lock:
            # usageBase 只用于合并，不回给界面：它可能比 usageRows 大很多。
            d = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
                 for k, v in self.state.items() if k != "usageBase"}
        d["busy"] = self._syncing
        return d
