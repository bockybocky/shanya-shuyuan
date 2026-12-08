"""「下一課」後端 job 狀態機（不含 HTTP route）。

固定入口：``start_job(topic: str) -> dict``、``get_status(topic: str) -> dict``、
``submit_answers(topic: str, job_id: str, answers: list[dict]) -> dict``。
每個回傳 dict 都包含 ``http_status``；server.py 可取出它作 HTTP status code，
其餘欄位直接轉發。start_job 在背景階段 A 啟動後回 ``generating``。
"""
from __future__ import annotations

# NOTE：spec 稱 book_context.resolve_source，實際使用 get_toc 的 source 欄位。

import json
import logging
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from book_context import get_toc

LEARNING = Path(os.environ.get("SHUYUAN_ROOT", "learning"))
NEXT_LESSON_JOBS = Path(os.environ.get("SHUYUAN_JOBS", "var/next_lesson_jobs"))
NEXT_LESSON_ENV = Path(os.environ.get("SHUYUAN_ENV_FILE", "learn_site/.env"))
DISCORD_NOTIFY_SCRIPT = Path(os.environ.get("SHUYUAN_NOTIFY_SCRIPT", "learn_site/notify.py"))
LESSON_PUBLIC_BASE = os.environ.get("LEARN_SITE_PUBLIC_BASE", "https://learn.example.com")
PHASE_A_TIMEOUT = 420  # 出題是使用者現場等的互動步驟；sonnet 實測 1-2 分，留變異餘裕
PHASE_B_TIMEOUT = 1500
PHASE_B_STALL_SECONDS = 20 * 60  # phaseB.log mtime 停滯逾 20 分 → 產課逾時
DEFAULT_DAILY_CAP = 8
DEFAULT_ETA_SECONDS = {"A": 90, "B": 300}
STATS_ROLLING_N = 20
PROGRESS_MSG = {
    "A": "出題中",
    "awaiting": "等你作答",
    "B": "Opus 寫課中",
    "done": "完成",
}

_IN_FLIGHT = {"questions_pending", "generating"}
_TERMINAL = {"done", "error"}
_LOCK = threading.RLock()  # RLock：get_status 內可能再呼叫 _fail_job／_update_job
_CURRENT_JOB_ID: str | None = None
_RECOVERED_ROOTS: set[str] = set()
_LOG = logging.getLogger("learn.next_lesson")
# job_id → 自己 spawn 的子進程（看門狗只殺這棵樹，禁全域殺）
_JOB_PROCS: dict[str, subprocess.Popen] = {}


def _safe(part: str) -> bool:
    return bool(part) and not ("/" in part or "\\" in part or ".." in part)


def _topic_dir(topic: str) -> Path:
    if not _safe(topic):
        raise ValueError("主題名稱含有不安全的路徑字元")
    return (LEARNING / topic).resolve()


def _job_dir(job_id: str) -> Path:
    if not _safe(job_id):
        raise ValueError("job_id 含有不安全的路徑字元")
    return (NEXT_LESSON_JOBS / job_id).resolve()


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 必須是 JSON 物件")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _job_path(job_id: str) -> Path:
    return _job_dir(job_id) / "job.json"


def _load_job(job_id: str) -> dict[str, Any]:
    return _read_json(_job_path(job_id))


def _today_key() -> str:
    return date.today().isoformat()


def _daily_cap() -> int:
    raw = os.environ.get("NEXT_LESSON_DAILY_CAP")
    if raw is None and NEXT_LESSON_ENV.is_file():
        try:
            for line in NEXT_LESSON_ENV.read_text(encoding="utf-8").splitlines():
                if line.startswith("NEXT_LESSON_DAILY_CAP="):
                    raw = line.split("=", 1)[1].strip()
                    break
        except OSError:
            pass
    try:
        return max(0, int(raw)) if raw is not None else DEFAULT_DAILY_CAP
    except ValueError:
        _LOG.warning("NEXT_LESSON_DAILY_CAP 不是整數，改用預設值 8")
        return DEFAULT_DAILY_CAP


def _daily_count_path() -> Path:
    return NEXT_LESSON_JOBS / "daily_count.json"


