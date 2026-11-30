<script setup>
import { onBeforeUnmount, onMounted, ref } from "vue";
import { ElMessageBox } from "element-plus";
import { useI18n } from "vue-i18n";
import { ArrowUp, Folder, FolderPlus, RefreshCw } from "@lucide/vue";
import { safeSegment } from "@/utils/storageMount";
import { runFolderCreate } from "@/utils/directoryPicker";

// load(folder) => { current: { path, id? }, directories, parent?, roots? }
const props = defineProps({ load: { type: Function, required: true }, create: Function, start: { type: Object, required: true }, switchRoot: Function });
const emit = defineEmits(["close", "select"]);
const { t } = useI18n();
const page = ref(null), history = ref([]), loading = ref(false), failed = ref(false), creating = ref(false), createFailed = ref(false);
let epoch = 0, active = true;
async function browse(folder, trail) {
  const request = ++epoch;
  loading.value = true; failed.value = false; createFailed.value = false; page.value = null;
  try {
    const result = await props.load(folder);
    if (!active || request !== epoch) return;
    page.value = result;
    history.value = trail;
  } catch { if (active && request === epoch) failed.value = true; }
  finally { if (active && request === epoch) loading.value = false; }
}
function enter(folder) { browse(folder, [...history.value, page.value.current]); }
function back() { const parent = history.value.at(-1) || page.value?.parent; if (parent) browse(parent, history.value.slice(0, -1)); }
async function changeRoot() {
  if (!props.switchRoot || !page.value || loading.value || creating.value || failed.value) return;
  const currentPage = page.value;
  const request = ++epoch;
  loading.value = true;
  failed.value = false;
  page.value = null;
  try {
    const root = await props.switchRoot(currentPage.current);
    if (!active || request !== epoch || !root) return;
    await browse(root, []);
  } catch { if (active && request === epoch) failed.value = true; }
  finally { if (active && request === epoch) loading.value = false; }
}
async function createFolder() {
  if (!props.create || creating.value || loading.value || failed.value || !page.value) return;
  const request = epoch, parent = page.value.current;
  creating.value = true; createFailed.value = false;
  let submitted = false;
  try {
    const { value } = await ElMessageBox.prompt(t("pathSelect.newFolder"), t("pathSelect.newFolder"), {
      inputValidator: name => safeSegment(name?.trim()) && !name.includes(":") || t("mount.invalidName"),
    });
    if (!active || request !== epoch || !page.value || failed.value) return;
    submitted = true;
    await runFolderCreate({ create: props.create, parent, name: value.trim(),
      isCurrent: () => active && request === epoch && Boolean(page.value) && !failed.value,
      select: created => emit("select", created) });
  } catch { if (submitted && active && request === epoch) createFailed.value = true; }
  finally { if (active) creating.value = false; }
}
onMounted(() => browse(props.start, []));
onBeforeUnmount(() => { active = false; ++epoch; });
</script>
<template>
  <el-dialog :model-value="true" append-to-body width="min(520px, 94vw)" :title="$t('pathSelect.title')" @close="emit('close')">
    <div class="toolbar">
      <el-button :icon="ArrowUp" :aria-label="$t('mount.parent')" :disabled="loading || creating || failed || (!history.length && !page?.parent)" @click="back" />
      <strong>{{ page?.current?.displayPath || page?.current?.path || start.path || '/' }}</strong>
      <el-button v-if="switchRoot" :disabled="loading || creating || failed" @click="changeRoot">{{ $t(page?.current?.browseBase === '/' ? 'mount.switchRoot' : 'mount.backToRoot') }}</el-button>
      <el-button v-if="create" :icon="FolderPlus" :aria-label="$t('pathSelect.newFolder')" :disabled="!page || loading || failed || creating" :loading="creating" @click="createFolder" />
      <el-button :icon="RefreshCw" :aria-label="$t('mount.refresh')" :loading="loading" :disabled="creating" @click="browse(page?.current || start, history)" />
    </div>
    <div v-if="page?.roots?.length" class="roots"><el-button v-for="root in page.roots" :key="root.path" :disabled="loading || creating" @click="browse(root, [])">{{ root.name }}</el-button></div>
    <p v-if="failed" role="alert">{{ $t('mount.loadError') }}</p>
    <p v-if="createFailed" role="alert">{{ $t('mount.createFolderError') }}</p>
    <ul v-loading="loading">
      <li v-for="dir in page?.directories || []" :key="dir.id ?? dir.path"><el-button link :icon="Folder" :disabled="loading || creating" @click="enter(dir)">{{ dir.name }}</el-button></li>
      <li v-if="!loading && !failed && !page?.directories?.length">{{ $t('mount.noFolders') }}</li>
    </ul>
    <template #footer><el-button :disabled="creating" @click="emit('close')">{{ $t('common.cancel') }}</el-button><el-button type="primary" :disabled="!page || loading || failed || creating" @click="emit('select', page.current)">{{ $t('mount.selectFolder') }}</el-button></template>
  </el-dialog>
</template>
<style scoped>
.toolbar, .roots { display: flex; align-items: center; gap: 8px; }
.toolbar strong { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.roots { flex-wrap: wrap; margin-top: 12px; }
ul { list-style: none; margin: 12px 0; padding: 0; min-height: 48px; max-height: 44vh; overflow-y: auto; }
li { border-bottom: 1px solid var(--border-color); padding: 5px 0; }
li .el-button { max-width: 100%; white-space: normal; overflow-wrap: anywhere; text-align: left; }
</style>
