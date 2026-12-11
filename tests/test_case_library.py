"""测试用例页：全库用例聚合、筛选与分页（20/50/100/200，默认 20）。"""

import httpx
import pytest
from asgi_lifespan import LifespanManager

from app.main import app
from tests.stubs import ANALYST_REPLY, StubLLM, generator_reply, make_case, review_reply


@pytest.fixture
async def client():
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def _task(client, *cases, project="全库") -> str:
    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(*cases), review_reply(True)])
    resp = await client.post(
        "/api/v1/tasks",
        files={"files": ("需求.txt", b"# login", "text/plain")},
        data={"project": project},
    )
    return resp.json()["task_id"]


async def test_all_cases_filters_and_meta(client):
    task_id = await _task(
        client,
        make_case(),
        make_case(case_id="TC-登录-002", title="验证密码错误提示", priority="P2"),
        make_case(case_id="TC-下单-001", module="下单", title="验证下单成功", keywords="主流程"),
    )
    await _task(client, make_case(case_id="TC-支付-001", module="支付", title="验证支付成功"),
                project="另一项目")
    # 用例中心只收录审核通过的正式用例：未通过审核前不出现
    assert (await client.get("/api/v1/cases")).json()["total"] == 0
    await client.post(f"/api/v1/tasks/{task_id}/review",
                      json={"items": [{"case_id": c, "action": "accept"} for c in ("TC-登录-001", "TC-登录-002", "TC-下单-001")]})
    other = (await client.get("/api/v1/tasks", params={"limit": 10})).json()["tasks"]
    other_id = next(t["task_id"] for t in other if t["task_id"] != task_id)
    await client.post(f"/api/v1/tasks/{other_id}/review", json={"items": [{"case_id": "TC-支付-001", "action": "accept"}]})

    data = (await client.get("/api/v1/cases")).json()
    assert data["total"] == 4 and data["page"] == 1 and data["page_size"] == 20
    assert data["pages"] == 1 and len(data["cases"]) == 4 and all(c["review"] == "approved" for c in data["cases"])
    assert set(data["modules"]) == {"登录", "下单", "支付"}
    assert {c["project"] for c in data["cases"]} == {"全库", "另一项目"}

    by_project = (await client.get("/api/v1/cases", params={"project": "另一项目"})).json()
    assert [c["case_id"] for c in by_project["cases"]] == ["TC-支付-001"]
    by_module = (await client.get("/api/v1/cases", params={"module": "下单"})).json()
    assert [c["case_id"] for c in by_module["cases"]] == ["TC-下单-001"]
    by_pri = (await client.get("/api/v1/cases", params={"priority": "P2"})).json()
    assert [c["case_id"] for c in by_pri["cases"]] == ["TC-登录-002"]
    approved = (await client.get("/api/v1/cases", params={"review": "approved"})).json()
    assert approved["total"] == 4
    by_kw = (await client.get("/api/v1/cases", params={"keyword": "主流程"})).json()
    assert [c["case_id"] for c in by_kw["cases"]] == ["TC-下单-001"]
    # 解锁回到待审核后退出用例中心；其他阶段筛选一律为空
    r = await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-002", "action": "unlock"}]})
    assert r.status_code == 200, r.text
    assert (await client.get("/api/v1/cases")).json()["total"] == 3
    assert (await client.get("/api/v1/cases", params={"review": "pending"})).json()["total"] == 0


async def test_all_cases_pagination(client):
    cases = [make_case(case_id=f"TC-登录-{i:03d}", title=f"场景 {i}") for i in range(1, 26)]
    task_id = await _task(client, *cases)
    await client.post(f"/api/v1/tasks/{task_id}/review",
                      json={"items": [{"case_id": c["case_id"], "action": "accept"} for c in cases]})

    # 非法页大小拒绝；合法档位 20/50/100/200
    assert (await client.get("/api/v1/cases", params={"page_size": 30})).status_code == 400
    p1 = (await client.get("/api/v1/cases")).json()
    assert p1["total"] == 25 and p1["pages"] == 2 and len(p1["cases"]) == 20
    p2 = (await client.get("/api/v1/cases", params={"page": 2})).json()
    assert len(p2["cases"]) == 5
    assert p1["cases"][0]["uid"] != p2["cases"][0]["uid"]
    # 越界页收敛到最后一页；页大小 50 一页装下
    over = (await client.get("/api/v1/cases", params={"page": 99})).json()
    assert over["page"] == 2 and len(over["cases"]) == 5
    big = (await client.get("/api/v1/cases", params={"page_size": 50})).json()
    assert big["pages"] == 1 and len(big["cases"]) == 25


