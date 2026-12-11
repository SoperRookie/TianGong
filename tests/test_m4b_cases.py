"""M4b：人工用例集、人工新增/复制（草稿 → 提交评审）、Excel 导入五步校验、批量维护与乐观锁。"""

import httpx
import pytest
from asgi_lifespan import LifespanManager

from app.main import app
from tests.stubs import make_case


@pytest.fixture
async def client():
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def _manual_task(client) -> str:
    await client.post("/api/v1/projects", json={"name": "P"})
    resp = await client.post("/api/v1/projects/P/manual-task", json={"title": "登录模块手工用例"})
    assert resp.status_code == 200, resp.text
    return resp.json()["task_id"]


async def test_人工新增_复制_草稿提交评审(client):
    tid = await _manual_task(client)
    body = {"module": "登录", "title": "验证码过期", "priority": "P1", "steps": [{"action": "等待 5 分钟后提交", "expected": "提示验证码已过期"}], "keywords": "登录、验证码"}
    r = (await client.post(f"/api/v1/tasks/{tid}/cases", json=body)).json()
    c = r["case"]
    assert c["case_id"] == "TC-登录-001" and c["source"] == "manual" and c["version"] == 1
    task = (await client.get(f"/api/v1/tasks/{tid}")).json()
    assert task["case_reviews"][c["uid"]]["status"] == "draft"
    # 草稿不能直接通过；提交评审后可通过
    resp = await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": c["case_id"], "action": "approve"}]})
    assert resp.status_code == 409
    await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": c["case_id"], "action": "submit"}]})
    task = (await client.get(f"/api/v1/tasks/{tid}")).json()
    assert task["case_reviews"][c["uid"]]["status"] == "pending"
    assert (await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": c["case_id"], "action": "approve"}]})).status_code == 200
    # 复制：草稿、来源 copy、标题带副本、版本历史首版
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/{c['uid']}/copy")).json()
    dup = r["case"]
    assert dup["title"].endswith("（副本）") and dup["source"] == "copy" and dup["case_id"] == "TC-登录-002"
    task = (await client.get(f"/api/v1/tasks/{tid}")).json()
    assert task["case_reviews"][dup["uid"]]["status"] == "draft"
    vers = (await client.get(f"/api/v1/tasks/{tid}/versions", params={"kind": "case", "entity_id": dup["uid"]})).json()
    assert vers["versions"][0]["source"] == "manual"
    # 非法用例被拒
    assert (await client.post(f"/api/v1/tasks/{tid}/cases", json={**body, "title": ""})).status_code == 400
    # 用例中心只收录正式用例：草稿不进入
    lib = (await client.get("/api/v1/cases", params={"project": "P"})).json()
    assert {x["review"] for x in lib["cases"]} == {"approved"} and all(x["uid"] != dup["uid"] for x in lib["cases"])


async def test_Excel导入五步校验(client, tmp_path):
    tid = await _manual_task(client)
    await client.post(f"/api/v1/tasks/{tid}/cases", json={"module": "登录", "title": "已存在的用例", "steps": [{"action": "a", "expected": "b"}]})
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append(["用例编号", "模块", "用例标题", "优先级", "前置条件", "操作步骤", "预期结果", "关键词", "备注"])
    ws.append(["TC-登录-001", "登录", "正常登录", "P1", "", "1. 输入正确账号", "1. 登录成功", "登录", ""])
    ws.append(["TC-登录-002", "登录", "已存在的用例", "P1", "", "1. x", "1. y", "", ""])
    ws.append(["TC-登录-003", "登录", "正常登录", "P2", "", "1. 重复标题", "1. z", "", ""])
    ws.append(["TC-登录-004", "", "缺模块缺预期", "P3", "", "1. 步骤", "", "", ""])
    ws.append(["TC-登录-005", "", "缺模块", "P3", "", "1. 步骤", "1. 结果", "", ""])
    ws.append(["TC-登录-006", "登录", "优先级写错", "紧急", "", "1. 步骤", "1. 结果", "", ""])
    path = tmp_path / "导入.xlsx"; wb.save(path)
    with open(path, "rb") as fh:
        resp = await client.post(f"/api/v1/tasks/{tid}/cases/import/preview", files={"file": ("导入.xlsx", fh.read(), "application/octet-stream")})
    assert resp.status_code == 200, resp.text
    pv = resp.json()
    assert pv["total"] == 6 and pv["errors"] == 1 and pv["duplicates"] == 2 and pv["as_points"] == 0
    rows = {r["row"]: r for r in pv["rows"]}
    assert rows[1]["errors"] == [] and not rows[1]["dup"]
    # 标题重复不再是错误：照常导入，标「需人工处理」
    assert rows[2]["errors"] == [] and rows[2]["dup"] and any("与任务内已有用例标题重复" in w for w in rows[2]["warnings"])
    assert rows[3]["errors"] == [] and rows[3]["dup"] and any("与第 1 行标题重复" in w for w in rows[3]["warnings"])
    assert any("优先级" in e for e in rows[6]["errors"])
    assert rows[4]["errors"] == [] and any("无预期结果" in w for w in rows[4]["warnings"])  # 历史简化用例：缺预期只警告
    assert rows[5]["errors"] == [] and rows[5]["case"]["module"] == "未分组" and "缺少模块" in " ".join(rows[5]["warnings"])
    # 有错误行：不显式选择只导有效行则拒绝
    resp = await client.post(f"/api/v1/tasks/{tid}/cases/import/confirm", json={"token": pv["token"]})
    assert resp.status_code == 400 and "1 行" in resp.json()["detail"]
    resp = await client.post(f"/api/v1/tasks/{tid}/cases/import/confirm", json={"token": pv["token"], "only_valid": True})
    assert resp.status_code == 200 and resp.json()["imported"] == 5 and resp.json()["skipped"] == 1 and resp.json()["duplicates"] == 2
    task = (await client.get(f"/api/v1/tasks/{tid}")).json()
    imported = [c for c in task["result"]["cases"] if c["source"] == "import"]
    assert len(imported) == 5 and all(task["case_reviews"][c["uid"]]["status"] == "draft" for c in imported)
    # 重复的两条各和原件配成一对，进「疑似重复」待人工处置
    pairs = task["case_dup_pairs"]
    assert len(pairs) == 2 and all(p["status"] == "open" and p["source"] == "import" and p["verdict"] == "重复" for p in pairs)
    assert {(p["a_title"], p["b_title"]) for p in pairs} == {("已存在的用例", "已存在的用例"), ("正常登录", "正常登录")}
    exist = next(p for p in pairs if p["a_title"] == "已存在的用例")
    assert next(c for c in task["result"]["cases"] if c["uid"] == exist["a_uid"])["source"] == "manual"
    # 人工确认都保留 → 这一对不再待处置
    r = await client.post(f"/api/v1/tasks/{tid}/cases/dup-pairs/{exist['key']}", json={"action": "ignore", "note": "两条都要"})
    assert r.status_code == 200 and [p["status"] for p in r.json()["case_dup_pairs"]].count("open") == 1
    blank = next(c for c in imported if c["title"] == "缺模块缺预期")
    assert blank["steps"][0]["action"] == "步骤" and blank["steps"][0]["expected"] == ""
    # 令牌一次性
    assert (await client.post(f"/api/v1/tasks/{tid}/cases/import/confirm", json={"token": pv["token"], "only_valid": True})).status_code == 404
    # 模板下载
    resp = await client.get("/api/v1/cases/import-template")
    assert resp.status_code == 200 and resp.content[:2] == b"PK"


async def test_批量维护_乐观锁_回收站(client):
    tid = await _manual_task(client)
    uids = []
    for i in range(3):
        r = (await client.post(f"/api/v1/tasks/{tid}/cases", json={"module": "登录", "title": f"用例{i}", "steps": [{"action": "a", "expected": "b"}]})).json()
        uids.append(r["case"]["uid"])
    # 批量提交评审 → 全部 pending
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids, "action": "submit"})).json()
    assert len(r["applied"]) == 3 and all(v["status"] == "pending" for v in r["case_reviews"].values())
    # 批量改优先级：带页面版本，其中一条版本过期 → 冲突跳过
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch",
                           json={"uids": uids, "action": "set_priority", "value": "p0", "base_versions": {uids[0]: 1, uids[1]: 99}})).json()
    assert [c["uid"] for c in r["conflicts"]] == [uids[1]] and len(r["applied"]) == 2
    by = {c["uid"]: c for c in r["cases"]}
    assert by[uids[0]]["priority"] == "P0" and by[uids[0]]["version"] == 2 and by[uids[1]]["priority"] == "P2"
    # 批量加标签（追加去重）与改模块
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids[:1], "action": "add_keywords", "value": "回归, 冒烟"})).json()
    assert r["cases"][0]["keywords"] == "回归、冒烟"
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids, "action": "set_module", "value": "账号"})).json()
    assert all(c["module"] == "账号" and c["case_id"].startswith("TC-账号-") for c in r["cases"])
    # 已通过锁定的用例跳过
    await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": r["cases"][0]["case_id"], "action": "approve"}]})
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids[:1], "action": "set_priority", "value": "P3"})).json()
    assert r["skipped"][0]["reason"].startswith("已通过并锁定")
    # 批量删除 → 回收站可恢复
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids[1:], "action": "delete"})).json()
    assert len(r["applied"]) == 2 and len(r["cases"]) == 1
    bin_items = (await client.get(f"/api/v1/tasks/{tid}/recycle-bin")).json()["items"]
    assert len(bin_items) == 2
    assert (await client.post(f"/api/v1/tasks/{tid}/recycle-bin/restore", json={"item_id": bin_items[0]["id"]})).status_code == 200
    assert (await client.post(f"/api/v1/tasks/{tid}/cases/batch", json={"uids": uids, "action": "explode"})).status_code == 400


