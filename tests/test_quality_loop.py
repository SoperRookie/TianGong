"""生成质量核心闭环测试（AI测试用例生成工具核心需求设计）：

测试点实体与审核状态机、过粗检测、查漏补缺（只新增）、重复检查、
驳回定点修改（锁定保护 + Diff）、需求变更最小范围更新、学习候选与规则库。
"""

import json

import httpx
import pytest
from asgi_lifespan import LifespanManager

from app.main import app
from app.tasks.points import (
    add_points,
    apply_point_review,
    assign_entities,
    case_duplicate_candidates,
    coarse_warnings,
    confirmable_points,
    duplicate_candidates,
)
from tests.stubs import StubLLM, generator_reply, make_case, review_reply


@pytest.fixture
async def client():
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


def _modules():
    return assign_entities([
        {"module": "登录", "points": [
            {"point": "正确账号密码登录成功", "dimension": "正常流程"},
            {"point": "连续错误5次账号锁定", "dimension": "异常流程"},
        ]},
    ])


ANALYST_REPLY_V2 = json.dumps({
    "modules": [{"module": "登录", "points": [
        {"point": "正确账号密码登录成功", "dimension": "正常流程"},
        {"point": "连续错误5次账号锁定", "dimension": "异常流程"},
    ]}],
    "blind_spots": [],
}, ensure_ascii=False)

GAP_REPLY = json.dumps({
    "coverage": {"正常流程": "已覆盖", "异常流程": "已覆盖", "输入校验": "未覆盖",
                 "边界值": "已覆盖", "状态转换": "不适用", "权限": "不适用", "数据": "已覆盖",
                 "重复操作": "未覆盖", "中断": "不适用", "网络": "不适用"},
    "additions": [{"module": "登录", "point": "密码为空点击登录被拦截", "dimension": "输入校验",
                   "reason": "输入校验未覆盖"}],
}, ensure_ascii=False)


# ---- 测试点实体化与状态机 ----


def test_assign_entities_幂等与tp_id():
    modules = _modules()
    tp_ids = [p["tp_id"] for p in modules[0]["points"]]
    assert tp_ids == ["TP001", "TP002"]
    assert all(p["status"] == "pending" and not p["locked"] for p in modules[0]["points"])
    again = assign_entities(modules)  # 幂等：不重新分配 tp_id、不丢状态
    assert [p["tp_id"] for p in again[0]["points"]] == tp_ids


def test_coarse_detection_过粗测试点提示():
    assert coarse_warnings("验证登录整体功能是否正常")
    assert coarse_warnings("覆盖所有情况")
    assert not coarse_warnings("连续错误5次账号锁定")


def test_point_review_approve_即锁定():
    modules = _modules()
    out = apply_point_review(modules, [{"tp_id": "TP001", "action": "approve"}])
    p = modules[0]["points"][0]
    assert (p["status"], p["locked"]) == ("approved", True)
    assert out["counts"]["approve"] == 1


def test_point_review_reject_须带意见且连续驳回提示():
    modules = _modules()
    with pytest.raises(ValueError):
        apply_point_review(modules, [{"tp_id": "TP001", "action": "reject"}])
    with pytest.raises(ValueError):  # 完整需求 6.4：驳回类型必填
        apply_point_review(modules, [{"tp_id": "TP001", "action": "reject", "comment": "过粗"}])
    apply_point_review(modules, [{"tp_id": "TP001", "action": "reject", "comment": "颗粒度过粗",
                                  "reject_types": ["颗粒度过粗"]}])
    out = apply_point_review(modules, [{"tp_id": "TP001", "action": "reject", "comment": "仍然过粗",
                                        "reject_types": ["颗粒度过粗"]}])
    assert modules[0]["points"][0]["reject_count"] == 2
    assert out["hints"] and "TP001" in out["hints"][0]  # 需求三十五：连续驳回提示人工介入


def test_confirmable_points_只取通过项且驳回项永不进入():
    modules = _modules()
    # 全部未审核：沿用全量
    assert sum(len(e["points"]) for e in confirmable_points(modules)) == 2
    apply_point_review(modules, [
        {"tp_id": "TP001", "action": "approve"},
        {"tp_id": "TP002", "action": "reject", "comment": "重复", "reject_types": ["重复"]},
    ])
    confirmed = confirmable_points(modules)
    assert [p["point"] for e in confirmed for p in e["points"]] == ["正确账号密码登录成功"]


def test_add_points_只新增且生成前查重():
    modules = _modules()
    added = add_points(modules, [
        {"module": "登录", "point": "密码为空点击登录被拦截", "dimension": "输入校验"},
        {"module": "登录", "point": "正确账号密码登录成功"},  # 与已有高度相似：跳过
    ], source="gap")
    assert len(added) == 1 and added[0]["source"] == "gap" and added[0]["status"] == "pending"
    assert len(modules[0]["points"]) == 3  # 存量 2 条不动


def test_duplicate_candidates_文字初筛():
    modules = assign_entities([{"module": "登录", "points": [
        "验证密码为空无法登录", "验证密码为空时登录失败", "连续错误5次账号锁定",
    ]}])
    pairs = duplicate_candidates(modules)
    assert len(pairs) == 1
    assert {pairs[0]["a"], pairs[0]["b"]} == {"TP001", "TP002"}


def test_case_duplicate_candidates_综合字段比对():
    a = make_case()
    b = make_case(case_id="TC-登录-002")  # 同标题同步骤
    c = make_case(case_id="TC-登录-003", title="验证锁定策略",
                  steps=[{"action": "连续输错5次密码", "expected": "账号被锁定"}])
    pairs = case_duplicate_candidates([a, b, c])
    assert len(pairs) == 1 and {pairs[0]["a"], pairs[0]["b"]} == {"TC-登录-001", "TC-登录-002"}


# ---- 定点修改确定性合并 ----


def test_apply_point_fixes_split与越权保护():
    from app.agents.quality import apply_point_fixes

    modules = _modules()
    apply_point_review(modules, [{"tp_id": "TP002", "action": "reject", "comment": "颗粒度过粗",
                                  "reject_types": ["颗粒度过粗"]}])
    data = {"fixes": [
        {"tp_id": "TP002", "comment_type": "颗粒度过粗", "action": "split",
         "split_into": [{"point": "密码错误登录失败", "dimension": "异常流程"},
                        {"point": "连续错误5次账号锁定", "dimension": "异常流程"}]},
        {"tp_id": "TP001", "action": "modify", "point": "越权改动"},  # 非驳回项：忽略
    ]}
    out = apply_point_fixes(modules, data, allowed={"TP002"})
    points = modules[0]["points"]
    assert [p["tp_id"] for p in points] == ["TP001", "TP002-01", "TP002-02"]
    assert points[0]["point"] == "正确账号密码登录成功"  # 越权改动被丢弃
    assert all(p["status"] == "pending" for p in points[1:])  # 局部修改 → 再审核
    assert len(out["diff"]) == 1 and out["diff"][0]["action"] == "split"


def test_merge_case_fix_锁定保护与顺延编号():
    from app.agents.quality import merge_case_fix

    cases = [
        dict(make_case(), uid="u1"),
        dict(make_case(case_id="TC-登录-002", title="验证密码错误提示"), uid="u2"),
    ]
    reviews = {
        "u1": {"status": "approved", "locked": True, "comment": "", "reject_count": 0},
        "u2": {"status": "rejected", "locked": False, "comment": "预期不可验证", "reject_count": 1},
    }
    data = {
        "cases": [
            dict(make_case(), title="越权修改锁定用例"),                      # TC-登录-001 锁定：丢弃
            dict(make_case(case_id="TC-登录-002", title="验证密码错误提示文案")),  # 允许修改
            dict(make_case(case_id="TC-登录-009", title="新增：锁定后正确密码仍拒绝")),  # 新增
        ],
        "deleted": [],
    }
    out = merge_case_fix(cases, data, allowed={"TC-登录-002"}, reviews=reviews)
    result = out["cases"]
    assert result[0]["title"] == "验证正确账号密码登录成功"  # 锁定用例原样
    assert result[1]["title"] == "验证密码错误提示文案"
    assert result[2]["case_id"] == "TC-登录-003"  # 新增顺延编号，不重排存量
    assert reviews[result[1]["uid"]]["status"] == "pending"  # 修改后回到待审核
    actions = {d["action"] for d in out["diff"]}
    assert actions == {"modify", "add"}


# ---- 规则库（需求三十六~三十九）----


def test_rule_store_候选确认与范围过滤(tmp_path):
    from app.learning import RuleStore

    store = RuleStore(tmp_path / "rules.json")
    added = store.add_candidates([
        {"content": "支付场景默认加入快速重复点击", "evidence": "12条中10条人工增加", "occurrences": 10,
         "confidence": "高", "scope_hint": "project"},
        {"content": "支付场景默认加入快速重复点击", "occurrences": 3},  # 重复：去重
    ], project="德州扑克")
    assert len(added) == 1 and added[0].status == "candidate"
    # 候选不生效：active_rules 为空
    assert store.active_rules("德州扑克") == []
    with pytest.raises(ValueError):
        store.confirm(added[0].rule_id, "project", project=None)  # 项目级必须给项目名
    store.confirm(added[0].rule_id, "project", project="德州扑克")
    assert len(store.active_rules("德州扑克")) == 1
    assert store.active_rules("斗地主") == []  # 项目隔离（需求三十九）
    notes, snapshot = store.render("德州扑克")
    assert "快速重复点击" in notes and snapshot[0]["scope"] == "project"


# ---- API：测试点审核工作台 ----


async def _create_confirm_task(client, extra_replies=()):
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY, *extra_replies])
    resp = await client.post(
        "/api/v1/tasks",
        data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_confirm_flow_实体化与自动查漏(client):
    data = await _create_confirm_task(client)
    # 拆解 2 条 + 查漏新增 1 条（只新增，存量不动）
    points = data["test_points"][0]["points"]
    assert [p["tp_id"] for p in points] == ["TP001", "TP002", "TP003"]
    assert points[2]["source"] == "gap"
    # 查漏判「输入校验」未覆盖并补了 1 条 → 补完就是已覆盖；「重复操作」判未覆盖没补 → 仍未覆盖
    assert data["coverage"]["输入校验"] == "已覆盖" and data["coverage"]["重复操作"] == "未覆盖"


async def test_points_review_批量与驳回后定点修改(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    # 批量通过 + 驳回（需求四十九/五十）
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [
        {"tp_id": "TP001", "action": "approve"},
        {"tp_id": "TP003", "action": "approve"},
        {"tp_id": "TP002", "action": "reject", "comment": "测试点过大，需要拆分登录失败和账号锁定",
         "reject_types": ["颗粒度过粗"]},
    ]})
    assert resp.status_code == 200
    assert resp.json()["counts"] == {"approve": 2, "reject": 1, "modify": 0, "delete": 0, "unlock": 0}

    # AI 定点修改：只处理被驳回的 TP002，拆分为两条（需求三十三）
    app.state.llm = StubLLM([json.dumps({"fixes": [
        {"tp_id": "TP002", "comment_type": "颗粒度过粗", "action": "split",
         "split_into": [{"point": "密码错误登录失败", "dimension": "异常流程"},
                        {"point": "连续错误5次账号锁定", "dimension": "异常流程"}]},
    ], "additions": []}, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/fix")
    assert resp.status_code == 200
    pending = resp.json()["pending_fix"]
    assert pending["kind"] == "points" and len(pending["proposals"]) == 1
    assert pending["proposals"][0]["action"] == "split"
    # 确认流（完整需求 7.3）：接受后才落地
    resp = await client.post(f"/api/v1/tasks/{task_id}/fix/confirm", json={"accept_all": True})
    assert resp.status_code == 200
    fixed = resp.json()
    assert fixed["diff"][0]["comment_type"] == "颗粒度过粗"
    tp_ids = [p["tp_id"] for p in fixed["test_points"][0]["points"]]
    assert "TP002-01" in tp_ids and "TP002-02" in tp_ids

    # 确认生成：只有已通过的点进入正式测试点（TP002-xx 尚未通过）
    app.state.llm = StubLLM([generator_reply(make_case()), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})
    assert resp.status_code == 200
    gen_prompt = app.state.llm.calls[0]["messages"][1]["content"]
    assert "正确账号密码登录成功" in gen_prompt
    assert "密码错误登录失败" not in gen_prompt  # 未通过的点不进入生成


async def test_points_add_ai补充只新增(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    app.state.llm = StubLLM([json.dumps({"additions": [
        {"module": "登录", "point": "网络切换后重新登录保持会话", "dimension": "网络"},
    ]}, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/add",
                             json={"instruction": "补充网络切换场景"})
    assert resp.status_code == 200
    added = resp.json()["added"]
    assert len(added) == 1 and added[0]["source"] == "supplement"


# ---- API：用例驳回定点修改与锁定 ----


async def _create_completed_task(client, *cases):
    from tests.stubs import ANALYST_REPLY

    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(*cases), review_reply(True)])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求"})
    return resp.json()["task_id"]


async def test_case_reject_then_fix_锁定保护(client):
    task_id = await _create_completed_task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"),
    )
    resp = await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-001", "action": "approve"},
        {"case_id": "TC-登录-002", "action": "reject", "comment": "预期结果空泛不可验证",
         "reject_types": ["预期不可验证"]},
    ]})
    assert resp.status_code == 200

    fixed_case = make_case(case_id="TC-登录-002", title="验证密码错误提示",
                           steps=[{"action": "输入错误密码提交", "expected": "提示「密码错误，还可尝试4次」"}])
    app.state.llm = StubLLM([json.dumps({
        "fixes": [{"case_id": "TC-登录-002", "comment_type": "预期不可验证", "note": "补充具体文案"}],
        "cases": [fixed_case], "deleted": [],
    }, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/cases/fix")
    assert resp.status_code == 200
    pending = resp.json()["pending_fix"]
    assert pending["proposals"][0]["comment_type"] == "预期不可验证"
    # 修改仅发送被驳回用例（需求三十一）
    sent = app.state.llm.calls[0]["messages"][1]["content"]
    assert "TC-登录-002" in sent and "TC-登录-001" not in sent
    # 确认流（完整需求 9.4）：接受后才落地
    resp = await client.post(f"/api/v1/tasks/{task_id}/fix/confirm", json={"accept_all": True})
    assert resp.status_code == 200

    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    titles = {c["case_id"]: c for c in task["result"]["cases"]}
    assert "还可尝试4次" in titles["TC-登录-002"]["steps"][0]["expected"]
    # 锁定用例原样保留，状态机：修改后的用例回到 pending
    states = list(task["case_reviews"].values())
    assert sorted(s["status"] for s in states) == ["approved", "pending"]


async def test_revise_不动锁定用例(client):
    task_id = await _create_completed_task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"),
    )
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-001", "action": "approve"},
    ]})
    app.state.llm = StubLLM([
        json.dumps({"cases": [dict(make_case(case_id="TC-登录-001", title="修订后的密码错误提示"))],
                    "deleted": []}, ensure_ascii=False),
        review_reply(True),
    ])
    resp = await client.post(f"/api/v1/tasks/{task_id}/revise",
                             json={"instruction": "密码错误提示补充剩余次数"})
    assert resp.status_code == 200
    # 修订上下文只含未锁定用例
    sent = app.state.llm.calls[0]["messages"][1]["content"]
    assert "验证密码错误提示" in sent and "验证正确账号密码登录成功" not in sent
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    titles = [c["title"] for c in task["result"]["cases"]]
    assert "验证正确账号密码登录成功" in titles  # 锁定用例完好


