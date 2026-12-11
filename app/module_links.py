"""文档模块 → 项目模块。

测试点 / 用例里的模块名是 AI 按需求文档章节起的（如「1 优惠券列表页」「活动后台-活动列表」），和项目「端与模块」树里的
模块名不是一回事。这里把每个文档模块对到模块树的一个节点上，左侧模块树的筛选与计数、用例库都按这个归属算：

- 自动对应：每次读取时现算（模块树改了立即生效，老任务不用迁移）。文档模块归哪个端，就只在那个端下面的模块里找
  （端在项目里没建、或是通用 / 端到端 / 其他时在整棵树里找）；对不上的是「未归属」。
- 人工指定：记在任务 context["module_links"] = {文档模块名: 模块 id；空串 = 明确不归属}，优先于自动对应；
  指定的模块后来被删了就退回自动对应。

文档里的模块名本身不改。
"""

from __future__ import annotations

import re

from app.knowledge.importers import match_module

NONE = "none"          # 筛选参数：未归属
MANUAL = "manual"
# 章节序号（「1 优惠券列表页」「3.2 停用」）不参与比对
_NUMBERING_RE = re.compile(r"(^|[/\\›>＞\-—]\s*)\d{1,2}(?:\.\d{1,2})*[\s、.．)）]+")

_cache: dict[tuple, tuple[str, str]] = {}
_CACHE_MAX = 50000


def project_nodes(mstore, project: str | None) -> dict:
    """项目里可以归属的模块（端节点本身不算）：{"nodes": [{module_id, name, path, terminal}], "by_id", "terminals", "sig"}。
    terminal 是模块所在端的 key（第一层没归端的模块为空串）。"""
    items = mstore.list(project) if project else []
    by_id = {m["module_id"]: m for m in items}

    def root_terminal(m: dict) -> str:
        seen: set[str] = set()
        cur = m
        while cur.get("parent_id") and cur["parent_id"] in by_id and cur["module_id"] not in seen:
            seen.add(cur["module_id"])
            cur = by_id[cur["parent_id"]]
        return (cur.get("terminal_key") or cur["name"]) if cur.get("kind") == "terminal" else ""

    nodes = [{"module_id": m["module_id"], "name": m["name"], "path": mstore.path(m["module_id"]),
              "terminal": root_terminal(m)} for m in items if m.get("kind") != "terminal"]
    terminals = {(m.get("terminal_key") or m["name"]) for m in items if m.get("kind") == "terminal"}
    return {"nodes": nodes, "by_id": {n["module_id"]: n for n in nodes}, "terminals": terminals,
            "sig": hash(tuple(sorted((n["module_id"], n["path"], n["terminal"]) for n in nodes)))}


def auto_link(name: str, terminal: str, tree: dict) -> tuple[str, str]:
    """按名称把文档模块对到项目模块上，返回（模块 id, 识别方式 exact / name / parent / fuzzy / none）。"""
    name = str(name or "").strip()
    if not name or not tree["nodes"]:
        return "", "none"
    key = (tree["sig"], terminal, name)
    hit = _cache.get(key)
    if hit is None:
        nodes = tree["nodes"]
        if terminal in tree["terminals"]:   # 这个端在项目里建了：只在它下面（和还没归端的模块）里找
            nodes = [n for n in nodes if n["terminal"] in (terminal, "")]
        bare = _NUMBERING_RE.sub(r"\1", name).strip() or name
        path, how = match_module(bare, nodes)
        mid = next((n["module_id"] for n in nodes if n["path"] == path), "") if path else ""
        hit = (mid, how if mid else "none")
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = hit
    return hit


def task_module_names(record) -> dict[str, str]:
    """任务里出现的文档模块名 → 它的端（测试点分组的模块按组内测试点的多数端，只在用例里出现的按那些用例的多数端）。"""
    from app.terminals import _guessed, case_terminals, module_terminals

    points = (record.analysis or {}).get("test_points") or []
    out: dict[str, str] = {}
    if _guessed(record.analysis):
        # 端是按模块名关键词猜的任务（导入的用例 / 脑图、直接上传文档发起的）：猜的端不能拿来限定查找范围——
        # 「游戏/女团色碟/游戏后台」会被猜成游戏管理后台，只在那个端下面找就对不上自己所在的「游戏」端。整棵树里找。
        for entry in points:
            if (name := str(entry.get("module") or "").strip()):
                out.setdefault(name, "")
        for c in (record.result or {}).get("cases") or []:
            if (name := str(c.get("module") or "").strip()):
                out.setdefault(name, "")
        return out
    mod_terms = module_terminals(points, own=True)   # 按归属补上的端不参与，免得自己依赖自己
    for entry in points:
        name = str(entry.get("module") or "").strip()
        if name:
            out.setdefault(name, mod_terms.get(str(entry.get("module") or ""), ""))
    cases = (record.result or {}).get("cases") or []
    extra = [c for c in cases if str(c.get("module") or "").strip() not in out]
    if extra:
        terms = case_terminals(record, own=True)
        votes: dict[str, dict[str, int]] = {}
        for c in extra:
            name = str(c.get("module") or "").strip()
            if name:
                t = terms.get(str(c.get("uid") or ""), "")
                votes.setdefault(name, {})[t] = votes.setdefault(name, {}).get(t, 0) + 1
        for name, v in votes.items():
            out[name] = max(v, key=lambda k: v[k])
    return out


def task_links(record, tree: dict) -> dict[str, dict]:
    """任务里每个文档模块的归属：{文档模块名: {module_id, path, match}}。
    match：manual 人工指定（module_id 为空是人工定的不归属）；exact / name / parent / fuzzy 自动对应；none 未归属。"""
    manual = (record.context or {}).get("module_links") or {}
    out: dict[str, dict] = {}
    for name, terminal in task_module_names(record).items():
        if name in manual and (not manual[name] or manual[name] in tree["by_id"]):
            mid, how = manual[name], MANUAL
        else:
            mid, how = auto_link(name, terminal, tree)
        out[name] = {"module_id": mid, "path": tree["by_id"][mid]["path"] if mid else "", "match": how}
    return out


def link_terminals(links: dict[str, dict], tree: dict) -> dict[str, str]:
    """{文档模块名: 归属的项目模块所在的端}；没归属、或归属的模块不在任何端下面的不在里面。"""
    out: dict[str, str] = {}
    for name, link in links.items():
        term = (tree["by_id"].get(link.get("module_id") or "") or {}).get("terminal") or ""
        if term:
            out[name] = term
    return out


def set_link(record, name: str, module_id: str | None) -> None:
    """人工指定归属：module_id 为模块 id；空串 = 不归属任何模块；None = 恢复自动对应。"""
    if record.context is None:
        record.context = {}
    links = dict(record.context.get("module_links") or {})
    if module_id is None:
        links.pop(name, None)
    else:
        links[name] = module_id
    record.context["module_links"] = links