async def test_Excel导入多文件合并预览(client, tmp_path):
    from openpyxl import Workbook

    tid = await _manual_task(client)
    header = ["用例编号", "模块", "用例标题", "优先级", "前置条件", "操作步骤", "预期结果", "关键词", "备注"]
    wb = Workbook(); ws = wb.active; ws.append(header)
    ws.append(["TC-登录-001", "登录", "正常登录", "P1", "", "1. 输入正确账号", "1. 登录成功", "", ""])
    ws.append(["TC-登录-002", "登录", "密码错误", "P2", "", "1. 输入错误密码", "1. 提示错误", "", ""])
    a = tmp_path / "登录.xlsx"; wb.save(a)
    wb = Workbook(); ws = wb.active; ws.append(header)
    ws.append(["TC-注册-001", "注册", "正常注册", "P1", "", "1. 填写资料", "1. 注册成功", "", ""])
    ws.append(["TC-注册-002", "注册", "正常登录", "P2", "", "1. 跨文件重复标题", "1. z", "", ""])
    b = tmp_path / "注册.xlsx"; wb.save(b)
    files = [("files", ("登录.xlsx", a.read_bytes(), "application/octet-stream")),
             ("files", ("注册.xlsx", b.read_bytes(), "application/octet-stream"))]
    resp = await client.post(f"/api/v1/tasks/{tid}/cases/import/preview", files=files)
    assert resp.status_code == 200, resp.text
    pv = resp.json()
    assert pv["files"] == ["登录.xlsx", "注册.xlsx"] and pv["total"] == 4 and pv["errors"] == 0 and pv["duplicates"] == 1
    rows = {(r["file"], r["row"]): r for r in pv["rows"]}
    assert rows[("登录.xlsx", 1)]["errors"] == [] and rows[("注册.xlsx", 1)]["errors"] == []
    assert any("登录.xlsx 第 1 行标题重复" in w for w in rows[("注册.xlsx", 2)]["warnings"])
    resp = await client.post(f"/api/v1/tasks/{tid}/cases/import/confirm", json={"token": pv["token"]})
    assert resp.status_code == 200 and resp.json()["imported"] == 4 and resp.json()["skipped"] == 0 and resp.json()["duplicates"] == 1
    # 一个文件都没选 → 400
    assert (await client.post(f"/api/v1/tasks/{tid}/cases/import/preview")).status_code == 400


