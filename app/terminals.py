"""端（终端 / 系统面）的定义与判定：PC/H5 通用 / PC / H5 / 游戏后台管理 / 商户后台 / 通用 / 端到端 / 其他。

一份需求通常同时写了几个端（H5 用户侧、活动运营的游戏后台、商户管理后台），提取完要按端汇总看总需求，拆解出的测试点要按端
分列表审核、按端单独生成用例、按端单独导出。

**有哪些端由需求提取时从文档里识别**：模型先看这份整理稿涉及哪几个端，再把顶层章节归进去。文档里的端就是端清单里的某一个时
用清单的 key（h5 / game_admin / merchant_admin，跨需求口径一致、关键词兜底也认）；清单里没有的（荷官端、大屏、开放接口……）
按文档里的叫法新建——**文档自有的端，名称即 key**，随整理稿的「章节 → 端」存、随任务的测试点走，不需要任何配置。

端的判定分三层：
1. 需求提取时模型识别端并按整理稿的顶层章节（文件夹 / 页面）归端（Prompt `terminal_classify`），人可在提取页改、也可新建端；
2. 任务拆解时模块名按整理稿章节对回章节的端（模块名就是「文件夹-页面-区块」）；
3. 都对不上的按名字关键词兜底（只认端清单里的端），再兜不住的记「其他」。
**PC 与 H5 大体相同的需求只出一份**（2026-12）：前台同时有 PC 和 H5 时，两端相同的规则归「PC/H5 通用」（pc_h5）——测试点 / 用例只有
一份；只有某一端才有的归 PC 或 H5，各自单独审核、生成、导出。两种写法都认：
- 只写一遍（章节同时适用两端）：章节归 pc_h5，点里只点名一个端的（「PC 端显示…」）归该端特有；
- PC、H5 各写一遍：拆解后把两端内容相同的测试点合并成一条 pc_h5（被合并的那条留在 merged_from 里可查），剩下的才是各端特有。
见 share_client_points。

端清单（已知的端）可用 config/terminals.yaml 覆盖（key / label / keywords），没有就用内置三端；它只是识别时的参考与兜底，不是上限。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

E2E = "e2e"
COMMON = "common"
OTHER = "other"

PC = "pc"
H5 = "h5"
PC_H5 = "pc_h5"

_BUILTIN: list[dict] = [
    {"key": PC_H5, "label": "PC/H5 通用",
     "keywords": ["pc/h5", "h5/pc", "pc&h5", "h5&pc", "pc、h5", "h5、pc", "pc和h5", "h5和pc", "pc与h5", "h5与pc", "pc+h5", "h5+pc",
                  "双端", "多端通用"]},
    {"key": PC, "label": "PC", "keywords": ["pc", "pc端", "web端", "网页端", "网页版", "电脑端", "桌面端"]},
    {"key": "h5", "label": "H5",
     "keywords": ["h5", "前台", "用户端", "用户侧", "玩家端", "玩家侧", "会员端", "移动端", "手机端", "app", "小程序", "客户端", "游戏端",
                  "游戏大厅", "大厅", "活动页", "活动入口", "c端", "前端页面"]},
    {"key": "game_admin", "label": "游戏后台管理",
     "keywords": ["游戏后台", "活动运营后台", "运营后台", "总后台", "平台后台", "游戏管理", "运营管理", "活动后台", "后台管理", "管理后台",
                  "活动配置", "活动设置管理", "派奖", "风控后台"]},
    {"key": "merchant_admin", "label": "商户后台",
     "keywords": ["商户后台", "商户管理后台", "商户端", "商户管理", "商户侧", "商家后台", "代理后台", "租户后台", "商户报表", "会员管理/商户管理"]},
]
_FIXED: list[dict] = [
    {"key": COMMON, "label": "通用",
     "keywords": ["需求说明", "需求背景", "需求概述", "版本记录", "更新记录", "修订记录", "变更记录", "功能清单", "术语", "总体说明", "概述", "通用规则", "公共规则"]},
    {"key": E2E, "label": "端到端", "keywords": ["端到端"]},
    {"key": OTHER, "label": "其他", "keywords": []},
]

_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "terminals.yaml"

CUSTOM_NAME_MAX = 16             # 文档自有的端：名称上限（名称即 key，会进筛选按钮、导出文件名与 URL 参数）
MAX_CUSTOM_TERMINALS = 8         # 一份整理稿最多认几个文档自有的端（端是系统面不是功能模块，再多就是模型把页面当端了）
_FIXED_KEYS = (COMMON, E2E, OTHER)
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_UNKNOWN_NAMES = {"未知", "不确定", "不明", "无", "暂无", "其它", "none", "null", "unknown", "n/a", "-", "—"}


@lru_cache(maxsize=1)
def terminals() -> list[dict]:
    """端的清单（业务端在前、通用 / 端到端 / 其他固定在后）。config/terminals.yaml 存在且合法时覆盖业务端。"""
    items = _BUILTIN
    if _CONFIG_PATH.exists():
        try:
            import yaml

            raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
            got = raw.get("terminals") if isinstance(raw, dict) else raw
            parsed = []
            for t in got or []:
                if not isinstance(t, dict) or not str(t.get("key") or "").strip():
                    continue
                key = str(t["key"]).strip()
                if key in (COMMON, E2E, OTHER):
                    continue
                parsed.append({"key": key, "label": str(t.get("label") or key).strip(),
                               "keywords": [str(k).strip() for k in (t.get("keywords") or []) if str(k).strip()]})
            if parsed:
                items = parsed
        except Exception:  # 配置写坏了退回内置，不影响启动
            items = _BUILTIN
    return [dict(t) for t in items] + [dict(t) for t in _FIXED]


def business_terminals() -> list[dict]:
    """要人审核 / 生成 / 导出的业务端（不含通用 / 端到端 / 其他）。"""
    return [t for t in terminals() if t["key"] not in (COMMON, E2E, OTHER)]


def terminal_keys() -> list[str]:
    return [t["key"] for t in terminals()]


def label_of(key: str | None) -> str:
    key = key or OTHER
    return next((t["label"] for t in terminals() if t["key"] == key), key)


def valid_key(key: str | None) -> str | None:
    """端清单里的 key（不含文档自有的端）。"""
    key = (key or "").strip()
    return key if key in terminal_keys() else None


def _label_norm(text: str) -> str:
    """名称比对口径：不分大小写、忽略空白与末尾的「端」字（「H5 端」= H5）。"""
    s = re.sub(r"\s+", "", str(text or "")).lower()
    return s[:-1] if len(s) > 1 and s.endswith("端") else s


def resolve_key(value) -> str | None:
    """模型 / 人写的端 → 端 key。端清单里的 key 或名称对回清单；「未知」之类记其他；其余当文档自有的端——名称即 key
    （去掉不能进文件名的字符，超过 CUSTOM_NAME_MAX 个字的不认）。空值返回 None。"""
    if not isinstance(value, (str, int, float)):
        return None
    raw = " ".join(str(value).split())
    if not raw:
        return None
    allt = terminals()
    for t in allt:
        if raw.lower() == t["key"].lower():
            return t["key"]
    norm = _label_norm(raw)
    for t in allt:
        if norm == _label_norm(t["label"]):
            return t["key"]
    if raw.lower() in _UNKNOWN_NAMES:
        return OTHER
    name = " ".join(_BAD_NAME_CHARS.sub(" ", raw).split())
    if not name or len(name) > CUSTOM_NAME_MAX:
        return None
    return name


def is_custom(key: str | None) -> bool:
    """文档自有的端（不在端清单里）。"""
    return bool(key) and key not in terminal_keys()


def _stored(value) -> str | None:
    """库里存的端：非空字符串原样认（文档自有的端名称即 key，写入时已经过 resolve_key）。"""
    return value.strip() or None if isinstance(value, str) else None


def order_keys(keys: Iterable[str]) -> list[str]:
    """端的展示顺序：端清单里的业务端 → 文档自有的端（按出现先后）→ 通用 / 端到端 / 其他。"""
    seen = list(dict.fromkeys(k for k in keys if k))
    known = terminal_keys()
    return ([k for k in known if k in seen and k not in _FIXED_KEYS] + [k for k in seen if k not in known]
            + [k for k in _FIXED_KEYS if k in seen])


def _rank(key: str) -> int:
    """票数相同时谁优先：业务端按清单顺序，文档自有的端次之，通用 / 端到端 / 其他最后。"""
    known = terminal_keys()
    if key in _FIXED_KEYS:
        return len(known) + 1 + _FIXED_KEYS.index(key)
    return known.index(key) if key in known else len(known)


def terminal_options(extra: Iterable[str] = (), with_e2e: bool = True) -> list[dict]:
    """可选的端 [{key, label}]：端清单 + extra 里文档自有的端（插在业务端之后）。"""
    return [{"key": k, "label": label_of(k)} for k in order_keys([*terminal_keys(), *extra]) if with_e2e or k != E2E]


_PRIORITY = ("merchant_admin", "game_admin")   # 「商户管理后台」含「管理后台」、「游戏后台-大厅配置」含「大厅」：后台类先判


def classify_name(text: str) -> str | None:
    """按名字关键词判端：商户后台 › 游戏后台 › H5 › 通用（「商户管理后台」含「管理后台」，先判商户）。
    对不上返回 None（调用方决定兜底到哪）。匹配不分大小写；名字里的「/ - ›」分段只是分隔符。"""
    s = (text or "").strip().lower()
    if not s:
        return None
    allt = terminals()
    ends = end_mentions(s) if shared_ready() else set()
    if ends == {PC, H5}:   # 名字里两个端都点了：两端共用的章节
        return PC_H5

    def _hit(t: dict) -> bool:
        for kw in t["keywords"]:
            k = kw.lower()
            if not k:
                continue
            if k.isascii() and k.isalnum():
                if re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", s):
                    return True
            elif k in s:
                return True
        return False

    for t in [t for k in _PRIORITY for t in allt if t["key"] == k]:   # 后台类先判（后台名字里带 PC 的仍是后台）
        if _hit(t):
            return t["key"]
    if len(ends) == 1:     # 「Web 端 / 个人中心」「移动端首页」这类写法不一的端名
        return next(iter(ends))
    for t in [t for t in allt if t["key"] not in (*_PRIORITY, COMMON, E2E, OTHER)] + [t for t in allt if t["key"] == COMMON]:
        if _hit(t):
            return t["key"]
    return None


# ---- PC 与 H5：相同的只出一份 ----

_PC_RE = re.compile(r"(?<![a-z0-9])pc(?![a-z0-9])|web\s*端|网页端|网页版|电脑端|电脑版|桌面端")
_H5_RE = re.compile(r"(?<![a-z0-9])h5(?![a-z0-9])|移动端|手机端|手机版|(?<![a-z0-9])wap(?![a-z0-9])|触屏版")
_END_WORDS_RE = re.compile(r"(?<![a-z0-9])(?:pc|h5|wap)(?![a-z0-9])\s*(?:端|版|页面)?|web\s*端|网页端|网页版|电脑端|电脑版|桌面端|移动端|手机端|手机版|触屏版")
SHARE_TEXT_SIM = 0.8             # 两端测试点文本（去掉端的字样后）相似到这个程度算同一条
SHARE_TEXT_SIM_SAME_MODULE = 0.62   # 所在页面 / 区块相同（模块名去掉章节前缀后一致）时放宽到这个值


def shared_ready() -> bool:
    """端清单里 PC、H5、PC/H5 通用三个都在（config/terminals.yaml 覆盖后没有它们就不做通用 / 特有的拆分）。"""
    keys = terminal_keys()
    return PC in keys and H5 in keys and PC_H5 in keys


def end_mentions(text) -> set[str]:
    """一段文字里点名了哪个前台端：{pc} / {h5} / {pc, h5} / 空。"""
    s = str(text or "").lower()
    out = set()
    if _PC_RE.search(s):
        out.add(PC)
    if _H5_RE.search(s):
        out.add(H5)
    return out


def _strip_end_words(text) -> str:
    return _END_WORDS_RE.sub("", str(text or "").lower())


def _module_tail(module: str, sections: dict[str, str] | None, titles: list[str] | None) -> str:
    """模块名去掉「需求标题-」与章节键前缀后的部分（「PC端-登录页-账号登录」→「登录页-账号登录」），用来比对两端是不是同一个页面 / 区块。"""
    name = (module or "").strip()
    for title in titles or []:
        if title and name.startswith(f"{title}-"):
            name = name[len(title) + 1:]
            break
    best = ""
    for key in sections or {}:
        if key and (name == key or name.startswith(f"{key}-")) and len(key) > len(best):
            best = key
    tail = name[len(best):].lstrip("-") if best else name
    return re.sub(r"[\s\-—_/›>]+", "", _strip_end_words(tail))


def share_client_points(analysis: dict | None) -> dict:
    """PC 与 H5 相同的测试点只留一份（归「PC/H5 通用」），各端特有的留在各自的端。幂等：处理过的点记在
    analysis["shared_terminals"]["checked"]，再次调用只看新增的点；人工审过（通过 / 驳回 / 锁定）的点不动。

    一、只写一遍：端是 pc_h5 的点，文字里只点名一个端 → 归该端（「PC 端列表每页 20 条」是 PC 特有）；两端都提或都没提的留在通用。
    二、各写一遍：PC 的点与 H5 的点去掉端的字样后文本相似（同页面 / 区块时放宽）→ 留 PC 那条改归通用，H5 那条并进它的 merged_from。

    返回本次的 {"merged": n, "pc_only": n, "h5_only": n}（没做任何事返回空 dict）。"""
    if not analysis or not shared_ready():
        return {}
    from app.tasks.points import similarity

    modules = analysis.get("test_points") or []
    state = analysis.get("shared_terminals") if isinstance(analysis.get("shared_terminals"), dict) else {}
    checked = set(state.get("checked") or [])
    rules = analysis.get("terminal_rules") or {}
    sections, titles = rules.get("sections") or {}, rules.get("titles") or []

    def _open(p: dict) -> bool:   # 还没人工处理过、可以由程序调整端的点
        return (p.get("source") != E2E and (p.get("status") or "pending") == "pending" and not p.get("locked"))

    fresh: list[str] = []
    moved = {PC: 0, H5: 0}
    by_end: dict[str, list[tuple[dict, dict]]] = {PC: [], H5: []}
    for entry in modules:
        for p in entry.get("points") or []:
            if not isinstance(p, dict) or not p.get("tp_id"):
                continue
            tp, term = str(p["tp_id"]), point_terminal(p)
            if term not in (PC, H5, PC_H5):
                continue
            is_new = tp not in checked
            if is_new:
                fresh.append(tp)
            if term == PC_H5:
                if is_new and _open(p) and not p.get("merged_from"):
                    ends = end_mentions(p.get("point"))
                    if len(ends) == 1:
                        end = next(iter(ends))
                        p["terminal"] = end
                        moved[end] += 1
                continue
            if _open(p):
                by_end[term].append((entry, p))

    # 各写一遍：PC × H5 配对（至少一边是新点），分数高的先配，一条只配一次
    cands: list[tuple[float, int, int]] = []
    tails = {id(e): _module_tail(str(e.get("module") or ""), sections, titles) for e, _ in by_end[PC] + by_end[H5]}
    texts = {id(p): _strip_end_words(p.get("point")) for _, p in by_end[PC] + by_end[H5]}
    for i, (pe, pp) in enumerate(by_end[PC]):
        for j, (he, hp) in enumerate(by_end[H5]):
            if str(pp["tp_id"]) in checked and str(hp["tp_id"]) in checked:
                continue
            if (pp.get("dimension") or "") and (hp.get("dimension") or "") and pp["dimension"] != hp["dimension"]:
                continue
            sim = similarity(texts[id(pp)], texts[id(hp)])
            same_mod = bool(tails[id(pe)]) and tails[id(pe)] == tails[id(he)]
            if sim >= SHARE_TEXT_SIM or (same_mod and sim >= SHARE_TEXT_SIM_SAME_MODULE):
                cands.append((sim + (0.2 if same_mod else 0.0), i, j))
    used_pc: set[int] = set()
    used_h5: set[int] = set()
    merged = 0
    for _, i, j in sorted(cands, key=lambda x: (-x[0], x[1], x[2])):
        if i in used_pc or j in used_h5:
            continue
        used_pc.add(i)
        used_h5.add(j)
        (_, pp), (he, hp) = by_end[PC][i], by_end[H5][j]
        pp["terminal"] = PC_H5
        pp.setdefault("merged_from", []).append({k: v for k, v in {
            "terminal": H5, "tp_id": hp.get("tp_id"), "module": str(he.get("module") or ""), "point": hp.get("point"),
            "ref": hp.get("ref"), "basis": hp.get("basis")}.items() if v})
        he["points"] = [x for x in he.get("points") or [] if x is not hp]
        merged += 1
    if merged:
        analysis["test_points"] = [e for e in modules if e.get("points")]
    if not (fresh or merged or moved[PC] or moved[H5]):
        return {}
    analysis["shared_terminals"] = {
        "merged": int(state.get("merged") or 0) + merged,
        "pc_only": int(state.get("pc_only") or 0) + moved[PC],
        "h5_only": int(state.get("h5_only") or 0) + moved[H5],
        "checked": sorted(checked | set(fresh)),
    }
    return {"merged": merged, "pc_only": moved[PC], "h5_only": moved[H5]}


# ---- 整理稿：顶层章节 → 端 ----


def section_key(sec: dict) -> str:
    """整理稿顶层章节的键：有文件夹分组的用文件夹名，否则页面名（与 outline_from_headings 生成的模块名前缀一致）。"""
    return str(sec.get("group") or sec.get("title") or "").strip()


def top_sections(outline: list[dict]) -> list[dict]:
    """把页面级大纲按顶层章节归并：[{key, no, title, group, pages: [{no, title, blocks, items}], blocks, items}]。"""
    out: list[dict] = []
    index: dict[str, dict] = {}
    for sec in outline or []:
        key = section_key(sec)
        if not key:
            continue
        blocks = sec.get("blocks") or []
        items = sum(_block_items(b) for b in blocks)
        top = index.get(key)
        if top is None:
            top = {"key": key, "no": str(sec.get("gno") or sec.get("no") or ""), "title": key, "group": bool(sec.get("group")),
                   "pages": [], "blocks": 0, "items": 0}
            index[key] = top
            out.append(top)
        top["pages"].append({"no": str(sec.get("no") or ""), "title": str(sec.get("title") or ""), "blocks": len(blocks), "items": items})
        top["blocks"] += len(blocks)
        top["items"] += items
    return out


def _block_items(block: dict) -> int:
    """区块里的条目数：按行类型算（表格 / 流程行按 ids，示例图按说明 + 文案，其余一行一条），接口层级与成稿层级两种行结构都认。"""
    n = 0
    for r in block.get("rows") or []:
        if not isinstance(r, dict):
            continue
        t = r.get("t")
        many = r.get("ids") if r.get("ids") is not None else r.get("items")
        if t in ("table", "flow"):
            n += len(many or [])
        elif t == "example":
            n += 1 + len(many or [])
        else:
            n += 1
    return n


def section_terminals(outline: list[dict], overrides: dict | None = None) -> dict[str, str]:
    """每个顶层章节的端：先看模型 / 人工给的 overrides（章节键 → 端，含文档自有的端），没有的按关键词判，再没有的记「其他」。"""
    overrides = overrides or {}
    out: dict[str, str] = {}
    for top in top_sections(outline):
        key = top["key"]
        t = _stored(overrides.get(key))
        if t == E2E:   # 端到端是跨端场景点的归属，章节不归它
            t = None
        if t is None:
            t = classify_name(key) or next((classify_name(p["title"]) for p in top["pages"] if classify_name(p["title"])), None) or OTHER
        out[key] = t
    return out


def terminal_summary(outline: list[dict], overrides: dict | None = None) -> dict:
    """按端汇总：每个端有哪些章节 / 页面、多少区块与条目，以及总计。只列有内容的端，顺序见 order_keys。"""
    tops = top_sections(outline)
    terms = section_terminals(outline, overrides)
    groups: dict[str, list[dict]] = {}
    for top in tops:
        groups.setdefault(terms.get(top["key"], OTHER), []).append(top)
    rows = []
    for k in order_keys(groups):
        secs = groups[k]
        rows.append({"key": k, "label": label_of(k), "custom": is_custom(k), "sections": [dict(s, terminal=k) for s in secs],
                     "pages": sum(len(s["pages"]) for s in secs), "blocks": sum(s["blocks"] for s in secs),
                     "items": sum(s["items"] for s in secs)})
    total = {"sections": len(tops), "pages": sum(len(s["pages"]) for s in tops),
             "blocks": sum(s["blocks"] for s in tops), "items": sum(s["items"] for s in tops)}
    return {"terminals": rows, "total": total}


def extraction_section_terminals(extraction: dict | None) -> dict[str, str]:
    """一份整理稿（有逐条结构）的章节 → 端；没有逐条结构返回空。"""
    ex = extraction or {}
    if not ex.get("modules"):
        return {}
    from app.agents.extraction import extraction_outline

    return section_terminals(extraction_outline(ex["modules"]), ex.get("terminals") or {})


# ---- 任务：模块 / 测试点 / 用例 → 端 ----


def terminal_of_module(name: str, sections: dict[str, str] | None = None, titles: list[str] | None = None) -> str:
    """模块名对端：先去掉多需求合并时的「需求标题-」前缀，再按整理稿章节键最长前缀匹配（「活动运营后台-活动列表-基本配置」对「活动运营后台」），
    对不上按关键词，再对不上「其他」。"""
    name = (name or "").strip()
    bare = name
    for title in titles or []:
        if title and name.startswith(f"{title}-"):
            bare = name[len(title) + 1:]
            break
    best = ""
    for key, term in (sections or {}).items():
        if not key:
            continue
        for cand in (bare, name):
            if (cand == key or cand.startswith(f"{key}-")) and len(key) > len(best):
                best = key
    if best:
        return sections[best]
    return classify_name(bare) or classify_name(name) or OTHER


def fill_point_terminals(analysis: dict | None, force: bool = False) -> int:
    """给拆解结果里没有端的测试点补上端（幂等）；端到端场景点固定「端到端」。返回补了几条。
    规则来自 analysis["terminal_rules"] = {sections: 章节 → 端, titles: 多需求标题}（任务从需求发起时写入；上传路径为空只按关键词）。"""
    if not analysis:
        return 0
    rules = analysis.get("terminal_rules") or {}
    sections, titles = rules.get("sections") or {}, rules.get("titles") or []
    n = 0
    for entry in analysis.get("test_points") or []:
        module = str(entry.get("module") or "")
        mod_term: str | None = None
        for p in entry.get("points") or []:
            if not isinstance(p, dict):
                continue
            if p.get("source") == E2E:
                want = E2E
            else:
                if mod_term is None:
                    mod_term = terminal_of_module(module, sections, titles)
                want = mod_term
            if force or not _stored(p.get("terminal")):
                if p.get("terminal") != want:
                    n += 1
                p["terminal"] = want
    return n


def _guessed(analysis: dict | None) -> bool:
    """这个任务的端是不是只按模块名关键词猜的（没有整理稿章节 → 端的规则：导入的用例 / 脑图、直接上传文档发起的任务）。"""
    return not ((analysis or {}).get("terminal_rules") or {}).get("sections")


def fill_link_terminals(analysis: dict | None, link_terms: dict[str, str]) -> int:
    """测试点的端跟随所在文档模块归属的项目模块所在的端。返回改了几条。

    左侧模块树的计数按归属算在某个端下面，测试点自己的端要是另一个，选了端就什么都看不到。导入的用例 / 脑图没有需求文档，
    端只能按模块名关键词猜（「H5/后台配置」会猜成后台，自己起名的端猜不出来是「其他」），所以：
    - 端是猜的任务（见 _guessed）：有归属的一律按归属模块所在的端；
    - 端来自整理稿章节的任务：只补没识别出来（「其他」）的。
    link_terms = {文档模块名: 归属模块所在的端}（没归属、或归属的模块不在任何端下面的不在里面）。
    这样定的端记 terminal_from="link"，归属变了跟着变、归属没了退回按模块名判定；端到端场景、人工改过端的（terminal_from="manual"）不动。"""
    if not analysis:
        return 0
    rules = analysis.get("terminal_rules") or {}
    guessed = _guessed(analysis)
    n = 0
    for entry in analysis.get("test_points") or []:
        module = str(entry.get("module") or "")
        want = link_terms.get(module.strip())
        for p in entry.get("points") or []:
            if not isinstance(p, dict) or p.get("source") == E2E or p.get("terminal_from") == "manual":
                continue
            linked = p.get("terminal_from") == "link"
            if want and (linked or guessed or point_terminal(p) == OTHER):
                if p.get("terminal") != want or not linked:
                    p["terminal"], p["terminal_from"] = want, "link"
                    n += 1
            elif linked:
                p["terminal"] = terminal_of_module(module, rules.get("sections") or {}, rules.get("titles") or [])
                p.pop("terminal_from", None)
                n += 1
    return n


def own_terminal(p: dict) -> str:
    """测试点自己的端：按归属补上的不算（给归属的自动对应用，免得自己依赖自己）。"""
    return OTHER if p.get("terminal_from") == "link" else point_terminal(p)


def point_terminal(p: dict) -> str:
    return _stored(p.get("terminal")) or (E2E if p.get("source") == E2E else OTHER)


def task_terminal_keys(analysis: dict | None) -> list[str]:
    """这个任务用到的端（整理稿章节的端 + 测试点上的端），含文档自有的端；顺序见 order_keys。"""
    analysis = analysis or {}
    keys = [t for t in ((analysis.get("terminal_rules") or {}).get("sections") or {}).values() if isinstance(t, str)]
    for entry in analysis.get("test_points") or []:
        for p in entry.get("points") or []:
            if isinstance(p, dict) and _stored(p.get("terminal")):
                keys.append(p["terminal"].strip())
    return order_keys(keys)


def task_terminal(analysis: dict | None, key: str | None) -> str | None:
    """接口传来的端在这个任务里认不认：端清单里的 key，或任务用到的文档自有的端。"""
    key = (key or "").strip()
    if not key:
        return None
    return key if key in terminal_keys() or key in task_terminal_keys(analysis) else None


def module_terminals(modules: list[dict], own: bool = False) -> dict[str, str]:
    """每个模块的端：取模块内测试点的多数端（人工把个别点改到别的端不影响模块归属）。own=True 时按归属补上的端不算。"""
    out: dict[str, str] = {}
    for entry in modules or []:
        counts: dict[str, int] = {}
        for p in entry.get("points") or []:
            if isinstance(p, dict):
                t = own_terminal(p) if own else point_terminal(p)
                counts[t] = counts.get(t, 0) + 1
        if counts:
            out[str(entry.get("module") or "")] = max(counts, key=lambda k: (counts[k], -_rank(k)))
    return out


def filter_modules(modules: list[dict], terminal: str | None) -> list[dict]:
    """只留某个端的测试点（模块结构不变，空模块去掉）；terminal 为空返回原列表。"""
    if not terminal:
        return modules
    out = []
    for entry in modules or []:
        pts = [p for p in entry.get("points") or [] if isinstance(p, dict) and point_terminal(p) == terminal]
        if pts:
            out.append({**entry, "points": pts})
    return out


def point_terminal_stats(modules: list[dict], generated: set[str] | None = None) -> list[dict]:
    """按端统计测试点：总数 / 待审核 / 已通过 / 已驳回 / 已生成用例 / 已通过但未生成。只列有测试点的端。"""
    generated = generated or set()
    stats: dict[str, dict] = {}
    for entry in modules or []:
        for p in entry.get("points") or []:
            if not isinstance(p, dict):
                continue
            t = point_terminal(p)
            s = stats.setdefault(t, {"key": t, "label": label_of(t), "total": 0, "pending": 0, "approved": 0, "rejected": 0,
                                     "generated": 0, "pending_generation": 0, "modules": 0})
            s["total"] += 1
            st = p.get("status") or "pending"
            s[st if st in ("approved", "rejected") else "pending"] += 1
            tp = str(p.get("tp_id") or "")
            if tp and tp in generated:
                s["generated"] += 1
            elif st == "approved":
                s["pending_generation"] += 1
    for entry in modules or []:
        seen = {point_terminal(p) for p in entry.get("points") or [] if isinstance(p, dict)}
        for t in seen:
            if t in stats:
                stats[t]["modules"] += 1
    return [stats[k] for k in order_keys(stats)]


def case_terminal(case: dict, point_terms: dict[str, str], module_terms: dict[str, str]) -> str:
    """用例的端：来源测试点的多数端 › 所属模块的端 › 模块名关键词 › 其他。"""
    counts: dict[str, int] = {}
    for tp in case.get("point_ids") or []:
        t = point_terms.get(str(tp))
        if t:
            counts[t] = counts.get(t, 0) + 1
    if counts:
        return max(counts, key=lambda k: (counts[k], -_rank(k)))
    module = str(case.get("module") or "")
    if module in module_terms:
        return module_terms[module]
    return classify_name(module) or OTHER


def case_terminals(record, link_terms: dict[str, str] | None = None, own: bool = False) -> dict[str, str]:
    """任务里每条用例的端 {uid: 端}。link_terms 给了（{文档模块名: 归属模块所在的端}）时，用例的端跟随归属模块所在的端
    （规则同 fill_link_terminals：端是猜的任务一律跟，端来自整理稿的只补「其他」）；
    own=True 时按归属补上的端不算。"""
    modules = (record.analysis or {}).get("test_points") or []
    of = own_terminal if own else point_terminal
    point_terms = {str(p.get("tp_id")): of(p) for e in modules for p in e.get("points") or []
                   if isinstance(p, dict) and p.get("tp_id")}
    mod_terms = module_terminals(modules, own=own)
    guessed = _guessed(record.analysis)
    out: dict[str, str] = {}
    for c in (record.result or {}).get("cases") or []:
        uid = str(c.get("uid") or "")
        if uid:
            t = case_terminal(c, point_terms, mod_terms)
            if link_terms and t != E2E and (t == OTHER or guessed):
                t = link_terms.get(str(c.get("module") or "").strip()) or t
            out[uid] = t
    return out
