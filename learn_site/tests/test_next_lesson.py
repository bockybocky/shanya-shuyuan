from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import next_lesson
import server

# autouse 會 mock 通知；此為 import 當下的真身，給 spawn 專測用
_REAL_NOTIFY_DISCORD = next_lesson._notify_discord


@pytest.fixture(autouse=True)
def isolated_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """每個案例使用獨立 job 與 learning 樹，且不留下背景工作。"""
    jobs = tmp_path / "next_lesson_jobs"
    learning = tmp_path / "learning"
    monkeypatch.setattr(next_lesson, "NEXT_LESSON_JOBS", jobs)
    monkeypatch.setattr(next_lesson, "NEXT_LESSON_ENV", tmp_path / ".env")
    monkeypatch.setattr(next_lesson, "LEARNING", learning)
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", None)
    next_lesson._RECOVERED_ROOTS.clear()
    next_lesson._JOB_PROCS.clear()
    monkeypatch.delenv("NEXT_LESSON_DAILY_CAP", raising=False)
    # 測試預設不真的打 Discord（專測 notify 的案例會自行覆蓋）
    monkeypatch.setattr(next_lesson, "_notify_discord", lambda _msg: None)
    yield jobs, learning
    next_lesson._RECOVERED_ROOTS.clear()
    next_lesson._JOB_PROCS.clear()


def _write_job(
    jobs: Path,
    job_id: str,
    *,
    topic: str = "demo",
    state: str = "generating",
    phase: str = "A",
) -> Path:
    job_dir = jobs / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "job.json").write_text(
        json.dumps(
            {
                "topic": topic,
                "source_type": "lessons",
                "state": state,
                "phase": phase,
                "created_at": datetime.now().astimezone().isoformat(),
                "daily_date": next_lesson._today_key(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return job_dir


def _prepare_topic(learning: Path, topic: str = "demo") -> Path:
    lessons = learning / topic / "lessons"
    lessons.mkdir(parents=True)
    (lessons / "0001-first.html").write_text("<main>第一課</main>", encoding="utf-8")
    (learning / topic / "learning-records").mkdir()
    return lessons


def _completed(stdout: str = "完成") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["claude"], 0, stdout, "")


def _wait_for_terminal(topic: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = next_lesson.get_status(topic)
        # 合約 state：awaiting_answers；相容舊名 questions_pending
        if status["state"] in {
            "done",
            "error",
            "awaiting_answers",
            "questions_pending",
        }:
            return status
        time.sleep(0.01)
    pytest.fail("下一課背景 job 未在期限內完成")


def test_start_rejects_topic_without_source(isolated_roots, monkeypatch):
    jobs, _learning = isolated_roots
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "none", "sections": []},
    )

    result = next_lesson.start_job("empty-topic")

    assert result == {"error": "no_source", "http_status": 400}
    assert not jobs.exists()


def test_global_in_flight_job_returns_busy(isolated_roots, monkeypatch):
    jobs, _learning = isolated_roots
    job_id = "existing-job"
    _write_job(jobs, job_id, topic="other-topic", state="questions_pending")
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    result = next_lesson.start_job("demo")

    assert result == {"error": "busy", "http_status": 409}


def test_daily_cap_returns_429(isolated_roots, monkeypatch):
    jobs, _learning = isolated_roots
    jobs.mkdir(parents=True)
    monkeypatch.setenv("NEXT_LESSON_DAILY_CAP", "2")
    (jobs / "daily_count.json").write_text(
        json.dumps({next_lesson._today_key(): 2}), encoding="utf-8"
    )
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    result = next_lesson.start_job("demo")

    assert result == {"error": "daily_cap", "http_status": 429}


@pytest.mark.parametrize(
    "question_payload",
    [
        {"questions": [{"id": 1, "text": "不需回答"}], "skip": True},
        {"questions": [], "skip": False},
    ],
    ids=["skip-true", "empty-questions"],
)
def test_phase_a_skip_or_empty_questions_goes_directly_to_phase_b(
    isolated_roots, monkeypatch, question_payload
):
    jobs, learning = isolated_roots
    lessons = _prepare_topic(learning)
    calls: list[int] = []
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_invoke(prompt: str, *, topic: str, timeout: int, **_kw):
        calls.append(timeout)
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps(question_payload, ensure_ascii=False), encoding="utf-8"
            )
        else:
            assert "無題直產" in prompt
            lesson = lessons / "0002-generated.html"
            lesson.write_text("<main>下一課</main>", encoding="utf-8")
            future = time.time() + 1
            os.utime(lesson, (future, future))
            (job_dir / "result.json").write_text(
                json.dumps({"lesson_file": lesson.name}), encoding="utf-8"
            )
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_invoke)

    started = next_lesson.start_job("demo")
    status = _wait_for_terminal("demo")

    assert started["http_status"] == 202
    assert status["state"] == "done"
    assert status["result"] == {
        "lesson_file": "0002-generated.html",
        "url": "/demo/0002-generated.html",
    }
    assert calls == [next_lesson.PHASE_A_TIMEOUT, next_lesson.PHASE_B_TIMEOUT]
    assert not (jobs / started["job_id"] / "answers.json").exists()


