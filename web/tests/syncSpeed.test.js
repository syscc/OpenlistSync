import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { averageSyncSpeed } from "../src/utils/syncSpeed.js";

const read = path => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");

test("average speed excludes scan time and successful instant-upload bytes", () => {
  assert.equal(averageSyncSpeed({ firstSync: 40, duration: 100, createTime: 0, rapidUploadSize: 200 }, 500), 5);
  assert.equal(averageSyncSpeed({ transferDuration: 10, rapidUploadSize: 200 }, 500), 30);
});

test("average speed supports duration aliases and handles non-transfer runs safely", () => {
  assert.equal(averageSyncSpeed({ syncDuration: 20, rapidUploadBytes: 100 }, 500), 20);
  assert.equal(averageSyncSpeed({ transferDuration: 0, syncDuration: 20 }, 500), 0);
  assert.equal(averageSyncSpeed({ firstSync: null, duration: 20, createTime: 0 }, 500), 0);
});

test("requested controls and retry actions are present in desktop workflows", () => {
  const engine = read("src/views/pages/engine/index.vue");
  assert.match(engine, /copyConcurrency.*:min="1".*:max="100"/s);
  assert.match(engine, /openlistUpdateCopyConcurrency\(editData\.value\.id, concurrency\)/);
  const desktop = read("src/views/pages/home/desktop.vue");
  for (const action of ["toggleAllJobs(false)", "toggleAllJobs(true)", "toggleAllExpanded(false)", "toggleAllExpanded(true)"]) {
    assert.ok(desktop.includes(action));
  }
  assert.match(desktop, /\$t\("home\.jobId"\)/);
  const detail = read("src/views/pages/home/taskDetailDesktop.vue");
  assert.match(detail, /jobRetryFiles\(params\.value\.taskId\)/);
  assert.match(detail, /jobRetryFiles\(params\.value\.taskId, itemId\)/);
  assert.match(read("src/views/pages/home/components/pathSelect.vue"), /node\.level === 0/);
});
