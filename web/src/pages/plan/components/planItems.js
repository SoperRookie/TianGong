/* 计划详情用 slim=1 取（每条用例的快照只带关键词与工时，不带步骤、前置等大头）；点开某条时再取完整的一条并缓存。
   上千条用例的计划，完整详情有几 MB。写接口返回的计划仍是完整的，条目上没有 snapshot_slim 标记时直接用。 */
import { ref } from 'vue'
import { api } from '@/api/client'

export function usePlanItems(planId) {
  const cache = ref({})   // item_id -> 完整条目
  /** 完整条目：已是完整的直接返回；精简的返回已取到的，没取到返回 null（同时去取） */
  function fullOf(item) {
    if (!item) return null
    if (!item.snapshot_slim) return item
    const hit = cache.value[item.item_id]
    if (hit && hit.version_no === item.version_no) return { ...item, snapshot: hit.snapshot, snapshot_slim: false }
    ensure(item)
    return null
  }
  const pending = new Set()
  async function ensure(item) {
    const key = `${item.item_id}@${item.version_no}`
    if (pending.has(key)) return
    pending.add(key)
    try { const full = await api.get(`/api/v1/plans/${planId()}/items/${item.item_id}`); cache.value = { ...cache.value, [item.item_id]: full } } catch { /* 取不到就保持精简显示 */ } finally { pending.delete(key) }
  }
  return { fullOf, ensure }
}
