import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = path => readFileSync(new URL(`../${path}`, import.meta.url), "utf8");

test("stage 3 API adapters preserve endpoint methods and payload contracts", () => {
  const system = read("src/api/system.js");
  assert.match(system, /url: "\/settings", method: "get"/);
  assert.match(system, /url: "\/settings", method: "put"[^\n]*data: \{ settings \}/);
  assert.match(system, /url: "\/settings\/api-key"/);
  const job = read("src/api/job.js");
  assert.match(job, /url: "\/job\/links"[^\n]*method: "get", params/);
  assert.match(job, /url: "\/job\/links"[^\n]*method: "post", data/);
  assert.match(job, /url: "\/job\/links"[^\n]*method: "delete", data/);
  assert.match(read("src/api/user.js"), /data: \{ userName \}/);
});

test("one-time API key is held only in component memory and copied explicitly", () => {
  const component = read("src/views/pages/setting/RuntimeSettings.vue");
  assert.match(component, /const displayedKey = ref\(""\)/);
  assert.match(component, /navigator\.clipboard\.writeText\(displayedKey\.value\)/);
  assert.doesNotMatch(component, /localStorage|console\.(log|info|debug)/);
  assert.match(component, /data\.key \|\| ""/);
});

test("session checks use the current-user endpoint rather than readable cookies", () => {
  assert.match(read("src/views/layout.vue"), /await getUser\(\)/);
  assert.doesNotMatch(read("src/views/layout.vue"), /Cookies\.get/);
  assert.doesNotMatch(read("src/views/components/locale.vue"), /Cookies\.get/);
});
