#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, sys, time, json, random, base64, ctypes, requests, subprocess
import urllib.request, urllib.parse, urllib.error
from datetime import datetime
from seleniumbase import SB

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱,只用于通知使用，可随意填写
PASSWORD      = os.environ.get("PASSWORD") or ""        # 邮箱密码登录方式（方式3）, SESSION_TOKEN 与 Discord 都失效时的兜底
FORCE_PASSWORD_LOGIN = os.environ.get("FORCE_PASSWORD_LOGIN", "false").lower() == "true"  # 手动触发时强制只走密码登录，用于测试
SESSION_TOKEN = os.environ.get("SESSION_TOKEN") or ""   # session token，默认登录方式,非必须
DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN") or ""   # Discord Token 备用登录方式, 失败时才使用,必须填写
GH_TOKEN      = os.environ.get("GH_TOKEN") or ""        # GitHub PAT token,用于自动更新session token,可选
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token

# 浏览器环境伪装/持久化（2026-12-24 新增：应对 Cloudflare Turnstile 对自动化环境的风险评分）
BROWSER_TZ    = os.environ.get("BROWSER_TZ") or ""        # 浏览器时区，如 Asia/Shanghai；留空=按出口IP地理位置自动识别
BROWSER_LANG  = os.environ.get("BROWSER_LANG") or "zh-CN" # 浏览器语言
PROFILE_DIR   = os.environ.get("PROFILE_DIR") or ""       # Chrome 用户数据目录，持久化 Cookie/访问历史；留空=每次全新临时目录

BILLINGS_URL = "https://bot-hosting.net/dash/billings"

def is_billings_url(url: str) -> bool:
    """bot-hosting 账单页：旧路径 /a/billings，新路径 /dash/billings"""
    return (("/a/billings" in url or "/dash/billings" in url)
            and "/login" not in url and "error=" not in url)


# 解析 DISCORD_TOKEN
DC_TOKEN = ""
if DISCORD_TOKEN:
    _parts = DISCORD_TOKEN.split(",", 1)
    DC_TOKEN = _parts[-1].strip()

if not SESSION_TOKEN and not DC_TOKEN and not (EMAIL and PASSWORD):
    print("ℹ️ 未配置 SESSION_TOKEN、DISCORD_TOKEN 与 EMAIL/PASSWORD，脚本终止。")
    sys.exit(1)

# 构造cookie
COOKIES = {
    "session_token": SESSION_TOKEN,
    "login": "true",
    "theme": "system",
}

# 记录本次登录方式（用于通知）
_LOGIN_METHOD = "SESSION_TOKEN"
# 记录本次登录失败的具体原因（用于通知，避免只显示一句笼统的“登录失败”）
_LOGIN_FAIL_REASON = ""
# Turnstile 点击统计 / 最后一次控件截图 / 是否遇到交互式问卷挑战（用于失败通知与排查）
_TS_STATE = {"clicks": 0, "waited": 0, "last_shot": "", "interactive": False}

# 获取cookie到期时间
def get_cookie_info(sb, name):
    cookies = sb.get_cookies()
    for c in cookies:
        if c.get('name') == name:
            value = c.get('value')
            expiry_ts = c.get('expiry')
            expiry_dt = datetime.fromtimestamp(expiry_ts) if expiry_ts else None
            return value, expiry_dt
    return None, None

# 检查是否需要更新cookie
def should_update_cookie(new_value, old_value, expiry_dt, days_threshold=3):
    if new_value is None:
        return False
    if new_value != old_value:
        return True
    if expiry_dt:
        remaining = (expiry_dt - datetime.now()).total_seconds()
        if remaining < days_threshold * 24 * 3600:
            return True
    return False

# 更新cookie到secrets
def update_github_secret(secret_name, new_value):
    if not new_value:
        print(f"⚠️ 跳过更新 {secret_name}：新值为空")
        return False
    masked = new_value[:4] + "..." + new_value[-4:] if len(new_value) > 8 else "***"
    print(f"🔄 更新 Secret: {secret_name} (新值: {masked})")
    try:
        env = os.environ.copy()
        if GH_TOKEN:
            env["GH_TOKEN"] = GH_TOKEN
        proc = subprocess.run(
            ["gh", "secret", "set", secret_name, "--body", new_value],
            capture_output=True, text=True, timeout=30, check=False,
            env=env
        )
        if proc.returncode == 0:
            return True
        else:
            print(f"❌ 更新失败: {proc.stderr.strip()}")
            return False
    except Exception as e:
        print(f"❌ 异常: {e}")
        return False

# 发送tg通知（有截图时用 sendPhoto，失败自动退回纯文字）
def send_telegram_message(message: str, photo: str = ""):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    base = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"
    try:
        if photo and os.path.exists(photo):
            with open(photo, "rb") as f:
                r = requests.post(f"{base}/sendPhoto",
                                  data={"chat_id": TG_CHAT_ID, "caption": message[:1024]},
                                  files={"photo": f}, timeout=30)
            if r.ok:
                print("✅ Telegram 通知(含截图)已发送")
                return
            print(f"⚠️ 截图发送失败，改发文字: {r.text[:200]}")
        requests.post(f"{base}/sendMessage", json={"chat_id": TG_CHAT_ID, "text": message}, timeout=10)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 安全截图
def shot(sb, name: str) -> str:
    try:
        sb.save_screenshot(name)
        return name
    except Exception as e:
        print(f"⚠️ 截图失败: {e}")
        return ""

# 通知格式
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****'

    lines = [
        "🇫🇮 Bot-hosting 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
    ]
    if _LOGIN_METHOD != "SESSION_TOKEN":
        lines.append(f"🔐 登录方式: {_LOGIN_METHOD}")
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"⏱️ 登录时间: {now}")
    return "\n".join(lines)


# ====================== Turnstile 处理 ======================
# 判定是否通过的唯一标准：input[name=cf-turnstile-response] 里真的出现了 token

TURNSTILE_TOKEN_JS = r"""
try {
  if (window.turnstile && window.turnstile.getResponse) {
    var t = window.turnstile.getResponse();
    if (t) return t;
  }
} catch (e) {}
var els = document.querySelectorAll('input[name="cf-turnstile-response"]');
for (var i = 0; i < els.length; i++) { if (els[i].value) return els[i].value; }
return '';
"""

TURNSTILE_EXISTS_JS = r"""
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

def jsr(sb, script, default=None, errors=None):
    """执行带 return 的脚本片段（兼容普通 Selenium 模式与 UC/CDP 模式）。"""
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default


def js_eval(sb, expr: str):
    """兼容普通 Selenium 模式与 UC/CDP 模式执行 JS 并取回结果。
    CDP 模式下顶层不能写 return（会报 Illegal return statement），
    所以统一用 JSON.stringify 包一层，先试带 return，失败再试不带 return。"""
    wrapped = f"JSON.stringify(({expr}))"
    last_err = None
    for code in (f"return {wrapped};", wrapped):
        try:
            res = sb.execute_script(code)
            if res is None:
                continue
            if isinstance(res, str):
                try:
                    return json.loads(res)
                except Exception:
                    return res
            return res
        except Exception as e:
            last_err = e
    cdp = getattr(sb, "cdp", None)
    if cdp is not None and hasattr(cdp, "evaluate"):
        try:
            res = cdp.evaluate(wrapped)
            return json.loads(res) if isinstance(res, str) else res
        except Exception as e:
            last_err = e
    raise RuntimeError(str(last_err).splitlines()[0] if last_err else "JS 无返回值")


def turnstile_token(sb) -> str:
    token = jsr(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def turnstile_token_len(sb) -> int:
    t = turnstile_token(sb)
    return len(t) if t else 0


def _wait_token(sb, seconds: float) -> int:
    """在 seconds 秒内轮询 token，拿到就返回长度，否则返回 0。"""
    end = time.time() + seconds
    while True:
        n = turnstile_token_len(sb)
        if n:
            return n
        if time.time() >= end:
            return 0
        time.sleep(0.5)


def wait_for_turnstile_pass(sb, timeout=30):
    n = _wait_token(sb, timeout)
    if n:
        print(f"✅ Turnstile 验证已通过 (token_len={n})")
        return True
    print("❌ Turnstile token 仍为空")
    return False


# 在顶层文档（含 open shadow root）里找 Turnstile 控件；找不到就退回到 token 隐藏域的容器
_TS_FINDER = r"""
  const __vis = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 50 || r.height < 20) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
  };
  const __find = root => {
    const els = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (const el of els) if (__vis(el)) return el;
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { const f = __find(el.shadowRoot); if (f) return f; }
    }
    return null;
  };
  let __w = __find(document);
  if (!__w) {
    const inp = document.querySelector('input[name="cf-turnstile-response"]');
    let cur = inp ? inp.parentElement : null;
    for (let k = 0; k < 6 && cur; k++) {
      const r = cur.getBoundingClientRect();
      if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 160) { __w = cur; break; }
      cur = cur.parentElement;
    }
  }