def _daily_counts() -> dict[str, int]:
    path = _daily_count_path()
    if not path.is_file():
        return {}
    try:
        raw = _read_json(path)
    except (OSError, json.JSONDecodeError, ValueError):
        _LOG.warning("無法讀取 daily_count.json，視為尚未使用額度")
        return {}
    return {
        key: max(0, value)
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool)
    }


def _daily_remaining() -> int:
    return max(0, _daily_cap() - _daily_counts().get(_today_key(), 0))


def _recover_stale_jobs() -> int:
    """把目前根目錄的非終態 job 判 error；可重複呼叫以利重啟測試。"""
    global _CURRENT_JOB_ID
    root = NEXT_LESSON_JOBS
    recovered: list[tuple[str, str]] = []
    if root.is_dir():
        for child in root.iterdir():
            path = child / "job.json"
            if not child.is_dir() or not path.is_file():
                continue
            try:
                job = _read_json(path)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if job.get("state") in _TERMINAL:
                continue
            job.update(state="error", error="伺服器重啟，任務中斷")
            try:
                _write_json(path, job)
            except OSError:
                _LOG.exception("無法更新殘留 job：%s", child.name)
                continue
            recovered.append((str(job.get("created_at", "")), child.name))
    with _LOCK:
        _RECOVERED_ROOTS.add(str(root.resolve()))
        if recovered:
            _CURRENT_JOB_ID = max(recovered)[1]
    return len(recovered)


def _ensure_recovered() -> None:
    key = str(NEXT_LESSON_JOBS.resolve())
    with _LOCK:
        done = key in _RECOVERED_ROOTS
    if not done:
        _recover_stale_jobs()


def _update_job(job_id: str, **updates: Any) -> None:
    with _LOCK:
        job = _load_job(job_id)
        job.update(updates)
        _write_json(_job_path(job_id), job)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def _parse_iso_ts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _stats_path() -> Path:
    return NEXT_LESSON_JOBS / "stats.json"


def _load_stats() -> dict[str, list[float]]:
    path = _stats_path()
    if not path.is_file():
        return {"A": [], "B": []}
    try:
        raw = _read_json(path)
    except (OSError, json.JSONDecodeError, ValueError):
        _LOG.warning("無法讀取 stats.json，改用空歷史")
        return {"A": [], "B": []}
    out: dict[str, list[float]] = {"A": [], "B": []}
    for phase in ("A", "B"):
        values = raw.get(phase, [])
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, (int, float)) and not isinstance(item, bool) and item >= 0:
                out[phase].append(float(item))
        out[phase] = out[phase][-STATS_ROLLING_N:]
    return out


def _record_phase_duration(phase: str, seconds: float) -> None:
    if phase not in {"A", "B"}:
        return
    duration = max(0.0, float(seconds))
    with _LOCK:
        stats = _load_stats()
        stats.setdefault(phase, []).append(duration)
        stats[phase] = stats[phase][-STATS_ROLLING_N:]
        try:
            _write_json(_stats_path(), stats)
        except OSError:
            _LOG.exception("無法寫入 stats.json")


def _eta_seconds_for_phase(phase: str | None) -> int | None:
    if phase not in {"A", "B"}:
        return None
    history = _load_stats().get(phase) or []
    if history:
        return int(round(statistics.median(history)))
    return int(DEFAULT_ETA_SECONDS[phase])


def _contract_state(job: dict[str, Any]) -> str:
    """內部 job.state → status 合約 state（一字不差）。"""
    state = job.get("state")
    phase = job.get("phase")
    if state == "done":
        return "done"
    if state == "error":
        return "error"
    if state == "questions_pending":
        return "awaiting_answers"
    if state == "generating":
        if phase == "B":
            return "phaseB"
        return "phaseA"
    return str(state) if state else "idle"


def _phase_b_log_age_seconds(job_id: str, job: dict[str, Any]) -> float | None:
    """phaseB.log mtime 年齡；無 log 時退回 phase_started_at。"""
    log_path = _job_dir(job_id) / "phaseB.log"
    try:
        if log_path.is_file():
            return max(0.0, time.time() - log_path.stat().st_mtime)
    except OSError:
        pass
    started = _parse_iso_ts(job.get("phase_started_at")) or _parse_iso_ts(job.get("created_at"))
    if started is None:
        return None
    return max(0.0, time.time() - started)


