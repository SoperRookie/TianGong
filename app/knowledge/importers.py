"""历史用例 / 历史缺陷入库（F-7-2）：Excel/CSV/XMind 存量用例 → 测试用例库；禅道 / Jira 导出的缺陷表 → 历史缺陷库。

与导出器（app/exporters）互为镜像：表格列名复用模板识别的启发式映射
（app/templates/custom.py），XMind 按团队模板层级解析（优先级在节点 labels、
前置条件在用例节点 notes）。每条用例渲染为一个独立检索切片。
"""

import csv
import io
import json
import re
import zipfile
from pathlib import Path

from openpyxl import load_workbook

from app.templates.custom import _map_canonical

_PRIORITY_RE = re.compile(r"^[Pp]([0-9])$")
# 禅道 / TestLink 等的数字优先级：1 最高 → P0；文字档位 高/中/低
_NUMERIC_PRIORITY = {"1": "P0", "2": "P1", "3": "P2", "4": "P3"}

# 步骤/预期列中的行前编号："1. xxx" / "1、xxx" / "1) xxx" / 禅道分组子步骤 "1.1 xxx"
_STEP_NO_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)+\s+|\d+\s*[.、)．]\s*)")
_HTML_BR_RE = re.compile(r"<br\s*/?>", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_cell(value) -> str:
    """单元格文本规范化：禅道导出的步骤/预期含 <br /> 换行与 HTML 标签；数字单元格去掉 .0。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value)
    if "<" in text:
        text = _HTML_TAG_RE.sub("", _HTML_BR_RE.sub("\n", text))
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


class CaseImportError(ValueError):
    pass


def normalize_priority(value: str) -> str:
    """优先级归一：大写；P4 及以上并入 P3（2026-07-10 四级决策）；
    数字 1–4（禅道等）对应 P0–P3；其余（含自定义模板的文字档位）原样保留。"""
    value = _clean_cell(value).upper()
    if value in _NUMERIC_PRIORITY:
        return _NUMERIC_PRIORITY[value]
    m = _PRIORITY_RE.match(value)
    if m and int(m.group(1)) > 3:
        return "P3"
    return value


def parse_cases_file(path: str | Path) -> list[dict]:
    """按扩展名解析存量用例文件，返回规范化用例字典列表。"""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".xmind":
        return _parse_xmind(path)
    if suffix in (".xlsx", ".csv", ".xls", ".html", ".htm"):
        return _rows_to_cases(_table_rows(path), _shown(path))
    raise CaseImportError(f"不支持的用例文件格式 {suffix}，当前支持: .xlsx / .csv / .xmind / 禅道导出的 .xls")


# ---- 历史缺陷（禅道 / Jira / TAPD 等导出表）----

_BUG_PATTERNS: list[tuple[str, list[str]]] = [
    ("bug_id", ["bug编号", "缺陷编号", "缺陷id", "bugid", "bug id", "问题编号", "issue key", "issuekey", "id", "编号", "key"]),
    ("module", ["所属模块", "功能模块", "模块", "组件", "component", "所属产品"]),
    ("title", ["bug标题", "缺陷标题", "缺陷名称", "标题", "概要", "summary", "主题", "问题描述", "问题"]),
    ("severity", ["严重程度", "严重级别", "严重性", "severity", "级别"]),
    ("priority", ["优先级", "priority"]),
    ("bug_type", ["bug类型", "缺陷类型", "类型", "issue type", "issuetype"]),
    ("steps", ["重现步骤", "复现步骤", "重现路径", "复现路径", "操作步骤", "步骤", "steps", "description", "描述"]),
    ("expected", ["预期结果", "期望结果", "预期"]),
    ("actual", ["实际结果", "实际情况", "实际"]),
    ("status", ["bug状态", "缺陷状态", "状态", "status"]),
    ("resolution", ["解决方案", "解决方式", "处理结果", "resolution", "根因", "原因分析"]),
    ("version", ["影响版本", "所属版本", "版本", "affects version", "affectsversion", "发现版本"]),
    ("created_at", ["创建日期", "创建时间", "created", "提交时间", "发现时间"]),
    ("created_by", ["创建者", "由谁创建", "提交人", "报告人", "reporter", "创建人"]),
]


def _map_bug(header: str) -> str:
    from app.templates.custom import _normalize

    normalized = _normalize(header)
    for canonical, patterns in _BUG_PATTERNS:
        if any(normalized == _normalize(p) or (len(normalized) > 1 and _normalize(p) in normalized) for p in patterns):
            return canonical
    return "custom"


def parse_bugs_file(path: str | Path) -> list[dict]:
    """解析缺陷导出表（xlsx / csv / 禅道 HTML 伪 xls），返回规范化缺陷字典列表。"""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".csv", ".xls", ".html", ".htm"):
        raise CaseImportError(f"不支持的缺陷文件格式 {suffix}，当前支持: .xlsx / .csv / 禅道导出的 .xls")
    return _rows_to_bugs(_table_rows(path), _shown(path))


def _rows_to_bugs(rows: list[list[str]], filename: str) -> list[dict]:
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        raise CaseImportError(f"{filename} 内容为空")
    headers = [str(h).strip() for h in rows[0]]
    mapping: dict[int, str] = {}
    used: set[str] = set()
    for i, h in enumerate(headers):
        if not h:
            continue
        canonical = _map_bug(h)
        if canonical != "custom" and canonical in used:
            continue
        mapping[i] = canonical
        used.add(canonical)
    if "title" not in used:
        raise CaseImportError(f"{filename} 表头未识别到缺陷标题列（首行表头: {[h for h in headers if h]}）")
    bugs = []
    for row in rows[1:]:
        record: dict = {}
        for i, canonical in mapping.items():
            if canonical == "custom" or i >= len(row):
                continue
            record[canonical] = _clean_cell(row[i])
        if not record.get("title"):
            continue
        if record.get("module"):
            record["module"] = record["module"].strip().strip("/").strip()
        if record.get("priority"):
            record["priority"] = normalize_priority(record["priority"])
        bugs.append(record)
    if not bugs:
        raise CaseImportError(f"{filename} 未解析到任何缺陷数据行")
    return bugs


def render_bug_chunk(bug: dict) -> str:
    """一条历史缺陷 → 一个检索切片：标题 + 模块 / 严重程度 / 版本 + 复现步骤 + 预期与实际 + 解决方案。"""
    head = [f"模块：{bug.get('module', '')}"]
    for key, label in (("severity", "严重程度"), ("priority", "优先级"), ("bug_type", "类型"),
                       ("version", "版本"), ("status", "状态"), ("bug_id", "编号")):
        if bug.get(key):
            head.append(f"{label}：{bug[key]}")
    lines = [f"【历史缺陷】{bug.get('title', '')}", " | ".join(head)]
    if bug.get("steps"):
        lines.append("复现步骤：\n" + bug["steps"].strip())
    if bug.get("expected"):
        lines.append(f"预期结果：{bug['expected']}")
    if bug.get("actual"):
        lines.append(f"实际结果：{bug['actual']}")
    if bug.get("resolution"):
        lines.append(f"解决方案 / 根因：{bug['resolution']}")
    return "\n".join(lines)


_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{8}_")


def _shown(path: Path) -> str:
    """提示里用的文件名：去掉上传落盘时加的随机前缀。"""
    return _UPLOAD_PREFIX_RE.sub("", path.name)


def _table_rows(path: Path) -> list[list[str]]:
    """xlsx / xls / csv → 二维文本表（首行为表头），用例与缺陷导入共用。

    表格按文件内容而不是扩展名读：扩展名是 .xlsx 的文件常常不是真的 xlsx——旧版 Excel（.xls）直接改了扩展名、
    系统导出的 HTML 表格或 CSV 起了个 .xlsx 的名字——原来这些一律报「不是有效的压缩文档」导不进来。"""
    from app.parsers.convert import sniff_real_format

    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _csv_rows(path)
    kind = sniff_real_format(path)
    if kind == "zip":
        return _xlsx_rows(path)
    if kind == "ole":           # 真正的旧版二进制 Excel：交 LibreOffice 转成 xlsx 再读
        return _xlsx_rows(_ole_to_xlsx(path))
    if kind == "html":          # 禅道旧版「导出 Excel」等：其实是 HTML 表格
        return _html_table_rows(path)
    if kind == "text" and suffix in (".xlsx", ".xls"):
        return _csv_rows(path)
    if suffix == ".xlsx":
        raise CaseImportError(
            f"{_shown(path)} 不是有效的 Excel 文件：内容既不是 xlsx / xls，也不是 CSV 或 HTML 表格，"
            "可能被加密软件加密过或文件已损坏；请用 Excel / WPS 打开后另存为 xlsx 或 csv 格式再导入")
    return _html_table_rows(path)


def _csv_rows(path: Path) -> list[list[str]]:
    from app.parsers.base import read_text_any

    text = read_text_any(path)
    head = text[:4096]
    delimiter = "\t" if head.count("\t") > head.count(",") else ","   # 另存为「文本（制表符分隔）」的也认
    return [[_clean_cell(c) for c in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _xlsx_rows(path: Path) -> list[list[str]]:
    """读 xlsx：取当前工作表；它的表头里认不出标题列时（当前表是说明页 / 空表），改取第一个认得出标题列的工作表。"""
    from app.parsers.base import ZIP_SUFFIXES, check_zip_safety

    if path.suffix.lower() not in ZIP_SUFFIXES:      # 内容是 xlsx、扩展名不是：安全检查按后缀判断，换个名字再查
        import shutil
        import tempfile

        renamed = Path(tempfile.mkdtemp(prefix="tg-import-")) / f"{path.stem}.xlsx"
        shutil.copyfile(path, renamed)
        try:
            return _xlsx_rows(renamed)
        finally:
            shutil.rmtree(renamed.parent, ignore_errors=True)
    check_zip_safety(path)
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, OSError) as e:
        raise CaseImportError(f"{_shown(path)} 打不开（{e}）；请用 Excel / WPS 打开后另存为 xlsx 或 csv 格式再导入")
    try:
        first: list[list[str]] | None = None
        for ws in sorted(wb.worksheets, key=lambda w: w is not wb.active):
            if hasattr(ws, "reset_dimensions"):
                ws.reset_dimensions()   # 有的工具导出的表范围信息不对（只写 A1），不重置就只能读到一格
            rows = [[_clean_cell(c) for c in row] for row in ws.iter_rows(values_only=True)]
            if first is None:
                first = rows
            head = next((r for r in rows if any(str(c).strip() for c in r)), [])
            if any(_header_field(str(h).strip()) == "title" for h in head if str(h).strip()):
                return rows
        return first or []
    finally:
        wb.close()


def _ole_to_xlsx(path: Path) -> Path:
    """旧版二进制 Excel（OLE2）→ xlsx。设了打开密码的 xlsx 也是这种文件头，单独提示。"""
    import shutil
    import tempfile

    from app.parsers.base import UnsupportedFormatError
    from app.parsers.convert import convert

    name = _shown(path)
    try:
        import olefile

        with olefile.OleFileIO(str(path)) as ole:
            encrypted = ole.exists("EncryptedPackage")
    except Exception:  # noqa: BLE001 - 读不出目录不影响后面的转换尝试
        encrypted = False
    if encrypted:
        raise CaseImportError(f"{name} 设了打开密码（或被加密软件加密），读不了；请去掉密码后另存为 xlsx 或 csv 格式再导入")
    src = Path(tempfile.mkdtemp(prefix="tg-import-")) / f"{path.stem}.xls"
    shutil.copyfile(path, src)
    try:
        return convert(src, "xlsx")
    except UnsupportedFormatError as e:
        raise CaseImportError(f"{name} 是旧版 Excel（.xls）格式，没能自动转换（{str(e)[:120]}）；"
                              "请用 Excel / WPS 打开后另存为 xlsx 或 csv 格式再导入") from None
    finally:
        shutil.rmtree(src.parent, ignore_errors=True)


def render_case_chunk(case: dict, with_id: bool = True) -> str:
    """将一条用例渲染为知识切片文本（检索与注入的最小单元）。with_id=False 不带编号（任务沉淀用：编号会重排）。"""
    head_parts = [f"模块：{case.get('module', '')}"]
    if case.get("priority"):
        head_parts.append(f"优先级：{case['priority']}")
    if with_id and case.get("case_id"):
        head_parts.append(f"编号：{case['case_id']}")
    lines = [f"【历史用例】{case.get('title', '')}", " | ".join(head_parts)]
    if case.get("precondition"):
        lines.append(f"前置条件：{case['precondition']}")
    steps = case.get("steps") or []
    if steps:
        lines.append("步骤：")
        lines.extend(
            f"{i}. {s.get('action', '')} → 预期：{s.get('expected', '')}"
            for i, s in enumerate(steps, 1)
        )
    if case.get("keywords"):
        lines.append(f"关键词：{case['keywords']}")
    if case.get("remark"):
        lines.append(f"备注：{case['remark']}")
    return "\n".join(lines)


# ---- 表格（Excel / CSV）----


def _html_table_rows(path: Path) -> list[list[str]]:
    """禅道旧版「导出 Excel」得到的 .xls 实为 HTML 表格：解析第一个 <table>，单元格内 <br /> 作换行。"""
    from html.parser import HTMLParser

    from app.parsers.base import read_text_any

    raw = path.read_bytes()
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":  # 真正的二进制 xls（OLE2）
        raise CaseImportError(f"{path.name} 是旧版二进制 Excel（.xls），请在禅道导出时选择 xlsx 或 csv 格式")
    text = read_text_any(path)

    class _Table(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.rows: list[list[str]] = []
            self._row: list[str] | None = None
            self._cell: list[str] | None = None
            self._done = False

        def handle_starttag(self, tag, attrs):
            if self._done:
                return
            if tag == "tr":
                self._flush_row()
                self._row = []
            elif tag in ("td", "th"):
                if self._row is None:  # 表头单元格不在 <tr> 内的宽松写法
                    self._row = []
                self._cell = []
            elif tag == "br" and self._cell is not None:
                self._cell.append("\n")

        def handle_endtag(self, tag):
            if self._done:
                return
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                self._row.append("".join(self._cell).strip())
                self._cell = None
            elif tag in ("tr", "thead", "tbody"):
                self._flush_row()
            elif tag == "table":
                self._flush_row()
                if self.rows:
                    self._done = True  # 只取第一张表

        def _flush_row(self):
            if self._row is not None:
                self.rows.append(self._row)
                self._row = None

        def handle_data(self, data):
            if self._cell is not None:
                self._cell.append(data)

    parser = _Table()
    parser.feed(text)
    if not parser.rows:
        raise CaseImportError(f"{path.name} 未找到表格内容（禅道导出请选择 xlsx 或 csv 格式）")
    return parser.rows


# 禅道「导出用例」里不属于用例内容的列：执行情况、统计数（B 缺陷数 / R 执行次数 / S 步骤数）与管理信息。
# 按包含关系匹配会把它们错认成用例字段（「结果」→ 预期结果、「R」→ keywords、「S」→ case_id），一律不导入。
_ZENTAO_SKIP_HEADERS = {
    "所属产品", "相关需求", "实际情况", "用例类型", "适用阶段", "用例状态", "B", "R", "S", "结果",
    "由谁创建", "创建日期", "最后修改者", "修改日期", "用例版本", "相关用例",
}


def _header_field(header: str) -> str:
    """表头 → 用例字段。禅道的非内容列与单字符列头不参与模糊匹配。"""
    header = str(header).strip()
    if header in _ZENTAO_SKIP_HEADERS or len(header) < 2:
        return "custom"
    return _map_canonical(header)


def _rows_to_cases(rows: list[list[str]], filename: str) -> list[dict]:
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        raise CaseImportError(f"{filename} 内容为空")
    headers = [str(h).strip() for h in rows[0]]
    mapping = {i: _header_field(h) for i, h in enumerate(headers) if h}
    if "title" not in mapping.values():
        raise CaseImportError(
            f"{filename} 表头未识别到用例标题列（首行表头: {[h for h in headers if h]}）"
        )
    cases = []
    for row in rows[1:]:
        record: dict = {}
        for i, canonical in mapping.items():
            if canonical == "custom" or i >= len(row):
                continue
            record.setdefault(canonical, str(row[i] or "").strip())
        if not record.get("title"):
            continue
        record["priority"] = normalize_priority(record.get("priority", ""))
        if record.get("module"):  # 禅道模块导出为「/父模块/子模块(#12)」路径：去掉首尾斜杠与末尾的模块 ID
            record["module"] = re.sub(r"\(#\d+\)\s*$", "", record["module"].strip()).strip("/").strip()
        record["steps"] = _pair_steps(record.pop("steps", ""), record.pop("expected", ""))
        cases.append(record)
    if not cases:
        raise CaseImportError(f"{filename} 未解析到任何用例数据行")
    return cases


def _split_items(text: str) -> list[str]:
    """一个单元格的多行文本 → 条目列表。有行前编号时按编号分条：没编号的行并入上一条（一条预期里换行列了好几个字段），
    编号前的散行算第一条；整格都没编号时每行一条（禅道等用 <br> 分行、不编号的导出）。"""
    lines = [s for s in text.splitlines() if s.strip()]
    if not any(_STEP_NO_RE.match(s) for s in lines):
        return [s.strip() for s in lines]
    items: list[str] = []
    for s in lines:
        if _STEP_NO_RE.match(s) or not items:
            items.append(_STEP_NO_RE.sub("", s).strip())
        else:
            items[-1] = (items[-1] + "\n" + s.strip()).strip()
    return items


def _pair_steps(steps_text: str, expected_text: str) -> list[dict]:
    """把「1. 动作」与「1. 预期」两列多行文本还原为步骤对。数量不齐时：多出来的预期并入最后一步的预期
    （一步操作、预期里逐条列了十几个字段，之前被拆成十几步、后面的步骤动作为空导致整条不合法），多出来的动作预期留空。"""
    actions = _split_items(steps_text)
    expecteds = _split_items(expected_text)
    if not actions:
        return [{"action": "", "expected": e} for e in expecteds]   # 没有动作：留给校验报「测试步骤不能为空」
    if len(expecteds) > len(actions):
        expecteds = expecteds[:len(actions) - 1] + ["\n".join(expecteds[len(actions) - 1:])]
    return [{"action": a, "expected": expecteds[i] if i < len(expecteds) else ""} for i, a in enumerate(actions)]


# ---- XMind（ZEN 格式：zip + content.json）----


def _parse_xmind(path: Path) -> list[dict]:
    from app.parsers.base import check_zip_safety

    check_zip_safety(path)
    try:
        with zipfile.ZipFile(path) as zf:
            sheets = json.loads(zf.read("content.json"))
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as e:
        raise CaseImportError(f"{path.name} 不是有效的 XMind 2020+ 文件（ZEN 格式）: {e}")
    cases: list[dict] = []
    for sheet in sheets:
        root = sheet.get("rootTopic") or {}
        for child in _children(root):
            _walk_topic(child, module_path=[], cases=cases)
    if not cases:
        raise CaseImportError(f"{path.name} 未解析到任何用例节点（用例节点需带优先级标签或备注）")
    return cases


def _children(topic: dict) -> list[dict]:
    return (topic.get("children") or {}).get("attached") or []


def _notes(topic: dict) -> str:
    return (((topic.get("notes") or {}).get("plain") or {}).get("content") or "").strip()


def _priority_label(topic: dict) -> str | None:
    for label in topic.get("labels") or []:
        if _PRIORITY_RE.match(str(label).strip()):
            return normalize_priority(label)
    return None


def _walk_topic(topic: dict, module_path: list[str], cases: list[dict], depth: int = 0) -> None:
    if depth > 64:
        raise CaseImportError("XMind 层级过深（超过 64 级），拒绝导入")
    """递归下钻：带优先级标签或备注的节点为用例；其余带子节点的为模块层级。

    团队模板约定（docs/architecture/测试用例模版.xmind）：优先级在 labels、
    前置条件在用例节点 notes；用例下为「步骤 → 预期结果（步骤子节点）」。
    无标签无备注的叶子节点视为纯测试点（仅标题）。
    """
    title = str(topic.get("title", "")).strip()
    priority = _priority_label(topic)
    notes = _notes(topic)
    children = _children(topic)
    if priority is not None or notes or not children:
        steps = [
            {
                "action": str(step.get("title", "")).strip(),
                "expected": str(_children(step)[0].get("title", "")).strip() if _children(step) else "",
            }
            for step in children
        ]
        cases.append(
            {
                "case_id": "",
                "module": "/".join(module_path) or "未分组",
                "title": title,
                "priority": priority or "",
                "precondition": notes,
                "steps": steps,
                "remark": "",
            }
        )
        return
    for child in children:
        _walk_topic(child, module_path + [title], cases, depth + 1)


# ---- 导入时识别用例归属的项目模块 ----

_MODULE_SEP_RE = re.compile(r"\s*[/\\›>＞\-—]+\s*")


def _module_parts(text: str) -> list[str]:
    return [seg.strip().lower() for seg in _MODULE_SEP_RE.split(str(text or "")) if seg.strip()]


def match_module(source: str, nodes: list[dict]) -> tuple[str, str]:
    """把文件里的模块名对到项目模块树上，返回（项目模块路径, 识别方式）；对不上返回 ("", "none")。

    nodes 为 [{"name", "path"}]。识别方式由准到松：
    exact 路径一致或是其末段；name 末级名称一致；parent 只对上了上级模块；fuzzy 名称相近（包含或相似度 ≥ 0.75）。
    """
    from difflib import SequenceMatcher

    parts = _module_parts(source)
    if not parts or not nodes:
        return "", "none"
    indexed = [(n["path"], _module_parts(n["path"])) for n in nodes if n.get("path")]
    indexed = [(path, segs) for path, segs in indexed if segs]

    def best(cands: list[tuple[str, list[str]]]) -> str:
        # 同名多处时取与来源共有层级最多的，其次取层级最浅的
        return max(cands, key=lambda c: (len(set(c[1]) & set(parts)), -len(c[1])))[0]

    hit = [c for c in indexed if c[1][-len(parts):] == parts]
    if hit:
        return best(hit), "exact"
    hit = [c for c in indexed if c[1][-1] == parts[-1]]
    if hit:
        return best(hit), "name"
    for seg in reversed(parts[:-1]):
        hit = [c for c in indexed if c[1][-1] == seg]
        if hit:
            return best(hit), "parent"
    leaf = parts[-1]
    scored = []
    for path, segs in indexed:
        name = segs[-1]
        if min(len(name), len(leaf)) >= 2 and (name in leaf or leaf in name):
            scored.append((0.9 + min(len(name), len(leaf)) / 100, path))
        else:
            ratio = SequenceMatcher(None, leaf, name).ratio()
            if ratio >= 0.75:
                scored.append((ratio, path))
    if scored:
        return max(scored)[1], "fuzzy"
    return "", "none"


def guess_module_from_title(title: str, nodes: list[dict]) -> str:
    """文件里没写模块时，按标题里出现的项目模块名猜归属：取名称最长、层级最深的那个；猜不出返回空串。"""
    text = str(title or "").lower()
    hits = [n for n in nodes if len(str(n.get("name", ""))) >= 2 and str(n["name"]).lower() in text]
    if not hits:
        return ""
    return max(hits, key=lambda n: (len(n["name"]), n["path"].count("/")))["path"]
