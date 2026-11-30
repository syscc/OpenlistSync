<script setup>
import { onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { useI18n } from "vue-i18n";
import { getApiKey, getSettings, saveSettings, updateApiKey } from "@/api/system";

const { t } = useI18n();
const settings = ref({ task_save: 0, timeout: 0, source_full_scan_days: 15, aliyun_auth_server: "", anonymous_stats: false });
const savedSettings = ref({});
const enabled = ref({ general: false, execute: false });
const displayedKey = ref("");
const keyScope = ref("general");
const busy = ref(false);

async function load() {
  busy.value = true;
  try {
    const [config, general, execute] = await Promise.all([getSettings(), getApiKey("general"), getApiKey("execute")]);
    settings.value = { ...settings.value, ...config.data };
    savedSettings.value = { ...config.data };
    enabled.value = { general: Boolean(general.data.enabled), execute: Boolean(execute.data.enabled) };
  } finally { busy.value = false; }
}
async function save() {
  const changed = Object.fromEntries(Object.entries(settings.value)
    .filter(([key, value]) => value !== savedSettings.value[key]));
  if (!Object.keys(changed).length) return;
  busy.value = true;
  try {
    const { data } = await saveSettings(changed);
    settings.value = { ...settings.value, ...data };
    savedSettings.value = { ...data };
    ElMessage.success(t("setting.runtimeSaved"));
  }
  finally { busy.value = false; }
}
async function changeKey(scope, action) {
  busy.value = true;
  displayedKey.value = "";
  try {
    const { data } = await updateApiKey({ scope, action });
    enabled.value = { ...enabled.value, [scope]: Boolean(data.enabled) };
    keyScope.value = scope;
    displayedKey.value = data.key || "";
    if (displayedKey.value) ElMessage.warning(t("setting.keyOneTime"));
  } finally { busy.value = false; }
}
async function copyKey() {
  try { await navigator.clipboard.writeText(displayedKey.value); ElMessage.success(t("setting.keyCopied")); }
  catch { ElMessage.error(t("setting.keyCopyFailed")); }
}
onMounted(load);
</script>

<template>
  <section class="runtime-settings" v-loading="busy">
    <article class="settings-card">
      <h2>{{ t("setting.runtimeTitle") }}</h2>
      <el-form label-position="top" @submit.prevent="save">
        <el-form-item :label="t('setting.taskSave')"><el-input-number v-model="settings.task_save" :min="0" /></el-form-item>
        <el-form-item :label="t('setting.timeout')"><el-input-number v-model="settings.timeout" :min="0" /></el-form-item>
        <el-form-item :label="t('setting.fullScanDays')"><el-input-number v-model="settings.source_full_scan_days" :min="0" :precision="2" /></el-form-item>
        <el-form-item :label="t('setting.aliyunAuthServer')"><el-input v-model="settings.aliyun_auth_server" /></el-form-item>
        <el-form-item :label="t('setting.anonymousStats')"><div><el-switch v-model="settings.anonymous_stats" :aria-label="t('setting.anonymousStats')" /><p class="setting-hint">{{ t('setting.anonymousStatsHint') }}</p></div></el-form-item>
        <el-button type="primary" :loading="busy" @click="save">{{ t('common.save') }}</el-button>
      </el-form>
    </article>
    <article class="settings-card">
      <h2>{{ t('setting.apiKeys') }}</h2>
      <p>{{ t('setting.apiKeyWarning') }}</p>
      <div v-for="scope in ['general', 'execute']" :key="scope" class="key-row">
        <strong>{{ t(`setting.apiKeyScope.${scope}`) }}</strong>
        <span>{{ enabled[scope] ? t('common.enabled') : t('common.disabled') }}</span>
        <el-button :disabled="enabled[scope]" :loading="busy" @click="changeKey(scope, 'enable')">{{ t('common.enable') }}</el-button>
        <el-button :disabled="!enabled[scope]" :loading="busy" @click="changeKey(scope, 'reset')">{{ t('setting.keyReset') }}</el-button>
        <el-button :disabled="!enabled[scope]" :loading="busy" @click="changeKey(scope, 'disable')">{{ t('common.disable') }}</el-button>
      </div>
      <div v-if="displayedKey" class="key-reveal" role="status">
        <el-input :model-value="displayedKey" readonly type="password" show-password autocomplete="off" />
        <el-button @click="copyKey">{{ t('setting.keyCopy') }}</el-button>
        <p>{{ t('setting.keyExample') }}</p>
        <code v-if="keyScope === 'execute'">curl -X PUT -H "Authorization: &lt;key&gt;" -H "Content-Type: application/json" -d '{"pause":null,"id":1}' /svr/job</code>
        <code v-else>curl -H "Authorization: &lt;key&gt;" -H "Content-Type: application/json" -X PUT -d '{"pause":null}' /svr/job</code>
      </div>
    </article>
  </section>
</template>

<style scoped>
.runtime-settings { display: grid; gap: 16px; }
.settings-card { min-width: 0; padding: 22px; border: 1px solid var(--border-color); border-radius: var(--radius-md); background: var(--surface-panel); }
h2 { margin: 0 0 16px; color: var(--text-primary); font-size: 18px; }
p { color: var(--text-secondary); }
.setting-hint { margin: 6px 0 0; font-size: 12px; }
.key-row { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 12px 0; border-top: 1px solid var(--border-color); }
.key-row strong { min-width: 100px; }
.key-row span { flex: 1; color: var(--text-secondary); }
.key-reveal { margin-top: 12px; padding: 12px; border-radius: var(--radius-sm); background: var(--surface-inset); overflow-wrap: anywhere; }
.key-reveal code { display: block; white-space: normal; }
@media (max-width: 768px) { .settings-card { padding: 18px 14px; } .key-row { align-items: flex-start; } }
</style>
