#!/usr/bin/env python3
"""① 取込（PDF・画像・手書き → CSV）：Claude に書類を読ませて、監査で使う形の表にする。

- 書類の種類ごとに決めた形（JSON スキーマ）で返させる（構造化出力）。形がずれないので、そのまま CSV にできる。
- 読み取りは Claude Haiku 5.5（安い・速い）。判定はしない（判定は audit.py のルール）。
- 読めなかった所は空にして「要確認」の列に理由を書かせる。推測で埋めさせない。
- 本番では、Anthropic との ZDR（データを残さない）契約のある組織のキーで使う。

使い方
  python extract.py --type shifts --file 勤務実績表_11月.pdf --out sample_data/shifts_from_pdf.csv
  python extract.py --type users  --file 契約書類一式.jpg   --out sample_data/users_from_scan.csv
"""
from __future__ import annotations

import argparse
import base64
import csv
import json
import mimetypes
import sys

SCHEMAS = {
    "shifts": {
        "desc": "勤務実績表・シフト表。1 行 = 1 人の 1 日の勤務。",
        "columns": ["日付", "職員ID", "開始", "終了"],
        "hint": "日付は YYYY-MM-DD、時刻は HH:MM（24 時間）。職員ID がなければ氏名を書く。",
    },
    "staff": {
        "desc": "職員名簿・勤務体制一覧表。1 行 = 1 人。",
        "columns": ["職員ID", "氏名", "職種", "勤務形態", "資格", "資格証の写し"],
        "hint": "勤務形態は「常勤」「非常勤」。資格証の写しは書類に添付があれば「あり」。",
    },
    "users": {
        "desc": "重要事項説明書・契約書・通所介護計画の日付。1 行 = 1 人の利用者。",
        "columns": ["利用者ID", "氏名", "サービス開始日", "重要事項説明書_交付日", "重要事項説明書_同意日",
                    "計画_作成日", "計画_同意日", "計画_最終見直し日"],
        "hint": "日付は YYYY-MM-DD。署名・同意の欄が空なら空にする。",
    },
}


def schema_for(kind: str) -> dict:
    cols = SCHEMAS[kind]["columns"]
    row = {"type": "object", "properties": {c: {"type": "string"} for c in cols} | {"要確認": {"type": "string"}},
           "required": cols + ["要確認"], "additionalProperties": False}
    return {"type": "object", "properties": {"rows": {"type": "array", "items": row}},
            "required": ["rows"], "additionalProperties": False}


def file_block(path: str) -> dict:
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    data = base64.standard_b64encode(open(path, "rb").read()).decode()
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}}
    if mime.startswith("image/"):
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
    raise SystemExit(f"PDF か画像にしてください: {path}")


def extract(client, kind: str, path: str, model: str = "claude-haiku-5-5") -> list[dict]:
    spec = SCHEMAS[kind]
    prompt = (f"この書類は「{spec['desc']}」です。書いてあることだけを表にしてください。{spec['hint']}"
              "読めない・書いていない所は空文字にして、その行の「要確認」に理由を書いてください。推測で埋めないでください。")
    resp = client.messages.create(
        model=model, max_tokens=16000,
        output_config={"format": {"type": "json_schema", "schema": schema_for(kind)}},
        messages=[{"role": "user", "content": [file_block(path), {"type": "text", "text": prompt}]}],
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"読み取りが途中で止まりました: {resp.stop_reason}")
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)["rows"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--type", required=True, choices=SCHEMAS)
    p.add_argument("--file", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--model", default="claude-haiku-5-5")
    a = p.parse_args(argv)
    import anthropic
    rows = extract(anthropic.Anthropic(), a.type, a.file, a.model)
    cols = SCHEMAS[a.type]["columns"] + ["要確認"]
    with open(a.out, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    n = sum(1 for r in rows if r.get("要確認"))
    print(f"{len(rows)} 行を書きました（要確認 {n} 行）: {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