async def test_exec_count_and_report_execution(client):
    """测试用例页展示被执行次数；报表含用例执行情况统计（计划口径）。"""
    task_id = await _task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"))
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-001", "action": "accept"},
        {"case_id": "TC-登录-002", "action": "accept"}]})
    plan = (await client.post("/api/v1/plans", json={"name": "执行统计", "project": "全库"})).json()
    pid = plan["plan_id"]
    await client.post(f"/api/v1/plans/{pid}/cases", json={"task_id": task_id})
    items = (await client.get(f"/api/v1/plans/{pid}")).json()["items"]
    i0 = next(i["item_id"] for i in items if i["case_id"] == "TC-登录-001")
    i1 = next(i["item_id"] for i in items if i["case_id"] == "TC-登录-002")
    rid = (await client.post(f"/api/v1/plans/{pid}/runs", json={})).json()["run_id"]
    await client.post(f"/api/v1/plans/{pid}/runs/{rid}/results", json={"items": [
        {"item_id": i0, "status": "fail", "note": "第 1 步走不通", "reason": "用例步骤有误"},
        {"item_id": i1, "status": "pass"}]})
    await client.post(f"/api/v1/plans/{pid}/runs/{rid}/results", json={"items": [
        {"item_id": i1, "status": "pass"}]})  # 复测：次数累计

    rows = (await client.get("/api/v1/cases")).json()["cases"]
    by_id = {r["case_id"]: r for r in rows}
    assert by_id["TC-登录-001"]["exec_count"] == 1
    assert by_id["TC-登录-001"]["exec"]["status"] == "fail"
    assert by_id["TC-登录-001"]["exec"]["reason"] == "用例步骤有误"
    assert by_id["TC-登录-002"]["exec_count"] == 2
    assert by_id["TC-登录-002"]["exec"]["status"] == "pass"

    ex = (await client.get("/api/v1/reports/summary?days=0")).json()["execution"]
    assert ex["plans"] == 1 and ex["runs"] == 1
    assert ex["executed_cases"] == 2 and ex["executions"] == 3
    assert ex["status"]["pass"] == 1 and ex["status"]["fail"] == 1
    assert ex["pass_rate"] == 0.5
    assert ex["fail_reasons"] == [{"reason": "用例步骤有误", "count": 1}]
    # 项目过滤：其他项目为空
    ex_other = (await client.get("/api/v1/reports/summary?days=0&project=别的")).json()["execution"]
    assert ex_other["executed_cases"] == 0 and ex_other["fail_reasons"] == []


