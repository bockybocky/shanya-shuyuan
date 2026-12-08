# 學習站與本地朗讀

這些程式把 `learning/{book-slug}/lessons/` 的課文做成一個你可以在手機上看的站，並在你按下按鈕之後，請家裡的本地語音主機把該課念成 mp3。

## 這些程式做什麼

- `server.py`：學習站。掃課程根目錄裡的課文 HTML，提供課文頁、音訊狀態、以及「下一課」的備課入口。
- `learn_audio.py`：音訊狀態機。預設引擎可以是本機或線上的快速語音；`kelly33` 這條把課文送到本地語音主機，等 mp3 拉回來。文字不出家門的那條，就是按鈕觸發的這條。
- `book_context.py`：依章節檔或課文檔回答目錄與段落，給課文頁上的全書家教用。課文回傳時拿掉右欄。
- `next_lesson.py`：網站上「下一課」的備課狀態機。`server.py` 有 import 它。
- `../tts_driver/driver_shuyuan.py`：跑在語音主機上。看到工作目錄裡有請求檔才念一篇，情緒標記關閉，避免把課文送去雲端做情緒。
- `../scripts/lesson_source_audit.py`：課文左欄對回膠囊。課末先跑這支，再把連結交給學生。

## 為什麼這樣設計

音訊改成按鈕觸發，是因為念完一堂要比較久，而且學生不一定每堂都要聽。課末自動產檔會把沒人要的課文也送去念。

朗讀文字不出家門：右欄是學生自己的人生對照。送到家裡的語音主機、關掉會外送的情緒標記，mp3 跟課文走同一道門禁。

音訊列只佔一列。播放、產生、刪除排在同一行，字太長就截斷，不把課文正文往下推一截。

## 在你自己的電腦跑

下面的指令都在倉庫根目錄執行。Python 3.10+。

```bash
python -m pip install fastapi uvicorn beautifulsoup4 httpx pytest
```

設環境變數（沒設就用表格裡的預設）。課程目錄請放相對路徑，例如 `./learning`。

```bash
# 啟動學習站（預設埠見 LEARN_SITE_PORT；程式內若仍寫死埠，以你啟動 uvicorn 的參數為準）
python -m uvicorn learn_site.server:app --host 127.0.0.1 --port 8000
```

若直接 `python learn_site/server.py` 而匯入失敗，改在倉庫根目錄用上一行。測試：

```bash
python -m pytest learn_site/tests -q
```

語音主機上，把 `TTS_WORKDIR` 指到與學習站 `KELLY_REMOTE_DIR` 同一個共享目錄，再排程執行：

```bash
python tts_driver/driver_shuyuan.py
```

## 環境變數

| 變數 | 用途 | 預設值 |
|---|---|---|
| `SHUYUAN_ROOT` | 課程根目錄 | `learning` |
| `SHUYUAN_CHAT_LOG` | 站內問答紀錄目錄 | `var/learn_chat` |
| `SHUYUAN_BRIEFING_DIR` | 每日簡報目錄 | `var/briefing` |
| `SHUYUAN_JOBS` | 「下一課」工作目錄 | `var/next_lesson_jobs` |
| `SHUYUAN_ENV_FILE` | 下一課用的環境檔 | `learn_site/.env` |
| `SHUYUAN_NOTIFY_SCRIPT` | 備課完成時可選的通知腳本 | `learn_site/notify.py` |
| `LEARN_SITE_PUBLIC_BASE` | 課末連結的站台位址 | `https://learn.example.com` |
| `LEARN_ASK_MODEL` | 站內問答用的模型名 | `opus` |
| `ASK_API_KEY` | 站內問答與頁面權杖的簽章金鑰 | 空（沒設則問答接口拒絕） |
| `NLM_SERVICE_PATH` | NotebookLM 共用服務腳本 | `scripts/nlm_service.py` |
| `KELLY_SSH_KEY` | 連本地語音主機的金鑰路徑 | 空 |
| `KELLY_SSH_USER` | 語音主機帳號 | 空 |
| `KELLY_SSH_HOST` | 語音主機位址 | 空 |
| `KELLY_REMOTE_DIR` | 語音主機上的工作目錄 | `shuyuan_tts` |
| `TTS_WORKDIR` | 驅動器看到的同一個工作目錄 | `var/shuyuan_tts` |
| `TTS_PYTHON` | 語音環境的 Python | `python` |
| `TTS_NARRATE` | 念稿腳本 | `tts_driver/narrate.py` |
| `TTS_FFPROBE` | 檢查音檔長度的 ffprobe | `ffprobe` |
| `TTS_FFMPEG` | 自我測試做假音檔用 | `ffmpeg` |
| `TTS_GPU_GATE` | 顯卡閘門腳本 | `tts_driver/gpu_gate.ps1` |
| `TTS_GPU_STATE` | 顯卡狀態目錄 | `var/gpu_state` |
| `TTS_NOTIFY_BIN` | 本地代理的通知程式 | `notifycli` |
| `TTS_NOTIFY_TARGET` | 通知目的地（例如頻道 id） | 空 |

站台請另加存取控制，只放學生本人的 email。密碼若要第二層，沿用學習站原本讀取的環境檔，不要把密碼寫進倉庫。
