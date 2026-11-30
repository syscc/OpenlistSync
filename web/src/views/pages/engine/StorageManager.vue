<script setup>
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ElMessageBox } from "element-plus";
import { Plus, RefreshCw } from "@lucide/vue";
import { storageList, storageRemove, storageTypes, storageUpdate } from "@/api/storage";
import { supportedTypes } from "@/utils/storageMount";
import MountEditor from "./MountEditor.vue";
import CloudFiles from "./CloudFiles.vue";

const props = defineProps({ engineId: { type: Number, required: true } });
const emit = defineEmits(["close"]);
const { t } = useI18n();
const mounts = ref([]), types = ref([]), loading = ref(false), failed = ref(false);
const editing = ref(null), editorOpen = ref(false), cloud = ref(null), removing = ref(null), toggling = ref(null);
async function refresh() {
  loading.value = true;
  failed.value = false;
  try {
    const [list, drivers] = await Promise.all([storageList(props.engineId), storageTypes()]);
    mounts.value = list.data;
    types.value = supportedTypes(drivers.data);
  } catch { failed.value = true; }
  finally { loading.value = false; }
}
function edit(row = null) { editing.value = row; editorOpen.value = true; }
async function setEnabled(row, enabled) {
  toggling.value = row.id;
  try {
    await storageUpdate({ id: row.id, enabled: enabled ? 1 : 0, configVersion: row.configVersion });
    await refresh();
  } catch { await refresh(); }
  finally { toggling.value = null; }
}
async function remove(row) {
  try {
    await ElMessageBox.confirm(t("mount.removeConfirm", { name: row.name }), t("common.tips"), { type: "warning", confirmButtonText: t("common.delete"), cancelButtonText: t("common.cancel") });
    removing.value = row.id;
    await storageRemove(row.id);
    await refresh();
  } catch { /* Cancellation needs no message; API errors are displayed centrally. */ }
  finally { removing.value = null; }
}
onMounted(refresh);
</script>

<template>
  <el-dialog :model-value="true" :title="t('mount.manage')" width="min(760px, 94vw)" append-to-body @close="emit('close')">
    <div class="tools">
      <el-button type="primary" :icon="Plus" :disabled="loading || failed || !types.length" @click="edit()">{{ t('mount.add') }}</el-button>
      <el-button :icon="RefreshCw" :loading="loading" @click="refresh">{{ t('mount.refresh') }}</el-button>
    </div>
    <section v-loading="loading" class="mounts" :aria-label="t('mount.manage')">
      <p v-if="failed" role="alert">{{ t('mount.loadError') }}</p>
      <p v-else-if="!loading && !mounts.length">{{ t('mount.empty') }}</p>
      <article v-for="row in mounts" :key="row.id">
        <div><strong>/{{ row.name }}</strong><small>{{ types.includes(row.driverType) ? t(`mount.drivers.${row.driverType}`) : row.driverType }} · {{ row.enabled === 0 ? t('common.disabled') : t('common.enabled') }}</small></div>
        <div class="tools">
          <el-switch :model-value="row.enabled !== 0" :loading="toggling === row.id" :disabled="failed || toggling != null" :aria-label="`${row.name} ${t('common.enabled')}`" @change="setEnabled(row, $event)" />
          <el-button v-if="row.driverType === 'aliyun'" size="small" :disabled="row.enabled === 0" @click="cloud = row">{{ t('mount.files') }}</el-button>
          <el-button :disabled="failed || !types.includes(row.driverType)" size="small" @click="edit(row)">{{ t('common.edit') }}</el-button>
          <el-button type="danger" text size="small" :loading="removing === row.id" :disabled="removing != null || failed" @click="remove(row)">{{ t('common.delete') }}</el-button>
        </div>
      </article>
    </section>
    <MountEditor v-if="editorOpen" :mount="editing" :engine-id="engineId" :types="types" :mounts="mounts" @close="editorOpen = false" @saved="editorOpen = false; refresh()" />
    <CloudFiles v-if="cloud" :engine-id="engineId" :mount="cloud" :mounts="mounts" @close="cloud = null" />
  </el-dialog>
</template>

<style scoped>
.tools, article { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tools .el-button { margin: 0; }
.mounts { min-height: 64px; margin-top: 16px; }
article { justify-content: space-between; padding: 12px 0; border-top: 1px solid var(--border-color); }
strong, small { display: block; overflow-wrap: anywhere; }
small, p { color: var(--text-secondary); }
</style>
