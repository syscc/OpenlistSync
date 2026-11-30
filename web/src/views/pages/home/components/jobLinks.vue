<script setup>
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { ElMessage, ElMessageBox } from 'element-plus';
import { Clock, Trash2 as Delete, Link, Plus, RefreshCw as Refresh } from '@lucide/vue';
import { addJobLink, deleteJobLinkData, getJobLinks } from '@/api/job';
import { parseTime } from '@/utils/utils';
const { t } = useI18n();
const visible = ref(false), busy = ref(false), mode = ref('list');
const rules = ref([]), jobs = ref([]), active = ref(null), page = ref(1);
const logs = ref({ rows: [], count: 0 });
const emptyForm = () => ({ source: null, targets: [], condition: 'finished', minutes: 0 });
const form = ref(emptyForm());
const names = computed(() => new Map(jobs.value.map(job => [job.id, job.remark])));
const label = id => [names.value.get(id), `#${id}`].filter(Boolean).join(' ');
const valid = computed(() => form.value.source != null && form.value.targets.length && Number.isInteger(form.value.minutes) && form.value.minutes >= 0);
async function run(task) { if (busy.value) return; busy.value = true; try { await task(); } catch { /* request interceptor reports failures */ } finally { busy.value = false; } }
async function loadRules() { const { data } = await getJobLinks(); rules.value = data.rules; jobs.value = data.jobs; }
function open() { visible.value = true; mode.value = 'list'; run(loadRules); }
async function loadLogs(n = 1) { const { data } = await getJobLinks({ id: active.value.id, page: n }); logs.value = data; page.value = n; }
async function remove(action, id) {
  const text = action === 'remove' ? t('jobLinks.confirmRemove') : t('jobLinks.confirmClear');
  try { await ElMessageBox.confirm(text, t('jobLinks.confirmTitle'), { type: 'warning' }); } catch { return; }
  await run(async () => { await deleteJobLinkData({ action, id }); if (mode.value === 'logs') await loadLogs(page.value); else await loadRules(); ElMessage.success(t('jobLinks.done')); });
}
async function save() { if (!valid.value) return; await run(async () => { await addJobLink(form.value); mode.value = 'list'; await loadRules(); ElMessage.success(t('jobLinks.done')); }); }
function showLogs(rule) { active.value = rule; logs.value = { rows: [], count: 0 }; mode.value = 'logs'; run(() => loadLogs()); }
</script>
<template>
  <el-button :icon="Link" @click="open">{{ t('jobLinks.title') }}</el-button>
  <el-dialog v-model="visible" append-to-body width="min(920px, 94vw)" top="6vh" :title="t('jobLinks.title')">
    <div v-loading="busy" class="links-body" :aria-busy="busy">
      <template v-if="mode === 'list'">
        <div class="toolbar"><el-button type="primary" :icon="Plus" @click="form = emptyForm(); mode = 'add'">{{ t('jobLinks.add') }}</el-button>
          <el-button :icon="Delete" type="warning" :disabled="!rules.length" @click="remove('clearAllLogs')">{{ t('jobLinks.clearAll') }}</el-button></div>
        <el-table :data="rules" row-key="id" :empty-text="t('jobLinks.empty')" max-height="55vh">
          <el-table-column :label="t('jobLinks.source')" min-width="130"><template #default="{ row }">{{ label(row.source) }}</template></el-table-column>
          <el-table-column :label="t('jobLinks.condition')" width="120"><template #default="{ row }">{{ t(`jobLinks.${row.condition}`) }}</template></el-table-column>
          <el-table-column :label="t('jobLinks.targets')" min-width="150"><template #default="{ row }">{{ row.targets.map(label).join(', ') }}</template></el-table-column>
          <el-table-column :label="t('common.operate')" width="175"><template #default="{ row }"><el-button link type="primary" :icon="Clock" @click="showLogs(row)">{{ t('jobLinks.logs') }}</el-button><el-button link type="danger" :icon="Delete" @click="remove('remove', row.id)">{{ t('common.delete') }}</el-button></template></el-table-column>
        </el-table>
      </template>
      <el-form v-else-if="mode === 'add'" label-position="top" @submit.prevent="save">
        <el-form-item :label="t('jobLinks.source')"><el-select v-model="form.source" filterable><el-option v-for="job in jobs" :key="job.id" :label="label(job.id)" :value="job.id" /></el-select></el-form-item>
        <el-form-item :label="t('jobLinks.condition')"><el-radio-group v-model="form.condition"><el-radio-button value="success">{{ t('jobLinks.success') }}</el-radio-button><el-radio-button value="finished">{{ t('jobLinks.finished') }}</el-radio-button></el-radio-group></el-form-item>
        <el-form-item :label="t('jobLinks.minutes')"><el-input-number v-model="form.minutes" :min="0" :precision="0" /></el-form-item>
        <el-form-item :label="t('jobLinks.targets')"><el-select v-model="form.targets" multiple filterable><el-option v-for="job in jobs" :key="job.id" :label="label(job.id)" :value="job.id" :disabled="job.id === form.source" /></el-select></el-form-item>
      </el-form>
      <template v-else>
        <div class="toolbar"><strong>{{ label(active.source) }}</strong><el-button :icon="Refresh" @click="run(() => loadLogs())">{{ t('jobLinks.refresh') }}</el-button><el-button :disabled="!logs.count" @click="remove('clearLogs', active.id)">{{ t('jobLinks.clear') }}</el-button></div>
        <el-table :data="logs.rows" row-key="id" :empty-text="t('jobLinks.emptyLog')" max-height="50vh"><el-table-column :label="t('jobLinks.dispatchedAt')" min-width="160"><template #default="{ row }">{{ parseTime(row.runTime) }}</template></el-table-column><el-table-column :label="t('jobLinks.target')" min-width="130"><template #default="{ row }">{{ label(row.target) }}</template></el-table-column><el-table-column prop="result" :label="t('jobLinks.result')" width="120"/><el-table-column prop="detail" :label="t('home.detail')" min-width="140"/></el-table>
        <el-pagination v-if="logs.count > 20" small layout="prev, pager, next" :total="logs.count" :page-size="20" :current-page="page" @current-change="n => run(() => loadLogs(n))" />
      </template>
    </div>
    <template #footer><el-button v-if="mode !== 'list'" @click="mode = 'list'">{{ t('common.back') }}</el-button><el-button v-if="mode === 'add'" type="primary" :disabled="!valid" :loading="busy" @click="save">{{ t('common.save') }}</el-button><el-button v-else-if="mode === 'list'" @click="visible = false">{{ t('common.cancel') }}</el-button></template>
  </el-dialog>
</template>
<style scoped>.links-body{max-height:66vh;overflow:auto;overflow-wrap:anywhere}.toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:12px}.toolbar .el-button{margin-left:0}.el-form-item :deep(.el-select){width:100%}.el-pagination{margin-top:12px}</style>