async def test_confirm_points_后台执行可见可管理(client):
    """先审核测试点 + 后台执行：任务立即落库可见，拆解完成后进入待确认。"""
    import asyncio

    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY])
    resp = await client.post(
        "/api/v1/tasks",
        data={"text": "登录需求", "confirm_points": "true", "async_mode": "true"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "queued"  # 立即返回，任务已可在列表查看
    task_id = body["task_id"]

    for _ in range(100):  # 等待后台拆解 + 查漏完成
        await asyncio.sleep(0.02)
        task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        if task["status"] == "awaiting_confirmation" and task["progress"] is None:
            break
    assert task["status"] == "awaiting_confirmation"
    points = task["analysis"]["test_points"][0]["points"]
    assert points[0]["tp_id"] == "TP001"  # 实体化完成
    assert task["coverage"]["输入校验"] == "已覆盖" and task["coverage_notes"]["输入校验"] == "查漏补充 1 条"  # 后台查漏已补充


async def test_cancel_运行中的后台任务(client):
    """任务管理：进行中的后台任务可取消，标记失败并留痕。"""
    import asyncio

    class HangLLM:  # 模拟长时间运行的模型调用
        async def chat(self, *args, **kwargs):
            await asyncio.Event().wait()

    app.state.llm = HangLLM()
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "async_mode": "true"})
    task_id = resp.json()["task_id"]
    await asyncio.sleep(0.05)  # 等后台任务启动

    resp = await client.post(f"/api/v1/tasks/{task_id}/cancel")
    assert resp.status_code == 200 and resp.json()["canceled"] is True
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert task["status"] == "failed" and "取消" in task["error"]
    # 重复取消：无可取消的执行
    assert (await client.post(f"/api/v1/tasks/{task_id}/cancel")).status_code == 409


async def test_task_list_项目名展示与过滤(client):
    from tests.stubs import ANALYST_REPLY

    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(make_case()), review_reply(True)])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "project": "德州扑克"})
    assert resp.status_code == 200

    data = (await client.get("/api/v1/tasks")).json()
    assert any(t["project"] == "德州扑克" for t in data["tasks"])
    filtered = (await client.get("/api/v1/tasks", params={"project": "德州扑克"})).json()
    assert filtered["tasks"] and all(t["project"] == "德州扑克" for t in filtered["tasks"])
    empty = (await client.get("/api/v1/tasks", params={"project": "不存在的项目"})).json()
    assert empty["tasks"] == []


async def test_项目增删改查与改名联动(client):
    # 新建 + 重名拒绝
    resp = await client.post("/api/v1/projects", json={"name": "增删改查", "description": "CRUD 验证"})
    assert resp.status_code == 200
    assert (await client.post("/api/v1/projects", json={"name": "增删改查"})).status_code == 400

    # 创建任务时选择该项目（自动注册路径同样兼容新名称）
    from tests.stubs import ANALYST_REPLY

    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(make_case()), review_reply(True)])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "project": "增删改查"})
    task_id = resp.json()["task_id"]

    # 列表带描述与统计
    projects = (await client.get("/api/v1/projects")).json()["projects"]
    row = next(p for p in projects if p["project"] == "增删改查")
    assert row["description"] == "CRUD 验证" and row["tasks"] == 1

    # 有任务不可删；改名联动任务归属
    assert (await client.delete("/api/v1/projects/增删改查")).status_code == 400
    resp = await client.put("/api/v1/projects/增删改查",
                            json={"name": "增删改查V2", "description": "已改名"})
    assert resp.status_code == 200
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert task["context"]["project"] == "增删改查V2"
    listed = (await client.get("/api/v1/tasks", params={"project": "增删改查V2"})).json()["tasks"]
    assert any(t["task_id"] == task_id for t in listed)

    # 空项目可删
    await client.post("/api/v1/projects", json={"name": "空项目"})
    assert (await client.delete("/api/v1/projects/空项目")).status_code == 200
    assert (await client.delete("/api/v1/projects/空项目")).status_code == 404


async def test_用例执行轮次与执行记录(client):
    task_id = await _create_completed_task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"),
    )
    # 新建轮次
    run = (await client.post(f"/api/v1/tasks/{task_id}/executions", json={"name": "冒烟"})).json()
    assert run["name"] == "冒烟" and run["summary"]["total"] == 2
    # 未结束前不可再开新轮次
    assert (await client.post(f"/api/v1/tasks/{task_id}/executions", json={})).status_code == 409

    rid = run["run_id"]
    # 失败必须填原因；未知状态拒绝
    assert (await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/results",
            json={"items": [{"case_id": "TC-登录-001", "status": "fail"}]})).status_code == 400
    assert (await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/results",
            json={"items": [{"case_id": "TC-登录-001", "status": "ok"}]})).status_code == 400
    # 批量记录：1 通过 + 1 失败（带缺陷号）
    resp = await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/results", json={"items": [
        {"case_id": "TC-登录-001", "status": "pass"},
        {"case_id": "TC-登录-002", "status": "fail", "note": "BUG-1024 提示文案错误"},
    ]})
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert summary["pass"] == 1 and summary["fail"] == 1 and summary["pass_rate"] == 0.5

    # 复测覆盖并保留历史
    resp = await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/results", json={"items": [
        {"case_id": "TC-登录-002", "status": "pass"},
    ]})
    results = resp.json()["results"]
    retested = next(r for r in results.values() if r["case_id"] == "TC-登录-002")
    assert retested["status"] == "pass" and retested["history"][0]["status"] == "fail"
    assert resp.json()["summary"]["pass_rate"] == 1.0

    # 结束轮次后不可继续记录；可开第二轮（回归）
    assert (await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/finish")).status_code == 200
    assert (await client.post(f"/api/v1/tasks/{task_id}/executions/{rid}/results",
            json={"items": [{"case_id": "TC-登录-001", "status": "pass"}]})).status_code == 409
    run2 = (await client.post(f"/api/v1/tasks/{task_id}/executions", json={})).json()
    assert run2["name"] == "第 2 轮执行"
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert len(task["executions"]) == 2 and task["executions"][0]["finished_at"]


# ---- API：需求变更最小范围更新 ----


async def test_requirement_diff_analyze_and_apply(client):
    task_id = await _create_completed_task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证错误3次锁定"),
    )
    app.state.llm = StubLLM([json.dumps({
        "changes": [{"type": "规则调整", "description": "锁定次数 3 次改为 5 次",
                     "affected_points": [], "affected_cases": ["TC-登录-002"],
                     "action_hint": "更新锁定边界"}],
        "new_requirements": [], "summary": "锁定次数调整",
    }, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/requirement-diff",
                             json={"new_requirement": "账号密码登录，连续错误5次锁定"})
    assert resp.status_code == 200
    assert resp.json()["changes"][0]["affected_cases"] == ["TC-登录-002"]

    updated = make_case(case_id="TC-登录-002", title="验证错误5次锁定")
    app.state.llm = StubLLM([json.dumps({
        "fixes": [], "cases": [updated], "deleted": [],
    }, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/requirement-diff/apply")
    assert resp.status_code == 200
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    titles = [c["title"] for c in task["result"]["cases"]]
    assert "验证错误5次锁定" in titles and "验证正确账号密码登录成功" in titles
    assert task["context"]["requirement"] == "账号密码登录，连续错误5次锁定"  # 基线更新
    # 重复应用被拒绝
    resp = await client.post(f"/api/v1/tasks/{task_id}/requirement-diff/apply")
    assert resp.status_code == 409


# ---- API：学习候选 → 确认 → 注入生成 ----


async def test_learning_loop_候选确认与注入(client):
    task_id = await _create_completed_task(client, make_case())
    # 制造人工修改留痕
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-001", "action": "modify", "feedback": "统一步骤精简",
         "case": make_case(steps=[{"action": "登录并校验", "expected": "进入首页"}])},
    ]})
    app.state.llm = StubLLM([json.dumps({"candidates": [
        {"content": "登录场景步骤保持精简，单条用例不超过3步", "evidence": "人工修改 2 次",
         "occurrences": 2, "confidence": "中", "scope_hint": "team"},
    ]}, ensure_ascii=False)])
    resp = await client.post("/api/v1/learning/analyze", json={})
    assert resp.status_code == 200
    candidates = resp.json()["candidates"]
    assert len(candidates) == 1

    rule_id = candidates[0]["rule_id"]
    resp = await client.post(f"/api/v1/learning/rules/{rule_id}/confirm", json={"scope": "team"})
    assert resp.status_code == 200 and resp.json()["status"] == "active"

    # 新任务生成时注入规则（需求六十一：反哺下一次生成）
    from tests.stubs import ANALYST_REPLY

    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(make_case()), review_reply(True)])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求"})
    assert resp.status_code == 200
    gen_prompt = app.state.llm.calls[1]["messages"][1]["content"]
    assert "步骤保持精简" in gen_prompt and "团队/项目测试规则" in gen_prompt


async def test_后台任务先入库再解析_文件解析失败留痕(client):
    """上传后立即可见（进度 parsing），解析失败的任务标为失败而不是消失；解析成功进入拆解。"""
    import asyncio

    # 不支持的格式：解析在后台失败，任务留痕
    app.state.llm = StubLLM([])
    resp = await client.post("/api/v1/tasks", files={"files": ("需求.xyz", b"\x00\x01\xff\xfe", "application/octet-stream")},
                             data={"confirm_points": "true", "async_mode": "true"})
    assert resp.status_code == 200 and resp.json()["status"] == "queued"
    task_id = resp.json()["task_id"]
    listed = (await client.get("/api/v1/tasks")).json()["tasks"]
    assert any(t["task_id"] == task_id and t["sources"] == ["需求.xyz"] for t in listed)   # 解析前已在列表
    for _ in range(100):
        await asyncio.sleep(0.02)
        task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        if task["status"] == "failed":
            break
    assert task["status"] == "failed" and task["error"] and task["progress"] is None
    assert (await client.post(f"/api/v1/tasks/{task_id}/retry")).status_code == 409   # 无需求文本不可重试
    # 正常文件：后台解析 → 拆解 → 待确认
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY])
    resp = await client.post("/api/v1/tasks", files={"files": ("需求.txt", "登录需求：账号密码登录".encode(), "text/plain")},
                             data={"confirm_points": "true", "async_mode": "true"})
    task_id = resp.json()["task_id"]
    for _ in range(100):
        await asyncio.sleep(0.02)
        task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        if task["status"] == "awaiting_confirmation" and task["progress"] is None:
            break
    assert task["status"] == "awaiting_confirmation" and task["sources"] == ["需求.txt"]
    assert "账号密码登录" in task["context"]["requirement"]


def test_字段级定位_操作步骤含预期_越界改动给出原因():
    from app.agents.quality import build_case_proposals
    origin = make_case(steps=[{"action": "输入密码", "expected": "掩码显示"}, {"action": "点击登录", "expected": "跳转首页"}])
    origin["uid"] = "u1"
    raw = {**origin, "steps": [{"action": "输入密码", "expected": "密码框以圆点掩码显示 8 位"}, {"action": "点击登录", "expected": "跳转首页并右上角展示昵称"}]}
    data = {"fixes": [{"case_id": origin["case_id"], "comment_type": "预期不可验证"}], "cases": [raw], "deleted": []}
    # 勾「操作步骤」+ 第 1 步：第 1 步的预期改动应被采纳，第 2 步还原
    reviews = {"u1": {"status": "rejected", "fields": ["steps"], "steps": [1]}}
    out = build_case_proposals([origin], data, {origin["case_id"]}, reviews)
    assert len(out["proposals"]) == 1
    steps = out["proposals"][0]["after"]["steps"]
    assert steps[0]["expected"] == "密码框以圆点掩码显示 8 位" and steps[1]["expected"] == "跳转首页"
    # 只允许改标题时，模型只改了步骤：不再静默无提案，而是给出原因
    reviews = {"u1": {"status": "rejected", "fields": ["title"], "steps": []}}
    out = build_case_proposals([origin], data, {origin["case_id"]}, reviews)
    assert out["proposals"] == [] and "不在驳回时指定的范围内" in out["invalid"][0]["problem"]


# ---- 人工编写测试点 vs AI 生成测试点对比 ----


def test_parse_manual_points_多种写法():
    from app.tasks.points import parse_manual_points

    text = "1. 登录|密码为空提示\n- 找回密码：验证码过期\nTP03、密码错误5次锁定\n\n   "
    assert parse_manual_points(text, "账号") == [
        {"module": "登录", "point": "密码为空提示"},
        {"module": "找回密码", "point": "验证码过期"},
        {"module": "账号", "point": "密码错误5次锁定"},
    ]


