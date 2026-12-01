"""お金もネットも使わないテスト：python test_audit.py"""
import datetime as dt
import json
import os
import tempfile

import audit as A
import extract as E

HERE = os.path.dirname(os.path.abspath(__file__))
RULES = json.load(open(os.path.join(HERE, "rules", "tsusho_kaigo.json"), encoding="utf-8"))


def run(as_of="2026-11-30"):
    d = A.load(os.path.join(HERE, "sample_data"))
    ver = A.pick_version(RULES, dt.date.fromisoformat(as_of))
    return d, ver, A.run_checks(d, ver, dt.date.fromisoformat(as_of))


def by(findings, item, judgment):
    return [x for x in findings if x.item_id == item and x.judgment == judgment]


def test_finds_all_planted_problems():
    _, _, fs = run()
    assert by(fs, "P-02", "不適合") and "2026-11-11" in by(fs, "P-02", "不適合")[0].detail
    assert by(fs, "P-03", "不適合") and "2026-11-25" in by(fs, "P-03", "不適合")[0].detail
    assert by(fs, "P-04", "不適合") and "2026-11-18" in by(fs, "P-04", "不適合")[0].detail
    assert by(fs, "P-06", "要改善") and "小林" in by(fs, "P-06", "要改善")[0].detail
    assert by(fs, "U-01", "要改善") and "U05" in by(fs, "U-01", "要改善")[0].detail
    assert by(fs, "U-02", "不適合") and "U03" in by(fs, "U-02", "不適合")[0].detail
    assert by(fs, "U-02", "助言") and "U07" in by(fs, "U-02", "助言")[0].detail
    assert by(fs, "U-03", "不適合") and "U02 2026-11-20" in by(fs, "U-03", "不適合")[0].detail
    assert by(fs, "O-02", "不適合")
    assert by(fs, "O-04", "要改善")


def test_ok_items_stay_ok():
    _, _, fs = run()
    for item in ("P-01", "O-01", "O-05"):
        assert by(fs, item, "適合"), item


def test_care_staff_formula():
    # 利用者 20 人・提供 7 時間 → (ceil((20-15)/5)+1) × 7 = 14 時間
    _, _, fs = run()
    assert "必要 14 時間" in by(fs, "P-04", "不適合")[0].detail


def test_rule_version_switch():
    _, v24, fs24 = run("2026-11-30")
    _, v27, fs27 = run("2027-04-30")
    assert v24["version"] == "2024-04" and v27["version"].startswith("2027-04")
    assert by(fs24, "O-03", "適合") and by(fs27, "O-03", "要改善")  # 研修の回数の条件が変わった
    assert by(fs27, "O-06", "不適合") and not [x for x in fs24 if x.item_id == "O-06"]


def test_missing_file_is_unknown_not_ok():
    tmp = tempfile.mkdtemp()
    for name in ("office.csv", "staff.csv", "shifts.csv", "daily_users.csv", "users.csv"):
        open(os.path.join(tmp, name), "w", encoding="utf-8-sig").write(open(os.path.join(HERE, "sample_data", name), encoding="utf-8-sig").read())
    d = A.load(tmp)
    fs = A.run_checks(d, A.pick_version(RULES, dt.date(2026, 11, 30)), dt.date(2026, 11, 30))
    assert any(x.judgment == "判定不能・要確認" and "visits.csv" in x.detail for x in fs)


def test_outputs_written():
    d, ver, fs = run()
    out = tempfile.mkdtemp()
    paths = A.write_outputs(fs, d, ver, A.fte_by_role(d, ver["params"], 30), out, dt.date(2026, 11, 30))
    assert any(p.endswith(".html") for p in paths) and any(p.endswith(".csv") for p in paths)


class _B:
    type = "text"
    def __init__(self, t): self.text = t


class _R:
    def __init__(self, t): self.content, self.stop_reason = [_B(t)], "end_turn"


class _C:
    def __init__(self, t):
        self.kw = None
        outer = self
        class M:
            def create(self, **kw):
                outer.kw = kw
                return _R(t)
        self.messages = M()


def test_extract_uses_schema_and_parses():
    pdf = os.path.join(tempfile.mkdtemp(), "x.pdf")
    open(pdf, "wb").write(b"%PDF-1.4 dummy")
    c = _C(json.dumps({"rows": [{"日付": "2026-11-02", "職員ID": "E01", "開始": "08:30", "終了": "17:30", "要確認": ""}]}))
    rows = E.extract(c, "shifts", pdf)
    assert rows[0]["職員ID"] == "E01"
    assert c.kw["output_config"]["format"]["type"] == "json_schema"
    assert c.kw["messages"][0]["content"][0]["type"] == "document"



def test_mhlw_refs_attached():
    refs = json.load(open(os.path.join(HERE, "refs", "mhlw_106_tsusho.json"), encoding="utf-8"))
    names = {it["name"]: it["article"] for it in refs["items"]}
    assert names["通所介護計画の作成"] == "第99条" and names["事故発生時の対応"] == "第104条の3"
    d, ver, fs = run()
    A.attach_refs(fs, ver, refs)
    u02 = by(fs, "U-02", "不適合")[0]
    assert "第99条" in u02.mhlw_ref and "同意" in u02.mhlw_ref
    assert "記載なし" in [x for x in fs if x.item_id == "O-05"][0].mhlw_ref


if __name__ == "__main__":
    for k, fn in list(globals().items()):
        if k.startswith("test_"):
            fn()
            print("ok", k)
