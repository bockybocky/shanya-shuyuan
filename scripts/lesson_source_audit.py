#!/usr/bin/env python3
"""山崖書院課文左欄雙向對帳。

要解決的問題：課文左欄寫的是書或影片的內容，但沒有任何東西檢查
「書上真的這樣寫嗎」（防編）與「書上的重點有沒有漏」（防漏）。
右欄講人生的部分早有「查無依據就刪」的鐵律，左欄一直是裸的。

兩個標記，管不同層級：
  data-src="0002#A2A (Agent to Agent)"   這個區塊在轉述材料的哪一節
  data-quote="0002#A2A (Agent to Agent)" 這一句宣稱是逐字原話

兩個方向：
  反向（防編）
    硬擋：data-src 指到的膠囊與節必須存在；
          data-quote 的內容必須跟該節對得上（門檻見下）。
    警告：區塊裡的數字與英文專有詞不在該節（可能是補充的背景知識，不擋）。
  正向（防漏，只列出）
    該堂課引用到的膠囊裡，哪些節沒被任何區塊指到。不硬擋——
    一堂課本來就是選取，但漏了什麼要看得見，寫進 learning-record。

為什麼硬擋只認 data-quote，不認所有「」引號：
  2026-09-19 拿三堂真實課文量過，125 個引號裡絕大多數不是引原文，
  是強調一個詞或一個問句（「沒跑」「誰負責」「要不要接 A2A」）。
  驗全部會滿江紅，用長度猜哪些是引用也會誤殺。
  「你宣稱這是原話」才是該驗的那件事，所以要你自己標出來。
  課文既有的 class="quote" 同樣不能當判準——量測發現它裡面混了
  作者自己下的結論，不只有原話。

為什麼不是逐字比對，門檻怎麼來的：
  膠囊是語音辨識回收的，裡面有錯字與人工補正記號
  （「USB 插作 (插座)」「蝦子摸像(瞎子摸象)一樣亂改一同」），
  而課文寫的是修正後的正確版本。逐字比對會把「課文做了正確修正」
  判成編造，上線第一天就滿江紅，然後去修一個沒壞的課文。
  改成量「最長連續相同片段」。2026-09-19 拿 google-ai-agent-mcp-a2a
  的真實膠囊 0004 校準，6 句真原話與 5 句人工編造句的分佈：
      真原話  最長連續 37 / 22 / 21 / 11 / 10 / 7 字，佔比最低 0.180
      編造句  最長連續  7 /  4 /  4 /  2 /  2 字，佔比最高 0.219
  兩個指標各自都有重疊，取聯集才分得開：連續 10 字以上，
  或連續片段佔引言一半以上，就算對得上。此門檻只在一份膠囊上
  校準過（n=11，且反例是人工編的），換材料要重新量。

這是機率性判準，不是證明。判 FAIL 的意思是「這句對不回材料，
你自己看一眼」，不是「你造假」。

三態判定：
  PASS(0)          全部通過
  FAIL(1)          有區塊或引言對不上材料
  UNVERIFIABLE(2)  課文沒有任何 data-src 標記，無從稽核（不是通過）
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

# 引言與材料的對齊門檻，來歷見檔頭說明。換材料要重新校準。
DEFAULT_MIN_RUN = 10      # 最長連續相同字數
DEFAULT_MIN_RATIO = 0.5   # 最長連續片段佔引言的比例

# 英文詞與縮寫，例如 MCP、A2A、context rot
ENGLISH_TERM = re.compile(r"\b[A-Za-z][A-Za-z0-9_.-]{1,}\b")

# 兩位數以上的數字才驗，單位數多半是條列序號會誤判
NUMBER = re.compile(r"\d{2,}")

# 引原話時常附的署名，比對前要去掉，否則逐字比對必然失敗
ATTRIBUTION = re.compile(r"[—–-]{1,2}\s*(影片原話|書中原話|原話|白皮書原文)[^」』”]*$")

VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "source", "track", "wbr"}


class MarkExtractor(HTMLParser):
    """抓出帶 data-src 或 data-quote 的元素，連同它的純文字內容。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict] = []
        self.quotes: list[dict] = []
        self._stack: list[list[dict]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in VOID_TAGS:
            return
        attr = dict(attrs)
        collecting: list[dict] = []
        if attr.get("data-src"):
            block = {"src": attr["data-src"], "parts": [], "line": self.getpos()[0]}
            self.blocks.append(block)
            collecting.append(block)
        if attr.get("data-quote"):
            quote = {"src": attr["data-quote"], "parts": [], "line": self.getpos()[0]}
            self.quotes.append(quote)
            collecting.append(quote)
        self._stack.append(collecting)

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        for frame in self._stack:
            for item in frame:
                item["parts"].append(data)

    def results(self) -> tuple[list[dict], list[dict]]:
        for item in self.blocks + self.quotes:
            item["text"] = "".join(item["parts"])
            del item["parts"]
        return self.blocks, self.quotes


def normalize(text: str) -> str:
    """把全形半形、空白、標點差異抹平後再比對。

    材料是 NotebookLM 回收的，換行位置與課文不會一樣；
    不正規化就會把「同一句話」判成找不到，那是尺壞不是東西壞。
    """
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", "", text)
    text = re.sub(
        r"[，。、；：！？,.;:!?()（）\[\]【】\-—–_…·'\"'“”「」『』]", "", text
    )
    return text.lower()


def strip_quote_decoration(text: str) -> str:
    """去掉引號外殼與「— 影片原話」這類署名，留下要逐字比對的句子。"""
    text = text.strip()
    text = ATTRIBUTION.sub("", text).strip()
    text = re.sub(r"^[「『“]+", "", text)
    text = re.sub(r"[」』”]+$", "", text)
    return text.strip()


def split_capsule_sections(markdown: str) -> dict[str, str]:
    """把膠囊切成「節標題 -> 節內文」。

    同時保留一個特殊鍵 __ALL__ 放全文，讓沒切到節的情況仍可比對。
    """
    sections: dict[str, str] = {"__ALL__": markdown}
    current_title: str | None = None
    buffer: list[str] = []
    for line in markdown.splitlines():
        heading = re.match(r"^(#{2,6})\s+(.*\S)\s*$", line)
        if heading:
            if current_title is not None:
                sections[current_title] = "\n".join(buffer)
            current_title = heading.group(2).strip()
            buffer = []
        elif current_title is not None:
            buffer.append(line)
    if current_title is not None:
        sections[current_title] = "\n".join(buffer)
    return sections


def find_section(sections: dict[str, str], wanted: str) -> tuple[str | None, str | None]:
    """找節。先精確比對，再用正規化後的包含關係當退路。"""
    if wanted in sections:
        return wanted, sections[wanted]
    wanted_norm = normalize(wanted)
    for title, body in sections.items():
        if title == "__ALL__":
            continue
        title_norm = normalize(title)
        if title_norm == wanted_norm:
            return title, body
        if wanted_norm and (wanted_norm in title_norm or title_norm in wanted_norm):
            return title, body
    return None, None


def longest_overlap(quote: str, body: str) -> tuple[int, float]:
    """量引言與材料的最長連續相同片段，回傳（字數, 佔引言比例）。

    用最長連續而不是總相同字數：中文常用字到處都有，總和會給編造句
    三成的底噪；連續片段才是「這句真的抄自那裡」的證據。
    """
    needle = normalize(quote)
    haystack = normalize(body)
    if not needle or not haystack:
        return 0, 0.0
    matcher = difflib.SequenceMatcher(None, needle, haystack, autojunk=False)
    match = matcher.find_longest_match(0, len(needle), 0, len(haystack))
    return match.size, match.size / len(needle)


class CapsuleLibrary:
    """按需載入膠囊，並記下哪些節被指到過。"""

    def __init__(self, capsule_dir: Path) -> None:
        self.dir = capsule_dir
        self.cache: dict[str, dict[str, str]] = {}
        self.covered: dict[str, set[str]] = {}

    def resolve(self, raw: str) -> tuple[str | None, str | None, str | None]:
        """把 "0002#節名" 解成（膠囊編號, 節內文, 錯誤說明）。"""
        capsule_id, _, section_name = raw.partition("#")
        capsule_id = capsule_id.strip()
        section_name = section_name.strip()

        if capsule_id not in self.cache:
            path = self.dir / f"{capsule_id}.md"
            if not path.exists():
                return None, None, f"找不到膠囊檔 {path}"
            self.cache[capsule_id] = split_capsule_sections(
                path.read_text(encoding="utf-8", errors="replace")
            )
            self.covered.setdefault(capsule_id, set())

        sections = self.cache[capsule_id]
        if not section_name:
            return capsule_id, sections["__ALL__"], None

        actual_title, body = find_section(sections, section_name)
        if body is None:
            return capsule_id, None, f"膠囊 {capsule_id} 裡找不到節「{section_name}」"
        self.covered[capsule_id].add(actual_title)
        return capsule_id, body, None

    def uncovered(self) -> list[str]:
        result = []
        for capsule_id, sections in self.cache.items():
            for title in sections:
                if title == "__ALL__":
                    continue
                if title not in self.covered.get(capsule_id, set()):
                    result.append(f"{capsule_id}#{title}")
        return result


def audit_lesson(
    lesson_path: Path,
    capsule_dir: Path,
    min_run: int = DEFAULT_MIN_RUN,
    min_ratio: float = DEFAULT_MIN_RATIO,
) -> dict:
    html = lesson_path.read_text(encoding="utf-8", errors="replace")
    parser = MarkExtractor()
    parser.feed(html)
    blocks, quotes = parser.results()

    report: dict = {
        "lesson": lesson_path.name,
        "verdict": "PASS",
        "blockCount": len(blocks),
        "quoteCount": len(quotes),
        "failures": [],
        "warnings": [],
        "uncoveredSections": [],
        "capsulesReferenced": [],
    }

    if not blocks and not quotes:
        report["verdict"] = "UNVERIFIABLE"
        report["failures"].append(
            {
                "kind": "no-source-marks",
                "detail": "課文沒有任何 data-src 或 data-quote 標記，無從稽核。這不算通過。",
            }
        )
        return report

    library = CapsuleLibrary(capsule_dir)

    # 硬擋一：宣稱逐字的原話，必須逐字找得到
    for quote in quotes:
        _, body, error = library.resolve(quote["src"])
        if error:
            report["failures"].append(
                {
                    "kind": "capsule-missing" if "膠囊檔" in error else "section-missing",
                    "src": quote["src"],
                    "line": quote["line"],
                    "detail": error,
                }
            )
            continue
        sentence = strip_quote_decoration(quote["text"])
        if not normalize(sentence):
            report["warnings"].append(
                {
                    "kind": "empty-quote",
                    "src": quote["src"],
                    "line": quote["line"],
                    "value": "(空的引言)",
                }
            )
            continue
        run_len, ratio = longest_overlap(sentence, body)
        if run_len < min_run and ratio < min_ratio:
            report["failures"].append(
                {
                    "kind": "quote-not-in-source",
                    "src": quote["src"],
                    "line": quote["line"],
                    "quote": sentence,
                    "detail": (
                        f"課文說這是原話，但跟材料該節最長只連續對上 {run_len} 字"
                        f"（佔這句的 {ratio:.0%}）。自己看一眼是引錯節還是編的。"
                    ),
                }
            )

    # 硬擋二：轉述區塊指到的膠囊與節必須存在；內容對不上只給警告
    for block in blocks:
        _, body, error = library.resolve(block["src"])
        if error:
            report["failures"].append(
                {
                    "kind": "capsule-missing" if "膠囊檔" in error else "section-missing",
                    "src": block["src"],
                    "line": block["line"],
                    "detail": error,
                }
            )
            continue
        body_norm = normalize(body)
        text = block["text"]
        for number in sorted(set(NUMBER.findall(text))):
            if number not in body_norm:
                report["warnings"].append(
                    {
                        "kind": "number-not-in-source",
                        "src": block["src"],
                        "line": block["line"],
                        "value": number,
                    }
                )
        for term in sorted(set(ENGLISH_TERM.findall(text))):
            if len(term) >= 3 and term.lower() not in body_norm:
                report["warnings"].append(
                    {
                        "kind": "term-not-in-source",
                        "src": block["src"],
                        "line": block["line"],
                        "value": term,
                    }
                )

    report["uncoveredSections"] = library.uncovered()
    report["capsulesReferenced"] = sorted(library.cache)
    if report["failures"]:
        report["verdict"] = "FAIL"
    return report


def print_report(report: dict) -> None:
    mark = {"PASS": "[通過]", "FAIL": "[失敗]", "UNVERIFIABLE": "[無法判定]"}[report["verdict"]]
    print(
        f"{mark} {report['lesson']}"
        f"｜轉述區塊 {report['blockCount']} 個"
        f"｜原話引言 {report['quoteCount']} 句"
        f"｜引用膠囊 {', '.join(report['capsulesReferenced']) or '無'}"
    )

    for item in report["failures"]:
        line = item.get("line")
        where = f"第 {line} 行" if line else ""
        print(f"  ✗ {item['kind']} {where} {item.get('src', '')}")
        if item.get("quote"):
            print(f"      課文寫：「{item['quote']}」")
        print(f"      {item['detail']}")

    if report["warnings"]:
        print(f"  ⚠ 警告 {len(report['warnings'])} 項（不擋，但要自己看一眼）：")
        for item in report["warnings"][:10]:
            print(f"      {item['kind']}：{item['value']}（{item['src']}）")
        if len(report["warnings"]) > 10:
            print(f"      …另有 {len(report['warnings']) - 10} 項")

    if report["uncoveredSections"]:
        print(
            f"  ○ 材料裡沒被這堂課用到的節 {len(report['uncoveredSections'])} 個"
            f"（不擋，寫進 learning-record 說明為何略過）："
        )
        for name in report["uncoveredSections"]:
            print(f"      {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="山崖書院課文左欄雙向對帳")
    parser.add_argument("lesson", nargs="*", help="課文 HTML 路徑，可多個")
    parser.add_argument("--capsules", help="膠囊目錄，預設為課文的 ../book/capsules")
    parser.add_argument(
        "--root",
        default=os.environ.get("SHUYUAN_ROOT", "learning"),
        help="課程根目錄。課文只給檔名、或旁邊沒有 book/capsules 時，改到這裡找。預設 ./learning，也可用環境變數 SHUYUAN_ROOT",
    )
    parser.add_argument("--min-run", type=int, default=DEFAULT_MIN_RUN,
                        help=f"引言要對上的最長連續字數，預設 {DEFAULT_MIN_RUN}")
    parser.add_argument("--min-ratio", type=float, default=DEFAULT_MIN_RATIO,
                        help=f"或連續片段佔引言的比例，預設 {DEFAULT_MIN_RATIO}")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    parser.add_argument("--selftest", action="store_true", help="跑自檢（含陽性對照）")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()

    if not args.lesson:
        parser.error("要給至少一個課文 HTML 路徑，或用 --selftest")

    reports = []
    worst = 0
    for raw in args.lesson:
        lesson_path = Path(raw)
        if not lesson_path.exists():
            print(f"[失敗] 找不到課文檔：{lesson_path}")
            worst = max(worst, 1)
            continue
        sibling = lesson_path.parent.parent / "book" / "capsules"
        if args.capsules:
            capsule_dir = Path(args.capsules)
        elif sibling.exists():
            capsule_dir = sibling
        else:
            capsule_dir = Path(args.root) / lesson_path.parent.parent.name / "book" / "capsules"
        if not capsule_dir.exists():
            print(f"[無法判定] {lesson_path.name}：找不到膠囊目錄 {capsule_dir}")
            worst = max(worst, 2)
            continue
        report = audit_lesson(lesson_path, capsule_dir, args.min_run, args.min_ratio)
        reports.append(report)
        if not args.json:
            print_report(report)
        worst = max(worst, {"PASS": 0, "FAIL": 1, "UNVERIFIABLE": 2}[report["verdict"]])

    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    return worst


def selftest() -> int:
    """自檢必須含陽性對照：造一份會出錯的課文，證明這支腳本真的會響。"""
    import tempfile

    capsule = """---
notebook: test
---

## 第一節 標準與自建

A2A 就是「你的 AI agent 和別人的 AI agent 可以溝通的橋樑」。
它統一了所有系統互相呼叫的規格，避免為每個外部服務寫客製化串接。
實測需要 120 秒完成一輪交握。

## 第二節 沒人引用的那節

這一節故意不被任何課文指到，用來驗正向清單抓不抓得出來。
"""

    good_lesson = """<html><body>
<div class="body col" data-src="0001#第一節 標準與自建">
  <p>作者把它講成一座橋，重點在統一規格，不必為每個外部服務各寫一套。</p>
  <blockquote class="quote" data-quote="0001#第一節 標準與自建">
    「你的 AI agent 和別人的 AI agent 可以溝通的橋樑」— 影片原話
  </blockquote>
  <p>這裡是我自己的歸納：「接不接標準」其實是「有沒有對手方」的問題。</p>
</div>
</body></html>"""

    bad_lesson = """<html><body>
<div class="body col" data-src="0001#第一節 標準與自建">
  <blockquote data-quote="0001#第一節 標準與自建">
    「這個標準三年內會統一整個產業，沒有例外」— 影片原話
  </blockquote>
</div>
<div class="body col" data-src="0001#這一節根本不存在">
  <p>隨便寫點東西。</p>
</div>
<div class="body col" data-src="9999#第一節 標準與自建">
  <p>指向不存在的膠囊。</p>
</div>
</body></html>"""

    blank_lesson = """<html><body>
<div class="body col"><p>整份課文沒有任何出處標記。</p></div>
</body></html>"""

    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        capsules = root / "book" / "capsules"
        capsules.mkdir(parents=True)
        (capsules / "0001.md").write_text(capsule, encoding="utf-8")
        lessons = root / "lessons"
        lessons.mkdir()

        good = lessons / "0001-good.html"
        good.write_text(good_lesson, encoding="utf-8")
        report = audit_lesson(good, capsules)
        if report["verdict"] != "PASS":
            failures.append(f"忠實課文應判 PASS，實得 {report['verdict']}：{report['failures']}")
        if "0001#第二節 沒人引用的那節" not in report["uncoveredSections"]:
            failures.append("正向清單沒抓出沒被引用的那一節")
        if report["quoteCount"] != 1:
            failures.append(f"應只認出 1 句宣稱原話，實得 {report['quoteCount']}"
                            "（自己的歸納被誤當成原話了）")

        # 陽性對照：這份一定要響，不響代表尺壞了
        bad = lessons / "0002-bad.html"
        bad.write_text(bad_lesson, encoding="utf-8")
        report = audit_lesson(bad, capsules)
        if report["verdict"] != "FAIL":
            failures.append("造假課文應判 FAIL，卻放行了")
        kinds = {item["kind"] for item in report["failures"]}
        for expected in {"quote-not-in-source", "section-missing", "capsule-missing"}:
            if expected not in kinds:
                failures.append(f"陽性對照漏抓 {expected}")

        blank = lessons / "0003-blank.html"
        blank.write_text(blank_lesson, encoding="utf-8")
        report = audit_lesson(blank, capsules)
        if report["verdict"] != "UNVERIFIABLE":
            failures.append(f"零標記課文應判 UNVERIFIABLE，實得 {report['verdict']}")

    if failures:
        print("[自檢失敗]")
        for item in failures:
            print(f"  ✗ {item}")
        return 1
    print("[自檢通過] 忠實課文放行且不誤殺自己的歸納、造假課文三種錯全抓、"
          "零標記判無法判定、正向清單有作用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