def _enforce_phase_b_stall(job_id: str, job: dict[str, Any]) -> dict[str, Any]:
    """phase B 無心跳逾時 → error=產課逾時、殺自己 spawn 的子進程、發失敗通知。"""
    if job.get("state") != "generating" or job.get("phase") != "B":
        return job
    age = _phase_b_log_age_seconds(job_id, job)
    if age is None or age < PHASE_B_STALL_SECONDS:
        return job
    with _LOCK:
        proc = _JOB_PROCS.get(job_id)
    if proc is not None:
        _kill_process_tree(proc)
        with _LOCK:
            if _JOB_PROCS.get(job_id) is proc:
                _JOB_PROCS.pop(job_id, None)
    _fail_job(job_id, "產課逾時")
    try:
        return _load_job(job_id)
    except (OSError, json.JSONDecodeError, ValueError):
        job = dict(job)
        job.update(state="error", error="產課逾時")
        return job


def _elapsed_seconds(job: dict[str, Any]) -> int:
    started = _parse_iso_ts(job.get("phase_started_at")) or _parse_iso_ts(job.get("created_at"))
    if started is None:
        return 0
    return max(0, int(time.time() - started))


def _lesson_public_url(topic: str, lesson_file: str) -> str:
    return f"{LESSON_PUBLIC_BASE}/{topic}/{lesson_file}"


def _notify_discord(message: str) -> None:
    """fire-and-forget subprocess；禁阻塞狀態機。失敗只 log。"""
    script = DISCORD_NOTIFY_SCRIPT
    if not script.is_file():
        _LOG.warning("discord_notify.py 不存在：%s", script)
        return
    try:
        kwargs: dict[str, Any] = {
            "args": [sys.executable, str(script), message],
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            # 不彈出主控台；不綁父行程生命週期
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)  # 不用 DETACHED：孫程式會彈視窗
            )
            kwargs["close_fds"] = True
        subprocess.Popen(**kwargs)  # noqa: S603 - 固定腳本路徑，非使用者輸入
    except Exception:  # noqa: BLE001 - 通知不得拖垮主流程
        _LOG.exception("Discord 通知 spawn 失敗")


