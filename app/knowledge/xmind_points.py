"""格式不统一的 XMind 用例脑图 → 测试点（Prompt xmind_points）。

各人画脑图的层级不一样（模块 › 用例 › 步骤 › 预期 / 模块 › 功能 › 检查点 / 前置、步骤、预期写在同一节点或备注里……），
按固定层级解析（importers._walk_topic）对不上。这里不猜层级：把整张脑图编号后转成缩进大纲交给模型，
忠实整理成「模块 + 测试点」，原文的前置 / 步骤 / 预期带在测试点的 detail 上（生成用例时作依据）。

每个节点必须有去向：模型给每条测试点写出对应的节点编号，程序据此核对——
没被任何测试点引用、也没被标为「不是测试点」的节点，先重新送一次，仍没有去向的按脑图原文补成测试点（fallback），宁多勿漏。
"""

from __future__ import annotations

import asyncio
import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from loguru import logger

from app.knowledge.importers import CaseImportError, normalize_priority

CHUNK_CHARS = 6000        # 每次送模型的大纲字数上限（一棵子树超过就往下拆）
DETAIL_MAX_CHARS = 1500   # 测试点带的原文上限
POINT_MAX_CHARS = 200
_PRIORITY_RE = re.compile(r"^[Pp]([0-4])$")
_MARKER_PRIORITY_RE = re.compile(r"priority-(\d)")


# ---- 读脑图：XMind 2020+（content.json）与 XMind 8（content.xml）统一成节点树 ----

def load_xmind_tree(path: str | Path) -> list[dict]:
    """返回各画布的根节点：{id, title, notes, labels, priority, children, parent}；id 为 n1、n2…（全文件唯一，按先序编号）。"""
    from app.parsers.base import check_zip_safety

    path = Path(path)
    check_zip_safety(path)
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "content.json" in names:
                roots = [_from_zen(s.get("rootTopic") or {}) for s in json.loads(zf.read("content.json"))]
            elif "content.xml" in names:
                roots = _from_xml(zf.read("content.xml"))
            else:
                raise CaseImportError(f"{path.name} 不是有效的 XMind 文件（缺少 content.json / content.xml）")
    except (zipfile.BadZipFile, json.JSONDecodeError, ElementTree.ParseError) as e:
        raise CaseImportError(f"{path.name} 不是有效的 XMind 文件: {e}")
    seq = 0

    def number(node: dict, parent: dict | None, depth: int) -> None:
        nonlocal seq
        if depth > 64:
            raise CaseImportError("XMind 层级过深（超过 64 级），拒绝导入")
        seq += 1
        node["id"], node["parent"] = f"n{seq}", parent
        for child in node["children"]:
            number(child, node, depth + 1)

    roots = [r for r in roots if r["title"] or r["children"]]
    for root in roots:
        number(root, None, 0)
    if not any(r["children"] for r in roots):
        raise CaseImportError(f"{path.name} 里没有节点")
    return roots


def _priority_of(labels: list[str], markers: list[str]) -> str:
    for label in labels:
        if _PRIORITY_RE.match(label.strip()):
            return normalize_priority(label)
    for m in markers:   # XMind 的优先级图标 priority-1 最高
        hit = _MARKER_PRIORITY_RE.search(m)
        if hit:
            return f"P{min(max(int(hit.group(1)) - 1, 0), 3)}"
    return ""


def _from_zen(topic: dict) -> dict:
    labels = [str(x) for x in topic.get("labels") or []]
    markers = [str(m.get("markerId", "")) for m in topic.get("markers") or [] if isinstance(m, dict)]
    notes = (((topic.get("notes") or {}).get("plain") or {}).get("content") or "").strip()
    kids = (topic.get("children") or {}).get("attached") or []
    return {"title": str(topic.get("title", "")).strip(), "notes": notes, "labels": labels,
            "priority": _priority_of(labels, markers), "children": [_from_zen(k) for k in kids if isinstance(k, dict)]}


