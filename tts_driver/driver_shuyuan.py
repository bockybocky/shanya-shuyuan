#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""山崖書院課文配音驅動（kelly3.3、tag k33）—— 按鈕觸發、一次一件。

用途：Windows 工作排程器每 5 分鐘叫一次。看 W 裡有沒有「有 .req、沒有 .done」
      的件，有就挑最舊的那一件用 kelly3.3 念成 mp3，寫 .done、發一則 Discord；
      沒有就安靜結束。件是筆電按下按鈕時放的，所以這支平常什麼都不做。

兩機契約（與筆電那一半同一段，不准改格式）：
  筆電先放 W\\sources\\<id>.md → 再放 W\\<id>.req（內容不重要，有檔＝要念）
  驅動寫 W\\<id>.done：成功 `rc=0`／失敗 `rc=1 <一句中文原因>`（先寫 .done.tmp 再 os.replace）
  成品 W\\<id>_k33.mp3（念稿用 --out W\\<id>_k33.wav，mp3 與 report.json 跟著落地）
  .req 與 sources\\ 驅動不刪；筆電拉回 mp3 後自己清

一件的流程（順序不能顛倒）：
  1. 單一實例鎖 W\\driver.lock（記 pid；pid 已不在＝殘留，清掉照做）。
  2. 過顯卡閘門：gpu_gate.ps1 check -Job tts -NeedVramGB 4 -NeedRamGB 12
     -Owner shuyuan -Priority 0，外加 driver_dubauto.py 那兩個「卡真的是空的」證據
     （閘門 GPU jobs 段要是空的、可用顯存夠、調度者的卡沒發給別人）。
     被擋就這一輪結束、下一輪再看；不插隊、不砍任何人的程序。
  3. 念稿（指令一字不改，--emotion 一律 off：課文含個人資料，情緒標記會送雲端）。
     完整輸出寫 W\\<id>.log；整件超過 3 小時 taskkill /T /F 收掉並記 rc=1。
  4. 驗收全成立才寫 rc=0：mp3 在、ffprobe > 5 秒、報告 preset 是 kelly3.3.json、
     model_dir 以 CosyVoice3_kelly33nf 結尾。
  5. 寫 .done ＋ 一則 Discord（只寫 id、成敗、秒數，不貼課文）。

不要做的事：不改 driver_dubauto.py／dub_auto\\／任何 kelly*.json／對照表／
kelly3_narrate.py／narrate.py／roomtone.py；不下載安裝新東西；不碰學習站與筆電。

用法：
  python driver_shuyuan.py            # 正常跑（排程叫這一行）
  python driver_shuyuan.py --selftest # 用假閘門／假念稿把五條分支跑一遍（不碰顯卡、不發 Discord）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- 常數

def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default))


BASE = _env_path("TTS_WORKDIR", "var/shuyuan_tts")       # 工作夾 W（兩機共用）
SOURCES = BASE / "sources"                               # 筆電放的文字稿
VENV_PY = _env_path("TTS_PYTHON", "python")
NARRATE_PY = _env_path("TTS_NARRATE", "tts_driver/narrate.py")  # 只讀，不改
FFPROBE = _env_path("TTS_FFPROBE", "ffprobe")
GATE_PS1 = _env_path("TTS_GPU_GATE", "tts_driver/gpu_gate.ps1")
GPU_STATE = _env_path("TTS_GPU_STATE", "var/gpu_state")
NOTIFY_BIN = _env_path("TTS_NOTIFY_BIN", "notifycli")
DISCORD_TO = os.environ.get("TTS_NOTIFY_TARGET", "")     # 例如 discord:<頻道 id>
JOB = "shuyuan"                                          # 閘門／工單的 owner 名字
TAG = "k33"
PRESET_NAME = "kelly3.3.json"
MODEL_DIR_SUFFIX = "CosyVoice3_kelly33nf"
MIN_MP3_S = 5.0                # SPEC：ffprobe 量到 > 5 秒
MIN_MP3_BYTES = 10_000
NARRATE_TIMEOUT_S = 3 * 3600   # SPEC：整件逾時 3 小時就收掉
GATE_NEED = 2                  # 連續 2 次成立才進場（單次會踩到假空窗；閘門的 tts 不擋 tts）
GATE_SLEEP = 20                # 兩次證據檢查相隔 20 秒（這一輪結束就等下一輪，不長等）
GATE_MIN_FREE_VRAM = 5.0       # kelly3 實測佔 5.0 GB；低於這個值進去會被 OOM 殺掉
ID_RE = re.compile(r"^([a-z0-9_-]+)\.req$")


def ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 環境（自我測試整包換掉）

class Env:
    """外界接觸點全部集中在這裡；--selftest 會換成假的（不碰顯卡、不發 Discord）。"""

    def __init__(self, **kw):
        self.base = BASE
        self.sources = SOURCES
        self.venv_py = VENV_PY
        self.narrate_py = NARRATE_PY
        self.preset = PRESET_NAME
        self.tag = TAG
        self.ffprobe = FFPROBE
        self.gate_ps1 = GATE_PS1
        self.gpu_state = GPU_STATE
        self.notifycli = NOTIFY_BIN
        self.discord_to = DISCORD_TO
        self.job = JOB
        self.min_mp3_s = MIN_MP3_S
        self.narrate_timeout_s = NARRATE_TIMEOUT_S
        self.gate_need = GATE_NEED
        self.gate_sleep = GATE_SLEEP
        self.gate_min_free_vram = GATE_MIN_FREE_VRAM
        self.notify_on = True
        self.sleep = time.sleep
        self.now = time.time
        self.gate_check = gate_check
        self.gate_status = gate_status_text
        self.card_other = card_other_holder
        self.narrate = narrate
        self.duration = probe_duration
        self.notify_send = notify_send
        self.argv_override = None      # 自我測試的假念稿指令（逾時那條分支用）
        for k, v in kw.items():
            setattr(self, k, v)

    # ---- 路徑 ----
    def req_path(self, sid: str) -> Path:
        return self.base / f"{sid}.req"

    def done_path(self, sid: str) -> Path:
        return self.base / f"{sid}.done"

    def log_path(self, sid: str) -> Path:
        return self.base / f"{sid}.log"

    def mp3_path(self, sid: str) -> Path:
        return self.base / f"{sid}_{self.tag}.mp3"

    def wav_path(self, sid: str) -> Path:
        return self.base / f"{sid}_{self.tag}.wav"

    def report_path(self, sid: str) -> Path:
        return self.base / f"{sid}_{self.tag}.report.json"

    def src_path(self, sid: str) -> Path:
        return self.sources / f"{sid}.md"


# ---------------------------------------------------------------- 紀錄與回報

