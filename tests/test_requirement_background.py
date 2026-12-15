"""AI 分析 / 需求提取的后台模式：请求立即返回，页面轮询状态（同步等几分钟会被网关 / 负载均衡的空闲超时掐断）。"""
import asyncio
import json

from app.main import app
from tests.test_extraction import ANALYSIS_REPLY, StubLLM, client  # noqa: F401


class _SlowLLM(StubLLM):
    """模型调用卡住，直到放行：用来观察「进行中」的状态。"""

    def __init__(self, replies):
        super().__init__(replies)
        self.gate = asyncio.Event()

    async def chat(self, *a, **kw):
        await self.gate.wait()
        return await super().chat(*a, **kw)


async def _wait(client, rid, key, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        r = (await client.get(f"/api/v1/requirements/{rid}")).json()
        if r[key] != "running":
            return r
        await asyncio.sleep(0.02)
    raise AssertionError(f"{key} 一直是 running")


async def _new_req(client, text="密码错误 5 次锁定 30 分钟"):
    await client.post("/api/v1/projects", json={"name": "P"})
    return (await client.post("/api/v1/requirements", data={"project": "P", "title": "登录", "text": text})).json()


async def test_后台分析_立即返回_进行中不能重复点_完成后落库(client):
    r = await _new_req(client)
    rid = r["req_id"]
    assert r["analysis_status"] == "none"
    llm = app.state.llm = _SlowLLM([ANALYSIS_REPLY])
    resp = await client.post(f"/api/v1/requirements/{rid}/analyze", json={"background": True, "review": False})
    assert resp.status_code == 200
    v = resp.json()
    assert v["analysis_status"] == "running" and not v["analysis"]
    # 进行中再点（后台 / 同步都一样）→ 409，不会跑第二遍
    for body in ({"background": True}, {}):
        again = await client.post(f"/api/v1/requirements/{rid}/analyze", json=body)
        assert again.status_code == 409 and "正在进行中" in again.json()["detail"]
    llm.gate.set()
    v = await _wait(client, rid, "analysis_status")
    assert v["analysis_status"] == "done" and v["analysis"] and v["analysis_meta"]["by"] and not v.get("analysis_error")
    assert len(llm.calls) == 1
    # 完成后可以再分析
    app.state.llm = StubLLM([ANALYSIS_REPLY])
    v = (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"review": False})).json()
    assert v["analysis_status"] == "done" and len(v["analysis_history"]) == 1


async def test_后台分析失败_错误落到需求上_保留旧结果_可重试(client):
    r = await _new_req(client)
    rid = r["req_id"]
    app.state.llm = StubLLM([ANALYSIS_REPLY])
    assert (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"review": False})).json()["analysis"]
    app.state.llm = StubLLM(["这不是 JSON"] * 6)
    v = (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"background": True, "review": False})).json()
    assert v["analysis_status"] == "running"
    v = await _wait(client, rid, "analysis_status")
    assert v["analysis_status"] == "failed" and v["analysis_error"] and v["analysis"]   # 旧结果还在
    # 同步模式失败同样清掉进行中标记
    app.state.llm = StubLLM(["这不是 JSON"] * 6)
    assert (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"review": False})).status_code == 502
    assert (await client.get(f"/api/v1/requirements/{rid}")).json()["analysis_status"] == "failed"
    app.state.llm = StubLLM([ANALYSIS_REPLY])
    v = (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"background": True, "review": False})).json()
    v = await _wait(client, rid, "analysis_status")
    assert v["analysis_status"] == "done" and not v.get("analysis_error")


async def test_后台提取_立即返回_完成与失败都看得到(client):
    r = await _new_req(client)
    rid = r["req_id"]
    llm = app.state.llm = _SlowLLM([json.dumps({"modules": [{"name": "登录", "items": [{"text": "密码错误 5 次锁定 30 分钟"}]}]}, ensure_ascii=False)])
    v = (await client.post(f"/api/v1/requirements/{rid}/extract", json={"background": True})).json()
    assert v["extraction_status"] == "running"
    assert (await client.post(f"/api/v1/requirements/{rid}/extract", json={"background": True})).status_code == 409
    llm.gate.set()
    v = await _wait(client, rid, "extraction_status")
    assert v["extraction_status"] == "current" and v["extraction"]["meta"]["verified"] == 1 and not v.get("extraction_error")
    app.state.llm = StubLLM([json.dumps({"modules": []})])
    v = (await client.post(f"/api/v1/requirements/{rid}/extract", json={"background": True})).json()
    assert v["extraction_status"] == "running"
    v = await _wait(client, rid, "extraction_status")
    assert "没有从材料里提取出" in v["extraction_error"] and v["extraction_status"] == "current"   # 上一版整理稿还在