"""

# 关键修复 1：先把控件滚动到视口正中。控件在首屏之外时，旧代码算出来的 y 会超出视口，
# 点击落在页面外，永远点不到复选框（日志里坐标一直不变就是这个现象）。
_TS_SCROLL_JS = "(() => {" + _TS_FINDER + r"""
  if (!__w) return {found: false};
  __w.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  return {found: true};
})()"""

_TS_RECT_JS = "(() => {" + _TS_FINDER + r"""
  if (!__w) return null;
  const r = __w.getBoundingClientRect();
  return {
    x: r.left, y: r.top, w: r.width, h: r.height,
    vw: window.innerWidth, vh: window.innerHeight,
    sx: window.screenX, sy: window.screenY,
    ow: window.outerWidth, oh: window.outerHeight
  };
})()"""


def locate_turnstile(sb):
    """滚动 Turnstile 控件到视口内并返回其视口坐标/尺寸/窗口信息；找不到返回 None。"""
    try:
        js_eval(sb, _TS_SCROLL_JS)
    except Exception:
        pass
    time.sleep(0.6)
    for _ in range(3):
        try:
            rect = js_eval(sb, _TS_RECT_JS)
        except Exception:
            rect = None
        if isinstance(rect, dict) and rect.get("w", 0) > 0 and rect.get("h", 0) > 0:
            return rect
        time.sleep(0.5)
    return None


def _click_point(rect):
    """Turnstile 复选框位于控件左侧：标准 300x65 时约在 (x+28, y+h/2)。"""
    px = rect["x"] + min(28.0, rect["w"] * 0.5)
    py = rect["y"] + rect["h"] * 0.5
    px = max(1.0, min(px, rect["vw"] - 2.0))
    py = max(1.0, min(py, rect["vh"] - 2.0))
    return px, py


def _cdp_sender(sb):
    for obj in (getattr(sb, "driver", None), sb, getattr(sb, "cdp", None)):
        if obj is not None and hasattr(obj, "execute_cdp_cmd"):
            return obj.execute_cdp_cmd
    return None


def shot_region(sb, rect, name):
    """只截 Turnstile 控件那一块，方便判断是没点上、转圈中还是直接报错。"""
    try:
        send = _cdp_sender(sb)
        if send is None:
            return ""
        clip = {
            "x": max(0, rect["x"] - 8), "y": max(0, rect["y"] - 8),
            "width": rect["w"] + 16, "height": rect["h"] + 16, "scale": 1,
        }
        res = send("Page.captureScreenshot", {"format": "png", "clip": clip})
        with open(name, "wb") as f:
            f.write(base64.b64decode(res["data"]))
        print(f"📸 已保存控件截图: {name}")
        return name
    except Exception as e:
        print(f"⚠️ 控件截图失败: {type(e).__name__}: {str(e)[:100]}")
        return ""


# 关键修复 2：优先用 CDP 在主页面视口坐标系里派发鼠标事件。
# - 坐标就是 getBoundingClientRect 的视口坐标，不涉及窗口位置 / 标题栏高度 / DPI 缩放 / 是否最大化；
# - 不受窗口焦点、被遮挡影响，Windows 桌面和 Linux Xvfb 都能用；
# - 事件经浏览器输入管线派发，isTrusted=true，并带分步移动、悬停、按下/抬起间隔。
def _cdp_click(sb, x, y) -> bool:
    send = _cdp_sender(sb)
    if send is None:
        return False
    try:
        sx = x + random.uniform(-60, 60)
        sy = y + random.uniform(-40, 40)
        steps = random.randint(6, 10)
        for i in range(1, steps + 1):
            t = i / steps
            cx = sx + (x - sx) * t + (random.uniform(-1.5, 1.5) if i < steps else 0)
            cy = sy + (y - sy) * t + (random.uniform(-1.5, 1.5) if i < steps else 0)
            send("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": round(cx, 1), "y": round(cy, 1),
                "buttons": 0, "pointerType": "mouse",
            })
            time.sleep(random.uniform(0.015, 0.045))
        time.sleep(random.uniform(0.18, 0.40))
        send("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left",
            "buttons": 1, "clickCount": 1, "pointerType": "mouse",
        })
        time.sleep(random.uniform(0.07, 0.15))
        send("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left",
            "buttons": 0, "clickCount": 1, "pointerType": "mouse",
        })
        return True
    except Exception as e:
        print(f"⚠️ CDP 点击失败: {type(e).__name__}: {str(e)[:120]}")
        return False


def _builtin_click(sb) -> bool:
    """SeleniumBase 自带的 UC GUI 点击（pyautogui 真实鼠标，内部处理 iframe 偏移）。"""
    for name in ("uc_gui_click_cf", "uc_gui_click_captcha"):
        fn = getattr(sb, name, None)
        if not callable(fn):
            continue
        try:
            print(f"🖱️ 调用内置 {name}() ...")
            fn(frame="iframe", retry=False, blind=False)
            return True
        except TypeError:
            try:
                fn()
                return True
            except Exception as e:
                print(f"⚠️ 内置 {name} 失败: {type(e).__name__}: {str(e)[:120]}")
        except Exception as e:
            print(f"⚠️ 内置 {name} 失败: {type(e).__name__}: {str(e)[:120]}")
    try:
        cdp = getattr(sb, "cdp", None)
        if cdp is not None and hasattr(cdp, "click_captcha"):
            print("🖱️ 调用内置 sb.cdp.click_captcha() ...")
            cdp.click_captcha()
            return True
    except Exception as e:
        print(f"⚠️ sb.cdp.click_captcha 失败: {type(e).__name__}: {str(e)[:120]}")
    return False


def _windows_activate_chrome():
    """把 Chrome 主窗口拉到前台，避免系统级点击落在别的窗口上。"""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        found = []

        def _cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, buf, 64)
            if buf.value == "Chrome_WidgetWin_1" and user32.GetWindowTextLengthW(hwnd) > 0:
                found.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if found:
            user32.ShowWindow(found[0], 9)  # SW_RESTORE
            user32.SetForegroundWindow(found[0])
            time.sleep(0.25)
    except Exception:
        pass


def _windows_mouse_click(x: int, y: int) -> bool:
    """系统级鼠标点击：分步移动（缓出曲线）+ 悬停 + 按下/抬起间隔，带少量随机抖动。"""
    try:
        user32 = ctypes.windll.user32
        _windows_activate_chrome()

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        sx, sy = pt.x, pt.y
        steps = random.randint(14, 22)
        for i in range(1, steps + 1):
            t = i / steps
            e = 1 - (1 - t) ** 3
            cx = sx + (x - sx) * e + (random.uniform(-1.2, 1.2) if i < steps else 0)
            cy = sy + (y - sy) * e + (random.uniform(-1.2, 1.2) if i < steps else 0)
            user32.SetCursorPos(int(cx), int(cy))
            time.sleep(random.uniform(0.008, 0.022))
        time.sleep(random.uniform(0.20, 0.45))
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(random.uniform(0.07, 0.15))
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return True
    except Exception as e:
        print(f"⚠️ Windows 鼠标点击失败: {e}")
        return False


def _activate_window():
    if os.name == "nt":
        _windows_activate_chrome()
        return

    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls], capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"], timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _xdotool_click(x: int, y: int) -> bool:
    _activate_window()
    try:
        sx, sy = x - 40, y - 30
        r = subprocess.run(["xdotool", "getmouselocation", "--shell"], capture_output=True, text=True, timeout=3)
        for line in (r.stdout or "").splitlines():
            if line.startswith("X="):
                sx = int(line[2:])
            elif line.startswith("Y="):
                sy = int(line[2:])
        steps = random.randint(8, 14)
        for i in range(1, steps + 1):
            t = i / steps
            e = 1 - (1 - t) ** 3
            cx = int(sx + (x - sx) * e + (random.uniform(-1, 1) if i < steps else 0))
            cy = int(sy + (y - sy) * e + (random.uniform(-1, 1) if i < steps else 0))
            subprocess.run(["xdotool", "mousemove", str(cx), str(cy)], timeout=3, stderr=subprocess.DEVNULL)
            time.sleep(random.uniform(0.010, 0.025))
        time.sleep(random.uniform(0.20, 0.40))
        subprocess.run(["xdotool", "mousedown", "1"], timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(random.uniform(0.07, 0.14))
        subprocess.run(["xdotool", "mouseup", "1"], timeout=3, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        print(f"⚠️ xdotool 点击失败: {e}")
        return False


def _os_click(sb, rect, x, y) -> bool:
    """把视口坐标换算成屏幕坐标，用系统级鼠标事件点击（最后兜底）。
    视口原点 = max(0, screenX) + 左右边框/2，max(0, screenY) + (outerHeight - innerHeight)。
    max(0, ...) 用来兜住 Windows 最大化时 screenX/screenY 报 -8 的情况。"""
    left = max(0.0, float(rect.get("sx") or 0)) + max(0.0, (float(rect.get("ow") or 0) - float(rect.get("vw") or 0)) / 2.0)
    top = max(0.0, float(rect.get("sy") or 0)) + max(0.0, float(rect.get("oh") or 0) - float(rect.get("vh") or 0))
    ax, ay = int(round(left + x)), int(round(top + y))
    print(f"🖱️ 系统级点击 Turnstile ({ax}, {ay})  [视口({x:.0f},{y:.0f}) 窗口 left={left:.0f} top={top:.0f}]")
    if os.name == "nt":
        return _windows_mouse_click(ax, ay)
    return _xdotool_click(ax, ay)


def _widget_expanded(sb):
    """重新测量 Turnstile 控件（不滚动页面），返回 rect 或 None。"""
    try:
        rect = js_eval(sb, _TS_RECT_JS)
        return rect if isinstance(rect, dict) else None
    except Exception:
        return None


def _is_interactive_challenge(rect) -> bool:
    """标准复选框控件约 300x65；一旦点开弹出问卷/选择题面板，控件会明显变大。
    截图里 “What is your gender? … Next” 那种就是交互式挑战，盲点复选框不可能出 token。"""
    if not isinstance(rect, dict):
        return False
    h = float(rect.get("h", 0) or 0)
    w = float(rect.get("w", 0) or 0)
    # 标准 300x65、compact 150x140 都不算；问卷面板明显更高（>150）或又宽又高
    return h > 150 or (w > 420 and h > 90)


def solve_turnstile(sb, timeout=120, tag="Turnstile", first_wait=10, click_wait=25) -> bool:
    """等待 / 点击 Turnstile，直到拿到 token 或超时。

    与旧版的关键区别：
    - 先等 first_wait 秒（托管模式会自己通过，不需要点）；
    - 每次点击前先把控件滚进视口，点击用视口坐标（CDP），不再手算屏幕坐标；
    - 每次点击后给足 click_wait 秒（默认 25s，旧版 12s 太短）让 Turnstile 出 token：
      点击后控件会显示“正在验证…”，验证期间再点会打断它，2026-12-24 日志里 90s 点了 6 次一直没过；
    - 点击方式按 CDP → 内置 UC GUI → 系统级鼠标 依次降级，每次只点一下。
    """
    _TS_STATE["clicks"] = 0
    _TS_STATE["waited"] = 0
    _TS_STATE["last_shot"] = ""
    _TS_STATE["interactive"] = False
    if turnstile_token(sb):
        print(f"✅ {tag}已有 token")
        return True

    n = _wait_token(sb, first_wait)
    if n:
        print(f"✅ {tag}自动通过 (token_len={n})")
        return True

    # 一打开就是展开的问卷/选择题面板：盲点复选框永远拿不到 token，直接放弃本轮让调用方刷新页面换新挑战
    r0 = _widget_expanded(sb)
    if _is_interactive_challenge(r0):
        _TS_STATE["interactive"] = True
        print(f"⚠️ {tag} 一出现就是交互式问卷/选择题挑战（控件 {r0['w']:.0f}x{r0['h']:.0f}），"
              f"脚本无法盲点，放弃本轮换新挑战")
        p = shot_region(sb, r0, "turnstile_survey_0.png")
        if p:
            _TS_STATE["last_shot"] = p
        return False

    deadline = time.time() + timeout
    tried = set()
    clicks = 0
    while time.time() < deadline:
        rect = locate_turnstile(sb)
        if not rect:
            print("⚠️ 未定位到 Turnstile 控件，1s 后重试...")
            time.sleep(1)
            continue

        in_view = (rect["x"] >= -1 and rect["y"] >= -1 and
                   rect["x"] + rect["w"] <= rect["vw"] + 1 and
                   rect["y"] + rect["h"] <= rect["vh"] + 1)
        if not in_view:
            print(f"⚠️ Turnstile 控件未完全在视口内 rect=({rect['x']:.0f},{rect['y']:.0f},{rect['w']:.0f}x{rect['h']:.0f}) "
                  f"视口={rect['vw']:.0f}x{rect['vh']:.0f}")

        x, y = _click_point(rect)
        clicks += 1
        _TS_STATE["clicks"] = clicks
        print(f"🖱️ 第 {clicks} 次点击 Turnstile 验证框 @ 视口({x:.0f},{y:.0f}) 控件={rect['w']:.0f}x{rect['h']:.0f} 视口={rect['vw']:.0f}x{rect['vh']:.0f}")

        method = None
        for name in ("cdp", "builtin", "os"):
            if name in tried:
                continue
            if name == "cdp" and _cdp_click(sb, x, y):
                method = "CDP 视口点击"
            elif name == "builtin" and _builtin_click(sb):
                method = "内置 UC GUI 点击"
            elif name == "os" and _os_click(sb, rect, x, y):
                method = "系统级鼠标点击"
            if method:
                tried.add(name)
                break
        if method is None:
            tried.clear()
            if _cdp_click(sb, x, y):
                tried.add("cdp")
                method = "CDP 视口点击(第 2 轮)"
            else:
                print("❌ 所有点击方式均不可用")
                break
        print(f"   ↳ 点击方式: {method}")

        # 点击后耐心等 click_wait 秒：轮询期间一旦拿到 token 会立刻返回；
        # 同时盯着控件尺寸 —— 点开后变成大面板说明是问卷/选择题挑战，立刻收手换新挑战，不再盲点浪费 25s×N
        remain = max(0.0, deadline - time.time())
        wait_s = min(click_wait, remain) if remain > 0 else click_wait
        t_start = time.time()
        expanded = None
        n = 0
        next_check = t_start + 2.0
        while time.time() < t_start + wait_s:
            n = turnstile_token_len(sb)
            if n:
                break
            if time.time() >= next_check:
                next_check = time.time() + 2.0
                r2 = _widget_expanded(sb)
                if _is_interactive_challenge(r2):
                    expanded = r2
                    break
            time.sleep(0.4)
        _TS_STATE["waited"] = round(_TS_STATE["waited"] + (time.time() - t_start), 1)
        if n:
            print(f"✅ {tag}已通过 (token_len={n})")
            return True
        if expanded is not None:
            _TS_STATE["interactive"] = True
            print(f"⚠️ 点击后 Turnstile 展开为交互式问卷/选择题（控件 {expanded['w']:.0f}x{expanded['h']:.0f}），"
                  f"脚本盲点过不了这种挑战，提前结束本轮，由调用方刷新页面换新挑战...")
            p = shot_region(sb, expanded, f"turnstile_survey_{clicks}.png")
            if p:
                _TS_STATE["last_shot"] = p
            break
        print(f"⚠️ 点击后 {wait_s:.0f}s 内未拿到 token（Turnstile 可能还在验证），保存控件截图供排查...")
        p = shot_region(sb, rect, f"turnstile_state_{clicks}.png")
        if p:
            _TS_STATE["last_shot"] = p
        if time.time() >= deadline:
            break
        time.sleep(random.uniform(1.0, 2.0))

    ok = bool(turnstile_token(sb))
    print(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}"
          f"（点击 {_TS_STATE['clicks']} 次 / 等待 {_TS_STATE['waited']:.0f}s）")
    return ok


def send_last_turnstile_shot():
    """把最后一次 Turnstile 控件截图单独发到 Telegram，方便判断是没点上、转圈还是报错。"""
    p = _TS_STATE.get("last_shot") or ""
    if p and os.path.exists(p):
        send_telegram_message("🔍 Turnstile 控件最后状态（失败时截图）", photo=p)


# 关闭 Cookie 同意弹窗（走欧洲代理 IP 时会出现 Consent / Do not consent，会挡住 Turnstile）
_CONSENT_JS = r"""
(() => {
  const words = ['do not consent', 'consent', 'accept all', 'reject all', 'agree', 'i accept'];
  const btns = Array.from(document.querySelectorAll('button, [role="button"], a'));
  for (const w of words) {
    const b = btns.find(x => (x.innerText || '').trim().toLowerCase() === w && x.getBoundingClientRect().width > 0);
    if (b) { b.click(); return w; }
  }
  return '';
})()
"""

def dismiss_consent(sb):
    for _ in range(3):
        try:
            hit = js_eval(sb, _CONSENT_JS)
        except Exception:
            hit = ""
        if hit:
            print(f"🍪 已关闭 Cookie 同意弹窗: '{hit}'")
            sb.sleep(2)
        else:
            return

# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
    response.raise_for_status()
    return response.text.strip()


# 查询出口 IP 的地理位置（主要是时区），用于把浏览器时区对齐到出口地区
def detect_ip_geo(ip: str = "", proxy_server: str = "") -> dict:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    # 优先 ip-api.com（http），失败再试 ipwho.is（https）
    try:
        fields = "status,country,regionName,city,timezone"
        url = f"http://ip-api.com/json/{ip}?fields={fields}&lang=en" if ip else f"http://ip-api.com/json/?fields={fields}&lang=en"
        data = requests.get(url, proxies=proxies, timeout=8).json()
        if data.get("status") == "success":
            return {"country": data.get("country"), "regionName": data.get("regionName"),
                    "city": data.get("city"), "timezone": data.get("timezone")}
    except Exception as e:
        print(f"⚠️ ip-api 查询失败: {type(e).__name__}: {str(e)[:80]}")
    try:
        url = f"https://ipwho.is/{ip}" if ip else "https://ipwho.is/"
        data = requests.get(url, proxies=proxies, timeout=8).json()
        tz = (data.get("timezone") or {}).get("id") if isinstance(data.get("timezone"), dict) else None
        if data.get("success") and tz:
            return {"country": data.get("country"), "regionName": data.get("region"),
                    "city": data.get("city"), "timezone": tz}
    except Exception as e:
        print(f"⚠️ ipwho.is 查询失败: {type(e).__name__}: {str(e)[:80]}")
    return {}


# 让浏览器时区 / 语言尽量贴近真实桌面环境（Turnstile 会参考这些信号打分）
def apply_browser_stealth(sb, tz: str = "", locale: str = ""):
    send = _cdp_sender(sb)
    if send is None:
        return
    if tz:
        try:
            send("Emulation.setTimezoneOverride", {"timezoneId": tz})
            print(f"🕒 浏览器时区已对齐: {tz}")
        except Exception as e:
            print(f"⚠️ 设置浏览器时区失败: {type(e).__name__}: {str(e)[:100]}")
    if locale:
        try:
            send("Emulation.setLocaleOverride", {"locale": locale})
        except Exception as e:
            print(f"⚠️ 设置浏览器语言失败: {type(e).__name__}: {str(e)[:100]}")


# 每个新文档加载前注入的伪装脚本：抹掉 webdriver 标记、补齐 plugins / chrome 对象
_STEALTH_JS = r"""
try { Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined }); } catch (e) {}
try { Object.defineProperty(Navigator.prototype, 'plugins', { get: () => [1, 2, 3, 4, 5] }); } catch (e) {}
try { Object.defineProperty(Navigator.prototype, 'mimeTypes', { get: () => [1, 2, 3, 4] }); } catch (e) {}
try { Object.defineProperty(Navigator.prototype, 'hardwareConcurrency', { get: () => 8 }); } catch (e) {}
try { Object.defineProperty(Navigator.prototype, 'deviceMemory', { get: () => 8 }); } catch (e) {}
try { window.chrome = window.chrome || { runtime: {}, loadTimes: function () {}, csi: function () {} }; } catch (e) {}
try {
  const origQuery = window.navigator.permissions && window.navigator.permissions.query;
  if (origQuery) {
    window.navigator.permissions.query = (p) => (
      p && p.name === 'notifications'
        ? Promise.resolve({ state: (typeof Notification !== 'undefined' ? Notification.permission : 'default') })
        : origQuery(p)
    );
  }
} catch (e) {}
"""


def inject_stealth(sb):
    """通过 CDP 在所有新页面里注入伪装脚本（必须在打开目标页之前调用）。"""
    send = _cdp_sender(sb)
    if send is None:
        return
    try:
        send("Page.addScriptToEvaluateOnNewDocument", {"source": _STEALTH_JS})
        print("🛡️ 已注入浏览器反检测脚本")
    except Exception as e:
        print(f"⚠️ 注入反检测脚本失败: {type(e).__name__}: {str(e)[:100]}")


# 打印浏览器环境自检（排查 Turnstile 为何不给 token：时区/语言/平台/webdriver/屏幕）
def report_browser_env(sb):
    js = ("try{return JSON.stringify({tz: Intl.DateTimeFormat().resolvedOptions().timeZone,"
          "lang: navigator.language, langs: (navigator.languages||[]).slice(0,3),"
          "platform: navigator.platform, webdriver: String(navigator.webdriver),"
          "screen: (screen.width + 'x' + screen.height), dpr: window.devicePixelRatio,"
          "ua: (navigator.userAgent||'').slice(0,90)});}catch(e){return 'ERR:'+e;}")
    try:
        print(f"🧭 浏览器环境: {jsr(sb, js, '{}')}")
    except Exception as e:
        print(f"⚠️ 浏览器环境自检失败: {type(e).__name__}: {str(e)[:100]}")


# 记录本次会话的目标时区（导航后 CDP 的时区覆盖会被重置，需要每次打开页面后重新对齐）
_BROWSER_TZ = ""


def align_browser_env(sb):
    """每次页面跳转后重新对齐时区/语言（Emulation 覆盖在导航后会失效）。"""
    tz = _BROWSER_TZ or BROWSER_TZ.strip()
    if tz or BROWSER_LANG:
        apply_browser_stealth(sb, tz, BROWSER_LANG)

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except Exception:
        return countdown_str

# 获取过期日期
def extract_expiry_date(page_source: str) -> str:
    patterns = [
        r"[Ee]xpires\s*[:\-]?\s*(\d{4}/\d{2}/\d{2})",   # Expires 2026/07/07
        r"[Ee]xpires\s*[:\-]?\s*(\d{2}/\d{2}/\d{4})",   # Expires 07/07/2026 (MM/DD/YYYY)
        r"(\d{4}/\d{2}/\d{2})\s*[\-–]\s*renew",        # 2026/07/07 - renew
        r"(\d{2}/\d{2}/\d{4})\s*[\-–]\s*renew",        # 07/07/2026 - renew
        r"[Ee]xpir\w*\s*(?:on|at|date)?\s*[:\-]?\s*(\d{4}[/-]\d{2}[/-]\d{2})",  # Expiry date: 2026-11-14
        r"[Ee]xpir\w*\s*(?:on|at|date)?\s*[:\-]?\s*([A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4})",  # Expires Nov 14, 2026
        r"[Ee]xpir\w*\s*(?:on|at|date)?\s*[:\-]?\s*(\d{1,2}\s+[A-Z][a-z]{2,8}\.?\s+\d{4})",  # Expires 14 Nov 2026
    ]
    for pattern in patterns:
        match = re.search(pattern, page_source, re.I)
        if match:
            date_str = match.group(1).strip()
            for fmt in ("%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
                try:
                    return datetime.strptime(date_str.replace(".", ""), fmt).strftime("%Y/%m/%d")
                except ValueError:
                    pass
            parts = date_str.split('/')
            if len(parts[-1]) == 4 and len(parts[0]) == 2:  # MM/DD/YYYY -> YYYY/MM/DD
                return f"{parts[2]}/{parts[0]}/{parts[1]}"
            return date_str
    return None

# 提取冷却倒计时（两种文案都认）
def extract_cooldown(page_source: str):
    m = (re.search(r"Renewal cooldown\s*(\d{2}:\d{2}:\d{2})", page_source)
         or re.search(r"Renew in\s*(\d{2}:\d{2}:\d{2})", page_source))
    return m.group(1) if m else None

#   Discord OAuth 登录（SESSION_TOKEN 失效时的备用方案）
DISCORD_CLIENT_ID   = "884382422530158623"
OAUTH_REDIRECT_URI  = "https://bot-hosting.net/login"
OAUTH_SCOPE         = "identify email guilds"
DISCORD_API         = "https://discord.com/api/v9/oauth2/authorize"
DISCORD_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
STATE_RE = re.compile(r"[?&]state=([^&]+)")


def capture_discord_state(sb) -> str:
    """打开 /login/discord，从落地页 URL 里提取本次会话的 state"""
    print("🔎 获取 Discord OAuth state...")
    sb.uc_open_with_reconnect("https://bot-hosting.net/login/discord", reconnect_time=4)
    time.sleep(2)

    url = sb.get_current_url()
    if "discord.com" not in url:
        print(f"⚠️ 未跳转到 Discord 相关页面，当前 URL：{url}")
        return ""

    m = STATE_RE.search(url)
    if not m:
        print(f"❌ 未能从 URL 中解析出 state，当前 URL：{url}")
        return ""

    state = urllib.parse.unquote(m.group(1))
    print(f"✅ 已捕获 state（当前落地页：{urllib.parse.urlparse(url).path}）")
    return state


def discord_authorize(state: str) -> str:
    """用 DC_TOKEN 直接完成 Discord 侧授权，返回跳转回 bot-hosting.net 的 location"""
    params = {
        "client_id":     DISCORD_CLIENT_ID,
        "response_type": "code",
        "redirect_uri":  OAUTH_REDIRECT_URI,
        "scope":         OAUTH_SCOPE,
        "state":         state,
    }
    authorize_url = f"{DISCORD_API}?{urllib.parse.urlencode(params)}"
    referer = "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(params)

    headers = {
        "accept":           "*/*",
        "authorization":    DC_TOKEN,
        "content-type":     "application/json",
        "origin":           "https://discord.com",
        "referer":          referer,
        "user-agent":       DISCORD_UA,
        "x-discord-locale": "zh-CN",
    }

    body = json.dumps({
        "permissions": "0",
        "authorize": True,
        "integration_type": 0,
        "location_context": {
            "guild_id": "10000",
            "channel_id": "10000",
            "channel_type": 10000,
        },
    })

    proxies = None
    _is_proxy = os.environ.get("IS_PROXY", "false").lower() == "true"
    _proxy_server = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
    if _is_proxy:
        proxies = {"http": _proxy_server, "https": _proxy_server}

    try:
        resp = requests.post(authorize_url, headers=headers, data=body, proxies=proxies, timeout=20)
        if resp.status_code != 200:
            print(f"❌ Discord OAuth2 授权失败: HTTP {resp.status_code} - {resp.text[:300]}")
            return ""
        resp_data = resp.json()
    except Exception as e:
        print(f"❌ Discord OAuth2 授权异常: {e}")
        return ""

    location = resp_data.get("location", "")
    if not location:
        print(f"❌ 授权响应中未找到 location 字段: {resp_data}")
        return ""

    masked = re.sub(r"code=[^&]+", "code=***", location)
    print(f"✅ 拿到回调 URL: {masked}")
    return location


def do_discord_login(sb) -> bool:
    """通过 Discord Token 走完整 OAuth 流程登录 bot-hosting.net"""
    print("\n🔑 通过 Discord Token 登录...")

    state = capture_discord_state(sb)
    if not state:
        shot(sb, "login_no_state.png")
        return False

    location = discord_authorize(state)
    if not location:
        return False

    print("↩️ 携带授权码打开回调链接...")
    sb.uc_open_with_reconnect(location, reconnect_time=4)
    align_browser_env(sb)
    time.sleep(3)

    url = sb.get_current_url()

    if "/error/banned" in url:
        print("🚫 账号已被封禁")
        shot(sb, "login_banned.png")
        return False

    if "bot-hosting.net" not in url:
        print(f"❌ 回调后未跳转至 bot-hosting.net，当前 URL：{url}")
        shot(sb, "login_no_redirect.png")
        return False

    try:
        body_text = sb.get_text("body")
    except Exception:
        body_text = ""
    if "fraud" in body_text.lower():
        print("🚫 触发风控（fraud attempt），可能是 IP 被拦截")
        shot(sb, "login_fraud.png")
        return False

    for _ in range(30):
        url = sb.get_current_url()
        path = urllib.parse.urlparse(url).path
        if "bot-hosting.net" in url and path != "/login" and not path.startswith("/login/discord"):
            print(f"✅ Discord OAuth 登录成功！当前页面：{url}")
            return True
        time.sleep(0.5)

    print(f"❌ 登录超时或未跳转成功，最终停留在：{url}")
    try:
        body_text = sb.get_text("body")
        print(f"📄 页面正文片段：{body_text[:200].strip()!r}")
    except Exception:
        pass
    shot(sb, "login_timeout.png")
    return False


# 方式3: 邮箱+密码登录（eooce 版移植；SESSION_TOKEN 与 Discord 都失效时的兜底）
def _open_and_fill_password_form(sb):
    """打开登录页并填好邮箱+密码，等待 Turnstile 出现。返回 (form_ok, ts_found)"""
    print("🌐 访问 https://bot-hosting.net/login")
    sb.open("https://bot-hosting.net/login")
    align_browser_env(sb)
    sb.wait_for_ready_state_complete()
    sb.sleep(3)
    dismiss_consent(sb)
    sb.click('button[type="submit"]')  # 点击 Continue with email 按钮
    sb.sleep(12)  # 等待页面加载
    try:
        sb.wait_for_element('input[type="email"]', timeout=15)
    except Exception:
        print("❌ 页面未加载出登录表单")
        shot(sb, "password_form_fail.png")
        return False, False
    dismiss_consent(sb)
    print("📧 填写邮箱...")
    sb.input('input[type="email"]', EMAIL)
    sb.sleep(1)
    print("🔑 填写密码...")
    sb.input('input[type="password"]', PASSWORD)
    sb.sleep(3)
    ts_found = wait_turnstile_present(sb)
    return True, ts_found


# 2026-12-24 新增：Turnstile 加载诊断。登录页的 Turnstile 是前端动态插入
# https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit 后渲染的，
# 代理出口访问不到该脚本时，控件区域会一直空白，需要能区分“脚本没下载”和“控件没渲染”。
TURNSTILE_DIAG_JS = r"""
(() => {
  const scripts = Array.from(document.querySelectorAll('script[src*="challenges.cloudflare.com"]'))
    .map(s => s.src);
  const res = performance.getEntriesByType('resource')
    .filter(e => /challenges\.cloudflare\.com/.test(e.name))
    .map(e => ({name: e.name, duration: Math.round(e.duration), size: e.transferSize || 0}));
  return JSON.stringify({
    turnstile: typeof window.turnstile,
    scripts: scripts,
    resources: res,
    inputs: document.querySelectorAll('input[name="cf-turnstile-response"]').length,
    iframes: document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]').length,
    online: navigator.onLine,
    ready: document.readyState
  });
})()
"""


def turnstile_diag(sb) -> dict:
    """采集 Turnstile 加载诊断信息：脚本是否插入/下载/执行，控件是否渲染。"""
    try:
        d = js_eval(sb, TURNSTILE_DIAG_JS)
        return d if isinstance(d, dict) else {"raw": str(d)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}


def describe_turnstile_diag(d: dict) -> str:
    """把诊断结果翻译成一句人话，方便直接看日志/通知。"""
    if not d or d.get("error"):
        return f"诊断失败({(d or {}).get('error', '无返回')})"
    ts = d.get("turnstile", "undefined")
    has_script = bool(d.get("scripts"))
    has_res = bool(d.get("resources"))
    if ts == "object" and (d.get("iframes") or d.get("inputs")):
        return "Turnstile 脚本已加载，控件已渲染"
    if ts == "object":
        return "Turnstile 脚本已加载，但控件未渲染（render 未成功或被拦截）"
    if has_script and not has_res:
        return "已插入 Turnstile 脚本标签，但 api.js 未下载完成（被代理/网络阻断或超时）"
    if has_script and has_res:
        sizes = [r.get("size", 0) for r in d.get("resources") or []]
        return f"Turnstile api.js 请求已发出但脚本未执行（size={sizes}，疑似被代理/Cloudflare 拦截或 TLS 失败）"
    return "页面尚未插入 Turnstile 脚本（前端组件未运行或页面未加载完）"


def wait_turnstile_present(sb, timeout=45, quiet=False):
    """Turnstile 脚本异步渲染，轮询等待组件出现（默认 45s，慢代理也能等到）。
    超时后打印诊断，帮助判断是脚本没下载还是控件没渲染。"""
    start = time.time()
    deadline = start + timeout
    last_log = 0.0
    while time.time() < deadline:
        if jsr(sb, TURNSTILE_EXISTS_JS, False):
            if not quiet:
                print(f"✅ Turnstile 控件已出现（等待 {time.time() - start:.1f}s）")
            return True
        elapsed = time.time() - start
        if not quiet and elapsed - last_log >= 10:
            last_log = elapsed
            d = turnstile_diag(sb)
            print(f"⏳ 等待 Turnstile 控件 {elapsed:.0f}s/{timeout}s：{describe_turnstile_diag(d)}")
        time.sleep(1)
    d = turnstile_diag(sb)
    if not quiet:
        print(f"⚠️ 等待 {timeout}s 后 Turnstile 控件仍未出现：{describe_turnstile_diag(d)}")
        print(f"   🩺 诊断详情: {json.dumps(d, ensure_ascii=False)}")
    return False


def do_password_login(sb) -> bool:
    """用 EMAIL + PASSWORD 走表单登录 bot-hosting.net。
    失败时把具体原因写入 _LOGIN_FAIL_REASON，Telegram 通知会带上，不用翻 Actions 日志。"""
    global _LOGIN_FAIL_REASON
    print("\n🔑 通过邮箱+密码登录...")
    last_reason = ""
    try:
        for page_try in range(1, 4):
            if page_try > 1:
                print(f"\n🔁 第 {page_try} 次重新加载登录页（重置 Turnstile）...")
                sb.sleep(2)

            form_ok, ts_found = _open_and_fill_password_form(sb)
            if not form_ok:
                last_reason = "登录页未加载出邮箱/密码表单"
                shot(sb, f"login_form_missing_{page_try}.png")
                continue

            src = (sb.get_page_source() or "").lower()
            has_marker = ("cf-turnstile" in src or "challenges.cloudflare.com" in src)
            if not ts_found and not has_marker:
                # 前端组件可能还没来得及插入 Turnstile 脚本，再给 5 秒确认一次
                sb.sleep(5)
                src = (sb.get_page_source() or "").lower()
                has_marker = ("cf-turnstile" in src or "challenges.cloudflare.com" in src)
                if has_marker:
                    ts_found = wait_turnstile_present(sb, timeout=45)

            if ts_found:
                if not solve_turnstile(sb, timeout=120, tag="登录 Turnstile", first_wait=10):
                    # 没有 token 时绝不能提交表单：网站会跳回 /login?error=disconnect（2026-12-19 日志）
                    last_reason = "登录页 Turnstile 验证未通过（点击后拿不到 token）"
                    print("⚠️ 本轮登录页 Turnstile 未通过，准备重载登录页获取新的验证...")
                    shot(sb, f"login_turnstile_fail_{page_try}.png")
                    continue
                if not turnstile_token(sb):
                    last_reason = "登录页 Turnstile token 为空，未提交表单"
                    print("❌ Turnstile 未拿到 token，不提交表单")
                    shot(sb, "login_no_token.png")
                    continue
            elif has_marker:
                # 2026-12-24 修复：源码里有 Turnstile 标记但控件没渲染出来。
                # 旧版这里直接重载页面，结果重载又重新下载 api.js，3 次都卡死；
                # 现在先打印诊断，脚本连续两次没加载成功就提前结束并给出明确原因。
                d = turnstile_diag(sb)
                last_reason = f"登录页 Turnstile 控件未出现（{describe_turnstile_diag(d)}）"
                print(f"⚠️ 源码中存在 Turnstile 标记但控件未出现：{describe_turnstile_diag(d)}")
                print(f"   🩺 诊断详情: {json.dumps(d, ensure_ascii=False)}")
                shot(sb, f"login_turnstile_missing_{page_try}.png")
                if d.get("turnstile") != "object" and page_try >= 2:
                    print("⚠️ 连续两次 Turnstile 脚本未加载成功，提前结束重试（大概率是代理出口问题）")
                    break
                continue
            else:
                print("ℹ️ 未检测到 Turnstile（页面无 Turnstile 标记）")

            print("🖱️ 提交登录按钮")
            sb.click('button[type="submit"]')  # 点击登录按钮
            sb.sleep(6)  # 等待页面加载
            sb.wait_for_ready_state_complete()
            alert_text = ""
            try:
                alert_text = jsr(sb, "var e=document.querySelector('p.alert[role=alert], [role=alert]');"
                                     " return e ? ((e.innerText || '').trim()) : '';", "")
                if alert_text:
                    print(f"📩 页面提示: {alert_text}")
            except Exception:
                pass
            url_after_submit = ""
            try:
                url_after_submit = sb.get_current_url() or ""
            except Exception:
                pass
            if "/2fa" in url_after_submit:
                last_reason = "账号开启了两步验证(2FA)，密码登录后需要验证码，脚本无法自动完成"
                print(f"⚠️ 登录后跳转到了两步验证页: {url_after_submit}")
                shot(sb, f"login_2fa_{page_try}.png")
                break
            current_url = open_billings(sb)
            if is_billings_url(current_url):
                print("✅ Password 登录成功, 当前已到达账单页")
                return True
            print(f"❌ Password 登录后仍未到达账单页，当前URL: {current_url}")
            if alert_text:
                last_reason = f"提交后网站提示：{alert_text}"
            else:
                last_reason = f"提交后未进入账单页（URL: {current_url}）"
            if "error=" in current_url or "/login" in current_url:
                shot(sb, f"login_submit_fail_{page_try}.png")
                print("⚠️ 提交后仍停留在登录页，重载页面再试一轮...")
                continue
            break

        _LOGIN_FAIL_REASON = last_reason or "登录界面的 Turnstile 验证失败（已重载 3 次页面）"
        print(f"❌ 登录失败原因: {_LOGIN_FAIL_REASON}")
        shot(sb, "login_turnstile_fail.png")
        return False
    except Exception as e:
        _LOGIN_FAIL_REASON = f"登录过程异常：{type(e).__name__}: {str(e)[:120]}"
        print(f"❌ Password 登录过程异常: {type(e).__name__}: {str(e)[:150]}")
        return False


def wait_for_billings_ready(sb, timeout=40) -> bool:
    """账单页是前端渲染的：等到续期按钮/到期日真的出现在 DOM 里再抓，别被脚本里的字样骗了。"""
    selectors = [
        'xpath=//button[contains(translate(., "RENEW", "renew"), "renew")]',
        'xpath=//*[contains(text(), "Expires")]',
        'xpath=//*[contains(text(), "No renewal needed")]',
    ]
    end = time.time() + timeout
    while time.time() < end:
        for sel in selectors:
            try:
                if sb.is_element_present(sel):
                    sb.sleep(1)
                    return True
            except Exception:
                pass
        sb.sleep(1)
    print(f"⚠️ 账单页 {timeout} 秒内没等到续期按钮/到期日，按当前内容继续")
    return False


def open_billings(sb):
    print(f"🌐 访问 {BILLINGS_URL} ...")
    sb.open(BILLINGS_URL)
    align_browser_env(sb)
    sb.wait_for_ready_state_complete()
    sb.sleep(3)
    wait_for_billings_ready(sb)
    current_url = sb.get_current_url()
    print(f"📝 当前URL: {current_url}, Title: {sb.get_title()}")
    return current_url


# 点击弹窗里的续期按钮（等待 Turnstile token + 按钮可用；JS 扫描所有可见按钮兜底；失败时打印按钮列表）
_MODAL_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const tok = Array.from(document.querySelectorAll('input[name="cf-turnstile-response"]')).map(i => i.value || '').join('');
  const btns = Array.from(document.querySelectorAll('button, [role="button"], a.btn, input[type="submit"]')).filter(vis);
  const info = btns.map((b, i) => ({i, text: (b.innerText || b.value || '').trim().slice(0, 40),
      disabled: !!(b.disabled || b.getAttribute('aria-disabled') === 'true' || b.classList.contains('disabled')),
      inModal: !!b.closest('[role="dialog"], .modal, [class*="modal"], [class*="Modal"], [class*="dialog"], [class*="Dialog"], [class*="popup"], [data-state="open"]')}));
  return {token_len: tok.length, buttons: info};
}
"""