def test_claimed_result_without_landed_lesson_becomes_error(
    isolated_roots, monkeypatch
):
    jobs, learning = isolated_roots
    _prepare_topic(learning)
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_invoke(_prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            payload = {"questions": [], "skip": True}
            (job_dir / "questions.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
        else:
            (job_dir / "result.json").write_text(
                json.dumps({"lesson_file": "0002-missing.html"}), encoding="utf-8"
            )
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_invoke)

    next_lesson.start_job("demo")
    status = _wait_for_terminal("demo")

    assert status["state"] == "error"
    assert "CC 宣稱完成但檔案未落地" in status["error"]


def test_missing_receipt_recovers_from_single_fresh_lesson(
    isolated_roots, monkeypatch
):
    """CC 忘寫 result.json 但恰好一個新課檔落地 → 後備偵測回復為 done（2026-07-12 e2e 實戰坑）。"""
    jobs, learning = isolated_roots
    _prepare_topic(learning)
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_invoke(_prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps({"questions": [], "skip": True}), encoding="utf-8"
            )
        else:
            # 產了課，但沒寫 result.json 收據；mtime 往後撥 5 秒模擬真實產課耗時，
            # 避開「同毫秒寫入 mtime 不嚴格大於 started_at」的測試假陰性。
            lesson = learning / "demo" / "lessons" / "0002-fresh.html"
            lesson.write_text("<html>ok</html>", encoding="utf-8")
            future = time.time() + 5
            os.utime(lesson, (future, future))
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_invoke)

    next_lesson.start_job("demo")
    status = _wait_for_terminal("demo")

    assert status["state"] == "done"
    assert status["result"]["lesson_file"] == "0002-fresh.html"


def test_restart_marks_nonterminal_job_as_error(isolated_roots):
    jobs, _learning = isolated_roots
    job_id = "interrupted-job"
    job_dir = _write_job(jobs, job_id, state="generating", phase="B")

    recovered = next_lesson._recover_stale_jobs()
    status = next_lesson.get_status("demo")

    persisted = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    assert recovered == 1
    assert persisted["state"] == "error"
    assert persisted["error"] == "伺服器重啟，任務中斷"
    assert status["state"] == "error"
    assert status["job_id"] == job_id


def test_submit_answers_rejects_mismatched_job_and_wrong_state(
    isolated_roots, monkeypatch
):
    jobs, _learning = isolated_roots
    job_id = "current-job"
    job_dir = _write_job(jobs, job_id, state="generating")
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))

    mismatch = next_lesson.submit_answers("demo", "other-job", [])
    wrong_state = next_lesson.submit_answers("demo", job_id, [])

    assert mismatch["http_status"] == 409
    assert "job_id" in mismatch["error"]
    assert wrong_state["http_status"] == 409
    assert "questions_pending" in wrong_state["error"]
    assert not (job_dir / "answers.json").exists()


def test_claude_command_uses_accept_edits_without_dangerous_flag(monkeypatch):
    executable = "claude"
    monkeypatch.setattr(next_lesson, "_resolve_cli", lambda name: executable)

    command = next_lesson._build_cli_command()

    assert command[0] == executable
    # prompt 不在 argv（走 stdin，避 .cmd shim 多行中文卡死）
    assert command[1] == "-p"
    assert "備課" not in " ".join(command)
    assert "--permission-mode" in command
    permission_index = command.index("--permission-mode")
    assert command[permission_index + 1] == "acceptEdits"
    assert not any("dangerously-skip-permissions" in part for part in command)