async def test_文档模块归属项目模块(client):
    """测试点 / 用例里的模块名按名称自动对到项目模块树（优先同一个端下面的），可人工改归属；用例库按归属的项目模块筛选与计数。"""
    project = "归属项目"
    await client.post("/api/v1/projects", json={"name": project})

    async def mod(name, parent=None, kind=None):
        r = await client.post(f"/api/v1/projects/{project}/modules", json={"name": name, "parent_id": parent, "kind": kind})
        assert r.status_code == 200, r.text
        return r.json()["module_id"]

    h5 = await mod("H5", kind="terminal")
    account = await mod("账号", h5)
    login = await mod("登录", account)
    order = await mod("订单", h5)
    task_id = await _task(
        client,
        make_case(),                                                              # 模块「登录」
        make_case(case_id="TC-下单-001", module="2 下单页", title="验证下单成功"),
        make_case(case_id="TC-支付-001", module="支付", title="验证支付成功"),
        project=project,
    )
    links = (await client.get(f"/api/v1/tasks/{task_id}")).json()["module_links"]
    assert links["登录"] == {"module_id": login, "path": "H5/账号/登录", "match": "exact"}
    assert links["2 下单页"]["module_id"] == "" and links["支付"]["match"] == "none"   # 对不上的是未归属

    # 人工指定：归到「订单」；不能归到端上；任务里没有的模块名 404
    r = await client.post(f"/api/v1/tasks/{task_id}/module-links", json={"module": "2 下单页", "module_id": order})
    assert r.status_code == 200 and r.json()["module_links"]["2 下单页"] == {"module_id": order, "path": "H5/订单", "match": "manual"}
    assert (await client.post(f"/api/v1/tasks/{task_id}/module-links", json={"module": "支付", "module_id": h5})).status_code == 400
    assert (await client.post(f"/api/v1/tasks/{task_id}/module-links", json={"module": "没有", "module_id": order})).status_code == 404
    # 人工定为不归属（不再自动对应）→ 恢复自动
    r = await client.post(f"/api/v1/tasks/{task_id}/module-links", json={"module": "登录", "module_id": ""})
    assert r.json()["module_links"]["登录"] == {"module_id": "", "path": "", "match": "manual"}
    r = await client.post(f"/api/v1/tasks/{task_id}/module-links", json={"module": "登录", "module_id": None})
    assert r.json()["module_links"]["登录"]["match"] == "exact"

    # 批量指定：一次改多个；有一个不合法就都不改；按文档模块名新建到模块树并归过去（章节序号不带，已有同名的直接用）
    batch = lambda body: client.post(f"/api/v1/tasks/{task_id}/module-links/batch", json=body)
    assert (await batch({"links": {"2 下单页": login, "支付": h5}})).status_code == 400
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["module_links"]["2 下单页"]["module_id"] == order
    assert (await batch({"links": {"没有": order}})).status_code == 404
    assert (await batch({})).status_code == 400
    r = await batch({"links": {"2 下单页": account, "支付": account}})
    assert r.status_code == 200 and r.json()["changed"] == 2
    assert {k: v["path"] for k, v in r.json()["module_links"].items()} == {"登录": "H5/账号/登录", "2 下单页": "H5/账号", "支付": "H5/账号"}
    assert (await batch({"create": ["2 下单页"]})).status_code == 400            # 没说建在哪
    r = await batch({"create": ["2 下单页", "登录"], "create_under": account, "links": {"支付": None}})
    assert r.status_code == 200 and r.json()["created"] == ["下单页"], r.text
    got = r.json()["module_links"]
    assert got["2 下单页"]["path"] == "H5/账号/下单页" and got["2 下单页"]["match"] == "manual"
    assert got["登录"] == {"module_id": login, "path": "H5/账号/登录", "match": "manual"} and got["支付"]["match"] == "none"
    assert (await client.delete(f"/api/v1/projects/{project}/modules/{got['2 下单页']['module_id']}")).status_code == 200
    await batch({"links": {"2 下单页": order, "登录": None}})

    await client.post(f"/api/v1/tasks/{task_id}/review",
                      json={"items": [{"case_id": c, "action": "accept"} for c in ("TC-登录-001", "TC-下单-001", "TC-支付-001")]})
    data = (await client.get("/api/v1/cases", params={"project": project})).json()
    assert data["module_id_counts"] == {login: 1, order: 1, "": 1}
    assert {c["case_id"]: c["module_path"] for c in data["cases"]} == {"TC-登录-001": "H5/账号/登录", "TC-下单-001": "H5/订单", "TC-支付-001": ""}
    # 选上级模块连下级一起算；none = 未归属
    by = lambda mid: client.get("/api/v1/cases", params={"project": project, "module_id": mid})
    assert [c["case_id"] for c in (await by(account)).json()["cases"]] == ["TC-登录-001"]
    assert [c["case_id"] for c in (await by(order)).json()["cases"]] == ["TC-下单-001"]
    assert [c["case_id"] for c in (await by("none")).json()["cases"]] == ["TC-支付-001"]
    # 模块树后来补了「支付」→ 自动对应立即生效；指定的模块被删 → 退回自动对应
    pay = await mod("支付", h5)
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["module_links"]["支付"] == {"module_id": pay, "path": "H5/支付", "match": "exact"}
    assert (await client.delete(f"/api/v1/projects/{project}/modules/{order}")).status_code == 200
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["module_links"]["2 下单页"]["match"] == "none"
    # 端没识别出来的用例（导入的常见）按归属模块所在的端算：左侧树上的计数算在 H5 下面，选了 H5 就得看得到
    terms = (await client.get(f"/api/v1/tasks/{task_id}")).json()["case_terminals"]
    by_id = {c["case_id"]: terms[c["uid"]] for c in (await client.get(f"/api/v1/tasks/{task_id}")).json()["result"]["cases"]}
    assert by_id == {"TC-登录-001": "h5", "TC-支付-001": "h5", "TC-下单-001": "other"}