async def test_用例中心筛选_执行状态_创建人_关键词覆盖步骤(client):
    tid = await _manual_task(client)
    mk = lambda module, title, action, **kw: {"module": module, "title": title, "priority": kw.get("priority", "P1"),
                                               "steps": [{"action": action, "expected": kw.get("expected", "成功")}], **{k: v for k, v in kw.items() if k in ("keywords", "remark", "precondition")}}
    cases = []
    for body in (mk("登录", "正常登录", "输入正确账号密码", keywords="登录"),
                 mk("登录", "锁定", "连续错误 5 次", priority="P0", remark="注意锁定时长"),
                 mk("注册", "注册成功", "填写手机号与验证码", precondition="手机号未注册")):
        c = (await client.post(f"/api/v1/tasks/{tid}/cases", json=body)).json()["case"]
        await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": c["case_id"], "action": "submit"}]})
        await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": c["case_id"], "action": "approve"}]})
        cases.append(c)
    lib = (await client.get("/api/v1/cases", params={"project": "P"})).json()
    assert lib["total"] == 3 and lib["module_counts"] == {"登录": 2, "注册": 1} and lib["creators"] == ["anonymous"]
    # 关键词覆盖步骤 / 备注 / 前置条件
    assert (await client.get("/api/v1/cases", params={"project": "P", "keyword": "验证码"})).json()["total"] == 1
    assert (await client.get("/api/v1/cases", params={"project": "P", "keyword": "锁定时长"})).json()["total"] == 1
    assert (await client.get("/api/v1/cases", params={"project": "P", "keyword": "未注册"})).json()["total"] == 1
    assert (await client.get("/api/v1/cases", params={"project": "P", "keyword": "不存在"})).json()["total"] == 0
    # 分项查询：编号 / 标题 / 关键词 / 步骤各查各的，几项一起按「且」组合；一项里多个词要同时命中
    q = lambda **kw: client.get("/api/v1/cases", params={"project": "P", **kw})
    assert [c["title"] for c in (await q(title="登录")).json()["cases"]] == ["正常登录"]
    assert (await q(title="锁定")).json()["total"] == 1 and (await q(title="验证码")).json()["total"] == 0   # 标题只查标题，不查步骤
    assert (await q(keywords="登录")).json()["total"] == 1 and (await q(keywords="锁定")).json()["total"] == 0  # 关键词只查关键词字段
    assert (await q(steps="验证码")).json()["total"] == 1 and (await q(steps="未注册")).json()["total"] == 1     # 步骤含前置条件
    assert (await q(steps="手机号 验证码")).json()["total"] == 1 and (await q(steps="手机号，密码")).json()["total"] == 0
    assert (await q(case_id="tc-登录-002")).json()["total"] == 1 and (await q(case_id="登录")).json()["total"] == 2
    assert (await q(case_id="登录", priority="P0")).json()["total"] == 1 and (await q(case_id="登录", title="锁定", steps="连续")).json()["total"] == 1
    assert (await q(case_id="登录", title="锁定", keywords="登录")).json()["total"] == 0
    # 来源：人工新增的归「人工编写」；每条带 source / source_kind，source_counts 是筛选前的分布
    r = (await q(source="manual")).json()
    assert r["total"] == 3 and r["source_counts"] == {"manual": 3} and all(c["source"] == "manual" and c["source_kind"] == "manual" for c in r["cases"])
    assert (await q(source="ai")).json()["total"] == 0 and (await q(source="ai")).json()["source_counts"] == {"manual": 3}
    assert (await q(source="x")).status_code == 400
    # 模块筛选不影响 module_counts（下拉始终显示全量条数）
    r = (await client.get("/api/v1/cases", params={"project": "P", "module": "注册"})).json()
    assert r["total"] == 1 and r["module_counts"] == {"登录": 2, "注册": 1}
    # 执行状态：未执行 3 条；在计划里执行一条后按状态筛
    assert (await client.get("/api/v1/cases", params={"project": "P", "exec_status": "none"})).json()["total"] == 3
    assert (await client.get("/api/v1/cases", params={"project": "P", "exec_status": "fail"})).json()["total"] == 0
    plan = (await client.post("/api/v1/plans", json={"project": "P", "name": "冒烟"})).json()
    pid = plan["plan_id"]
    assert (await client.post(f"/api/v1/plans/{pid}/cases", json={"task_id": tid})).status_code == 200
    run = (await client.post(f"/api/v1/plans/{pid}/runs", json={"name": "第 1 轮"})).json()
    items = (await client.get(f"/api/v1/plans/{pid}")).json()["items"]
    item_id = next(i["item_id"] for i in items if i["uid"] == cases[1]["uid"])
    resp = await client.post(f"/api/v1/plans/{pid}/runs/{run['run_id']}/results",
                             json={"items": [{"item_id": item_id, "status": "fail", "note": "锁定未生效", "reason": "系统缺陷"}]})
    assert resp.status_code == 200, resp.text
    assert [x["title"] for x in (await client.get("/api/v1/cases", params={"project": "P", "exec_status": "fail"})).json()["cases"]] == ["锁定"]
    assert (await client.get("/api/v1/cases", params={"project": "P", "exec_status": "none"})).json()["total"] == 2
    # 创建人
    assert (await client.get("/api/v1/cases", params={"project": "P", "created_by": "anonymous"})).json()["total"] == 3
    assert (await client.get("/api/v1/cases", params={"project": "P", "created_by": "nobody"})).json()["total"] == 0
    # 端：每条带 terminal，可按它筛选，terminal_counts 是筛选前的分布
    lib = (await q()).json()
    assert all(c["terminal"] for c in lib["cases"]) and sum(lib["terminal_counts"].values()) == 3
    t0 = lib["cases"][0]["terminal"]
    assert (await q(terminal=t0)).json()["total"] == lib["terminal_counts"][t0] and (await q(terminal="没有这个端")).json()["total"] == 0
    # 任务列表每行带已通过 / 已驳回数（设计任务页不再为它拉全部用例）
    row = next(t for t in (await client.get("/api/v1/tasks", params={"project": "P"})).json()["tasks"] if t["task_id"] == tid)
    assert row["case_count"] == 3 and row["case_approved"] == 3 and row["case_rejected"] == 0
    # 单条用例
    one = (await client.get(f"/api/v1/tasks/{tid}/cases/{cases[0]['uid']}")).json()
    assert one["case"]["title"] == "正常登录" and one["case"]["steps"] and one["review"]["status"] == "approved"
    assert (await client.get(f"/api/v1/tasks/{tid}/cases/nope")).status_code == 404
    # 只改审核状态的评审带回增量；用例库的缓存跟着任务变（解锁后不再是正式用例）
    r = (await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [{"case_id": cases[2]["case_id"], "action": "unlock", "comment": "要改"}]})).json()
    assert set(r["patch"]["case_reviews"]) == {cases[2]["uid"]} and len(r["patch"]["review_log"]) == 1
    assert r["patch"]["case_reviews"][cases[2]["uid"]]["status"] != "approved"
    assert (await q()).json()["total"] == 2
    # 计划详情 slim：快照不带步骤，单条接口取完整的；「分配给我」不带快照
    slim = (await client.get(f"/api/v1/plans/{pid}", params={"slim": "true"})).json()
    assert len(slim["items"]) == 3 and all(i["snapshot_slim"] and "steps" not in i["snapshot"] for i in slim["items"])
    assert slim["summary"] == (await client.get(f"/api/v1/plans/{pid}")).json()["summary"]
    full = (await client.get(f"/api/v1/plans/{pid}/items/{item_id}")).json()
    assert full["snapshot"]["steps"] and full["item_id"] == item_id
    assert (await client.get(f"/api/v1/plans/{pid}/items/nope")).status_code == 404
    # 响应压缩：大于 1KB 的响应在浏览器声明支持时压缩
    resp = await client.get(f"/api/v1/plans/{pid}", headers={"Accept-Encoding": "gzip"})
    assert resp.headers.get("content-encoding") == "gzip" and resp.json()["plan_id"] == pid


