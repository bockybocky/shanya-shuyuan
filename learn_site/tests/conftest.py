"""讓 pytest 從倉庫根目錄收集 learn_site/tests 時找得到同層模組。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("ASK_API_KEY", "test-ask-key")

_SITE = Path(__file__).resolve().parents[1]
if str(_SITE) not in sys.path:
    sys.path.insert(0, str(_SITE))
