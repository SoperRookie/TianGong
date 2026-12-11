"""历史用例入库测试（F-7-2）：三格式解析、导出→导入回环、优先级归一、入库检索。"""

import pytest

from app.exporters import export_csv, export_excel, export_xmind
from app.knowledge import KnowledgeService, KnowledgeStore
from app.knowledge.importers import (
    CaseImportError,
    normalize_priority,
    parse_cases_file,
    render_case_chunk,
)
from app.templates import TestCase
from tests.stubs import make_case
from tests.test_knowledge import StubEmbedder, _VOCAB


def _cases() -> list[TestCase]:
    return [
        TestCase.model_validate(make_case()),
        TestCase.model_validate(
            make_case(
                case_id="TC-投注-001",
                module="投注",
                title="验证赔率结算正确",
                priority="P0",
                precondition="已进入牌桌",
                steps=[
                    {"action": "下注一对玩法", "expected": "扣款成功"},
                    {"action": "开牌为一对", "expected": "按4.8赔率派彩"},
                ],
            )
        ),
    ]


# ---- 导出 → 导入回环：与导出器互为镜像 ----


@pytest.mark.parametrize("fmt", ["xlsx", "csv", "xmind"])
def test_roundtrip_with_exporters(tmp_path, fmt):
    exporter = {"xlsx": export_excel, "csv": export_csv, "xmind": export_xmind}[fmt]
    path = exporter(_cases(), tmp_path / f"用例.{fmt}")
    parsed = parse_cases_file(path)
    assert len(parsed) == 2
    bet = next(c for c in parsed if c["title"] == "验证赔率结算正确")
    assert bet["priority"] == "P0"
    assert bet["precondition"] == "已进入牌桌"
    assert len(bet["steps"]) == 2
    assert bet["steps"][1]["action"] == "开牌为一对"
    assert bet["steps"][1]["expected"] == "按4.8赔率派彩"
    assert "投注" in bet["module"]


def test_priority_normalization():
    assert normalize_priority("p4") == "P3"
    assert normalize_priority("P5") == "P3"
    assert normalize_priority("p1") == "P1"
    assert normalize_priority("高") == "高"  # 自定义枚举原样保留（F-4-1）


def test_render_case_chunk_contains_key_fields():
    text = render_case_chunk({
        "case_id": "TC-1", "module": "投注", "title": "验证限红", "priority": "P2",
        "precondition": "已入座", "steps": [{"action": "超限下注", "expected": "提示超出限红"}],
        "remark": "",
    })
    assert "【历史用例】验证限红" in text
    assert "优先级：P2" in text
    assert "超限下注 → 预期：提示超出限红" in text