def test_add_points_人工录入不做相似跳过_并给出人工与AI候选配对():
    from app.tasks.points import add_points, assign_entities, cross_source_candidates

    modules = assign_entities(_modules())
    ai_point = modules[0]["points"][0]["point"]
    skipped: list = []
    # 默认相似跳过：与 AI 相同的人工点会被丢掉
    assert add_points(modules, [{"module": "登录", "point": ai_point}], source="manual", skipped=skipped) == []
    assert skipped
    added = add_points(modules, [{"module": "登录", "point": ai_point}, {"module": "登录", "point": "锁定期间不允许找回密码"}],
                       source="manual", skip_similar=False)
    assert len(added) == 2 and all(p["source"] == "manual" for p in added)
    pairs = cross_source_candidates(modules)
    assert pairs and pairs[0]["manual"] == added[0]["tp_id"] and pairs[0]["similarity"] == 1.0


async def test_points_compare_人工与AI逐条匹配与覆盖率(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    ai_ids = [p["tp_id"] for m in data["test_points"] for p in m["points"]]
    # 没有人工测试点时不能对比
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/compare")).status_code == 409
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/manual-batch",
                             json={"text": "登录|正确账号密码登录成功\n登录|锁定期间不允许找回密码\n", "module": ""})
    assert resp.status_code == 200, resp.text
    manual = resp.json()["added"]
    assert len(manual) == 2 and all(p["source"] == "manual" for p in manual)
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/manual-batch", json={"text": "  \n"})).status_code == 400
    app.state.llm = StubLLM([json.dumps({
        "matches": [{"manual": manual[0]["tp_id"], "ai": ai_ids[0], "verdict": "一致", "reason": "均验证正常登录"},
                    {"manual": "TP999", "ai": ai_ids[0], "verdict": "一致"}],   # 非法 id / 重复占用被丢弃
        "manual_only": [{"tp_id": manual[1]["tp_id"], "reason": "AI 未覆盖锁定后找回密码"}],
        "ai_only": [{"tp_id": ai_ids[1], "reason": "属合理补充", "valuable": True}],
    }, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/compare")
    assert resp.status_code == 200, resp.text
    r = resp.json()["point_compare"]
    assert [m["manual"] for m in r["matched"]] == [manual[0]["tp_id"]] and r["matched"][0]["verdict"] == "一致"
    assert [m["tp_id"] for m in r["manual_only"]] == [manual[1]["tp_id"]] and "找回密码" in r["manual_only"][0]["reason"]
    assert {m["tp_id"] for m in r["ai_only"]} == set(ai_ids[1:]) and next(m for m in r["ai_only"] if m["tp_id"] == ai_ids[1])["valuable"] is True
    st = r["stats"]
    assert st["manual_total"] == 2 and st["ai_total"] == len(ai_ids) and st["matched"] == 1 and st["ai_recall"] == 0.5
    assert not r["degraded"]
    # 报告随任务持久化；再录入人工点后旧报告作废
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["point_compare"]["stats"]["matched"] == 1
    await client.post(f"/api/v1/tasks/{task_id}/points/manual-batch", json={"text": "登录|记住密码"})
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["point_compare"] is None
    # LLM 故障降级：文字相似配对 + degraded 标记
    class _Boom:
        async def chat(self, *a, **k):
            raise RuntimeError("down")
    app.state.llm = _Boom()
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/compare")).json()["point_compare"]
    assert r["degraded"] and r["matched"] and r["matched"][0]["verdict"] == "待复核"


async def test_分批审核分批生成_完成后为新通过的测试点增量生成(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    pts = [p for m in data["test_points"] for p in m["points"]]
    assert len(pts) >= 2
    first, second = pts[0], pts[1]
    # 第一批：只通过一条 → 生成
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [{"tp_id": first["tp_id"], "action": "approve"}]})
    app.state.llm = StubLLM([generator_reply(make_case(case_id="TC-登录-001", point_ids=[first["tp_id"]])), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})
    assert resp.status_code == 200, resp.text
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["status"] == "completed" and len(t["result"]["cases"]) == 1
    assert t["context"]["generated_tp_ids"] == [first["tp_id"]] and t["points_pending_generation"] == []
    uid1 = t["result"]["cases"][0]["uid"]
    # 没有新通过的测试点：再点生成 409
    assert (await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})).status_code == 409
    # 第二批：完成后继续审核通过另一条 → 详情标出待生成 → 增量生成并入现有用例
    r = await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [{"tp_id": second["tp_id"], "action": "approve"}]})
    assert r.status_code == 200, r.text
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["points_pending_generation"] == [second["tp_id"]]
    # 新一批生成时模型仍从 001 编号；并入后按模块连续重编号，uid 不变
    app.state.llm = StubLLM([generator_reply(make_case(case_id="TC-登录-001", title="第二批用例", point_ids=[second["tp_id"]])), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})
    assert resp.status_code == 200, resp.text
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["status"] == "completed" and len(t["result"]["cases"]) == 2
    assert t["result"]["cases"][0]["uid"] == uid1 and t["result"]["cases"][1]["title"] == "第二批用例"
    assert [c["case_id"] for c in t["result"]["cases"]] == ["TC-登录-001", "TC-登录-002"]
    assert set(t["context"]["generated_tp_ids"]) == {first["tp_id"], second["tp_id"]} and t["points_pending_generation"] == []
    assert any(x.get("action") == "增量生成" for x in t["result"]["trace"])


async def _wait_task(client, task_id):
    import asyncio
    for _ in range(100):
        await asyncio.sleep(0.03)
        t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        if t["status"] in ("completed", "failed", "awaiting_confirmation"):
            return t
    raise AssertionError(f"任务未结束: {t['status']}")


async def test_确认生成可后台执行并轮询(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    app.state.llm = StubLLM([generator_reply(make_case()), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={"async_mode": True})
    assert resp.status_code == 200 and resp.json()["status"] == "queued" and resp.json()["poll_url"]
    t = await _wait_task(client, task_id)
    assert t["status"] == "completed" and len(t["result"]["cases"]) == 1
    assert t["analysis"]["test_points"] and t["context"]["generated_tp_ids"]  # 拆解留痕与分批生成记录都在
    assert "resume_stage" not in t["context"]
    # 后台失败（如模型返回异常）：状态恢复待确认并把原因留在任务上，可再次确认
    data2 = await _create_confirm_task(client)
    app.state.llm = StubLLM(["不是 JSON", "还不是 JSON"])
    assert (await client.post(f"/api/v1/tasks/{data2['task_id']}/confirm", json={"async_mode": True})).json()["status"] == "queued"
    t2 = await _wait_task(client, data2["task_id"])
    assert t2["status"] == "awaiting_confirmation" and t2["error"]


async def test_提案新增测试点不复用已删除编号_删空模块自动移除(client):
    data = await _create_confirm_task(client)  # TP001 TP002 TP003（TP003 为查漏新增）
    task_id = data["task_id"]
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [
        {"tp_id": "TP003", "action": "delete"},
        {"tp_id": "TP002", "action": "reject", "comment": "缺少锁定场景", "reject_types": ["场景遗漏"]},
    ]})
    assert resp.status_code == 200
    app.state.llm = StubLLM([json.dumps({"fixes": [], "additions": [{"module": "登录", "point": "连续错误5次锁定"}]},
                                        ensure_ascii=False)])
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/fix")).status_code == 200
    resp = await client.post(f"/api/v1/tasks/{task_id}/fix/confirm", json={"accept_all": True})
    assert resp.status_code == 200
    ids = [p["tp_id"] for m in resp.json()["test_points"] for p in m["points"]]
    assert "TP003" not in ids and "TP004" in ids  # 删除的编号不复用
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["analysis"]["tp_seq"] == 4
    # 删掉模块里最后一个点：空模块不再保留
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/add", json={"points": [{"module": "独立模块", "point": "独立点"}]})
    tp = resp.json()["added"][0]["tp_id"]
    assert any(m["module"] == "独立模块" for m in resp.json()["test_points"])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [{"tp_id": tp, "action": "delete"}]})
    assert not any(m["module"] == "独立模块" for m in resp.json()["test_points"])


async def test_手工新增相似测试点不再被静默跳过(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    same = data["test_points"][0]["points"][0]["point"]
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/add", json={"points": [{"module": "登录", "point": same}]})
    assert resp.status_code == 200 and len(resp.json()["added"]) == 1 and resp.json()["skipped"] == []


# ---- 需求盲区闭环：转测试点 / 需求已说明 / 忽略 / 重开，质量摘要只数待处置 ----

ANALYST_REPLY_BLIND = json.dumps({
    "modules": [{"module": "登录", "points": [{"point": "正确账号密码登录成功", "dimension": "正常流程"}]}],
    "blind_spots": ["未说明锁定时长", "未说明找回密码入口", "未说明验证码有效期"],
}, ensure_ascii=False)


async def test_盲区闭环_处置状态与去向(client):
    app.state.llm = StubLLM([ANALYST_REPLY_BLIND, GAP_REPLY])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    spots = t["blind_spots"]
    assert [b["text"] for b in spots] == ["未说明锁定时长", "未说明找回密码入口", "未说明验证码有效期"]
    assert all(b["status"] == "open" and b["bs_id"].startswith("bs") for b in spots)
    a, b, c = (x["bs_id"] for x in spots)

    # 转测试点：以待审核测试点追加，来源 blind_spot，去向记 tp_id
    resp = await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{a}",
                             json={"action": "to_point", "module": "登录", "dimension": "边界值"})
    assert resp.status_code == 200, resp.text
    added = resp.json()["added"][0]
    assert added["source"] == "blind_spot" and added["module"] == "登录" and added["status"] == "pending"
    assert added["point"] == "未说明锁定时长" and added["dimension"] == "边界值"
    assert resp.json()["blind_spot"]["status"] == "point" and resp.json()["blind_spot"]["target"]["tp_id"] == added["tp_id"]
    # 需求已说明：必须写明出处；已处置的不能再处置，重开后可以
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{b}", json={"action": "explain"})).status_code == 400
    resp = await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{b}", json={"action": "explain", "note": "第 3 节写了 30 分钟"})
    assert resp.json()["blind_spot"]["status"] == "explained" and resp.json()["blind_spot"]["note"] == "第 3 节写了 30 分钟"
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{b}", json={"action": "ignore"})).status_code == 409
    resp = await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{b}", json={"action": "reopen"})
    assert resp.json()["blind_spot"]["status"] == "open" and resp.json()["blind_spot"]["history"][0]["status"] == "explained"
    # 未关联需求的任务不能转待确认事项；非法动作 / 不存在的盲区
    resp = await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{c}", json={"action": "to_question"})
    assert resp.status_code == 409 and "未关联需求" in resp.json()["detail"]
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{c}", json={"action": "nope"})).status_code == 400
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/bs00000000", json={"action": "ignore"})).status_code == 404
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{c}", json={"action": "ignore"})).status_code == 200

    # 列表接口：待处置在前
    spots = (await client.get(f"/api/v1/tasks/{task_id}/blind-spots")).json()["blind_spots"]
    assert [(x["bs_id"], x["status"]) for x in spots] == [(b, "open"), (a, "point"), (c, "ignored")]
    # 确认生成后质量摘要「待确认问题」只数待处置的 1 条，处置记录保留
    app.state.llm = StubLLM([generator_reply(make_case()), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})
    assert resp.status_code == 200, resp.text
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert t["quality"]["待确认问题"] == 1
    assert {x["bs_id"]: x["status"] for x in t["blind_spots"]} == {a: "point", b: "open", c: "ignored"}
    await client.post(f"/api/v1/tasks/{task_id}/blind-spots/{b}", json={"action": "ignore"})
    assert (await client.get(f"/api/v1/tasks/{task_id}")).json()["quality"]["待确认问题"] == 0


def test_盲区实体_AI复核剔除项默认为需求已说明_人工可覆盖():
    from app.tasks.blind_spots import blind_spot_entities, open_blind_spots, record_blind_spot_action
    from app.tasks.store import TaskRecord

    rec = TaskRecord(task_id="t1", analysis={
        "test_points": [], "blind_spots": ["未说明找回密码入口"],
        "resolved_blind_spots": [{"text": "未说明锁定时长", "evidence": "第 3 片：30 分钟", "chunk": 3}],
    })
    ents = blind_spot_entities(rec)
    assert [(e["text"], e["status"], e.get("ai_resolved", False)) for e in ents] == [
        ("未说明找回密码入口", "open", False), ("未说明锁定时长", "explained", True)]
    assert "第 3 片已说明：第 3 片：30 分钟" in ents[1]["note"]
    assert open_blind_spots(rec) == ["未说明找回密码入口"]
    # 人工认为 AI 复核错了：重开 → 待处置
    record_blind_spot_action(rec, ents[1], "reopen", "tester")
    assert open_blind_spots(rec) == ["未说明找回密码入口", "未说明锁定时长"]


async def test_疑似重复对_忽略重开留痕_删除后自动已处置(client):
    analyst = json.dumps({"modules": [{"module": "登录", "points": [
        {"point": "正确账号密码登录成功", "dimension": "正常流程"},
        {"point": "正确账号密码登录成功后进入首页", "dimension": "正常流程"},
        {"point": "密码错误提示", "dimension": "异常流程"},
    ]}], "blind_spots": []}, ensure_ascii=False)
    dup = json.dumps({"duplicates": [{"a": "TP001", "b": "TP002", "verdict": "重复", "reason": "同一目标", "suggestion": "保留一条"}]}, ensure_ascii=False)
    app.state.llm = StubLLM([analyst, GAP_REPLY, dup])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    pairs = t["dup_pairs"]
    assert len(pairs) >= 1 and pairs[0]["status"] == "open" and pairs[0]["key"] == "TP001|TP002"
    key = pairs[0]["key"]
    # 忽略 → 已忽略（带处置人）；重复忽略 409；重开 → 待处置
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "ignore", "note": "都要保留"})).json()
    assert r["dup_pair"]["status"] == "ignored" and r["dup_pair"]["note"] == "都要保留" and r["dup_pair"]["by"] == "anonymous"
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "ignore"})).status_code == 409
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "nope"})).status_code == 400
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/none", json={"action": "ignore"})).status_code == 404
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "reopen"})).json()
    assert r["dup_pair"]["status"] == "open"
    # 重新检查后忽略记录保留；删除其中一条后自动已处置且不可重开
    await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "ignore"})
    app.state.llm = StubLLM([dup])
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-check")).json()
    assert next(p for p in r["dup_pairs"] if p["key"] == key)["status"] == "ignored"
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [{"tp_id": "TP002", "action": "delete"}]})
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    p = next(p for p in t["dup_pairs"] if p["key"] == key)
    assert p["status"] == "resolved" and p["deleted"] == ["TP002"]
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/{key}", json={"action": "reopen"})).status_code == 409


