"""learn_site 互動音訊層 — 每篇課文底部可「產生 / 刪除」MP3，與本機資料夾互動。

兩引擎：
  B｜local  ＝ 微軟 Edge 線上語音（zh-TW-HsiaoChenNeural）直接出 mp3；
              連不上才退回 Windows SAPI 離線語音（Hanhan zh-TW）→ WAV → ffmpeg → mp3。
              這條會把課文文字送到微軟伺服器。任何課文都能產（抽課文書精華朗讀）。
  A｜notebooklm ＝ NotebookLM podcast（雲、5–10 分鐘、耐聽）。
              只餵書原文（隱私閘）：需 lessons/NNNN-*.audiosrc.txt，或已記錄的 notebook。

狀態機（單進程 uvicorn，記憶體即可）：none / generating / ready / error。
mp3 命名 = 課文檔名同名（X.html → X.mp3），沿用既有「同編號前綴掛播放列」慣例。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from bs4 import BeautifulSoup

LEARNING = Path(os.environ.get("SHUYUAN_ROOT", "learning"))
NLM_SERVICE = Path(os.environ.get("NLM_SERVICE_PATH", "scripts/nlm_service.py"))

# 本機離線 zh-TW 語音（本機 GetInstalledVoices 實測有 Hanhan；缺就退回預設）
_SAPI_VOICE = "Microsoft Hanhan Desktop"
# 快速版首選：微軟 Edge 線上語音；失敗才退回上面的 SAPI
_EDGE_VOICE = "zh-TW-HsiaoChenNeural"
_EDGE_TIMEOUT = 600

_ENGINES = ("local", "notebooklm", "kelly33")
_KELLY_SSH_KEY = os.environ.get("KELLY_SSH_KEY", "")
_KELLY_SSH_USER = os.environ.get("KELLY_SSH_USER", "")
_KELLY_SSH_HOST = os.environ.get("KELLY_SSH_HOST", "")
_KELLY_HOST = (
    _KELLY_SSH_USER + "@" + _KELLY_SSH_HOST
    if _KELLY_SSH_USER and _KELLY_SSH_HOST else ""
)
_KELLY_REMOTE_DIR = os.environ.get("KELLY_REMOTE_DIR", "shuyuan_tts")
_KELLY_POLL_INTERVAL = 60.0
_KELLY_TIMEOUT_SECONDS = 4 * 3600

_JOBS: dict[tuple[str, str], dict] = {}
_KELLY_LAST_CHECK: dict[tuple[str, str], float] = {}
_LOCK = threading.Lock()


# ------------------------------------------------------------------ 路徑工具
def _safe(part: str) -> bool:
    return not ("/" in part or "\\" in part or ".." in part)


def _lessons_dir(topic: str) -> Path | None:
    if not _safe(topic):
        return None
    d = LEARNING / topic / "lessons"
    return d if d.is_dir() else None


def _valid(lesson: str) -> bool:
    """任何 .html 課都可掛音訊（不再要求 4 位數字前綴——lsdyna 等非數字檔名也吃得到）。"""
    return _safe(lesson) and lesson.endswith(".html")


def _base(lesson: str) -> str:
    return lesson[:-5]  # X.html -> X


def find_mp3(topic: str, lesson: str) -> Path | None:
    d = _lessons_dir(topic)
    if not d or not _valid(lesson):
        return None
    exact = d / (_base(lesson) + ".mp3")   # 主慣例：mp3 與課文同名
    if exact.exists():
        return exact
    pre = lesson[:4]                        # 相容舊慣例：同 4 位數字前綴的 NNNN-*.mp3
    if pre.isdigit():
        hits = sorted(d.glob(f"{pre}-*.mp3"))
        if hits:
            return hits[0]
    return None


def _audiosrc(topic: str, lesson: str) -> Path | None:
    d = _lessons_dir(topic)
    if not d or not _valid(lesson):
        return None
    exact = d / (_base(lesson) + ".audiosrc.txt")
    if exact.exists():
        return exact
    pre = lesson[:4]
    if pre.isdigit():
        hits = sorted(d.glob(f"{pre}-*.audiosrc.txt"))
        if hits:
            return hits[0]
    return None


def _sidecar(topic: str, lesson: str) -> Path | None:
    d = _lessons_dir(topic)
    if not d or not _valid(lesson):
        return None
    return d / (_base(lesson) + ".audio.json")


def _load_sidecar(topic: str, lesson: str) -> dict:
    sc = _sidecar(topic, lesson)
    if not sc or not sc.exists():
        return {}
    try:
        data = json.loads(sc.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_sidecar_merge(topic: str, lesson: str, updates: dict) -> None:
    sc = _sidecar(topic, lesson)
    if not sc:
        return
    data = _load_sidecar(topic, lesson)
    data.update(updates)
    sc.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _sidecar_remove_keys(topic: str, lesson: str, keys) -> None:
    sc = _sidecar(topic, lesson)
    if not sc or not sc.exists():
        return
    data = _load_sidecar(topic, lesson)
    for key in keys:
        data.pop(key, None)
    sc.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _out_mp3(topic: str, lesson: str) -> Path:
    d = _lessons_dir(topic)
    return d / (lesson[:-5] + ".mp3")  # X.html -> X.mp3


def _notebooklm_available(topic: str, lesson: str) -> bool:
    sc = _sidecar(topic, lesson)
    return bool(_audiosrc(topic, lesson)) or bool(sc and sc.exists())


def _managed(topic: str, lesson: str) -> bool:
    mp3 = find_mp3(topic, lesson)
    return not mp3 or mp3.name == _base(lesson) + ".mp3"


def _engine_of(topic: str, lesson: str) -> str | None:
    with _LOCK:
        job = _JOBS.get((topic, lesson))
        engine = job.get("engine") if job else None
    if engine in _ENGINES:
        return engine
    engine = _load_sidecar(topic, lesson).get("engine")
    return engine if engine in _ENGINES else None


def _response(
    topic: str,
    lesson: str,
    state: str,
    *,
    engine: str | None = None,
    needs_force: bool = False,
    error: str | None = None,
) -> dict:
    mp3 = find_mp3(topic, lesson)
    return {
        "state": state,
        "engine": engine if engine in _ENGINES else None,
        "url": f"/{quote(topic)}/audio/{quote(mp3.name)}" if mp3 else None,
        "managed": _managed(topic, lesson),
        "notebooklm_available": _notebooklm_available(topic, lesson),
        "needs_force": bool(needs_force),
        "error": ((error or "音訊處理失敗")[:400] if state == "error" else None),
    }


# ------------------------------------------------------------------ 狀態
def status(topic: str, lesson: str) -> dict:
    if not _lessons_dir(topic) or not _valid(lesson):
        return _response(
            topic,
            lesson,
            "error",
            error="主題或課文無效",
        )
    mp3 = find_mp3(topic, lesson)
    with _LOCK:
        job = dict(_JOBS.get((topic, lesson), {}))
    if job.get("state") == "generating" and job.get("engine") != "kelly33":
        return _response(topic, lesson, "generating", engine=job.get("engine"))
    # 強制重產失敗時保留舊 MP3 與 URL，但狀態仍需呈現本次失敗。
    if job.get("state") == "error":
        return _response(
            topic,
            lesson,
            "error",
            engine=job.get("engine"),
            error=job.get("error"),
        )
    sc = _load_sidecar(topic, lesson)
    if sc.get("kelly_id") and _kelly_pending(mp3, sc):
        return _poll_kelly33_status(topic, lesson, mp3, sc)
    if job.get("state") == "generating" and job.get("engine") == "kelly33":
        return _response(topic, lesson, "generating", engine="kelly33")
    if mp3:
        return _response(topic, lesson, "ready", engine=_engine_of(topic, lesson))
    return _response(topic, lesson, "none")


# ------------------------------------------------------------------ B｜本機 SAPI
def _extract_teaching_text(topic: str, lesson: str) -> str:
    """抽課文「書精華」朗讀文稿：去掉助教/導航/個人對照(.side)/答案回放/行動卡。
    B 全離線且與課文頁同一道 Cloudflare Access，殘留個人字句不跨信任邊界；
    去除只為朗讀品質（別把「你答 60+50」唸進音訊）。"""
    d = _lessons_dir(topic)
    html = (d / lesson).read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    for sel in soup.select(".side, .action, .foot, .next, .pq-tutor, .qid, .row.you, .row.gap"):
        sel.decompose()
    text = soup.get_text("\n")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # 去連續重複（表格數字容易重覆）
    out: list[str] = []
    for ln in lines:
        if not out or out[-1] != ln:
            out.append(ln)
    return "\n".join(out)


def _edge_tts_mp3(text: str, dest: Path) -> None:
    """用 Edge 線上語音直接寫 mp3 到 dest；失敗丟例外（呼叫端退回 SAPI）。"""
    import asyncio
    import edge_tts

    async def _run() -> None:
        await edge_tts.Communicate(text, _EDGE_VOICE).save(str(dest))

    asyncio.run(asyncio.wait_for(_run(), _EDGE_TIMEOUT))
    if not dest.exists() or dest.stat().st_size < 1000:
        raise RuntimeError("Edge 語音沒產出 mp3")


def _gen_local(topic: str, lesson: str) -> Path:
    text = _extract_teaching_text(topic, lesson)
    if len(text) < 20:
        raise RuntimeError("抽不到可朗讀的課文內容")
    out = _out_mp3(topic, lesson)
    temporary = Path(str(out) + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        _edge_tts_mp3(text, temporary)
        os.replace(temporary, out)
        return out
    except Exception:
        temporary.unlink(missing_ok=True)  # 連不上微軟就退回下面的本機 SAPI
    # 用 ASCII 暫存路徑跑 SAPI（避免中文檔名在 PowerShell -Command 被 codepage 弄壞）
    workdir = Path(tempfile.mkdtemp(prefix="learnaudio_"))
    txt, wav = workdir / "in.txt", workdir / "out.wav"
    out = _out_mp3(topic, lesson)
    temporary = Path(str(out) + ".tmp")
    temporary.unlink(missing_ok=True)
    txt.write_text(text, encoding="utf-8")
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"try{{$s.SelectVoice('{_SAPI_VOICE}')}}catch{{}};"
        "$s.Rate=0;"
        f"$s.SetOutputToWaveFile('{wav}');"
        f"$t=[System.IO.File]::ReadAllText('{txt}',[System.Text.Encoding]::UTF8);"
        "$s.Speak($t);$s.Dispose()"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       check=True, timeout=900, capture_output=True)
        if not wav.exists() or wav.stat().st_size < 1000:
            raise RuntimeError("SAPI 沒產出 WAV")
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", str(wav), "-codec:a", "libmp3lame",
             "-b:a", "96k", "-f", "mp3", str(temporary)],
            timeout=600,
            capture_output=True,
            text=True,
        )
        if (r.returncode != 0 or not temporary.exists()
                or temporary.stat().st_size < 1000):
            raise RuntimeError(f"ffmpeg 轉檔失敗：{r.stderr[-300:]}")
        os.replace(temporary, out)
        return out
    finally:
        temporary.unlink(missing_ok=True)
        for f in (txt, wav):
            f.unlink(missing_ok=True)
        try:
            workdir.rmdir()
        except OSError:
            pass


# ------------------------------------------------------------------ A｜NotebookLM
def _notebook_id(topic: str, lesson: str) -> str:
    """拿 notebook id：先讀 sidecar；沒有就用 audiosrc 建一本並倒書原文，存回 sidecar。"""
    nb = _load_sidecar(topic, lesson).get("notebook")
    if nb:
        return nb
    src = _audiosrc(topic, lesson)
    if not src:
        raise RuntimeError("此課未設定 NotebookLM 音訊來源（缺 .audiosrc.txt）")
    # v2 明示契約（ADR-0031）：--source-text＝整份書稿檔一個來源；--max-minutes 讓
    # 服務自我了斷並回滾，subprocess timeout 只當最後保險（設在服務預算之上）。
    r = subprocess.run(["python", str(NLM_SERVICE), "ingest",
                        "--create", f"學習站音訊·{topic}·{lesson[:4]}",
                        "--source-text", str(src), "--max-minutes", "15"],
                       capture_output=True, text=True, timeout=1200)
    # ingest 完再撈最新 notebook id（nlm_service 不回 id，直接問 CLI）
    lst = subprocess.run(["notebooklm", "list", "--json"], capture_output=True, text=True, timeout=90)
    nb = None
    try:
        data = json.loads(lst.stdout)
        rows = data if isinstance(data, list) else data.get("notebooks", [])
        for row in rows:
            title = str(row.get("title", ""))
            if title.startswith(f"學習站音訊·{topic}·{lesson[:4]}"):
                nb = row.get("id")
                break
    except (json.JSONDecodeError, AttributeError):
        pass
    if not nb:
        raise RuntimeError(f"建 notebook 後撈不到 id（ingest out: {r.stdout[-200:]}）")
    _save_sidecar_merge(topic, lesson, {"notebook": nb, "source": src.name})
    return nb


def _gen_notebooklm(topic: str, lesson: str) -> Path:
    nb = _notebook_id(topic, lesson)
    out = _out_mp3(topic, lesson)
    temporary = Path(str(out) + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        r = subprocess.run(
            ["python", str(NLM_SERVICE), "audio",
             "--notebook", nb, "--out", str(temporary), "--language", "zh_Hant"],
            capture_output=True,
            text=True,
            timeout=1500,
        )
        if not temporary.exists() or temporary.stat().st_size < 50_000:
            raise RuntimeError(
                f"NotebookLM 音訊未落地：{(r.stdout + r.stderr)[-300:]}"
            )
        os.replace(temporary, out)
        return out
    finally:
        temporary.unlink(missing_ok=True)


def _kelly_pending(mp3: Path | None, sc: dict) -> bool:
    if not sc.get("kelly_id"):
        return False
    if not mp3 or not mp3.exists():
        return True
    try:
        submitted_at = float(sc.get("kelly_submitted_at") or 0)
    except (TypeError, ValueError):
        return True
    return mp3.stat().st_mtime < submitted_at


def _kelly_id(topic: str, lesson: str) -> str:
    safe_topic = re.sub(r"[^a-z0-9_-]", "-", topic.lower())
    digest = hashlib.sha1(lesson.encode("utf-8")).hexdigest()[:10]
    return f"{safe_topic}__{digest}"


def _kelly_ssh(ps_command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "ssh",
            "-i", _KELLY_SSH_KEY,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
            _KELLY_HOST,
            ps_command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _kelly_scp(src: str, dst: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "scp",
            "-i", _KELLY_SSH_KEY,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
            src,
            dst,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _extract_kelly_text(topic: str, lesson: str) -> str:
    """抽 kelly3.3 朗讀文稿：保留 .life 與 .action，表格列併成逗號句，去掉互動/導航元件。"""
    d = _lessons_dir(topic)
    if not d or not _valid(lesson):
        raise RuntimeError("主題或課文無效")
    html = (d / lesson).read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "figure", "svg", "nav", "title", "head"]):
        tag.decompose()
    # 行內標籤拆掉外殼，免得粗體字被 get_text("\n") 切成單獨一行（句號孤零零掛下一行）
    for tag in soup(["b", "strong", "i", "em", "span", "a", "code"]):
        tag.unwrap()
    soup.smooth()
    for sel in soup.select(".qid, #pqa-bar, .mut"):
        sel.decompose()
    for tr in soup.find_all("tr"):
        # 整列都是欄位名稱＝表頭，念出來只會變成「題，你答，書怎麼說，判」
        if not tr.find("td"):
            tr.decompose()
            continue
        cells = [
            " ".join(cell.get_text(" ", strip=True).split())
            for cell in tr.find_all(["th", "td"])
        ]
        cells = [c for c in cells if c]
        if cells:
            sentence = "，".join(cells) + "。"
            tr.replace_with(soup.new_string("\n" + sentence + "\n"))
        else:
            tr.decompose()
    text = soup.get_text("\n")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    out: list[str] = []
    for ln in lines:
        # 標題、小標沒有句尾標點，語音主機會跟下一行連著念（「薄帶書上說」），補句號讓它停
        if not re.search(r"[。！？；：…!?;:.][」』）)]*$", ln):
            ln += "。"
        if not out or out[-1] != ln:
            out.append(ln)
    result = _normalize_kelly_speech("\n".join(out))
    if len(result) < 20:
        raise RuntimeError("抽不到可朗讀的課文內容")
    return result


def _zh_num(n: int) -> str:
    """1～31 轉中文數字（日期用）。"""
    d = "零一二三四五六七八九"
    if n < 10:
        return d[n]
    tens, ones = divmod(n, 10)
    return ("" if tens == 1 else d[tens]) + "十" + (d[ones] if ones else "")


def _normalize_kelly_speech(text: str) -> str:
    """念稿前先把本地語音主機會念錯的寫法改成中文：
    12-02 被念成「十二到零二」、1.3.1 被斷句器切成「第一。三點一」、卡號逐字念。"""
    # 卡號整個拿掉（換成「工作卡」會念成「修卡工作卡」）
    text = re.sub(r" ?(?<![\d.\-])t_[0-9a-f]{6,}(?![0-9a-z]) ?", "", text)
    # 日期直接寫中文數字：寫阿拉伯數字「12月2日」會被念成「十二月兩日」
    text = re.sub(
        r"(?<![\d\-])(1[0-2]|0?[1-9])-(0[1-9]|[12]\d|3[01])(?![\d\-])",
        lambda m: f"{_zh_num(int(m.group(1)))}月{_zh_num(int(m.group(2)))}日",
        text,
    )
    text = re.sub(r"\d+(?:\.\d+){2,}", lambda m: m.group(0).replace(".", "點"), text)
    return text


def _submit_kelly33(topic: str, lesson: str, force: bool = False) -> None:
    text = _extract_kelly_text(topic, lesson)
    kid = _kelly_id(topic, lesson)
    submitted_at = time.time()
    _save_sidecar_merge(
        topic,
        lesson,
        {
            "engine": "kelly33",
            "kelly_id": kid,
            "kelly_submitted_at": submitted_at,
        },
    )
    workdir = Path(tempfile.mkdtemp(prefix="kelly33_"))
    md_path = workdir / f"{kid}.md"
    req_path = workdir / f"{kid}.req"
    try:
        if force:
            del_cmd = (
                "Remove-Item -Force -ErrorAction SilentlyContinue "
                f"'{_KELLY_REMOTE_DIR}/{kid}.done','{_KELLY_REMOTE_DIR}/{kid}_k33.mp3'"
            )
            r_del = _kelly_ssh(del_cmd)
            if r_del.returncode != 0:
                raise RuntimeError(f"遠端清除舊檔失敗：{(r_del.stderr or r_del.stdout)[-200:]}")
        md_path.write_text(text, encoding="utf-8")
        req_payload = json.dumps(
            {
                "topic": topic,
                "lesson": lesson,
                "submitted_at": datetime.now().astimezone().isoformat(),
            },
            ensure_ascii=False,
        )
        req_path.write_text(req_payload, encoding="utf-8")
        r_md = _kelly_scp(str(md_path), f"{_KELLY_HOST}:{_KELLY_REMOTE_DIR}/sources/{kid}.md")
        if r_md.returncode != 0:
            raise RuntimeError(f"上傳文字稿失敗：{(r_md.stderr or r_md.stdout)[-200:]}")
        r_req = _kelly_scp(str(req_path), f"{_KELLY_HOST}:{_KELLY_REMOTE_DIR}/{kid}.req")
        if r_req.returncode != 0:
            raise RuntimeError(f"上傳工作請求失敗：{(r_req.stderr or r_req.stdout)[-200:]}")
        _KELLY_LAST_CHECK[(topic, lesson)] = time.time()
    except Exception:
        _sidecar_remove_keys(topic, lesson, ("kelly_id", "kelly_submitted_at"))
        raise
    finally:
        for f in (md_path, req_path):
            f.unlink(missing_ok=True)
        try:
            workdir.rmdir()
        except OSError:
            pass


def _poll_kelly33_status(topic: str, lesson: str, mp3: Path | None, sc: dict) -> dict:
    kid = str(sc["kelly_id"])
    try:
        submitted_at = float(sc.get("kelly_submitted_at") or 0)
    except (TypeError, ValueError):
        submitted_at = 0.0
    now = time.time()
    last = _KELLY_LAST_CHECK.get((topic, lesson), 0.0)
    if now - last >= _KELLY_POLL_INTERVAL:
        _KELLY_LAST_CHECK[(topic, lesson)] = now
        ps = (
            f"$d='{_KELLY_REMOTE_DIR}/{kid}.done';"
            f"$m='{_KELLY_REMOTE_DIR}/{kid}_k33.mp3';"
            "if(Test-Path $d){Write-Output (Get-Content -Raw -Encoding UTF8 $d);"
            "if(Test-Path $m){Write-Output ('__SIZE__='+(Get-Item $m).Length)}}"
        )
        try:
            res = _kelly_ssh(ps)
        except (subprocess.SubprocessError, OSError):
            res = None
        if res and res.returncode == 0 and res.stdout.strip():
            remote_size: int | None = None
            done_lines: list[str] = []
            for ln in res.stdout.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith("__SIZE__="):
                    try:
                        remote_size = int(s.split("=", 1)[1])
                    except ValueError:
                        remote_size = None
                else:
                    done_lines.append(s)
            if done_lines:
                first = done_lines[0]
                if first == "rc=0" or first.startswith("rc=0 "):
                    out = _out_mp3(topic, lesson)
                    temporary = Path(str(out) + ".tmp")
                    temporary.unlink(missing_ok=True)
                    try:
                        r_get = _kelly_scp(
                            f"{_KELLY_HOST}:{_KELLY_REMOTE_DIR}/{kid}_k33.mp3",
                            str(temporary),
                        )
                        if (
                            r_get.returncode != 0
                            or not temporary.exists()
                            or temporary.stat().st_size <= 10_240
                            or remote_size is None
                            or temporary.stat().st_size != remote_size
                        ):
                            raise RuntimeError("拉回 kelly3.3 音訊失敗或檔案大小不符")
                        os.replace(temporary, out)
                    except Exception as exc:
                        temporary.unlink(missing_ok=True)
                        err = str(exc)
                        _sidecar_remove_keys(topic, lesson, ("kelly_id", "kelly_submitted_at"))
                        _KELLY_LAST_CHECK.pop((topic, lesson), None)
                        with _LOCK:
                            _JOBS[(topic, lesson)] = {
                                "state": "error",
                                "engine": "kelly33",
                                "error": err,
                                "ts": now,
                            }
                        return _response(topic, lesson, "error", engine="kelly33", error=err)
                    try:
                        _kelly_ssh(
                            "Remove-Item -Force -ErrorAction SilentlyContinue "
                            f"'{_KELLY_REMOTE_DIR}/{kid}.req','{_KELLY_REMOTE_DIR}/sources/{kid}.md'"
                        )
                    except (subprocess.SubprocessError, OSError):
                        pass
                    _save_sidecar_merge(
                        topic,
                        lesson,
                        {
                            "engine": "kelly33",
                            "mp3": out.name,
                            "generated_at": datetime.now().astimezone().isoformat(),
                        },
                    )
                    _sidecar_remove_keys(topic, lesson, ("kelly_id", "kelly_submitted_at"))
                    _KELLY_LAST_CHECK.pop((topic, lesson), None)
                    with _LOCK:
                        _JOBS[(topic, lesson)] = {"state": "ready", "engine": "kelly33", "ts": now}
                    return _response(topic, lesson, "ready", engine="kelly33")
                else:
                    m = re.match(r"^rc=\d+\s*(.*)$", first)
                    reason = (m.group(1).strip() if m else first) or "本地語音主機朗讀產生失敗"
                    _sidecar_remove_keys(topic, lesson, ("kelly_id", "kelly_submitted_at"))
                    _KELLY_LAST_CHECK.pop((topic, lesson), None)
                    with _LOCK:
                        _JOBS[(topic, lesson)] = {
                            "state": "error",
                            "engine": "kelly33",
                            "error": reason,
                            "ts": now,
                        }
                    return _response(topic, lesson, "error", engine="kelly33", error=reason)

    if submitted_at and (now - submitted_at) > _KELLY_TIMEOUT_SECONDS:
        msg = "本地語音主機 4 小時內沒念完"
        _sidecar_remove_keys(topic, lesson, ("kelly_id", "kelly_submitted_at"))
        _KELLY_LAST_CHECK.pop((topic, lesson), None)
        with _LOCK:
            _JOBS[(topic, lesson)] = {
                "state": "error",
                "engine": "kelly33",
                "error": msg,
                "ts": now,
            }
        return _response(topic, lesson, "error", engine="kelly33", error=msg)

    return _response(topic, lesson, "generating", engine="kelly33")


# ------------------------------------------------------------------ 排程 / 刪除
def _run(topic: str, lesson: str, engine: str, force: bool = False) -> None:
    try:
        if engine == "local":
            _gen_local(topic, lesson)
        elif engine == "notebooklm":
            _gen_notebooklm(topic, lesson)
        elif engine == "kelly33":
            _submit_kelly33(topic, lesson, force=force)
            return
        else:
            raise RuntimeError(f"未知引擎 {engine}")
        _save_sidecar_merge(
            topic,
            lesson,
            {
                "engine": engine,
                "mp3": _out_mp3(topic, lesson).name,
                "generated_at": datetime.now().astimezone().isoformat(),
            },
        )
        with _LOCK:
            _JOBS[(topic, lesson)] = {"state": "ready", "engine": engine, "ts": time.time()}
    except Exception as exc:  # noqa: BLE001 — 回報給前端，別讓 thread 靜默死
        Path(str(_out_mp3(topic, lesson)) + ".tmp").unlink(missing_ok=True)
        with _LOCK:
            _JOBS[(topic, lesson)] = {"state": "error", "engine": engine,
                                      "error": f"{type(exc).__name__}: {exc}", "ts": time.time()}


def start_generate(
    topic: str,
    lesson: str,
    engine: str,
    force: bool = False,
) -> dict:
    if not _lessons_dir(topic) or not _valid(lesson):
        return _response(topic, lesson, "error", error="主題或課文無效")
    if engine not in _ENGINES:
        return _response(topic, lesson, "error", error="音訊引擎無效")

    state: str
    response_engine: str | None = None
    needs_force = False
    error: str | None = None
    should_start = False
    with _LOCK:
        job = _JOBS.get((topic, lesson))
        if job and job.get("state") == "generating":
            state = "generating"
            response_engine = job.get("engine")
        else:
            mp3 = find_mp3(topic, lesson)
            managed = not mp3 or mp3.name == _base(lesson) + ".mp3"
            if not managed:
                state = "error"
                error = "外部倒入音訊，不由產生器管理"
            else:
                sc = _load_sidecar(topic, lesson)
                if sc.get("kelly_id") and _kelly_pending(mp3, sc) and not force:
                    state = "generating"
                    response_engine = "kelly33"
                else:
                    recorded_engine = job.get("engine") if job else None
                    if recorded_engine not in _ENGINES:
                        recorded_engine = sc.get("engine")
                    if recorded_engine not in _ENGINES:
                        recorded_engine = None

                    if mp3 and not force:
                        state = "ready"
                        response_engine = recorded_engine
                        needs_force = recorded_engine != engine
                    else:
                        state = "generating"
                        response_engine = engine
                        _JOBS[(topic, lesson)] = {
                            "state": "generating",
                            "engine": engine,
                            "ts": time.time(),
                        }
                        should_start = True

    if should_start:
        threading.Thread(
            target=_run,
            args=(topic, lesson, engine, force),
            daemon=True,
        ).start()
    return _response(
        topic,
        lesson,
        state,
        engine=response_engine,
        needs_force=needs_force,
        error=error,
    )


def delete_mp3(topic: str, lesson: str) -> dict:
    if not _lessons_dir(topic) or not _valid(lesson):
        return _response(topic, lesson, "error", error="主題或課文無效")

    state: str
    engine: str | None = None
    error: str | None = None
    with _LOCK:
        job = _JOBS.get((topic, lesson))
        if job and job.get("state") == "generating":
            state = "generating"
            engine = job.get("engine")
        else:
            mp3 = find_mp3(topic, lesson)
            managed = not mp3 or mp3.name == _base(lesson) + ".mp3"
            if not managed:
                state = "error"
                error = "外部倒入音訊，不由產生器管理，拒絕刪除"
            else:
                if mp3:
                    mp3.unlink(missing_ok=True)
                _sidecar_remove_keys(
                    topic,
                    lesson,
                    ("engine", "mp3", "generated_at", "kelly_id", "kelly_submitted_at"),
                )
                _KELLY_LAST_CHECK.pop((topic, lesson), None)
                _JOBS.pop((topic, lesson), None)
                state = "none"
    return _response(topic, lesson, state, engine=engine, error=error)
