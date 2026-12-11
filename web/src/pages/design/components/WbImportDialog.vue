<script setup>
/* 表格导入五步：选文件（Excel / CSV / XMind / 禅道导出，可多选）→ 上传解析 → 预览逐行校验 → 确认导入（有错误行须显式只导有效行）。
   传 tid 时导入到该任务；不传时直接导入到项目，确认时自动新建一个用例集承接（历史用例迁移不用先建任务）。
   两种行不算错误：没有操作步骤的（脑图里只有标题的节点）作为测试点导入，默认交 AI 补齐成用例；标题重复的照常导入，导入后标「需人工处理」。
   选了 XMind 时可改用「AI 整理成测试点」：各人画法不一的脑图不按固定层级解析，交模型整理成模块 + 测试点（后台进行，这里轮询进度），
   确认后落到测试点审核页，审核通过再生成用例（也可勾选整理后直接生成）。
   预览时后端按文件里的模块名（没写模块的按标题）识别归属的项目模块，这里列出来逐组确认或改选，确认导入时一并提交。 */
import { ref, watch, computed, onBeforeUnmount } from 'vue'
import { api, seg } from '@/api/client'
import { useScopeStore } from '@/stores/scope'
import { useAuthStore } from '@/stores/auth'
import { useUiStore } from '@/stores/ui'
import { TgDialog, TgEmpty, TgField } from '@/components/ui'
const props = defineProps({ modelValue: Boolean, tid: { type: String, default: '' } })
const emit = defineEmits(['update:modelValue', 'imported'])
const ui = useUiStore(), scope = useScopeStore(), auth = useAuthStore()
const project = ref(''), title = ref('')
const projects = computed(() => scope.projects.filter(p => p.status !== 'archived' && auth.can(p.project, 'case.edit')))
const base = computed(() => props.tid ? `/api/v1/tasks/${props.tid}` : `/api/v1/projects/${seg(project.value)}`)
const ready = computed(() => files.value.length > 0 && (!!props.tid || !!project.value))
const defaultTitle = () => (files.value[0]?.name || '').replace(/\.[^.]+$/, '').slice(0, 80)
function pick(e) { files.value = [...e.target.files]; preview.value = null; stopPoll(); if (!hasXmind.value) mode.value = 'cases'; if (!props.tid && !title.value.trim()) title.value = defaultTitle() }
const files = ref([]), preview = ref(null), busy = ref(false), onlyValid = ref(false), err = ref(''), aiFill = ref(true)
/* 导入方式：cases 按固定层级 / 列头解析成用例；points 把 XMind 交 AI 整理成测试点（格式不统一的脑图） */
const mode = ref('cases'), organizing = ref(null)   // organizing：{ done, total, file, round }，整理中才有
const hasXmind = computed(() => files.value.some(f => /\.xmind$/i.test(f.name)))
const byAi = computed(() => mode.value === 'points' && hasXmind.value)
const organized = computed(() => preview.value?.organized || [])
let pollTimer = null
function stopPoll() { clearTimeout(pollTimer); pollTimer = null; organizing.value = null }
onBeforeUnmount(stopPoll)
watch(mode, v => { preview.value = null; stopPoll(); aiFill.value = v !== 'points' })
function setPreview(p) {
  preview.value = p; onlyValid.value = false; bulkScope.value = 'all'; bulkTo.value = '__pick__'
  moduleMap.value = Object.fromEntries((p.module_groups || []).map(g => [g.key, g.suggested || '']))
  newPaths.value = Object.fromEntries((p.module_groups || []).map(g => [g.key, g.source || '']))
}
function poll(token) {
  pollTimer = setTimeout(async () => {
    try {
      const r = await api.get(`/api/v1/cases/import/preview/${token}`)
      if (!pollTimer) return   // 期间换了文件 / 关了对话框
      if (r.organizing) { organizing.value = r.progress || {}; poll(token) } else { stopPoll(); busy.value = false; setPreview(r) }
    } catch (e) { stopPoll(); busy.value = false; err.value = e.message }
  }, 1500)
}
const asPoints = computed(() => preview.value?.as_points || 0), dupN = computed(() => preview.value?.duplicates || 0)
const okLabel = computed(() => { const p = preview.value; if (!p) return byAi.value ? '上传并交 AI 整理' : '上传并预览'; const n = p.total - p.errors, c = n - asPoints.value; return (hasErrors.value ? '只导入无错误的 ' : '导入 ') + (asPoints.value ? `${c} 条用例 + ${asPoints.value} 条测试点` : `${n} 行`) })
watch(() => props.modelValue, v => { stopPoll(); busy.value = false; if (v) { mode.value = 'cases'; files.value = []; preview.value = null; onlyValid.value = false; aiFill.value = true; err.value = ''; title.value = ''; project.value = scope.project || projects.value[0]?.project || '' } })
watch(project, () => { preview.value = null; stopPoll() })
const moduleMap = ref({})   // 分组键 → 归属的项目模块路径（空串 = 保留文件里的模块名）
const MATCH = { exact: ['路径一致', 'green'], name: ['名称一致', 'green'], parent: ['只对上上级模块', 'orange'], fuzzy: ['名称相近', 'orange'], title: ['按标题识别', 'orange'], none: ['未识别', 'gray'] }
const groups = computed(() => preview.value?.module_groups || [])
const projectModules = computed(() => preview.value?.project_modules || [])
const canCreate = computed(() => !!preview.value?.can_create_modules)
const NEW = '__new__'   // 下拉里的「建进模块树」
const newPaths = ref({})    // 分组键 → 新建路径（可改；/ 分层级）
const creatable = computed(() => groups.value.filter(g => g.source && g.match === 'none' && g.valid > 0))
const toCreate = computed(() => groups.value.filter(g => moduleMap.value[g.key] === NEW))
const cleanPath = v => String(v || '').split('/').map(x => x.trim()).filter(Boolean).join('/')
const pathMissing = computed(() => toCreate.value.some(g => !cleanPath(newPaths.value[g.key])))
function createAll() { for (const g of creatable.value) moduleMap.value[g.key] = NEW }
/* 一键指定：把一批组（全部 / 未识别 / 把握不大）统一归到同一个项目模块，之后仍可逐组改 */
const bulkScope = ref('all'), bulkTo = ref('__pick__')
const LOOSE = ['parent', 'fuzzy', 'title']
const bulkGroups = computed(() => groups.value.filter(g => bulkScope.value === 'all' || (bulkScope.value === 'none' ? g.match === 'none' : LOOSE.includes(g.match))))
function applyBulk() {
  if (bulkTo.value === '__pick__') return
  for (const g of bulkGroups.value) moduleMap.value[g.key] = bulkTo.value === '__suggested__' ? (g.suggested || '') : bulkTo.value
}
const needCheck = computed(() => groups.value.filter(g => ['parent', 'fuzzy', 'title'].includes(g.match)).length)
const moduleOf = r => { const t = moduleMap.value[r.group]; return t === NEW ? (cleanPath(newPaths.value[r.group]) || r.case.module) : (t || r.case.module) }
const hasErrors = computed(() => (preview.value?.errors || 0) > 0)
async function doPreview() {
  if (!ready.value) return
  busy.value = true; err.value = ''
  try {
    const fd = new FormData(); files.value.forEach(f => fd.append('files', f)); fd.append('mode', byAi.value ? 'points' : 'cases')
    const r = await api.upload(`${base.value}/cases/import/preview`, fd)
    if (r.organizing) { organizing.value = r.progress || {}; poll(r.token); return }   // 后台整理中：busy 保持，轮询到出结果
    setPreview(r)
  } catch (e) { err.value = e.message }
  busy.value = false
}
async function confirm() {
  if (!preview.value) return doPreview()
  if (pathMissing.value) { err.value = '有模块选了「建进模块树」但没填新建路径'; return }
  if (hasErrors.value && !onlyValid.value) { err.value = `${preview.value.errors} 行存在错误，请修正后重新上传，或勾选「只导入无错误行」`; return }
  busy.value = true; err.value = ''
  try { const r = await api.post(`${base.value}/cases/import/confirm`, { token: preview.value.token, only_valid: onlyValid.value, ai_fill: aiFill.value, module_map: Object.fromEntries(Object.entries(moduleMap.value).map(([k, v]) => [k, v === NEW ? '' : v])), create_paths: Object.fromEntries(toCreate.value.map(g => [g.key, cleanPath(newPaths.value[g.key])])), ...(props.tid ? {} : { title: title.value.trim() || defaultTitle() }) }); if (r.modules_created) scope.loadModules(true); emit('imported', r); emit('update:modelValue', false) } catch (e) { err.value = e.message } finally { busy.value = false }
}
const template = () => api.download('/api/v1/cases/import-template', '用例导入模板.xlsx').catch(ui.error)
</script>
<template>
  <TgDialog :model-value="modelValue" title="表格导入用例" :ok="okLabel" wide :busy="busy" :ok-disabled="!ready || (preview && ((hasErrors && !onlyValid) || pathMissing))" @update:modelValue="v => emit('update:modelValue', v)" @ok="confirm">
    <div v-if="!tid" class="row im-target">
      <TgField label="导入到项目" required><select v-model="project" class="select"><option v-for="p in projects" :key="p.project" :value="p.project">{{ p.project }}</option></select></TgField>
      <TgField label="用例集名称"><input v-model="title" class="field" maxlength="80" placeholder="缺省取文件名" /></TgField>
    </div>
    <div class="row">
      <input type="file" multiple accept=".xlsx,.csv,.xmind,.xls,.html,.htm" @change="pick" />
      <span class="link tiny" @click="template">下载导入模板</span>
      <span class="tiny muted">Excel / CSV / XMind / 禅道导出；{{ tid ? '' : '确认后自动新建一个用例集；' }}导入的用例为草稿，提交评审后进入待审核；没写步骤的作为测试点导入由 AI 补齐，标题重复的导入后需人工处理</span>
    </div>
    <div v-if="hasXmind" class="row mt small im-mode">
      <b>脑图怎么导</b>
      <label class="row tiny"><input type="radio" value="cases" v-model="mode" :disabled="busy" /> 按团队模板的层级解析（模块 › 用例 › 步骤 › 预期）</label>
      <label class="row tiny"><input type="radio" value="points" v-model="mode" :disabled="busy" /> AI 整理成测试点（各人画法不一、层级对不上模板的脑图用这个）</label>
    </div>
    <div v-if="byAi && !preview && !organizing" class="information mt small"><span>AI 通读整张脑图，忠实整理成「模块 + 测试点」（不增不减，原文里的前置 / 步骤 / 预期带在测试点上），程序再核对每个节点都有去向，AI 漏掉的按原文补入。确认后测试点进入测试点审核页，审核通过再生成用例。脑图大时整理要一两分钟。</span></div>
    <div v-if="organizing" class="information mt small"><span class="spinner" /><span>AI 正在整理{{ organizing.file ? `「${organizing.file}」` : '' }}：{{ organizing.round === 2 ? '补整理第一遍没覆盖到的节点，' : '' }}{{ organizing.total ? `已完成 ${organizing.done} / ${organizing.total} 块` : '准备中' }}……可以等它跑完，关掉对话框则放弃这次整理。</span></div>
    <div v-if="err" class="err-box mt">{{ err }}</div>
    <template v-if="preview">
      <div class="row mt small"><b>{{ preview.filename }}</b> · 共 {{ preview.total }} 行 · 错误 {{ preview.errors }} · 警告 {{ preview.warnings }}<label v-if="hasErrors" class="row tiny"><input type="checkbox" v-model="onlyValid" /> 只导入无错误行</label></div>
      <div v-for="o in organized" :key="o.file" class="information mt small"><div>
        <b>{{ o.file }}</b>：脑图 {{ o.nodes }} 个节点（叶子 {{ o.leaves }} 个）→ 整理出 <b>{{ o.points }} 条测试点</b>
        <template v-if="o.fallback">，其中 {{ o.fallback }} 条 AI 没整理到、按原文补入（下表橙色标记，请核对）</template>
        <template v-if="o.skipped">；{{ o.skipped }} 个节点不是测试内容没有导入：<span class="muted">{{ o.skipped_nodes.map(x => x.title + (x.reason ? `（${x.reason}）` : '')).join('、') }}</span></template>
        <template v-if="o.failed_chunks">；{{ o.failed_chunks }} 块模型调用失败，这部分按原文补入</template>
        <label v-if="preview.can_ai_fill" class="row tiny im-fill"><input type="checkbox" v-model="aiFill" /> 导入后直接生成用例，跳过测试点审核（不勾：测试点先进测试点审核页，审核通过后再生成）</label>
      </div></div>
      <div v-if="asPoints && !organized.length" class="information mt small"><div>
        <b>{{ asPoints }} 行没有操作步骤</b>（脑图里只有标题的节点常见）：作为测试点导入。
        <label v-if="preview.can_ai_fill" class="row tiny im-fill"><input type="checkbox" v-model="aiFill" /> 导入后立即由 AI 补齐步骤与预期，生成的用例进入待审（生成期间任务显示「生成中」，完成后自动回到已完成）</label>
        <span v-else class="tiny muted">你的角色没有「用例 AI 操作」权限，测试点留在测试点审核页待审核，由有权限的人审核通过后生成用例。</span>
        <span v-if="preview.can_ai_fill && !aiFill" class="tiny muted">不勾选：测试点留在测试点审核页待审核，审核通过后再生成用例。</span>
      </div></div>
      <div v-if="dupN" class="attention mt small"><span><b>{{ dupN }} 行标题重复</b>：照常导入，导入后标为「需人工处理」——重复的用例在用例审核页「疑似重复」里删掉一条或确认都保留；重复的测试点留在待审核，不自动补齐。</span></div>
      <template v-if="groups.length">
        <div class="row mt small"><b>模块归属</b><span class="tiny muted">{{ projectModules.length ? `已按项目模块树识别，${needCheck ? needCheck + ' 组把握不大请核对；' : ''}可逐组改选，确认导入后生效` : (canCreate ? '项目还没有模块树，可把文件里的模块建进模块树，或按文件里的模块名导入' : '项目还没有模块树，按文件里的模块名导入') }}</span>
          <button v-if="canCreate && creatable.length" type="button" class="btn small" @click="createAll">未识别的 {{ creatable.length }} 组一键建进模块树</button>
          <span v-else-if="!canCreate && creatable.length" class="tiny muted">有 {{ creatable.length }} 组未识别；建进模块树需要「维护版本与模块」权限</span>
          <span v-if="toCreate.length" class="tiny">将新建 {{ toCreate.length }} 组模块（已有的上级复用）</span>
        </div>
        <div v-if="projectModules.length && groups.length > 1" class="row mt small im-bulk">
          <span>一键指定：把</span>
          <select v-model="bulkScope" class="select small im-bulk-scope"><option value="all">全部 {{ groups.length }} 组</option><option value="none">未识别的 {{ groups.filter(g => g.match === 'none').length }} 组</option><option value="loose">把握不大的 {{ needCheck }} 组</option></select>
          <span>归属到</span>
          <select v-model="bulkTo" class="select small im-bulk-sel"><option value="__pick__" disabled>选择项目模块</option><option v-for="m in projectModules" :key="m" :value="m">{{ m }}</option><option value="">不归属，保留文件里的模块名</option><option value="__suggested__">恢复识别结果</option></select>
          <button type="button" class="btn small primary" :disabled="bulkTo === '__pick__' || !bulkGroups.length" @click="applyBulk">应用到 {{ bulkGroups.length }} 组</button>
        </div>
        <div v-if="projectModules.length || canCreate" class="table-wrap im-groups">
          <table class="table dense">
            <thead><tr><th>文件里的模块</th><th style="width:60px">条数</th><th style="width:130px">识别结果</th><th style="width:44%">归属到项目模块</th></tr></thead>
            <tbody>
              <tr v-for="g in groups" :key="g.key">
                <td><span v-if="g.source">{{ g.source }}</span><span v-else class="muted">（没写模块）</span><div class="tiny muted im-titles">{{ g.titles.join('、') }}{{ g.count > g.titles.length ? ' 等' : '' }}</div></td>
                <td>{{ g.count }}</td>
                <td><span class="badge" :class="MATCH[g.match][1]">{{ MATCH[g.match][0] }}</span></td>
                <td><select v-model="moduleMap[g.key]" class="select im-sel"><option value="">{{ g.source ? `不归属，保留「${g.source}」` : '不归属，按「未分组」导入' }}</option><option v-if="canCreate" :value="NEW">建进模块树（路径可改）</option><option v-for="m in projectModules" :key="m" :value="m">{{ m }}</option></select>
                  <template v-if="moduleMap[g.key] === NEW">
                    <input v-model="newPaths[g.key]" class="field im-sel im-path" maxlength="300" placeholder="新建路径，多级用 / 分隔，例：游戏/百家乐/经典极速百家乐" />
                    <div class="tiny muted">将新建：{{ cleanPath(newPaths[g.key]).split('/').join(' › ') || '（请填写）' }}；已有的层级复用</div>
                  </template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <div class="table-wrap im-wrap">
        <table class="table dense">
          <thead><tr><th style="width:50px">行</th><th>标题</th><th style="width:140px">模块</th><th style="width:60px">优先级</th><th style="width:64px">步骤</th><th>校验</th></tr></thead>
          <tbody>
            <tr v-for="r in preview.rows" :key="r.file + r.row" :class="{ 'im-bad': r.errors.length }"><td>{{ r.row }}</td><td>{{ r.case.title }}<div v-if="r.detail" class="tiny muted im-detail" :title="r.detail">{{ r.detail }}</div></td><td>{{ moduleOf(r) }}</td><td>{{ r.case.priority }}</td><td><span v-if="r.as_point" class="badge blue">测试点</span><template v-else>{{ (r.case.steps || []).length }}</template></td><td><span v-for="e in r.errors" :key="e" class="badge red im-b">{{ e }}</span><span v-for="w in r.warnings" :key="w" class="badge orange im-b">{{ w }}</span><span v-if="!r.errors.length && !r.warnings.length" class="badge green">通过</span></td></tr>
          </tbody>
        </table>
        <TgEmpty v-if="!preview.rows.length" title="文件里没有解析到用例" />
      </div>
    </template>
  </TgDialog>
</template>
<style scoped>
.im-target { gap: 12px; align-items: flex-start; margin-bottom: 8px; }
.im-target > * { flex: 1; }
.im-groups { max-height: 28vh; overflow: auto; margin-top: 6px; }
.im-titles { max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.im-sel { width: 100%; }
.im-bulk { flex-wrap: wrap; gap: 6px; }
.im-bulk-scope { flex: none; width: auto; }
.im-bulk-sel { flex: 1 1 200px; min-width: 0; max-width: 360px; }
.im-path { margin-top: 4px; }
.im-wrap { max-height: 40vh; overflow: auto; margin-top: 8px; }
.im-bad td { background: #fdecee; }
.im-b { margin: 0 4px 2px 0; }
.im-fill { margin-top: 4px; gap: 6px; }
.im-mode { flex-wrap: wrap; gap: 6px 14px; }
.im-mode label { gap: 5px; }
.im-detail { white-space: pre-line; max-height: 3.2em; overflow: hidden; }
</style>
