<script setup>
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { jobGetTaskItem, jobRetryFiles } from "@/api/job";
import { taskDetailQuery } from "@/utils/taskDetailQuery";
import { useRetryRefresh } from '@/utils/useRetryRefresh';
import { taskItemStatusKeys } from "@/utils/taskItemStatus";
import menuRefresh from "./components/menuRefresh.vue";
import taskDetailTable from "./components/taskDetailTable.vue";
import { ArrowLeft } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import { ElMessage } from "element-plus";

const route = useRoute();
const router = useRouter();
const { t } = useI18n();
const firstQueryValue = (value) => (Array.isArray(value) ? value[0] : value);
const taskItemData = ref({
  dataList: [],
  count: 0,
});
const params = ref({
  taskId: firstQueryValue(route.query.taskId) ?? null,
  pageSize: 10,
  pageNum: 1,
  status: null,
  type: null,
  rapidUpload: 0,
});
const loading = ref(false);
const loadFailed = ref(false);
const retryLoading = ref(false);
const retryAllLoading = ref(false);

let generation = 0;
const followRetry = useRetryRefresh(() => getTaskItemList());
const queued = res => { ElMessage.success(res.msg || t('taskDetail.retryQueued')); followRetry([], true); };
const filterChange = () => { params.value.pageNum = 1; getTaskItemList(); };
const getTaskItemList = () => {
  if (params.value.taskId == null) return;
  loading.value = true;
  loadFailed.value = false;
  const request = ++generation;
  jobGetTaskItem(taskDetailQuery(params.value))
    .then((res) => {
      if (request !== generation) return;
      res.data.dataList.forEach((item) => {
        item.progress = parseInt(item.progress || 0);
        item.progress = item.progress < 100 ? item.progress : 100;
      });
      taskItemData.value = res.data;
      followRetry(res.data.dataList);
    })
    .catch(() => {
      if (request === generation) loadFailed.value = true;
    })
    .finally(() => {
      if (request === generation) loading.value = false;
    });
};

const goback = () => {
  router.go(-1);
};

const pageChange = (val) => {
  params.value.pageSize = val.pageSize;
  params.value.pageNum = val.pageNum;
  getTaskItemList();
};

const retryAll = () => {
  if (retryAllLoading.value || params.value.taskId == null) return;
  retryAllLoading.value = true;
  jobRetryFiles(params.value.taskId)
    .then(queued)
    .finally(() => { retryAllLoading.value = false; });
};

const retryItem = (itemId) => {
  if (retryLoading.value || params.value.taskId == null) return;
  retryLoading.value = true;
  jobRetryFiles(params.value.taskId, itemId)
    .then(queued)
    .finally(() => {
      retryLoading.value = false;
    });
};
</script>

<template>
  <div class="task-detail table-page">
    <div class="top-box">
      <div class="top-left">
        <el-button plain :icon="ArrowLeft" @click="goback" size="small">{{ $t("common.back") }}</el-button>
        <el-select v-model="params.status" :placeholder="$t('taskDetail.filterStatus')" @change="filterChange" clearable class="filter-select">
          <el-option :label="$t(item)" :value="index" v-for="(item, index) in taskItemStatusKeys" :key="item" />
        </el-select>
        <el-select v-model="params.type" :placeholder="$t('taskDetail.filterType')" @change="filterChange" clearable class="type-select">
          <el-option :label="$t('taskDetail.copyCreate')" :value="0" />
          <el-option :label="$t('taskDetail.delete')" :value="1" />
          <el-option :label="$t('taskDetail.move')" :value="2" />
        </el-select>
        <el-checkbox v-model="params.rapidUpload" :true-value="1" :false-value="0" @change="filterChange">{{ t('taskDetail.rapidOnly') }}</el-checkbox>
        <el-button type="primary" plain size="small" :loading="retryAllLoading" @click="retryAll">{{ t('taskDetail.retryAll') }}</el-button>
      </div>
      <div class="top-box-title">{{ t("taskDetail.title") }}</div>
      <menuRefresh :freshInterval="9973" :autoRefresh="false" :loading="loading" :needShow="1" @getData="getTaskItemList" />
    </div>
    <p v-if="loadFailed" role="alert">{{ t('error') }}</p>
    <taskDetailTable v-show="!loadFailed" class="table-page-box" :loading="loading || retryLoading || retryAllLoading" :taskItemData="taskItemData" :current-page="params.pageNum" @pageChange="pageChange" @retry="retryItem" />
  </div>
</template>

<style lang="scss" scoped>
.task-detail {
  .table-page-box {
    overflow: hidden;
    border: 1px solid var(--border-color);
    border-radius: var(--radius-md, 14px);
    box-shadow: var(--shadow-sm, 0 8px 24px rgba(15, 23, 42, 0.05));
  }

  .top-left {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
  }

  .filter-select {
    width: 170px;
  }

  .type-select {
    width: 150px;
  }

  .table-page-box {
    width: 100%;
    height: calc(100% - 54px);
  }
}

@media (max-width: 768px) {
  .task-detail {
    height: auto;
    min-height: 100%;

    .top-box {
      align-items: stretch;

      .top-box-title {
        order: 0;
      }

      :deep(.menu-refresh) {
        order: 2;
        align-self: center;
        margin-left: auto;
      }
    }

    .top-left {
      order: 1;
      width: 100%;
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;

      > .el-button {
        grid-column: 1 / -1;
        justify-self: start;
      }
    }

    .filter-select,
    .type-select {
      width: 100%;
    }

    .table-page-box {
      height: 520px;
      min-height: 520px;
    }
  }
}

@media (max-width: 420px) {
  .task-detail {
    .top-left {
      grid-template-columns: minmax(0, 1fr);

      > .el-button {
        grid-column: auto;
      }
    }
  }
}
</style>