async def test_直接导入到项目_不用先建任务(client):
    """历史用例迁移：禅道导出的 CSV 直接导入项目，确认时自动新建用例集；失败不留空用例集。"""
    await client.post("/api/v1/projects", json={"name": "P"})
    before = len((await client.get("/api/v1/tasks", params={"project": "P"})).json()["tasks"])
    csv = (
        '"用例编号","所属产品","所属模块","相关需求","用例标题","前置条件","步骤","预期","关键词","优先级","用例类型","适用阶段","用例状态"\n'
        '"1","商城(#1)","/登录/密码登录(#3)","","正确密码登录","已注册账号","1. 输入账号密码\n2. 点击登录","1. 输入框显示内容\n2. 跳转首页","登录","1","功能测试","功能测试阶段","正常"\n'
        '"2","商城(#1)","/登录(#2)","","错误密码登录","","1. 输入错误密码并登录","1. 提示密码错误","","3","功能测试","功能测试阶段","正常"\n'
        '"3","商城(#1)","/登录(#2)","","优先级写错","","1. 步骤","1. x","","高","功能测试","功能测试阶段","正常"\n'
    ).encode("utf-8-sig")
    resp = await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("禅道用例.csv", csv, "text/csv")})
    assert resp.status_code == 200, resp.text
    pv = resp.json()
    assert pv["total"] == 3 and pv["errors"] == 1 and any("优先级" in e for e in pv["rows"][2]["errors"])
    first = pv["rows"][0]["case"]
    assert first["title"] == "正确密码登录" and first["priority"] == "P0" and first["precondition"] == "已注册账号"
    assert first["module"] == "登录/密码登录" and pv["rows"][1]["case"]["module"] == "登录"
    assert [s["action"] for s in first["steps"]] == ["输入账号密码", "点击登录"] and first["steps"][1]["expected"] == "跳转首页"
    assert pv["rows"][1]["case"]["priority"] == "P2"
    # 有错误行未勾选只导有效行：拒绝，且不留下空用例集
    resp = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"]})
    assert resp.status_code == 400
    assert len((await client.get("/api/v1/tasks", params={"project": "P"})).json()["tasks"]) == before
    # 预览不能拿到别的项目去确认
    await client.post("/api/v1/projects", json={"name": "Q"})
    assert (await client.post("/api/v1/projects/Q/cases/import/confirm", json={"token": pv["token"], "only_valid": True})).status_code == 404
    resp = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "only_valid": True, "title": "禅道历史用例"})
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["imported"] == 2 and r["skipped"] == 1 and r["title"] == "禅道历史用例"
    task = (await client.get(f"/api/v1/tasks/{r['task_id']}")).json()
    assert task["context"]["project"] == "P" and len(task["result"]["cases"]) == 2
    assert all(c["source"] == "import" and task["case_reviews"][c["uid"]]["status"] == "draft" for c in task["result"]["cases"])
    # 令牌一次性；不存在的项目 404
    assert (await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "only_valid": True})).status_code == 404
    assert (await client.post("/api/v1/projects/不存在/cases/import/preview", files={"files": ("a.csv", csv, "text/csv")})).status_code == 404