async def test_服务重启_进行中的分析标记被清掉(client):
    from app.requirements import RequirementStore

    rid = (await _new_req(client))["req_id"]
    app.state.requirements.set_analyzing(rid, True, by="u")
    from app.db import wait_persist

    wait_persist()   # 需求的写库走后台线程：模拟重启前先等它落库
    again = RequirementStore().get(rid)
    assert not again.get("analyzing") and "重启" in again["analysis_error"]


async def test_待确认事项重新评估_补充规则后材料里有依据的可一键确认(client):
    from tests.test_requirements import SUGGEST_REPLY

    rid = (await _new_req(client))["req_id"]
    app.state.llm = StubLLM([ANALYSIS_REPLY])
    v = (await client.post(f"/api/v1/requirements/{rid}/analyze", json={"review": False})).json()
    assert v["open_questions"] == 2
    # 第 1 条答案在材料里有逐字依据（依据 = 原文且引文核验通过），第 2 条说是原文却引不出来 → 不算
    llm = app.state.llm = _SlowLLM([SUGGEST_REPLY])
    resp = await client.post(f"/api/v1/requirements/{rid}/questions/reassess", json={})
    assert resp.status_code == 200 and resp.json()["questions_assess"]["status"] == "running"
    assert (await client.post(f"/api/v1/requirements/{rid}/questions/reassess", json={})).status_code == 409   # 进行中不重复跑
    llm.gate.set()
    for _ in range(150):
        v = (await client.get(f"/api/v1/requirements/{rid}")).json()
        if v["questions_assess"]["status"] != "running":
            break
        await asyncio.sleep(0.02)
    qa = v["questions_assess"]
    assert qa["status"] == "done" and qa["asked"] == 2 and qa["suggested"] == 2 and qa["source_backed"] == 1
    backed = [q for q in v["questions"] if (q.get("suggested_answer") or {}).get("basis") == "原文" and not q["suggested_answer"].get("unverified")]
    assert len(backed) == 1
    # 一键确认：只确认传进来的、且有推荐答案的未确认事项；不存在的编号忽略
    r = (await client.post(f"/api/v1/requirements/{rid}/questions/confirm-suggested", json={"q_ids": [backed[0]["q_id"], "nope"]})).json()
    assert r["confirmed"] == 1 and r["requirement"]["open_questions"] == 1
    q = next(q for q in r["requirement"]["questions"] if q["q_id"] == backed[0]["q_id"])
    assert q["status"] == "confirmed" and q["answer"].startswith("锁定期间不允许") and "suggested_answer" not in q
    assert q["history"][-1]["action"] == "确认" and "重新评估后批量采纳" in q["history"][-1]["detail"] and "密码错误 5 次" in q["history"][-1]["detail"]
    again = (await client.post(f"/api/v1/requirements/{rid}/questions/confirm-suggested", json={"q_ids": [backed[0]["q_id"]]})).json()
    assert again["confirmed"] == 0   # 已确认的不会重复处理
    # 评估失败：原因落到状态里；同步模式直接报错
    app.state.llm = StubLLM(["不是 JSON"] * 6)
    assert (await client.post(f"/api/v1/requirements/{rid}/questions/reassess", json={"background": False})).status_code == 502
    assert (await client.get(f"/api/v1/requirements/{rid}")).json()["questions_assess"]["status"] == "failed"
    # 全部确认完 → 409
    left = next(q["q_id"] for q in r["requirement"]["questions"] if q["status"] == "open")
    await client.post(f"/api/v1/requirements/{rid}/questions/{left}", json={"answer": "按账号"})
    assert (await client.post(f"/api/v1/requirements/{rid}/questions/reassess", json={})).status_code == 409