def _from_xml(data: bytes) -> list[dict]:
    root = ElementTree.fromstring(data)

    def local(el) -> str:
        return el.tag.rsplit("}", 1)[-1]

    def child(el, name):
        return next((c for c in el if local(c) == name), None)

    def topic(el) -> dict:
        title = child(el, "title")
        notes_el = child(el, "notes")
        plain = child(notes_el, "plain") if notes_el is not None else None
        labels_el = child(el, "labels")
        labels = [(x.text or "").strip() for x in labels_el] if labels_el is not None else []
        markers_el = child(el, "marker-refs")
        markers = [next((v for k, v in m.attrib.items() if k.endswith("marker-id")), "") for m in markers_el] if markers_el is not None else []
        kids: list[dict] = []
        children_el = child(el, "children")
        for group in children_el if children_el is not None else []:
            if local(group) == "topics" and group.attrib.get("type", "attached") == "attached":
                kids.extend(topic(t) for t in group if local(t) == "topic")
        return {"title": ((title.text if title is not None else "") or "").strip(),
                "notes": ("".join(plain.itertext()) if plain is not None else "").strip(),
                "labels": labels, "priority": _priority_of(labels, markers), "children": kids}

    return [topic(t) for sheet in root if local(sheet) == "sheet" for t in sheet if local(t) == "topic"]


# ---- 大纲与分块 ----

def _walk(node: dict):
    yield node
    for c in node["children"]:
        yield from _walk(c)


def _line(node: dict, depth: int) -> str:
    extra = (f" 〔优先级 {node['priority']}〕" if node["priority"] else "") + \
            (f" 〔备注：{node['notes']}〕" if node["notes"] else "")
    return f"{'  ' * depth}[{node['id']}] {node['title']}{extra}".replace("\n", " ⏎ ")


def outline_of(node: dict, depth: int = 0) -> str:
    return "\n".join([_line(node, depth), *[outline_of(c, depth + 1) for c in node["children"]]])


def _path(node: dict) -> list[str]:
    """上级节点标题（不含画布根节点、不含自己）。"""
    out, cur = [], node["parent"]
    while cur is not None and cur["parent"] is not None:
        out.append(cur["title"])
        cur = cur["parent"]
    return out[::-1]


def _units(node: dict, limit: int) -> list[dict]:
    """把子树拆成不超过 limit 字的单元（超过的往下拆到子节点；叶子再大也是一个单元）。"""
    if len(outline_of(node)) <= limit or not node["children"]:
        return [node]
    return [u for c in node["children"] for u in _units(c, limit)]


def chunks_of(units: list[dict], limit: int = CHUNK_CHARS) -> list[list[dict]]:
    """同一上级下相邻的单元拼成一块，一块不超过 limit 字。"""
    out: list[list[dict]] = []
    size = 0
    for u in units:
        n = len(outline_of(u))
        if out and out[-1][0]["parent"] is u["parent"] and size + n <= limit:
            out[-1].append(u)
            size += n
        else:
            out.append([u])
            size = n
    return out


# ---- 模型整理 + 去向核对 ----

def _clean_module(text: str, fallback: list[str]) -> str:
    parts = [p.strip() for p in re.split(r"\s*(?:/|›|>|＞)\s*", str(text or "")) if p.strip()]
    return "/".join(parts or fallback) or "未分组"


async def _organize_chunk(llm, chunk: list[dict], model: str | None) -> dict:
    from app.agents.graph import _chat_json
    from app.agents.prompts import wrap_data
    from app.prompts import prompt_text

    path = _path(chunk[0])
    ids = {n["id"]: n for u in chunk for n in _walk(u)}
    user = (f"上级路径（这一段在脑图里的位置，模块名从这里接着写）：{' / '.join(path) or '（顶层）'}\n\n"
            f"脑图大纲（共 {len(ids)} 个节点）：\n{wrap_data('脑图', chr(10).join(outline_of(u, len(path)) for u in chunk))}")
    data, _ = await _chat_json(llm, [{"role": "system", "content": prompt_text("xmind_points")},
                                     {"role": "user", "content": user}], model, reasoning_effort="low")
    points, skipped = [], []
    for p in (data.get("points") or []) if isinstance(data, dict) else []:
        if not isinstance(p, dict):
            continue
        text = re.sub(r"\s+", " ", str(p.get("point") or "")).strip()[:POINT_MAX_CHARS]
        nodes = [str(x).strip().strip("[]") for x in (p.get("nodes") or []) if str(x).strip().strip("[]") in ids]
        if not text or not nodes:   # 没对上节点的测试点不收：多半是模型自己加的，脑图里没有
            continue
        first = ids[nodes[0]]
        pr = normalize_priority(str(p.get("priority") or ""))
        points.append({"module": _clean_module(p.get("module"), _path(first) or [first["title"]]), "point": text,
                       "detail": str(p.get("detail") or "").strip()[:DETAIL_MAX_CHARS],
                       "priority": pr if pr in ("P0", "P1", "P2", "P3") else "", "nodes": nodes})
    for s in (data.get("skipped") or []) if isinstance(data, dict) else []:
        nid = str((s.get("node") if isinstance(s, dict) else s) or "").strip().strip("[]")
        if nid in ids:
            skipped.append({"node": nid, "title": ids[nid]["title"],
                            "reason": str(s.get("reason") or "")[:120] if isinstance(s, dict) else ""})
    return {"points": points, "skipped": skipped}