def test_tabular_without_title_column_rejected(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("字段A,字段B\n1,2\n", encoding="utf-8-sig")
    with pytest.raises(CaseImportError, match="标题"):
        parse_cases_file(path)


def test_unsupported_format_rejected(tmp_path):
    path = tmp_path / "cases.docx"
    path.write_text("x")
    with pytest.raises(CaseImportError, match="格式"):
        parse_cases_file(path)


def test_xmind_bare_test_point_becomes_title_only_case(tmp_path):
    # 团队脑图中常见：无标签无备注的叶子节点是纯测试点
    import json, zipfile

    sheet = [{
        "rootTopic": {
            "title": "项目",
            "children": {"attached": [{
                "title": "模块A",
                "children": {"attached": [{"title": "验证断线重连"}]},
            }]},
        }
    }]
    path = tmp_path / "点.xmind"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content.json", json.dumps(sheet, ensure_ascii=False))
    parsed = parse_cases_file(path)
    assert parsed == [{
        "case_id": "", "module": "模块A", "title": "验证断线重连", "priority": "",
        "precondition": "", "steps": [], "remark": "",
    }]


async def test_ingest_cases_searchable(tmp_path):
    store = KnowledgeStore(":memory:", dimensions=len(_VOCAB))
    service = KnowledgeService(store, StubEmbedder())
    path = export_excel(_cases(), tmp_path / "历史用例.xlsx")
    doc = await service.ingest_cases(path, space="game1")
    assert doc.category == "test_cases"
    assert doc.chunk_count == 2
    hits = await service.search("赔率结算", category="test_cases")
    assert hits and "验证赔率结算正确" in hits[0].text


# ---- 禅道导出兼容 ----

_ZENTAO_HEADERS = ["用例编号", "所属产品", "所属模块", "相关需求", "用例标题", "前置条件", "步骤", "预期", "关键词", "用例类型", "优先级", "适用阶段", "用例状态"]


def _zentao_rows():
    return [
        ["1", "天工", "/账号/登录", "", "正确账号密码登录成功", "已注册账号",
         "1. 打开登录页\n2. 输入正确账号密码\n2.1 点击登录", "1. 显示登录表单\n2. 进入首页\n2.1 显示用户名", "登录,冒烟", "功能测试", "1", "功能测试阶段", "正常"],
        ["2", "天工", "/账号/登录", "", "密码错误提示", "",
         "1. 输入错误密码", "1. 提示用户名或密码错误", "", "功能测试", "3", "功能测试阶段", "正常"],
        ["3", "天工", "", "", "第四档并入P3", "", "1. 操作", "1. 结果", "", "", "4", "", ""],
    ]


def test_zentao_csv_数字优先级与模块路径(tmp_path):
    import csv
    path = tmp_path / "禅道导出.csv"
    with path.open("w", encoding="gb18030", newline="") as fh:  # 禅道/Windows 常见 GBK 编码
        w = csv.writer(fh)
        w.writerow(_ZENTAO_HEADERS)
        w.writerows(_zentao_rows())
    cases = parse_cases_file(path)
    assert [c["priority"] for c in cases] == ["P0", "P2", "P3"]
    assert cases[0]["module"] == "账号/登录" and cases[2].get("module", "") == ""
    assert [s["action"] for s in cases[0]["steps"]] == ["打开登录页", "输入正确账号密码", "点击登录"]
    assert cases[0]["steps"][2]["expected"] == "显示用户名"
    assert cases[0]["keywords"] == "登录,冒烟"


def test_zentao_xlsx_数字单元格与br换行(tmp_path):
    from openpyxl import Workbook
    path = tmp_path / "禅道导出.xlsx"
    wb = Workbook(); ws = wb.active
    ws.append(_ZENTAO_HEADERS)
    row = list(_zentao_rows()[1]); row[10] = 2  # 数字单元格
    row[6] = "1. 输入错误密码<br />2. 点击登录"; row[7] = "1. 无<br />2. 提示用户名或密码错误"
    ws.append(row); wb.save(path)
    cases = parse_cases_file(path)
    assert cases[0]["priority"] == "P1"
    assert [s["action"] for s in cases[0]["steps"]] == ["输入错误密码", "点击登录"]
    assert cases[0]["steps"][1]["expected"] == "提示用户名或密码错误"


def test_zentao_xls_其实是html表格(tmp_path):
    path = tmp_path / "禅道导出.xls"
    head = "<tr>" + "".join(f"<th>{h}</th>" for h in _ZENTAO_HEADERS) + "</tr>"
    body = "".join("<tr>" + "".join(f"<td>{c.replace(chr(10), '<br />')}</td>" for c in r) + "</tr>" for r in _zentao_rows())
    path.write_text(f"<html><body><table>{head}{body}</table></body></html>", encoding="utf-8")
    cases = parse_cases_file(path)
    assert len(cases) == 3 and cases[0]["title"] == "正确账号密码登录成功"
    assert cases[0]["steps"][1]["action"] == "输入正确账号密码"


def test_二进制xls给出明确提示(tmp_path, monkeypatch):
    """旧版二进制 xls 交 LibreOffice 转成 xlsx 再读；服务器没装或转不了时提示另存。"""
    monkeypatch.setattr("app.parsers.convert.soffice_path", lambda: None)
    path = tmp_path / "old.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    with pytest.raises(CaseImportError, match="xlsx 或 csv"):
        parse_cases_file(path)


def test_ai用例仍要求每步有预期_存量导入放宽():
    from pydantic import ValidationError
    from app.agents.graph import rule_check
    raw = {**make_case(), "steps": [{"action": "点击登录", "expected": ""}]}
    # 存量数据：预期可空（历史简化用例导入、后续维护不被拦）
    assert TestCase.model_validate(raw).steps[0].expected == ""
    with pytest.raises(ValidationError):  # 动作仍不能为空
        TestCase.model_validate({**raw, "steps": [{"action": " ", "expected": "x"}]})
    # AI 路径：评审规则校验与生成解析要求每步必有预期
    with pytest.raises(ValidationError):
        TestCase.model_validate(raw, context={"require_expected": True})
    assert any("预期结果不能为空" in i["problem"] for i in rule_check([raw]))


def test_步骤预期按编号分条_预期多行并入上一条_预期条数多于步骤并入最后一步():
    from app.knowledge.importers import _pair_steps

    # 一步操作、预期里编号列了多个字段检查项 → 一步，预期合在一起（之前拆成多步、后面的动作为空）
    steps = _pair_steps("1. 打开日榜实时排名页面", "1. 商户名称显示正确\n2. 排名按积分降序\n3. 积分保留两位小数")
    assert len(steps) == 1 and steps[0]["action"] == "打开日榜实时排名页面" and steps[0]["expected"].count("\n") == 2
    # 编号内换行：没编号的行并入上一条
    steps = _pair_steps("1. 输入账号\n2. 点击登录", "1. 账号回显\n   格式校验通过\n2. 跳转首页")
    assert [s["expected"] for s in steps] == ["账号回显\n格式校验通过", "跳转首页"]
    # 整格没编号：每行一条；动作多于预期的预期留空
    steps = _pair_steps("打开页面\n点击按钮", "弹出确认框")
    assert steps == [{"action": "打开页面", "expected": "弹出确认框"}, {"action": "点击按钮", "expected": ""}]
    # 没有动作：留给校验报错
    assert _pair_steps("", "1. 有预期没步骤") == [{"action": "", "expected": "有预期没步骤"}]


def test_终稿不合法原因可读():
    from app.tasks.final_apply import apply_final

    plan = apply_final([], [{"case_id": "TC-登录-001", "module": "登录", "title": "没步骤", "priority": "P1", "steps": []},
                           {"case_id": "TC-登录-002", "module": "登录", "title": "动作为空", "priority": "P1",
                            "steps": [{"action": "", "expected": "有预期"}]},
                           {"case_id": "TC-登录-003", "module": "登录", "title": "优先级错", "priority": "P9",
                            "steps": [{"action": "a", "expected": "b"}]}], lambda: "u")
    assert plan["invalid"] == ["第 1 条「没步骤」：步骤至少要有一步", "第 2 条「动作为空」：步骤第 1 步操作测试步骤不能为空",
                               "第 3 条「优先级错」：优先级只能是 P0 / P1 / P2 / P3"]


def test_zentao_export_extra_columns_not_mistaken(tmp_path):
    """禅道导出的统计列与执行结果列排在内容列前面时，也不能被当成用例编号 / 关键词 / 预期结果。"""
    path = tmp_path / "禅道.csv"
    path.write_text(
        '"S","R","B","结果","实际情况","用例编号","所属模块","用例标题","步骤","预期","关键词","优先级"\n'
        '"3","40","0","通过","1. \n2. ","145488","/游戏/百家乐(#12)","切桌后玩法保持","1. 下注\n2. 切桌","1. 下注成功\n2. 玩法不变","功能用例","2"\n',
        encoding="utf-8-sig",
    )
    [case] = parse_cases_file(path)
    assert case["case_id"] == "145488" and case["keywords"] == "功能用例" and case["module"] == "游戏/百家乐"
    assert case["priority"] == "P1"
    assert case["steps"] == [{"action": "下注", "expected": "下注成功"}, {"action": "切桌", "expected": "玩法不变"}]


def test_表格按内容识别_扩展名不对也能导(tmp_path):
    """扩展名是 .xlsx 但内容不是 xlsx 的文件（HTML 表格 / CSV / 制表符分隔文本），以及内容是 xlsx 但扩展名是 .xls 的，都按内容读。"""
    import shutil

    head = "<tr>" + "".join(f"<th>{h}</th>" for h in _ZENTAO_HEADERS) + "</tr>"
    body = "".join("<tr>" + "".join(f"<td>{c.replace(chr(10), '<br />')}</td>" for c in r) + "</tr>" for r in _zentao_rows())
    html = tmp_path / "a1b2c3d4_禅道导出.xlsx"
    html.write_text(f"<html><body><table>{head}{body}</table></body></html>", encoding="utf-8")
    assert len(parse_cases_file(html)) == 3

    as_csv = tmp_path / "其实是csv.xlsx"
    as_csv.write_text("所属模块,用例标题,步骤,预期\n登录,正确账号密码登录,1. 输入账号密码,1. 登录成功\n", encoding="utf-8-sig")
    assert [c["title"] for c in parse_cases_file(as_csv)] == ["正确账号密码登录"]
    as_tsv = tmp_path / "制表符分隔.xlsx"
    as_tsv.write_text("所属模块\t用例标题\t步骤\t预期\n登录\t密码错误提示\t1. 输入错误密码\t1. 提示密码错误\n", encoding="utf-8")
    assert [c["title"] for c in parse_cases_file(as_tsv)] == ["密码错误提示"]

    real = export_excel(_cases(), tmp_path / "历史用例.xlsx")
    renamed = tmp_path / "历史用例.xls"
    shutil.copyfile(real, renamed)
    assert len(parse_cases_file(renamed)) == len(parse_cases_file(real))

    junk = tmp_path / "a1b2c3d4_加密过.xlsx"
    junk.write_bytes(bytes(range(256)) * 8)
    with pytest.raises(CaseImportError, match="^加密过.xlsx 不是有效的 Excel 文件.*另存为 xlsx 或 csv"):
        parse_cases_file(junk)


def test_xlsx当前工作表不是用例表时取认得出标题列的那张(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    note = wb.active
    note.title = "填写说明"
    note.append(["本模板用于导入用例"])
    ws = wb.create_sheet("用例")
    ws.append(["所属模块", "用例标题", "步骤", "预期"])
    ws.append(["登录", "正确账号密码登录", "1. 输入账号密码", "1. 登录成功"])
    path = tmp_path / "带说明页.xlsx"
    wb.save(path)
    assert [c["title"] for c in parse_cases_file(path)] == ["正确账号密码登录"]


def test_旧版xls改名成xlsx_转换后导入(tmp_path):
    """真正的旧版 Excel 改了扩展名（生产上报「不是有效的压缩文档」的那种）：按内容识别出来，转成 xlsx 再读。"""
    from app.parsers.convert import convert, soffice_path

    if soffice_path() is None:
        pytest.skip("本机没有 LibreOffice")
    real = export_excel(_cases(), tmp_path / "历史用例.xlsx")
    old = convert(real, "xls")
    disguised = tmp_path / "用例.xlsx"
    disguised.write_bytes(old.read_bytes())
    assert disguised.read_bytes()[:4] == b"\xd0\xcf\x11\xe0"
    assert [c["title"] for c in parse_cases_file(disguised)] == [c["title"] for c in parse_cases_file(real)]