def _notify_done(job: dict[str, Any], lesson_file: str, elapsed_seconds: float) -> None:
    topic = str(job.get("topic") or "")
    minutes = max(1, int((float(elapsed_seconds) + 59) // 60))  # 進位到分鐘，至少 1
    url = _lesson_public_url(topic, lesson_file)
    _notify_discord(
        f"🎓 珍珍備課完成：{topic}《{lesson_file}》 耗時{minutes}分 → {url}"
    )


def _notify_fail(job: dict[str, Any] | None, error: str) -> None:
    topic = str((job or {}).get("topic") or "?")
    summary = (error or "未知錯誤").replace("\n", " ").strip()
    if len(summary) > 180:
        summary = summary[:177] + "..."
    _notify_discord(f"⚠️ 珍珍備課失敗：{topic}｜{summary}｜聊天窗可重試")


def _fail_job(job_id: str, message: str, *, notify: bool = True) -> None:
    job: dict[str, Any] | None = None
    already_same_error = False
    try:
        try:
            job = _load_job(job_id)
            already_same_error = (
                job.get("state") == "error" and str(job.get("error") or "") == message
            )
        except Exception:  # noqa: BLE001
            job = None
        if not already_same_error:
            _update_job(job_id, state="error", error=message, progress_message=None)
            if notify:
                _notify_fail(job, message)
    except Exception:  # noqa: BLE001 - 背景 thread 最後一道保險
        _LOG.exception("job %s 無法寫入 error：%s", job_id, message)
    finally:
        with _LOCK:
            _JOB_PROCS.pop(job_id, None)


def _resolve_cli(name: str) -> str:
    candidates = [name, f"{name}.cmd"] if os.name == "nt" else [name]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return str(Path(found).resolve())
    raise FileNotFoundError(f"找不到 {name} CLI 的絕對路徑")


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    return env


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        # 同 server.py：CP950 輸出 × utf-8 strict 會炸 reader thread（2026-08-15 事故）
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       shell=False, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    else:
        proc.kill()


def _run_cli(cmd: list[str], *, cwd: Path, timeout: int,
             input_text: str | None = None,
             log_path: Path | None = None,
             stall_seconds: int | None = None,
             job_id: str | None = None) -> subprocess.CompletedProcess[str]:
    """跑 CLI；可選串流寫 log + mtime 心跳看門狗（只殺自己 spawn 的 PID 樹）。

    prompt 一律走 stdin（input_text），不走 argv：claude 解析到 .cmd shim 時，
    多行中文 argv 過 cmd.exe 批次層會不確定卡死（2026-07-12 四輪 e2e 實測）。
    """
    kwargs: dict[str, Any] = {
        "shell": False, "cwd": str(cwd.resolve()),
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True,
        "encoding": "utf-8", "errors": "replace", "env": _subprocess_env(),
        "bufsize": 1,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"[start] {_now_iso()}\n", encoding="utf-8")

    proc = subprocess.Popen(cmd, **kwargs)
    if job_id:
        with _LOCK:
            _JOB_PROCS[job_id] = proc

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    stalled = threading.Event()
    hard_timeout = threading.Event()

    def _append_log(chunk: str) -> None:
        if log_path is None or not chunk:
            return
        try:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(chunk)
                handle.flush()
        except OSError:
            _LOG.exception("無法寫 phase log：%s", log_path)

    def _pump(stream: Any, bucket: list[str], prefix: str) -> None:
        try:
            while True:
                line = stream.readline()
                if line == "":
                    break
                bucket.append(line)
                _append_log(f"[{prefix}] {line}")
        except Exception:  # noqa: BLE001
            _LOG.exception("CLI 輸出讀取中斷")

    def _watchdog() -> None:
        if stall_seconds is None or log_path is None:
            return
        while proc.poll() is None:
            time.sleep(5)
            if proc.poll() is not None:
                return
            try:
                age = time.time() - log_path.stat().st_mtime
            except OSError:
                continue
            if age >= stall_seconds:
                stalled.set()
                _LOG.error(
                    "phase log mtime 停滯 %.0fs ≥ %ss，殺子進程 job=%s",
                    age, stall_seconds, job_id,
                )
                _kill_process_tree(proc)
                return

    pumps = [
        threading.Thread(target=_pump, args=(proc.stdout, stdout_chunks, "stdout"), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, stderr_chunks, "stderr"), daemon=True),
    ]
    for thread in pumps:
        thread.start()
    watch = threading.Thread(target=_watchdog, daemon=True)
    watch.start()

    try:
        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text)
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                _LOG.exception("寫入 CLI stdin 失敗")
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            hard_timeout.set()
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            stdout = "".join(stdout_chunks)
            stderr = "".join(stderr_chunks)
            raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr) from None
    finally:
        for thread in pumps:
            thread.join(timeout=2)
        if job_id:
            with _LOCK:
                if _JOB_PROCS.get(job_id) is proc:
                    _JOB_PROCS.pop(job_id, None)

    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)
    if stalled.is_set():
        raise RuntimeError("產課逾時")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


# 階段 A（出題）用 sonnet：互動等待步驟，opus 延遲變異 83s~300s+（2026-07-12 三輪實測）
# 會讓使用者枯等甚至逾時；3 題定向題 sonnet 品質足夠。階段 B（產課）維持 opus。
PHASE_MODELS = {"A": "sonnet", "B": "opus"}


def _build_cli_command(model: str = "opus") -> list[str]:
    # 注意：不帶 prompt 參數——prompt 走 stdin 餵（見 _run_cli 註解）。
    return [_resolve_cli("claude"), "-p", "--model", model,
            "--permission-mode", "acceptEdits"]


def _write_phase_log(path: Path, stdout: Any, stderr: Any) -> None:
    def text(value: Any) -> str:
        if value is None:
            return ""
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    path.write_text(f"[stdout]\n{text(stdout)}\n[stderr]\n{text(stderr)}\n", encoding="utf-8")


