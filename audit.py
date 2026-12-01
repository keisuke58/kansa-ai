#!/usr/bin/env python3
"""内部監査 AI（デモ）：通所介護の人員基準・運営基準を、書類のデータから自動で確かめる。

流れ
  ① 取込・構造化：CSV（シフト・職員・利用者・記録・事業所の書類）を読む。PDF・画像・手書きは extract.py（Claude で読み取り）で CSV にする。
  ② 監査判定：ルール（rules/*.json）で「適合／助言／要改善／不適合／判定不能・要確認」に分け、根拠データと適用基準を残す。
     人員配置（常勤換算・勤務延時間数）のような明確な基準はルールで計算する。AI は判定しない。
  ③ 修正案：不備ごとに原因・不足書類・修正案を出す（テンプレート。--ai を付けると Claude が担当者向けの文章に整える）。
     記録を書き換えることはしない。案は担当者が確かめてから使う。
  ④ 制度改正：ルールは版ごと（適用開始日つき）にファイルで持つ。監査日に合う版が自動で選ばれる。管理者が JSON を直せば判定が変わる。

使い方
  python audit.py --data sample_data --rules rules/tsusho_kaigo.json --as-of 2026-11-30 --out out
  python audit.py ... --as-of 2027-04-30        # 改定の例（架空）が反映された版で判定
  python audit.py ... --ai                      # 修正案を Claude で整える（ANTHROPIC_API_KEY が要る）
"""
from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import html
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field, asdict

JUDGES = ["不適合", "要改善", "助言", "判定不能・要確認", "適合"]


@dataclass
class Finding:
    item_id: str
    category: str
    title: str
    judgment: str
    detail: str
    evidence: str
    basis: str
    fix: str = ""
    missing: str = ""
    rule_version: str = ""
    mhlw_ref: str = ""