async def test_导入识别模块并确认归属(client):
    """预览按项目模块树识别归属并给出建议；确认时按提交的归属改写模块，目标不在模块树里则拒绝。"""
    await client.post("/api/v1/projects", json={"name": "P"})
    user = (await client.post("/api/v1/projects/P/modules", json={"name": "用户中心"})).json()
    login = (await client.post("/api/v1/projects/P/modules", json={"name": "登录", "parent_id": user["module_id"]})).json()
    await client.post("/api/v1/projects/P/modules", json={"name": "密码登录", "parent_id": login["module_id"]})
    await client.post("/api/v1/projects/P/modules", json={"name": "订单管理"})
    csv = (
        '"所属模块","用例标题","步骤","预期","优先级"\n'
        '"/登录/密码登录(#3)","正确密码登录","1. 登录","1. 成功","1"\n'
        '"/登录(#2)","登录页展示","1. 打开","1. 展示","2"\n'
        '"/登录/扫码登录(#9)","扫码登录","1. 扫码","1. 成功","2"\n'
        '"/订单(#5)","下单","1. 下单","1. 成功","2"\n'
        '"/报表(#7)","导出报表","1. 导出","1. 成功","3"\n'
        '"","订单管理列表分页","1. 翻页","1. 成功","3"\n'
        '"","没头绪的用例","1. 操作","1. 成功","3"\n'
    ).encode("utf-8-sig")
    resp = await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("禅道.csv", csv, "text/csv")})
    assert resp.status_code == 200, resp.text
    pv = resp.json()
    assert pv["project_modules"] == ["用户中心", "用户中心/登录", "用户中心/登录/密码登录", "订单管理"]
    g = {x["key"]: x for x in pv["module_groups"]}
    assert (g["登录/密码登录"]["suggested"], g["登录/密码登录"]["match"]) == ("用户中心/登录/密码登录", "exact")
    assert (g["登录"]["suggested"], g["登录"]["match"]) == ("用户中心/登录", "exact")
    assert (g["登录/扫码登录"]["suggested"], g["登录/扫码登录"]["match"]) == ("用户中心/登录", "parent")
    assert (g["订单"]["suggested"], g["订单"]["match"]) == ("订单管理", "fuzzy")
    assert (g["报表"]["suggested"], g["报表"]["match"]) == ("", "none")
    assert (g["::订单管理"]["suggested"], g["::订单管理"]["match"]) == ("订单管理", "title")
    assert g["::"]["match"] == "none" and g["::"]["count"] == 1
    # 归属目标必须是模块树里现有的模块；被拒绝时不留空用例集
    bad = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "module_map": {"报表": "不存在的模块"}})
    assert bad.status_code == 400 and "不在项目模块树里" in bad.json()["detail"]
    assert (await client.get("/api/v1/tasks", params={"project": "P"})).json()["tasks"] == []
    # 人工确认：采纳建议，扫码登录不归上级而保留原名，报表改归订单管理
    mm = {k: x["suggested"] for k, x in g.items()}
    mm["登录/扫码登录"] = ""
    mm["报表"] = "订单管理"
    resp = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "module_map": mm})
    assert resp.status_code == 200, resp.text
    task = (await client.get(f"/api/v1/tasks/{resp.json()['task_id']}")).json()
    mods = {c["title"]: c["module"] for c in task["result"]["cases"]}
    assert mods == {"正确密码登录": "用户中心/登录/密码登录", "登录页展示": "用户中心/登录", "扫码登录": "登录/扫码登录",
                    "下单": "订单管理", "导出报表": "订单管理", "订单管理列表分页": "订单管理", "没头绪的用例": "未分组"}


async def test_未识别的模块建进模块树(client):
    """一键建模块：按文件里的路径逐级补建、已有层级复用，用例归到建出来的模块；被拒绝时什么都不建。"""
    await client.post("/api/v1/projects", json={"name": "P"})
    await client.post("/api/v1/projects/P/modules", json={"name": "登录"})
    csv = (
        '"所属模块","用例标题","步骤","预期","优先级"\n'
        '"/登录/扫码登录(#9)","扫码登录","1. 扫码","1. 成功","2"\n'
        '"/报表/日报(#7)","导出日报","1. 导出","1. 成功","3"\n'
        '"/报表/月报(#8)","导出月报","1. 导出","1. 成功","3"\n'
        '"/一/二/三/四/五/六(#6)","层级太深","1. 操作","1. 成功","3"\n'
        '"","没写模块","1. 操作","1. 成功","3"\n'
    ).encode("utf-8-sig")

    async def preview():
        r = await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("禅道.csv", csv, "text/csv")})
        assert r.status_code == 200, r.text
        return r.json()

    async def paths():
        out = []
        def walk(nodes):
            for n in nodes:
                out.append(n["path"]); walk(n["children"])
        walk((await client.get("/api/v1/projects/P/modules")).json()["tree"])
        return sorted(out)

    pv = await preview()
    assert pv["can_create_modules"] is True
    # 超过层级上限、没写模块的不能建：拒绝且模块树与任务都不变
    for keys in (["报表/日报", "一/二/三/四/五/六"], ["报表/日报", "::"]):
        r = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "create_modules": keys})
        assert r.status_code == 400, r.text
    assert await paths() == ["登录"]
    assert (await client.get("/api/v1/tasks", params={"project": "P"})).json()["tasks"] == []
    r = await client.post("/api/v1/projects/P/cases/import/confirm", json={
        "token": pv["token"], "module_map": {"登录/扫码登录": "登录"}, "create_modules": ["登录/扫码登录", "报表/日报", "报表/月报"]})
    assert r.status_code == 200, r.text
    assert r.json()["modules_created"] == 4  # 扫码登录、报表、日报、月报；「登录」「报表」复用
    assert await paths() == ["报表", "报表/日报", "报表/月报", "登录", "登录/扫码登录"]
    task = (await client.get(f"/api/v1/tasks/{r.json()['task_id']}")).json()
    mods = {c["title"]: c["module"] for c in task["result"]["cases"]}
    assert mods["扫码登录"] == "登录/扫码登录" and mods["导出日报"] == "报表/日报" and mods["导出月报"] == "报表/月报"
    assert mods["层级太深"] == "一/二/三/四/五/六" and mods["没写模块"] == "未分组"