async def test_盲区与重复对_批量处置(client):
    app.state.llm = StubLLM([ANALYST_REPLY_BLIND, GAP_REPLY])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "confirm_points": "true"})
    task_id = resp.json()["task_id"]
    spots = (await client.get(f"/api/v1/tasks/{task_id}")).json()["blind_spots"]
    a, b, c = (x["bs_id"] for x in spots)
    # 批量说明必须带出处；批量忽略：已处置的跳过并带原因，其余生效，一次落盘
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "explain", "ids": [a]})).status_code == 200
    r = (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "explain", "ids": [a], "note": "3.2 节"})).json()
    assert r["skipped"] == [] and r["applied"][0]["status"] == "explained"
    r = (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "ignore", "ids": [a, b, c, "bs404"]})).json()
    assert [x["status"] for x in r["applied"]] == ["ignored", "ignored"]
    assert {x["id"]: x["reason"] for x in r["skipped"]} == {a: "该盲区已处置（explained），请先重开", "bs404": "盲区不存在"}
    assert {x["bs_id"]: x["status"] for x in r["blind_spots"]} == {a: "explained", b: "ignored", c: "ignored"}
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "ignore", "ids": []})).status_code == 400
    assert (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "xx", "ids": [a]})).status_code == 400
    # 批量重开后批量转测试点：每条用自己的原文，模块统一
    r = (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch", json={"action": "reopen", "ids": [b, c]})).json()
    assert [x["status"] for x in r["applied"]] == ["open", "open"]
    r = (await client.post(f"/api/v1/tasks/{task_id}/blind-spots/batch",
                           json={"action": "to_point", "ids": [b, c], "module": "登录", "point": "不应生效的统一描述"})).json()
    assert [x["status"] for x in r["applied"]] == ["point", "point"]
    pts = (await client.get(f"/api/v1/tasks/{task_id}")).json()["analysis"]["test_points"]
    new_pts = [p for m in pts for p in m["points"] if p.get("source") == "blind_spot"]
    assert sorted(p["point"] for p in new_pts) == sorted([spots[1]["text"], spots[2]["text"]])  # point 字段不生效，各用原文
    assert all(m["module"] == "登录" for m in pts if any(p.get("source") == "blind_spot" for p in m["points"]))
    # 重复对批量忽略 / 重开
    app.state.llm = StubLLM([json.dumps({"pairs": []})])
    pairs = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-check")).json().get("dup_pairs") or []
    if pairs:
        keys = [p["key"] for p in pairs]
        r = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/batch", json={"action": "ignore", "keys": keys + ["nokey"]})).json()
        assert len(r["applied"]) == len(keys) and r["skipped"] == [{"key": "nokey", "reason": "疑似重复对不存在"}]
        r = (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/batch", json={"action": "reopen", "keys": keys})).json()
        assert all(p["status"] == "open" for p in r["applied"])
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/dup-pairs/batch", json={"action": "ignore", "keys": []})).status_code == 400


async def test_删除非空项目_默认拒绝并列出内容_cascade连同需求计划任务一起删(client):
    """项目不空时默认 400 并说清里面有什么；contents 接口给清单；cascade=true 连同内容一起删：需求彻底清除（回收站里的也清）、
    计划连执行轮次一起删、任务进回收站；之后项目 404、任务列表与需求列表都空。"""
    from tests.stubs import ANALYST_REPLY

    await client.post("/api/v1/projects", json={"name": "要整删"})
    app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(make_case()), review_reply(True)])
    task_id = (await client.post("/api/v1/tasks", data={"text": "登录需求", "project": "要整删"})).json()["task_id"]
    r1 = (await client.post("/api/v1/requirements", data={"project": "要整删", "title": "需求一", "text": "原文一"})).json()["req_id"]
    r2 = (await client.post("/api/v1/requirements", data={"project": "要整删", "title": "需求二", "text": "原文二"})).json()["req_id"]
    assert (await client.delete(f"/api/v1/requirements/{r2}")).status_code == 200   # 一条进回收站
    plan_id = (await client.post("/api/v1/plans", json={"name": "计划A", "project": "要整删"})).json()["plan_id"]

    c = (await client.get("/api/v1/projects/要整删/contents")).json()
    assert c["tasks"] == 1 and c["plans"] == 1 and c["requirements"] == 1 and c["recycled_requirements"] == 1 and c["running"] == 0 and not c["empty"]
    resp = await client.delete("/api/v1/projects/要整删")
    assert resp.status_code == 400 and "1 个任务、1 个测试计划、1 条需求" in resp.json()["detail"] and "cascade=true" in resp.json()["detail"]
    assert (await client.get("/api/v1/projects/要整删/versions")).status_code == 200   # 没删

    resp = await client.delete("/api/v1/projects/要整删", params={"cascade": "true"})
    assert resp.status_code == 200 and resp.json() == {"deleted": "要整删", "cascade": True, "tasks": 1, "plans": 1, "requirements": 1}
    assert (await client.get("/api/v1/projects/要整删/contents")).status_code == 404
    assert (await client.get(f"/api/v1/requirements/{r1}")).status_code == 404 and (await client.get(f"/api/v1/requirements/{r2}")).status_code == 404
    assert (await client.get(f"/api/v1/plans/{plan_id}")).status_code == 404
    assert (await client.get("/api/v1/tasks", params={"project": "要整删"})).json()["tasks"] == []
    assert any(t["task_id"] == task_id for t in (await client.get("/api/v1/tasks", params={"include_deleted": "true"})).json()["tasks"])   # 任务在回收站
    assert (await client.get("/api/v1/projects/不存在/contents")).status_code == 404


# ---------- 查重候选按页面分档 / 同模块同文去重 / 裁判分批带模块 ----------


def test_查重候选_同页面按低阈值_不同页面文字几乎一样才算_候选带模块():
    from app.tasks.points import module_page

    mid = "选择真实会员时仅返回真实会员和机器人记录"   # 与「选择真实会员时仅返回真实会员记录」相似度在 0.45–0.7 之间
    modules = assign_entities([
        {"module": "后台-日榜排名-字段说明", "points": ["商户名称取会员所属商户名称", "选择真实会员时仅返回真实会员记录"]},
        {"module": "后台-日榜排名-查询功能说明", "points": [mid]},
        {"module": "后台-月榜排名-字段说明", "points": ["商户名称取会员所属商户名称", mid]},
    ])
    found = {(p["a"], p["b"]): p for p in duplicate_candidates(modules)}
    # 同页面（日榜排名）不同区块：中等相似按 0.45 进候选，并带两边模块
    assert found[("TP002", "TP003")]["a_module"] == "后台-日榜排名-字段说明" and found[("TP002", "TP003")]["b_module"] == "后台-日榜排名-查询功能说明"
    # 不同页面：同文的「商户名称…」进（1.0 ≥ 0.7）；同样中等相似的那对不进
    assert found[("TP001", "TP004")]["b_module"] == "后台-月榜排名-字段说明"
    assert ("TP002", "TP005") not in found
    # 月榜页内两条同文（TP003 与 TP005 不同页面但同文）→ 进
    assert ("TP003", "TP005") in found
    assert module_page("后台-日榜排名-字段说明") == "后台-日榜排名" and module_page("活动运营后台-日榜统计") == "活动运营后台" and module_page("登录") == "登录"


def test_模块所属页面按父子关系定_需求前缀下的页面级模块不并成同一页():
    from app.tasks.points import module_pages

    names = ["后台-日榜排名", "后台-日榜排名-字段说明", "后台-月榜排名", "后台-月榜排名-总计",
             "后台-API接口-会员流水", "前端-PC-活动入口说明", "前端-PC-活动入口说明-报名规则说明", "登录-密码", "登录-验证码"]
    pages = module_pages(names)
    # 有子模块的自己就是页面：「后台-日榜排名」与「后台-月榜排名」是两个页面，不会都算成「后台」
    assert pages["后台-日榜排名"] == "后台-日榜排名" and pages["后台-月榜排名"] == "后台-月榜排名"
    assert pages["后台-日榜排名-字段说明"] == "后台-日榜排名" and pages["后台-月榜排名-总计"] == "后台-月榜排名"
    assert pages["前端-PC-活动入口说明"] == "前端-PC-活动入口说明" == pages["前端-PC-活动入口说明-报名规则说明"]
    # 没有父模块也没有子模块：按名字去掉最后一段
    assert pages["后台-API接口-会员流水"] == "后台-API接口" and pages["登录-密码"] == pages["登录-验证码"] == "登录"
    # 查重候选随之：日榜页与月榜页的页面级同文测试点按跨页面阈值（1.0 进）、中等相似不进
    modules = assign_entities([
        {"module": "后台-日榜排名", "points": ["总人数为当前查询结果按会员账号去重后的数量", "切换商户币种后总计金额按对应币种更新"]},
        {"module": "后台-日榜排名-字段说明", "points": ["会员昵称取会员当前昵称"]},
        {"module": "后台-月榜排名", "points": ["总人数为当前查询结果按会员账号去重后的数量", "切换商户币种后列表奖励金额按对应币种显示"]},
        {"module": "后台-月榜排名-字段说明", "points": ["会员昵称取会员当前昵称"]},
    ])
    found = {(p["a"], p["b"]) for p in duplicate_candidates(modules)}
    assert ("TP001", "TP004") in found and ("TP003", "TP006") in found
    assert ("TP002", "TP005") not in found


def test_拆解结果同模块同文去重_同名模块并一个_不同模块同文不动():
    from app.tasks.points import dedupe_module_points

    modules = [
        {"module": "日榜排名-字段说明", "points": [{"point": "会员昵称取会员当前昵称。", "dimension": "数据"}, {"point": "连赢次数取最高连赢次数", "dimension": "数据"}]},
        {"module": "日榜排名-字段说明", "points": [{"point": "会员昵称取会员当前昵称", "dimension": "数据"}, {"point": "积分取当日积分", "dimension": "数据"}]},
        {"module": "月榜排名-字段说明", "points": [{"point": "会员昵称取会员当前昵称。", "dimension": "数据"}]},
    ]
    assert dedupe_module_points(modules) == 1
    assert [m["module"] for m in modules] == ["日榜排名-字段说明", "月榜排名-字段说明"]
    assert [p["point"] for p in modules[0]["points"]] == ["会员昵称取会员当前昵称。", "连赢次数取最高连赢次数", "积分取当日积分"]
    assert len(modules[1]["points"]) == 1


async def test_重复复核分批_每批带模块_没判到的待复核_一批故障只影响该批():
    from app.agents import quality
    from app.agents.quality import run_dup_judge

    pairs = [{"a": f"TP{i:03d}", "a_point": f"规则 {i}", "a_module": "日榜排名-字段说明",
              "b": f"TP{i + 100:03d}", "b_point": f"规则 {i} 的另一种说法", "b_module": "月榜排名-字段说明",
              "similarity": 0.8, "reason": "文字高度相似"} for i in range(1, 6)]
    old = quality.DUP_JUDGE_BATCH
    quality.DUP_JUDGE_BATCH = 2
    try:
        r1 = json.dumps({"duplicates": [{"a": "TP001", "b": "TP101", "verdict": "不重复", "reason": "日榜与月榜两个对象"},
                                        {"a": "TP002", "b": "TP102", "verdict": "重复", "reason": "同一规则"}]}, ensure_ascii=False)
        r2 = "这不是 JSON"   # 第二批解析失败（_chat_json 重试一次仍失败）
        r3 = json.dumps({"duplicates": [{"a": "TP005", "b": "TP105", "verdict": "不重复", "reason": "对象不同"}]}, ensure_ascii=False)
        llm = StubLLM([r1, r2, r2, r3])
        out = await run_dup_judge(llm, "需求原文", pairs, None)
    finally:
        quality.DUP_JUDGE_BATCH = old
    assert len(llm.calls) == 4   # 3 批 + 第二批重试一次
    user = llm.calls[0]["messages"][-1]["content"]
    assert "日榜排名-字段说明" in user and "月榜排名-字段说明" in user and "TP003" not in user   # 每批只带本批的对、带模块
    by = {(p["a"], p["b"]): p for p in out}
    assert ("TP001", "TP101") not in by and ("TP005", "TP105") not in by          # 不重复的不再打扰人工
    assert by[("TP002", "TP102")]["verdict"] == "重复"
    assert by[("TP003", "TP103")]["verdict"] == "待复核" and "复核失败" in by[("TP003", "TP103")]["suggestion"]  # 故障批
    assert by[("TP004", "TP104")]["verdict"] == "待复核"


async def test_重复复核_同文却判不重复的留在列表标同文不同对象_文字不同的不重复才去掉():
    from app.agents.quality import run_dup_judge

    pairs = [
        {"a": "TP001", "a_point": "商户名称取会员所属商户名称。", "a_module": "后台-日榜排名-字段说明",
         "b": "TP201", "b_point": "商户名称取会员所属商户名称", "b_module": "后台-月榜排名-字段说明", "similarity": 1.0, "reason": "文字高度相似"},
        {"a": "TP002", "a_point": "跨度超过 90 天不允许查询", "a_module": "后台-日榜排名-查询功能说明",
         "b": "TP202", "b_point": "跨度超过 3 个月不允许查询", "b_module": "后台-月榜排名-查询功能说明", "similarity": 0.75, "reason": "文字高度相似"},
    ]
    llm = StubLLM([json.dumps({"duplicates": [
        {"a": "TP001", "b": "TP201", "verdict": "不重复", "reason": "日榜与月榜两个页面各验一次"},
        {"a": "TP002", "b": "TP202", "verdict": "不重复", "reason": "日榜按天、月榜按月，条件不同"},
    ]}, ensure_ascii=False)])
    out = await run_dup_judge(llm, "需求原文", pairs, None)
    assert [p["a"] for p in out] == ["TP001"]
    assert out[0]["verdict"] == "同文不同对象" and "各验一次" in out[0]["reason"] and "忽略" in out[0]["suggestion"]
    system = llm.calls[0]["messages"][0]["content"]
    assert "合写复述算重复" in system


# ---------- 盲区出处：模型给的 module / ref 优先，没有的按章节号在整理稿里反查 ----------