_MODAL_WORDS = ("renew", "confirm", "claim", "continue", "submit", "extend", "yes")


_CLICK_JS = r"""
(() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const btns = Array.from(document.querySelectorAll('button, [role="button"], a.btn, input[type="submit"]')).filter(vis);
  const b = btns[__IDX__];
  if (!b) return false;
  b.scrollIntoView({block: 'center'});
  b.click();
  return true;
})()
"""


_COORD_JS = r"""
(() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const btns = Array.from(document.querySelectorAll('button, [role="button"], a.btn, input[type="submit"]')).filter(vis);
  const b = btns[__IDX__];
  if (!b) return null;
  b.scrollIntoView({block: 'center'});
  const r = b.getBoundingClientRect();
  const bar = (window.outerHeight - window.innerHeight) || 0;
  return {x: Math.round(window.screenX + r.left + r.width / 2),
          y: Math.round(window.screenY + bar + r.top + r.height / 2)};
})()
"""

# 读取页面上的提示（toast / alert），用于判断点击后网站返回了什么
_TOAST_JS = r"""
(() => {
  const sel = '[role="alert"], [role="status"], .toast, [class*="toast"], [class*="Toast"], .alert, [class*="notification"], [class*="snackbar"]';
  return Array.from(document.querySelectorAll(sel)).map(e => (e.innerText || '').trim()).filter(t => t).join(' | ').slice(0, 300);
})()
"""


