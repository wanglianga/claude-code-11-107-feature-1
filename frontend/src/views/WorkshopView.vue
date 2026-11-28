<template>
  <div class="page">
    <div class="card spread">
      <div>
        <h3 style="margin:0">🧩 跨工位制作与装盘工作区</h3>
        <span class="tiny muted">
          按菜谱协调主配件生产 · 实体批号持有 · 齐套才能装盘 · 一件不能进两盘
          <template v-if="store.staff?.role === 'chef'">｜当前工位 {{ stationText(store.staff.station) }}</template>
        </span>
      </div>
      <div class="row">
        <span class="clock-badge">当前 <b>{{ fmt(now) }}</b></span>
        <button @click="loadAll">刷新</button>
      </div>
    </div>

    <!-- ① 跨工位时间图 -->
    <div class="card" style="margin-top:16px">
      <h3>⏱️ 跨工位时间图（制作条 + 批号等待窗 + 停用带）</h3>
      <p class="tiny muted">
        实线＝制作区间（开做→应做好）；黄色细条＝批号做好后允许等待窗，末端为等待上限；红色斜纹＝工位停用；竖线＝当前时刻。
      </p>
      <div class="gantt" v-if="maxTime > 0">
        <div class="gantt-scale">
          <span v-for="t in scaleMarks" :key="t" class="gantt-mark" :style="{ left: pct(t) + '%' }">{{ fmt(t) }}</span>
        </div>
        <div v-for="st in stations" :key="st" class="gantt-lane">
          <div class="gantt-label">{{ stationText(st) }}</div>
          <div class="gantt-track">
            <div v-for="d in downtimes.filter((x) => x.station === st)" :key="'d' + d.id"
                 class="gantt-down" :style="band(d.start_at, d.end_at)"></div>
            <div v-for="j in jobs.filter((x) => x.station === st && x.started_at != null)" :key="'j' + j.id"
                 class="gantt-bar" :class="'g-' + j.status" :style="band(j.started_at, j.cook_due_at)"
                 :title="`${j.code} ${j.component_name} ${j.status}`">
              {{ j.component_code }} {{ j.is_rework ? '(补做)' : '' }}
            </div>
            <div v-for="b in batches.filter((x) => x.station === st && x.ready_at != null && x.status === 'held')"
                 :key="'b' + b.id" class="gantt-wait" :style="band(b.ready_at, b.wait_deadline)"
                 :title="`${b.code} 等待窗 截止${fmt(b.wait_deadline)}`"></div>
            <div class="gantt-now" :style="{ left: pct(now) + '%' }"></div>
          </div>
        </div>
      </div>
      <p v-else class="muted tiny">暂无可绘制的作业（先开做组件）</p>
    </div>

    <div class="grid grid-2" style="margin-top:16px">
      <!-- ② 组件作业 -->
      <div class="card">
        <h3>👨‍🍳 组件制作任务</h3>
        <div class="row tiny muted" style="margin-bottom:8px">
          <span>待开做 {{ board.queued.length }}</span>
          <span>制作中 {{ board.cooking.length }}</span>
          <span>已做好 {{ board.done.length }}</span>
          <span>报废 {{ board.scrapped.length }}</span>
        </div>
        <table>
          <thead><tr><th>任务/组件</th><th>工位</th><th>状态</th><th>应做好</th><th></th></tr></thead>
          <tbody>
            <tr v-for="j in actionableJobs" :key="j.id">
              <td class="mono tiny">{{ j.code }}<br /><span class="muted">{{ j.component_name }} ×{{ j.qty_per_plate }}</span></td>
              <td><span class="badge b-queued">{{ stationText(j.station) }}</span></td>
              <td><span class="badge" :class="'b-' + jobBadge(j.status)">{{ jobText(j.status) }}</span></td>
              <td class="mono tiny">{{ j.cook_due_at != null ? fmt(j.cook_due_at) : '—' }}</td>
              <td>
                <button v-if="j.status === 'queued'" class="primary tiny" @click="startJobs([j.id])">开做</button>
                <button v-else-if="j.status === 'cooking'" class="green tiny"
                        :disabled="now < j.cook_due_at" @click="completeJobs([j.id])">
                  {{ now >= j.cook_due_at ? '做好' : '未到时' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="!actionableJobs.length" class="muted tiny">本工位暂无待处理组件任务</p>
      </div>

      <!-- ③ 齐套台 -->
      <div class="card">
        <h3>🍱 齐套台（余量 / 欠件 / 等待上限 / 装盘资格）</h3>
        <div v-for="t in bench" :key="t.work_item_id" class="item-card" style="margin-bottom:10px">
          <div class="spread">
            <b class="mono">{{ t.work_item_code }} · {{ t.dish_name }}</b>
            <span class="badge" :class="t.plateable ? 'b-ready' : 'b-held'">
              {{ t.plateable ? '可装盘' : '欠件不可装盘' }}
            </span>
          </div>
          <table style="margin-top:6px">
            <thead><tr><th>组件</th><th>需/有/欠</th><th>等待上限</th><th>预计等到</th></tr></thead>
            <tbody>
              <tr v-for="c in t.components" :key="c.component_code">
                <td class="tiny">{{ c.role === 'main' ? '主件' : '配件' }} {{ c.component_name }}</td>
                <td class="mono tiny">{{ c.need }} / {{ c.available_free }} /
                  <b :style="c.shortage ? 'color:var(--red)' : ''">{{ c.shortage }}</b></td>
                <td class="mono tiny" :style="!c.within_wait_limit ? 'color:var(--red);font-weight:700' : ''">
                  {{ c.wait_deadline != null ? fmt(c.wait_deadline) : '—' }}
                  <span class="muted">({{ c.wait_remaining != null ? (c.wait_remaining >= 0 ? '余' + c.wait_remaining : '超' + (-c.wait_remaining)) : '—' }})</span>
                </td>
                <td class="mono tiny">{{ c.earliest_ready_eta != null ? fmt(c.earliest_ready_eta) : '—' }}</td>
              </tr>
            </tbody>
          </table>
          <div class="spread" style="margin-top:6px">
            <span class="tiny muted">装盘 {{ t.plate_seconds }}s｜整菜截止 {{ t.deadline_seconds ? fmt(t.deadline_seconds) : '不限' }}</span>
            <button class="blue tiny" :disabled="!t.plateable" @click="plate(t.work_item_id)">按菜谱同时领齐装盘</button>
          </div>
        </div>
        <p v-if="!bench.length" class="muted tiny">暂无需装盘的整份</p>
      </div>
    </div>

    <div class="grid grid-2" style="margin-top:16px">
      <!-- ④ 扫码查批 / 报废 -->
      <div class="card">
        <h3>🔎 批号扫码与报废</h3>
        <div class="row">
          <input v-model="scanCode" placeholder="输入/扫描批号，如 LOT-MP07-SIDE-1" style="flex:1" />
          <button @click="scan">查批</button>
        </div>
        <div v-if="scanned" class="item-card" style="margin-top:10px">
          <div class="kv">
            <span class="k">批号</span><b class="mono">{{ scanned.code }}</b>
            <span class="k">组件</span><span>{{ scanned.component_name }}（{{ stationText(scanned.station) }}）</span>
            <span class="k">余/锁定</span><span class="mono">{{ scanned.remaining_qty }} / {{ scanned.reserved_qty }}</span>
            <span class="k">做好/截止</span><span class="mono">{{ fmt(scanned.ready_at) }} / {{ fmt(scanned.wait_deadline) }}</span>
            <span class="k">状态</span><span class="badge" :class="'b-' + batchBadge(scanned.status)">{{ batchText(scanned.status) }}</span>
            <span class="k">来源</span><span>{{ scanned.origin_rework_id ? '补做批号 #' + scanned.origin_rework_id : '正常制作' }}</span>
          </div>
          <button v-if="scanned.status === 'held' && scanned.remaining_qty > 0" class="red tiny"
                  style="margin-top:8px" @click="scrap(scanned.code)">报废并生成补做</button>
        </div>
        <h4 style="margin:14px 0 6px">本厨房实物批号</h4>
        <table>
          <thead><tr><th>批号</th><th>组件</th><th>余/锁</th><th>等待余</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="b in batches.slice(0, 12)" :key="b.id">
              <td class="mono tiny">{{ b.code }}</td>
              <td class="tiny">{{ b.component_code }}</td>
              <td class="mono tiny">{{ b.remaining_qty }}/{{ b.reserved_qty }}</td>
              <td class="mono tiny" :style="b.wait_remaining < 0 ? 'color:var(--red);font-weight:700' : ''">{{ b.wait_remaining }}</td>
              <td><span class="badge" :class="'b-' + batchBadge(b.status)">{{ batchText(b.status) }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- ⑤ 补做待办 -->
      <div class="card">
        <h3>♻️ 补做待办 <span class="pill-count">{{ openReworks.length }}</span></h3>
        <p class="tiny muted">报废留下去向后生成；补做耗的是已耗原料，不返库存、不重复占可售。</p>
        <table>
          <thead><tr><th>补做单</th><th>组件/工位</th><th>数量</th><th>原因</th><th>状态</th><th></th></tr></thead>
          <tbody>
            <tr v-for="r in reworks" :key="r.id">
              <td class="mono tiny">{{ r.code }}</td>
              <td class="tiny">{{ r.component_name }}<br /><span class="muted">{{ stationText(r.station) }}</span></td>
              <td class="mono">{{ r.qty_needed }}</td>
              <td class="tiny">{{ r.reason === 'wait_exceeded' ? '等待超限' : '报废' }}</td>
              <td><span class="badge" :class="r.status === 'open' ? 'b-disposal' : r.status === 'done' ? 'b-served' : 'b-cooking'">
                {{ { open: '待补做', in_progress: '补做中', done: '已入库' }[r.status] }}</span></td>
              <td>
                <button v-if="r.status === 'open' && canWorkStation(r.station)" class="primary tiny"
                        @click="startRework(r.id)">承接补做</button>
                <span v-else-if="r.status === 'open'" class="tiny muted">需{{ stationText(r.station) }}工位</span>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="!reworks.length" class="muted tiny">暂无补做单</p>

        <!-- ⑥ 经理：工位停用 + 退回复核 -->
        <template v-if="isManager">
          <h4 style="margin:16px 0 6px">⛔ 工位临时停用</h4>
          <div class="row">
            <select v-model="dt.station">
              <option value="HOT">热菜 HOT</option><option value="STM">蒸炖 STM</option><option value="CLD">冷菜 CLD</option>
            </select>
            <input v-model.number="dt.start_at" type="number" placeholder="起(秒)" style="width:88px" />
            <input v-model.number="dt.end_at" type="number" placeholder="止(秒)" style="width:88px" />
            <input v-model="dt.reason" placeholder="原因" style="flex:1" />
            <button class="primary" @click="addDowntime">设停用</button>
          </div>
          <table style="margin-top:8px">
            <tbody>
              <tr v-for="d in downtimes.slice(0, 6)" :key="d.id">
                <td class="tiny">{{ stationText(d.station) }} {{ fmt(d.start_at) }}~{{ fmt(d.end_at) }}</td>
                <td class="tiny muted">{{ d.reason }}</td>
                <td><span class="badge" :class="d.active ? 'b-disposal' : 'b-cancelled'">{{ d.active ? '停用中' : '已结束' }}</span></td>
              </tr>
            </tbody>
          </table>

          <h4 style="margin:16px 0 6px">📦 装盘失败退回复核</h4>
          <table>
            <tbody>
              <tr v-for="r in pendingReturns" :key="r.id">
                <td class="mono tiny">{{ r.code }}<br /><span class="muted">锁定 {{ r.usages.length }} 批</span></td>
                <td class="tiny muted">{{ r.note }}</td>
                <td><button class="green tiny" @click="reviewReturn(r.id)">退回复核入库</button></td>
              </tr>
            </tbody>
          </table>
          <p v-if="!pendingReturns.length" class="muted tiny">无待退回复核</p>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { api, store, uuidKey } from '../api/client'

const now = ref(0)
const board = reactive({ queued: [], cooking: [], done: [], scrapped: [], cancelled: [], batches: [], reworks: [], downtimes: [] })
const jobs = ref([])
const bench = ref([])
const batches = ref([])
const reworks = ref([])
const downtimes = ref([])
const pendingReturns = ref([])
const scanCode = ref('')
const scanned = ref(null)
const dt = reactive({ station: 'STM', start_at: 360, end_at: 480, reason: '设备检修' })
let timer = null

const stations = ['HOT', 'STM', 'CLD']
const stationMap = { HOT: '热菜', STM: '蒸炖', CLD: '冷菜', STD: '标配' }
const stationText = (s) => stationMap[s] || s
const fmt = (sec) => sec == null ? '—' :
  `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`
const isManager = computed(() => store.staff?.role === 'manager')
const canWorkStation = (st) => isManager.value || store.staff?.station === st

const jobText = (s) => ({ queued: '待开做', cooking: '制作中', done: '已做好', scrapped: '报废', cancelled: '已取消' }[s] || s)
const jobBadge = (s) => ({ queued: 'queued', cooking: 'cooking', done: 'ready', scrapped: 'disposal', cancelled: 'cancelled' }[s] || s)
const batchText = (s) => ({ held: '持有中', consumed: '已用尽', scrapped: '已报废', returned: '已退回' }[s] || s)
const batchBadge = (s) => ({ held: 'held', consumed: 'served', scrapped: 'disposal', returned: 'ready' }[s] || s)

// 厨师只看本工位；经理看全部
const actionableJobs = computed(() => {
  const list = [...board.queued, ...board.cooking, ...board.done.slice(0, 8)]
  return isManager.value ? list : list.filter((j) => j.station === store.staff?.station)
})
const openReworks = computed(() => reworks.value.filter((r) => r.status === 'open'))

// 甘特图时间窗与定位
const maxTime = computed(() => {
  let m = now.value
  for (const j of jobs.value) {
    if (j.cook_due_at != null) m = Math.max(m, j.cook_due_at)
  }
  for (const b of batches.value) {
    if (b.wait_deadline != null) m = Math.max(m, b.wait_deadline)
  }
  for (const d of downtimes.value) m = Math.max(m, d.end_at)
  return Math.ceil((m || 0) / 60) * 60
})
const scaleMarks = computed(() => {
  const marks = []
  for (let t = 0; t <= maxTime.value; t += 120) marks.push(t)
  return marks
})
const pct = (t) => (maxTime.value ? (t / maxTime.value) * 100 : 0)
const band = (a, b) => ({ left: pct(a) + '%', width: Math.max(0.5, pct(b) - pct(a)) + '%' })

async function loadAll() {
  try {
    const station = isManager.value ? undefined : store.staff?.station
    const [b, tl, bn, bt, rw, dns, ret] = await Promise.all([
      api.get('/workshop/board' + (station ? `?station=${station}` : '')),
      api.get('/workshop/timeline'),
      api.get('/workshop/bench'),
      api.get('/workshop/batches'),
      api.get('/workshop/reworks'),
      api.get('/workshop/downtimes'),
      isManager.value ? api.get('/workshop/plating/returns') : Promise.resolve([]),
    ])
    now.value = b.now
    Object.assign(board, b)
    jobs.value = tl.jobs
    bench.value = bn.targets
    batches.value = bt
    reworks.value = rw
    downtimes.value = dns
    pendingReturns.value = ret
  } catch (e) { window.$toast(e.message, 'err') }
}

async function startJobs(ids) {
  try {
    const r = await api.post('/workshop/jobs/start', { job_ids: ids }, uuidKey())
    if (r.skipped.length) window.$toast(r.skipped[0].reason)
    else window.$toast(`已开做 ${r.started.length} 个组件，整份预留转耗用`)
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function completeJobs(ids) {
  try {
    const r = await api.post('/workshop/jobs/complete', { job_ids: ids }, uuidKey())
    window.$toast(`组件做好 ${r.ready.length} 个，已入批号持有`)
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function plate(id) {
  try {
    const r = await api.post('/workshop/plating/attempt', { work_item_id: id }, uuidKey())
    if (r.status === 'success') window.$toast(`装盘成功，${fmt(r.finished_at)} 完成，已转待传`)
    else window.$toast(`装盘失败：${JSON.stringify(r.shortage)}`, 'err')
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function scan() {
  if (!scanCode.value) return
  try {
    scanned.value = await api.get(`/workshop/batches/${scanCode.value.trim()}`)
  } catch (e) { window.$toast(e.message, 'err'); scanned.value = null }
}
async function scrap(code) {
  const reason = prompt(`报废批号 ${code} 的原因？`, '跌落污染') ?? ''
  try {
    const r = await api.post('/workshop/batches/scrap', { batch_code: code, reason }, uuidKey())
    window.$toast(`报废 ${r.scrapped_qty} 件，生成补做 ${r.rework_codes.join('、')}`)
    scanned.value = null
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function startRework(id) {
  try {
    const r = await api.post('/workshop/reworks/start', { rework_id: id }, uuidKey())
    window.$toast(`已承接补做，新任务 ${r.job_code}`)
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function addDowntime() {
  try {
    await api.post('/workshop/downtimes', { ...dt }, uuidKey())
    window.$toast('工位停用已设置')
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function reviewReturn(id) {
  try {
    const r = await api.post('/workshop/plating/returns/review', { record_id: id }, uuidKey())
    window.$toast(`已退回复核 ${r.returned.length} 批实物`)
    loadAll()
  } catch (e) { window.$toast(e.message, 'err') }
}

onMounted(() => { loadAll(); timer = setInterval(loadAll, 3000) })
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
.gantt { border: 1px solid var(--line); border-radius: 10px; padding: 8px; background: var(--gray-soft); }
.gantt-scale { position: relative; height: 18px; margin-left: 56px; }
.gantt-mark { position: absolute; font-size: 10px; color: var(--muted); transform: translateX(-50%); font-variant-numeric: tabular-nums; }
.gantt-lane { display: flex; align-items: center; margin: 6px 0; }
.gantt-label { width: 52px; font-size: 12px; font-weight: 700; flex-shrink: 0; }
.gantt-track { position: relative; flex: 1; height: 30px; background: #fff; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
.gantt-bar { position: absolute; top: 4px; height: 22px; border-radius: 5px; font-size: 10px; color: #fff;
  display: flex; align-items: center; padding: 0 6px; white-space: nowrap; overflow: hidden; }
.gantt-bar.g-cooking { background: var(--primary); }
.gantt-bar.g-done { background: var(--green); }
.gantt-bar.g-queued { background: #94a3b8; }
.gantt-bar.g-scrapped { background: var(--red); }
.gantt-bar.g-cancelled { background: #cbd5e1; color: #475569; }
.gantt-wait { position: absolute; bottom: 2px; height: 6px; background: repeating-linear-gradient(45deg, #fbbf24, #fbbf24 4px, #fde68a 4px, #fde68a 8px); border-radius: 3px; }
.gantt-down { position: absolute; top: 0; height: 100%; background: repeating-linear-gradient(45deg, rgba(185,28,28,.28), rgba(185,28,28,.28) 5px, rgba(185,28,28,.1) 5px, rgba(185,28,28,.1) 10px); }
.gantt-now { position: absolute; top: 0; height: 100%; width: 2px; background: var(--blue); z-index: 5; }
</style>