def _整理稿_for_bs():
    return "\n".join([
        "【需求 1/2：后台】", "# 「后台」需求整理稿", "", "## 3. 商户管理后台", "",
        "### 3.4 日榜排名 〔来源：x.zip › 商户管理后台 / 日榜排名〕", "", "#### 3.4.5 字段说明", "- 会员昵称", "#### 3.4.7 查询功能说明", "- 按天排重",
        "【需求 2/2：前端】", "# 「前端」需求整理稿", "", "## 3. PC", "", "### 3.4 PC-活动规则 〔来源：y.zip › PC / PC-活动规则〕", "", "#### 3.4.7 规则弹窗", "- 关闭",
    ])


def test_盲区出处_模型给的优先_没有的按章节号反查_多需求按模块前缀区分():
    from app.agents.graph import _blind_spot_refs, _blind_spots
    from app.tasks.blind_spots import blind_spot_entities, locate_blind_spot
    from app.tasks.store import TaskRecord

    data = {"modules": [], "blind_spots": [
        {"text": "排重键未说明", "module": "后台-日榜排名-查询功能说明", "ref": "后台 › 3.4.7 查询功能说明 › 按天排重"},
        "3.4.5 会员昵称取值时点未说明",
        {"description": "只有文本的对象形态"},
    ]}
    assert _blind_spots(data) == ["排重键未说明", "3.4.5 会员昵称取值时点未说明", "只有文本的对象形态"]
    assert _blind_spot_refs(data) == {"排重键未说明": {"module": "后台-日榜排名-查询功能说明", "ref": "后台 › 3.4.7 查询功能说明 › 按天排重"}}

    req = _整理稿_for_bs()
    modules = [{"module": "后台-日榜排名-字段说明", "points": []}, {"module": "后台-日榜排名-查询功能说明", "points": []},
               {"module": "前端-PC-活动规则", "points": []}]
    # 章节号 3.4.5 → 祖先链 + 名字含页面 / 区块标题的模块
    assert locate_blind_spot("3.4.5 会员昵称取值时点未说明", req, modules) == {
        "module": "后台-日榜排名-字段说明", "ref": "后台 › 3 商户管理后台 › 3.4 日榜排名 › 3.4.5 字段说明"}
    # 两份整理稿都有 3.4.7：默认取第一份；给了模块前缀「前端-」则取前端那份
    assert locate_blind_spot("3.4.7 排重键未说明", req, modules)["ref"].startswith("后台 › ")
    assert locate_blind_spot("3.4.7 弹窗关闭后状态未说明", req, modules, hint_module="前端-PC-活动规则")["ref"] == "前端 › 3 PC › 3.4 PC-活动规则 › 3.4.7 规则弹窗"
    assert locate_blind_spot("没有章节号的盲区", req, modules) == {}

    rec = TaskRecord(task_id="t1", context={"requirement": req}, analysis={
        "test_points": modules, "blind_spots": ["排重键未说明", "3.4.5 会员昵称取值时点未说明", "没有章节号的盲区"],
        "blind_spot_refs": _blind_spot_refs(data)})
    ents = {e["text"]: e for e in blind_spot_entities(rec)}
    assert ents["排重键未说明"]["module"] == "后台-日榜排名-查询功能说明" and ents["排重键未说明"]["ref"].endswith("按天排重")
    assert ents["3.4.5 会员昵称取值时点未说明"]["ref"] == "后台 › 3 商户管理后台 › 3.4 日榜排名 › 3.4.5 字段说明"
    assert "ref" not in ents["没有章节号的盲区"] and "module" not in ents["没有章节号的盲区"]