def _invoke_claude(prompt: str, *, topic: str, timeout: int, model: str = "opus",
                   extra_dirs: list[str] | None = None,
                   log_path: Path | None = None,
                   stall_seconds: int | None = None,
                   job_id: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = _build_cli_command(model)
    # job 目錄在子 CC 的 cwd（主題工作區）之外，acceptEdits 不涵蓋 → 無頭寫檔會被權限擋
    # （2026-07-12 第五輪 e2e 實測）。用 --add-dir 把 job 目錄掛進其工作目錄集合。
    for d in (extra_dirs or []):
        cmd += ["--add-dir", d]
    return _run_cli(
        cmd, cwd=_topic_dir(topic), timeout=timeout, input_text=prompt,
        log_path=log_path, stall_seconds=stall_seconds, job_id=job_id,
    )


def _run_phase_cli(job_id: str, phase: str, prompt: str,
                   timeout: int) -> subprocess.CompletedProcess[str]:
    job = _load_job(job_id)
    log_path = _job_dir(job_id) / f"phase{phase}.log"
    stall = PHASE_B_STALL_SECONDS if phase == "B" else None
    try:
        result = _invoke_claude(
            prompt, topic=str(job["topic"]), timeout=timeout,
            model=PHASE_MODELS.get(phase, "opus"),
            extra_dirs=[str(_job_dir(job_id))],
            log_path=log_path, stall_seconds=stall, job_id=job_id,
        )
    except subprocess.TimeoutExpired as exc:
        _write_phase_log(log_path, exc.output, exc.stderr)
        raise RuntimeError(f"CC 階段 {phase} 逾時（{timeout} 秒）") from None
    except RuntimeError as exc:
        if str(exc) == "產課逾時":
            raise
        raise
    # 串流已寫 log；再補一份完整快照，方便除錯
    _write_phase_log(log_path, result.stdout, result.stderr)
    if result.returncode:
        detail = (result.stderr or result.stdout or "無輸出").strip()[-500:]
        raise RuntimeError(f"CC 階段 {phase} 失敗（exit {result.returncode}）：{detail}")
    return result


def _last_lesson_or_chapter(topic: str, source_type: str) -> str:
    root = _topic_dir(topic)
    lessons = sorted((root / "lessons").glob("*.html"), key=lambda path: path.name)
    if lessons:
        return lessons[-1].name
    if source_type == "book":
        chapters = sorted((root / "book" / "chapters").glob("*.md"), key=lambda path: path.name)
        if chapters:
            return chapters[-1].name
    return "（無）"


def _numbering(topic: str) -> tuple[int, str]:
    maximum = 0
    for path in (_topic_dir(topic) / "lessons").glob("*.html"):
        match = re.match(r"^(\d+)", path.name)
        if match:
            maximum = max(maximum, int(match.group(1)))
    return maximum, f"{maximum + 1:04d}"


def _phase_a_prompt(job_id: str, job: dict[str, Any]) -> str:
    topic, source = str(job["topic"]), str(job["source_type"])
    flow = "book（山崖書院）" if source == "book" else "teach"
    questions = (_job_dir(job_id) / "questions.json").resolve()
    records = (_topic_dir(topic) / "learning-records").resolve()
    previous = _last_lesson_or_chapter(topic, source)
    return f"""你正在替 learn 站「{topic}」執行下一課備課階段 A。
主題流程：{flow}；上一課或最後章節：{previous}。
learning-records 絕對路徑：{records}
唯一任務是把釐清題寫到：{questions}
不得寫入或修改任何其他檔案。寫 UTF-8 JSON：
{{"questions":[{{"id":1,"text":"繁體中文題目"}}],"skip":false}}
最多三題且一律繁體中文。book 流程出上一課驗收題；teach 流程讀 learning-records
後出定向題。不需提問時，questions 寫空陣列且 skip 寫 true。"""


def _phase_b_prompt(job_id: str, job: dict[str, Any]) -> str:
    topic, source = str(job["topic"]), str(job["source_type"])
    job_dir = _job_dir(job_id)
    question_data = _read_json(job_dir / "questions.json")
    questions = question_data.get("questions", [])
    if bool(question_data.get("skip")) or not questions:
        exchange = "無題直產：階段 A 已標記 skip 或題目為空。"
    else:
        answers = _read_json(job_dir / "answers.json").get("answers", [])
        exchange = ("題目：\n" + json.dumps(questions, ensure_ascii=False, indent=2)
                    + "\n學生的答案：\n"
                    + json.dumps(answers, ensure_ascii=False, indent=2))
    maximum, next_number = _numbering(topic)
    lessons = (_topic_dir(topic) / "lessons").resolve()
    records = (_topic_dir(topic) / "learning-records").resolve()
    result = (job_dir / "result.json").resolve()
    flow = ("先批改驗收回答，再依山崖書院與原書脈絡產下一課，並更新 learning-records。"
            if source == "book" else
            "依 teach 流程與學習紀錄產出下一課，並更新 learning-records。")
    return f"""你正在替 learn 站「{topic}」執行下一課備課階段 B。
⚠️ 完成定義（機器合約，缺這步＝整個任務判失敗）：課文寫完後，最後一步必須寫 UTF-8 JSON 到：
{result}
格式：{{"lesson_file":"{next_number}-描述.html"}}；lesson_file 只填檔名。
人話總結不是交付物，這個 JSON 檔才是——上游程式只認這張收據。

{exchange}
流程要求：{flow}
課文落在：{lessons}
learning-records：{records}
現有數字課號最大值為 {maximum}；新課用下一號 {next_number}，沿用既有 HTML 命名與版型。
收尾自查（缺一不可）：① 新課 html 已存在 lessons/ ② result.json 已寫出。"""


def _validated_questions(job_id: str) -> tuple[list[dict[str, Any]], bool]:
    data = _read_json(_job_dir(job_id) / "questions.json")
    questions, skip = data.get("questions"), data.get("skip")
    if not isinstance(questions, list) or not isinstance(skip, bool):
        raise ValueError("questions.json 缺少有效的 questions 或 skip")
    if len(questions) > 3:
        raise ValueError("questions.json 題目超過三題")
    for item in questions:
        valid_id = (isinstance(item, dict) and isinstance(item.get("id"), int)
                    and not isinstance(item.get("id"), bool))
        if not valid_id or not isinstance(item.get("text"), str):
            raise ValueError("questions.json 題目格式無效")
    return questions, skip


def _validate_result(job_id: str, phase_b_started_at: float) -> str:
    job = _load_job(job_id)
    result_path = _job_dir(job_id) / "result.json"
    lessons_dir = _topic_dir(str(job["topic"])) / "lessons"
    if not result_path.is_file():
        # 後備偵測：CC 偶爾產了課卻忘寫 result.json 收據（2026-07-12 e2e 實測）。
        # 恰好一個新 html（mtime 晚於階段 B 開始）→ 採認；零個或多個 → 照舊 fail-loud。
        fresh = [p.name for p in lessons_dir.glob("*.html")
                 if p.stat().st_mtime > phase_b_started_at]
        if len(fresh) == 1:
            result_path.write_text(json.dumps({"lesson_file": fresh[0], "recovered": True},
                                              ensure_ascii=False), encoding="utf-8")
            _LOG.warning("result.json 缺失，以新檔偵測回復：%s", fresh[0])
        else:
            raise RuntimeError(f"CC 宣稱完成但檔案未落地：無 result.json 且新課檔數={len(fresh)}")
    lesson_file = _read_json(result_path).get("lesson_file")
    if not isinstance(lesson_file, str) or not _safe(lesson_file) or not lesson_file.endswith(".html"):
        raise RuntimeError("CC 宣稱完成但檔案未落地：lesson_file 無效")
    lesson_path = lessons_dir / lesson_file
    # 以階段 B 呼叫 CLI 前時間為基準，避免把舊檔誤認為本次產出。
    if not lesson_path.is_file() or lesson_path.stat().st_mtime <= phase_b_started_at:
        raise RuntimeError(f"CC 宣稱完成但檔案未落地：{lesson_file} 不存在或修改時間過舊")
    return lesson_file


def _run_phase_a(job_id: str) -> None:
    phase_started = time.time()
    try:
        job = _load_job(job_id)
        _update_job(
            job_id,
            state="generating",
            phase="A",
            progress_message=PROGRESS_MSG["A"],
            phase_started_at=_now_iso(),
            error=None,
        )
        _run_phase_cli(job_id, "A", _phase_a_prompt(job_id, job), PHASE_A_TIMEOUT)
        _record_phase_duration("A", time.time() - phase_started)
        questions, skip = _validated_questions(job_id)
        if skip or not questions:
            _update_job(
                job_id,
                state="generating",
                phase="B",
                progress_message=PROGRESS_MSG["B"],
                phase_started_at=_now_iso(),
                error=None,
            )
            _run_phase_b(job_id)
        else:
            _update_job(
                job_id,
                state="questions_pending",
                phase="A",
                progress_message=PROGRESS_MSG["awaiting"],
                phase_started_at=_now_iso(),
                error=None,
            )
    except Exception as exc:  # noqa: BLE001 - thread 錯誤必須進狀態
        msg = "產課逾時" if str(exc) == "產課逾時" else f"{type(exc).__name__}: {exc}"
        _fail_job(job_id, msg)


def _run_phase_b(job_id: str) -> None:
    phase_started = time.time()
    try:
        job = _load_job(job_id)
        if job.get("phase") != "B" or job.get("progress_message") != PROGRESS_MSG["B"]:
            _update_job(
                job_id,
                state="generating",
                phase="B",
                progress_message=PROGRESS_MSG["B"],
                phase_started_at=_now_iso(),
                error=None,
            )
        prompt = _phase_b_prompt(job_id, job)
        started_at = time.time()
        _run_phase_cli(job_id, "B", prompt, PHASE_B_TIMEOUT)
        lesson_file = _validate_result(job_id, started_at)
        duration = time.time() - phase_started
        _record_phase_duration("B", duration)
        _update_job(
            job_id,
            state="done",
            phase="B",
            progress_message=PROGRESS_MSG["done"],
            error=None,
            lesson_file=lesson_file,
        )
        job_done = _load_job(job_id)
        _notify_done(job_done, lesson_file, duration)
        _LOG.info("下一課已完成：job=%s lesson=%s", job_id, lesson_file)
    except Exception as exc:  # noqa: BLE001 - thread 錯誤必須進狀態
        msg = "產課逾時" if str(exc) == "產課逾時" else f"{type(exc).__name__}: {exc}"
        _fail_job(job_id, msg)


def start_job(topic: str) -> dict[str, Any]:
    global _CURRENT_JOB_ID
    _ensure_recovered()
    if not _safe(topic):
        return {"error": "no_source", "http_status": 400}
    try:
        source_type = get_toc(topic)["source"]
    except Exception:  # noqa: BLE001 - 不向 HTTP 洩漏內部路徑
        source_type = "none"
    if source_type == "none":
        return {"error": "no_source", "http_status": 400}
    if source_type not in {"book", "lessons"}:
        # CODEX-GAP：get_toc 目前只允許 book/lessons/none，未知值無既定 HTTP 合約。
        return {"error": "internal_error", "message": "來源型態無效", "http_status": 500}

    with _LOCK:
        if _CURRENT_JOB_ID:
            try:
                current = _load_job(_CURRENT_JOB_ID)
            except (OSError, json.JSONDecodeError, ValueError):
                current = {}
            if current.get("state") in _IN_FLIGHT:
                return {"error": "busy", "http_status": 409}
        today, cap, counts = _today_key(), _daily_cap(), _daily_counts()
        if counts.get(today, 0) >= cap:
            _LOG.warning("下一課當日額度已滿：date=%s cap=%s", today, cap)
            return {"error": "daily_cap", "http_status": 429}
        job_id = uuid.uuid4().hex
        created = _now_iso()
        job = {
            "topic": topic,
            "source_type": source_type,
            "state": "generating",
            "phase": "A",
            "created_at": created,
            "phase_started_at": created,
            "progress_message": PROGRESS_MSG["A"],
            "daily_date": today,
            "error": None,
        }
        _write_json(_job_path(job_id), job)
        counts[today] = counts.get(today, 0) + 1
        _write_json(_daily_count_path(), counts)
        _CURRENT_JOB_ID = job_id
    threading.Thread(target=_run_phase_a, args=(job_id,), daemon=True).start()
    return {"job_id": job_id, "state": "generating", "http_status": 202}


def get_status(topic: str) -> dict[str, Any]:
    """回傳 status 合約 JSON（欄位名一字不差）＋既有相容欄位。"""
    _ensure_recovered()
    base = {
        "state": "idle",
        "job_id": None,
        "phase": None,
        "elapsed_seconds": 0,
        "eta_seconds": None,
        "progress_message": None,
        "lesson_url": None,
        "questions": None,
        "result": None,
        "error": None,
        "daily_remaining": _daily_remaining(),
        "http_status": 200,
    }
    if not _safe(topic):
        return base
    with _LOCK:
        job_id = _CURRENT_JOB_ID
        if not job_id:
            return base
        try:
            job = _load_job(job_id)
        except (OSError, json.JSONDecodeError, ValueError):
            return base
        state = job.get("state")
        if job.get("topic") != topic or state not in _IN_FLIGHT | _TERMINAL:
            return base
        # 殭屍看門狗：status 輪詢時一併檢查 phase B log 心跳
        job = _enforce_phase_b_stall(job_id, job)
        state = job.get("state")
        phase = job.get("phase") if job.get("phase") in {"A", "B"} else None
        contract = _contract_state(job)
        questions = None
        if state == "questions_pending":
            try:
                questions, _ = _validated_questions(job_id)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        result = None
        lesson_url = None
        if state == "done":
            try:
                lesson_file = str(_read_json(_job_dir(job_id) / "result.json")["lesson_file"])
                result = {"lesson_file": lesson_file, "url": f"/{topic}/{lesson_file}"}
                lesson_url = _lesson_public_url(topic, lesson_file)
            except (OSError, json.JSONDecodeError, KeyError, ValueError):
                stored = job.get("lesson_file")
                if isinstance(stored, str) and stored:
                    result = {"lesson_file": stored, "url": f"/{topic}/{stored}"}
                    lesson_url = _lesson_public_url(topic, stored)
        progress = job.get("progress_message")
        if not isinstance(progress, str):
            progress = None
        # 等使用者作答時不給機器 ETA（不可估）
        if contract == "awaiting_answers":
            eta: int | None = None
        elif contract in {"phaseA", "phaseB"}:
            eta = _eta_seconds_for_phase(phase)
        elif contract in {"done", "error"}:
            eta = None
        else:
            eta = _eta_seconds_for_phase(phase)
        return {
            # ── status 合約（前端釘死）──
            "state": contract,
            "phase": phase,
            "elapsed_seconds": _elapsed_seconds(job),
            "eta_seconds": eta,
            "progress_message": progress,
            "lesson_url": lesson_url,
            "error": str(job.get("error")) if state == "error" and job.get("error") else None,
            # ── 既有相容欄位（HTTP 整合測／舊前端）──
            "job_id": job_id,
            "questions": questions,
            "result": result,
            "daily_remaining": _daily_remaining(),
            "http_status": 200,
        }


def submit_answers(topic: str, job_id: str, answers: list[dict]) -> dict[str, Any]:
    _ensure_recovered()
    with _LOCK:
        if _CURRENT_JOB_ID != job_id:
            return {"error": "job_id 與目前任務不符", "http_status": 409}
        try:
            job = _load_job(job_id)
        except (OSError, json.JSONDecodeError, ValueError):
            return {"error": "目前任務資料不存在", "http_status": 409}
        if job.get("topic") != topic:
            return {"error": "topic 與目前任務不符", "http_status": 409}
        if job.get("state") != "questions_pending":
            return {"error": f"目前狀態不是 questions_pending（{job.get('state')}）",
                    "http_status": 409}
        if not isinstance(answers, list) or not all(isinstance(item, dict) for item in answers):
            return {"error": "answers 必須是物件陣列", "http_status": 400}
        _write_json(_job_dir(job_id) / "answers.json", {"answers": answers})
        job.update(
            state="generating",
            phase="B",
            progress_message=PROGRESS_MSG["B"],
            phase_started_at=_now_iso(),
            error=None,
        )
        _write_json(_job_path(job_id), job)
    threading.Thread(target=_run_phase_b, args=(job_id,), daemon=True).start()
    return {"state": "generating", "http_status": 202}


# 真實根在 import 時掃描；monkeypatch 後第一次對外呼叫會掃描新的測試根。
_recover_stale_jobs()
