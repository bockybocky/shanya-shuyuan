"""學習站 — 把 SHUYUAN_ROOT（預設 ./learning）的 lessons 上架給手機看。
部署方式：Cloudflare Tunnel + Access email 白名單；
Access 設好前先掛自製密碼鎖保底（複用 seller_dashboard 純 ASGI 模式，中文 body 安全）。
URL：/ 主題清單 → /{topic}/ 該主題堂數 → /{topic}/{lesson}.html 單堂。"""
from __future__ import annotations
import hashlib
import hmac
import html as html_mod
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import learn_audio  # 互動音訊層（產/刪 MP3，Edge 曉臻快速版（失敗退本機 SAPI）＋ kelly3.3 ＋ NotebookLM 舊成品）
import book_context

# 下一課備課後端（Codex lane 另寫）；未部署時優雅降級，不擋 server import
try:
    import next_lesson  # type: ignore
    _NEXT_LESSON_AVAILABLE = True
except ImportError:
    next_lesson = None  # type: ignore
    _NEXT_LESSON_AVAILABLE = False

HERE = Path(__file__).resolve().parent
LEARNING = Path(os.environ.get("SHUYUAN_ROOT", "learning"))
ASK_ENV = HERE / ".env.ask"
ASK_ROOT = LEARNING / "_ask_ai"
ASK_MD_ROOT = ASK_ROOT / "md"
ASK_INDEX = ASK_ROOT / "index.json"
ASK_DEFAULT_K = 4
ASK_MAX_K = 8
ASK_MODEL = os.environ.get("LEARN_ASK_MODEL", "opus")
# opus 比 sonnet 慢一倍以上（2026-08-16 實測單問 25.8s、多輪 46.6s），舊的 120s 上限是 sonnet 年代
# 留下的，機器一忙就撞頂 → 502。改 240s。
ASK_CLI_TIMEOUT = 240
ASK_DAILY_CAP = 200  # /api/ask + /api/chat 共用每日總次數上限
ASK_LOG = logging.getLogger("learn.ask")
# 觀測缺口修補（2026-08-16）：ASK_LOG 原本沒掛 handler，INFO 全丟掉、502 的原因不落地，
# 事故只能事後重現不能查紀錄（learn.log 是 uvicorn access log 且無時間戳）。
# 這裡掛一個帶時間戳的檔案 handler，問答的成功/失敗都有帳可查。
ASK_LOG_FILE = HERE / "ask.log"
if not ASK_LOG.handlers:
    _ask_handler = logging.FileHandler(ASK_LOG_FILE, encoding="utf-8")
    _ask_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    ASK_LOG.addHandler(_ask_handler)
    ASK_LOG.setLevel(logging.INFO)
    # 保留 propagate：測試用 caplog 抓 learn.ask 的 WARNING（test_a5_daily_cap），
    # 關掉會讓那條斷言失效。WARNING 以上另走 root 印到 learn.log，不衝突。
CHAT_LOG_ROOT = Path(os.environ.get("SHUYUAN_CHAT_LOG", "var/learn_chat"))
SITE_DATA_ROOT = LEARNING / "_site_data"
SITE_INDEX_PATH = LEARNING / "_INDEX.md"
SITE_BUILD_SCRIPT = HERE / "build_site_data.py"
app = FastAPI(title="學習站")

# 花費圍堵狀態（單進程、in-memory；/api/ask 與 /api/chat 共用）
_COST_LOCK = threading.Lock()
_INFLIGHT = 0
_DAILY_COUNT: dict[str, int] = {}
_DAILY_CAP_ALERTED: set[str] = set()  # 當日已記過觸頂警報的日期 key

# 登入 session（隨機 token，純記憶體）
_VALID_SESSIONS: set[str] = set()

# 站台資料重建狀態（單進程、in-memory；與 Ask-AI 花費 guard 完全分離）
_SITE_REBUILD_LOCK = threading.Lock()
_SITE_REBUILD_PROCESS: subprocess.Popen | None = None


# ── 密碼鎖（保底層；Cloudflare Access 設好後可留著當雙保險）──
def _load_password():
    env = HERE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DASH_PASSWORD="):
                return line.split("=", 1)[1].strip()
    return None


_PW = _load_password()
_TOKEN = hashlib.sha256(f"learn-site:{_PW}".encode()).hexdigest() if _PW else None