async def test_新建模块路径可人工改(client):
    """禅道模块名本身带 / 时导出分不清层级：新建路径可改，按改后的路径建；没写模块的组也能指定路径新建。"""
    await client.post("/api/v1/projects", json={"name": "P"})
    csv = (
        '"所属模块","用例标题","步骤","预期","优先级"\n'
        '"/游戏/百家乐/经典/极速百家乐(#1332)","切桌后玩法保持","1. 切桌","1. 玩法不变","2"\n'
        '"","没写模块","1. 操作","1. 成功","3"\n'
    ).encode("utf-8-sig")
    pv = (await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("禅道.csv", csv, "text/csv")})).json()
    key = "游戏/百家乐/经典/极速百家乐"
    bad = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"], "create_paths": {key: " / / "}})
    assert bad.status_code == 400
    assert (await client.get("/api/v1/projects/P/modules")).json()["tree"] == []
    r = await client.post("/api/v1/projects/P/cases/import/confirm", json={
        "token": pv["token"], "create_paths": {key: "游戏 / 百家乐/经典极速百家乐", "::": "游戏/其他"}})
    assert r.status_code == 200, r.text
    assert r.json()["modules_created"] == 4  # 游戏、百家乐、经典极速百家乐、其他
    task = (await client.get(f"/api/v1/tasks/{r.json()['task_id']}")).json()
    mods = {c["title"]: c["module"] for c in task["result"]["cases"]}
    assert mods == {"切桌后玩法保持": "游戏/百家乐/经典极速百家乐", "没写模块": "游戏/其他"}


def _xmind(path, root_children):
    """最小的 XMind ZEN 文件：content.json 里一张画布。"""
    import json
    import zipfile

    def topic(t):
        title, kids = (t, []) if isinstance(t, str) else t
        return {"title": title, **({"children": {"attached": [topic(k) for k in kids]}} if kids else {})}

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content.json", json.dumps([{"rootTopic": topic(("用例", root_children))}], ensure_ascii=False))
    return path.read_bytes()


async def _wait_completed(client, tid):
    import asyncio

    for _ in range(200):
        task = (await client.get(f"/api/v1/tasks/{tid}")).json()
        if task["status"] == "completed":
            return task
        await asyncio.sleep(0.02)
    raise AssertionError(f"任务没有回到已完成：{task['status']} {task.get('error')}")


async def test_脑图导入_没步骤的作为测试点由AI补齐_重复的需人工处理(client, tmp_path):
    """脑图里只有标题的节点没有步骤：不再是错误行，作为测试点导入并交 AI 补齐成用例；标题重复的照常导入、标需人工处理。"""
    from app.prompts import prompt_text
    from tests.stubs import StubLLM, generator_reply, review_reply

    old_llm = app.state.llm
    await client.post("/api/v1/projects", json={"name": "P"})
    data = _xmind(tmp_path / "历史用例.xmind", [
        ("登录", ["正确密码登录", "错误密码提示", "正确密码登录"]),     # 三个只有标题的叶子，其中一个重复
        ("充值", ["充值到账"]),
    ])
    pv = (await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("历史用例.xmind", data, "application/octet-stream")})).json()
    assert pv["total"] == 4 and pv["errors"] == 0 and pv["as_points"] == 4 and pv["duplicates"] == 1 and pv["can_ai_fill"] is True
    assert all(r["as_point"] and any("作为测试点导入" in w for w in r["warnings"]) for r in pv["rows"])
    assert any("不自动补齐" in w for w in pv["rows"][2]["warnings"]) and not any("由 AI 补齐" in w for w in pv["rows"][2]["warnings"])
    assert pv["rows"][2]["dup"] and any("与第 1 行标题重复" in w for w in pv["rows"][2]["warnings"])

    class _LLM(StubLLM):   # 两个模块并行生成：按消息内容回，不靠调用顺序
        async def chat(self, messages, model=None, **kw):
            text = "\n".join(m["content"] for m in messages)
            if messages[0]["content"].startswith(prompt_text("reviewer")[:60]):
                reply = review_reply(True)
            elif "充值到账" in text:
                reply = generator_reply(make_case(case_id="TC-充值-001", module="充值", title="充值到账", point_ids=["TP004"]))
            else:
                reply = generator_reply(make_case(case_id="TC-登录-001", title="正确密码登录", point_ids=["TP001"]),
                                        make_case(case_id="TC-登录-002", title="错误密码提示", point_ids=["TP002"]))
            self.replies = [reply]
            return await super().chat(messages, model=model, **kw)

    app.state.llm = _LLM([])
    resp = await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": pv["token"]})
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["imported"] == 0 and r["points_imported"] == 4 and r["ai_filling"] == 3 and r["duplicates"] == 1 and r["status"] == "queued"
    task = await _wait_completed(client, r["task_id"])
    assert not task["error"]
    points = {p["tp_id"]: p for m in task["analysis"]["test_points"] for p in m["points"]}
    assert [m["module"] for m in task["analysis"]["test_points"]] == ["登录", "充值"]
    assert all(p["source"] == "import" for p in points.values())
    # 不重复的三条：已通过并补齐成用例；重复的那条留在待审核、带警告、不自动生成
    assert [points[t]["status"] for t in ("TP001", "TP002", "TP003", "TP004")] == ["approved", "approved", "pending", "approved"]
    assert any("需人工处理" in w for w in points["TP003"]["warnings"]) and task["points_pending_generation"] == []
    cases = task["result"]["cases"]
    assert sorted(c["title"] for c in cases) == ["充值到账", "正确密码登录", "错误密码提示"]
    assert all(c["source"] == "ai" and c["steps"][0]["expected"] and task["case_reviews"][c["uid"]]["status"] == "pending" for c in cases)
    assert set(task["context"]["generated_tp_ids"]) == {"TP001", "TP002", "TP004"}
    # 没有需求文档的用例集：生成时告诉模型按标题补全
    assert all(any("没有需求文档" in m["content"] for m in c["messages"]) for c in app.state.llm.calls)
    # 人工确认重复的那条要保留：审核通过后走原有的增量生成
    tid = r["task_id"]
    assert (await client.post(f"/api/v1/tasks/{tid}/points/review", json={"items": [{"tp_id": "TP003", "action": "approve"}]})).status_code == 200
    assert (await client.get(f"/api/v1/tasks/{tid}")).json()["points_pending_generation"] == ["TP003"]
    app.state.llm = old_llm