def read_toast(sb, seconds=8) -> str:
    seen = ""
    for _ in range(seconds):
        try:
            t = js_eval(sb, _TOAST_JS) or ""
            if t and t != seen:
                seen = t
                print(f"💬 页面提示: {t}")
        except Exception:
            pass
        sb.sleep(1)
    return seen


def gui_click_button(sb, idx: int) -> bool:
    """用真实鼠标点击（isTrusted=true），部分站点会忽略 JS 的 element.click()"""
    try:
        c = js_eval(sb, _COORD_JS.replace("__IDX__", str(int(idx))).strip())
        if not isinstance(c, dict):
            return False
        sb.sleep(0.8)
        c = js_eval(sb, _COORD_JS.replace("__IDX__", str(int(idx))).strip()) or c
        if hasattr(sb, "uc_gui_click_x_y"):
            sb.uc_gui_click_x_y(c["x"], c["y"])
        else:
            subprocess.run(["xdotool", "mousemove", str(c["x"]), str(c["y"]), "click", "1"], timeout=5)
        print(f"🖱️ 已用真实鼠标点击 ({c['x']}, {c['y']})")
        return True
    except Exception as e:
        print(f"⚠️ 真实鼠标点击失败: {e}")
        return False


def click_modal_renew(sb, wait_seconds=40, use_gui=True) -> bool:
    outer_texts = ("renew free plan",)
    last = None
    err_printed = False
    for sec in range(wait_seconds):
        try:
            last = js_eval(sb, "(" + _MODAL_JS + ")()")
            if not isinstance(last, dict):
                raise RuntimeError(f"返回值异常: {str(last)[:100]}")
        except Exception as e:
            if not err_printed:
                print(f"⚠️ 读取弹窗按钮失败: {e}")
                err_printed = True
            sb.sleep(1)
            continue
        btns = last.get("buttons", [])
        cands = [b for b in btns if any(w in b["text"].lower() for w in _MODAL_WORDS)]
        # 优先弹窗内、非外部按钮、DOM 中靠后的
        cands.sort(key=lambda b: (not b["inModal"], b["text"].lower() in outer_texts, -b["i"]))
        enabled = [b for b in cands if not b["disabled"] and b["inModal"]]  # 只点弹窗里的按钮
        if enabled and (enabled[0]["inModal"] or enabled[0]["text"].lower() not in outer_texts):
            b = enabled[0]
            print(f"👉 弹窗按钮: '{b['text']}' (inModal={b['inModal']}, token_len={last.get('token_len')})")
            if use_gui and gui_click_button(sb, b["i"]):
                print("✅ 已点击弹窗续期按钮")
                return True
            try:
                ok = js_eval(sb, _CLICK_JS.replace("__IDX__", str(int(b["i"]))).strip())
                if ok is not False:
                    print("✅ 已点击弹窗续期按钮")
                    return True
                print("⚠️ 按钮已消失，重试")
            except Exception as e:
                print(f"⚠️ 点击失败: {e}")
        if sec % 10 == 0:
            print(f"⏳ 等待弹窗按钮可用... token_len={last.get('token_len')} 候选={[(b['text'], b['disabled'], b['inModal']) for b in cands]}")
        sb.sleep(1)
    print(f"🔍 页面可见按钮: {[(b['text'], 'disabled' if b['disabled'] else 'ok', 'modal' if b['inModal'] else '') for b in (last or {}).get('buttons', [])]}")
    print(f"🔍 Turnstile token 长度: {(last or {}).get('token_len')}")
    return False