_LOGIN_HTML = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登入 · 學習站</title>
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
body{background:#0d1117;color:#e6edf3;font-family:system-ui,sans-serif;display:flex;
align-items:center;justify-content:center;min-height:100vh;margin:0}
form{background:#161b22;border:1px solid #2b333d;border-radius:14px;padding:32px 28px;
width:min(90vw,320px);text-align:center}
h1{font-size:17px;margin:0 0 16px}
input{width:100%;box-sizing:border-box;padding:12px;font-size:16px;text-align:center;
border-radius:9px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;margin-bottom:12px}
button{width:100%;padding:12px;font-size:16px;font-weight:700;border-radius:9px;border:0;
cursor:pointer;background:#388bfd;color:#fff}
.err{color:#e5484d;font-size:14px;margin-bottom:8px}</style></head><body>
<form method="post" action="/login"><h1>📚 學習站</h1>{err}
<input type="password" name="password" placeholder="密碼" autofocus>
<button>進入</button></form></body></html>"""


def _cookie_val(raw: str, name: str) -> str:
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


class AuthMiddleware:
    """純 ASGI（不碰 body stream；教訓見 seller_dashboard BaseHTTPMiddleware 中文 body 坑）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or _TOKEN is None
                or scope.get("path") in {"/login", "/api/ask"}):
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        tok = _cookie_val(headers.get(b"cookie", b"").decode("latin-1"), "learn_auth")
        if tok and tok in _VALID_SESSIONS:
            return await self.app(scope, receive, send)
        resp = HTMLResponse(_LOGIN_HTML.replace("{err}", ""), status_code=401)
        return await resp(scope, receive, send)


app.add_middleware(AuthMiddleware)


from fastapi import Form  # noqa: E402


@app.post("/login")
def login_form(password: str = Form("")):
    if _TOKEN is None or not hmac.compare_digest(
            hashlib.sha256(f"learn-site:{password}".encode()).hexdigest(), _TOKEN):
        return HTMLResponse(_LOGIN_HTML.replace("{err}", '<div class="err">密碼錯誤</div>'),
                            status_code=401)
    session_tok = secrets.token_urlsafe(32)
    _VALID_SESSIONS.add(session_tok)
    r = RedirectResponse("/", status_code=303)
    r.set_cookie("learn_auth", session_tok, max_age=7 * 86400,
                 httponly=True, secure=True, samesite="strict")
    return r


def _rp_nav(theme: str = "", lock: bool = False) -> str:
    """學習站 共用選單兩行（rp-nav v1，2026-10-26）。theme 空＋lock＝跟系統。
    本站沒有自家深淺切換鈕：外框跟 prefers-color-scheme、主題頁寫死深色、課文多為淺色，
    三處都 lock，避免選單切換鈕只換選單不換站。"""
    attrs = ' data-rp-site="learn"'
    if theme:
        attrs += f' data-rp-theme="{theme}"'
    if lock:
        attrs += ' data-rp-lock="1"'
    return ('\n<link rel="stylesheet" href="https://learn.example.com/rp/rp-tokens.css?v=1">\n'
            f'<script src="https://learn.example.com/rp/rp-nav.js?v=1"{attrs} data-rp-mode="bar"></script>\n')


# ── 內容層 ──
_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · 學習站</title>
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{{--bg:#0d1117;--card:#161b22;--card2:#1a212c;--line:#2b333d;--txt:#e6edf3;
  --sub:#9aa5b1;--accent:#58a6ff;--blu:#388bfd}}
*{{box-sizing:border-box}}
body{{max-width:720px;margin:0 auto;padding:20px 16px 40px;background:var(--bg);color:var(--txt);
font-family:system-ui,"PingFang TC","Microsoft JhengHei",sans-serif;line-height:1.7;
-webkit-font-smoothing:antialiased}}
body::before{{content:"";position:fixed;inset:0;pointer-events:none;z-index:-1;
background:radial-gradient(700px 420px at 50% -8%,rgba(56,139,253,.16),transparent 70%)}}
header.brand{{display:flex;align-items:center;gap:12px;border-bottom:1px solid var(--line);
padding-bottom:14px;margin-bottom:16px}}
header.brand img{{height:30px;width:auto;filter:drop-shadow(0 1px 5px rgba(56,139,253,.4))}}
header.brand .t{{font-size:19px;font-weight:800;letter-spacing:-.01em}}
header.brand .t small{{display:block;font-size:11.5px;font-weight:500;color:var(--sub);
font-family:ui-monospace,monospace;letter-spacing:.03em}}
h1{{font-size:21px;margin:6px 0 4px}}
.sub{{color:var(--sub);font-size:13px;margin-bottom:18px}}
.card{{display:block;background:linear-gradient(180deg,var(--card2),var(--card));
border:1px solid var(--line);border-left:3px solid var(--blu);border-radius:12px;
padding:14px 16px;margin:10px 0;text-decoration:none;color:inherit;
transition:border-color .15s,transform .1s}}
.card:hover{{border-color:var(--accent)}}
.card:active{{transform:scale(.99)}}
.card b{{font-size:16px}}
.card small{{color:var(--sub);display:block;margin-top:2px}}
.crumb{{font-size:13px;margin-bottom:10px}}
.crumb a{{color:var(--accent);text-decoration:none}}
footer.copyr{{text-align:center;color:var(--sub);font-size:12px;margin-top:34px;
padding-top:14px;border-top:1px solid var(--line);letter-spacing:.02em;line-height:1.9}}
</style></head><body>""" + _rp_nav("dark", lock=True) + """
<header class="brand"><img src="/logo.svg" alt="學習站">
<div class="t">學習站<small>learn.example.com</small></div></header>
{crumb}<h1>{title}</h1><div class="sub">{sub}</div>{body}
<footer class="copyr">© 2026 學習站 版權所有 · All rights reserved<br>
本站內容與資料為 學習站 所有，未經授權禁止轉載</footer>
</body></html>"""


from fastapi.responses import FileResponse  # noqa: E402


@app.get("/logo.svg")
def logo():
    return FileResponse(str(HERE / "logo-mark.svg"), media_type="image/svg+xml")


@app.get("/favicon.ico")
def favicon_ico():
    return FileResponse(str(HERE / "favicon.ico"), media_type="image/x-icon")


@app.get("/favicon.svg")
def favicon_svg():
    return FileResponse(str(HERE / "favicon.svg"), media_type="image/svg+xml")


@app.get("/favicon-32.png")
def favicon_32():
    return FileResponse(str(HERE / "favicon-32.png"), media_type="image/png")


@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return FileResponse(str(HERE / "apple-touch-icon.png"), media_type="image/png")


def _load_ask_key() -> str:
    env_key = os.environ.get("ASK_API_KEY", "").strip()
    if env_key:
        return env_key
    if not ASK_ENV.exists():
        return ""
    for line in ASK_ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith("ASK_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


_ASK_KEY = _load_ask_key()
_ASK_INDEX_MTIME_NS: int | None = None
_ASK_INDEX_CACHE: dict | None = None


class AskSubprocessError(RuntimeError):
    def __init__(self, component: str, message: str, returncode: int | None = None):
        super().__init__(message)
        self.component = component
        self.message = message
        self.returncode = returncode

    def payload(self) -> dict:
        out = {"error": f"{self.component} failed",
               "component": self.component, "message": self.message}
        if self.returncode is not None:
            out["returncode"] = self.returncode
        return out


def _json_error(status_code: int, error: str, **extra):
    payload = {"error": error}
    payload.update(extra)
    return JSONResponse(payload, status_code=status_code)


def _path_is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _fallback_note_url(note_id: str) -> str:
    parts = note_id.split("/", 1)
    if len(parts) != 2:
        return "/"
    return f"/{quote(parts[0])}/{quote(parts[1])}.html"


def _normalise_note(raw: dict) -> dict | None:
    note_id = str(raw.get("id") or "").strip()
    md_raw = str(raw.get("md_path") or "").strip()
    if not note_id or not md_raw:
        return None
    md_path = Path(md_raw)
    if not md_path.is_absolute():
        md_path = LEARNING / md_path
    if not _path_is_under(md_path, LEARNING):
        return None
    return {
        "id": note_id,
        "topic": str(raw.get("topic") or note_id.split("/", 1)[0]),
        "title": str(raw.get("title") or note_id),
        "md_path": md_path,
        "url": str(raw.get("url") or _fallback_note_url(note_id)),
        "updated_at": str(raw.get("updated_at") or ""),
        "sha256": str(raw.get("sha256") or ""),
    }


def _load_ask_index() -> dict | None:
    global _ASK_INDEX_MTIME_NS, _ASK_INDEX_CACHE
    if not ASK_INDEX.is_file():
        return None
    mtime_ns = ASK_INDEX.stat().st_mtime_ns
    if _ASK_INDEX_CACHE is not None and _ASK_INDEX_MTIME_NS == mtime_ns:
        return _ASK_INDEX_CACHE

    raw = json.loads(ASK_INDEX.read_text(encoding="utf-8"))
    notes = []
    for item in raw.get("notes") or []:
        if isinstance(item, dict):
            note = _normalise_note(item)
            if note is not None:
                notes.append(note)
    cache = {"raw": raw, "notes": notes, "by_id": {note["id"]: note for note in notes}}
    _ASK_INDEX_MTIME_NS = mtime_ns
    _ASK_INDEX_CACHE = cache
    return cache


def _page_token(ttl_seconds: int = 6 * 3600) -> str:
    """短效 page token：exp_epoch.hmac_hex，預設 6 小時後過期。
    無狀態簽章；前端原樣塞進 X-Page-Token，不解析內容。
    注意：cf-access-authenticated-user-email 不可再作授權依據（/api/*
    在 CF 為 Bypass，該標頭可被偽造）。"""
    exp_epoch = int(time.time()) + ttl_seconds
    sig = hmac.new(_ASK_KEY.encode(), str(exp_epoch).encode(), "sha256").hexdigest()
    return f"{exp_epoch}.{sig}"


def _verify_page_token(token: str) -> bool:
    """驗證 page token：格式、HMAC 簽章、未過期。任何失敗回 False，不丟例外。"""
    if not token or not _ASK_KEY:
        return False
    try:
        exp_str, sig = token.rsplit(".", 1)
        exp_epoch = int(exp_str)
        if exp_epoch < int(time.time()):
            return False
        expected = hmac.new(_ASK_KEY.encode(), exp_str.encode(), "sha256").hexdigest()
        return hmac.compare_digest(sig, expected)
    except (ValueError, TypeError):
        return False


def _ask_authorized(request: Request) -> bool:
    # cf-access-authenticated-user-email 僅可稽核，絕不可作授權依據
    # （/api/ask、/api/chat 在 CF 為 Bypass，攻擊者可自行塞此標頭）
    page_tok = request.headers.get("x-page-token", "")
    if page_tok and _ASK_KEY and _verify_page_token(page_tok):
        return True
    auth = request.headers.get("authorization", "")
    prefix = "Bearer "
    if auth.startswith(prefix) and _ASK_KEY:
        return hmac.compare_digest(auth[len(prefix):].strip(), _ASK_KEY)
    return False


def _check_cost_guard() -> JSONResponse | None:
    """花費圍堵：in-flight 上限 1 + 每日總次數上限。
    回傳 None 表示通過（已遞增計數）；回傳 JSONResponse 表示應立刻回 429。"""
    global _INFLIGHT
    today = date.today().isoformat()
    with _COST_LOCK:
        count = _DAILY_COUNT.get(today, 0)
        if count >= ASK_DAILY_CAP:
            if today not in _DAILY_CAP_ALERTED:
                _DAILY_CAP_ALERTED.add(today)
                ASK_LOG.warning(
                    "daily cap reached date=%s count=%s cap=%s ts=%s "
                    "notify=log-only (no Discord webhook configured)",
                    today, count, ASK_DAILY_CAP,
                    datetime.now().astimezone().isoformat(),
                )
            return _json_error(
                429,
                "daily_cap",
                detail="已達每日請求上限，請明日再試",
                notify="已達每日上限，通知機制：僅記錄本機 log（尚未設定 Discord webhook）",
            )
        if _INFLIGHT >= 1:
            return _json_error(429, "busy", detail="忙碌中，稍候再試")
        _INFLIGHT += 1
        _DAILY_COUNT[today] = count + 1
        return None


def _release_cost_guard() -> None:
    """釋放 in-flight 名額（try/finally 必呼叫，避免卡死）。"""
    global _INFLIGHT
    with _COST_LOCK:
        if _INFLIGHT > 0:
            _INFLIGHT -= 1


def _chat_widget_assets() -> str:
    return (
        '<script src="/chat-widget.js?v=20260810a"></script>'
        '<link rel="stylesheet" href="/chat-widget.css">'
        f'<script>window.PQ_PAGE_TOKEN={json.dumps(_page_token())};</script>'
    )


def _chat_widget_includes() -> str:
    return (
        '<style>'
        '@keyframes pq-tutor-float{0%,100%{transform:translateY(0)}50%{transform:translateY(-5px)}}'
        '.pq-tutor{position:fixed;top:12px;right:12px;z-index:99;display:block;'
        'animation:pq-tutor-float 3s ease-in-out infinite}'
        '.pq-tutor img{width:46px;height:46px;border-radius:50%;display:block;'
        'border:2px solid #ffcf4d99;box-shadow:0 4px 14px rgba(0,0,0,.45);'
        'transition:transform 160ms cubic-bezier(0.23,1,0.32,1)}'
        '.pq-tutor:active img{transform:scale(0.94)}'
        '@media (hover:hover) and (pointer:fine){.pq-tutor:hover img{transform:scale(1.12)}}'
        '@media (prefers-reduced-motion:reduce){.pq-tutor{animation:none}}'
        # 珍珍講話小氣泡（阿宏式，粉紅版，尾巴指向珍珍頭像）
        '.pqz-bubble{position:fixed;top:74px;right:66px;z-index:99;max-width:210px;'
        'background:#fff0f6;color:#8a2b57;border:1px solid #f3c6dc;border-radius:14px;'
        'padding:8px 12px;font-size:13px;font-family:sans-serif;line-height:1.5;'
        'box-shadow:0 6px 18px rgba(0,0,0,.28);cursor:pointer;animation:pqzpop .4s ease}'
        '.pqz-bubble::after{content:"";position:absolute;right:-6px;top:14px;width:12px;height:12px;'
        'background:#fff0f6;border-right:1px solid #f3c6dc;border-top:1px solid #f3c6dc;transform:rotate(45deg)}'
        '.pqz-bubble .pqz-x{margin-left:6px;color:#c98db0;font-weight:700}'
        '@keyframes pqzpop{from{opacity:0;transform:translateX(8px)}to{opacity:1;transform:none}}'
        '@media (prefers-reduced-motion:reduce){.pqz-bubble{animation:none}}'
        '</style>'
        '<a class="pq-tutor" href="javascript:void(0)" onclick="PQChat.toggle()" '
        'aria-label="問珍珍（站內 AI 問答）" title="問珍珍（站內 AI 問答）" '
        'style="top:70px;animation-delay:-1.5s">'
        '<img src="/ask-avatar.png" alt="AI 問答" style="border-color:#e8a2c855"></a>'
        + _PQZ_BUBBLE
        + _chat_widget_assets()
    )


def _resolve_cli(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        found = shutil.which(f"{name}.cmd")
        if found:
            return found
        return f"{name}.cmd"
    return name


def _subprocess_env() -> dict:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    return env


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        # taskkill 的中文輸出是 CP950，而 PYTHONUTF8=1 讓 text=True 預設用 utf-8 strict
        # 解碼 → reader thread 拋 UnicodeDecodeError（2026-08-15 珍珍卡死事故）。
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       shell=False, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    else:
        proc.kill()


def _run_cli(cmd: list[str], *, input_text: str | None = None, timeout: int) -> subprocess.CompletedProcess:
    kwargs = {
        "shell": False,
        "stdin": subprocess.PIPE if input_text is not None else None,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": _subprocess_env(),
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


_QMD_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\r\n\"'<>|]*?\.md|/[^\s\"'<>|]*?\.md)", re.I)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _paths_from_qmd_output(output: str) -> list[Path]:
    """從 qmd 輸出撈出 .md 路徑。

    ⚠️ 檢索結果行可能長這樣：`qmd://<home>/note.md:72 #d44d42`。
    那個 `qmd://` 前綴會讓正則先咬到 scheme 後面的路徑，
    Path 再把它解析成不存在的路徑 → 後面的 `_path_is_under`
    一律 False → **命中數恆為 0**（2026-08-16 查出；珍珍每次都白跑一趟檢索再退回關鍵字備援）。
    先剝掉 scheme 前綴再比對。
    """
    text = _strip_ansi(output).replace("qmd://", "")
    paths = []
    for match in _QMD_PATH_RE.finditer(text):
        paths.append(Path(match.group(1).rstrip(").,;:")))
    return paths


def _note_id_from_md_path(path: Path) -> str | None:
    try:
        rel = path.resolve(strict=False).relative_to(ASK_MD_ROOT.resolve(strict=False))
    except ValueError:
        return None
    if rel.suffix.lower() != ".md" or len(rel.parts) < 2:
        return None
    return "/".join(rel.with_suffix("").parts)


def _slug_key(text: str) -> str:
    """路徑比對用的寬鬆鍵：小寫 + 底線視同連字號。"""
    return text.lower().replace("_", "-")


def _note_id_from_qmd_path(path: Path, by_id: dict[str, dict]) -> str | None:
    """把 qmd 回報的路徑對回 note_id。

    精確比對優先；對不上時走寬鬆比對，因為 **qmd 建索引會改寫目錄名**——
    磁碟上的 `_ask_ai` 在索引裡是 `ask-ai`（底線→連字號），害 relative_to 永遠失敗、
    命中數恆為 0，珍珍等於一直在空轉跑一個沒用的檢索（2026-08-16 查出，實測 75/75 筆
    正規化後可一一對上，差異僅此一處）。
    寬鬆比對只在既有 by_id 白名單內查表、回傳既有 note_id，不會引入路徑逃逸。
    """
    exact = _note_id_from_md_path(path)
    if exact is not None and exact in by_id:
        return exact
    posix = path.as_posix()
    marker = "/md/"
    idx = posix.rfind(marker)
    if idx == -1:
        return None
    rel = posix[idx + len(marker):]
    if not rel.lower().endswith(".md"):
        return None
    candidate = _slug_key(rel[: -len(".md")])
    for note_id in by_id:
        if _slug_key(note_id) == candidate:
            return note_id
    return None


# 疑問句的包裝詞。qmd search 走 BM25「每個詞都要出現」，一句「什麼是注意力機制」會
# 因為「什麼是」而 0 命中，剝成「注意力機制」就有 5 筆（2026-08-16 實測）。
# 由長到短剝，避免「什麼」先吃掉「什麼是」。
_QMD_QUESTION_NOISE = (
    "可以舉例說明", "舉例說明", "請問一下", "我不太懂", "我不懂", "不太懂", "看不懂",
    "是什麼意思", "什麼意思", "有什麼不同", "有什麼差別", "差在哪裡", "差在哪",
    "要怎麼", "怎麼寫", "比較好", "該怎麼",
    "為什麼", "什麼是", "是什麼", "怎麼樣", "怎麼辦", "如何", "怎麼", "哪一個",
    "哪個", "哪些", "請問", "什麼", "為何", "意思", "解釋", "說明", "舉例",
    "一句話", "簡單", "白話", "一下", "可以", "是不是", "嗎", "呢", "吧", "喔",
)


def _qmd_query_variants(question: str) -> list[str]:
    """由窄到寬的查詢字串候選（最多 2 個，去重、保序）。

    BM25 是 AND 語意：詞越多越容易 0 命中。先試剝掉疑問包裝的版本，
    不中再退到「最長的那個關鍵詞」單查。
    **不另外試原句**——實測三題原句全 0 命中，多跑一趟只是白花 5～8 秒
    （2026-08-16：加了原句那趟，整題回應從 ~40s 惡化到 54～91s）。
    """
    variants = []

    def push(text: str) -> None:
        text = " ".join(text.split()).strip()
        if text and text not in variants:
            variants.append(text)

    stripped = question
    for noise in _QMD_QUESTION_NOISE:
        stripped = stripped.replace(noise, " ")
    push(stripped)

    keywords = re.findall(r"[0-9A-Za-z_]+|[一-鿿]+", stripped)
    if keywords:
        push(max(keywords, key=len))

    if not variants:  # 整句都是疑問包裝（罕見）才回頭用原句
        push(question)

    return variants[:2]


def _paths_from_qmd_json(output: str) -> list[Path] | None:
    """從 `--format json` 的輸出取檔案路徑；解析不出來回 None（讓呼叫端退回文字解析）。

    `file` 欄位有時帶 `qmd://` scheme（同 memory_api.py 的處理），一律剝掉。
    """
    try:
        rows = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(rows, list):
        rows = rows.get("results") if isinstance(rows, dict) else None
        if not isinstance(rows, list):
            return None
    paths = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = (row.get("file") or "").replace("qmd://", "").strip()
        if raw.lower().endswith(".md"):
            paths.append(Path(raw))
    return paths


def _run_qmd_search(query: str) -> list[Path] | None:
    """跑一次 qmd search 並回傳命中的檔案路徑；跑失敗回 None（與「跑成功但 0 命中」區分開）。

    走 `--format json`（結構化），不再靠正則從人看的輸出裡刮路徑——
    2026-08-16 的事故就是 qmd 改版加了 `qmd://` 前綴，正則靜默失準、命中恆為 0 一個月沒人發現。
    公司其他吃 qmd 的程式（memory_recall_hook.py / memory_api.py）本來就走 json，這裡是補齊最後一支。
    `--full-path` 要絕對路徑；`-n 25` 因為預設 5 筆是**全庫**前 5 名，過濾到單一課程後常只剩 1 篇。
    """
    try:
        proc = _run_cli([_resolve_cli("qmd"), "search", query,
                         "-n", "25", "--format", "json", "--full-path"], timeout=20)
    except subprocess.TimeoutExpired:
        ASK_LOG.warning("qmd search timed out query=%r", query[:60])
        return None
    except OSError as exc:
        ASK_LOG.warning("qmd could not start query=%r error=%s", query[:60], exc.__class__.__name__)
        return None
    if proc.returncode != 0:
        ASK_LOG.warning("qmd search exited non-zero query=%r returncode=%s",
                        query[:60], proc.returncode)
        return None

    paths = _paths_from_qmd_json(proc.stdout)
    if paths is None:
        # json 再度改格式時不要整條啞掉：退回文字解析，但要吼一聲，別靜默降級。
        ASK_LOG.warning("qmd json unparsable query=%r head=%r → 退回文字解析",
                        query[:60], (proc.stdout or "")[:120])
        return _paths_from_qmd_output(proc.stdout)
    return paths


def _query_qmd_ids(question: str, by_id: dict[str, dict]) -> list[str]:
    start = time.monotonic()
    # 2026-07-19：改用 qmd search（BM25，瞬回）取代 qmd query（語意，含 22s LLM 展開→超時→查詢失敗）。
    # 2026-08-16：命中率修復三層——① qmd 輸出多了 `qmd://` 前綴（已改吃 json，見 _run_qmd_search）
    # ② 索引把 `_ask_ai` 寫成 `ask-ai`（見 _note_id_from_qmd_path）③ 整句問法 BM25 0 命中（見上方 variants）。
    # 三層任一沒修，命中數都是 0，珍珍就一直靠關鍵字備援答題。
    for query in _qmd_query_variants(question):
        paths = _run_qmd_search(query)
        if paths is None:
            return []
        ids = []
        seen = set()
        for path in paths:
            if not _path_is_under(path, LEARNING):
                continue
            note_id = _note_id_from_qmd_path(path, by_id)
            if note_id in by_id and note_id not in seen:
                seen.add(note_id)
                ids.append(note_id)
        if ids:
            ASK_LOG.info("qmd query complete q_len=%s query=%r hits=%s elapsed_ms=%s",
                         len(question), query[:60], len(ids),
                         int((time.monotonic() - start) * 1000))
            return ids

    ASK_LOG.info("qmd query complete q_len=%s hits=0 (all variants empty) elapsed_ms=%s",
                 len(question), int((time.monotonic() - start) * 1000))
    return []


def _question_tokens(question: str) -> list[str]:
    pieces = re.findall(r"[0-9A-Za-z_]+|[\u4e00-\u9fff]+", question.lower())
    tokens = []
    for piece in pieces:
        if len(piece) >= 2:
            tokens.append(piece)
        if re.search(r"[\u4e00-\u9fff]", piece) and len(piece) > 4:
            tokens.extend(piece[i:i + 2] for i in range(len(piece) - 1))
    out = []
    seen = set()
    for token in tokens:
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _read_note_text(note: dict) -> str:
    path = note["md_path"]
    if not _path_is_under(path, LEARNING) or not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    # 2026-07-19：剝掉 YAML frontmatter（id/topic/title/source_url）——否則 metadata 混進摘錄，
    # 且 title 的關鍵字讓 _best_excerpt 從檔頭切走、切不到中段真正課文（DL「三根柱子」案）。
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:].lstrip("\n")
    return text


def _score_text(text: str, tokens: list[str]) -> int:
    lower = text.lower()
    return sum(lower.count(token) for token in tokens)


def _naive_rank_ids(question: str, notes: list[dict], limit: int) -> list[str]:
    tokens = _question_tokens(question)
    scored = []
    for pos, note in enumerate(notes):
        text = _read_note_text(note)
        if not tokens:
            score = 0.0
        else:
            # 標題/主題命中大幅加權（問「深度學習」→ 強偏 deep-learning 主題筆記）
            head = f"{note['id']} {note['topic']} {note['title']}".lower()
            head_score = sum(head.count(t) for t in tokens) * 8
            # body 長度正規化，壓掉「長筆記關鍵字多所以贏」的偏差（2026-07-19 資策會壓過 DL 案）
            body_score = _score_text(text, tokens) / (1 + len(text) / 2000) if text else 0.0
            score = head_score + body_score
        scored.append((score, -pos, note["id"]))
    scored.sort(reverse=True)
    return [note_id for _, _, note_id in scored[:limit]]


def _best_excerpt(text: str, tokens: list[str], max_chars: int = 8000) -> str:
    if len(text) <= max_chars:
        return text
    lower = text.lower()
    positions = [lower.find(token) for token in tokens if token and lower.find(token) >= 0]
    pos = min(positions) if positions else 0
    start = max(0, pos - max_chars // 3)
    end = min(len(text), start + max_chars)
    start = max(0, end - max_chars)
    prefix = "...\n" if start > 0 else ""
    suffix = "\n..." if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _select_excerpts(question: str, k: int, index: dict, topic: str | None = None) -> list[dict]:
    notes = index["notes"]
    by_id = index["by_id"]
    # 課程頁問→只用該課筆記答；首頁問(topic 空)→搜全部找最相關。
    if topic:
        notes = [n for n in notes if n.get("topic") == topic]
        by_id = {nid: n for nid, n in by_id.items() if n.get("topic") == topic}
        if not notes:
            return []
    qmd_ids = _query_qmd_ids(question, by_id)
    if len(qmd_ids) < 2:
        fallback_ids = _naive_rank_ids(question, notes, max(k, 2))
        ordered_ids = []
        for note_id in qmd_ids + fallback_ids:
            if note_id not in ordered_ids:
                ordered_ids.append(note_id)
    else:
        ordered_ids = qmd_ids

    tokens = _question_tokens(question)
    excerpts = []
    for note_id in ordered_ids[:k]:
        note = by_id.get(note_id)
        if note is None:
            continue
        text = _read_note_text(note)
        if not text:
            continue
        excerpts.append({
            "id": note["id"],
            "title": note["title"],
            "url": note["url"],
            "excerpt": _best_excerpt(text, tokens),
        })
    return excerpts


def _build_prompt(question: str, excerpts: list[dict]) -> str:
    blocks = []
    for idx, item in enumerate(excerpts, start=1):
        blocks.append(
            f"[{idx}] id: {item['id']}\n"
            f"title: {item['title']}\n"
            f"url: {item['url']}\n"
            f"excerpt:\n{item['excerpt']}"
        )
    return (
        "你是學習站的家教。用繁體中文，像老師一樣回答使用者「這一次」問的具體問題。\n"
        "重點：不要復述筆記——使用者常說「這個我不懂」「為什麼」，你要抓住他不懂的那個具體點，"
        "用更白話的講法、必要時用比喻，把它拆解到他真的懂；別把整段筆記重貼一次。\n"
        "以下方筆記摘錄為依據（守住課程範圍、別扯太遠），但可以延伸解釋、換句話說、舉例，不要只照抄。\n"
        "具體主張後用 [1]、[2] 標來源；不編造來源或網址。筆記真的沒相關內容才說「筆記裡沒有這題的內容」。\n\n"
        f"使用者問題：\n{question}\n\n"
        "筆記摘錄：\n\n"
        + "\n\n---\n\n".join(blocks)
    )


def _build_chat_prompt(messages: list[dict], excerpts: list[dict]) -> str:
    blocks = []
    for idx, item in enumerate(excerpts, start=1):
        blocks.append(
            f"[{idx}] id: {item['id']}\n"
            f"title: {item['title']}\n"
            f"url: {item['url']}\n"
            f"excerpt:\n{item['excerpt']}"
        )
    labels = {"user": "使用者", "assistant": "助理"}
    transcript = "\n\n".join(
        f"{labels[message['role']]}：\n{message['content']}" for message in messages
    )
    return (
        "你是學習站的家教。用繁體中文，像老師一樣回答使用者「這一次」問的具體問題。\n"
        "重點：不要復述筆記——使用者常說「這個我不懂」「為什麼」，你要抓住他不懂的那個具體點，"
        "用更白話的講法、必要時用比喻，把它拆解到他真的懂；別把整段筆記重貼一次。\n"
        "以下方筆記摘錄為依據（守住課程範圍、別扯太遠），但可以延伸解釋、換句話說、舉例，不要只照抄。\n"
        "具體主張後用 [1]、[2] 標來源；不編造來源或網址。筆記真的沒相關內容才說「筆記裡沒有這題的內容」。\n\n"
        "筆記摘錄：\n\n"
        + "\n\n---\n\n".join(blocks)
        + "\n\n對話紀錄：\n\n"
        + transcript
    )


def _run_claude_cli(prompt: str) -> str:
    tmp_path = None
    started = time.monotonic()
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                         prefix="learn-ask-", suffix=".txt") as tmp:
            tmp.write(prompt)
            tmp_path = Path(tmp.name)
        proc = _run_cli([_resolve_cli("claude"), "-p", "--model", ASK_MODEL],
                        input_text=tmp_path.read_text(encoding="utf-8"),
                        timeout=ASK_CLI_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        ASK_LOG.error("claude timed out model=%s prompt_chars=%s timeout=%ss elapsed=%.1fs",
                      ASK_MODEL, len(prompt), ASK_CLI_TIMEOUT, time.monotonic() - started)
        raise AskSubprocessError("claude", "claude timed out") from exc
    except OSError as exc:
        ASK_LOG.error("claude could not start model=%s err=%s elapsed=%.1fs",
                      ASK_MODEL, exc.__class__.__name__, time.monotonic() - started)
        raise AskSubprocessError("claude", f"could not start claude: {exc.__class__.__name__}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        ASK_LOG.error("claude exited non-zero rc=%s model=%s prompt_chars=%s elapsed=%.1fs stderr=%s",
                      proc.returncode, ASK_MODEL, len(prompt), elapsed,
                      (proc.stderr or "").strip()[-500:])
        raise AskSubprocessError("claude", "claude exited non-zero", proc.returncode)
    answer = proc.stdout.strip()
    if not answer:
        ASK_LOG.error("claude returned empty answer model=%s prompt_chars=%s elapsed=%.1fs stderr=%s",
                      ASK_MODEL, len(prompt), elapsed, (proc.stderr or "").strip()[-500:])
        raise AskSubprocessError("claude", "claude returned an empty answer", proc.returncode)
    ASK_LOG.info("claude ok model=%s prompt_chars=%s answer_chars=%s elapsed=%.1fs",
                 ASK_MODEL, len(prompt), len(answer), elapsed)
    return answer


def _compose_answer(question: str, excerpts: list[dict]) -> str:
    return _run_claude_cli(_build_prompt(question, excerpts))


def _append_chat_log(messages: list[dict], answer: str, citations: list[dict],
                     elapsed_ms: int) -> None:
    try:
        CHAT_LOG_ROOT.mkdir(parents=True, exist_ok=True)
        path = CHAT_LOG_ROOT / f"{date.today().strftime('%Y-%m')}.jsonl"
        record = {
            "ts": datetime.now().astimezone().isoformat(),
            "messages": messages,
            "answer": answer,
            "citations": citations,
            "elapsed_ms": elapsed_ms,
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        ASK_LOG.warning("chatlog append failed error=%s", exc.__class__.__name__)


@app.get("/ai/index.json")
def ai_index_json():
    if not ASK_INDEX.is_file():
        return _json_error(404, "index not found")
    try:
        return JSONResponse(json.loads(ASK_INDEX.read_text(encoding="utf-8")))
    except json.JSONDecodeError:
        return _json_error(500, "index json invalid")


@app.post("/api/ask")
async def api_ask(request: Request):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    guard = _check_cost_guard()
    if guard is not None:
        return guard
    try:
        start = time.monotonic()
        try:
            payload = await request.json()
        except Exception:
            return _json_error(400, "invalid json")

        question = str(payload.get("question") or "").strip()
        if not question:
            return _json_error(400, "question required")
        try:
            k = int(payload.get("k", ASK_DEFAULT_K))
        except (TypeError, ValueError):
            return _json_error(400, "k must be an integer")
        k = max(1, min(k, ASK_MAX_K))

        try:
            index_data = _load_ask_index()
        except (OSError, json.JSONDecodeError):
            return _json_error(503, "index not built")
        if not index_data or not index_data["notes"]:
            return _json_error(503, "index not built")

        topic = (str(payload.get("topic") or "").strip() or None) if isinstance(payload, dict) else None
        try:
            excerpts = _select_excerpts(question, k, index_data, topic)
            if not excerpts:
                return _json_error(503, "index not built")
            answer = _compose_answer(question, excerpts)
        except AskSubprocessError as exc:
            return JSONResponse(exc.payload(), status_code=502)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        ASK_LOG.info("ask complete q_len=%s k=%s citations=%s elapsed_ms=%s",
                     len(question), k, len(excerpts), elapsed_ms)
        citations = [{"id": item["id"], "title": item["title"], "url": item["url"]}
                     for item in excerpts]
        return JSONResponse({"answer": answer, "citations": citations, "elapsed_ms": elapsed_ms})
    finally:
        _release_cost_guard()


@app.post("/api/chat")
async def api_chat(request: Request):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    guard = _check_cost_guard()
    if guard is not None:
        return guard
    try:
        start = time.monotonic()
        try:
            payload = await request.json()
        except Exception:
            return _json_error(400, "invalid json")

        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(messages, list) or not messages:
            return _json_error(400, "messages required")
        for message in messages:
            if (not isinstance(message, dict)
                    or message.get("role") not in {"user", "assistant"}
                    or not isinstance(message.get("content"), str)
                    or not message["content"].strip()):
                return _json_error(400, "invalid message")
        if messages[-1]["role"] != "user":
            return _json_error(400, "last message must be role=user")
        try:
            k = int(payload.get("k", ASK_DEFAULT_K))
        except (TypeError, ValueError):
            return _json_error(400, "k must be an integer")
        k = max(1, min(k, ASK_MAX_K))
        messages = messages[-8:]

        try:
            index_data = _load_ask_index()
        except (OSError, json.JSONDecodeError):
            return _json_error(503, "index not built")
        if not index_data or not index_data["notes"]:
            return _json_error(503, "index not built")

        question = messages[-1]["content"].strip()
        topic = str(payload.get("topic") or "").strip() or None
        try:
            excerpts = _select_excerpts(question, k, index_data, topic)
            if not excerpts:
                return _json_error(503, "index not built")
            answer = _run_claude_cli(_build_chat_prompt(messages, excerpts))
        except AskSubprocessError as exc:
            return JSONResponse(exc.payload(), status_code=502)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        citations = [{"id": item["id"], "title": item["title"], "url": item["url"]}
                     for item in excerpts]
        ASK_LOG.info("chat complete messages=%s q_len=%s k=%s citations=%s elapsed_ms=%s",
                     len(messages), len(question), k, len(citations), elapsed_ms)
        _append_chat_log(messages, answer, citations, elapsed_ms)
        return JSONResponse({"answer": answer, "citations": citations, "elapsed_ms": elapsed_ms})
    finally:
        _release_cost_guard()




@app.get("/ask")
def ask_page():
    return RedirectResponse("/", status_code=302)


@app.get("/{topic}/audio/{name}")
def lesson_audio(topic: str, name: str):
    d = _safe_topic(topic)
    if d is None or "/" in name or "\\" in name or ".." in name or not name.endswith(".mp3"):
        return HTMLResponse("not found", status_code=404)
    f = d / "lessons" / name
    if not f.is_file():
        f = d / "lessons" / "audio" / name   # 量多時放 lessons/audio/ 子資料夾
    if not f.is_file():
        return HTMLResponse("not found", status_code=404)
    return FileResponse(str(f), media_type="audio/mpeg")


@app.get("/{topic}/images/{name}")
def lesson_image(topic: str, name: str):
    """課文插圖：lessons/images/ 下的 jpg／png／svg，供 HTML 用相對路徑引用。"""
    d = _safe_topic(topic)
    ext = Path(name).suffix.lower()
    types = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp"}
    if d is None or "/" in name or "\\" in name or ".." in name or ext not in types:
        return HTMLResponse("not found", status_code=404)
    f = d / "lessons" / "images" / name
    if not f.is_file():
        return HTMLResponse("not found", status_code=404)
    return FileResponse(str(f), media_type=types[ext])


def _topics():
    out = []
    if not LEARNING.exists():
        return out
    for d in sorted(LEARNING.iterdir()):
        if not d.is_dir():
            continue
        lessons = sorted((d / "lessons").glob("*.html"))
        if lessons:
            out.append((d.name, lessons))
    return out


def _read_site_json(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} 頂層必須是 JSON 物件")
    return raw


def _load_topics_data() -> dict:
    data = _read_site_json(SITE_DATA_ROOT / "topics.json")
    if not isinstance(data.get("topics"), list):
        raise ValueError("topics.json 缺少 topics 陣列")
    return data


def _load_books_data() -> dict:
    data = _read_site_json(SITE_DATA_ROOT / "books.json")
    if not isinstance(data.get("books"), list):
        raise ValueError("books.json 缺少 books 陣列")
    return data


def _load_backlog_state() -> dict:
    state_path = SITE_DATA_ROOT / "backlog_state.json"
    if not state_path.is_file():
        return {"starred": [], "updated_at": ""}
    data = _read_site_json(state_path)
    raw_starred = data.get("starred")
    if not isinstance(raw_starred, list):
        raise ValueError("backlog_state.json 缺少 starred 陣列")
    starred = []
    for item in raw_starred:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("backlog_state.json 的 starred 必須是整數陣列")
        if item not in starred:
            starred.append(item)
    return {"starred": starred, "updated_at": str(data.get("updated_at") or "")}


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _parse_site_datetime(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _datetime_sort_value(value) -> float:
    parsed = _parse_site_datetime(value)
    return parsed.timestamp() if parsed is not None else float("-inf")


def _relative_time_zh(value) -> str:
    parsed = _parse_site_datetime(value)
    if parsed is None:
        return "尚無紀錄"
    now = datetime.now().astimezone()
    seconds = max(0, (now - parsed.astimezone()).total_seconds())
    days = int(seconds // 86400)
    if days == 0:
        return "今天"
    if days < 30:
        return f"{days} 天前"
    months = days // 30
    if months < 12:
        return f"{months} 個月前"
    return f"{days // 365} 年前"


def _topic_is_active(topic: dict) -> bool:
    status = str(topic.get("status") or "").strip().lower()
    if status in {"done", "paused"}:
        return False
    return True


def _topic_is_done(topic: dict) -> bool:
    return str(topic.get("status") or "").strip().lower() == "done"


def _topic_lessons(topic: dict) -> list[dict]:
    return [item for item in (topic.get("lessons") or []) if isinstance(item, dict)]


def _topic_references(topic: dict) -> list[dict]:
    return [item for item in (topic.get("references") or []) if isinstance(item, dict)]


def _newest_lesson(topic: dict) -> dict | None:
    lessons = _topic_lessons(topic)
    if not lessons:
        return None
    return max(lessons, key=lambda item: _datetime_sort_value(item.get("mtime")))


def _lesson_url(slug: str, filename: str) -> str:
    return f"/{quote(slug)}/{quote(filename)}"


def _site_internal_href(value: str, fallback: str = "/") -> str:
    value = str(value or "")
    return value if value.startswith("/") and not value.startswith("//") else fallback


def _site_shell(*, title: str, heading: str, summary: str, body: str, active_tab: str) -> str:
    tabs = [
        ("home", "/", "📖 進行中"),
        ("backlog", "/backlog", "📚 待學書單"),
        ("review", "/review", "🎓 複習與查詢"),
    ]
    links = ""
    for key, href, label in tabs:
        current = ' aria-current="page"' if key == active_tab else ""
        links += f'<a href="{href}"{current}>{label}</a>'
    token = html_mod.escape(_page_token(), quote=True)
    return f'''<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_mod.escape(title)} · 學習站</title>
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="stylesheet" href="/static/site/site.css"></head>
<body data-page-token="{token}">{_rp_nav(lock=True)}<nav class="site-nav" aria-label="主要導覽"><div class="nav-inner">
<a class="brand" href="/"><img src="/logo.svg" alt=""><span>學習站</span></a>
<div class="tabs">{links}</div></div></nav>
<main class="page"><header class="page-header"><h1>{html_mod.escape(heading)}</h1>
<p class="summary">{summary}</p></header>{body}<p class="inline-status" data-site-status aria-live="polite"></p></main>
<footer class="site-footer">山崖書院學習資料只在本站內使用</footer>
<script src="/static/site/site.js"></script></body></html>'''


def _missing_data_panel(label: str, detail: str = "") -> str:
    safe_detail = html_mod.escape(detail)
    detail_html = f'<p class="muted">原因：{safe_detail}</p>' if safe_detail else ""
    return (f'<section class="empty-panel"><h2>尚未建立{html_mod.escape(label)}</h2>'
            '<p>站台資料不存在，請先重建資料再重新整理。</p>'
            f'{detail_html}<button type="button" data-rebuild>重建資料</button></section>')


def _topic_card(topic: dict, *, allow_complete: bool) -> str:
    slug = str(topic.get("slug") or "").strip()
    name = str(topic.get("name") or slug or "未命名主題")
    mission = str(topic.get("mission") or "尚未設定學習任務")
    lesson_count = int(topic.get("lesson_count") or len(_topic_lessons(topic)))
    last_activity = topic.get("last_activity")
    parsed = _parse_site_datetime(last_activity)
    sleeping = bool(parsed and datetime.now().astimezone() - parsed.astimezone() > timedelta(days=14))
    sleeping_html = '<span class="sleeping">💤 好一陣子沒動了</span>' if sleeping else ""
    newest = _newest_lesson(topic)
    if newest is None:
        continue_html = '<span class="muted">尚無可開啟的課程</span>'
    else:
        lesson_file = str(newest.get("file") or "")
        href = html_mod.escape(_lesson_url(slug, lesson_file), quote=True)
        continue_html = f'<a class="continue-link" href="{href}">繼續上課 ▶</a>'
    button = ""
    if allow_complete:
        button = (f'<button type="button" class="secondary" data-topic-status="done" '
                  f'data-slug="{html_mod.escape(slug, quote=True)}">✅ 標記完成</button>')
    topic_href = f"/{quote(slug)}/"
    return f'''<article class="topic-card" data-topic-card><div class="topic-head"><div>
<h3><a class="topic-title" href="{html_mod.escape(topic_href, quote=True)}">{html_mod.escape(name)}</a></h3>
<p class="mission">{html_mod.escape(mission)}</p></div>{button}</div>
<p class="meta">{lesson_count} 堂課 · 最後上課：{html_mod.escape(_relative_time_zh(last_activity))} {sleeping_html}</p>
<div class="topic-actions">{continue_html}</div></article>'''


def _site_error_response(error: Exception, filename: str) -> JSONResponse:
    if isinstance(error, FileNotFoundError):
        return _json_error(503, f"{filename} not found", detail="站台資料尚未建立")
    return _json_error(500, f"{filename} invalid", detail=str(error))


@app.get("/")
def index():
    try:
        data = _load_topics_data()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        body = _missing_data_panel("主題資料", str(exc))
        return HTMLResponse(_site_shell(
            title="進行中的學習", heading="進行中的學習",
            summary="目前無法讀取學習進度。", body=body, active_tab="home"))

    topics = [topic for topic in data["topics"]
              if isinstance(topic, dict) and _topic_is_active(topic)]
    topics.sort(key=lambda item: _datetime_sort_value(item.get("last_activity")), reverse=True)
    lesson_total = sum(int(topic.get("lesson_count") or len(_topic_lessons(topic))) for topic in topics)
    recent_cutoff = datetime.now().astimezone() - timedelta(days=7)
    recent_lessons = sum(
        1 for topic in topics for lesson in _topic_lessons(topic)
        if (_parse_site_datetime(lesson.get("mtime")) is not None
            and _parse_site_datetime(lesson.get("mtime")).astimezone() >= recent_cutoff)
    )
    cards = "".join(_topic_card(topic, allow_complete=True) for topic in topics)
    if not cards:
        body = ('<section class="empty-panel"><h2>目前沒有進行中的主題</h2>'
                '<p>完成的主題會收進複習區。</p></section>')
    else:
        search_ui = (
            '<style>.topic-search{margin:0 0 1.2rem}'
            '.topic-search input{width:100%;padding:.6rem .9rem;font-size:1rem;border-radius:8px;'
            'border:1px solid rgba(128,128,128,.4);background:rgba(128,128,128,.07);color:inherit}'
            '.topic-search input:focus{outline:2px solid rgba(88,166,255,.55);border-color:transparent}'
            '.search-empty{color:#c0603a;font-style:italic;margin:.6rem 0}</style>'
            '<div class="topic-search"><input type="search" id="topicSearch" autocomplete="off" '
            'placeholder="🔍 搜尋進行中主題（名稱或任務）…" aria-label="搜尋進行中主題"></div>'
        )
        search_js = (
            '<p class="search-empty" id="searchEmpty" hidden>找不到符合的主題</p>'
            '<script>(function(){var q=document.getElementById("topicSearch");'
            'var cards=document.querySelectorAll("[data-topic-card]");'
            'var empty=document.getElementById("searchEmpty");if(!q)return;'
            'q.addEventListener("input",function(){var t=q.value.trim().toLowerCase(),n=0;'
            'cards.forEach(function(c){var hit=c.textContent.toLowerCase().indexOf(t)>=0;'
            'c.style.display=hit?"":"none";if(hit)n++;});'
            'if(empty)empty.hidden=(n>0||!t);});})();</script>'
        )
        body = search_ui + f'<section class="topic-list">{cards}</section>' + search_js
    summary = f"進行中 {len(topics)} 個主題，共 {lesson_total} 堂課，最近 7 天上了 {recent_lessons} 堂"
    return HTMLResponse(_site_shell(
        title="進行中的學習", heading="進行中的學習",
        summary=summary, body=body, active_tab="home"))


def _book_badge(local: str) -> str:
    if local == "bilingual":
        return '<span class="badge">✅ 可直接開課</span>'
    if local == "original":
        return '<span class="badge">📕 原文</span>'
    return '<span class="badge">Kindle 藏書</span>'


def _book_row(book: dict, starred: bool) -> str:
    try:
        number = int(book.get("no"))
    except (TypeError, ValueError):
        number = 0
    title_zh = str(book.get("title_zh") or "未命名書籍")
    title_orig = str(book.get("title_orig") or "")
    local = str(book.get("local") or "")
    course_slug = str(book.get("course_slug") or "").strip()
    search_value = f"{title_zh} {title_orig}".lower()
    original_html = f'<p class="book-original">{html_mod.escape(title_orig)}</p>' if title_orig else ""
    if course_slug:
        course_href = f"/{quote(course_slug)}/"
        action = (f'<a class="button secondary" href="{html_mod.escape(course_href, quote=True)}">'
                  '已開課 → 進行中</a>')
    else:
        pressed = "true" if starred else "false"
        label = "取消想學" if starred else "標記想學"
        action = (f'<button type="button" class="star-button" data-star-book="{number}" '
                  f'aria-pressed="{pressed}" aria-label="{label}" title="{label}">⭐</button>')
    orig_part = f"（原文 {title_orig}）" if title_orig else ""
    prompt = (f"對珍珍或 Claude 說：把《{title_zh}》{orig_part}開成課"
              f"（山崖書院，書庫 #{number}，先查 books.json 定位本地書檔）")
    return f'''<article class="book-row" data-book data-no="{number}" data-starred="{str(starred).lower()}"
data-local="{html_mod.escape(local, quote=True)}" data-search="{html_mod.escape(search_value, quote=True)}">
<div class="book-main"><div><p class="book-title">{html_mod.escape(title_zh)}</p>{original_html}</div>
<div class="book-meta">{_book_badge(local)}{action}</div></div>
<details class="course-prompt"><summary>開成課</summary><div class="copy-line">
<span class="copy-text" data-copy-text>{html_mod.escape(prompt)}</span>
<button type="button" class="secondary" data-copy-course>複製文字</button></div></details></article>'''


@app.get("/backlog")
def backlog_page():
    try:
        data = _load_books_data()
        state = _load_backlog_state()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        body = _missing_data_panel("書單資料", str(exc))
        return HTMLResponse(_site_shell(
            title="待學書單", heading="待學書單", summary="目前無法讀取書單。",
            body=body, active_tab="backlog"))

    books = [book for book in data["books"] if isinstance(book, dict)]
    starred_numbers = set(state["starred"])
    books.sort(key=lambda book: (int(book.get("no") or 0) not in starred_numbers,
                                 int(book.get("no") or 0)))
    rows = "".join(_book_row(book, int(book.get("no") or 0) in starred_numbers) for book in books)
    if not rows:
        rows = '<section class="empty-panel"><h2>書單目前沒有書</h2><p>重建資料後再回來查看。</p></section>'
    available = sum(1 for book in books if book.get("local") == "bilingual")
    summary = (f'總藏書 {len(books)} 本，可直接開課 {available} 本，已標想學 '
               f'<span data-star-count>{sum(1 for book in books if int(book.get("no") or 0) in starred_numbers)}</span> 本')
    controls = '''<div class="controls"><label><span class="muted">搜尋中英文書名</span>
<input class="search-field" type="search" data-book-search placeholder="輸入書名" autocomplete="off"></label></div>
<div class="chips" aria-label="篩選書單">
<button type="button" class="chip" data-book-filter="all" aria-pressed="true">全部</button>
<button type="button" class="chip" data-book-filter="starred" aria-pressed="false">⭐ 想學</button>
<button type="button" class="chip" data-book-filter="bilingual" aria-pressed="false">✅ 可開課</button>
<button type="button" class="chip" data-book-filter="original" aria-pressed="false">📕 原文</button></div>'''
    body = controls + f'<section class="book-list" data-book-list>{rows}</section>'
    return HTMLResponse(_site_shell(
        title="待學書單", heading="待學書單", summary=summary, body=body, active_tab="backlog"))


def _existing_lesson_entries(topics: list[dict]) -> list[dict]:
    entries = []
    for topic in topics:
        slug = str(topic.get("slug") or "").strip()
        topic_name = str(topic.get("name") or slug)
        for lesson in _topic_lessons(topic):
            filename = str(lesson.get("file") or "")
            if not slug or not filename or "/" in filename or "\\" in filename or ".." in filename:
                continue
            lesson_path = LEARNING / slug / "lessons" / filename
            if not lesson_path.is_file():
                continue
            entries.append({
                "topic": topic_name,
                "slug": slug,
                "file": filename,
                "title": str(lesson.get("title") or Path(filename).stem.replace("-", " ")),
                "url": _lesson_url(slug, filename),
                "mtime": lesson_path.stat().st_mtime,
            })
    return entries


def _due_review_html(topics: list[dict]) -> str:
    cutoff = time.time() - 30 * 86400
    due = [entry for entry in _existing_lesson_entries(topics) if entry["mtime"] < cutoff]
    due.sort(key=lambda entry: entry["mtime"])
    if not due:
        return '<p class="no-results">目前沒有超過 30 天未開啟的課程。</p>'
    rows = ""
    for entry in due[:10]:
        days = max(30, int((time.time() - entry["mtime"]) // 86400))
        rows += (f'<article class="result-item"><a href="{html_mod.escape(entry["url"], quote=True)}">'
                 f'{html_mod.escape(entry["title"])}</a><div class="meta">'
                 f'{html_mod.escape(entry["topic"])} · {days} 天前</div></article>')
    return f'<div class="result-list">{rows}</div>'


def _reference_html(topics: list[dict]) -> str:
    groups = ""
    for topic in topics:
        references = _topic_references(topic)
        if not references:
            continue
        slug = str(topic.get("slug") or "")
        name = str(topic.get("name") or slug)
        links = ""
        for reference in references:
            filename = str(reference.get("file") or "")
            if not filename:
                continue
            title = str(reference.get("title") or Path(filename).stem.replace("-", " "))
            href = f"/{quote(slug)}/reference/{quote(filename)}"
            links += f'<li><a href="{html_mod.escape(href, quote=True)}">{html_mod.escape(title)}</a></li>'
        if links:
            groups += (f'<section class="resource-group"><h3>{html_mod.escape(name)}</h3>'
                       f'<ul>{links}</ul></section>')
    return groups or '<p class="no-results">目前沒有參考資料。</p>'


def _search_site_notes(query: str, limit: int = 12) -> list[dict]:
    tokens = _question_tokens(query)
    if not tokens:
        return []
    index_data = _load_ask_index()
    if not index_data:
        return []
    ranked = []
    for position, note in enumerate(index_data["notes"]):
        text = _read_note_text(note)
        haystack = "\n".join([note["id"], note["topic"], note["title"], text])
        score = _score_text(haystack, tokens)
        if score > 0:
            ranked.append((score, -position, note))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked[:limit]]


def _search_results_html(query: str) -> str:
    if not query:
        return ""
    try:
        results = _search_site_notes(query)
    except (OSError, json.JSONDecodeError, ValueError):
        results = []
    if not results:
        return ('<section class="section"><h2>搜尋結果</h2><p class="no-results">'
                '找不到符合的課程。可以改問 <a href="/ask">AI 助教</a>。</p></section>')
    rows = ""
    for note in results:
        href = _site_internal_href(str(note.get("url") or ""))
        rows += (f'<article class="result-item"><a href="{html_mod.escape(href, quote=True)}">'
                 f'{html_mod.escape(str(note.get("title") or note.get("id") or "課程"))}</a>'
                 f'<div class="meta">{html_mod.escape(str(note.get("topic") or ""))}</div></article>')
    return f'<section class="section"><h2>搜尋結果</h2><div class="result-list">{rows}</div></section>'


@app.get("/review")
def review_page(q: str = ""):
    query = q.strip()[:200]
    try:
        data = _load_topics_data()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        body = _missing_data_panel("主題資料", str(exc))
        return HTMLResponse(_site_shell(
            title="複習與查詢", heading="複習與查詢", summary="目前無法讀取學習資料。",
            body=body, active_tab="review"))

    topics = [topic for topic in data["topics"] if isinstance(topic, dict)]
    done_topics = [topic for topic in topics if _topic_is_done(topic)]
    done_topics.sort(key=lambda item: _datetime_sort_value(item.get("last_activity")), reverse=True)
    done_cards = "".join(_topic_card(topic, allow_complete=False) for topic in done_topics)
    if not done_cards:
        done_cards = '<p class="no-results">目前沒有已完成的主題。</p>'
    search_value = html_mod.escape(query, quote=True)
    body = f'''<section class="action-panel"><div><h2>抽一堂複習</h2>
<p class="muted">從全部主題隨機抽出一堂課，直接回去複習。</p></div>
<button type="button" data-random-review>🎲 抽一堂複習</button></section>
<section class="section search-panel"><h2>關鍵字查詢</h2>
<form class="controls" method="get" action="/review"><label><span class="muted">搜尋課程與筆記</span>
<input class="search-field" type="search" name="q" value="{search_value}" placeholder="輸入關鍵字"></label>
<button type="submit">搜尋</button></form><a href="/ask">問 AI 助教</a></section>
{_search_results_html(query)}
<section class="section"><h2>該複習了</h2>{_due_review_html(topics)}</section>
<section class="section"><h2>已完成主題</h2><div class="topic-list">{done_cards}</div></section>
<section class="section"><h2>參考資料</h2><div class="resource-grid">{_reference_html(topics)}</div></section>'''
    summary = f"已完成 {len(done_topics)} 個主題，可從課程、筆記與參考資料中回顧"
    return HTMLResponse(_site_shell(
        title="複習與查詢", heading="複習與查詢", summary=summary,
        body=body, active_tab="review"))


@app.get("/static/site/site.css")
def site_css():
    return FileResponse(HERE / "static" / "site" / "site.css", media_type="text/css")


@app.get("/static/site/site.js")
def site_js():
    return FileResponse(HERE / "static" / "site" / "site.js", media_type="application/javascript")


def _site_write_authorized(request: Request) -> bool:
    return _verify_page_token(request.headers.get("x-page-token", ""))


def _topics_payload_is_stale(payload: dict) -> bool:
    generated = _parse_site_datetime(payload.get("generated_at"))
    if generated is None:
        return False
    return datetime.now(timezone.utc) - generated.astimezone(timezone.utc) > timedelta(hours=6)


@app.get("/api/site/topics")
def site_topics_api():
    try:
        payload = _load_topics_data()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return _site_error_response(exc, "topics.json")
    response = dict(payload)
    response["stale"] = _topics_payload_is_stale(payload)
    return JSONResponse(response)


@app.get("/api/site/books")
def site_books_api():
    try:
        payload = _load_books_data()
        state = _load_backlog_state()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return _site_error_response(exc, "books.json")
    starred = set(state["starred"])
    response = dict(payload)
    response["books"] = [
        {**book, "starred": book.get("no") in starred}
        for book in payload["books"] if isinstance(book, dict)
    ]
    return JSONResponse(response)


@app.post("/api/site/books/{no}/star")
async def site_book_star(no: int, request: Request):
    if not _site_write_authorized(request):
        return _json_error(401, "unauthorized")
    try:
        payload = await request.json()
    except Exception:
        return _json_error(400, "invalid json")
    if not isinstance(payload, dict) or not isinstance(payload.get("on"), bool):
        return _json_error(400, "on must be a boolean")
    try:
        books_data = _load_books_data()
        known_numbers = {book.get("no") for book in books_data["books"] if isinstance(book, dict)}
        if no not in known_numbers:
            return _json_error(404, "book not found")
        state = _load_backlog_state()
        starred = set(state["starred"])
        desired = payload["on"]
        if (no in starred) == desired:
            return JSONResponse(state)
        if desired:
            starred.add(no)
        else:
            starred.discard(no)
        updated = {
            "starred": sorted(starred),
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        _atomic_write_json(SITE_DATA_ROOT / "backlog_state.json", updated)
        return JSONResponse(updated)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return _json_error(500, "backlog state update failed", detail=str(exc))


def _replace_topic_status_bytes(original: bytes, slug: str, status: str) -> bytes | None:
    text = original.decode("utf-8")
    row_pattern = re.compile(
        rf"(?m)^[^\r\n]*\[[^\]\r\n]+\]\({re.escape(slug)}/\)[^\r\n]*(?:\r?$)"
    )
    matches = list(row_pattern.finditer(text))
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError(f"主題 {slug} 在 _INDEX.md 出現多次")
    match = matches[0]
    row = match.group(0)
    pipe_positions = [item.start() for item in re.finditer(r"\|", row)]
    if len(pipe_positions) < 4:
        raise ValueError(f"主題 {slug} 的表格列格式不符，找不到狀態欄")
    cell_start = pipe_positions[2] + 1
    cell_end = pipe_positions[3]
    cell = row[cell_start:cell_end]
    cell_match = re.fullmatch(r"(?P<leading>[ \t]*)(?P<value>.*?)(?P<trailing>[ \t]*)", cell)
    if cell_match is None or not cell_match.group("value"):
        raise ValueError(f"主題 {slug} 的狀態欄格式不符")
    replacement = cell_match.group("leading") + status + cell_match.group("trailing")
    new_row = row[:cell_start] + replacement + row[cell_end:]
    updated = text[:match.start()] + new_row + text[match.end():]
    return updated.encode("utf-8")


@app.post("/api/site/topic/{slug}/status")
async def site_topic_status(slug: str, request: Request):
    if not _site_write_authorized(request):
        return _json_error(401, "unauthorized")
    try:
        payload = await request.json()
    except Exception:
        return _json_error(400, "invalid json")
    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in {"done", "active"}:
        return _json_error(400, "status must be done or active")
    if not slug or "/" in slug or "\\" in slug or ".." in slug:
        return _json_error(404, "topic not found")
    try:
        original = SITE_INDEX_PATH.read_bytes()
        updated = _replace_topic_status_bytes(original, slug, status)
        if updated is None:
            return _json_error(404, "topic not found")
        backup_path = SITE_INDEX_PATH.with_suffix(SITE_INDEX_PATH.suffix + ".bak")
        shutil.copyfile(SITE_INDEX_PATH, backup_path)
        _atomic_write_bytes(SITE_INDEX_PATH, updated)
        # 標記寫進 _INDEX.md 後順手觸發背景重建，否則首頁吃的 topics.json
        # 要等人手按「重建資料」才會反映（2026-08-29 實際腐化 29 天）。
        # 重建失敗不影響標記本身——標記已落檔，只是畫面晚點更新。
        rebuild = "skipped"
        try:
            rebuild = _kick_site_rebuild()
        except Exception:
            pass
        return JSONResponse({"slug": slug, "status": status, "rebuild": rebuild})
    except Exception as exc:
        return _json_error(500, "topic status update failed", detail=str(exc))


def _kick_site_rebuild() -> str:
    """啟動背景資料重建。回傳 started / already_running；失敗丟例外。"""
    global _SITE_REBUILD_PROCESS
    with _SITE_REBUILD_LOCK:
        if _SITE_REBUILD_PROCESS is not None and _SITE_REBUILD_PROCESS.poll() is None:
            return "already_running"
        if not SITE_BUILD_SCRIPT.is_file():
            raise FileNotFoundError("build_site_data.py not found")
        kwargs = {
            "cwd": str(HERE),
            "env": _subprocess_env(),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        _SITE_REBUILD_PROCESS = subprocess.Popen(
            [sys.executable, str(SITE_BUILD_SCRIPT)], **kwargs)
        return "started"


@app.post("/api/site/rebuild", status_code=202)
def site_rebuild(request: Request):
    if not _site_write_authorized(request):
        return _json_error(401, "unauthorized")
    try:
        status = _kick_site_rebuild()
    except FileNotFoundError:
        return _json_error(501, "build_site_data.py not found",
                           detail="找不到資料重建腳本，請先部署 build_site_data.py")
    except OSError as exc:
        return _json_error(500, "rebuild start failed", detail=str(exc))
    return JSONResponse({"status": status}, status_code=202)


@app.get("/api/site/review/random")
def site_review_random():
    try:
        topics = [topic for topic in _load_topics_data()["topics"] if isinstance(topic, dict)]
        candidates = _existing_lesson_entries(topics)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return _site_error_response(exc, "topics.json")
    if not candidates:
        return _json_error(404, "lesson not found", detail="沒有可抽出的課程")
    picked = random.choice(candidates)
    return JSONResponse({
        "topic": picked["topic"],
        "file": picked["file"],
        "url": picked["url"],
    })


def _safe_topic(topic: str):
    """防 traversal：topic 必須是 learning 下的直接資料夾名。"""
    if "/" in topic or "\\" in topic or ".." in topic:
        return None
    d = LEARNING / topic
    return d if d.is_dir() else None


@app.get("/{topic}/reference/{name}")
def topic_reference(topic: str, name: str):
    d = _safe_topic(topic)
    if (d is None or "/" in name or "\\" in name or ".." in name
            or not name.lower().endswith(".html")):
        return HTMLResponse("<p>找不到參考資料</p>", status_code=404)
    reference = d / "reference" / name
    if not reference.is_file() or not _path_is_under(reference, d / "reference"):
        return HTMLResponse("<p>找不到參考資料</p>", status_code=404)
    return FileResponse(reference, media_type="text/html")


@app.get("/{topic}/")
def topic_page(topic: str):
    d = _safe_topic(topic)
    if d is None:
        return HTMLResponse("<p>找不到主題</p>", status_code=404)
    items = ""
    for f in sorted((d / "lessons").glob("*.html")):
        title = f.stem.replace("-", " ")
        items += (f'<a class="card" href="/{quote(topic)}/{quote(f.name)}">'
                  f'<b>{html_mod.escape(title)}</b></a>')
    crumb = '<div class="crumb"><a href="/">← 全部主題</a></div>'
    body = (items or "<p>此主題沒有課程</p>") + _chat_widget_includes()
    return HTMLResponse(_PAGE.format(title=html_mod.escape(topic),
                                     sub=f"{items.count('card')} 堂", body=body,
                                     crumb=crumb))


_VIEWPORT = '<meta name="viewport" content="width=device-width,initial-scale=1">'
# 學習站助教（Custom GPT）— 課文頁「問助教」按鈕直達
ASK_GPT_URL = "https://chatgpt.com/g/g-6a514b0dd7408191888fba0a3998700f-realpha-xue-xi-zhan-zhu-jiao"
# 一書一對話對照表：topic → 助教對話深連結
_XIAOQUE_LINKS = LEARNING / "_site_data" / "xiaoque_links.json"


def _xiaoque_seeded_url(topic: str) -> str | None:
    try:
        return json.loads(_XIAOQUE_LINKS.read_text(encoding="utf-8")).get(topic) or None
    except Exception:
        return None


_AVATAR_FILE = Path(__file__).parent / "assets" / "generated-images" / "tutor-avatar-small.png"
_ASK_AVATAR_FILE = Path(__file__).parent / "assets" / "generated-images" / "ask-avatar-small.png"


@app.get("/tutor-avatar.png")
def tutor_avatar():
    return FileResponse(_AVATAR_FILE, media_type="image/png")


@app.get("/ask-avatar.png")
def ask_avatar():
    return FileResponse(_ASK_AVATAR_FILE, media_type="image/png")


@app.get("/chat-widget.js")
def chat_widget_js():
    path = HERE / "static" / "chat-widget.js"
    if not path.is_file():
        return _json_error(404, "not found")
    # no-cache：珍珍前端改動（topic 送出等）要能即時生效，別被瀏覽器/CF 快取卡住舊版
    return FileResponse(path, media_type="application/javascript",
                        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"})


@app.get("/chat-widget.css")
def chat_widget_css():
    path = HERE / "static" / "chat-widget.css"
    if not path.is_file():
        return _json_error(404, "not found")
    # CSS 先前漏了 no-cache（JS 有、CSS 沒有）→ 改樣式會被瀏覽器/CF 卡住舊版
    return FileResponse(path, media_type="text/css",
                        headers={"Cache-Control": "no-cache, max-age=0, must-revalidate"})


_AUDIO_BAR_CSS = (
    "<style>"
    # 音訊列是 fixed，頁尾內容（含「下一課」鈕）要留淨空才不會被蓋（iPhone 另加 safe-area）
    "body{padding-bottom:calc(120px + env(safe-area-inset-bottom, 0px)) !important}"
    "#pqa-bar{position:fixed;left:0;right:0;bottom:0;z-index:98;background:#161b22ee;"
    "border-top:1px solid #2b333d;padding:8px 12px calc(8px + env(safe-area-inset-bottom, 0px));backdrop-filter:blur(6px);font-family:sans-serif}"
    # 音訊列一律只佔一列：不換行，字太長截成「…」
    "#pqa-inner{max-width:720px;margin:0 auto;display:flex;flex-wrap:nowrap;align-items:center;gap:8px;min-height:36px}"
    ".pqa-lbl{font-size:13px;color:#9aa5b1;white-space:nowrap;flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}"
    "#pqa-inner audio{flex:1 1 140px;min-width:110px}"
    "#pqa-inner .pqa-btn,#pqa-inner .pqa-spin{flex:none}"
    "@media(max-width:560px){#pqa-inner{gap:6px}.pqa-btn{padding:6px 8px;font-size:12px}.pqa-lbl{font-size:12px}}"
    ".pqa-btn{font-size:13px;color:#e6edf3;background:#21313f;border:1px solid #33465a;border-radius:7px;"
    "padding:6px 12px;cursor:pointer;white-space:nowrap}"
    ".pqa-btn:hover{background:#2b4256}.pqa-btn:disabled{opacity:.4;cursor:not-allowed}"
    ".pqa-del{background:#3a2224;border-color:#5a3336}.pqa-del:hover{background:#512e31}"
    ".pqa-spin{width:14px;height:14px;border:2px solid #33465a;border-top-color:#7aa2d6;border-radius:50%;"
    "display:inline-block;animation:pqaSpin .8s linear infinite}@keyframes pqaSpin{to{transform:rotate(360deg)}}"
    "</style>"
)

# 互動音訊控制列：前端輪詢 /audioapi/{topic}/(status|generate|delete)。__TOPIC__/__LESSON__ 由後端塞 json.dumps。
_AUDIO_BAR_JS = r'''<div id="pqa-bar"><div id="pqa-inner">載入中…</div></div><div style="height:76px"></div>
<script>(function(){
var TOPIC=__TOPIC__,LESSON=__LESSON__;
var base='/audioapi/'+encodeURIComponent(TOPIC),q='lesson='+encodeURIComponent(LESSON);
var inner=document.getElementById('pqa-inner'),poll=null,pollMs=0;
function esc(s){var d=document.createElement('div');d.textContent=s||'';return d.innerHTML;}
function stopPoll(){if(poll){clearInterval(poll);poll=null;pollMs=0;}}
function startPoll(ms){ms=ms||5000;if(poll&&pollMs===ms)return;stopPoll();pollMs=ms;poll=setInterval(refresh,ms);}
function genButtons(st){
 return '<button class="pqa-btn pqa-gk">🎙 產生 kelly3.3 朗讀</button>'
 +'<button class="pqa-btn pqa-gl">🔊 快速版（曉臻）</button>';}
function wireGen(){var k=inner.querySelector('.pqa-gk');if(k)k.onclick=function(){gen('kelly33');};
 var a=inner.querySelector('.pqa-gl');if(a)a.onclick=function(){gen('local');};}
function wireGenForce(){var k=inner.querySelector('.pqa-gk');if(k)k.onclick=function(){
 if(!confirm('會覆蓋現有音訊，確定要用 kelly3.3 重產？'))return;gen('kelly33',1);};
 var a=inner.querySelector('.pqa-gl');if(a)a.onclick=function(){
 if(!confirm('會覆蓋現有音訊，確定要用快速版（曉臻）重產？'))return;gen('local',1);};}
function audioEl(url){return '<audio controls preload="none" style="flex:1;height:36px" src="'+esc(url)+'"></audio>';}
function gen(engine,force){force=force||0;inner.innerHTML='<span class="pqa-lbl">⏳ 觸發中…</span>';
 var url=base+'/generate?'+q+'&engine='+engine+(force?'&force=1':'');
 fetch(url,{method:'POST'}).then(function(r){return r.json();}).then(function(st){
  if(st&&st.needs_force){var cur=st.engine||'無';
   var msg='現有音訊引擎（'+cur+'）與你要求的（'+engine+'）不同，是否覆蓋重產？';
   if(confirm(msg))gen(engine,1);else render(st);return;}
  render(st);}).catch(refresh);}
function doDelete(){if(!confirm('確定刪除本課音訊？會刪掉本機 MP3 檔，無法復原。'))return;
 fetch(base+'/delete?'+q,{method:'POST'}).then(function(r){return r.json();}).then(render).catch(refresh);}
function render(st){
 if(!st){inner.textContent='狀態讀取失敗';return;}
 /* 保護：外部倒入 mp3 不可刪/重產 */
 if(st.managed===false&&st.url){inner.innerHTML='<span class="pqa-lbl">🎧 本課音訊（外部）</span>'+audioEl(st.url);stopPoll();return;}
 if(st.state==='ready'){
  if(st.engine==='kelly33'){inner.innerHTML='<span class="pqa-lbl">🎧 本課音訊（kelly3.3）</span>'+audioEl(st.url)
    +'<button class="pqa-btn pqa-del">刪除</button>';
   inner.querySelector('.pqa-del').onclick=doDelete;stopPoll();}
  else if(st.engine==='local'){
   inner.innerHTML='<span class="pqa-lbl">🎧 本課音訊（快速版）</span>'+audioEl(st.url)
    +'<button class="pqa-btn pqa-gk">🎙 產生 kelly3.3 朗讀</button>'
    +'<button class="pqa-btn pqa-del">刪除</button>';
   inner.querySelector('.pqa-gk').onclick=function(){
    if(!confirm('確定升級成 kelly3.3 朗讀？'))return;gen('kelly33',1);};
   inner.querySelector('.pqa-del').onclick=doDelete;stopPoll();}
  else if(st.engine==='notebooklm'){inner.innerHTML='<span class="pqa-lbl">🎧 本課音訊（NotebookLM）</span>'+audioEl(st.url)
    +'<button class="pqa-btn pqa-sw">🔊 換快速版（曉臻）</button>'
    +'<button class="pqa-btn pqa-del">刪除</button>';
   inner.querySelector('.pqa-sw').onclick=function(){
    if(!confirm('會覆蓋 NotebookLM 精緻版，之後要再等 5–10 分鐘才能重產，確定？'))return;gen('local',1);};
   inner.querySelector('.pqa-del').onclick=doDelete;stopPoll();}
  else{inner.innerHTML='<span class="pqa-lbl">🎧 本課音訊</span>'+audioEl(st.url)+genButtons(st)
    +'<button class="pqa-btn pqa-del">刪除</button>';wireGenForce();
   inner.querySelector('.pqa-del').onclick=doDelete;stopPoll();}}
 else if(st.state==='generating'){
  var pms=st.engine==='kelly33'?60000:5000;
  if(st.url){var gmsg=st.engine==='kelly33'
    ?'⏳ kelly3.3 念稿中（約 1 小時，可關頁面）'
    :(st.engine==='notebooklm'
     ?'⏳ 正在產生NotebookLM 精緻版（約 5–10 分鐘），完成後自動更換'
     :'⏳ 正在產生快速版（約 2～5 分鐘），完成後自動更換');
   inner.innerHTML='<span class="pqa-lbl" title="'+esc(gmsg)+'">'+gmsg+'</span><span class="pqa-spin"></span>'+audioEl(st.url);startPoll(pms);}
  else{var emsg=st.engine==='kelly33'
    ?'⏳ kelly3.3 念稿中（約 1 小時，可關頁面）'
    :'⏳ 音訊產生中…'+(st.engine==='notebooklm'?'（NotebookLM，約 5–10 分鐘）':'（快速版，約 2～5 分鐘）');
   inner.innerHTML='<span class="pqa-lbl" title="'+esc(emsg)+'">'+emsg+'</span><span class="pqa-spin"></span>';startPoll(pms);}}
 else if(st.state==='error'){
  if(st.url){var eng=st.engine||'local';
   inner.innerHTML='<span class="pqa-lbl" style="color:#ff9b9b">⚠ 產生失敗</span>'
    +'<span style="font-size:12px;color:#9aa5b1;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(st.error)+'</span>'
    +audioEl(st.url)+'<button class="pqa-btn pqa-retry">重試</button>';
   inner.querySelector('.pqa-retry').onclick=function(){gen(eng,1);};stopPoll();}
  else{inner.innerHTML='<span class="pqa-lbl" style="color:#ff9b9b">⚠ 產生失敗</span>'
    +'<span style="font-size:12px;color:#9aa5b1;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(st.error)+'</span>'
    +genButtons(st);wireGen();stopPoll();}}
 else{inner.innerHTML='<span class="pqa-lbl">本課尚無音訊</span>'+genButtons(st);wireGen();stopPoll();}}
function refresh(){fetch(base+'/status?'+q).then(function(r){return r.json();}).then(render).catch(function(){render(null);});}
refresh();
})();</script>'''

# 「⏭️ 下一課」按鈕：掛在音訊列之後；__TOPIC__ 由後端 json.dumps(topic) 替換。source=none 時不注入。
_NEXT_LESSON_BTN_JS = r'''<div style="max-width:720px;margin:12px auto 0;padding:0 12px;text-align:center">
<button id="pq-next-lesson-btn" type="button" class="pqa-btn" style="width:100%;padding:10px 16px">⏭️ 下一課</button>
</div>
<script>(function(){
var TOPIC=__TOPIC__;
var btn=document.getElementById('pq-next-lesson-btn');
if(btn)btn.addEventListener('click',function(){
 if(window.PQChat&&typeof PQChat.startNextLesson==='function')PQChat.startNextLesson(TOPIC);
});
})();</script>'''


# 小鵲講話小氣泡（暖金色，跟珍珍區別）：載入 3.5 秒跳（每 session 一次），停 8 秒收；點氣泡開 ChatGPT 語音助教、點 × 收。
_PQX_BUBBLE = (
    '<style>.pqx-bubble{top:16px !important;background:#fff8e8;color:#7a5a12;border-color:#f0dca0}'
    '.pqx-bubble::after{background:#fff8e8;border-right-color:#f0dca0;border-top-color:#f0dca0}'
    '.pqx-bubble .pqz-x{color:#c9a94e}</style>'
    '<div id="pqxBubble" class="pqz-bubble pqx-bubble" hidden>想邊聊邊學？來找小鵲 🐦💬 <span class="pqz-x">×</span></div>'
    '<script>(function(){'
    'var b=document.getElementById("pqxBubble");if(!b)return;'
    'var URL=__GPTURL__;'
    'b.addEventListener("click",function(e){'
    'if(e.target&&e.target.className==="pqz-x"){b.hidden=true;e.stopPropagation();return;}'
    'b.hidden=true;window.open(URL,"_blank","noopener");});'
    'try{if(sessionStorage.getItem("pqxSeen"))return;}catch(e){}'
    'setTimeout(function(){b.hidden=false;try{sessionStorage.setItem("pqxSeen","1");}catch(e){}'
    'setTimeout(function(){b.hidden=true;},8000);},3500);'
    '})();</script>'
)

# 珍珍講話小氣泡（阿宏式）：載入 6 秒後跳一次（每 session 一次），停 8 秒收；點氣泡開聊天、點 × 收。
_PQZ_BUBBLE = (
    '<div id="pqzBubble" class="pqz-bubble" hidden>有尋找知識領域或課程內問題，都可以問珍珍💖，答案會附上相關章節連結。 <span class="pqz-x">×</span></div>'
    '<script>(function(){'
    'var b=document.getElementById("pqzBubble");if(!b)return;'
    'b.addEventListener("click",function(e){'
    'if(e.target&&e.target.className==="pqz-x"){b.hidden=true;e.stopPropagation();return;}'
    'b.hidden=true;if(window.PQChat&&PQChat.toggle)PQChat.toggle();});'
    'try{if(sessionStorage.getItem("pqzSeen"))return;}catch(e){}'
    'setTimeout(function(){b.hidden=false;try{sessionStorage.setItem("pqzSeen","1");}catch(e){}'
    'setTimeout(function(){b.hidden=true;},8000);},6000);'
    '})();</script>'
)


@app.get("/audioapi/{topic}/status")
def audio_status(topic: str, lesson: str):
    return JSONResponse(learn_audio.status(topic, lesson))


@app.post("/audioapi/{topic}/generate")
def audio_generate(topic: str, lesson: str, engine: str = "local", force: int = 0):
    return JSONResponse(learn_audio.start_generate(topic, lesson, engine, force=bool(force)))


@app.post("/audioapi/{topic}/delete")
def audio_delete(topic: str, lesson: str):
    return JSONResponse(learn_audio.delete_mp3(topic, lesson))


@app.get("/api/book/toc")
def book_toc(request: Request, topic: str):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    try:
        result = book_context.get_toc(topic)
    except book_context.BookContextError as exc:
        return _json_error(404, str(exc))
    return JSONResponse(result)


@app.get("/api/book/section")
def book_section(request: Request, topic: str, id: str, part: int = 1):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    try:
        result = book_context.get_section(topic, id, part)
    except book_context.BookContextError as exc:
        return _json_error(404, str(exc))
    return JSONResponse(result)


# ── 每日簡報 API（ChatGPT 語音晨會用；來源＝daily_briefing.py 夜間產出）───────

_BRIEFING_DIR = Path(os.environ.get("SHUYUAN_BRIEFING_DIR", "var/briefing"))


@app.get("/api/briefing")
def api_briefing(request: Request, date: str = ""):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    if date:
        if not re.fullmatch(r"\d{8}", date):
            return _json_error(400, "date 格式須為 YYYYMMDD")
        path = _BRIEFING_DIR / f"daily_briefing_{date}.md"
        if not path.exists():
            return _json_error(404, f"{date} 無簡報")
    else:
        candidates = sorted(_BRIEFING_DIR.glob("daily_briefing_*.md"))
        if not candidates:
            return _json_error(404, "無任何簡報")
        path = candidates[-1]
    briefing_date = path.stem.replace("daily_briefing_", "")
    return JSONResponse({
        "date": briefing_date,
        "stale": briefing_date != time.strftime("%Y%m%d"),
        "content": path.read_text(encoding="utf-8"),
    })


# ── 下一課備課 API（薄轉發 → next_lesson.py；未部署時 503）──────────────────

@app.post("/lessonapi/{topic}/next/start")
def lesson_next_start(topic: str, request: Request):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    if not _NEXT_LESSON_AVAILABLE or next_lesson is None:
        return _json_error(503, "備課後端未部署")
    try:
        # 薄轉發：start_job 回傳 dict（含 http_status）；其餘欄位原樣透傳、不加工。
        result = dict(next_lesson.start_job(topic))
        status = result.pop("http_status", 500)
        return JSONResponse(result, status_code=status)
    except Exception as exc:
        ASK_LOG.exception("next/start failed topic=%s", topic)
        return _json_error(500, "internal_error", detail=str(exc))


@app.get("/lessonapi/{topic}/next/status")
def lesson_next_status(topic: str, request: Request):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    if not _NEXT_LESSON_AVAILABLE or next_lesson is None:
        return _json_error(503, "備課後端未部署")
    try:
        # 薄轉發：next_lesson.get_status 回傳合約 JSON + http_status。
        # 進度欄位原樣透傳、不加工、不白名單過濾：
        # state / phase / elapsed_seconds / eta_seconds / progress_message /
        # lesson_url / error（及既有 job_id / questions / result / daily_remaining 等）。
        result = dict(next_lesson.get_status(topic))
        status = result.pop("http_status", 500)
        return JSONResponse(result, status_code=status)
    except Exception as exc:
        ASK_LOG.exception("next/status failed topic=%s", topic)
        return _json_error(500, "internal_error", detail=str(exc))


@app.post("/lessonapi/{topic}/next/answers")
async def lesson_next_answers(topic: str, request: Request):
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    if not _NEXT_LESSON_AVAILABLE or next_lesson is None:
        return _json_error(503, "備課後端未部署")
    try:
        payload = await request.json()
    except Exception:
        return _json_error(400, "invalid json")
    job_id = payload.get("job_id") if isinstance(payload, dict) else None
    if not isinstance(job_id, str) or not job_id:
        return _json_error(400, "job_id required")
    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, list):
        return _json_error(400, "answers required")
    try:
        # 薄轉發：submit_answers 回傳 dict（含 http_status）；其餘欄位原樣透傳、不加工。
        result = dict(next_lesson.submit_answers(topic, job_id, answers))
        status = result.pop("http_status", 500)
        return JSONResponse(result, status_code=status)
    except Exception as exc:
        ASK_LOG.exception("next/answers failed topic=%s job_id=%s", topic, job_id)
        return _json_error(500, "internal_error", detail=str(exc))


@app.post("/lessonapi/{topic}/{lesson}/prep-audiosrc")
def lesson_prep_audiosrc(topic: str, lesson: str, request: Request):
    """book source 課補 audiosrc：第 N 課 ← book/chapters/ 第 N 章（啟發式）。

    僅寫 lessons/{stem}.audiosrc.txt，不觸發音訊生成、不碰個人料／狀態機。
    """
    if not _ask_authorized(request):
        return _json_error(401, "unauthorized")
    d = _safe_topic(topic)
    if d is None:
        return _json_error(404, "topic not found")
    if (
        "/" in lesson
        or "\\" in lesson
        or ".." in lesson
        or not lesson.endswith(".html")
    ):
        return _json_error(400, "invalid lesson")
    lessons_dir = d / "lessons"
    if not lessons_dir.is_dir():
        return _json_error(404, "lessons not found")
    m = re.match(r"^(\d+)", lesson)
    if not m:
        return _json_error(404, "no lesson number")
    n = int(m.group(1))
    if n < 1:
        return _json_error(404, "chapter not found")
    chapters_dir = d / "book" / "chapters"
    if not chapters_dir.is_dir():
        return _json_error(404, "no book chapters")
    chapters = sorted(
        p
        for p in chapters_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".md", ".txt")
    )
    if n > len(chapters):
        return _json_error(404, "chapter not found")
    stem = lesson[: -len(".html")] if lesson.endswith(".html") else lesson
    dest = lessons_dir / f"{stem}.audiosrc.txt"
    if not _path_is_under(dest, lessons_dir):
        return _json_error(400, "invalid lesson")
    # 已有 audiosrc 則不覆蓋（冪等 ok）
    if not dest.is_file():
        src = chapters[n - 1]
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
            dest.write_text(text, encoding="utf-8")
        except OSError as exc:
            ASK_LOG.exception(
                "prep-audiosrc write failed topic=%s lesson=%s", topic, lesson
            )
            return _json_error(500, "write failed", detail=str(exc))
    return JSONResponse({"ok": True})


@app.get("/{topic}/{lesson}")
def lesson_page(topic: str, lesson: str):
    d = _safe_topic(topic)
    if d is None or "/" in lesson or "\\" in lesson or ".." in lesson or not lesson.endswith(".html"):
        return HTMLResponse("<p>找不到課程</p>", status_code=404)
    f = d / "lessons" / lesson
    if not f.is_file():
        return HTMLResponse("<p>找不到課程</p>", status_code=404)
    txt = f.read_text(encoding="utf-8", errors="replace")
    # 手機可讀：缺 viewport 就注入（多數 lesson 是桌面產的 Tufte 風 HTML）
    if "viewport" not in txt:
        txt = re.sub(r"(<head[^>]*>)", r"\1" + _VIEWPORT, txt, count=1, flags=re.I)
    # 加一條回上頁的浮動導航（不動原始檔）
    back = ('<style>rp-nav{position:absolute;top:0;left:0;right:0}body{margin-top:74px}</style>'
            f'<div style="position:fixed;top:calc(var(--rp-nav-h,0px) + 10px);left:10px;z-index:99">'
            f'<a href="/{quote(topic)}/" style="background:#388bfdcc;color:#fff;padding:6px 12px;'
            f'border-radius:8px;text-decoration:none;font-size:13px;font-family:sans-serif">← 返回</a></div>')
    # 問助教：每篇課文右上角浮動小助教頭像（純圖示＋輕飄動畫）
    lesson_stem = lesson[:-len(".html")] if lesson.endswith(".html") else lesson
    pointer = f"家教模式啟動。座標：topic={topic}，目前課={lesson_stem}。請照你的指示：先 getToc 列本主題教材目錄，抓與目前課相關章節原文後，用一問一答帶我讀，可跨章。"
    # 一書一對話：有種子對話的書直連該對話（帶全書膠囊上下文接續聊）；沒有則走原 Custom GPT 入口
    tutor_url = _xiaoque_seeded_url(topic) or (ASK_GPT_URL + "?q=" + quote(pointer))
    back += (
        '<style>'
        '@keyframes pq-tutor-float{0%,100%{transform:translateY(0)}50%{transform:translateY(-5px)}}'
        '.pq-tutor{position:fixed;top:calc(var(--rp-nav-h,0px) + 12px);right:12px;z-index:99;display:block;'
        'animation:pq-tutor-float 3s ease-in-out infinite}'
        '.pq-tutor img{width:46px;height:46px;border-radius:50%;display:block;'
        'border:2px solid #ffcf4d99;box-shadow:0 4px 14px rgba(0,0,0,.45);'
        'transition:transform 160ms cubic-bezier(0.23,1,0.32,1)}'
        '.pq-tutor:active img{transform:scale(0.94)}'
        '@media (hover:hover) and (pointer:fine){.pq-tutor:hover img{transform:scale(1.12)}}'
        '@media (prefers-reduced-motion:reduce){.pq-tutor{animation:none}}'
        # 珍珍講話小氣泡（阿宏式，粉紅版，尾巴指向珍珍頭像）
        '.pqz-bubble{position:fixed;top:calc(var(--rp-nav-h,0px) + 74px);right:66px;z-index:99;max-width:210px;'
        'background:#fff0f6;color:#8a2b57;border:1px solid #f3c6dc;border-radius:14px;'
        'padding:8px 12px;font-size:13px;font-family:sans-serif;line-height:1.5;'
        'box-shadow:0 6px 18px rgba(0,0,0,.28);cursor:pointer;animation:pqzpop .4s ease}'
        '.pqz-bubble::after{content:"";position:absolute;right:-6px;top:14px;width:12px;height:12px;'
        'background:#fff0f6;border-right:1px solid #f3c6dc;border-top:1px solid #f3c6dc;transform:rotate(45deg)}'
        '.pqz-bubble .pqz-x{margin-left:6px;color:#c98db0;font-weight:700}'
        '@keyframes pqzpop{from{opacity:0;transform:translateX(8px)}to{opacity:1;transform:none}}'
        '@media (prefers-reduced-motion:reduce){.pqz-bubble{animation:none}}'
        '</style>'
        f'<a class="pq-tutor" href="{tutor_url}" target="_blank" rel="noopener" '
        f'aria-label="問小鵲（ChatGPT 語音助教）" title="問小鵲（ChatGPT 語音助教）">'
        f'<img src="/tutor-avatar.png" alt="小鵲"></a>'
        # 第二位：站內 AI 問答（/ask，打字版）——動畫錯拍不同步
        '<a class="pq-tutor" href="javascript:void(0)" onclick="PQChat.toggle()" aria-label="問珍珍（站內 AI 問答）" title="問珍珍（站內 AI 問答）" '
        'style="top:calc(var(--rp-nav-h,0px) + 70px);animation-delay:-1.5s">'
        '<img src="/ask-avatar.png" alt="AI 問答" style="border-color:#e8a2c855"></a>'
        + _PQZ_BUBBLE)
    back += _PQX_BUBBLE.replace("__GPTURL__", json.dumps(tutor_url))
    # 底部互動音訊控制列（產/刪 MP3，前端輪詢 /audioapi/*）——所有 .html 課都掛（不再限數字檔名）
    bar = _AUDIO_BAR_JS.replace("__TOPIC__", json.dumps(topic)).replace("__LESSON__", json.dumps(lesson))
    back += _AUDIO_BAR_CSS + bar
    # 「⏭️ 下一課」：僅 source != none 的主題注入（唯讀呼叫 book_context.get_toc）
    next_source = "none"
    try:
        next_source = book_context.get_toc(topic).get("source") or "none"
    except book_context.BookContextError:
        next_source = "none"
    # 給 chat-widget 斷線續看：初始化時用 PQ_TOPIC 查 /next/status
    back += f"<script>window.PQ_TOPIC={json.dumps(topic)};</script>"
    back += _chat_widget_assets()
    back = _rp_nav("light", lock=True) + back
    m = re.search(r"<body[^>]*>", txt, flags=re.I)
    if m:
        txt = txt[:m.end()] + back + txt[m.end():]
    else:
        txt = back + txt
    if next_source != "none":
        # 「下一課」放內文結尾（讀到最後才按），插 </body> 前；音訊列是 fixed 不受影響。
        tail = _NEXT_LESSON_BTN_JS.replace("__TOPIC__", json.dumps(topic))
        m_end = re.search(r"</body>", txt, flags=re.I)
        if m_end:
            txt = txt[:m_end.start()] + tail + txt[m_end.start():]
        else:
            txt = txt + tail
    return HTMLResponse(txt)