# ── FastAPI TestClient 整合測試（經 server.py HTTP 層）──────────────────────


def _auth_headers() -> dict[str, str]:
    return {"X-Page-Token": server._page_token()}


def _wait_http_terminal(
    client: TestClient, topic: str, headers: dict[str, str], timeout: float = 3.0
) -> dict:
    """經 HTTP status 端點輪詢，直到 done / error / awaiting_answers。"""
    deadline = time.monotonic() + timeout
    last_body: dict | None = None
    while time.monotonic() < deadline:
        response = client.get(
            f"/lessonapi/{topic}/next/status", headers=headers
        )
        assert response.status_code == 200, (
            f"status 輪詢 HTTP 失敗：{response.status_code} body={response.text}"
        )
        body = response.json()
        last_body = body
        assert "http_status" not in body, (
            f"status 回應不應洩漏 http_status：{body}"
        )
        if body.get("state") in {
            "done",
            "error",
            "awaiting_answers",
            "questions_pending",
        }:
            return body
        time.sleep(0.01)
    pytest.fail(
        f"HTTP 輪詢下一課狀態逾時（最後狀態={last_body}）"
    )


def test_http_full_flow_start_questions_answers_done(isolated_roots, monkeypatch):
    """完整一輪：start → questions_pending → answers → done，全程走 HTTP。"""
    jobs, learning = isolated_roots
    lessons = _prepare_topic(learning, "demo")
    expected_questions = [
        {"id": 1, "text": "上一課重點是什麼？"},
        {"id": 2, "text": "你還卡在哪裡？"},
    ]
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_invoke(prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps(
                    {"questions": expected_questions, "skip": False},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        else:
            lesson = lessons / "0002-http-flow.html"
            lesson.write_text("<main>HTTP 整合測試課</main>", encoding="utf-8")
            future = time.time() + 1
            os.utime(lesson, (future, future))
            (job_dir / "result.json").write_text(
                json.dumps({"lesson_file": lesson.name}, ensure_ascii=False),
                encoding="utf-8",
            )
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_invoke)

    client = TestClient(server.app)
    headers = _auth_headers()

    start = client.post("/lessonapi/demo/next/start", headers=headers)
    assert start.status_code == 202, (
        f"start 應回 202，實際 {start.status_code} body={start.text}"
    )
    start_body = start.json()
    assert "http_status" not in start_body, (
        f"start 回應不得含 http_status（簽名修法關鍵）：{start_body}"
    )
    assert "job_id" in start_body and start_body.get("state") == "generating", (
        f"start body 缺 job_id 或 state 不對：{start_body}"
    )
    job_id = start_body["job_id"]

    pending = _wait_http_terminal(client, "demo", headers)
    assert pending["state"] == "awaiting_answers", (
        f"階段 A 後應為 awaiting_answers（合約），實際 {pending}"
    )
    assert pending.get("questions") == expected_questions, (
        f"status 回傳的 questions 與寫入的不一致：{pending.get('questions')}"
    )
    assert pending.get("progress_message") == "等你作答"
    assert "elapsed_seconds" in pending
    assert pending.get("lesson_url") is None

    answers_payload = {
        "job_id": job_id,
        "answers": [
            {"id": 1, "text": "重點是整合測試"},
            {"id": 2, "text": "卡在 HTTP 層轉發"},
        ],
    }
    answers = client.post(
        "/lessonapi/demo/next/answers",
        headers=headers,
        json=answers_payload,
    )
    assert answers.status_code == 202, (
        f"answers 應回 202，實際 {answers.status_code} body={answers.text}"
    )
    answers_body = answers.json()
    assert "http_status" not in answers_body, (
        f"answers 回應不得含 http_status：{answers_body}"
    )
    assert answers_body == {"state": "generating"}, (
        f"answers body 應為 state=generating：{answers_body}"
    )

    done = _wait_http_terminal(client, "demo", headers)
    assert done["state"] == "done", f"階段 B 後應為 done，實際 {done}"
    assert done.get("result", {}).get("url") == "/demo/0002-http-flow.html", (
        f"result.url 格式不符：{done.get('result')}"
    )
    assert done["result"].get("lesson_file") == "0002-http-flow.html", (
        f"result.lesson_file 不符：{done.get('result')}"
    )
    assert done.get("lesson_url") == (
        "https://learn.example.com/demo/0002-http-flow.html"
    ), f"lesson_url 合約不符：{done.get('lesson_url')}"


def test_http_unauthorized_returns_401(isolated_roots):
    """三個端點在缺 token 或假 token 時皆回 401，且 body 有 error。"""
    client = TestClient(server.app)
    cases = [
        ("POST", "/lessonapi/demo/next/start", None),
        ("GET", "/lessonapi/demo/next/status", None),
        ("POST", "/lessonapi/demo/next/answers", {"job_id": "x", "answers": []}),
    ]
    for method, path, json_body in cases:
        if method == "POST":
            response = client.post(path, json=json_body)
        else:
            response = client.get(path)
        assert response.status_code == 401, (
            f"{method} {path} 無 token 應回 401，實際 {response.status_code} "
            f"body={response.text}"
        )
        body = response.json()
        assert "error" in body, (
            f"{method} {path} 401 body 應有 error：{body}"
        )

    bad_headers = {"X-Page-Token": "not-a-valid-token"}
    for method, path, json_body in cases:
        if method == "POST":
            response = client.post(path, headers=bad_headers, json=json_body)
        else:
            response = client.get(path, headers=bad_headers)
        assert response.status_code == 401, (
            f"{method} {path} 假 token 應回 401，實際 {response.status_code} "
            f"body={response.text}"
        )
        assert "error" in response.json(), (
            f"{method} {path} 假 token 401 body 應有 error：{response.json()}"
        )


def test_http_start_returns_409_when_busy(isolated_roots, monkeypatch):
    """全域已有 in-flight job 時，HTTP start 回 409 busy。"""
    jobs, _learning = isolated_roots
    job_id = "existing-http-job"
    _write_job(jobs, job_id, topic="other-topic", state="questions_pending")
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    client = TestClient(server.app)
    response = client.post(
        "/lessonapi/demo/next/start", headers=_auth_headers()
    )
    assert response.status_code == 409, (
        f"busy 時 start 應回 409，實際 {response.status_code} body={response.text}"
    )
    body = response.json()
    assert "http_status" not in body, f"409 回應不應含 http_status：{body}"
    assert body.get("error") == "busy", f"error 應為 busy：{body}"


def test_http_start_returns_429_when_daily_cap(isolated_roots, monkeypatch):
    """當日額度已滿時，HTTP start 回 429 daily_cap。"""
    jobs, _learning = isolated_roots
    jobs.mkdir(parents=True)
    monkeypatch.setenv("NEXT_LESSON_DAILY_CAP", "2")
    (jobs / "daily_count.json").write_text(
        json.dumps({next_lesson._today_key(): 2}), encoding="utf-8"
    )
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    client = TestClient(server.app)
    response = client.post(
        "/lessonapi/demo/next/start", headers=_auth_headers()
    )
    assert response.status_code == 429, (
        f"daily_cap 時 start 應回 429，實際 {response.status_code} "
        f"body={response.text}"
    )
    body = response.json()
    assert "http_status" not in body, f"429 回應不應含 http_status：{body}"
    assert body.get("error") == "daily_cap", f"error 應為 daily_cap：{body}"


def test_http_start_returns_400_when_no_source(isolated_roots, monkeypatch):
    """主題無 source 時，HTTP start 回 400 no_source。"""
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "none", "sections": []},
    )

    client = TestClient(server.app)
    response = client.post(
        "/lessonapi/empty-topic/next/start", headers=_auth_headers()
    )
    assert response.status_code == 400, (
        f"no_source 時 start 應回 400，實際 {response.status_code} "
        f"body={response.text}"
    )
    body = response.json()
    assert "http_status" not in body, f"400 回應不應含 http_status：{body}"
    assert body.get("error") == "no_source", f"error 應為 no_source：{body}"