def do_cookie_login(sb) -> bool:
    """方式1：用 SESSION_TOKEN Cookie 直接登录（不需要过登录页 Turnstile）。"""
    print("🚀 启动浏览器...")
    sb.open("https://bot-hosting.net/")
    align_browser_env(sb)
    sb.wait_for_ready_state_complete()
    sb.sleep(2)

    print("📝 注入 Cookie...")
    for name, value in COOKIES.items():
        if value:
            sb.add_cookie({"name": name, "value": value, "domain": "bot-hosting.net"})

    current_url = open_billings(sb)
    if is_billings_url(current_url):
        print("✅ SESSION_TOKEN 登录成功, 当前已到达账单页")
        return True
    print(f"❌ SESSION_TOKEN 登录失败，当前URL: {current_url}")
    return False


# 主流程
def main():
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print("#" * 25)

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
    HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true"

    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
    else:
        print("🍭 未使用代理，直连访问")

    # 2026-12-24：先探测出口 IP 与所在时区，把浏览器时区/语言对齐到出口地区（Turnstile 会参考这些信号）
    exit_ip = ""
    geo = {}
    try:
        exit_ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
        print(f"📍 当前出口IP: {exit_ip}")
    except Exception as e:
        print(f"⚠️ 获取出口 IP 失败: {e}")
    if exit_ip:
        geo = detect_ip_geo(exit_ip, PROXY_SERVER if IS_PROXY else "")
        if geo:
            print(f"🌍 出口位置: {geo.get('city') or '?'} / {geo.get('regionName') or '?'} / {geo.get('country') or '?'}")
    tz = BROWSER_TZ.strip() or (geo.get("timezone") or "")
    if tz:
        print(f"🕒 浏览器时区目标: {tz}")
        os.environ["TZ"] = tz
        try:
            time.tzset()
        except Exception:
            pass
    global _LOGIN_METHOD, _BROWSER_TZ, PROFILE_DIR
    _BROWSER_TZ = tz

    # 2026-12-19 修复：Xvfb 无 GPU 时 Chrome 没有 WebGL，Cloudflare Turnstile 点完也不发 token。
    # 2026-12-26 修正：只在无真实显卡的环境（Actions / Xvfb / headless）才用 SwiftShader 软件渲染；
    # 本机桌面直接走真实 GPU —— SwiftShader 的 UNMASKED_RENDERER 是 Cloudflare 明确的自动化信号。
    in_ci = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    no_display_linux = (os.name != "nt") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")
    need_swiftshader = HEADLESS or in_ci or no_display_linux

    chrome_args = []
    if need_swiftshader:
        chrome_args.append("--enable-unsafe-swiftshader,--use-gl=angle,--use-angle=swiftshader")
    chrome_args += [
        f"--lang={BROWSER_LANG}",
        "--no-first-run", "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1920,1080", "--window-position=0,0",
    ]

    # 本机运行默认也用持久化配置目录（保留 Cookie / 访问历史，Turnstile 更容易无感放行）
    if not PROFILE_DIR and not in_ci:
        PROFILE_DIR = os.path.join(os.getcwd(), "chrome-profile")

    if PROFILE_DIR:
        os.makedirs(PROFILE_DIR, exist_ok=True)
        # 2026-12-26 修复：缓存下来的配置目录里如果残留 SingletonLock / SingletonSocket（上次 Chrome 被 pkill 留下，
        # 且 Actions 每次主机名都不同），Chrome 会认为「配置目录被另一个进程占用」而直接退出，
        # SeleniumBase 就会报 cannot connect to chrome at 127.0.0.1:9222。启动前先清掉这些锁。
        for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
            lock_path = os.path.join(PROFILE_DIR, lock_name)
            try:
                if os.path.islink(lock_path) or os.path.exists(lock_path):
                    os.remove(lock_path)
                    print(f"🧹 清理残留锁文件: {lock_name}")
            except Exception as e:
                print(f"⚠️ 清理 {lock_name} 失败: {e}")
        chrome_args.append("--user-data-dir=" + os.path.abspath(PROFILE_DIR))
        print(f"💾 使用持久化浏览器配置目录: {os.path.abspath(PROFILE_DIR)}")
    sb_kwargs = {"uc": True, "headless": HEADLESS, "chromium_arg": ",".join(chrome_args)}

    if IS_PROXY:
        sb_kwargs["proxy"] = PROXY_SERVER

    global _LOGIN_METHOD

    with SB(**sb_kwargs) as sb:
        inject_stealth(sb)
        apply_browser_stealth(sb, tz, BROWSER_LANG)
        report_browser_env(sb)
        try:
            webgl = jsr(sb, "var c=document.createElement('canvas');var g=c.getContext('webgl')||c.getContext('experimental-webgl');"
                            "if(!g)return 'NO_WEBGL';var e=g.getExtension('WEBGL_debug_renderer_info');"
                            "return e?g.getParameter(e.UNMASKED_RENDERER_WEBGL):'OK';", "UNKNOWN")
            print(f"🧪 WebGL 渲染器: {webgl}")
            if str(webgl) == "NO_WEBGL":
                print("⚠️ WebGL 不可用，Turnstile 很可能无法通过！")
        except Exception as e:
            print(f"⚠️ WebGL 自检失败: {e}")

        login_ok = False

        # 方式1: SESSION_TOKEN Cookie 登录（默认；FORCE_PASSWORD_LOGIN 时跳过）
        if SESSION_TOKEN and not FORCE_PASSWORD_LOGIN:
            login_ok = do_cookie_login(sb)

        # 方式2: Discord OAuth 登录（备用；FORCE_PASSWORD_LOGIN 时跳过）
        if not login_ok and DC_TOKEN and not FORCE_PASSWORD_LOGIN:
            _LOGIN_METHOD = "Discord Token"
            print("\n🔄 SESSION_TOKEN 登录失败或未配置，尝试 Discord OAuth 登录...")
            if do_discord_login(sb):
                current_url = open_billings(sb)
                if is_billings_url(current_url):
                    login_ok = True
                    print("✅ Discord OAuth 登录成功,当前已到达账单页")
                else:
                    print(f"❌ Discord OAuth 登录后仍未到达账单页，当前URL: {current_url}")
            else:
                print("❌ Discord OAuth 登录失败")

        # 方式3: 邮箱+密码登录（兜底；FORCE_PASSWORD_LOGIN 时直接走这条）
        if not login_ok and EMAIL and PASSWORD:
            _LOGIN_METHOD = "Password"
            if FORCE_PASSWORD_LOGIN:
                print("\n🔑 强制密码登录模式，跳过 Cookie 与 Discord 登录...")
            else:
                print("\n🔄 前两种登录均未成功，尝试邮箱+密码登录...")
            if do_password_login(sb):
                login_ok = True
            else:
                print("❌ Password 登录失败")

        # 兜底：密码登录卡在 Turnstile（尤其是交互式问卷挑战）时，如果手里还有 SESSION_TOKEN，
        # 改走 Cookie 登录 —— Cookie 登录不需要过登录页的 Turnstile，弹窗里的 Turnstile 在受信任会话下常能自动放行
        if not login_ok and SESSION_TOKEN and _LOGIN_METHOD != "SESSION_TOKEN":
            print("\n🔄 密码登录未成功，回退尝试 SESSION_TOKEN Cookie 登录...")
            if do_cookie_login(sb):
                login_ok = True
                _LOGIN_METHOD = "SESSION_TOKEN(兜底)"
            else:
                print("❌ 回退 Cookie 登录也失败")

        if not login_ok:
            error_msg = "Cookie 已失效或页面异常"
            if FORCE_PASSWORD_LOGIN:
                error_msg = "Password 登录失败（强制密码登录）"
            elif not SESSION_TOKEN and DC_TOKEN:
                error_msg = "Discord OAuth 登录失败"
            elif SESSION_TOKEN and DC_TOKEN:
                error_msg = "SESSION_TOKEN 和 Discord OAuth 均失败"
            elif EMAIL and PASSWORD:
                error_msg = "SESSION_TOKEN、Discord OAuth 与 Password 登录均失败"
            if _LOGIN_FAIL_REASON and _LOGIN_METHOD == "Password":
                error_msg += f"：{_LOGIN_FAIL_REASON}"
                if "Turnstile" in _LOGIN_FAIL_REASON:
                    error_msg += ("\n💡 多为代理节点访问 challenges.cloudflare.com 失败，"
                                  "请换 NODE_LINK 节点或临时直连（IS_PROXY=false）")
            send_telegram_message(format_notification("❌ 登录失败", error=error_msg),
                                  photo=shot(sb, "login_failed.png"))
            return

        if _LOGIN_METHOD == "Discord Token":
            print("ℹ️ 本次使用 Discord OAuth 登录，新的 SESSION_TOKEN 将自动更新到 Secrets")

        # 提取当前到期日期
        sb.sleep(2)
        page_source = sb.get_page_source()
        current_expiry = extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_selector = None
        countdown_text = None
        possible_selectors = [
            'button:contains("Renew")',
            'xpath=//button[contains(translate(., "RENEW", "renew"), "renew")]',
            'button:contains("Renew free plan")',
            'a:contains("Renew")',
            '[class*="renew"]',
            '[class*="Renew"]',
        ]

        for selector in possible_selectors:
            try:
                if not sb.is_element_visible(selector):
                    continue
                button_text = sb.get_text(selector).strip()
                low = button_text.lower()
                # 冷却中：Renew in hh:mm:ss / Renewal cooldown hh:mm:ss / 按钮被禁用
                m = re.search(r"(\d{1,2}:\d{2}:\d{2})", button_text)
                disabled = False
                try:
                    disabled = (sb.get_attribute(selector, "disabled") is not None) or not sb.is_element_enabled(selector)
                except Exception:
                    pass
                if "cooldown" in low or "renew in" in low or m or disabled:
                    countdown_text = m.group(1) if m else None
                    print(f"⏳ 续期按钮处于冷却: '{button_text}'")
                    break
                if "renew" in low:
                    outer_renew_selector = selector
                    print(f"✅ 续期按钮可用: '{button_text}'")
                    break
            except Exception:
                pass

        # 页面其他位置的冷却文案兜底
        if not outer_renew_selector and not countdown_text:
            countdown_text = extract_cooldown(page_source)

        if outer_renew_selector:
            turnstile_passed = False
            for modal_try in range(1, 4):
                if modal_try > 1:
                    print(f"\n🔁 第 {modal_try} 轮：刷新账单页、重新打开续期弹窗再试 Turnstile...")
                    open_billings(sb)
                    sb.sleep(random.uniform(3, 6))
                # 点击外部续期按钮等待弹窗
                print("🔄 点击外部续期按钮，等待验证窗口...")
                try:
                    dismiss_consent(sb)
                    sb.sleep(2)
                    sb.click(outer_renew_selector)
                    sb.sleep(15)  # 等待模态框加载，可能因网络因素加载慢
                except Exception as e:
                    print(f"❌ 点击外部按钮失败: {e}")
                    if modal_try < 2:
                        continue
                    send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错",
                                                              expiry_date=current_expiry or "（未获取到）"),
                                          photo=shot(sb, "outer_click_failed.png"))
                    return

                # 处理弹窗中的 Turnstile
                print("🔒 检测弹窗中的 Turnstile 验证...")
                dismiss_consent(sb)
                wait_turnstile_present(sb, timeout=15)
                # 2026-12-24：每轮给 150s，点击后等 25s 再点下一次，避免打断“正在验证…”
                turnstile_passed = solve_turnstile(sb, timeout=150, tag="弹窗 Turnstile", first_wait=6, click_wait=25)
                if turnstile_passed:
                    break
                print(f"⚠️ 第 {modal_try} 轮弹窗 Turnstile 未通过（点击 {_TS_STATE['clicks']} 次 / 等待 {_TS_STATE['waited']:.0f}s）")

            if not turnstile_passed:
                print("❌ Turnstile 验证最终未通过，脚本退出")
                err = (f"Turnstile 验证未通过（共点击 {_TS_STATE['clicks']} 次、等待 {_TS_STATE['waited']:.0f}s 仍无 token）。")
                if _TS_STATE.get("interactive"):
                    err += ("本轮 Cloudflare 弹出的是「交互式问卷/选择题」挑战（如 What is your gender? → Next），"
                            "不是普通复选框，脚本盲点无法通过 —— 说明当前出口 IP + 浏览器环境已被判为高风险。")
                else:
                    err += ("常见原因：出口 IP 被 Cloudflare 判风险，或自动化浏览器环境被识别"
                            "（Actions 无 GPU 软件渲染/虚拟屏/UTC 时区）。")
                err += "建议：换干净节点，或在真实桌面电脑上运行 run_local.bat（真实 Chrome + 真实 GPU，最稳）"
                send_telegram_message(format_notification("❌ 续期失败", error=err,
                                                          expiry_date=current_expiry or "（未获取到）"),
                                      photo=shot(sb, "turnstile_failed.png"))
                send_last_turnstile_shot()
                return

            # 点击弹窗里的续期按钮
            print("⏳ 等待弹窗续期按钮可用并点击...")
            time.sleep(3)
            shot(sb, "modal_before_click.png")
            if not click_modal_renew(sb, use_gui=False):
                print("❌ 弹窗里没找到可点击的续期按钮")
                send_telegram_message(format_notification("❌ 续期失败", error="弹窗里没找到可点击的续期按钮",
                                                          expiry_date=current_expiry or "（未获取到）"),
                                      photo=shot(sb, "modal_button_not_clicked.png"))
                return

            # 等待生效后刷新账单页再判断
            print("⏳ 等待续期生效并刷新账单页...")
            toast = read_toast(sb, 8)
            shot(sb, "after_renew_click.png")
            open_billings(sb)
            sb.sleep(3)
            wait_for_billings_ready(sb)

            new_page_text = sb.get_page_source()
            new_expiry = extract_expiry_date(new_page_text)
            new_countdown = extract_cooldown(new_page_text)

            # 日期没变也没冷却：真实点击可能没生效，换 JS 点击再走一遍弹窗
            if not ((new_expiry and new_expiry != current_expiry) or new_countdown):
                print("🔁 到期日未变化，重新打开弹窗用 JS 点击再试一次...")
                try:
                    sb.click(outer_renew_selector, timeout=8)
                except Exception:
                    try:
                        js_eval(sb, """(() => { const b = Array.from(document.querySelectorAll('button')).find(x => /renew free plan/i.test(x.innerText || '')); if (b) { b.click(); return true; } return false; })()""")
                    except Exception:
                        pass
                sb.sleep(3)
                dismiss_consent(sb)
                wait_turnstile_present(sb, timeout=15)
                if solve_turnstile(sb, timeout=150, tag="重试 Turnstile", first_wait=6, click_wait=25) and click_modal_renew(sb, use_gui=False):
                    toast = read_toast(sb, 8) or toast
                    open_billings(sb)
                    sb.sleep(3)
                    new_page_text = sb.get_page_source()
                    new_expiry = extract_expiry_date(new_page_text)
                    new_countdown = extract_cooldown(new_page_text)
            if toast:
                print(f"💬 网站最后提示: {toast}")
            print(f"📅 续期前: {current_expiry} | 续期后: {new_expiry} | 冷却: {new_countdown or '无'}")
            result_png = shot(sb, "renew_result.png")

            if (new_expiry and new_expiry != current_expiry) or new_countdown:
                extra = (f"⏱️ 可续期时间: {format_countdown(new_countdown)}后"
                         if new_countdown else "到期日期已更新")
                print("✅ 续期成功")
                send_telegram_message(format_notification("✅ 续期成功", extra=extra,
                                                          expiry_date=new_expiry or "（未获取到）"),
                                      photo=result_png)
            else:
                print("⚠️ 已点击并刷新，到期日期仍未变化，请手动检查")
                send_telegram_message(format_notification("⚠️ 续期可能未成功",
                                                          extra=f"已点击弹窗按钮并刷新，到期日未变，请看截图。网站提示: {toast or '无'}",
                                                          expiry_date=current_expiry or "（未获取到）"),
                                      photo=result_png)

        else:
            skip_png = shot(sb, "renew_skipped.png")
            if countdown_text:
                friendly = format_countdown(countdown_text)
                print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                send_telegram_message(format_notification("⏳ 未到续期时间",
                                                          extra=f"⏱️ 可续期时间: {friendly}后",
                                                          expiry_date=current_expiry or "（未获取到）"),
                                      photo=skip_png)
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                try:
                    body_txt = sb.get_text("body") or ""
                    print(f"📄 页面可见文字({len(body_txt)} 字): {body_txt[:800]!r}")
                    print(f"🍪 当前 cookie 名: {[c.get('name') for c in sb.get_cookies()]}")
                except Exception as e:
                    print(f"⚠️ 诊断读取失败: {type(e).__name__}: {e}")
                send_telegram_message(format_notification("ℹ️ 无需续期",
                                                          extra="当前状态未知，请手动检查",
                                                          expiry_date=current_expiry or "（未获取到）"),
                                      photo=skip_png)

        # 更新SESSION_TOKEN
        print("🔄 检查 SESSION_TOKEN 是否需要更新")
        new_token, token_expiry = get_cookie_info(sb, "session_token")
        old_token = SESSION_TOKEN

        if should_update_cookie(new_token, old_token, token_expiry):
            print("🔄 SESSION_TOKEN 需要更新")
            if GH_TOKEN:
                if update_github_secret("SESSION_TOKEN", new_token):
                    print("✅ SESSION_TOKEN 更新成功")
                else:
                    print("⚠️ 更新失败，请检查 GH_TOKEN 权限")
            else:
                print("⚠️ 未设置 GH_TOKEN，无法自动更新")
                print(f"📋 请手动设置 SESSION_TOKEN = {new_token[:4]}...{new_token[-4:]}")
        else:
            print("✅ SESSION_TOKEN 无需更新")

        print("🏁 脚本执行完毕")

