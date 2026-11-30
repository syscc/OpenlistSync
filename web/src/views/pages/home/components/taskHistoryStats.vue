<script setup>
import { computed, ref } from "vue";
import { formatDuration, parseSize, parseTime } from "@/utils/utils";
import { jobRetryFiles } from "@/api/job";
import { successfulFileTotals, successfulOperations } from "@/utils/taskDetailQuery";
import { ElMessage } from "element-plus";
import { useI18n } from "vue-i18n";

const { t } = useI18n();
const props = defineProps({ task: { type: Object, required: true } });
const retryLoading = ref(false);

const totals = computed(() => successfulFileTotals(props.task.fileStats));

const retryAll = () => {
  if (retryLoading.value) return;
  retryLoading.value = true;
  jobRetryFiles(props.task.id)
    .then((res) => ElMessage.success(res.msg || t("taskDetail.retryQueued")))
    .finally(() => { retryLoading.value = false; });
};
</script>

<template>
  <details class="history-stats">
    <summary>{{ $t("taskDetail.processedFiles", { count: totals.count }) }} · {{ parseSize(totals.size) }}</summary>
    <dl>
      <dt>{{ $t("current.startAt") }}</dt>
      <dd>{{ parseTime(task.runTime || task.createTime) || $t("taskDetail.unrecorded") }}</dd>
      <dt>{{ $t("taskDetail.endTime") }}</dt>
      <dd>{{ parseTime(task.endTime) || $t("taskDetail.unrecorded") }}</dd>
      <dt>{{ $t("home.duration") }}</dt>
      <dd>{{ task.duration == null ? $t("taskDetail.unrecorded") : formatDuration(task.duration, $t) }}</dd>
      <template v-for="key in successfulOperations" :key="key">
        <dt>{{ $t(`taskDetail.${key}`) }}</dt>
        <dd>{{ $t("taskDetail.filesCount", { count: task.fileStats?.[key]?.count ?? 0 }) }} · {{ parseSize(task.fileStats?.[key]?.size ?? 0) }}</dd>
      </template>
      <template v-if="task.fileStats?.rapidUpload?.count">
        <dt>{{ $t('taskDetail.rapidSubset') }}</dt>
        <dd>{{ $t('taskDetail.filesCount', { count: task.fileStats.rapidUpload.count }) }} · {{ parseSize(task.fileStats.rapidUpload.size) }}</dd>
      </template>
      <template v-if="task.fileStats?.failed">
        <dt>{{ $t("task.fail") }}</dt>
        <dd>{{ $t("taskDetail.filesCount", { count: task.fileStats.failed.count }) }} · {{ parseSize(task.fileStats.failed.size) }}</dd>
      </template>
    </dl>
    <el-button
      v-if="task.fileStats?.failed?.count"
      type="primary"
      size="small"
      :loading="retryLoading"
      @click="retryAll"
    >{{ $t("taskDetail.retryAll") }} ({{ task.fileStats.failed.count }})</el-button>
  </details>
</template>

<style scoped>
.history-stats {
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}

summary {
  cursor: pointer;
  color: var(--text-primary);
}

dl {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 12px;
  margin: 8px 0 0;
}

dt {
  color: var(--text-muted);
}

dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