# ---------------- ① 取込 ----------------
def read_csv(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


@dataclass
class Data:
    office: dict
    staff: dict
    shifts: list
    daily_users: dict
    users: list
    visits: list
    office_docs: list
    missing_files: list = field(default_factory=list)


def load(data_dir: str) -> Data:
    def opt(name):
        p = os.path.join(data_dir, name)
        if os.path.exists(p):
            return read_csv(p)
        miss.append(name)
        return []
    miss: list[str] = []
    office = (opt("office.csv") or [{}])[0]
    staff = {r["職員ID"]: r for r in opt("staff.csv")}
    du = {r["日付"]: int(r["利用者数"]) for r in opt("daily_users.csv")}
    return Data(office, staff, opt("shifts.csv"), du, opt("users.csv"), opt("visits.csv"), opt("office_docs.csv"), miss)


# ---------------- ルールの版 ----------------
def pick_version(rules: dict, as_of: dt.date) -> dict:
    versions = {v["version"]: v for v in rules["versions"]}
    usable = [v for v in rules["versions"] if dt.date.fromisoformat(v["effective_from"]) <= as_of]
    if not usable:
        raise SystemExit(f"{as_of} に使えるルールの版がありません")
    v = max(usable, key=lambda x: x["effective_from"])
    if "inherit" in v:  # 前の版を引き継いで、変わった所だけ上書き・追加
        base = copy.deepcopy(versions[v["inherit"]])
        base["params"].update(v.get("params", {}))
        base["params"].update(v.get("params_add", {}))
        base["items"] = base["items"] + v.get("items_add", [])
        base.update({k: v[k] for k in ("version", "effective_from", "source")})
        v = base
    return v


# ---------------- 時間の計算 ----------------
def hm(s: str) -> float:
    h, m = s.split(":")
    return int(h) + int(m) / 60


def overlap(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def service_window(d: Data) -> tuple[float, float]:
    return hm(d.office.get("提供開始", "09:00")), hm(d.office.get("提供終了", "16:00"))


def role_hours_by_day(d: Data, role: str, within_service: bool = True) -> dict[str, float]:
    s0, s1 = service_window(d)
    out: dict[str, float] = {day: 0.0 for day in d.daily_users}
    for r in d.shifts:
        st = d.staff.get(r["職員ID"])
        if not st or st["職種"] != role:
            continue
        a, b = hm(r["開始"]), hm(r["終了"])
        out[r["日付"]] = out.get(r["日付"], 0.0) + (overlap(a, b, s0, s1) if within_service else b - a)
    return out


def fte_by_role(d: Data, params: dict, month_days: int) -> dict[str, float]:
    """常勤換算 = その職種の月の勤務時間の合計 ÷ 常勤の月の勤務時間（週 40 時間 × 月の日数 ÷ 7）。"""
    full = params["full_time_hours_per_week"] * month_days / 7
    tot: dict[str, float] = {}
    for r in d.shifts:
        st = d.staff.get(r["職員ID"])
        if st:
            tot[st["職種"]] = tot.get(st["職種"], 0.0) + hm(r["終了"]) - hm(r["開始"])
    return {k: round(v / full, 2) for k, v in tot.items()}


# ---------------- ② 判定 ----------------
def f(item, judgment, detail, evidence="", fix="", missing="", version="") -> Finding:
    return Finding(item["id"], item["category"], item["title"], judgment, detail, evidence, item["basis"], fix, missing, version)


def run_checks(d: Data, ver: dict, as_of: dt.date) -> list[Finding]:
    P, V = ver["params"], ver["version"]
    s0, s1 = service_window(d)
    svc_h = s1 - s0
    cap = int(d.office.get("定員", 0) or 0)
    out: list[Finding] = []
    for it in ver["items"]:
        c = it["check"]
        try:
            if c == "manager_fulltime":
                m = [s for s in d.staff.values() if s["職種"] == "管理者" and s["勤務形態"] == "常勤"]
                out.append(f(it, "適合", f"常勤の管理者 {len(m)} 人", "staff.csv", version=V) if m else
                           f(it, "不適合", "常勤の管理者がいない", "staff.csv", "常勤の管理者を置き、勤務体制一覧表に書く", "管理者の勤務形態が分かる書類", V))
            elif c == "daily_role_hours":
                hrs = role_hours_by_day(d, it["role"])
                short = {k: v for k, v in hrs.items() if v + 1e-9 < svc_h}
                out.append(f(it, "適合", f"全 {len(hrs)} 日で {it['role']} の勤務時間が提供時間 {svc_h:g} 時間以上", "shifts.csv", version=V) if not short else
                           f(it, "不適合", f"{len(short)} 日で提供時間 {svc_h:g} 時間に足りない：" + "、".join(f"{k}（{v:g} 時間）" for k, v in sorted(short.items())),
                             "shifts.csv", f"{it['role']}の勤務を提供時間の間すべてに入れる（交代で埋める、シフトを直す）。不足の日の勤務実績を確かめる", "", V))
            elif c == "daily_role_presence":
                if cap <= P["nurse_required_capacity_over"]:
                    out.append(f(it, "適合", f"定員 {cap} 人のため配置は必須ではない（連携でよい）", "office.csv", version=V))
                    continue
                hrs = role_hours_by_day(d, it["role"])
                none = sorted(k for k, v in hrs.items() if v <= 0)
                out.append(f(it, "適合", f"全 {len(hrs)} 日で {it['role']} が提供時間内にいる", "shifts.csv", version=V) if not none else
                           f(it, "不適合", f"{len(none)} 日で {it['role']} が提供時間内にいない：" + "、".join(none),
                             "shifts.csv", f"{'、'.join(none)} の{it['role']}の勤務実績を確かめ、いなければ配置する。今後のシフトで穴をなくす", "", V))
            elif c == "daily_care_staff":
                hrs = role_hours_by_day(d, it["role"])
                bad = []
                for day, n in sorted(d.daily_users.items()):
                    need = (math.ceil(max(n - P["care_staff_base_users"], 0) / P["care_staff_step_users"]) + 1) * svc_h
                    if hrs.get(day, 0) + 1e-9 < need:
                        bad.append(f"{day}（利用者 {n} 人：必要 {need:g} 時間、実績 {hrs.get(day, 0):g} 時間）")
                out.append(f(it, "適合", f"全 {len(d.daily_users)} 日で確保すべき勤務延時間数を満たす", "shifts.csv・daily_users.csv", version=V) if not bad else
                           f(it, "不適合", f"{len(bad)} 日で不足：" + "、".join(bad), "shifts.csv・daily_users.csv",
                             "不足の日の介護職員の勤務実績を確かめる。利用者数に合わせて介護職員を増やす（利用者 15 人を超えたら 5 人ごとに 1 人分）", "", V))
            elif c == "role_qualified":
                r = [s for s in d.staff.values() if s["職種"] == it["role"]]
                if not r:
                    out.append(f(it, "不適合", f"{it['role']}がいない", "staff.csv", f"{it['role']}を置く", "", V))
                elif not all(s["資格"] for s in r):
                    out.append(f(it, "要改善", "資格の記載がない人がいる", "staff.csv", "資格を確かめて名簿に書く", "資格証の写し", V))
                elif not all(s["資格証の写し"] == "あり" for s in r):
                    out.append(f(it, "要改善", f"資格はあるが資格証の写しがない：" + "、".join(s["氏名"] for s in r if s["資格証の写し"] != "あり"),
                                 "staff.csv", "資格証の写しを取って保管する", "資格証の写し", V))
                else:
                    out.append(f(it, "適合", f"{it['role']} {len(r)} 人、資格あり", "staff.csv", version=V))
            elif c == "qualification_docs":
                miss = [s["氏名"] for s in d.staff.values() if s["資格"] and s["資格証の写し"] != "あり"]
                out.append(f(it, "適合", "資格のある職員の資格証がすべてある", "staff.csv", version=V) if not miss else
                           f(it, "要改善", "資格証の写しがない：" + "、".join(miss), "staff.csv", "資格証の写しを取って、職員ごとに保管する", "資格証の写し（" + "、".join(miss) + "）", V))
            elif c == "user_doc_before_start":
                bad, late = [], []
                for u in d.users:
                    start = dt.date.fromisoformat(u["サービス開始日"])
                    give, ok = u.get(f"{it['doc']}_交付日", ""), u.get(f"{it['doc']}_同意日", "")
                    if not give or not ok:
                        bad.append(f"{u['利用者ID']}（交付日 {give or 'なし'}、同意日 {ok or 'なし'}）")
                    elif dt.date.fromisoformat(ok) > start or dt.date.fromisoformat(give) > start:
                        late.append(f"{u['利用者ID']}（開始 {start}、同意 {ok}）")
                if bad:
                    out.append(f(it, "不適合", "交付・同意の記録がない：" + "、".join(bad), "users.csv", f"{it['doc']}を交付し、同意の署名をもらって保管する", f"{it['doc']}（同意書）", V))
                if late:
                    out.append(f(it, "要改善", "同意がサービス開始より後：" + "、".join(late), "users.csv",
                                 "開始前に説明・同意を得る手順にする。記録の日付は書き換えず、経緯をケース記録に残す", "", V))
                if not bad and not late:
                    out.append(f(it, "適合", f"利用者 {len(d.users)} 人すべて開始日までに交付・同意", "users.csv", version=V))
            elif c == "user_plan":
                bad, late, old = [], [], []
                for u in d.users:
                    start = dt.date.fromisoformat(u["サービス開始日"])
                    made, ok, rev = u["計画_作成日"], u["計画_同意日"], u["計画_最終見直し日"] or u["計画_作成日"]
                    if not made or not ok:
                        bad.append(f"{u['利用者ID']}（作成 {made or 'なし'}、同意 {ok or 'なし'}）")
                        continue
                    if dt.date.fromisoformat(ok) > start:
                        late.append(u["利用者ID"])
                    months = (as_of.year - int(rev[:4])) * 12 + as_of.month - int(rev[5:7])
                    if months > P["plan_review_months"]:
                        old.append(f"{u['利用者ID']}（最終見直し {rev}、{months} か月前）")
                if bad:
                    out.append(f(it, "不適合", "計画の作成または同意がない：" + "、".join(bad), "users.csv", "計画を説明して同意の署名をもらい、利用者に交付する", "通所介護計画（同意の署名）", V))
                if late:
                    out.append(f(it, "要改善", "計画の同意がサービス開始より後：" + "、".join(late), "users.csv", "開始前に計画の同意を得る手順にする", "", V))
                if old:
                    out.append(f(it, "助言", f"{P['plan_review_months']} か月以上見直していない：" + "、".join(old), "users.csv",
                                 "モニタリングをして計画を見直し、見直した記録を残す", "モニタリング記録", V))
                if not (bad or late or old):
                    out.append(f(it, "適合", "全員の計画が作成・同意・見直し済み", "users.csv", version=V))
            elif c == "service_records":
                miss = [f"{v['利用者ID']} {v['利用日']}" for v in d.visits if v["サービス提供記録"] != "あり"]
                out.append(f(it, "適合", f"利用 {len(d.visits)} 回すべてに記録あり", "visits.csv", version=V) if not miss else
                           f(it, "不適合", f"{len(miss)} 回分の記録がない：" + "、".join(miss), "visits.csv",
                             "その日の提供内容を確かめ、記録がないことを報告して手順を直す（後から事実と違う記録は作らない）", "サービス提供記録", V))
            elif c == "office_doc":
                have = [r for r in d.office_docs if r["書類・会議"] == it["doc"] and r["記録"] == "あり"]
                out.append(f(it, "適合", f"{it['doc']}あり（{have[0]['日付']}）", "office_docs.csv", version=V) if have else
                           f(it, "不適合", f"{it['doc']}がない", "office_docs.csv", f"{it['doc']}を作り、職員に周知した記録を残す", it["doc"], V))
            elif c == "office_event_count":
                need = P.get(it["per_year_param"], 1)
                since = as_of - dt.timedelta(days=365)
                n = sum(1 for r in d.office_docs if r["書類・会議"] == it["doc"] and r["記録"] == "あり"
                        and since < dt.date.fromisoformat(r["日付"]) <= as_of)
                if n >= need:
                    out.append(f(it, "適合", f"過去 1 年で {n} 回（必要 {need} 回）", "office_docs.csv", version=V))
                else:
                    out.append(f(it, "不適合" if n == 0 else "要改善", f"過去 1 年で {n} 回（必要 {need} 回）", "office_docs.csv",
                                 f"{it['doc']}をあと {need - n} 回行い、議事録・参加者名簿を残す", f"{it['doc']}の記録", V))
            else:
                out.append(f(it, "判定不能・要確認", f"このルールの判定方法（{c}）がまだない", "", "", "", V))
        except (KeyError, ValueError) as e:
            out.append(f(it, "判定不能・要確認", f"データが足りない・形がちがう（{e}）", "", "", "必要な列・ファイル", V))
    for name in d.missing_files:
        out.append(Finding("D-00", "データ", "取込", "判定不能・要確認", f"{name} がないので、関係する項目を判定できない", name, "", "", name, V))
    return out


# ---------------- 根拠の付与（厚労省「確認項目及び確認文書」から引く、RAG の土台） ----------------
def bigrams(t: str) -> set[str]:
    t = re.sub(r"[\s・（）()、。:：0-9０-９]", "", t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def search_refs(refs: dict, query: str, article: str = "", k: int = 1) -> list[tuple[dict, str]]:
    """条番号が分かればその項目から、なければ全項目から、質問に近い確認項目の文を返す（文字の 2 文字ずつの重なりで比べる）。"""
    pool = [it for it in refs.get("items", []) if not article or it["article"] == article] or refs.get("items", [])
    q = bigrams(query)
    scored = []
    for it in pool:
        for c in it["checks"] or [""]:
            sc = len(q & bigrams(it["name"] + c)) / (len(q) or 1)
            scored.append((sc, it, c))
    scored.sort(key=lambda x: -x[0])
    return [(it, c) for _, it, c in scored[:k]]


def attach_refs(findings: list[Finding], ver: dict, refs: dict) -> None:
    arts = {it["id"]: it.get("article", "") for it in ver["items"]}
    for x in findings:
        art = arts.get(x.item_id, "")
        if x.item_id in arts and art == "":
            x.mhlw_ref = "確認項目の一覧に、この項目の記載なし（2024 年度の改定で追加された内容か、要確認）"
            continue
        hits = search_refs(refs, x.title + x.detail, art)
        if hits:
            it, c = hits[0]
            docs = "、".join(d.lstrip("・") for d in it["docs"][:3])
            x.mhlw_ref = f"{it['name']}（{it['article']}、p.{it['page']}）{c}／確認文書：{docs}"


# ---------------- ③ 修正案を AI で整える（任意） ----------------
def polish_with_ai(findings: list[Finding], model: str) -> None:
    import anthropic
    client = anthropic.Anthropic()
    for x in findings:
        if x.judgment == "適合":
            continue
        resp = client.beta.messages.create(
            model=model, max_tokens=2000, output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            system=("あなたは介護事業所の内部監査の担当者を手伝います。渡された判定結果だけをもとに、"
                    "担当者がそのまま使える修正の手順を日本語で 3 行以内にまとめてください。"
                    "記録を後から作ったり書き換えたりする案は出さないでください。判定は変えないでください。"),
            messages=[{"role": "user", "content": json.dumps(asdict(x), ensure_ascii=False)}],
        )
        if resp.stop_reason != "refusal":
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if text:
                x.fix = text


# ---------------- 出力 ----------------
COLS = [("item_id", "項目"), ("category", "区分"), ("title", "確認項目"), ("judgment", "判定"), ("detail", "内容"),
        ("evidence", "根拠データ"), ("basis", "適用基準"), ("fix", "修正案・改善対応案"), ("missing", "不足書類・データ"),
        ("rule_version", "ルールの版"), ("mhlw_ref", "厚労省の確認項目・確認文書")]
COLOR = {"不適合": "#f8d7da", "要改善": "#fff3cd", "助言": "#d1ecf1", "判定不能・要確認": "#e2e3e5", "適合": "#d4edda"}


def summary(findings):
    return {j: sum(1 for x in findings if x.judgment == j) for j in JUDGES}


def write_outputs(findings, d: Data, ver: dict, fte: dict, out_dir: str, as_of: dt.date, refs_src: str = "") -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    findings = sorted(findings, key=lambda x: (JUDGES.index(x.judgment), x.item_id))
    base = os.path.join(out_dir, f"audit_{d.office.get('事業所番号', 'X')}_{as_of:%Y%m}")
    paths = []
    with open(base + ".csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow([j for _, j in COLS])
        for x in findings:
            w.writerow([getattr(x, k) for k, _ in COLS])
    paths.append(base + ".csv")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import PatternFill, Alignment, Font
        wb = Workbook()
        ws = wb.active
        ws.title = "監査レポート"
        ws.append([j for _, j in COLS])
        for c in ws[1]:
            c.font = Font(name="游ゴシック", bold=True)
        for x in findings:
            ws.append([getattr(x, k) for k, _ in COLS])
            ws.cell(ws.max_row, 4).fill = PatternFill("solid", fgColor=COLOR[x.judgment][1:])
        for col, wdt in zip("ABCDEFGHIJK", [7, 7, 30, 12, 60, 18, 26, 50, 24, 14, 60]):
            ws.column_dimensions[col].width = wdt
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")
                c.font = Font(name="游ゴシック")
        ws2 = wb.create_sheet("不適合・要改善一覧")
        ws2.append(["項目", "確認項目", "判定", "内容", "修正案"])
        for x in findings:
            if x.judgment in ("不適合", "要改善"):
                ws2.append([x.item_id, x.title, x.judgment, x.detail, x.fix])
        ws3 = wb.create_sheet("不足データ")
        ws3.append(["項目", "不足書類・データ"])
        for x in findings:
            if x.missing:
                ws3.append([x.item_id, x.missing])
        ws4 = wb.create_sheet("常勤換算")
        ws4.append(["職種", "常勤換算（人）"])
        for k, v in sorted(fte.items()):
            ws4.append([k, v])
        wb.save(base + ".xlsx")
        paths.append(base + ".xlsx")
    except ImportError:
        pass
    s = summary(findings)
    rows = "".join(
        f"<tr><td style='white-space:nowrap'>{x.item_id}</td><td>{html.escape(x.title)}</td><td style='background:{COLOR[x.judgment]};white-space:nowrap'><b>{x.judgment}</b></td>"
        f"<td>{html.escape(x.detail)}</td><td>{html.escape(x.fix)}</td><td>{html.escape(x.missing)}</td><td>{html.escape(x.basis)}<br><span style='color:#555;font-size:12px'>{html.escape(x.mhlw_ref)}</span></td></tr>"
        for x in findings)
    badges = "".join(f"<span style='background:{COLOR[j]};padding:4px 10px;border-radius:12px;margin-right:6px'>{j} {n}</span>" for j, n in s.items())
    fte_txt = "、".join(f"{k} {v}" for k, v in sorted(fte.items()))
    page = f"""<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>内部監査レポート</title>
<body style="font-family:'游ゴシック','Yu Gothic','YuGothic','メイリオ','Meiryo','ヒラギノ角ゴ ProN','Hiragino Kaku Gothic ProN','MS Pゴシック','IPAPGothic',sans-serif;margin:24px;color:#222;line-height:1.6">
<h1 style="margin:0">内部監査レポート：{html.escape(d.office.get('事業所名', ''))}（{html.escape(d.office.get('サービス', ''))}）</h1>
<p style="color:#555">対象月 {html.escape(d.office.get('対象月', ''))}／監査日 {as_of}／ルールの版 {html.escape(ver['version'])}（適用開始 {ver['effective_from']}、{html.escape(ver['source'])}）<br>
※デモ用の架空データと簡略化したルール。判定は担当者が確かめてから使う。<br>根拠：厚生労働省「確認項目及び確認文書」（<a href="{html.escape(refs_src)}">{html.escape(refs_src)}</a>）</p>
<p>{badges}</p><p style="font-size:14px">常勤換算（人）：{html.escape(fte_txt)}</p>
<table style="border-collapse:collapse;font-size:13px;line-height:1.6" border="1" cellpadding="7">
<tr style="background:#1f4e79;color:#fff"><th>項目</th><th>確認項目</th><th>判定</th><th>内容（根拠）</th><th>修正案・改善対応案</th><th>不足書類・データ</th><th>適用基準（厚労省の確認項目）</th></tr>
{rows}</table></body></html>"""
    with open(base + ".html", "w", encoding="utf-8") as fh:
        fh.write(page)
    paths.append(base + ".html")
    return paths


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="sample_data")
    p.add_argument("--rules", default="rules/tsusho_kaigo.json")
    p.add_argument("--as-of", default="2026-11-30", help="監査日（この日に有効なルールの版を使う）")
    p.add_argument("--out", default="out")
    p.add_argument("--refs", default="refs/mhlw_106_tsusho.json", help="厚労省の確認項目の表（build_refs.py で作る）")
    p.add_argument("--ai", action="store_true", help="修正案を Claude で整える")
    p.add_argument("--model", default="claude-opus-5-5")
    a = p.parse_args(argv)
    as_of = dt.date.fromisoformat(a.as_of)
    with open(a.rules, encoding="utf-8") as fh:
        rules = json.load(fh)
    ver = pick_version(rules, as_of)
    d = load(a.data)
    findings = run_checks(d, ver, as_of)
    refs = {}
    if a.refs and os.path.exists(a.refs):
        with open(a.refs, encoding="utf-8") as fh:
            refs = json.load(fh)
        attach_refs(findings, ver, refs)
    if a.ai:
        polish_with_ai(findings, a.model)
    month_days = 30
    paths = write_outputs(findings, d, ver, fte_by_role(d, ver["params"], month_days), a.out, as_of, refs.get("source", ""))
    print("判定:", summary(findings), file=sys.stderr)
    for x in paths:
        print("出力:", x, file=sys.stderr)
    return findings


if __name__ == "__main__":
    main()