def _is_chrome_launch_error(e) -> bool:
    msg = str(e).lower()
    return ("cannot connect to chrome" in msg or "chrome not reachable" in msg
            or "session not created" in msg or "devtoolsactiveport" in msg)


def _notify_crash(e, stage: str):
    """脚本异常中断（含 Chrome 起不来）时也发一条 Telegram，避免「失败但没通知」。"""
    try:
        msg = format_notification("❌ 续期失败",
                                  error=f"脚本异常中断（{stage}）: {type(e).__name__}: {str(e)[:300]}")
        send_telegram_message(msg)
    except Exception as ne:
        print(f"⚠️ 发送异常通知失败: {ne}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        if not _is_chrome_launch_error(e):
            _notify_crash(e, "运行中")
            raise
        # 持久化配置目录损坏 / 被锁时 Chrome 起不来：改用全新临时配置目录重试一次
        import tempfile
        print(f"\n⚠️ Chrome 启动失败: {type(e).__name__}: {str(e)[:200]}")
        print("⚠️ 持久化配置目录可能损坏或被锁，改用全新临时配置目录重试一次...")
        PROFILE_DIR = os.path.join(tempfile.gettempdir(), f"bh-profile-fresh-{int(time.time())}")
        try:
            main()
        except Exception as e2:
            print(f"❌ 使用全新配置目录仍然启动失败: {type(e2).__name__}: {str(e2)[:300]}")
            print("   常见原因：Chrome 与 chromedriver 版本不匹配，或系统缺少 Chrome 运行库")
            _notify_crash(e2, "Chrome 启动失败，重试全新配置目录仍失败")
            sys.exit(1)