def _整理稿_for_gap(区块字数=900):
    big = "- 规则一条，带数值 100 与条件。\n" * (区块字数 // 18 + 1)
    return "\n".join([
        "# 「后台」需求整理稿", "", "## 1. 需求说明", "", "### 1.1 创建活动", big,
        "## 2. 活动运营后台", "", "### 2.1 活动列表", "", "#### 2.1.1 基本配置", big, "#### 2.1.2 数据配置", big,
        "### 2.2 派奖查询", "", "#### 2.2.1 派奖查询", big,
    ])


async def test_查漏按章节分批_各批只带本批章节的测试点_矩阵合并_一批故障只丢该批(monkeypatch):
    """线上 7.6 万字需求 + 1255 条测试点一次送查漏（10.6 万 token），模型 9 秒回「全已覆盖、新增 0 条」，整轮等于没跑。"""
    import app.agents.quality as Q
    from app.agents.outline import requirement_chunks

    monkeypatch.setattr(Q, "GAP_BATCH_CHARS", 1500)
    req = _整理稿_for_gap()
    n = len(requirement_chunks(req, 1500)[0])
    assert n >= 3
    modules = [
        {"module": "需求说明-创建活动", "points": [{"tp_id": "TP001", "point": "活动名称必填", "dimension": "输入校验", "ref": "1.1 创建活动 › 名称"}]},
        {"module": "活动列表-基本配置", "points": [{"tp_id": "TP002", "point": "奖池比例 75%", "dimension": "数据", "ref": "2.1.1 基本配置 › 比例"}]},
        {"module": "活动运营后台-派奖查询", "points": [{"tp_id": "TP003", "point": "待派可查", "dimension": "正常流程", "ref": "2.2.1 派奖查询 › 状态"}]},
        {"module": "模型自拟的名字", "points": [{"tp_id": "TP004", "point": "按 ref 的章节号归批", "dimension": "数据", "ref": "2.1.2 数据配置 › 一条"}]},
        {"module": "哪都对不上", "points": [{"tp_id": "TP005", "point": "每批都带", "dimension": "数据", "ref": "无"}]},
    ]
    batches = Q.gap_batches(req, modules)
    assert len(batches) == n
    where = {p["tp_id"]: [i for i, (_, ms) in enumerate(batches) if any(pp["tp_id"] == p["tp_id"] for m in ms for pp in m["points"])]
             for m in modules for p in m["points"]}
    chunk_of = lambda s: [i for i, (t, _) in enumerate(batches) if s in t]  # noqa: E731
    assert where["TP001"] == chunk_of("### 1.1 创建活动") and where["TP002"] == chunk_of("#### 2.1.1 基本配置")
    assert where["TP003"] == chunk_of("#### 2.2.1 派奖查询") and where["TP004"] == chunk_of("#### 2.1.2 数据配置")
    assert where["TP005"] == list(range(n))   # 模块名与 ref 都对不上：每批都带

    ok = lambda cov, adds: json.dumps({"coverage": cov, "additions": adds}, ensure_ascii=False)  # noqa: E731
    full = {d: "已覆盖" for d in Q.DIMENSIONS}
    replies = [ok({**full, "输入校验": "未覆盖", "网络": "不适用"}, [{"module": "需求说明-创建活动", "point": "名称超长不可提交", "dimension": "输入校验", "ref": "1.1 创建活动 › 名称"}]),
               "坏掉的 JSON", "还是坏的",   # 第二批两次都解析失败 → 该批丢弃
               ok({**full, "网络": "不适用"}, [{"module": "活动运营后台-派奖查询", "point": "驳回状态可查", "dimension": "正常流程", "ref": "2.2.1 派奖查询 › 状态"}])]
    replies += [ok({**full, "网络": "不适用"}, [])] * (n - 3)
    llm = StubLLM(replies)
    gap = await Q.run_gap_check(llm, req, modules, None)
    assert gap["batches"] == n and len(llm.calls) == n + 1
    # 第 1 批判「输入校验」未覆盖且补了 1 条 → 已覆盖并注明；「正常流程」各批都已覆盖又补了 1 条 → 只注明补充
    assert gap["coverage"]["输入校验"] == "已覆盖" and gap["coverage"]["正常流程"] == "已覆盖" and gap["coverage"]["网络"] == "不适用"
    assert gap["coverage_notes"]["输入校验"] == f"1/{n - 1} 批判未覆盖，查漏补充 1 条" and gap["coverage_notes"]["正常流程"] == "查漏补充 1 条"   # 故障的那批不算
    assert [a["point"] for a in gap["additions"]] == ["名称超长不可提交", "驳回状态可查"]
    first = llm.calls[0]["messages"][-1]["content"]
    assert "第 1/" in first and "活动名称必填" in first and "奖池比例 75%" not in first and "每批都带" in first
    # 全部对不上（需求不是整理稿、模块名模型自拟）→ 不分批，整篇一次
    plain = "登录需求：\n" + "账号密码登录，连续错误 5 次锁定。\n" * 300
    assert Q.gap_batches(plain, [{"module": "登录", "points": [{"tp_id": "TP001", "point": "正常登录"}]}]) == [(plain, [{"module": "登录", "points": [{"tp_id": "TP001", "point": "正常登录"}]}])]
    assert Q.merge_coverage([{"网络": "不适用"}, {"网络": "不适用"}])["网络"] == "不适用"
    assert Q.merge_coverage([{"网络": "不适用"}, {"网络": "待确认"}])["网络"] == "待确认"


# ---- 经验延伸：测试点页手动再跑一轮 / 拆解时自动跑 ----


async def test_points_extend_手动经验延伸_只新增标来源与依据_确认后依据进生成_导出带依据列(client, tmp_path):
    from openpyxl import load_workbook

    from tests.test_agents import EXTEND_REPLY

    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    app.state.llm = StubLLM([EXTEND_REPLY])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/extend")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 明文 2 条 + 查漏 1 条 = 3 条已有 → 上限 max(3, 1) = 3；复述 / 没依据 / 模块对不上的跳过
    assert [p["source"] for p in body["added"]] == ["derived"] * 3
    assert all(p["basis"] and p["status"] == "pending" and p["tp_id"].startswith("TP") for p in body["added"])
    reasons = "｜".join(s["reason"] for s in body["skipped"])
    assert "没有写为什么要测" in reasons and "模块不在已有测试点里" in reasons and "超出延伸上限" in reasons
    added_ids = [p["tp_id"] for p in body["added"]]
    # 任务详情里带 basis，前端据此显示「延伸」与依据
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    pts = {p["tp_id"]: p for m in t["analysis"]["test_points"] for p in m["points"]}
    assert pts[added_ids[0]]["source"] == "derived" and pts[added_ids[0]]["basis"].startswith("弱网")
    # 导出：来源列「经验延伸」，末列延伸依据
    r = await client.get(f"/api/v1/tasks/{task_id}/points/export")
    f = tmp_path / "pts.xlsx"
    f.write_bytes(r.content)
    rows = [[str(c) if c is not None else "" for c in row] for row in load_workbook(str(f)).active.iter_rows(values_only=True)]
    assert rows[0][-1] == "延伸依据"
    by_id = {row[0]: row for row in rows[1:]}
    assert by_id[added_ids[0]][6] == "经验延伸" and by_id[added_ids[0]][-1].startswith("弱网")
    assert by_id["TP001"][-1] == ""
    # 通过一条明文 + 一条延伸后确认生成：延伸点连依据一起进生成 Prompt
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [
        {"tp_id": "TP001", "action": "approve"}, {"tp_id": added_ids[0], "action": "approve"}]})
    app.state.llm = StubLLM([generator_reply(make_case()), review_reply(True)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/confirm", json={})
    assert resp.status_code == 200, resp.text
    gen_prompt = app.state.llm.calls[0]["messages"][1]["content"]
    assert "登录请求发出后断网再恢复" in gen_prompt and "弱网下请求重发导致重复登录是常见缺陷" in gen_prompt


async def test_拆解时自动经验延伸_开关打开时拆完明文紧接着延伸再查漏(client, monkeypatch):
    from app.config import get_settings
    from tests.test_agents import EXTEND_REPLY

    monkeypatch.setattr(get_settings(), "point_extension", True)
    app.state.llm = StubLLM([ANALYST_REPLY_V2, EXTEND_REPLY, GAP_REPLY])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    points = resp.json()["test_points"][0]["points"]
    srcs = [p["source"] for p in points]
    assert srcs == ["ai", "ai", "derived", "derived", "derived", "gap"]   # 明文 → 延伸（上限 3）→ 查漏新增
    assert all(p["basis"] for p in points if p["source"] == "derived") and len({p["tp_id"] for p in points}) == 6
    ext_user = app.state.llm.calls[1]["messages"][-1]["content"]
    assert "正确账号密码登录成功" in ext_user   # 延伸看到了全部明文点


# ---- 学习规则按项目划分 ----


def test_rule_store_候选按项目去重_同内容不同项目各自成候选_全局规则挡住所有项目(tmp_path):
    from app.learning.store import RuleStore

    store = RuleStore(tmp_path / "rules.json")
    cand = [{"content": "主流程用例统一 P0", "evidence": "改了 3 次", "occurrences": 3, "scope_hint": "project"}]
    assert len(store.add_candidates(cand, project="德州")) == 1
    assert len(store.add_candidates(cand, project="百家乐")) == 1       # 另一个项目的同一习惯各自成候选
    assert len(store.add_candidates(cand, project="德州")) == 0         # 同项目重复只更新次数
    assert [r.project for r in store.list("candidate", "德州")] == ["德州"]   # 按项目看只见自己的
    team = store.add_candidates([{"content": "步骤不超过 5 步", "scope_hint": "team"}], project="德州")[0]
    store.confirm(team.rule_id, "team")
    assert store.add_candidates([{"content": "步骤不超过 5 步"}], project="百家乐") == []   # 已有全局规则，别的项目不再成候选
    assert [r.content for r in store.list(None, "百家乐")] == ["步骤不超过 5 步", "主流程用例统一 P0"][::-1] or \
        {r.content for r in store.list(None, "百家乐")} == {"步骤不超过 5 步", "主流程用例统一 P0"}
    assert store.delete_project("德州") == 1 and store.get(team.rule_id) is not None   # 删项目只删项目级，全局留着


async def test_learning_analyze_不选项目时按项目分别分析_候选归各自项目_列表与报表按项目(client):
    async def _task_with_edit(project: str, title: str):
        app.state.llm = StubLLM([__import__("tests.stubs", fromlist=["ANALYST_REPLY"]).ANALYST_REPLY,
                                 generator_reply(make_case(title=title)), review_reply(True)])
        tid = (await client.post("/api/v1/tasks", data={"text": "登录需求", "project": project})).json()["task_id"]
        await client.post(f"/api/v1/tasks/{tid}/review", json={"items": [
            {"case_id": "TC-登录-001", "action": "modify", "feedback": f"{project} 的改法",
             "case": make_case(title=title + "（改）", steps=[{"action": "登录", "expected": "进入首页"}])}]})
        return tid

    await _task_with_edit("德州", "德州登录")
    await _task_with_edit("百家乐", "百家乐登录")
    reply = lambda content: json.dumps({"candidates": [{"content": content, "evidence": "改 2 次", "occurrences": 2,
                                                         "confidence": "中", "scope_hint": "project"}]}, ensure_ascii=False)
    # 两个项目各调一次（并行）
    app.state.llm = StubLLM([reply("第一批：步骤合成一步"), reply("第二批：步骤合成一步")])
    resp = await client.post("/api/v1/learning/analyze", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert sorted((g["project"], g["added"]) for g in body["by_project"]) == [("德州", 1), ("百家乐", 1)]
    assert {c["project"] for c in body["candidates"]} == {"德州", "百家乐"}
    heads = [c["messages"][1]["content"][:40] for c in app.state.llm.calls]
    assert any("项目「百家乐」" in h for h in heads) and any("项目「德州」" in h for h in heads)
    for c in app.state.llm.calls:   # 每批只含本项目的留痕
        user = c["messages"][1]["content"]
        assert not ("德州登录" in user and "百家乐登录" in user)
    # 列表按项目过滤：只见本项目候选
    rules = (await client.get("/api/v1/learning/rules", params={"project": "德州"})).json()["rules"]
    assert [r["project"] for r in rules] == ["德州"]
    # 选了项目只分析该项目
    app.state.llm = StubLLM([reply("德州：标题去掉「验证」")])
    body = (await client.post("/api/v1/learning/analyze", json={"project": "德州"})).json()
    assert [(g["project"], g["added"]) for g in body["by_project"]] == [("德州", 1)]
    assert "百家乐登录" not in app.state.llm.calls[0]["messages"][1]["content"]
    # 报表的规则计数按项目
    rep = (await client.get("/api/v1/reports/summary", params={"project": "德州"})).json()
    assert rep["rules"]["candidates"] == 2
    rep_all = (await client.get("/api/v1/reports/summary")).json()
    assert rep_all["rules"]["candidates"] == 3


# ---- 线上 670484f8579b 复盘：矩阵把补之前的「未覆盖」当结论、查漏新增落到裸名模块 ----


def test_查漏矩阵把补上的算进去_补了就是已覆盖并注明几批未覆盖补了几条_没补的仍未覆盖():
    from app.agents.quality import apply_additions_to_coverage, merge_coverage

    parts = [{"正常流程": "未覆盖", "权限": "未覆盖", "数据": "已覆盖"},
             {"正常流程": "已覆盖", "权限": "未覆盖", "数据": "已覆盖"},
             {"正常流程": "已覆盖", "权限": "不适用", "数据": "未覆盖"}]
    merged = merge_coverage(parts)
    assert merged["正常流程"] == merged["权限"] == merged["数据"] == "未覆盖"     # 任一批未覆盖即未覆盖：补之前的状态
    adds = [{"dimension": "正常流程"}, {"dimension": "正常流程"}, {"dimension": "数据"}]
    cov, notes = apply_additions_to_coverage(merged, adds, parts)
    assert cov["正常流程"] == "已覆盖" and notes["正常流程"] == "1/3 批判未覆盖，查漏补充 2 条"
    assert cov["数据"] == "已覆盖" and notes["数据"] == "1/3 批判未覆盖，查漏补充 1 条"
    assert cov["权限"] == "未覆盖" and notes["权限"] == "2/3 批判未覆盖"          # 补了 0 条才留未覆盖
    assert cov["网络"] == "待确认" and "网络" not in notes


def test_AI新增测试点模块归到已有模块_裸名与前缀名不再分成两个模块_人工填什么是什么():
    from app.tasks.points import add_points, resolve_module

    mods = assign_entities([{"module": "商户管理后台-新版操作记录-调整说明", "points": ["字段 A"]},
                            {"module": "商户管理后台-报名记录", "points": ["字段 B"]}])
    assert resolve_module("新版操作记录", mods) == "商户管理后台-新版操作记录-调整说明"      # 互相包含取最短
    assert resolve_module("商户管理后台-报名记录-通用功能", mods) == "商户管理后台-报名记录"
    assert resolve_module("活动列表", mods) == "活动列表"                                   # 对不上的按原名
    added = add_points(mods, [{"module": "新版操作记录", "point": "撤销报名后记一条操作记录"}], source="gap")
    assert added[0]["module"] == "商户管理后台-新版操作记录-调整说明" and len(mods) == 2
    add_points(mods, [{"module": "新版操作记录", "point": "人工填的点"}], source="manual", skip_similar=False)
    assert [m["module"] for m in mods][-1] == "新版操作记录"                                  # 人工新增不归位


# ---- P0 三件：AI 补充完整版 / 测试点独立评审 / 用例语义查重 ----


async def test_AI补充完整版_Prompt带颗粒度与ref规则_没ref的reason作依据(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    app.state.llm = StubLLM([json.dumps({"additions": [
        {"module": "登录", "point": "弱网下点击登录 10 秒无响应提示网络超时并可重试", "dimension": "网络", "ref": "", "reason": "需求未写，按常见缺陷补"},
        {"module": "登录", "point": "锁定 30 分钟后自动解锁可再次登录", "dimension": "状态转换", "ref": "登录 › 连续错误5次锁定", "reason": "需求明文"},
    ]}, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/add", json={"instruction": "补网络与解锁场景"})
    assert resp.status_code == 200, resp.text
    added = resp.json()["added"]
    assert [p["source"] for p in added] == ["supplement"] * 2
    assert added[0]["basis"] == "需求未写，按常见缺陷补" and "ref" not in added[0]        # 没 ref 的 reason 作依据
    assert added[1]["ref"] == "登录 › 连续错误5次锁定" and "basis" not in added[1]      # 有 ref 的不带
    system = app.state.llm.calls[0]["messages"][0]["content"]
    assert "宁少勿错" in system and "ref 写「页面或章节 › 需求点」" in system and "dimension 取值仅限" in system


REVIEW_REPLY = json.dumps({"issues": [
    {"tp_id": "TP001", "verdict": "合写", "fix": "①账号正确密码正确登录成功；②记住登录态", "note": "", "quote": ""},
    {"tp_id": "TP002", "verdict": "数值改写", "fix": "连续错误 5 次锁定", "note": "测试点写成 3 次", "quote": "连续错误5次锁定"},
    {"tp_id": "TP003", "verdict": "超出需求", "fix": "", "note": "原文没有密码为空的规则", "quote": "原文里根本没有这句话也对不上"},
    {"tp_id": "TP999", "verdict": "合写", "fix": "x", "note": "", "quote": ""},
    {"tp_id": "TP002", "verdict": "维度不符", "fix": "异常流程", "note": "", "quote": ""},
    {"tp_id": "TP001", "verdict": "瞎编的类型", "fix": "", "note": "", "quote": ""},
]}, ensure_ascii=False)


async def test_测试点独立评审_只收批内编号与七类判定_引文核验_标到条目_人处理后撤掉(client):
    data = await _create_confirm_task(client)       # TP001 / TP002 拆解 + TP003 查漏
    task_id = data["task_id"]
    app.state.llm = StubLLM([REVIEW_REPLY])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/ai-review")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reviewed"] == 3 and body["batches"] == 1 and body["marked"] == 3
    # TP999 不在批内丢掉；TP002 第二条意见丢掉（一条点只留一个）；瞎编的 verdict 丢掉
    issues = {i["tp_id"]: i for i in body["issues"]}
    assert set(issues) == {"TP001", "TP002", "TP003"}
    assert issues["TP002"]["verdict"] == "数值改写" and not issues["TP002"].get("unverified")   # 引文在原文里
    assert issues["TP003"]["unverified"] is True                                                 # 引文对不上原文
    user = app.state.llm.calls[0]["messages"][1]["content"]
    assert "待评审的测试点" in user and "需求原文" in user and "宁少勿错" in app.state.llm.calls[0]["messages"][0]["content"]
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    pts = {p["tp_id"]: p for m in t["analysis"]["test_points"] for p in m["points"]}
    assert pts["TP001"]["ai_review"]["verdict"] == "合写" and pts["TP001"]["ai_review"]["fix"].startswith("①")
    assert pts["TP001"]["point"] == "正确账号密码登录成功"            # 意见不改动测试点
    assert t["point_review"]["issues"] == 3 and t["point_review"]["reviewed"] == 3
    # 人通过 / 修改后意见撤掉
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [
        {"tp_id": "TP001", "action": "approve"},
        {"tp_id": "TP002", "action": "modify", "point": "连续错误 5 次锁定账号", "base_version": 1}]})
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    pts = {p["tp_id"]: p for m in t["analysis"]["test_points"] for p in m["points"]}
    assert "ai_review" not in pts["TP001"] and "ai_review" not in pts["TP002"] and pts["TP003"]["ai_review"]["verdict"] == "超出需求"
    # 再评一次：已通过的不送评，这次没意见的点清掉上次的
    app.state.llm = StubLLM([json.dumps({"issues": []})])
    body = (await client.post(f"/api/v1/tasks/{task_id}/points/ai-review")).json()
    assert body["reviewed"] == 2 and body["marked"] == 0
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert not any(p.get("ai_review") for m in t["analysis"]["test_points"] for p in m["points"])


async def test_拆解时自动独立评审_开关打开时查漏查重之后跑_故障只跳过(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "point_review", True)
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY, REVIEW_REPLY])   # 两条点无查重候选 → 不调裁判
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    points = resp.json()["test_points"][0]["points"]
    assert [bool(p.get("ai_review")) for p in points] == [True, True, True]
    assert len(app.state.llm.calls) == 3
    # 评审故障：拆解照常、没有意见
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"})
    assert resp.status_code == 200 and not any(p.get("ai_review") for p in resp.json()["test_points"][0]["points"])


async def test_用例语义查重_文字候选交裁判_重复可合并进列表_不重复不进_没判到待复核_删一条自动处置_忽略重开(client):
    c1 = make_case("TC-登录-001", title="密码为空点击登录被拦截", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码"}])
    c2 = make_case("TC-登录-002", title="密码为空提交登录提示", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码，停留本页"}])
    c3 = make_case("TC-登录-003", title="密码为空点击登录被拦截（移动端）", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码"}])
    c4 = make_case("TC-登录-004", title="密码为空点击登录被拦住", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码"}])
    task_id = await _create_completed_task(client, c1, c2, c3, c4)
    cands = {(x["a"], x["b"]) for x in case_duplicate_candidates([c1, c2, c3, c4])}
    assert ("TC-登录-001", "TC-登录-002") in cands and ("TC-登录-003", "TC-登录-004") in cands and len(cands) >= 4
    pending = next(pr for pr in sorted(cands) if pr not in {("TC-登录-001", "TC-登录-002"), ("TC-登录-003", "TC-登录-004")})
    verdicts = {("TC-登录-001", "TC-登录-002"): ("可合并", "预期多一项停留本页", "b", "密码为空点击登录被拦截并停留本页"),
                ("TC-登录-003", "TC-登录-004"): ("重复", "同一条", "a", "")}
    judge = json.dumps({"duplicates": [
        {"a": a, "b": b, "verdict": v[0], "reason": v[1], "keep": v[2], "merged_title": v[3]}
        for (a, b) in sorted(cands) if (a, b) != pending
        for v in [verdicts.get((a, b), ("不重复", "不同端 / 不同对象", "", ""))]
    ]}, ensure_ascii=False)   # pending 这一对没判 → 待复核
    app.state.llm = StubLLM([judge])
    resp = await client.post(f"/api/v1/tasks/{task_id}/cases/dup-check")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["candidates"] == len(cands)
    by = {(d["a"], d["b"]): d for d in body["duplicates"]}
    assert by[("TC-登录-001", "TC-登录-002")]["verdict"] == "可合并" and by[("TC-登录-001", "TC-登录-002")]["merged_title"].endswith("停留本页")
    assert by[("TC-登录-003", "TC-登录-004")]["verdict"] == "重复" and by[("TC-登录-003", "TC-登录-004")]["keep"] == "a"
    assert by[pending]["verdict"] == "待复核"
    assert len(by) == 3                                                                 # 不重复的不进列表
    user = app.state.llm.calls[0]["messages"][1]["content"]
    assert "a_case" in user and "停留本页" in user                                    # 带步骤与预期
    pairs = {p["key"]: p for p in body["case_dup_pairs"]}
    assert all(p["status"] == "open" for p in pairs.values()) and len(pairs) == 3
    # 忽略 / 重开
    key = next(k for k, p in pairs.items() if p["verdict"] == "待复核")
    r = (await client.post(f"/api/v1/tasks/{task_id}/cases/dup-pairs/{key}", json={"action": "ignore", "note": "人看过"})).json()
    assert r["dup_pair"]["status"] == "ignored" and r["dup_pair"]["note"] == "人看过"
    r = (await client.post(f"/api/v1/tasks/{task_id}/cases/dup-pairs/{key}", json={"action": "reopen"})).json()
    assert r["dup_pair"]["status"] == "open"
    assert (await client.post(f"/api/v1/tasks/{task_id}/cases/dup-pairs/no-such", json={"action": "ignore"})).status_code == 404
    # 删掉重复对里的一条 → 该组自动已处置。删的是第一条：删除后模块内重排编号，原 002 顶上成 001、003 成 002、004 成 003，
    # 配对身份认 uid 不认编号——之前按编号判存活，被删那条的编号被下一条顶上，这组永远「待处置」、再点删除删的是别的用例
    uid = {c["case_id"]: c["uid"] for c in (await client.get(f"/api/v1/tasks/{task_id}")).json()["result"]["cases"]}
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "delete"}]})
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert [c["case_id"] for c in t["result"]["cases"]] == ["TC-登录-001", "TC-登录-002", "TC-登录-003"]   # 重排了
    ent = {frozenset((p["a_uid"], p["b_uid"])): p for p in t["case_dup_pairs"]}
    p12, p34 = ent[frozenset((uid["TC-登录-001"], uid["TC-登录-002"]))], ent[frozenset((uid["TC-登录-003"], uid["TC-登录-004"]))]
    assert p12["status"] == "resolved" and p12["deleted"] == ["TC-登录-001"] and p12["b"] == "TC-登录-001"   # 被删的留旧编号，活着的换成当前编号
    assert p34["status"] == "open" and (p34["a"], p34["b"]) == ("TC-登录-002", "TC-登录-003")                 # 显示的是重排后的编号
    assert p34["key"] == "|".join(sorted((uid["TC-登录-003"], uid["TC-登录-004"])))
    # 忽略 / 重开用 uid 键留痕，再删活着那组里显示的编号 → 该组已处置
    r = (await client.post(f"/api/v1/tasks/{task_id}/cases/dup-pairs/{p34['key']}", json={"action": "ignore"})).json()
    assert r["dup_pair"]["status"] == "ignored"
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": p34["b"], "action": "delete"}]})
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert all(p["status"] == "resolved" for p in t["case_dup_pairs"] if frozenset((p["a_uid"], p["b_uid"])) in (frozenset((uid["TC-登录-001"], uid["TC-登录-002"])), frozenset((uid["TC-登录-003"], uid["TC-登录-004"]))))


# ---- 模块级组合延伸：单条规则叠在一起的交叉场景，每模块一次调用 ----


COMBINE_REPLY = json.dumps({"combinations": [
    {"point": "连续错误 4 次后输入正确密码登录成功且错误计数清零", "dimension": "状态转换", "ref": "登录 › 锁定",
     "basis": "锁定计数与成功登录的交叉：计数不清零会误锁", "from": ["TP001", "TP002"]},
    {"point": "密码为空连续提交 5 次不计入锁定次数", "dimension": "输入校验", "ref": "登录 › 锁定",
     "basis": "空值拦截在前，不应触发锁定计数", "from": ["TP002", "TP003"]},
    {"point": "只涉及一条的单点场景", "dimension": "数据", "basis": "x", "from": ["TP001"]},
    {"point": "没依据的组合场景", "dimension": "数据", "from": ["TP001", "TP002"]},
    {"point": "正确账号密码登录成功", "dimension": "正常流程", "basis": "复述已有点", "from": ["TP001", "TP002"]},
    {"point": "编号不在本模块的组合", "dimension": "数据", "basis": "y", "from": ["TP001", "TP099"]},
]}, ensure_ascii=False)


async def test_points_combine_模块级组合延伸_只认本模块且至少两条来源_标来源依据与来源编号_按模块筛选_导出脑图(client, tmp_path):
    import zipfile

    from openpyxl import load_workbook

    data = await _create_confirm_task(client)
    task_id = data["task_id"]
    app.state.llm = StubLLM([COMBINE_REPLY])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/combine", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["modules"] == 1 and body["failed"] == 0
    assert [p["source"] for p in body["added"]] == ["combined", "combined"]
    assert body["added"][0]["combo_from"] == ["TP001", "TP002"] and body["added"][0]["basis"].startswith("锁定计数")
    assert body["added"][1]["combo_from"] == ["TP002", "TP003"] and all(p["status"] == "pending" for p in body["added"])
    reasons = "｜".join(s["reason"] for s in body["skipped"])
    assert "来源编号不足两条" in reasons and "没有写为什么要测" in reasons and "高度相似" in reasons and len(body["skipped"]) == 4
    user = app.state.llm.calls[0]["messages"][-1]["content"]
    assert "模块「登录」" in user and "TP003" in user and "密码为空点击登录被拦截" in user   # 查漏新增的点也在组合材料里
    # 只跑指定模块：对不上的模块名 → 不调模型、新增 0
    app.state.llm = StubLLM([])
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/combine", json={"modules": ["不存在的模块"]})).json()
    assert r["modules"] == 0 and r["added"] == [] and app.state.llm.calls == []
    # 任务详情带来源编号与摘要
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    pts = {p["tp_id"]: p for m in t["analysis"]["test_points"] for p in m["points"]}
    new_id = body["added"][0]["tp_id"]
    assert pts[new_id]["source"] == "combined" and pts[new_id]["combo_from"] == ["TP001", "TP002"]
    assert t["point_combine"]["added"] == 2 and t["point_combine"]["modules"] == 1
    # 导出 xlsx 来源列「组合延伸」；导出 xmind 与页面脑图同结构：需求 → 模块 → 测试点 → 依据节点
    r = await client.get(f"/api/v1/tasks/{task_id}/points/export")
    f = tmp_path / "pts.xlsx"; f.write_bytes(r.content)
    rows = {str(row[0]): row for row in load_workbook(str(f)).active.iter_rows(values_only=True)}
    assert rows[new_id][6] == "组合延伸" and rows[new_id][-1].startswith("锁定计数")
    r = await client.get(f"/api/v1/tasks/{task_id}/points/export", params={"fmt": "xmind"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.xmind")
    f = tmp_path / "pts.xmind"; f.write_bytes(r.content)
    with zipfile.ZipFile(f) as zf:
        sheet = json.loads(zf.read("content.json"))[0]
    root = sheet["rootTopic"]
    mods = root["children"]["attached"]
    assert len(mods) == 1 and mods[0]["title"].startswith("登录（5）")
    points = mods[0]["children"]["attached"]
    assert [p["title"].split(" ")[0] for p in points] == ["TP001", "TP002", "TP003", new_id, body["added"][1]["tp_id"]]
    combo = next(p for p in points if p["title"].startswith(new_id))
    assert "状态转换" in combo["labels"] and "组合延伸" in combo["labels"] and "待审核" in combo["labels"]
    kids = [c["title"] for c in combo["children"]["attached"]]
    assert any(k.startswith("组合依据：锁定计数") and "TP001、TP002" in k for k in kids) and any(k.startswith("需求来源：登录 › 锁定") for k in kids)
    assert "组合依据" in combo["notes"]["plain"]["content"]
    # 只导已通过的：一条都没通过 → 空脑图只有根
    r = await client.get(f"/api/v1/tasks/{task_id}/points/export", params={"fmt": "xmind", "scope": "approved"})
    f.write_bytes(r.content)
    with zipfile.ZipFile(f) as zf:
        assert "children" not in json.loads(zf.read("content.json"))[0]["rootTopic"]
    assert (await client.get(f"/api/v1/tasks/{task_id}/points/export", params={"fmt": "pdf"})).status_code == 400


async def test_拆解时自动组合延伸_查漏之后查重之前_开关打开时跑_故障只跳过(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "point_combine", True)
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY, COMBINE_REPLY])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    points = resp.json()["test_points"][0]["points"]
    assert [p["source"] for p in points] == ["ai", "ai", "gap", "combined", "combined"]   # 明文 → 查漏新增 → 组合（看到了查漏点）
    assert all(p["basis"] and len(p["combo_from"]) == 2 for p in points if p["source"] == "combined")
    assert len({p["tp_id"] for p in points}) == 5
    # 组合这一步故障：只丢组合，拆解与查漏结果照常
    app.state.llm = StubLLM([ANALYST_REPLY_V2, GAP_REPLY, "不是 JSON", "还不是 JSON"])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求：账号密码登录，连续错误5次锁定", "confirm_points": "true"})
    assert resp.status_code == 200, resp.text
    assert [p["source"] for p in resp.json()["test_points"][0]["points"]] == ["ai", "ai", "gap"]


def test_用例查重长度预筛_结果与暴力比对一致():
    import random
    from app.tasks.points import _bigrams, _jaccard

    random.seed(7)
    words = ["登录", "密码", "账号", "提交", "提示", "错误", "锁定", "页面", "跳转", "排行", "奖励", "领取", "会员", "订单"]
    cases = [make_case(f"TC-登录-{i:03d}", uid=f"u{i}", title=" ".join(random.choices(words, k=random.randint(2, 6))),
                       precondition=" ".join(random.choices(words, k=3)),
                       steps=[{"action": " ".join(random.choices(words, k=4)), "expected": " ".join(random.choices(words, k=3))}])
             for i in range(120)]
    cases.append(make_case("TC-登录-900", uid="u900", **{k: cases[3][k] for k in ("title", "precondition", "steps")}))   # 完全相同
    cases.append(make_case("TC-登录-901", uid="u901", title=cases[5]["title"] + " 移动端", precondition=cases[5]["precondition"], steps=cases[5]["steps"]))

    def _text(c):
        return f"{c['title']} {c['precondition']} " + " ".join(f"{s['action']} {s['expected']}" for s in c["steps"])
    brute = set()
    for i in range(len(cases)):
        for j in range(i + 1, len(cases)):
            if _jaccard(_bigrams(_text(cases[i])), _bigrams(_text(cases[j]))) >= 0.6:
                brute.add((cases[i]["case_id"], cases[j]["case_id"]))
    got = case_duplicate_candidates(cases)
    assert {(p["a"], p["b"]) for p in got} == brute and brute
    assert all(p["a_uid"] and p["b_uid"] for p in got)                 # 带 uid
    assert [p["similarity"] for p in got] == sorted((p["similarity"] for p in got), reverse=True)


async def test_评审删除不重算查重_只过滤_旧报告补uid后删一条立即处置(client, monkeypatch):
    import app.api.routes as routes
    from app.tasks import points as points_mod

    c1 = make_case("TC-登录-001", title="密码为空点击登录被拦截", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码"}])
    c2 = make_case("TC-登录-002", title="密码为空点击登录被拦住", steps=[{"action": "密码留空点击登录", "expected": "提示请输入密码"}])
    c3 = make_case("TC-登录-003", title="验证码错误登录失败", steps=[{"action": "输入错误验证码", "expected": "提示验证码错误"}])
    task_id = await _create_completed_task(client, c1, c2, c3)
    calls = []
    real = points_mod.case_duplicate_candidates

    def _counted(cases, threshold=0.6):
        calls.append(len(cases))
        return real(cases, threshold)
    monkeypatch.setattr(points_mod, "case_duplicate_candidates", _counted)
    store = app.state.tasks
    rec = store.get(task_id)
    assert rec.quality_cache and rec.quality_cache["dup_pairs"] and len(rec.quality_cache["case_sigs"]) == 3
    uid = {c["case_id"]: c["uid"] for c in rec.result["cases"]}
    # 模拟改前的旧查重报告：只按编号记录、没有 uid
    rec.dup_report = {"points": [], "resolved": [], "cases": [{"a": "TC-登录-001", "a_title": c1["title"], "b": "TC-登录-002",
                                                                 "b_title": c2["title"], "similarity": 0.9, "verdict": "重复"}]}
    store.save(rec)
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert "quality_cache" not in t                                                            # 缓存不进接口
    assert t["case_dup_pairs"][0]["status"] == "open" and t["case_dup_pairs"][0]["a_uid"] == uid["TC-登录-001"]   # 显示时临时补 uid
    # 删第一条（触发重排：002 → 001）：查重不重算，只从缓存里过滤；旧报告删前补了 uid，这组立即已处置
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "delete"}]})
    assert calls == []
    t = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert [c["case_id"] for c in t["result"]["cases"]] == ["TC-登录-001", "TC-登录-002"]
    assert t["quality"]["疑似重复用例对"] == [] and t["quality"]["重复风险"] == "低"
    assert t["case_dup_pairs"][0]["status"] == "resolved" and t["case_dup_pairs"][0]["deleted"] == ["TC-登录-001"]
    assert t["case_dup_pairs"][0]["b"] == "TC-登录-001"                                        # 活着的换成当前编号
    assert store.get(task_id).dup_report["cases"][0]["a_uid"] == uid["TC-登录-001"]            # 补的 uid 已落库
    # 通过一条（内容不变）也不重算；人工修改内容才重算
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "approve"}]})
    assert calls == []
    cur = store.get(task_id).result["cases"][0]
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "modify",
                      "case": {**cur, "title": "改了标题", "base_version": cur.get("version", 1)}}]})
    assert calls == [2]