async def test_导入_有步骤和没步骤混合_不让AI补齐时测试点留待审核(client):
    tid = await _manual_task(client)
    csv = ('"所属模块","用例标题","步骤","预期"\n'
           '"登录","正常登录","1. 输入账号密码","1. 登录成功"\n'
           '"登录","正常登录","","" \n'
           '"登录","验证码过期","",""\n').encode("utf-8-sig")
    pv = (await client.post(f"/api/v1/tasks/{tid}/cases/import/preview", files={"files": ("a.csv", csv, "text/csv")})).json()
    assert pv["errors"] == 0 and pv["as_points"] == 2 and pv["duplicates"] == 1
    # 同标题里有步骤的那条是原件，没步骤的那条算重复
    assert not pv["rows"][0]["dup"] and pv["rows"][1]["dup"] and pv["rows"][1]["as_point"]
    r = (await client.post(f"/api/v1/tasks/{tid}/cases/import/confirm", json={"token": pv["token"], "ai_fill": False})).json()
    assert r["imported"] == 1 and r["points_imported"] == 2 and r["ai_filling"] == 0 and r["duplicates"] == 1 and r["status"] == "completed"
    task = (await client.get(f"/api/v1/tasks/{tid}")).json()
    pts = [p for m in task["analysis"]["test_points"] for p in m["points"]]
    assert [p["point"] for p in pts] == ["正常登录", "验证码过期"] and all(p["status"] == "pending" for p in pts)
    assert any("需人工处理" in w for w in pts[0]["warnings"]) and not any("需人工处理" in w for w in pts[1]["warnings"])
    assert len(task["result"]["cases"]) == 1 and task["points_pending_generation"] == []
    vers = (await client.get(f"/api/v1/tasks/{tid}/versions", params={"kind": "point", "entity_id": pts[1]["tp_id"]})).json()
    assert vers["versions"][0]["source"] == "import"


def _n(title, kids=(), **extra):
    return (title, list(kids), extra)


def _xmind_rich(path, root_children):
    import json
    import zipfile

    def topic(t):
        title, kids, extra = (t, [], {}) if isinstance(t, str) else t
        return {"title": title, **extra, **({"children": {"attached": [topic(k) for k in kids]}} if kids else {})}

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content.json", json.dumps([{"rootTopic": topic(_n("回归用例", root_children))}], ensure_ascii=False))
    return path.read_bytes()


