<script setup>
import { ref } from "vue";
import { ElMessageBox } from "element-plus";
import { FolderPlus } from "@lucide/vue";
import { openlistGetPath, openlistMkdir } from "@/api/job";
import { safeSegment } from "@/utils/storageMount";
import { useI18n } from "vue-i18n";

const props = defineProps({ openlistId: Number });
const emit = defineEmits(["submit"]);
const { t } = useI18n();
const dialogShow = ref(false), selected = ref(null), tree = ref(null), saving = ref(false);
function show() { selected.value = null; dialogShow.value = true; }
async function loadNode(node, resolve, reject) {
  const parent = node.level ? node.data.path : "/";
  try {
    const { data } = await openlistGetPath(props.openlistId, parent);
    resolve(data.filter(item => safeSegment(item.path)).map(item => ({ label: item.path, path: `${parent}${item.path}/` })));
  } catch { reject(); }
}
async function createFolder(parent) {
  if (saving.value) return;
  const engineId = props.openlistId;
  saving.value = true;
  try {
    const { value } = await ElMessageBox.prompt(parent.path, t("pathSelect.newFolder"), {
      inputValidator: value => safeSegment(value?.trim()) && !value.includes(':') || t("mount.invalidName"),
      confirmButtonText: t("common.confirm"), cancelButtonText: t("common.cancel"),
    });
    if (engineId !== props.openlistId || !dialogShow.value) return;
    const label = value.trim(), path = `${parent.path}${label}/`;
    await openlistMkdir({ openlistId: engineId, path });
    if (!tree.value || !dialogShow.value || engineId !== props.openlistId) return;
    const node = tree.value.getNode(parent.path);
    if (node.loaded) {
      if (!tree.value.getNode(path)) tree.value.append({ label, path }, parent);
      node.expand(); tree.value.setCurrentKey(path);
    } else node.expand(() => tree.value?.setCurrentKey(path));
    selected.value = path;
  } catch { /* Request errors are reported by the interceptor; cancelling the prompt is harmless. */ }
  finally { saving.value = false; }
}
function submit() { if (selected.value) emit("submit", selected.value); dialogShow.value = false; }
defineExpose({ show });
</script>
<template>
  <el-dialog v-model="dialogShow" top="8vh" width="min(520px, 94vw)" append-to-body :close-on-click-modal="false" :show-close="!saving" :close-on-press-escape="!saving" :title="t('pathSelect.title')">
    <el-tree v-if="dialogShow" ref="tree" :key="openlistId" node-key="path" :load="loadNode" lazy highlight-current @node-click="item => selected = item.path">
      <template #default="{ node, data }"><span class="dir"><span :title="data.path">{{ data.label }}</span><el-button link type="primary" :icon="FolderPlus" :aria-label="t('pathSelect.newFolder')" :title="t('pathSelect.newFolder')" :disabled="saving || node.loading || node.level === 0" @click.stop="createFolder(data)" /></span></template>
    </el-tree>
    <template #footer><el-button :disabled="saving" @click="dialogShow = false">{{ t('common.cancel') }}</el-button><el-button type="primary" :disabled="!selected || saving" @click="submit">{{ selected ? t('common.confirm') : t('pathSelect.selectFirst') }}</el-button></template>
  </el-dialog>
</template>
<style scoped>
.dir { display: flex; align-items: center; justify-content: space-between; flex: 1; min-width: 0; gap: 8px; }
.dir span { overflow: hidden; text-overflow: ellipsis; }
</style>
