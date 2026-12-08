import json
import os
import time
from pathlib import Path

import pytest

import learn_audio


@pytest.fixture(autouse=True)
def clear_jobs():
    with learn_audio._LOCK:
        learn_audio._JOBS.clear()
    yield
    with learn_audio._LOCK:
        learn_audio._JOBS.clear()


@pytest.fixture
def lesson_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(learn_audio, "LEARNING", tmp_path)
    topic = "demo"
    lesson = "0001-x.html"
    lessons = tmp_path / topic / "lessons"
    lessons.mkdir(parents=True)
    (lessons / lesson).write_text(
        "<html><body><main>Long enough teaching text for local audio.</main></body></html>",
        encoding="utf-8",
    )
    return topic, lesson, lessons


def _atomic_stub(payload):
    def generate(topic, lesson):
        final = learn_audio._out_mp3(topic, lesson)
        temporary = Path(str(final) + ".tmp")
        temporary.write_bytes(payload)
        os.replace(temporary, final)
        return final

    return generate


def _wait_for_job(topic, lesson, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = learn_audio.status(topic, lesson)
        if current["state"] != "generating":
            return current
        time.sleep(0.01)
    pytest.fail("background audio job did not finish")


def _assert_schema(result):
    assert set(result) == {
        "state",
        "engine",
        "url",
        "managed",
        "notebooklm_available",
        "needs_force",
        "error",
    }


def test_t1_to_t4_generate_force_replace_and_restart_fallback(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    local_bytes = b"local-audio" * 200
    notebooklm_bytes = b"notebooklm-audio" * 200
    monkeypatch.setattr(learn_audio, "_gen_local", _atomic_stub(local_bytes))
    monkeypatch.setattr(learn_audio, "_gen_notebooklm", _atomic_stub(notebooklm_bytes))

    started = learn_audio.start_generate(topic, lesson, "local")
    _assert_schema(started)
    assert started["state"] == "generating"
    ready = _wait_for_job(topic, lesson)
    mp3 = lessons / "0001-x.mp3"
    sidecar = lessons / "0001-x.audio.json"
    assert mp3.read_bytes() == local_bytes
    assert json.loads(sidecar.read_text(encoding="utf-8"))["engine"] == "local"
    assert ready["state"] == "ready"
    assert ready["engine"] == "local"
    assert ready["managed"] is True

    before = mp3.read_bytes()
    needs_force = learn_audio.start_generate(topic, lesson, "notebooklm", force=False)
    _assert_schema(needs_force)
    assert needs_force["state"] == "ready"
    assert needs_force["needs_force"] is True
    assert mp3.read_bytes() == before

    forced = learn_audio.start_generate(topic, lesson, "notebooklm", force=True)
    _assert_schema(forced)
    assert forced["state"] == "generating"
    assert forced["url"].endswith("/0001-x.mp3")
    ready = _wait_for_job(topic, lesson)
    assert mp3.read_bytes() == notebooklm_bytes
    assert json.loads(sidecar.read_text(encoding="utf-8"))["engine"] == "notebooklm"
    assert ready["engine"] == "notebooklm"

    with learn_audio._LOCK:
        learn_audio._JOBS.clear()
    restarted = learn_audio.status(topic, lesson)
    _assert_schema(restarted)
    assert restarted["state"] == "ready"
    assert restarted["engine"] == "notebooklm"


def test_t5_external_prefix_mp3_is_protected(lesson_tree):
    topic, lesson, lessons = lesson_tree
    external = lessons / "0001-audio-foo.mp3"
    original = b"externally imported podcast"
    external.write_bytes(original)

    current = learn_audio.status(topic, lesson)
    _assert_schema(current)
    assert current["state"] == "ready"
    assert current["managed"] is False
    assert current["url"].endswith("/0001-audio-foo.mp3")

    generated = learn_audio.start_generate(topic, lesson, "local")
    deleted = learn_audio.delete_mp3(topic, lesson)
    for result in (generated, deleted):
        _assert_schema(result)
        assert result["state"] == "error"
        assert "\u5916\u90e8" in result["error"]
    assert external.exists()
    assert external.read_bytes() == original
    assert not (lessons / "0001-x.mp3").exists()


def test_t6_failed_force_keeps_old_mp3_and_cleans_temporary(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    mp3 = lessons / "0001-x.mp3"
    old_bytes = b"known-good-old-audio"
    mp3.write_bytes(old_bytes)
    (lessons / "0001-x.audio.json").write_text(
        json.dumps({"engine": "local", "mp3": mp3.name}), encoding="utf-8"
    )

    def fail_after_partial_write(topic, lesson):
        Path(str(learn_audio._out_mp3(topic, lesson)) + ".tmp").write_bytes(b"partial")
        raise RuntimeError("\u6a21\u64ec\u7522\u751f\u5931\u6557")

    monkeypatch.setattr(learn_audio, "_gen_notebooklm", fail_after_partial_write)
    result = learn_audio.start_generate(topic, lesson, "notebooklm", force=True)
    assert result["state"] == "generating"
    failed = _wait_for_job(topic, lesson)

    _assert_schema(failed)
    assert failed["state"] == "error"
    assert failed["url"].endswith("/0001-x.mp3")
    assert mp3.read_bytes() == old_bytes
    assert not list(lessons.glob("*.tmp"))


def test_t7_notebook_metadata_survives_local_force_and_delete(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    mp3 = lessons / "0001-x.mp3"
    mp3.write_bytes(b"old-notebooklm-audio")
    sidecar = lessons / "0001-x.audio.json"
    sidecar.write_text(
        json.dumps(
            {
                "engine": "notebooklm",
                "mp3": mp3.name,
                "generated_at": "2026-01-01T00:00:00+08:00",
                "notebook": "notebook-123",
                "source": "0001-source.audiosrc.txt",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(learn_audio, "_gen_local", _atomic_stub(b"new-local-audio"))

    assert learn_audio.start_generate(topic, lesson, "local", force=True)["state"] == "generating"
    assert _wait_for_job(topic, lesson)["state"] == "ready"
    after_force = json.loads(sidecar.read_text(encoding="utf-8"))
    assert after_force["notebook"] == "notebook-123"
    assert after_force["source"] == "0001-source.audiosrc.txt"
    assert after_force["engine"] == "local"

    deleted = learn_audio.delete_mp3(topic, lesson)
    _assert_schema(deleted)
    assert deleted["state"] == "none"
    after_delete = json.loads(sidecar.read_text(encoding="utf-8"))
    assert after_delete == {
        "notebook": "notebook-123",
        "source": "0001-source.audiosrc.txt",
    }


def test_t8_same_engine_without_force_is_idempotent(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    mp3 = lessons / "0001-x.mp3"
    original = b"already-generated-local-audio"
    mp3.write_bytes(original)
    (lessons / "0001-x.audio.json").write_text(
        json.dumps({"engine": "local", "mp3": mp3.name}), encoding="utf-8"
    )

    def should_not_run(topic, lesson):
        pytest.fail("same engine without force must not regenerate")

    monkeypatch.setattr(learn_audio, "_gen_local", should_not_run)
    result = learn_audio.start_generate(topic, lesson, "local", force=False)
    _assert_schema(result)
    assert result["state"] == "ready"
    assert result["needs_force"] is False
    assert mp3.read_bytes() == original


def test_notebooklm_partial_output_never_replaces_final(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    final = lessons / "0001-x.mp3"
    original = b"old-valid-audio"
    final.write_bytes(original)
    monkeypatch.setattr(learn_audio, "_notebook_id", lambda _topic, _lesson: "notebook-123")

    class Result:
        stdout = ""
        stderr = "interrupted download"

    def partial_run(command, **kwargs):
        output = Path(command[command.index("--out") + 1])
        output.write_bytes(b"partial")
        return Result()

    monkeypatch.setattr(learn_audio.subprocess, "run", partial_run)
    with pytest.raises(RuntimeError, match="NotebookLM"):
        learn_audio._gen_notebooklm(topic, lesson)

    assert final.read_bytes() == original
    assert not Path(str(final) + ".tmp").exists()


def _edge_offline(_text, _dest):
    raise OSError("模擬連不上微軟")


def test_local_ffmpeg_failure_never_replaces_final(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    final = lessons / "0001-x.mp3"
    original = b"old-valid-audio"
    final.write_bytes(original)
    workdir = lessons / "sapi-work"
    workdir.mkdir()
    monkeypatch.setattr(learn_audio.tempfile, "mkdtemp", lambda **_kwargs: str(workdir))
    monkeypatch.setattr(
        learn_audio,
        "_extract_teaching_text",
        lambda _topic, _lesson: "足夠長度的本機朗讀測試內容，確認失敗時不會覆蓋正式音訊。",
    )
    monkeypatch.setattr(learn_audio, "_edge_tts_mp3", _edge_offline)

    class Result:
        returncode = 1
        stderr = "模擬轉檔失敗"

    def failed_ffmpeg(command, **_kwargs):
        if command[0] == "powershell":
            (workdir / "out.wav").write_bytes(b"wav" * 400)
            return Result()
        assert command[0] == "ffmpeg"
        assert command[-3:-1] == ["-f", "mp3"]
        Path(command[-1]).write_bytes(b"partial")
        return Result()

    monkeypatch.setattr(learn_audio.subprocess, "run", failed_ffmpeg)
    with pytest.raises(RuntimeError, match="ffmpeg"):
        learn_audio._gen_local(topic, lesson)

    assert final.read_bytes() == original
    assert not Path(str(final) + ".tmp").exists()


def test_generating_job_blocks_competing_generate_and_delete(lesson_tree):
    topic, lesson, lessons = lesson_tree
    mp3 = lessons / "0001-x.mp3"
    original = b"old-audio-stays-playable"
    mp3.write_bytes(original)
    with learn_audio._LOCK:
        learn_audio._JOBS[(topic, lesson)] = {
            "state": "generating",
            "engine": "local",
            "ts": time.time(),
        }

    competing = learn_audio.start_generate(
        topic,
        lesson,
        "notebooklm",
        force=True,
    )
    deleted = learn_audio.delete_mp3(topic, lesson)

    for result in (competing, deleted):
        _assert_schema(result)
        assert result["state"] == "generating"
        assert result["engine"] == "local"
        assert result["url"].endswith("/0001-x.mp3")
    assert mp3.read_bytes() == original


def test_kelly33_id_is_ascii_even_with_chinese_lesson():
    import re

    kid = learn_audio._kelly_id("Embedded Computing/測試", "0001-第一步不是寫程式.html")
    assert re.fullmatch(r"[a-z0-9_-]+", kid)
    assert "第一步" not in kid
    assert "__" in kid


def test_kelly33_submit_order_md_then_req_and_force_deletes_remote(tmp_path, monkeypatch):
    monkeypatch.setattr(learn_audio, "LEARNING", tmp_path)
    learn_audio._KELLY_LAST_CHECK.clear()
    topic = "embedded-wolf"
    lesson = "0001-第一步不是寫程式.html"
    lessons = tmp_path / topic / "lessons"
    lessons.mkdir(parents=True)
    (lessons / lesson).write_text(
        "<html><body><main><p>這是一段足夠長度的中文課文內容，用來測試 kelly3.3 送出順序。</p>"
        "<div class='life'>生活對照</div><div class='action'>本週一個行動</div>"
        "<div class='mut'>回頭修估計</div>"
        "<table><tr><th>甲</th><th>乙</th></tr><tr><td>1</td><td>2</td></tr></table>"
        "</main></body></html>",
        encoding="utf-8",
    )

    calls = []

    class Res:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        assert kwargs.get("timeout") == 60
        calls.append(cmd)
        return Res()

    monkeypatch.setattr(learn_audio.subprocess, "run", fake_run)

    started = learn_audio.start_generate(topic, lesson, "kelly33", force=True)
    _assert_schema(started)
    assert started["state"] == "generating"
    assert started["engine"] == "kelly33"

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if len(calls) >= 3:
            break
        time.sleep(0.01)

    assert len(calls) == 3
    assert calls[0][0] == "ssh"
    assert ".done" in calls[0][-1] and "_k33.mp3" in calls[0][-1]
    assert calls[1][0] == "scp"
    assert calls[1][-1].endswith(".md") and "/sources/" in calls[1][-1]
    assert calls[2][0] == "scp"
    assert calls[2][-1].endswith(".req")
    assert "第一步" not in calls[1][-1]
    assert "第一步" not in calls[2][-1]

    sc = json.loads((lessons / "0001-第一步不是寫程式.audio.json").read_text(encoding="utf-8"))
    assert sc["engine"] == "kelly33"
    assert sc["kelly_id"] == learn_audio._kelly_id(topic, lesson)
    assert isinstance(sc["kelly_submitted_at"], float)


def test_kelly33_restart_recovery_rc0_pull_and_60s_throttle(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    learn_audio._KELLY_LAST_CHECK.clear()
    kid = learn_audio._kelly_id(topic, lesson)
    sidecar = lessons / "0001-x.audio.json"
    sidecar.write_text(
        json.dumps(
            {
                "engine": "kelly33",
                "kelly_id": kid,
                "kelly_submitted_at": time.time() - 120,
            }
        ),
        encoding="utf-8",
    )

    payload = b"kelly33-mp3-data" * 1000  # > 10KB
    ssh_calls = []

    class Res:
        def __init__(self, stdout=""):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    # First poll: not done yet; second poll within 60s must NOT call ssh
    def fake_run_pending(cmd, **kwargs):
        ssh_calls.append(cmd)
        return Res("")

    monkeypatch.setattr(learn_audio.subprocess, "run", fake_run_pending)
    s1 = learn_audio.status(topic, lesson)
    s2 = learn_audio.status(topic, lesson)
    assert s1["state"] == "generating"
    assert s1["engine"] == "kelly33"
    assert s2["state"] == "generating"
    assert len(ssh_calls) == 1

    # Simulate > 60s elapsed and remote finished with rc=0
    learn_audio._KELLY_LAST_CHECK[(topic, lesson)] = time.time() - 61
    cleanup_calls = []

    def fake_run_done(cmd, **kwargs):
        if cmd[0] == "ssh" and "Test-Path" in cmd[-1]:
            return Res(f"rc=0\n__SIZE__={len(payload)}\n")
        if cmd[0] == "scp":
            Path(cmd[-1]).write_bytes(payload)
            return Res("")
        if cmd[0] == "ssh" and "Remove-Item" in cmd[-1]:
            cleanup_calls.append(cmd[-1])
            return Res("")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(learn_audio.subprocess, "run", fake_run_done)
    ready = learn_audio.status(topic, lesson)
    _assert_schema(ready)
    assert ready["state"] == "ready"
    assert ready["engine"] == "kelly33"
    assert (lessons / "0001-x.mp3").read_bytes() == payload
    assert cleanup_calls and f"{kid}.req" in cleanup_calls[0] and f"sources/{kid}.md" in cleanup_calls[0]

    sc_after = json.loads(sidecar.read_text(encoding="utf-8"))
    assert sc_after["engine"] == "kelly33"
    assert sc_after["mp3"] == "0001-x.mp3"
    assert "generated_at" in sc_after
    assert "kelly_id" not in sc_after
    assert "kelly_submitted_at" not in sc_after


def test_kelly33_rc1_error_and_delete_cleans_keys(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    learn_audio._KELLY_LAST_CHECK.clear()
    kid = learn_audio._kelly_id(topic, lesson)
    sidecar = lessons / "0001-x.audio.json"
    sidecar.write_text(
        json.dumps(
            {
                "engine": "kelly33",
                "kelly_id": kid,
                "kelly_submitted_at": time.time() - 120,
            }
        ),
        encoding="utf-8",
    )

    class Res:
        returncode = 0
        stdout = "rc=1 遠端語音模型載入失敗\n"
        stderr = ""

    monkeypatch.setattr(learn_audio.subprocess, "run", lambda cmd, **kwargs: Res())
    err = learn_audio.status(topic, lesson)
    _assert_schema(err)
    assert err["state"] == "error"
    assert err["engine"] == "kelly33"
    assert "遠端語音模型載入失敗" in err["error"]

    sc_after = json.loads(sidecar.read_text(encoding="utf-8"))
    assert "kelly_id" not in sc_after
    assert "kelly_submitted_at" not in sc_after

    # Also verify delete_mp3 clears kelly_id / kelly_submitted_at
    with learn_audio._LOCK:
        learn_audio._JOBS.clear()
    sidecar.write_text(
        json.dumps({"engine": "kelly33", "kelly_id": kid, "kelly_submitted_at": 12345.0}),
        encoding="utf-8",
    )
    deleted = learn_audio.delete_mp3(topic, lesson)
    assert deleted["state"] == "none"
    sc_del = json.loads(sidecar.read_text(encoding="utf-8"))
    assert "kelly_id" not in sc_del
    assert "kelly_submitted_at" not in sc_del


def test_kelly33_four_hour_timeout(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    learn_audio._KELLY_LAST_CHECK.clear()
    kid = learn_audio._kelly_id(topic, lesson)
    sidecar = lessons / "0001-x.audio.json"
    sidecar.write_text(
        json.dumps(
            {
                "engine": "kelly33",
                "kelly_id": kid,
                "kelly_submitted_at": time.time() - (4 * 3600 + 30),
            }
        ),
        encoding="utf-8",
    )

    class Res:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(learn_audio.subprocess, "run", lambda cmd, **kwargs: Res())
    res = learn_audio.status(topic, lesson)
    _assert_schema(res)
    assert res["state"] == "error"
    assert res["error"] == "本地語音主機 4 小時內沒念完"
    sc_after = json.loads(sidecar.read_text(encoding="utf-8"))
    assert "kelly_id" not in sc_after
    assert "kelly_submitted_at" not in sc_after


def test_kelly33_extract_keeps_bold_inline_and_drops_title(lesson_tree):
    _, _, d = lesson_tree
    (d / "0009-inline.html").write_text(
        "<html><head><title>網頁標題不要念</title></head><body>"
        "<p>書把流程分成五層：<b>需求、規格</b>。之後再談整合的細節。</p></body></html>",
        encoding="utf-8",
    )
    t = learn_audio._extract_kelly_text("demo", "0009-inline.html")
    assert "網頁標題不要念" not in t
    assert "書把流程分成五層：需求、規格。之後再談整合的細節。" in t


def test_kelly33_extract_skips_table_header_and_pauses_after_headings(lesson_tree):
    # 12-08 第 1 堂驗收：表頭被念成「題，你答，書怎麼說，判」，標題接小標念成「薄帶書上說」
    _, _, d = lesson_tree
    (d / "0010-table.html").write_text(
        "<html><body><h2>開場：你答了什麼 vs 書怎麼說</h2><table>"
        "<tr><th>題</th><th>你答</th><th>書怎麼說</th><th>判</th></tr>"
        "<tr><td>1 防鎖死煞車</td><td>乙</td><td>核心是時限</td><td>對</td></tr></table>"
        "<h2>五、時限（你答對的那題，薄帶）</h2><h3>書上說</h3>"
        "<p>嵌入式系統的程序必須滿足時限需求。</p></body></html>",
        encoding="utf-8",
    )
    t = learn_audio._extract_kelly_text("demo", "0010-table.html")
    assert "題，你答" not in t
    assert "1 防鎖死煞車，乙，核心是時限，對。" in t
    assert "開場：你答了什麼 vs 書怎麼說。" in t
    assert "五、時限（你答對的那題，薄帶）。\n書上說。\n" in t
    assert "需求。。" not in t


def test_local_uses_edge_voice_first(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    seen = {}

    def fake_edge(text, dest):
        seen["text"] = text
        Path(dest).write_bytes(b"m" * 2000)

    monkeypatch.setattr(learn_audio, "_edge_tts_mp3", fake_edge)
    monkeypatch.setattr(learn_audio.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不該走 SAPI")))
    out = learn_audio._gen_local(topic, lesson)
    assert out == lessons / "0001-x.mp3" and out.stat().st_size == 2000
    assert "Long enough" in seen["text"]
    assert not Path(str(out) + ".tmp").exists()


def test_local_falls_back_to_sapi_when_edge_fails(lesson_tree, monkeypatch):
    topic, lesson, lessons = lesson_tree
    workdir = lessons / "sapi-ok"
    workdir.mkdir()
    monkeypatch.setattr(learn_audio.tempfile, "mkdtemp", lambda **_k: str(workdir))
    monkeypatch.setattr(learn_audio, "_edge_tts_mp3", _edge_offline)
    calls = []

    class Ok:
        returncode = 0
        stderr = ""

    def fake_run(command, **_k):
        calls.append(command[0])
        if command[0] == "powershell":
            (workdir / "out.wav").write_bytes(b"wav" * 400)
        else:
            Path(command[-1]).write_bytes(b"x" * 1500)
        return Ok()

    monkeypatch.setattr(learn_audio.subprocess, "run", fake_run)
    out = learn_audio._gen_local(topic, lesson)
    assert calls == ["powershell", "ffmpeg"]
    assert out.stat().st_size == 1500
