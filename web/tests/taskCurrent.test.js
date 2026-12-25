import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { computed, ref } from "vue";

const componentSource = readFileSync(new URL("../src/views/pages/home/components/taskCurrent.vue", import.meta.url), "utf8")
  .split("<script setup>")[1]
  .split("</script>")[0]
  .replace(/^import .*;\s*$/gm, "");

function createHarness() {
  let now = 1000;
  let beforeUnmount;
  const requests = [];
  const timers = [];
  class FakeDate extends Date {
    static now() { return now; }
  }
  const request = params => new Promise((resolve, reject) => requests.push({ params, resolve, reject }));
  const state = new Function(
    "ref", "computed", "watch", "onMounted", "onBeforeUnmount", "defineProps", "defineEmits",
    "useI18n", "useMediaQuery", "jobGetTaskCurrent", "jobPut", "parseSize", "parseTime",
    "ElMessage", "ElMessageBox", "averageSyncSpeed", "Date", "setTimeout", "setInterval", "clearInterval",
    `${componentSource}\nreturn { current, cuTaskList, cuTaskSelect, toTableParams, changeTaskCu, dealWithCurrent, getTaskList, endRefresh };`,
  )(
    ref, computed, () => {}, () => {}, callback => { beforeUnmount = callback; },
    () => ({ jobId: "8" }), () => () => {}, () => ({ t: key => key }), () => ref(false), request, () => {},
    () => 0, () => "", () => {}, () => ({ confirm: () => Promise.resolve() }), () => 1, FakeDate,
    (callback, delay) => { timers.push({ callback, at: now + delay }); return timers.length; },
    () => 1, () => {},
  );
  return {
    ...state,
    requests,
    tick(ms) {
      now += ms;
      for (const timer of timers.splice(0).filter(item => item.at <= now)) timer.callback();
    },
    unmount() { beforeUnmount?.(); },
  };
}

const flushPromises = async () => {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
};

const running = createTime => ({
  createTime,
  duration: 1,
  firstSync: null,
  doingTask: [],
  size: { wait: 0, running: 0, success: 0, fail: 0, other: 0 },
  num: { wait: 0, running: 0, success: 0, fail: 0, other: 0 },
});

test("a stale status failure does not back off the newly selected status", async () => {
  const state = createHarness();
  state.current.value = { createTime: 1 };
  state.cuTaskSelect.value = 2;
  state.getTaskList();
  state.changeTaskCu(7);
  state.requests[0].reject(new Error("old status failed"));
  await flushPromises();
  assert.equal(state.requests.length, 2);
  assert.equal(state.requests[1].params.status, 7);
  state.requests[1].resolve({ data: { dataList: [], count: 0 } });
  await flushPromises();
});

test("a prior run response cannot overwrite details for a new run", async () => {
  const state = createHarness();
  state.current.value = { createTime: 1 };
  state.cuTaskSelect.value = 2;
  state.getTaskList();
  state.dealWithCurrent(null);
  state.dealWithCurrent(running(2));
  state.requests[0].resolve({ data: { dataList: [{ fileName: "old" }], count: 1 } });
  await flushPromises();
  assert.equal(state.requests.length, 2);
  assert.deepEqual(state.cuTaskList.value, []);
  state.requests[1].resolve({ data: { dataList: [{ fileName: "new" }], count: 1 } });
  await flushPromises();
  assert.deepEqual(state.cuTaskList.value.map(row => row.fileName), ["new"]);
});

test("a current detail failure keeps the retry backoff", async () => {
  const state = createHarness();
  state.current.value = { createTime: 1 };
  state.cuTaskSelect.value = 2;
  state.getTaskList();
  state.requests[0].reject(new Error("current status failed"));
  await flushPromises();
  state.getTaskList();
  assert.equal(state.requests.length, 1);
  state.tick(9973);
  state.getTaskList();
  assert.equal(state.requests.length, 2);
});

test("unmount prevents a stale detail request from mutating or retrying", async () => {
  const state = createHarness();
  state.current.value = { createTime: 1 };
  state.cuTaskSelect.value = 2;
  state.getTaskList();
  state.changeTaskCu(7);
  state.unmount();
  state.requests[0].reject(new Error("unmounted request failed"));
  await flushPromises();
  assert.equal(state.requests.length, 1);
});