# ── 進度回報 / stats ETA / 看門狗 / Discord（spec v1 Codex lane）──────────


def test_status_contract_fields_for_phase_b_in_flight(isolated_roots, monkeypatch):
    """手造 phaseB 進行中 job → status 回合約 JSON（elapsed/eta 合理）。"""
    jobs, _learning = isolated_roots
    job_id = "phaseb-inflight"
    job_dir = _write_job(jobs, job_id, state="generating", phase="B")
    started = datetime.now().astimezone().isoformat()
    job_path = job_dir / "job.json"
    payload = json.loads(job_path.read_text(encoding="utf-8"))
    payload.update(
        {
            "phase_started_at": started,
            "progress_message": "Opus 寫課中",
        }
    )
    job_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    (job_dir / "phaseB.log").write_text("[start]\n", encoding="utf-8")
    # 歷史中位數：200 → eta_seconds=200
    (jobs / "stats.json").write_text(
        json.dumps({"A": [90], "B": [100, 200, 300]}), encoding="utf-8"
    )
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))

    status = next_lesson.get_status("demo")

    assert status["state"] == "phaseB"
    assert status["phase"] == "B"
    assert status["progress_message"] == "Opus 寫課中"
    assert isinstance(status["elapsed_seconds"], int)
    assert status["elapsed_seconds"] >= 0
    assert status["eta_seconds"] == 200
    assert status["lesson_url"] is None
    assert status["error"] is None
    assert status["job_id"] == job_id


