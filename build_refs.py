#!/usr/bin/env python3
"""厚生労働省「確認項目及び確認文書」（運営指導で使われる一覧）から、サービス種別ごとの根拠の表を作る。

  python build_refs.py --pdf 000925350.pdf --service 106 --out refs/mhlw_106_tsusho.json

- PDF：https://www.mhlw.go.jp/content/000925350.pdf （介護保険施設等運営指導マニュアル 別添 1、156 ページ）
- 文字の取り出しに poppler の pdftotext を使う（`apt install poppler-utils` / `brew install poppler`）。
- 1 つの項目 = 項目名・基準の条番号・確認項目（・で始まる文）・確認文書・ページ。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess

SOURCE = "https://www.mhlw.go.jp/content/000925350.pdf"
MARKERS = set("設備運営人員")
ART_RE = re.compile(r"（第\s*([0-9０-９]+)\s*条(?:\s*の\s*([0-9０-９２-９]+))?）?")
DOC_COL = 40  # これより右から始まる行は「確認文書」の列


def pdf_text(path: str) -> str:
    return subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, text=True, check=True).stdout


def section_lines(text: str, service: str) -> list[str]:
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if re.match(rf"^{service}\s+\S", l) and i > 40)
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^\d{3}\s+\S", lines[i])), len(lines))
    return lines[start:end]


def parse(lines: list[str]) -> list[dict]:
    items, cur, kind = [], None, ""
    for raw in lines[1:]:  # 1 行目はサービス名
        line = raw.rstrip()
        if re.fullmatch(r"\s*\d{1,3}", line):  # ページ番号は各ページの下にある
            for it in items:
                if it["page"] is None:
                    it["page"] = int(line.strip())
            continue
        if "確認項目" in line and "確認文書" in line:
            continue
        if "に関する事項" in line:
            kind = line.strip()
            continue
        if line.strip().startswith("注"):
            break
        if not line.strip():
            continue
        left = line[:17].strip()
        if left and left[0] in MARKERS and (len(left) == 1 or left[1] == " "):
            left = left[1:].strip()
        rest = line[17:]
        # 確認文書だけの行（右の列から始まる）
        lead = len(rest) - len(rest.lstrip())
        parts = [p for p in re.split(r"\s{3,}", rest.strip()) if p]
        cont = bool(re.match(r"^の\s*[0-9０-９]+\s*）", left))  # 「（第 104 条」「の 3）」と 2 行に分かれた条番号
        if left and not cont and not left.startswith("（") and cur and cur.get("article"):
            cur = None  # 次の項目が始まった
        if left:
            if cur is None:
                cur = {"name": "", "article": "", "checks": [], "docs": [], "kind": kind, "page": None}
                items.append(cur)
            if left.startswith("（") or "条" in left and "第" in left:
                cur["article"] += left
            elif cont:
                cur["article"] += left
            else:
                cur["name"] += left
        if cur is None:
            continue
        if lead + 17 >= DOC_COL and len(parts) == 1:
            add(cur["docs"], parts[0])
            continue
        if parts:
            add(cur["checks"], parts[0])
        if len(parts) >= 2:
            add(cur["docs"], " ".join(parts[1:]))
    last = max((it["page"] for it in items if it["page"]), default=None)
    for it in items:
        if it["page"] is None and last:
            it["page"] = last + 1  # 最後のページは番号が「注」の後にある
        it["article"] = norm_article(it["article"])
        it["name"] = it["name"].replace(" ", "")
    return [it for it in items if it["name"]]


def add(lst: list[str], text: str) -> None:
    text = text.strip()
    if not text:
        return
    if text.startswith("・") or not lst:
        lst.append(text)
    else:
        lst[-1] += text  # 前の行の続き


def norm_article(s: str) -> str:
    s = s.replace(" ", "").replace("（", "").replace("）", "")
    s = s.translate(str.maketrans("０１２３４５６７８９２３", "012345678923"))
    return s


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pdf", required=True)
    p.add_argument("--service", default="106", help="サービスの番号（106 = 通所介護）")
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    items = parse(section_lines(pdf_text(a.pdf), a.service))
    data = {"source": SOURCE, "title": "確認項目及び確認文書（厚生労働省、介護保険施設等運営指導マニュアル 別添 1）",
            "service": a.service, "items": items}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"{len(items)} 項目: {a.out}")


if __name__ == "__main__":
    main()