def _unaccounted(units: list[dict], used: set[str]) -> list[dict]:
    """没有去向的最上层子树：自己、上级、下级都没被引用 / 标为跳过。"""
    out: list[dict] = []

    def visit(node: dict) -> None:
        if node["id"] in used:
            return
        if not any(n["id"] in used for n in _walk(node)):
            out.append(node)
            return
        for c in node["children"]:
            visit(c)

    for u in units:
        visit(u)
    return out


def _fallback_points(node: dict) -> list[dict]:
    """模型没整理到的子树按原文补：叶子、或下面只有一两层的节点算一条（下级原文作 detail），再深的往下走。"""
    depth = max((len(_path(n)) for n in _walk(node)), default=0) - len(_path(node))
    if node["children"] and depth > 2:
        return [p for c in node["children"] for p in _fallback_points(c)]
    detail = "\n".join(outline_of(c, 0) for c in node["children"])
    detail = re.sub(r"\[n\d+\] ", "", detail)
    if node["notes"]:
        detail = f"备注：{node['notes']}\n{detail}".strip()
    return [{"module": "/".join(_path(node)) or "未分组", "point": node["title"][:POINT_MAX_CHARS] or "（无标题节点）",
             "detail": detail[:DETAIL_MAX_CHARS], "priority": node["priority"], "nodes": [node["id"]], "fallback": True}]


async def organize_xmind(llm, roots: list[dict], model: str | None = None, on_progress=None) -> dict:
    """整张脑图 → 测试点。返回 {points: [{module, point, detail, priority, nodes, fallback?}], skipped, stats}。
    全部分块都失败时抛出最后一个错误（多半是模型不可用）；部分失败的按原文补入并计入 stats.failed_chunks。"""
    units = [u for r in roots for c in r["children"] for u in _units(c, CHUNK_CHARS)]
    order = {n["id"]: i for i, n in enumerate(n for r in roots for n in _walk(r))}
    points: list[dict] = []
    skipped: list[dict] = []
    failed = 0
    last_error: Exception | None = None

    async def run(todo: list[dict], round_no: int) -> None:
        nonlocal failed, last_error
        chunks = chunks_of(todo)
        done = 0
        if on_progress:
            on_progress(done, len(chunks), round_no)

        async def one(chunk):
            nonlocal done
            try:
                return await _organize_chunk(llm, chunk, model)
            except Exception as e:   # 单块故障不拖垮整份：记下来，这一块走补入
                logger.warning("脑图整理一块失败（{} 个节点）：{}", sum(1 for u in chunk for _ in _walk(u)), e)
                return e
            finally:
                done += 1
                if on_progress:
                    on_progress(done, len(chunks), round_no)

        for res in await asyncio.gather(*[one(c) for c in chunks]):
            if isinstance(res, Exception):
                failed += 1
                last_error = res
            else:
                points.extend(res["points"])
                skipped.extend(res["skipped"])

    await run(units, 1)
    if not points and last_error is not None:
        raise last_error
    used = lambda: {n for p in points for n in p["nodes"]} | {s["node"] for s in skipped}  # noqa: E731
    missing = _unaccounted(units, used())
    if missing:   # 没有去向的再送一次（单独成块，模型不会被旁边的内容带偏）
        await run(missing, 2)
        missing = _unaccounted(units, used())
    fallback = [p for node in missing for p in _fallback_points(node)]
    points.extend(fallback)
    points.sort(key=lambda p: order.get(p["nodes"][0], 0))   # 按脑图里的先后排
    nodes = [n for r in roots for c in r["children"] for n in _walk(c)]
    stats = {"nodes": len(nodes), "leaves": sum(1 for n in nodes if not n["children"]), "points": len(points),
             "fallback": len(fallback), "skipped": len(skipped), "failed_chunks": failed}
    logger.info("脑图整理成测试点：{} 个节点（叶子 {}）→ {} 条测试点（按原文补入 {}，跳过 {} 个说明性节点，失败分块 {}）",
                stats["nodes"], stats["leaves"], stats["points"], stats["fallback"], stats["skipped"], failed)
    return {"points": points, "skipped": skipped, "stats": stats}
