<script setup>
import taskItemStatus from '@/utils/taskItemStatus';
defineProps({ item: { type: Object, required: true } });
</script>

<template>
  <div v-if="item.retryStatus != null" class="retry-outcome">
    {{ $t('taskDetail.lastRetry', { id: item.retryTaskId }) }} · {{ taskItemStatus(item.retryStatus) }}
    <el-progress v-if="item.retryStatus === 1" :percentage="Math.min(100, Math.max(0, Number(item.retryProgress) || 0))" />
    <div v-if="item.retryErrMsg">{{ item.retryErrMsg }}</div>
  </div>
</template>

<style scoped>
.retry-outcome { margin-block: .35rem; color: var(--el-text-color-secondary); overflow-wrap: anywhere; }
</style>
