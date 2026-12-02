import { ref, computed, watch, isRef, unref } from 'vue'

export const PAGE_SIZES = [20, 50, 100, 200]

/**
 * 前端分页（数据已整份在内存里，按页切片）：
 *   const pg = usePager(() => filtered.value, { resetOn: [kw, status] })
 *   <TgTable :rows="pg.rows.value" /> <TgPager v-model:page="pg.page.value" v-model:size="pg.size.value" :total="pg.total.value" />
 * 通常解构使用：const { page, size, total, rows: pageRows } = usePager(...)
 *
 * - source：数组 ref 或返回数组的函数
 * - page / size：数字（初始值）或外部 ref（如与 URL 绑定的 computed），外部 ref 时由调用方负责写回
 * - resetOn：任一依赖变化回第 1 页（筛选条件变了）
 * - 总数变少时不改 page，只按「夹在 1..pages 之间」的有效页切片（cur），与 TgPager 显示一致；
 *   加载中 total 为 0 时不会把 URL 带来的页码冲掉
 * - pageOf(pred) 返回满足条件那一项所在页（0 = 不存在）；locate(pred) 直接翻到那一页
 */
export function usePager(source, { page = 1, size = PAGE_SIZES[0], sizes = PAGE_SIZES, resetOn = [] } = {}) {
  const pageRef = isRef(page) ? page : ref(page)
  const sizeRef = isRef(size) ? size : ref(size)
  const list = computed(() => (typeof source === 'function' ? source() : unref(source)) || [])
  const total = computed(() => list.value.length)
  const pages = computed(() => Math.max(1, Math.ceil(total.value / (sizeRef.value || 1))))
  const cur = computed(() => Math.min(Math.max(1, Number(pageRef.value) || 1), pages.value))
  const rows = computed(() => list.value.slice((cur.value - 1) * sizeRef.value, cur.value * sizeRef.value))
  if (resetOn.length) watch(resetOn, () => { if (cur.value !== 1 || Number(pageRef.value) !== 1) pageRef.value = 1 })
  const pageOf = pred => { const i = list.value.findIndex(pred); return i < 0 ? 0 : Math.floor(i / sizeRef.value) + 1 }
  const locate = pred => { const p = pageOf(pred); if (p && p !== cur.value) pageRef.value = p; return p }
  return { page: pageRef, size: sizeRef, sizes, total, pages, cur, rows, pageOf, locate }
}

/**
 * 工作台类页面的 URL 状态写入：同一轮（微任务）内多次 setQ 合并成一次 router.replace，
 * 避免两处各自 { ...route.query, 补丁 } 时后者用过期的 route.query 把前者冲掉（route.query 在导航完成前不会变）。
 *   const setQ = makeSetQ(route, router); setQ({ sel: id, page: 3 })   // 值为 '' / null 的键删除
 */
export function makeSetQ(route, router) {
  let pending = null
  return patch => {
    if (!pending) {
      pending = {}
      queueMicrotask(() => {
        const q = { ...route.query, ...pending }; pending = null
        Object.keys(q).forEach(k => (q[k] === '' || q[k] == null) && delete q[k])
        router.replace({ query: q })
      })
    }
    Object.assign(pending, patch)
  }
}

/** 按某个键把当前页的行重新分组：[[key, rows]]，保持出现顺序 */
export function groupRows(rows, keyOf) {
  const m = new Map()
  for (const r of rows) { const k = keyOf(r); if (!m.has(k)) m.set(k, []); m.get(k).push(r) }
  return [...m.entries()]
}