async def test_脑图AI整理成测试点_每个节点有去向_审核后再生成(client, tmp_path):
    """格式不统一的脑图：不按固定层级解析，交模型整理成测试点；模型漏掉的节点重送一次，仍没有去向的按原文补入。"""
    import asyncio
    import json

    from tests.stubs import StubLLM

    old_llm = app.state.llm
    await client.post("/api/v1/projects", json={"name": "P"})
    # 编号按先序：n1 回归用例 / n2 登录 / n3 用例A / n4 步骤 / n5 预期 / n6 密码错误提示 / n7 充值 / n8 前置 / n9 检查点1 / n10 检查点2 / n11 版本记录
    data = _xmind_rich(tmp_path / "乱.xmind", [
        _n("登录", [_n("正确密码登录", [_n("输入账号密码点登录", ["进入首页"])], labels=["P0"]), "密码错误提示"]),
        _n("充值", ["前置：已登录", "充值到账", "低于限额提示"]),
        "版本记录 v1",
    ])

    class _LLM(StubLLM):
        async def chat(self, messages, model=None, **kw):
            user = messages[-1]["content"]
            if "[n2]" in user:    # 第一轮：整份一块；故意漏掉 n6（密码错误提示）与 n10（低于限额提示），并夹带一条脑图里没有的
                reply = {"points": [
                    {"module": "登录", "point": "正确密码登录", "detail": "步骤：1. 输入账号密码点登录\n预期：进入首页", "priority": "P0", "nodes": ["n3", "n4", "n5"]},
                    {"module": "充值", "point": "充值到账", "detail": "前置：已登录", "priority": "", "nodes": ["n9", "n8"]},
                    {"module": "充值", "point": "模型自己编的场景", "detail": "", "nodes": ["n99"]},
                ], "skipped": [{"node": "n11", "reason": "版本记录"}]}
            elif "[n6]" in user:  # 第二轮：漏掉的单独再送，这次整理出 n6
                reply = {"points": [{"module": "登录", "point": "密码错误时提示", "detail": "", "nodes": ["n6"]}], "skipped": []}
            else:                 # n10 第二轮仍没整理 → 按原文补入
                reply = {"points": [], "skipped": []}
            self.replies = [json.dumps(reply, ensure_ascii=False)]
            return await super().chat(messages, model=model, **kw)

    app.state.llm = _LLM([])
    files = {"files": ("乱.xmind", data, "application/octet-stream")}
    r = await client.post("/api/v1/projects/P/cases/import/preview", files=files, data={"mode": "points"})
    assert r.status_code == 200, r.text
    assert r.json()["organizing"] is True
    token = r.json()["token"]
    # 还在整理时确认 → 409（桩模型很快，可能已经整理完，所以只在仍在整理时断言）
    for _ in range(200):
        pv = (await client.get(f"/api/v1/cases/import/preview/{token}")).json()
        if not pv.get("organizing"):
            break
        await asyncio.sleep(0.02)
    assert pv["total"] == 4 and pv["errors"] == 0 and pv["as_points"] == 4
    assert [(x["case"]["module"], x["case"]["title"]) for x in pv["rows"]] == [
        ("登录", "正确密码登录"), ("登录", "密码错误时提示"), ("充值", "充值到账"), ("充值", "低于限额提示")]
    assert pv["rows"][0]["case"]["priority"] == "P0" and "进入首页" in pv["rows"][0]["detail"]
    assert any("按脑图原文补入" in w for w in pv["rows"][3]["warnings"]) and not pv["rows"][0]["warnings"]
    st = pv["organized"][0]
    assert st["nodes"] == 10 and st["points"] == 4 and st["fallback"] == 1 and st["skipped"] == 1 and st["skipped_nodes"][0]["title"] == "版本记录 v1"
    # 确认：不立即生成 → 测试点待审核，脑图原文带在依据里
    r = (await client.post("/api/v1/projects/P/cases/import/confirm", json={"token": token, "ai_fill": False})).json()
    assert r["imported"] == 0 and r["points_imported"] == 4 and r["ai_filling"] == 0 and r["status"] == "completed"
    task = (await client.get(f"/api/v1/tasks/{r['task_id']}")).json()
    pts = [p for m in task["analysis"]["test_points"] for p in m["points"]]
    assert all(p["status"] == "pending" and p["source"] == "import" for p in pts)
    assert "脑图原文" in pts[0]["basis"] and "进入首页" in pts[0]["basis"] and "优先级 P0" in pts[0]["basis"]
    assert "优先级" not in pts[2]["basis"]   # 脑图没标优先级的不写
    assert pts[0]["priority"] == "P0" and "priority" not in pts[2]
    # 审核通过后生成：脑图里标了优先级的，用例沿用它（模型给的 P2 不算）；没标的用模型给的
    tid = r["task_id"]
    await client.post(f"/api/v1/tasks/{tid}/points/review", json={"items": [{"tp_id": pts[0]["tp_id"], "action": "approve"}, {"tp_id": pts[2]["tp_id"], "action": "approve"}]})
    from tests.stubs import generator_reply, review_reply

    class _Gen(StubLLM):
        async def chat(self, messages, model=None, **kw):
            from app.prompts import prompt_text
            text = messages[-1]["content"]
            if messages[0]["content"].startswith(prompt_text("reviewer")[:60]):
                reply = review_reply(True)
            elif "充值到账" in text:
                reply = generator_reply(make_case(case_id="TC-充值-001", module="充值", title="充值到账", priority="P2", point_ids=[pts[2]["tp_id"]]))
            else:
                reply = generator_reply(make_case(case_id="TC-登录-001", module="登录", title="正确密码登录", priority="P2", point_ids=[pts[0]["tp_id"]]))
            self.replies = [reply]
            return await super().chat(messages, model=model, **kw)

    app.state.llm = _Gen([])
    assert (await client.post(f"/api/v1/tasks/{tid}/confirm", json={})).status_code == 200
    cases = {c["title"]: c for c in (await client.get(f"/api/v1/tasks/{tid}")).json()["result"]["cases"]}
    assert cases["正确密码登录"]["priority"] == "P0" and cases["充值到账"]["priority"] == "P2"
    # 没有「用例 AI 操作」以外的问题：别人取不到预览、过期的 404
    assert (await client.get("/api/v1/cases/import/preview/不存在")).status_code == 404
    # mode 不合法 400；普通方式不受影响（同一份脑图按固定层级解析）
    assert (await client.post("/api/v1/projects/P/cases/import/preview", files=files, data={"mode": "x"})).status_code == 400
    pv2 = (await client.post("/api/v1/projects/P/cases/import/preview", files=files)).json()
    assert "organizing" not in pv2 and pv2["total"] >= 4
    app.state.llm = old_llm


async def test_脑图整理_模型不可用时预览报错(client, tmp_path):
    import asyncio

    old_llm = app.state.llm
    await client.post("/api/v1/projects", json={"name": "P"})

    class _Boom:
        async def chat(self, *a, **k):
            raise RuntimeError("模型欠费")

    app.state.llm = _Boom()
    data = _xmind_rich(tmp_path / "a.xmind", [_n("登录", ["正常登录"])])
    token = (await client.post("/api/v1/projects/P/cases/import/preview", files={"files": ("a.xmind", data, "application/octet-stream")},
                               data={"mode": "points"})).json()["token"]
    for _ in range(200):
        r = await client.get(f"/api/v1/cases/import/preview/{token}")
        if r.status_code != 200 or not r.json().get("organizing"):
            break
        await asyncio.sleep(0.02)
    assert r.status_code == 502 and "模型欠费" in r.json()["detail"]
    app.state.llm = old_llm


def test_XMind8旧格式也能读成节点树(tmp_path):
    import zipfile

    from app.knowledge.xmind_points import chunks_of, load_xmind_tree, outline_of

    xml = ('<?xml version="1.0" encoding="UTF-8"?><xmap-content xmlns="urn:xmind:xmap:xmlns:content:2.0" version="2.0">'
           '<sheet id="s"><topic id="r"><title>用例</title><children><topics type="attached">'
           '<topic id="a"><title>登录</title><marker-refs><marker-ref marker-id="priority-1"/></marker-refs>'
           '<notes><plain>先注册</plain></notes><children><topics type="attached"><topic id="b"><title>正常登录</title></topic></topics></children></topic>'
           '</topics></children></topic></sheet></xmap-content>')
    path = tmp_path / "old.xmind"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content.xml", xml)
    [root] = load_xmind_tree(path)
    login = root["children"][0]
    assert login["title"] == "登录" and login["priority"] == "P0" and login["notes"] == "先注册" and login["children"][0]["title"] == "正常登录"
    assert outline_of(login) == "[n2] 登录 〔优先级 P0〕 〔备注：先注册〕\n  [n3] 正常登录"
    assert [[u["id"] for u in c] for c in chunks_of(root["children"])] == [["n2"]]