def log(env: Env, msg: str) -> None:
    line = f"{ts()} {msg}"
    try:
        with open(env.base / "driver.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def notify_send(env: Env, msg: str) -> bool:
    """真的送：notifycli send --to discord:<id> --file -（訊息走 stdin，避開引號與 hook）。"""
    try:
        p = subprocess.run([str(env.notifycli), "send", "--to", env.discord_to, "--file", "-"],
                           input=msg, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except Exception as exc:                                    # noqa: BLE001
        log(env, f"notifycli send 失敗：{type(exc).__name__}: {exc}")
        return False
    if p.returncode != 0:
        log(env, f"notifycli send rc={p.returncode}：{(p.stderr or '').strip()[:200]}")
        return False
    return True


def notify(env: Env, msg: str) -> bool:
    if not env.notify_on:
        log(env, f"[通知未發] {msg.splitlines()[0]}")
        return True
    ok = env.notify_send(env, msg)
    log(env, f"[通知{'已發' if ok else '失敗'}] {msg.splitlines()[0]}")
    return ok


# ---------------------------------------------------------------- 鎖與待辦

def _pid_alive(pid: int) -> bool:
    """pid 還活著嗎。

    注意：Windows 上**不能**用 os.kill(pid, 0) 探活——CPython 在那裡會呼叫
    TerminateProcess(handle, 0)，等於直接把對方殺掉。這裡用 OpenProcess 查。
    """
    if pid <= 0:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            err = ctypes.get_last_error()
            return err == 5            # 存取被拒＝還活著（別的帳號）；87＝沒有這個 pid
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:                   # noqa: BLE001 探活失敗就當成活的（保守）
        return True


def _read_lock_pid(env: Env) -> int:
    try:
        return int((env.base / "driver.lock").read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def acquire_lock(env: Env) -> bool:
    """拿單一實例鎖。回 False＝已經有一支活著在跑（這一輪安靜結束）。"""
    p = env.base / "driver.lock"
    for _ in range(3):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = _read_lock_pid(env)
            if pid and pid != os.getpid() and _pid_alive(pid):
                return False
            log(env, f"driver.lock 是殘留的（pid {pid or '?'} 已不在）→ 清掉")
            try:
                p.unlink()
            except OSError:
                pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    return False


def release_lock(env: Env) -> None:
    p = env.base / "driver.lock"
    if _read_lock_pid(env) == os.getpid():
        try:
            p.unlink()
        except OSError:
            pass


def pending(env: Env) -> list:
    """有 .req、沒有 .done 的件，最舊的排前面（.req 的 mtime）。"""
    rows = []
    for f in env.base.iterdir():
        m = ID_RE.match(f.name)
        if not m:
            continue
        sid = m.group(1)
        if env.done_path(sid).exists():
            continue
        try:
            rows.append((f.stat().st_mtime, sid))
        except OSError:
            continue
    rows.sort()
    return [sid for _mt, sid in rows]


def write_done(env: Env, sid: str, ok: bool, reason: str = "") -> None:
    """交接訊號：只有一行。先寫 .done.tmp 再 os.replace（筆電不會讀到半個檔）。"""
    text = "rc=0" if ok else f"rc=1 {reason.strip()[:300]}"
    p = env.done_path(sid)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------- 顯卡閘門（照 driver_dubauto.py）

def _run_ps(env: Env, script: Path, args: list, timeout: int = 180):
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] + args
    try:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 99, "（閘門指令逾時）"
    except Exception as exc:                                    # noqa: BLE001
        return 98, f"（閘門指令叫不起來：{type(exc).__name__}: {exc}）"


def gate_check(env: Env):
    """SPEC 指定的那一行，外加 -Owner／-Priority 0（P0 只是不被保留席擋，不會砍任何人的程序）。"""
    return _run_ps(env, env.gate_ps1,
                   ["check", "-Job", "tts", "-NeedVramGB", "4", "-NeedRamGB", "12",
                    "-Owner", env.job, "-Priority", "0"])


def gate_status_text(env: Env) -> str:
    _rc, text = _run_ps(env, env.gate_ps1, ["status"], timeout=180)
    return text


def section_lines(text: str, header: str) -> list:
    out, grabbing = [], False
    for line in text.splitlines():
        if not grabbing:
            if line.strip().startswith(header):
                grabbing = True
            continue
        if line.strip() == "":
            continue
        if line.startswith("  "):
            out.append(line)
        else:
            break
    return out


def parse_free_vram(text: str):
    m = re.search(r"VRAM free\s+([0-9.]+)\s*GB", text)
    return float(m.group(1)) if m else None


def own_pids() -> set:
    pids = {os.getpid()}
    try:
        pids.add(os.getppid())
    except OSError:
        pass
    return pids


def other_gpu_jobs(env: Env, text: str) -> list:
    """閘門眼裡的顯卡工作。閘門的 tts 不擋 tts，這一項必須自己看。
    例外：驅動自己（命令列含 gptsovits 的 pattern 時）要先濾掉，不然自己擋自己。"""
    if "GPU jobs: none" in text:
        return []
    if "GPU jobs:" not in text:
        return ["（讀不到 GPU jobs；當成有人在用）"]
    body = text[text.find("GPU jobs:"):]
    me = own_pids()
    mark = Path(__file__).name
    others = []
    for ln in section_lines(body, "GPU jobs:"):
        if not ln.strip().startswith("["):
            continue
        m = re.search(r"\bpid\s+(\d+)", ln)
        if (m and int(m.group(1)) in me) or mark in ln:
            continue
        others.append(ln)
    return others


def card_other_holder(env: Env):
    """調度者的卡是不是已經發給別人了（只看 ASCII 欄位，避開 PowerShell 中文編碼問題）。"""
    holder = env.gpu_state / "holder.json"
    if holder.exists():
        try:
            h = json.loads(holder.read_text(encoding="utf-8"))
        except Exception:                                       # noqa: BLE001
            h = {}
        st = str(h.get("state") or "")
        jid = h.get("job_id")
        if st not in ("free", "revoked", "") and jid and jid != env.job:
            return True, f"調度者的卡發給 {jid}（state={st}）"
    leases = env.gpu_state / "leases"
    if leases.exists():
        for f in sorted(leases.glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:                                   # noqa: BLE001
                continue
            exp = str(d.get("expires") or "")
            owner = str(d.get("owner") or "")
            if exp and exp > datetime.now().astimezone().isoformat() and owner and owner != env.job:
                return True, f"別人的顯卡租約 pid={d.get('pid')} owner={owner} 到 {exp[11:16]}"
    return False, "沒別人的租約"


def card_ok(env: Env):
    """一次「卡真的是空的」判斷。回 (ok, reasons, free_vram)。"""
    rc, gtext = env.gate_check(env)
    stext = env.gate_status(env)
    jobs = other_gpu_jobs(env, stext)
    free = parse_free_vram(stext)
    other, why = env.card_other(env)
    reasons = []
    if rc != 0:
        first = [l for l in gtext.splitlines() if l.strip()]
        reasons.append(f"閘門 rc={rc}（{(first[0] if first else '')[:90]}）")
    if jobs:
        reasons.append(f"有別的顯卡工作：{jobs[0].strip()[:90]}")
    if free is not None and free < env.gate_min_free_vram:
        reasons.append(f"可用顯存 {free} GB < {env.gate_min_free_vram} GB")
    if other:
        reasons.append(why)
    return (not reasons), reasons, free


# ---------------------------------------------------------------- 念稿

def narrate(env: Env, sid: str) -> int:
    """跑 kelly3_narrate.py（指令一字不改）。回 subprocess 的 rc；逾時回 124（已 taskkill）。"""
    argv = list(env.argv_override) if env.argv_override else [
        str(env.venv_py), "-u", str(env.narrate_py), str(env.src_path(sid)),
        "--slug", sid, "--preset", env.preset, "--tag", env.tag, "--mp3",
        "--emotion", "off", "--out", str(env.wav_path(sid)),
    ]
    lp = env.log_path(sid)
    with open(lp, "ab") as f:
        f.write(f"\n===== {ts()} 開始：{sid} =====\n".encode("utf-8"))
        f.write(("指令：" + " ".join(argv) + "\n").encode("utf-8"))
        f.flush()
        p = subprocess.Popen(argv, stdout=f, stderr=subprocess.STDOUT, cwd=str(env.base))
        t0 = env.now()
        while True:
            rc = p.poll()
            if rc is not None:
                return rc
            if env.now() - t0 > env.narrate_timeout_s:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
                f.write(f"\n===== {ts()} 超過 {env.narrate_timeout_s} 秒，taskkill /T /F 收掉 =====\n"
                        .encode("utf-8"))
                return 124
            env.sleep(15)


def probe_duration(env: Env, path: Path) -> float:
    ff = env.ffprobe if Path(env.ffprobe).exists() else Path("ffprobe")
    try:
        p = subprocess.run([str(ff), "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=120)
    except Exception:                                           # noqa: BLE001
        return -1.0
    if p.returncode != 0:
        return -1.0
    try:
        return float((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return -1.0


def _basename(p: str) -> str:
    return str(p or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def verify(env: Env, sid: str):
    """成品在、ffprobe > 5 秒、報告 preset 是 kelly3.3.json、model_dir 以
    CosyVoice3_kelly33nf 結尾。回 (ok, reason, dur)。"""
    mp3 = env.mp3_path(sid)
    if not mp3.exists():
        return False, f"成品不存在（{mp3.name}）", 0.0
    if mp3.stat().st_size < MIN_MP3_BYTES:
        return False, f"成品太小（{mp3.stat().st_size} bytes）", 0.0
    dur = env.duration(env, mp3)
    if dur <= env.min_mp3_s:
        return False, f"成品只有 {dur:.1f} 秒，沒有超過 {env.min_mp3_s:g} 秒", max(dur, 0.0)
    rp = env.report_path(sid)
    if not rp.exists():
        return False, f"報告不存在（{rp.name}）", dur
    try:
        rep = json.loads(rp.read_text(encoding="utf-8"))
    except Exception as exc:                                    # noqa: BLE001
        return False, f"報告讀不起來（{type(exc).__name__}）", dur
    problems = []
    if _basename(rep.get("preset")) != PRESET_NAME:
        problems.append(f"報告的 preset 不是 {PRESET_NAME}（{rep.get('preset')}）")
    md = str(rep.get("model_dir") or "").replace("\\", "/").rstrip("/")
    if not md.endswith(MODEL_DIR_SUFFIX):
        problems.append(f"報告的 model_dir 不是以 {MODEL_DIR_SUFFIX} 結尾（{rep.get('model_dir')!r}）")
    if problems:
        return False, "；".join(problems), dur
    return True, "", dur


# ---------------------------------------------------------------- 一件

def append_result(env: Env, row: dict) -> None:
    try:
        with open(env.base / "results.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def finish(env: Env, sid: str, ok: bool, reason: str, dur: float, wall_s: float) -> None:
    write_done(env, sid, ok, reason)
    append_result(env, {"id": sid, "ok": ok, "reason": reason, "mp3_seconds": round(dur, 2),
                        "wall_s": round(wall_s, 1), "ts": ts()})
    if ok:
        notify(env, f"[山崖書院 {env.tag}] {sid} 完成｜音檔 {dur:.1f} 秒｜工作 {wall_s/60:.1f} 分")
    else:
        notify(env, f"[山崖書院 {env.tag}] {sid} 失敗｜{reason[:120]}｜工作 {wall_s/60:.1f} 分")


def run_once(env: Env) -> int:
    """排程叫一次＝這一輪。正常都回 0（失敗寫在 .done 裡）；例外才回 1。"""
    if not acquire_lock(env):
        log(env, "已經有一支在跑（driver.lock 的 pid 還活著）→ 這一輪什麼都不做")
        return 0
    try:
        todo = pending(env)
        if not todo:
            log(env, "沒有待念的 .req（有 .req 沒 .done 才會念），這一輪結束")
            return 0
        sid = todo[0]
        log(env, f"待念 {len(todo)} 件，先做最舊的：{sid}")
        src = env.src_path(sid)
        if not src.exists() or src.stat().st_size == 0:
            reason = f"找不到文字稿 sources\\{sid}.md"
            log(env, reason)
            finish(env, sid, False, reason, 0.0, 0.0)
            return 0

        streak = 0
        while True:
            ok_card, reasons, free = card_ok(env)
            if ok_card:
                streak += 1
                if streak >= env.gate_need:
                    log(env, f"拿到卡（連續 {streak} 次成立、可用顯存 {free} GB）→ {sid}")
                    break
                log(env, f"過閘 {streak}/{env.gate_need}（可用顯存 {free} GB）")
            else:
                streak = 0
                log(env, f"等顯卡：{'; '.join(reasons)}")
                log(env, "這一輪結束（不插隊、不砍別人的程序），下一輪排程再看")
                return 0
            env.sleep(env.gate_sleep)

        t0 = env.now()
        rc = env.narrate(env, sid)
        wall = env.now() - t0
        log(env, f"{sid} 唸稿結束 rc={rc}（{wall/60:.1f} 分，輸出 {sid}.log）")

        okv, why, dur = verify(env, sid)
        if rc == 124:
            finish(env, sid, False,
                   f"唸稿逾時（超過 {env.narrate_timeout_s/3600:.0f} 小時）已 taskkill 收掉", 0.0, wall)
            return 0
        if rc != 0:
            finish(env, sid, False, f"唸稿程式回 rc={rc}（詳見 {sid}.log）", max(dur, 0.0), wall)
            return 0
        if not okv:
            log(env, f"{sid} 驗收沒過：{why}")
            finish(env, sid, False, f"驗收沒過：{why}", max(dur, 0.0), wall)
            return 0
        log(env, f"{sid} 驗收全過：{dur:.1f} 秒，mp3 {env.mp3_path(sid).stat().st_size} bytes")
        finish(env, sid, True, "", dur, wall)
        return 0
    finally:
        release_lock(env)


# ---------------------------------------------------------------- 自我測試

def selftest() -> int:
    """用假閘門＋假念稿把五條分支真的跑一遍：成功、念稿失敗、逾時、驗收不過、鎖檔殘留。
    不碰顯卡（假 gate）、不發 Discord（假 notify）、不動真的 W（全部在暫存資料夾）。"""
    checks = []
    state = {"ok": True}

    def check(name, cond, extra=""):
        checks.append((name, bool(cond)))
        if not cond:
            state["ok"] = False
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"   {extra}" if extra and not cond else ""),
              flush=True)

    ffmpeg = os.environ.get("TTS_FFMPEG", "ffmpeg")
    if not Path(ffmpeg).exists():
        ffmpeg = "ffmpeg"
    tmp = Path(tempfile.mkdtemp(prefix="shuyuan33_selftest_"))
    long_mp3 = tmp / "_fake_long.mp3"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                    "-t", "8", "-b:a", "192k", str(long_mp3)], check=True, capture_output=True)

    notes = []

    def mk_env(root: Path, **kw):
        base = root
        (base / "sources").mkdir(parents=True, exist_ok=True)
        e = Env(base=base, sources=base / "sources")
        e.sleep = lambda s: None
        e.gate_need = 1
        e.gate_sleep = 0
        e.gpu_state = base / "_gpu_state"
        e.gate_check = lambda env2: (0, "OK: VRAM free 6.7 GB (need 4) | RAM free 19 GB (need 12)")
        e.gate_status = lambda env2: "VRAM free 6.7 GB of 8 GB\nGPU jobs: none\n"
        e.card_other = lambda env2: (False, "沒別人的租約")
        e.notify_send = lambda env2, msg: notes.append(msg) or True
        e.duration = probe_duration
        for k, v in kw.items():
            setattr(e, k, v)
        return e

    def mk_ok_narrate(bad_preset=False, bad_model=False, short=False):
        def fake_narrate(env, sid):
            if short:
                subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                                "anullsrc=r=24000:cl=mono", "-t", "2", "-b:a", "192k",
                                str(env.mp3_path(sid))], check=True, capture_output=True)
            else:
                env.mp3_path(sid).write_bytes(long_mp3.read_bytes())
            preset = "models/kelly3.2.json" if bad_preset else "models/kelly3.3.json"
            model_dir = "models/CosyVoice3_other" if bad_model else "models/CosyVoice3_kelly33nf"
            env.report_path(sid).write_text(json.dumps(
                {"preset": preset, "model_dir": model_dir, "audio_seconds": 8.0,
                 "slug": sid, "tag": env.tag}, ensure_ascii=False), encoding="utf-8")
            env.log_path(sid).write_text("fake narrate\n", encoding="utf-8")
            return 0
        return fake_narrate

    def new_root(name):
        d = tmp / name
        d.mkdir()
        return d

    # ---- A. 成功：.done=rc=0、mp3 在、Discord 只寫 id／成敗／秒數、不外洩課文
    rootA = new_root("A")
    envA = mk_env(rootA, narrate=mk_ok_narrate())
    (rootA / "sources" / "smoke.md").write_text("這是測試課文，不該出現在通知裡。\n", encoding="utf-8")
    (rootA / "smoke.req").write_text('{"x":1}\n', encoding="utf-8")
    rA = run_once(envA)
    check("A1 成功件：run_once 回 0", rA == 0, f"rc={rA}")
    check("A2 成功件寫 rc=0", (rootA / "smoke.done").read_text(encoding="utf-8").strip() == "rc=0",
          (rootA / "smoke.done").read_text(encoding="utf-8").strip() if (rootA / "smoke.done").exists() else "沒有 .done")
    check("A3 成品 mp3 在", (rootA / "smoke_k33.mp3").exists())
    check("A4 發了一則 Discord、有 id 與成功字樣與秒數",
          len(notes) == 1 and "smoke" in notes[0] and "完成" in notes[0] and "秒" in notes[0],
          str(notes[:1]))
    check("A5 通知沒有貼課文文字", all("不該出現在通知裡" not in m for m in notes), str(notes[:1]))
    check("A6 鎖檔用完就清掉（下一輪才進得來）", not (rootA / "driver.lock").exists())
    check("A7 有 .done 的件下一輪不再念", pending(envA) == [], str(pending(envA)))

    # ---- B. 念稿失敗：寫 rc=1 加原因，不寫 rc=0
    rootB = new_root("B")
    envB = mk_env(rootB, narrate=lambda env, sid: 1)
    (rootB / "sources" / "fail.md").write_text("x\n", encoding="utf-8")
    (rootB / "fail.req").write_text("{}\n", encoding="utf-8")
    notes.clear()
    rB = run_once(envB)
    txtB = (rootB / "fail.done").read_text(encoding="utf-8").strip()
    check("B1 念稿失敗：run_once 仍回 0（失敗記在 .done）", rB == 0, f"rc={rB}")
    check("B2 念稿失敗寫 rc=1 且帶原因", txtB.startswith("rc=1 ") and "rc=1" in txtB, txtB)
    check("B3 念稿失敗也發一則 Discord（含失敗字樣）",
          len(notes) == 1 and "失敗" in notes[0], str(notes[:1]))

    # ---- C. 逾時：真的開一支睡很久的程序，用真的 narrate() 收掉
    rootC = new_root("C")
    envC = mk_env(rootC)
    envC.narrate_timeout_s = 3
    envC.argv_override = [sys.executable, "-c", "import time; time.sleep(120)"]
    (rootC / "sources" / "slow.md").write_text("x\n", encoding="utf-8")
    (rootC / "slow.req").write_text("{}\n", encoding="utf-8")
    notes.clear()
    t_c = time.time()
    rC = run_once(envC)
    txtC = (rootC / "slow.done").read_text(encoding="utf-8").strip()
    check("C1 逾時：run_once 回 0、3 小時上限生效（真的在時限內收掉）",
          rC == 0 and time.time() - t_c < 60, f"rc={rC} {time.time()-t_c:.1f}s")
    check("C2 逾時寫 rc=1 且原因是逾時", txtC.startswith("rc=1 ") and "逾時" in txtC, txtC)
    check("C3 逾時有留 taskkill 證據在 log",
          "taskkill" in (rootC / "slow.log").read_text(encoding="utf-8", errors="replace"))
    check("C4 逾時也發一則 Discord", len(notes) == 1 and "失敗" in notes[0], str(notes[:1]))

    # ---- D. 驗收不過：太短／preset 不對／model_dir 不對
    cases = [("D-short", dict(short=True), "秒"),
             ("D-preset", dict(bad_preset=True), "preset"),
             ("D-model", dict(bad_model=True), "model_dir")]
    for name, kw, want in cases:
        root = new_root(name)
        env = mk_env(root, narrate=mk_ok_narrate(**kw))
        sid = name.lower()
        (root / "sources" / f"{sid}.md").write_text("x\n", encoding="utf-8")
        (root / f"{sid}.req").write_text("{}\n", encoding="utf-8")
        run_once(env)
        txt = (root / f"{sid}.done").read_text(encoding="utf-8").strip()
        check(f"{name} 驗收不過寫 rc=1（原因含「{want}」）",
              txt.startswith("rc=1 ") and want in txt, txt)

    # ---- E. 鎖檔殘留：死 pid 要清掉照做；活 pid 要安靜結束
    rootE = new_root("E")
    envE = mk_env(rootE, narrate=mk_ok_narrate())
    (rootE / "sources" / "stale.md").write_text("x\n", encoding="utf-8")
    (rootE / "stale.req").write_text("{}\n", encoding="utf-8")
    (rootE / "driver.lock").write_text("999999", encoding="utf-8")   # 不存在的 pid
    notes.clear()
    rE = run_once(envE)
    check("E1 殘留鎖（死的 pid）清掉後照樣念完",
          rE == 0 and (rootE / "stale.done").read_text(encoding="utf-8").strip() == "rc=0",
          (rootE / "stale.done").read_text(encoding="utf-8").strip()
          if (rootE / "stale.done").exists() else "沒有 .done")

    rootE2 = new_root("E2")
    envE2 = mk_env(rootE2, narrate=mk_ok_narrate())
    (rootE2 / "sources" / "busy.md").write_text("x\n", encoding="utf-8")
    (rootE2 / "busy.req").write_text("{}\n", encoding="utf-8")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (rootE2 / "driver.lock").write_text(str(child.pid), encoding="utf-8")  # 另一支還活著
        notes.clear()
        rE2 = run_once(envE2)
        check("E2 鎖活著時安靜結束（回 0、不念、不發通知、不動 .done）",
              rE2 == 0 and not (rootE2 / "busy.done").exists() and not notes
              and (rootE2 / "driver.lock").exists(),
              f"rc={rE2} done={(rootE2 / 'busy.done').exists()} notes={len(notes)}")
    finally:
        child.kill()

    # ---- F. 被閘門擋：這一輪結束、不寫 .done（下一輪還要再試）
    rootF = new_root("F")
    envF = mk_env(rootF, narrate=mk_ok_narrate())
    envF.gate_check = lambda env2: (3, "BUSY: another GPU job is running\n  [tts] pid 99 x")
    (rootF / "sources" / "wait.md").write_text("x\n", encoding="utf-8")
    (rootF / "wait.req").write_text("{}\n", encoding="utf-8")
    notes.clear()
    calls = {"n": 0}

    def no_narrate(env2, sid):
        calls["n"] += 1
        return 0
    envF.narrate = no_narrate
    rF = run_once(envF)
    check("F1 被擋：回 0、沒念、沒寫 .done（下一輪再試）",
          rF == 0 and calls["n"] == 0 and not (rootF / "wait.done").exists(),
          f"rc={rF} narrate={calls['n']}")
    check("F2 被擋：不留鎖檔", not (rootF / "driver.lock").exists())

    # ---- G. 沒有 .req：回 0、不發通知
    rootG = new_root("G")
    envG = mk_env(rootG, narrate=mk_ok_narrate())
    notes.clear()
    check("G1 沒有待辦：回 0 且不發通知", run_once(envG) == 0 and not notes, str(notes[:1]))

    # ---- H. 最舊的先、缺文字稿寫 rc=1
    rootH = new_root("H")
    envH = mk_env(rootH, narrate=mk_ok_narrate())
    (rootH / "sources" / "newer.md").write_text("x\n", encoding="utf-8")
    (rootH / "sources" / "older.md").write_text("x\n", encoding="utf-8")
    (rootH / "newer.req").write_text("{}\n", encoding="utf-8")
    time.sleep(0.05)
    (rootH / "older.req").write_text("{}\n", encoding="utf-8")
    os.utime(rootH / "older.req", (time.time() - 600, time.time() - 600))
    check("H1 最舊的 .req 先做", pending(envH) == ["older", "newer"], str(pending(envH)))
    (rootH / "sources" / "nosrc.md").unlink() if (rootH / "sources" / "nosrc.md").exists() else None
    (rootH / "nosrc.req").write_text("{}\n", encoding="utf-8")
    os.utime(rootH / "nosrc.req", (time.time() - 900, time.time() - 900))
    notes.clear()
    run_once(envH)
    txtH = (rootH / "nosrc.done").read_text(encoding="utf-8").strip()
    check("H2 缺文字稿：寫 rc=1 且說明找不到文字稿", txtH.startswith("rc=1 ") and "文字稿" in txtH, txtH)
    e = mk_env(new_root("H3"))
    for bad in ("Big.req", "has space.req", ".req", "a.b.req"):
        (e.base / bad).write_text("{}", encoding="utf-8")
    check("H3 不合規的 .req 一律忽略（大小寫、空格、點、裸副檔名）", pending(e) == [], str(pending(e)))

    print("\n=== 自我測試結果 ===")
    for name, good in checks:
        print(f"  {'PASS' if good else 'FAIL'}  {name}")
    n_pass = sum(1 for _n, g in checks if g)
    print(f"  {n_pass}/{len(checks)} 項通過（暫存資料夾 {tmp}）")
    return 0 if state["ok"] else 1


# ---------------------------------------------------------------- 進入點

def _tee_stdout(env: Env) -> None:
    """把自己的 stdout 也寫進 driver_stdout.log（不要在 .cmd 用 >>，會被別的實例鎖住）。"""
    try:
        f = open(env.base / "driver_stdout.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    real_out, real_err = sys.__stdout__, sys.__stderr__

    class Tee:
        def __init__(self, *streams):
            self.streams = [s for s in streams if s is not None]

        def write(self, s):
            for st in self.streams:
                try:
                    st.write(s)
                    st.flush()
                except Exception:                                # noqa: BLE001
                    pass
            return len(s)

        def flush(self):
            for st in self.streams:
                try:
                    st.flush()
                except Exception:                                # noqa: BLE001
                    pass

        def isatty(self):
            return False

    sys.stdout = Tee(real_out, f)
    sys.stderr = Tee(real_err, f)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()

    env = Env()
    env.base.mkdir(parents=True, exist_ok=True)
    env.sources.mkdir(parents=True, exist_ok=True)
    _tee_stdout(env)
    try:
        return run_once(env)
    except BaseException as exc:                                 # noqa: BLE001
        tb = traceback.format_exc()
        try:
            with open(env.base / "driver.log", "a", encoding="utf-8") as f:
                f.write(f"{ts()} 未預期的例外：\n{tb}\n")
        except OSError:
            pass
        try:
            notify_send(env, f"[山崖書院 {TAG}] 驅動中止（{type(exc).__name__}: {exc}）\n"
                             + "\n".join(tb.strip().splitlines()[-5:])[-700:])
        except Exception:                                        # noqa: BLE001
            pass
        print(tb, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