async def test_重置用例审核状态脚本_只挑非未审核与锁定的_草稿不动_解锁后全部pending(client):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("reset_case_reviews", Path(__file__).resolve().parents[1] / "scripts" / "reset_case_reviews.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cases = [make_case(f"TC-登录-{i:03d}", title=f"用例 {i}") for i in range(1, 5)]
    task_id = await _create_completed_task(client, *cases)
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-001", "action": "approve"},
        {"case_id": "TC-登录-002", "action": "reject", "comment": "预期空泛", "reject_types": ["预期不可验证"]},
    ]})
    rec = app.state.tasks.get(task_id)
    rec.case_reviews[rec.result["cases"][3]["uid"]]["status"] = "draft"
    app.state.tasks.save(rec)
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    targets, counts = mod.plan_items(task)
    assert targets == ["TC-登录-001", "TC-登录-002"] and counts == {"approved": 1, "rejected": 1, "pending": 1, "draft": 1}
    r = await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": c, "action": "unlock"} for c in targets]})
    assert r.status_code == 200
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    targets, counts = mod.plan_items(task)
    assert targets == [] and counts == {"pending": 3, "draft": 1}
    assert all(not s.get("locked") for s in task["case_reviews"].values())


# ---- 测试点对话：提要求 → 提案 → 逐条确认才落地 ----


