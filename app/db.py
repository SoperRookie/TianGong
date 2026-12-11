"""数据库持久化层（所有业务数据入库，MySQL 为准）。

统一「文档表」模型 kv_docs：store（命名空间）+ k（业务键）+ payload（JSON 文本）。
- 大表（tasks）按记录一行，保存即单行写入；
- 小表沿用原 JSON 文档整体读写语义（replace_all / 单文档 put），行为与旧文件落盘一致；
- 首次启动如命名空间为空且存在旧 JSON 文件，自动迁移入库（旧文件保留、不再写入）。

连接经 TIANGONG_DB_URL 配置：生产 MySQL（utf8mb4），测试指向 SQLite 隔离。
后续 M3 的版本历史 / 回收站等结构化表在此模块追加。
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Callable

from loguru import logger
from sqlalchemy import (
    Column, Index, Integer, MetaData, String, Table, Text, UniqueConstraint, create_engine, delete, insert,
    select,
)
from sqlalchemy.dialects.mysql import LONGTEXT

from app.config import get_settings

metadata = MetaData()

kv_docs = Table(
    "kv_docs",
    metadata,
    Column("store", String(64), primary_key=True),
    Column("k", String(191), primary_key=True),
    Column("payload", Text().with_variant(LONGTEXT, "mysql"), nullable=False),
)

# 测试点/用例版本历史（完整需求 10 章）：内容快照按版本追加，恢复即基于历史版本再生一版
entity_versions = Table(
    "entity_versions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("task_id", String(32), nullable=False),
    Column("kind", String(16), nullable=False),       # point / case
    Column("entity_id", String(64), nullable=False),  # 测试点 tp_id / 用例 uid
    Column("version_no", Integer, nullable=False),
    Column("source", String(16), nullable=False),     # ai_original / manual / ai_fix / final / import
    Column("reason", String(500), nullable=False, default=""),
    Column("created_by", String(64)),
    Column("created_at", String(32), nullable=False),
    Column("payload", Text().with_variant(LONGTEXT, "mysql"), nullable=False),
    Index("ix_ev_entity", "task_id", "kind", "entity_id"),
    UniqueConstraint("task_id", "kind", "entity_id", "version_no", name="uq_ev_version"),
)

# 回收站（完整需求 14.4）：核心数据默认逻辑删除——删除即移入此表，可恢复；管理员永久删除才落地
recycle_bin = Table(
    "recycle_bin",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("task_id", String(32), nullable=False),
    Column("kind", String(16), nullable=False),       # point / case
    Column("entity_id", String(64), nullable=False),  # tp_id / uid
    Column("label", String(500), nullable=False, default=""),
    Column("payload", Text().with_variant(LONGTEXT, "mysql"), nullable=False),
    Column("deleted_by", String(64)),
    Column("deleted_at", String(32), nullable=False),
    Index("ix_rb_task", "task_id"),
)


# 后台持久化：单线程执行器保证写入顺序，读仍走内存；避免每次 save 阻塞事件循环
_persist_pool = None


def persist_async(fn, *args, **kwargs) -> None:
    """在事件循环内把同步写库丢到单线程执行器（FIFO）；无事件循环（脚本/测试直调）时同步执行。"""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    global _persist_pool
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        fn(*args, **kwargs)
        return
    if _persist_pool is None:
        _persist_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tg-persist")

    def _run():
        try:
            fn(*args, **kwargs)
        except Exception as e:  # pragma: no cover
            logger.error("后台持久化失败：{}", e)

    loop.run_in_executor(_persist_pool, _run)


def wait_persist() -> None:
    """等待队列中已提交的后台写入完成（FIFO 单线程：等一个哨兵任务即可），供随后要读库的路径使用。"""
    if _persist_pool is not None:
        _persist_pool.submit(lambda: None).result()


def flush_persist() -> None:
    """等待后台写入全部完成（测试隔离 / 关闭前调用）。"""
    global _persist_pool
    if _persist_pool is not None:
        _persist_pool.shutdown(wait=True)
        _persist_pool = None


def normalize_db_url(url: str) -> str:
    """把连接串里未编码的密码特殊字符（@ # / ? : % 等）转成 URL 编码，避免被当成主机名。

    规则：`scheme://user:password@host...` 以最后一个 @ 分隔用户信息与主机（主机、库名、参数里不会出现 @），
    密码先 unquote 再 quote，所以已经手工编码过的连接串原样等价，不会二次编码。无用户信息（sqlite 等）原样返回。
    """
    from urllib.parse import quote, unquote

    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" not in rest:
        return url
    userinfo, hostpart = rest.rsplit("@", 1)
    if ":" in userinfo:
        user, password = userinfo.split(":", 1)
        userinfo = f"{quote(unquote(user), safe='')}:{quote(unquote(password), safe='')}"
    else:
        userinfo = quote(unquote(userinfo), safe="")
    return f"{scheme}://{userinfo}@{hostpart}"


@lru_cache
def get_engine():
    url = normalize_db_url(get_settings().db_url)
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    import app.audit  # noqa: F401  — 注册 audit_log 表
    import app.llm.calllog  # noqa: F401  — 注册 ai_calls 表后再建表
    metadata.create_all(engine)
    ensure_columns(engine)
    logger.info("数据库已连接：{}", engine.url.render_as_string(hide_password=True))
    return engine


def ensure_columns(engine) -> list[str]:
    """已有库补新列：`create_all` 只建缺的表不加列，登记表里有、库里没有的列用 ALTER TABLE ADD COLUMN 补上（带 NOT NULL 与
    标量默认值，老行按默认值填）。返回补了哪些「表.列」。"""
    from sqlalchemy import inspect, text

    added: list[str] = []
    insp = inspect(engine)
    for table in metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}"
            default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
            if default is not None:
                ddl += " DEFAULT " + (str(default) if isinstance(default, (int, float)) else "'" + str(default).replace("'", "''") + "'")
            if not col.nullable:
                ddl += " NOT NULL"
            with engine.begin() as conn:
                conn.execute(text(ddl))
            added.append(f"{table.name}.{col.name}")
            logger.info("数据库补列：{}.{}", table.name, col.name)
    return added


def reset_engine_cache() -> None:
    """配置变更/测试隔离后重建连接。"""
    get_engine.cache_clear()


class DocStore:
    """一个命名空间的文档集合：{key: dict}，payload 以 JSON 文本存储。"""

    def __init__(self, name: str):
        self._name = name
        self.rev = 0   # 每次写入加一：按「数据没变就不重算」做缓存的地方拿它当版本号（进程内，重启归零）

    def load_all(self) -> dict[str, dict]:
        with get_engine().begin() as conn:
            rows = conn.execute(
                select(kv_docs.c.k, kv_docs.c.payload).where(kv_docs.c.store == self._name)
            ).all()
        return {k: json.loads(p) for k, p in rows}

    def put(self, key: str, doc: dict) -> None:
        self.rev += 1
        self._write(key, json.dumps(doc, ensure_ascii=False))

    def _write(self, key: str, payload: str) -> None:
        with get_engine().begin() as conn:
            conn.execute(delete(kv_docs).where(kv_docs.c.store == self._name, kv_docs.c.k == key))
            conn.execute(insert(kv_docs).values(store=self._name, k=key, payload=payload))

    def remove(self, key: str) -> None:
        self.rev += 1
        self._delete(key)

    def _delete(self, key: str) -> None:
        with get_engine().begin() as conn:
            conn.execute(delete(kv_docs).where(kv_docs.c.store == self._name, kv_docs.c.k == key))

    def put_async(self, key: str, doc: dict) -> None:
        """写库放到后台单线程（与任务保存共用一个先进先出队列，顺序不乱）：大文档（带用例快照的测试计划、带附件文本的需求）
        整份重写要几十到几百毫秒，原来在事件循环里同步写，单进程下期间所有人的请求都在等。
        调用时就序列化成文本：之后调用方再改这份 dict 不影响已排队的这次写入。读一律走内存，不受影响。"""
        self.rev += 1
        persist_async(self._write, key, json.dumps(doc, ensure_ascii=False))

    def remove_async(self, key: str) -> None:
        self.rev += 1
        persist_async(self._delete, key)

    def replace_all(self, docs: dict[str, dict]) -> None:
        self.rev += 1
        with get_engine().begin() as conn:
            conn.execute(delete(kv_docs).where(kv_docs.c.store == self._name))
            if docs:
                conn.execute(
                    insert(kv_docs),
                    [
                        {"store": self._name, "k": k, "payload": json.dumps(v, ensure_ascii=False)}
                        for k, v in docs.items()
                    ],
                )


def load_with_migration(
    doc: DocStore, legacy_path: Path | None, loader: Callable[[dict | list], dict[str, dict]]
) -> dict[str, dict]:
    """读取命名空间；为空且旧 JSON 文件存在时执行一次性迁移（loader 把文件内容转为 {key: doc}）。"""
    docs = doc.load_all()
    if docs or legacy_path is None or not legacy_path.exists():
        return docs
    try:
        raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    docs = loader(raw) or {}
    if docs:
        doc.replace_all(docs)
        logger.info("已将旧文件 {} 迁移入库（{} 条 → {}）", legacy_path.name, len(docs), doc._name)
    # 迁移完成即改名，避免命名空间被清空后重启再次迁移"复活"已删数据
    try:
        legacy_path.rename(legacy_path.with_name(legacy_path.name + ".migrated"))
    except OSError as e:  # pragma: no cover
        logger.warning("旧文件 {} 改名失败：{}", legacy_path.name, e)
    return docs
