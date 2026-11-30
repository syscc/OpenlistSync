<script setup>
import { onBeforeUnmount, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { ArrowUp, Folder, RefreshCw } from "@lucide/vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { storageAction } from "@/api/storage";
import { parseSize } from "@/utils/utils";
import { safeSegment } from "@/utils/storageMount";
import DirectoryPicker from "./DirectoryPicker.vue";

const props = defineProps({ engineId: Number, mount: Object, mounts: Array });
const emit = defineEmits(["close"]);
const { t } = useI18n();
const root = `/${props.mount.name}`;
const path = ref(root), entries = ref([]), loading = ref(false), failed = ref(false), busy = ref(false), taskId = ref(null), moving = ref(null);
let active = true;
const request = (action, data) => storageAction(action, { engineId: props.engineId, ...data });
const fullPath = entry => `${path.value}/${entry.name}`;
async function browse(next = path.value) {
  loading.value = true; failed.value = false;
  try { const res = await request("fileList", { path: next }); entries.value = res.data; path.value = next; }
  catch { failed.value = true; }
  finally { loading.value = false; }
}
async function run(action, data) {
  busy.value = true;
  try {
    taskId.value = (await request(action, data)).data.taskId;
    while (active) {
      const res = (await request("fileTask", { taskId: taskId.value, forget: true })).data;
      if (!active) return;
      if ([2, 4, 7].includes(res.state)) {
        if (res.state === 2) ElMessage.success(t("common.success"));
        if (res.state === 7) ElMessage.error(res.error || t("mount.operationFailed"));
        await browse(); break;
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  } catch { /* Shared interceptor displays request failures. */ }
  finally { busy.value = false; taskId.value = null; }
}
async function rename(entry) {
  try {
    const result = await ElMessageBox.prompt(t("mount.name"), t("mount.rename"), { inputValue: entry.name,
      inputValidator: name => safeSegment(name) || t("mount.invalidName"), confirmButtonText: t("common.confirm"), cancelButtonText: t("common.cancel") });
    if (result.value !== entry.name) await run("fileRename", { path: fullPath(entry), name: result.value });
  } catch { /* Cancelled. */ }
}
async function loadTarget(folder) {
  const rows = folder.path === '/' ? props.mounts.filter(row => row.driverType === 'aliyun' && row.enabled !== 0).map(row => ({ name: row.name, is_dir: true })) : (await request('fileList', { path: folder.path })).data;
  const directories = rows.filter(row => row.is_dir && safeSegment(row.name)).map(row => ({ name: row.name, path: `${folder.path === '/' ? '' : folder.path}/${row.name}` }))
    .filter(row => !moving.value?.is_dir || row.path !== fullPath(moving.value));
  return { current: folder, directories };
}
function move(folder) {
  if (folder.path === '/' || folder.path === path.value) { ElMessage.warning(t('mount.otherFolder')); return; }
  const entry = moving.value; moving.value = null;
  run('fileMove', { path: fullPath(entry), destination: `${folder.path}/${entry.name}` });
}
onMounted(() => browse());
onBeforeUnmount(() => { active = false; });
</script>
<template>
  <el-dialog :model-value="true" append-to-body width="min(760px, 94vw)" :title="t('mount.files')" :show-close="!busy" :close-on-click-modal="!busy" :close-on-press-escape="!busy" @close="emit('close')">
    <div class="bar"><el-button :icon="ArrowUp" :aria-label="t('mount.parent')" :disabled="busy || loading || path === root" @click="browse(path.slice(0, path.lastIndexOf('/')))" /><strong>{{ path }}</strong>
      <el-button :icon="RefreshCw" :aria-label="t('mount.refresh')" :disabled="busy" :loading="loading" @click="browse()" /></div>
    <p v-if="failed" role="alert">{{ t('mount.loadError') }}</p>
    <ul v-loading="loading"><li v-for="entry in entries" :key="entry.name">
      <div><el-button v-if="entry.is_dir" link :icon="Folder" :disabled="busy || loading" @click="browse(fullPath(entry))">{{ entry.name }}</el-button>
        <span v-else>{{ entry.name }} · {{ parseSize(entry.size) }}</span></div>
      <div><el-button size="small" :disabled="busy || loading" @click="rename(entry)">{{ t('mount.rename') }}</el-button><el-button size="small" :disabled="busy || loading" @click="moving = entry">{{ t('taskDetail.move') }}</el-button></div>
    </li><li v-if="!entries.length && !loading && !failed">{{ t('empty') }}</li></ul>
    <DirectoryPicker v-if="moving" :start="{path: '/'}" :load="loadTarget" @close="moving = null" @select="move" />
    <template v-if="busy" #footer><el-button :disabled="taskId == null" @click="request('fileCancel', { taskId }).catch(() => {})">{{ t('common.cancel') }}</el-button></template>
  </el-dialog>
</template>
<style scoped>
.bar, li { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.bar strong, li > div { min-width: 0; overflow-wrap: anywhere; }
ul { list-style: none; padding: 0; min-height: 64px; max-height: 52vh; overflow-y: auto; }
li { flex-wrap: wrap; border-bottom: 1px solid var(--border-color); padding: 8px 0; }
li .el-button.is-link { max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
</style>