async def test_测试点对话_提案确认后才落地(client):
    data = await _create_confirm_task(client)
    task_id = data["task_id"]

    async def points():
        task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        return {p["tp_id"]: p for m in task["analysis"]["test_points"] for p in m["points"]}

    before = await points()
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [{"tp_id": "TP001", "action": "approve"}]})
    app.state.llm = StubLLM([
        json.dumps({"reply": "改了一条，补了一条，删了一条。", "operations": [
            {"op": "modify", "tp_id": "TP001", "point": "已锁定的不该被改", "reason": "x"},
            {"op": "modify", "tp_id": "TP002", "point": "密码错误时点击登录，提示「账号或密码错误」且不跳转", "reason": "补提示文案"},
            {"op": "modify", "tp_id": "TP999", "point": "不存在的编号", "reason": "x"},
            {"op": "add", "module": "登录", "point": "弱网下点击登录 10 秒无响应时提示网络超时并可重试", "dimension": "网络", "ref": "", "reason": "按常见缺陷补"},
            {"op": "delete", "tp_id": "TP003", "reason": "与 TP002 重复"},
        ]}, ensure_ascii=False),
        json.dumps({"reply": "这条是验证锁定规则的。", "operations": []}, ensure_ascii=False),
    ])
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/chat", json={"message": "把登录失败的写具体，补弱网", "focus_ids": ["TP002", "TP404"]})
    assert resp.status_code == 200, resp.text
    msg = resp.json()["message"]
    assert [(o["op"], o.get("tp_id")) for o in msg["ops"]] == [("modify", "TP002"), ("add", None), ("delete", "TP003")]
    assert len(msg["dropped"]) == 2 and "已通过锁定" in msg["dropped"][0]
    user_prompt = app.state.llm.calls[0]["messages"][1]["content"]
    assert "已通过锁定" in user_prompt and "用户勾选的测试点编号：TP002" in user_prompt and "TP404" not in user_prompt
    # 提案只是建议：测试点没动
    now = await points()
    assert {k: v["point"] for k, v in now.items()} == {k: v["point"] for k, v in before.items()}
    chat = (await client.get(f"/api/v1/tasks/{task_id}/points/chat")).json()["messages"]
    assert [m["role"] for m in chat] == ["user", "assistant"] and chat[0]["focus_ids"] == ["TP002"]
    # 提案给出后 TP002 又被人改过：应用时标为已失效并跳过，其余照常落地
    await client.post(f"/api/v1/tasks/{task_id}/points/review", json={"items": [
        {"tp_id": "TP002", "action": "modify", "point": "人工先改了一版", "base_version": now["TP002"]["version"]}]})
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/chat/apply", json={"msg_id": msg["id"], "op_ids": ["O1", "O2", "O3"]})
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["applied"] == ["O2", "O3"] and r["skipped"][0]["tp_id"] == "TP002" and "又被改过" in r["skipped"][0]["reason"]
    assert [o["status"] for o in r["message"]["ops"]] == ["stale", "applied", "applied"]
    after = await points()
    assert after["TP002"]["point"] == "人工先改了一版" and "TP003" not in after
    new = next(p for p in after.values() if p["point"].startswith("弱网下点击登录"))
    assert new["status"] == "pending" and new["source"] == "manual" and new["basis"] == "按常见缺陷补"
    # 已处理的提案不能再确认；提问只回答不出提案，上一轮对话带进 Prompt
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/chat/apply", json={"msg_id": msg["id"], "op_ids": ["O2"]})).status_code == 400
    resp = await client.post(f"/api/v1/tasks/{task_id}/points/chat", json={"message": "TP001 是验什么的"})
    assert resp.json()["message"]["ops"] == [] and resp.json()["message"]["text"] == "这条是验证锁定规则的。"
    assert "此前的对话" in app.state.llm.calls[1]["messages"][1]["content"] and "已失效" in app.state.llm.calls[1]["messages"][1]["content"]
    assert (await client.post(f"/api/v1/tasks/{task_id}/points/chat", json={"message": "  "})).status_code == 400
    # 忽略与清空
    app.state.llm = StubLLM([json.dumps({"reply": "删一条。", "operations": [{"op": "delete", "tp_id": "TP002", "reason": "不要了"}]}, ensure_ascii=False)])
    msg2 = (await client.post(f"/api/v1/tasks/{task_id}/points/chat", json={"message": "删掉 TP002"})).json()["message"]
    r = (await client.post(f"/api/v1/tasks/{task_id}/points/chat/apply", json={"msg_id": msg2["id"], "op_ids": ["O1"], "action": "reject"})).json()
    assert r["message"]["ops"][0]["status"] == "rejected" and "TP002" in await points()
    assert (await client.request("DELETE", f"/api/v1/tasks/{task_id}/points/chat")).json()["cleared"] == 6
    assert (await client.get(f"/api/v1/tasks/{task_id}/points/chat")).json()["messages"] == []


async def test_用例对话_提案确认后才落地(client):
    task_id = await _create_completed_task(
        client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"),
        make_case(case_id="TC-登录-003", title="验证账号为空拦截"), make_case(case_id="TC-登录-004", title="验证重复的用例"),
    )

    async def cases():
        task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        return {c["title"]: c for c in task["result"]["cases"]}, task["case_reviews"]

    before, _ = await cases()
    uid = {t: c["uid"] for t, c in before.items()}
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "approve"}]})
    new_steps = [{"action": "输入错误密码并点击登录", "expected": "提示「账号或密码错误」，停留在登录页"}]
    good = {"module": "登录", "title": "验证密码错误提示", "priority": "P1", "precondition": "已注册账号", "steps": new_steps, "keywords": "登录", "remark": ""}
    app.state.llm = StubLLM([json.dumps({"reply": "改一条，补一条，删一条。", "operations": [
        {"op": "modify", "case_id": "TC-登录-001", "case": {**good, "title": "锁定的不该改"}, "reason": "x"},
        {"op": "modify", "case_id": "TC-登录-002", "case": good, "reason": "预期写具体"},
        {"op": "modify", "case_id": "TC-登录-003", "case": {**good, "title": "没勾选的不该改"}, "reason": "x"},
        {"op": "modify", "case_id": "TC-登录-999", "case": good, "reason": "x"},
        {"op": "add", "case": {"module": "登录", "title": "弱网下登录超时可重试", "priority": "P2", "steps": [{"action": "限速后登录", "expected": "提示超时并可重试"}]}, "reason": "补弱网"},
        {"op": "add", "case": {"module": "登录", "title": "验证账号为空拦截", "priority": "P2", "steps": [{"action": "a", "expected": "b"}]}, "reason": "标题重复"},
        {"op": "add", "case": {"module": "登录", "title": "缺步骤"}, "reason": "不完整"},
        {"op": "delete", "case_id": "TC-登录-004", "reason": "重复"},
    ]}, ensure_ascii=False)])
    resp = await client.post(f"/api/v1/tasks/{task_id}/cases/chat", json={"message": "把密码错误的预期写具体", "focus_uids": [uid["验证密码错误提示"], "nope"]})
    assert resp.status_code == 200, resp.text
    msg = resp.json()["message"]
    assert [(o["op"], o.get("case_id")) for o in msg["ops"]] == [("modify", "TC-登录-002"), ("add", None), ("delete", "TC-登录-004")]
    assert len(msg["dropped"]) == 5 and msg["full"] == 1 and msg["total"] == 4
    assert "steps" in [c["field"] for c in msg["ops"][0]["changes"]] and "title" not in [c["field"] for c in msg["ops"][0]["changes"]]
    prompt = app.state.llm.calls[0]["messages"][1]["content"]
    assert "用户勾选的" in prompt and "其余用例清单" in prompt and "已通过锁定" in prompt
    now, _ = await cases()
    assert {t: c["steps"] for t, c in now.items()} == {t: c["steps"] for t, c in before.items()}   # 提案不落地
    # 驳回过的用例经对话修改后回到待评审；应用后版本 +1、来源测试点等原字段保留
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [
        {"case_id": "TC-登录-002", "action": "reject", "comment": "预期空泛", "reject_types": ["预期不可验证"]}]})
    r = (await client.post(f"/api/v1/tasks/{task_id}/cases/chat/apply", json={"msg_id": msg["id"], "op_ids": ["O1", "O2", "O3"]})).json()
    assert r["applied"] == ["O1", "O3", "O2"] and r["skipped"] == []
    after, reviews = await cases()
    fixed = after["验证密码错误提示"]
    assert fixed["steps"] == new_steps and fixed["version"] == before["验证密码错误提示"]["version"] + 1 and fixed["uid"] == uid["验证密码错误提示"]
    assert reviews[fixed["uid"]]["status"] == "pending" and reviews[fixed["uid"]]["locked"] is False and not reviews[fixed["uid"]].get("comment")
    assert "验证重复的用例" not in after
    added = after["弱网下登录超时可重试"]
    assert added["source"] == "ai_fix" and reviews[added["uid"]]["status"] == "pending"
    assert sorted(c["case_id"] for c in after.values()) == ["TC-登录-001", "TC-登录-002", "TC-登录-003", "TC-登录-004"]
    task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
    assert task["fix_log"][-1]["source"] == "chat" and [d["action"] for d in task["fix_log"][-1]["diff"]] == ["modify", "delete", "add"]
    # 提案给出后用例又被改过：标为已失效并跳过
    app.state.llm = StubLLM([json.dumps({"reply": "再改一版。", "operations": [
        {"op": "modify", "case_id": "TC-登录-002", "case": {**good, "remark": "第二版"}, "reason": "补备注"}]}, ensure_ascii=False)])
    msg2 = (await client.post(f"/api/v1/tasks/{task_id}/cases/chat", json={"message": "加个备注"})).json()["message"]
    assert msg2["full"] == 4   # 没勾选且用例不多：全文都给
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-002", "action": "approve"}]})
    r = (await client.post(f"/api/v1/tasks/{task_id}/cases/chat/apply", json={"msg_id": msg2["id"], "op_ids": ["O1"]})).json()
    assert r["applied"] == [] and "已通过锁定" in r["skipped"][0]["reason"] and r["message"]["ops"][0]["status"] == "stale"
    assert (await client.request("DELETE", f"/api/v1/tasks/{task_id}/cases/chat")).json()["cleared"] == 4


async def test_任务列表带待审数_审核页任务选择用(client):
    task_id = await _create_completed_task(client, make_case(), make_case(case_id="TC-登录-002", title="验证密码错误提示"))
    row = next(t for t in (await client.get("/api/v1/tasks")).json()["tasks"] if t["task_id"] == task_id)
    assert row["case_count"] == 2 and row["case_pending"] == 2 and row["point_pending"] == row["point_count"] - row["point_approved"]
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": "TC-登录-001", "action": "approve"}]})
    # 人工新增的用例是草稿，不算待审；提交评审后才算
    added = (await client.post(f"/api/v1/tasks/{task_id}/cases", json={
        "module": "登录", "title": "人工补的一条", "priority": "P2", "steps": [{"action": "a", "expected": "b"}]})).json()["case"]
    row = next(t for t in (await client.get("/api/v1/tasks")).json()["tasks"] if t["task_id"] == task_id)
    assert row["case_count"] == 3 and row["case_pending"] == 1
    await client.post(f"/api/v1/tasks/{task_id}/review", json={"items": [{"case_id": added["case_id"], "action": "submit"}]})
    row = next(t for t in (await client.get("/api/v1/tasks")).json()["tasks"] if t["task_id"] == task_id)
    assert row["case_pending"] == 2


async def test_任务颗粒度_精简合写标准合并详尽不变(client, monkeypatch):
    """发起任务选颗粒度：精简给拆解 / 查漏拼「相关规则合写」、给生成拼「合并 + 只留核心」；标准只给生成拼「合并」；
    详尽不拼；没记录颗粒度的老任务按详尽；后续对这个任务的 AI 操作沿用它的档；精简档不自动跑组合延伸。"""
    from app.config import get_settings
    from tests.stubs import ANALYST_REPLY

    def systems():
        return [c["messages"][0]["content"] for c in app.state.llm.calls]

    async def create(**data):
        app.state.llm = StubLLM([ANALYST_REPLY, generator_reply(make_case()), review_reply(True)])
        resp = await client.post("/api/v1/tasks", data={"text": "登录需求", **data})
        assert resp.status_code == 200, resp.text
        return resp.json()["task_id"]

    lean = await create(density="lean")
    analyst, generator, reviewer = systems()[:3]
    assert "本任务颗粒度：精简" in analyst and "不许合写" in analyst and "合成一条" in analyst
    assert "本任务用例颗粒度：合并" in generator and "只保留核心用例" in generator
    assert "本任务用例颗粒度：合并" in reviewer and "只保留核心用例" in reviewer   # 评审也按精简口径：遗漏只并入、不新增
    assert (await client.get(f"/api/v1/tasks/{lean}")).json()["context"]["density"] == "lean"

    standard = await create(density="standard")
    analyst, generator = systems()[:2]
    assert "本任务颗粒度：精简" not in analyst and "本任务用例颗粒度：合并" in generator and "只保留核心用例" not in generator

    detailed = await create()   # 测试环境配置默认 detailed
    assert all("本任务" not in s for s in systems())
    assert (await client.get(f"/api/v1/tasks/{detailed}")).json()["context"]["density"] == "detailed"
    assert (await client.post("/api/v1/tasks", data={"text": "登录需求", "density": "tiny"})).status_code == 400

    # 配置默认精简：不传就是精简
    monkeypatch.setattr(get_settings(), "task_density", "lean")
    assert (await client.get(f"/api/v1/tasks/{await create()}")).json()["context"]["density"] == "lean"
    assert "本任务颗粒度：精简" in systems()[0]

    # 后续操作沿用任务的档：精简任务的用例对话带合并块，详尽任务不带；老任务（没记录）按详尽
    for tid, expect in ((lean, True), (detailed, False)):
        app.state.llm = StubLLM([json.dumps({"reply": "好的", "operations": []}, ensure_ascii=False)])
        assert (await client.post(f"/api/v1/tasks/{tid}/cases/chat", json={"message": "看看"})).status_code == 200
        assert ("本任务用例颗粒度：合并" in systems()[0]) is expect
    record = app.state.tasks.get(lean)
    record.context = {k: v for k, v in record.context.items() if k != "density"}
    app.state.llm = StubLLM([json.dumps({"reply": "好的", "operations": []}, ensure_ascii=False)])
    await client.post(f"/api/v1/tasks/{lean}/cases/chat", json={"message": "看看"})
    assert "本任务" not in systems()[0]


async def test_精简档不自动跑组合延伸(client, monkeypatch):
    from app.config import get_settings
    from tests.stubs import ANALYST_REPLY

    monkeypatch.setattr(get_settings(), "point_combine", True)
    gap = json.dumps({"coverage": [], "additions": []}, ensure_ascii=False)
    app.state.llm = StubLLM([ANALYST_REPLY, gap, json.dumps({"pairs": []})])
    resp = await client.post("/api/v1/tasks", data={"text": "登录需求", "confirm_points": "true", "density": "lean"})
    assert resp.status_code == 200, resp.text
    task = (await client.get(f"/api/v1/tasks/{resp.json()['task_id']}")).json()
    assert task["status"] == "awaiting_confirmation" and not task.get("point_combine")
    assert all("组合" not in c["messages"][0]["content"][:60] for c in app.state.llm.calls)