def test_status_done_lesson_url_and_default_eta(isolated_roots, monkeypatch):
    """手造 done job → lesson_url 正確；無 stats 時 A/B 用預設 ETA。"""
    jobs, learning = isolated_roots
    _prepare_topic(learning)
    job_id = "done-job"
    job_dir = _write_job(jobs, job_id, state="done", phase="B")
    (job_dir / "result.json").write_text(
        json.dumps({"lesson_file": "0002-done.html"}), encoding="utf-8"
    )
    payload = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    payload.update(
        {
            "progress_message": "完成",
            "phase_started_at": datetime.now().astimezone().isoformat(),
        }
    )
    (job_dir / "job.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))

    status = next_lesson.get_status("demo")

    assert status["state"] == "done"
    assert status["lesson_url"] == (
        "https://learn.example.com/demo/0002-done.html"
    )
    assert status["result"]["lesson_file"] == "0002-done.html"
    # 無歷史時預設
    assert next_lesson._eta_seconds_for_phase("A") == 90
    assert next_lesson._eta_seconds_for_phase("B") == 300


def test_stale_phase_b_log_watchdog_marks_error(isolated_roots, monkeypatch):
    """手造 stale job（log mtime 舊）→ 看門狗標 error=產課逾時。"""
    jobs, _learning = isolated_roots
    job_id = "stale-b"
    job_dir = _write_job(jobs, job_id, state="generating", phase="B")
    payload = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    payload.update(
        {
            "progress_message": "Opus 寫課中",
            "phase_started_at": datetime.now().astimezone().isoformat(),
        }
    )
    (job_dir / "job.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    log_path = job_dir / "phaseB.log"
    log_path.write_text("[start] old\n", encoding="utf-8")
    old = time.time() - (next_lesson.PHASE_B_STALL_SECONDS + 30)
    os.utime(log_path, (old, old))
    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", job_id)
    next_lesson._RECOVERED_ROOTS.add(str(jobs.resolve()))

    killed: list[int] = []

    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(
        next_lesson,
        "_kill_process_tree",
        lambda proc: killed.append(proc.pid),
    )
    next_lesson._JOB_PROCS[job_id] = _FakeProc()  # type: ignore[assignment]

    status = next_lesson.get_status("demo")

    assert status["state"] == "error"
    assert status["error"] == "產課逾時"
    assert killed == [4242]
    persisted = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    assert persisted["state"] == "error"
    assert persisted["error"] == "產課逾時"


def test_phase_complete_appends_stats_rolling_20(isolated_roots, monkeypatch):
    """每個 phase 完成把耗時 append 進 stats.json（滾動 20 筆）。"""
    jobs, learning = isolated_roots
    lessons = _prepare_topic(learning)
    # 先塞 20 筆 B，完成後應仍為 20 且含新值
    (jobs).mkdir(parents=True, exist_ok=True)
    (jobs / "stats.json").write_text(
        json.dumps({"A": list(range(20)), "B": list(range(20))}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_invoke(_prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps({"questions": [], "skip": True}), encoding="utf-8"
            )
        else:
            lesson = lessons / "0002-stats.html"
            lesson.write_text("<main>stats</main>", encoding="utf-8")
            future = time.time() + 1
            os.utime(lesson, (future, future))
            (job_dir / "result.json").write_text(
                json.dumps({"lesson_file": lesson.name}), encoding="utf-8"
            )
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_invoke)

    next_lesson.start_job("demo")
    status = _wait_for_terminal("demo")
    assert status["state"] == "done"

    stats = json.loads((jobs / "stats.json").read_text(encoding="utf-8"))
    assert len(stats["A"]) == 20
    assert len(stats["B"]) == 20
    # 舊的 0 應被滾掉
    assert 0 not in stats["A"]
    assert 0 not in stats["B"]


def test_discord_notify_messages_on_done_and_fail(isolated_roots, monkeypatch):
    """完成／失敗呼叫 discord_notify 訊息格式（fire-and-forget 本體）。"""
    jobs, learning = isolated_roots
    lessons = _prepare_topic(learning)
    messages: list[str] = []
    monkeypatch.setattr(
        next_lesson, "_notify_discord", lambda msg: messages.append(msg)
    )
    monkeypatch.setattr(
        next_lesson,
        "get_toc",
        lambda topic: {"topic": topic, "source": "lessons", "sections": []},
    )

    def fake_ok(_prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps({"questions": [], "skip": True}), encoding="utf-8"
            )
        else:
            lesson = lessons / "0002-notify.html"
            lesson.write_text("<main>ok</main>", encoding="utf-8")
            future = time.time() + 1
            os.utime(lesson, (future, future))
            (job_dir / "result.json").write_text(
                json.dumps({"lesson_file": lesson.name}), encoding="utf-8"
            )
        return _completed()

    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_ok)
    next_lesson.start_job("demo")
    done = _wait_for_terminal("demo")
    assert done["state"] == "done"
    assert any(m.startswith("🎓 珍珍備課完成：demo《0002-notify.html》") for m in messages)
    assert any("https://learn.example.com/demo/0002-notify.html" in m for m in messages)

    messages.clear()

    def fake_fail(_prompt: str, *, topic: str, timeout: int, **_kw):
        job_dir = jobs / str(next_lesson._CURRENT_JOB_ID)
        if timeout == next_lesson.PHASE_A_TIMEOUT:
            (job_dir / "questions.json").write_text(
                json.dumps({"questions": [], "skip": True}), encoding="utf-8"
            )
        else:
            raise RuntimeError("模擬產課炸掉")
        return _completed()

    monkeypatch.setattr(next_lesson, "_CURRENT_JOB_ID", None)
    next_lesson._RECOVERED_ROOTS.clear()
    # 重置額度
    if (jobs / "daily_count.json").is_file():
        (jobs / "daily_count.json").unlink()
    monkeypatch.setattr(next_lesson, "_invoke_claude", fake_fail)
    next_lesson.start_job("demo")
    err = _wait_for_terminal("demo")
    assert err["state"] == "error"
    assert any(m.startswith("⚠️ 珍珍備課失敗：demo｜") for m in messages)
    assert any("聊天窗可重試" in m for m in messages)


def test_notify_discord_spawns_subprocess(monkeypatch):
    """_notify_discord 以 fire-and-forget Popen 呼叫 discord_notify.py。"""
    calls: list[dict] = []

    class _P:
        def __init__(self, *args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(next_lesson.subprocess, "Popen", _P)
    real = Path.home() / "scripts" / "discord_notify.py"
    assert real.is_file(), f"discord_notify.py 應存在：{real}"
    monkeypatch.setattr(next_lesson, "DISCORD_NOTIFY_SCRIPT", real)

    _REAL_NOTIFY_DISCORD("[TEST] 珍珍進度通知 smoke")

    assert len(calls) == 1
    kwargs = calls[0]["kwargs"]
    cmd = kwargs.get("args") or (calls[0]["args"][0] if calls[0]["args"] else None)
    assert cmd is not None
    assert str(real) in [str(x) for x in cmd]
    assert "[TEST] 珍珍進度通知 smoke" in cmd
    assert kwargs.get("stdin") is next_lesson.subprocess.DEVNULL