async def test_导入的用例模块路径里带别的端的字样_仍归到路径所在的端(client):
    """生产问题：项目有「游戏」「游戏管理后台」两个端，导入的用例归到「游戏/女团色碟/游戏后台」。模块名里有「游戏后台」，
    端被猜成游戏管理后台，自动对应就只在那个端下面找、对不上，选了「游戏」端或它下面的模块后用例审核页是空的。
    端是猜出来的任务，自动对应不能拿猜的端去限定范围。"""
    project = "多端项目"
    await client.post("/api/v1/projects", json={"name": project})

    async def mod(name, parent=None, kind=None):
        r = await client.post(f"/api/v1/projects/{project}/modules", json={"name": name, "parent_id": parent, "kind": kind})
        assert r.status_code == 200, r.text
        return r.json()

    game = await mod("游戏", kind="terminal")
    await mod("游戏管理后台", kind="terminal")
    series = await mod("女团色碟", game["module_id"])
    back = await mod("游戏后台", series["module_id"])
    task_id = await _task(client, make_case(case_id="TC-1", module="游戏/女团色碟/游戏后台", title="后台配置生效"), project=project)
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["module_links"]["游戏/女团色碟/游戏后台"] == {"module_id": back["module_id"], "path": "游戏/女团色碟/游戏后台", "match": "exact"}
    assert list(t["case_terminals"].values()) == [game["terminal_key"]]
    # 设计任务列表带每个任务归属的模块与端，左侧模块树按它筛选与计数
    row = next(x for x in (await client.get("/api/v1/tasks", params={"project": project})).json()["tasks"] if x["task_id"] == task_id)
    assert row["module_ids"] == [back["module_id"]] and row["unlinked"] is False and row["terminals"] == [game["terminal_key"]]


def test_测试点的端跟随模块归属():
    from app.terminals import fill_link_terminals, module_terminals, terminal_of_module

    def build(**extra):
        analysis = {"test_points": [
            {"module": "H5/后台配置", "points": [{"tp_id": "a", "terminal": "other"}, {"tp_id": "b", "terminal": "other", "terminal_from": "manual"},
                                            {"tp_id": "c", "terminal": "merchant_admin"}, {"tp_id": "d", "source": "e2e", "terminal": "e2e"}]},
            {"module": "没归属", "points": [{"tp_id": "e", "terminal": "other"}]},
        ], **extra}
        return analysis, {p["tp_id"]: p for e in analysis["test_points"] for p in e["points"]}

    # 端是按模块名猜的任务（导入）：有归属的一律按归属模块所在的端；人工改过的、端到端场景、没归属的不动
    analysis, pts = build()
    assert fill_link_terminals(analysis, {"H5/后台配置": "h5"}) == 2
    assert {k: p["terminal"] for k, p in pts.items()} == {"a": "h5", "b": "other", "c": "h5", "d": "e2e", "e": "other"}
    assert fill_link_terminals(analysis, {"H5/后台配置": "h5"}) == 0                       # 幂等
    assert module_terminals(analysis["test_points"], own=True)["H5/后台配置"] == "other"   # 自动对应时不拿跟来的端当依据
    assert fill_link_terminals(analysis, {"H5/后台配置": "pc"}) == 2 and pts["a"]["terminal"] == "pc"   # 归属变了跟着变
    assert fill_link_terminals(analysis, {}) == 2 and "terminal_from" not in pts["a"]       # 归属没了退回按模块名判定
    assert pts["a"]["terminal"] == pts["c"]["terminal"] == terminal_of_module("H5/后台配置")
    # 端来自整理稿章节的任务：只补没识别出来的
    analysis, pts = build(terminal_rules={"sections": {"H5": "h5"}})
    assert fill_link_terminals(analysis, {"H5/后台配置": "pc"}) == 1
    assert {k: p["terminal"] for k, p in pts.items()} == {"a": "pc", "b": "other", "c": "merchant_admin", "d": "e2e", "e": "other"}
