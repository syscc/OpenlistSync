<script setup>
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { ElMessage } from "element-plus";
import { FolderOpen } from "@lucide/vue";
import { storageAction, storageCreate, storageLocalBrowse, storageSmbDiscover, storageUpdate } from "@/api/storage";
import { draftConfig, mountConfigUnchanged, mountPayload, safeSegment } from "@/utils/storageMount";
import { alternateBrowseRoot, remoteBrowsePage, remoteBrowseRequest, remoteCreatedDirectory, remoteFullPath, remoteMkdirRequest, remoteSelectionPath, sftpConnectionSignature } from "@/utils/directoryPicker";
import AliyunAuthorization from "./AliyunAuthorization.vue";
import DirectoryPicker from "./DirectoryPicker.vue";

const props = defineProps({ engineId: Number, mount: Object, types: Array, mounts: Array });
const emit = defineEmits(["close", "saved"]);
const { t } = useI18n();
const saved = props.mount;
const type = saved?.driverType || props.types[0];
const draft = reactive({ id: saved?.id, configVersion: saved?.configVersion, engineId: props.engineId, cacheDays: saved?.cacheDays ?? 30,
  name: saved?.name || "", driverType: type, copyConcurrency: saved?.copyConcurrency || 5, config: draftConfig(type, saved?.config) });
const c = computed(() => draft.config);
const locked = computed(() => saved && draft.driverType === "crypt");
const targets = computed(() => props.mounts.filter(row => row.driverType !== "crypt" && row.enabled !== 0 && row.engineId === props.engineId));
const target = computed(() => targets.value.find(row => row.id === c.value.target_mount_id));
const pending = ref(""), authPending = ref(false), pick = ref(""), options = ref(null), showKey = ref(false);
const testedRoot = ref(""), error = ref(""), issuedAuth = ref({});
let active = true, browseEpoch = 0, pickerGeneration = 0, testedConnection = null;
let cryptBacking = null;
onBeforeUnmount(() => { active = false; ++browseEpoch; });
function resetDriver(next) {
  issuedAuth.value = {}; draft.config = draftConfig(next); options.value = null; error.value = ""; testedRoot.value = "";
  authPending.value = false; showKey.value = false; testedConnection = null;
}
function resetAliyunAuth() {
  const fresh = draftConfig("aliyun");
  for (const key of ["auth_service_url", "client_id", "client_secret", "refresh_token", "refresh_proof", "access_token", "expires_at"]) c.value[key] = fresh[key];
  authPending.value = false; clearIssuedAuth();
}
function clearIssuedAuth() { issuedAuth.value = {}; resetCloudRoot(); }
function resetCloudRoot() { c.value.root_folder_id = "root"; c.value.root_folder_path = "/"; }
function hasSaved(key) {
  if (!saved?.secretState?.[key] || saved.driverType !== draft.driverType) return false;
  const old = draftConfig(saved.driverType, saved.config);
  const identity = { smb: ["host", "port", "username", "domain"], ftp: ["host", "port", "username", "tls"],
    sftp: ["host", "port", "username", "auth_type", "host_key_fingerprint"], aliyun: ["auth_mode", "client_id", "auth_service_url"] }[draft.driverType] || [];
  return identity.every(field => c.value[field] === old[field]);
}
const has = key => Boolean(issuedAuth.value[key] || c.value[key] || hasSaved(key));
const authorized = computed(() => has("refresh_token") && (c.value.auth_mode === "service" ? has("refresh_proof") : c.value.client_id && has("client_secret")));
// Tokens returned from QR claims or directory browsing never populate editable controls.
const payload = () => mountPayload({ ...draft, configUnchanged: saved && !Object.keys(issuedAuth.value).length
  ? mountConfigUnchanged(draft.driverType, saved, draft) : false, config: { ...c.value, ...issuedAuth.value } });
const connection = () => ({ engineId: props.engineId, ...(saved ? { mountId: saved.id } : {}), config: { ...c.value, ...issuedAuth.value } });
watch(() => [c.value.host, c.value.port, c.value.domain, c.value.username, c.value.password, c.value.private_key,
  c.value.private_key_passphrase, c.value.auth_type, c.value.timeout, c.value.host_key_fingerprint], () => { testedRoot.value = ""; testedConnection = null; options.value = null; }, { flush: 'sync' });
function changeSftpAuth() { c.value.private_key = ""; c.value.private_key_passphrase = ""; c.value.password = ""; showKey.value = false; }
function applyAuthorization(values) {
  for (const key of ["auth_service_url", "client_id", "client_secret", "refresh_token", "refresh_proof", "access_token", "expires_at"]) {
    if (values[key] != null) issuedAuth.value[key] = values[key];
  }
}
async function testOrDiscover(action) {
  if (pending.value) return;
  pending.value = action; options.value = null; error.value = "";
  try {
    const { data } = action === "smbDiscover" ? await storageSmbDiscover() : await storageAction(action, connection());
    if (!active) return;
    if (action === "sftpTest") {
      if (!c.value.host_key_fingerprint) c.value.host_key_fingerprint = data.fingerprint;
      c.value.root_path = data.rootPath; testedRoot.value = data.rootPath;
      testedConnection = sftpConnectionSignature(c.value);
      ElMessage.success(t("mount.tested"));
    } else {
      const field = action === "smbDiscover" ? "host" : "share";
      options.value = { field, items: data.map(item => field === "host" ? item.address : (item.name || item)).filter(Boolean) };
    }
  } catch { if (active && action === "sftpTest") testedRoot.value = ""; }
  finally { pending.value = ""; }
}
const startFolder = computed(() => pick.value === "aliyun" ? { id: "root", path: "/" } :
  { path: pick.value === "local" ? undefined : "/", browseBase: "/" });
const joinPath = (parent, name) => `${(parent || "/").replace(/\/$/, "")}/${name}`;
const remoteSignature = () => JSON.stringify([pick.value, c.value.host, c.value.port, c.value.share, c.value.username,
  c.value.auth_type, c.value.host_key_fingerprint, c.value.password, c.value.private_key, c.value.private_key_passphrase]);
function remoteConfig(base) {
  return { ...c.value, ...issuedAuth.value, root_path: base };
}
function ensureSftpTest() {
  const signature = sftpConnectionSignature(c.value);
  if (testedConnection !== signature) throw Error("sftp connection not tested");
}
function checkedTarget() {
  const mount = target.value;
  if (!mount || mount.engineId !== props.engineId || mount.driverType === "crypt" || mount.enabled === 0) throw Error("invalid backing mount");
  return mount;
}
async function loadFolder(folder) {
  const epoch = browseEpoch;
  const generation = pickerGeneration;
  const driver = pick.value;
  const currentRemoteSignature = remoteSignature();
  const valid = () => active && epoch === browseEpoch && generation === pickerGeneration && driver === pick.value;
  if (pick.value === "local") {
    const { data } = await storageLocalBrowse(folder.path);
    if (!valid()) throw Error("stale browse");
    return { ...data, current: { path: data.path }, parent: data.parent && { path: data.parent } };
  }
  if (pick.value === "crypt") {
    const backing = checkedTarget();
    if (!cryptBacking || cryptBacking.id !== backing.id || cryptBacking.configVersion !== backing.configVersion)
      throw Error(t("mount.backingChanged"));
    if (folder.path !== "/" && !folder.path.startsWith("/")) throw Error("invalid target path");
    const { data } = await storageAction("backingBrowse", { engineId: props.engineId, mountId: cryptBacking.id,
      configVersion: cryptBacking.configVersion, path: folder.path });
    if (!valid()) throw Error("stale browse");
    return { current: folder, directories: data.directories.filter(item => safeSegment(item.name)).map(item => ({ name: item.name, path: item.path })) };
  }
  if (["smb", "ftp", "sftp"].includes(pick.value)) {
    if (pick.value === "sftp") ensureSftpTest();
    const base = folder.browseBase || "/";
    const { data } = await storageAction("remoteBrowse", remoteBrowseRequest(pick.value, connection(), remoteConfig(base), folder));
    if (!valid() || currentRemoteSignature !== remoteSignature()) throw Error("stale browse");
    const result = remoteBrowsePage(data, folder);
    result.directories = result.directories.filter(item => safeSegment(item.name || item.path));
    return result;
  }
  const { data } = await storageAction("aliyunBrowse", { ...connection(), parentId: folder.id });
  if (!valid()) throw Error("stale browse");
  if (data.authorization) applyAuthorization(data.authorization);
  return { current: folder, directories: data.directories.map(item => ({ ...item, path: item.path || joinPath(folder.path, item.name) })) };
}
async function createFolder(current, name) {
  if (!safeSegment(name) || pending.value || !active) throw Error("invalid folder create");
  const epoch = browseEpoch, generation = pickerGeneration, driver = pick.value;
  const signature = remoteSignature();
  const valid = () => active && epoch === browseEpoch && generation === pickerGeneration && driver === pick.value
    && signature === remoteSignature();
  const common = { ...connection(), driverType: driver };
  let created;
  if (driver === "aliyun") {
    if (!current?.id) throw Error("missing cloud parent");
    const { data } = await storageAction("aliyunMkdir", { ...common, parentId: current.id, name });
    if (!valid()) throw Error("stale create");
    if (data.authorization) applyAuthorization(data.authorization);
    const directory = data.directory;
    const id = directory?.id;
    if (!id) throw Error("missing created cloud directory id");
    created = { ...directory, name: directory.name || name, path: directory.path || joinPath(current.path, name), id };
  } else if (["smb", "ftp", "sftp"].includes(driver)) {
    if (driver === "sftp") ensureSftpTest();
    if (!current || !current.browseBase) throw Error("missing browse base");
    const { data } = await storageAction("remoteMkdir", remoteMkdirRequest(driver, common, remoteConfig(current.browseBase), current, name));
    if (!valid()) throw Error("stale create");
    if (data.authorization) applyAuthorization(data.authorization);
    created = remoteCreatedDirectory(data, current, name);
  } else if (driver === "crypt") {
    const backing = checkedTarget();
    if (!cryptBacking || cryptBacking.id !== backing.id || cryptBacking.configVersion !== backing.configVersion) {
      ElMessage.warning(t("mount.backingChanged"));
      throw Error("stale backing mount");
    }
    try {
      const { data } = await storageAction("backingMkdir", { engineId: props.engineId, mountId: cryptBacking.id,
        configVersion: cryptBacking.configVersion, path: current.path, name });
      created = data.directory;
    } catch (cause) {
      if (String(cause?.message || "").includes("configuration changed")) ElMessage.warning(t("mount.backingChanged"));
      throw cause;
    }
    if (!valid()) throw Error("stale create");
  } else throw Error("directory creation unavailable");
  if (!valid()) throw Error("stale create");
  ElMessage.success(t("common.success"));
  return created;
}
function switchBrowseRoot(current) {
  if (!["smb", "ftp", "sftp"].includes(pick.value)) return null;
  return alternateBrowseRoot(current, c.value.root_path);
}
function closePicker() { pick.value = ""; ++browseEpoch; ++pickerGeneration; }
function selectFolder(folder) {
  if (pick.value === "crypt") c.value.target_path = folder.path;
  else if (pick.value === "aliyun") { c.value.root_folder_id = folder.id; c.value.root_folder_path = folder.path; }
  else if (pick.value === "local") c.value.root_path = folder.path;
  else c.value.root_path = remoteSelectionPath(folder);
  closePicker();
}
function openPicker(driver) {
  if (driver === "sftp") {
    const signature = sftpConnectionSignature(c.value);
    if (!testedRoot.value || testedConnection !== signature) { error.value = t("mount.testSftpFirst"); return; }
  }
  if (driver === "crypt" && !target.value) return;
  cryptBacking = driver === "crypt" && target.value
    ? { id: target.value.id, configVersion: target.value.configVersion } : null;
  ++pickerGeneration;
  browseEpoch++;
  pick.value = driver;
}
function validate() {
  const name = draft.name.trim(), config = c.value;
  if (!safeSegment(name) || name.includes(":")) return "mount.invalidName";
  if (draft.driverType === "local" && !config.root_path.trim()) return "mount.needRoot";
  if (["smb", "ftp", "sftp"].includes(draft.driverType) && (!config.host.trim() || !Number.isInteger(config.port))) return "mount.needHost";
  if (draft.driverType === "smb" && !config.share.trim()) return "mount.needShare";
  if (draft.driverType === "sftp" && (!config.username.trim() || !has(config.auth_type === "private_key" ? "private_key" : "password"))) return "mount.needSftpAuth";
  if (draft.driverType === "aliyun" && !authorized.value) return "mount.needAuth";
  if (draft.driverType === "crypt" && !locked.value && (!target.value || !config.encryption_key.trim())) return "mount.needCrypt";
}
async function save() {
  if (pending.value || authPending.value) return;
  const invalid = validate();
  if (invalid) { error.value = t(invalid); return; }
  pending.value = "save"; error.value = "";
  try {
    await (saved ? storageUpdate : storageCreate)(payload());
    ElMessage.success(t("common.success")); emit("saved");
  } catch { /* Keep the draft on API errors; the request interceptor shows the reason. */ }
  finally { pending.value = ""; }
}
</script>

<template>
  <el-dialog :model-value="true" append-to-body width="min(660px, 94vw)" :title="t(saved ? 'mount.edit' : 'mount.add')"
    :close-on-click-modal="false" :close-on-press-escape="!pending" :show-close="!pending" @close="emit('close')">
    <el-form label-position="top" class="mount-form" :disabled="Boolean(pending)" @submit.prevent="save">
      <el-form-item :label="t('mount.name')"><el-input v-model="draft.name" :disabled="Boolean(saved)" /></el-form-item>
      <el-form-item :label="t('mount.driver')"><el-select v-model="draft.driverType" :disabled="Boolean(saved)" @change="resetDriver"><el-option v-for="d in types" :key="d" :value="d" :label="t(`mount.drivers.${d}`)" /></el-select></el-form-item>
      <el-form-item :label="t('mount.concurrency')"><el-input-number v-model="draft.copyConcurrency" :min="1" :max="100" :precision="0" :value-on-clear="5" /></el-form-item>
      <el-form-item :label="t('mount.cacheDays')"><el-input-number v-model="draft.cacheDays" :min="-1" :max="2147483647" :precision="0" :value-on-clear="30" :controls="false" /><small>{{ t('mount.cacheDaysHint') }}</small></el-form-item>
      <template v-if="draft.driverType === 'crypt'">
        <el-alert class="wide" type="warning" :closable="false" :title="t('mount.cryptWarning')" :description="t('mount.longNames')" />
        <el-alert class="wide" type="info" :closable="false" :title="t('mount.cryptLocked')" />
        <el-form-item :label="t('mount.target')"><el-select v-model="c.target_mount_id" :disabled="locked" :no-data-text="t('mount.noTargets')" @change="c.target_path = '/'"><el-option v-for="m in targets" :key="m.id" :value="m.id" :label="m.name" /></el-select></el-form-item>
        <el-form-item :label="t('mount.targetPath')"><el-input :model-value="c.target_path" readonly :disabled="locked"><template v-if="!locked" #append><el-button :disabled="!target" :icon="FolderOpen" :aria-label="t('pathSelect.title')" @click="openPicker('crypt')" /></template></el-input></el-form-item>
        <el-form-item :label="t('mount.key')"><el-input v-model="c.encryption_key" type="password" autocomplete="new-password" :disabled="locked" :placeholder="locked ? t('mount.keySaved') : ''" /></el-form-item>
        <el-form-item :label="t('mount.encryptNames')"><el-switch v-model="c.encrypt_dir_names" :disabled="locked" :aria-label="t('mount.encryptNames')" /></el-form-item>
      </template>
      <template v-if="['smb', 'ftp', 'sftp'].includes(draft.driverType)">
        <el-form-item :label="t('mount.host')"><el-input v-model="c.host" /></el-form-item>
        <el-form-item :label="t('mount.port')"><el-input-number v-model="c.port" :min="1" :max="65535" :precision="0" /></el-form-item>
        <el-form-item :label="t('mount.username')"><el-input v-model="c.username" autocomplete="username" /></el-form-item>
        <template v-if="draft.driverType === 'sftp'">
          <el-form-item :label="t('mount.auth')"><el-select v-model="c.auth_type" @change="changeSftpAuth"><el-option v-for="k in ['password','private_key']" :key="k" :value="k" :label="t(`mount.${k}`)" /></el-select></el-form-item>
          <el-form-item :label="t('mount.timeout')"><el-input-number v-model="c.timeout" :min="1" :max="300" /></el-form-item>
          <el-form-item :label="t('mount.fingerprint')"><el-input v-model="c.host_key_fingerprint" placeholder="SHA256:…" /></el-form-item>
          <template v-if="c.auth_type === 'private_key'">
            <el-form-item class="wide" :label="t('mount.private_key')">
              <el-input v-if="showKey" v-model="c.private_key" type="textarea" :rows="4" autocomplete="off" />
              <el-button @click="showKey = !showKey">{{ t(showKey ? 'mount.hideKey' : 'mount.pasteKey') }}</el-button>
              <small v-if="hasSaved('private_key') && !c.private_key">{{ t('mount.kept') }}</small>
            </el-form-item>
            <el-form-item :label="t('mount.passphrase')"><el-input v-model="c.private_key_passphrase" type="password" autocomplete="new-password" :placeholder="hasSaved('private_key_passphrase') && !c.private_key ? t('mount.kept') : ''" /></el-form-item>
          </template>
        </template>
        <el-form-item v-if="c.auth_type !== 'private_key'" :label="t('mount.password')"><el-input v-model="c.password" type="password" autocomplete="new-password" :placeholder="hasSaved('password') ? t('mount.kept') : ''" /></el-form-item>
        <template v-if="draft.driverType === 'ftp'"><el-checkbox v-model="c.passive">{{ t('mount.passive') }}</el-checkbox><el-checkbox v-model="c.tls">{{ t('mount.tls') }}</el-checkbox></template>
        <template v-if="draft.driverType === 'smb'">
          <el-form-item :label="t('mount.share')"><el-input v-model="c.share" /></el-form-item>
          <el-form-item :label="t('mount.domain')"><el-input v-model="c.domain" /></el-form-item>
          <div class="wide actions"><el-button @click="testOrDiscover('smbDiscover')">{{ t('mount.findHost') }}</el-button><el-button :disabled="!c.host" @click="testOrDiscover('smbShares')">{{ t('mount.findShare') }}</el-button></div>
          <el-form-item class="wide" v-if="options" :label="t(options.field === 'host' ? 'mount.host' : 'mount.share')"><el-select :model-value="c[options.field]" :no-data-text="t('mount.noneFound')" @update:model-value="c[options.field] = $event"><el-option v-for="item in options.items" :key="item" :value="item" /></el-select></el-form-item>
        </template>
      </template>
      <el-form-item v-if="'root_path' in c" :label="t('mount.root')" class="wide"><el-input v-model="c.root_path"><template v-if="['local','smb','ftp','sftp'].includes(draft.driverType)" #append><el-button :icon="FolderOpen" :aria-label="t('pathSelect.title')" @click="openPicker(draft.driverType)" /></template></el-input></el-form-item>
      <div v-if="draft.driverType === 'sftp'" class="wide actions"><el-button :loading="pending === 'sftpTest'" :disabled="!c.host || !c.username || !has(c.auth_type === 'private_key' ? 'private_key' : 'password')" @click="testOrDiscover('sftpTest')">{{ t('mount.test') }}</el-button><span v-if="testedRoot">{{ t('mount.tested') }}</span></div>
      <template v-if="draft.driverType === 'aliyun'">
        <el-form-item :label="t('mount.auth')"><el-select v-model="c.auth_mode" @change="resetAliyunAuth"><el-option value="service" :label="t('mount.qr')" /><el-option value="direct" :label="t('mount.direct')" /></el-select></el-form-item>
        <AliyunAuthorization v-if="c.auth_mode === 'service'" class="wide" :engine-id="engineId" :authorized="Boolean(authorized)" @authorized="applyAuthorization($event); resetCloudRoot()" @pending="authPending = $event" />
        <template v-else>
          <el-form-item label="Client ID"><el-input v-model="c.client_id" @input="clearIssuedAuth" /></el-form-item>
          <el-form-item v-for="field in ['client_secret', 'refresh_token']" :key="field" :label="field === 'client_secret' ? 'Client Secret' : 'Refresh Token'"><el-input v-model="c[field]" type="password" autocomplete="new-password" :placeholder="hasSaved(field) ? t('mount.kept') : ''" @input="clearIssuedAuth" /></el-form-item>
        </template>
        <el-form-item :label="t('mount.drive')"><el-select v-model="c.drive_type" @change="resetCloudRoot"><el-option v-for="d in ['resource', 'default', 'backup']" :key="d" :value="d" :label="t(`mount.${d}`)" /></el-select></el-form-item>
        <el-form-item :label="t('mount.root')"><el-input :model-value="c.root_folder_path || c.root_folder_id" readonly><template #append><el-button :disabled="!authorized || authPending" :icon="FolderOpen" :aria-label="t('pathSelect.title')" @click="openPicker('aliyun')" /></template></el-input></el-form-item>
        <el-form-item :label="t('mount.removeWay')"><el-select v-model="c.remove_way"><el-option value="trash" :label="t('mount.trash')" /><el-option value="delete" :label="t('mount.permanent')" /></el-select></el-form-item>
        <el-checkbox v-model="c.rapid_upload">{{ t('mount.rapidUpload') }}</el-checkbox>
        <div class="wide threshold-row"><span>{{ t('mount.rapidUploadLargerThan') }}</span><el-input-number v-model="c.rapid_upload_threshold.value" :min="0" :max="2147483647" :precision="0" :controls="false" :disabled="!c.rapid_upload" /><el-select v-model="c.rapid_upload_threshold.unit" :aria-label="t('home.fileSizeUnit')" :disabled="!c.rapid_upload"><el-option v-for="unit in ['KB','MB','GB']" :key="unit" :label="unit" :value="unit" /></el-select></div>
      </template>
      <el-alert v-if="error" class="wide" type="error" :closable="false" :title="error" />
    </el-form>
    <DirectoryPicker v-if="pick" :key="pickerGeneration" :start="startFolder" :load="loadFolder" :create="['smb','ftp','sftp','aliyun','crypt'].includes(pick) ? createFolder : undefined" :switch-root="['smb','ftp','sftp'].includes(pick) && remoteFullPath('/', c.root_path) !== '/' ? switchBrowseRoot : undefined" @close="closePicker" @select="selectFolder" />
    <template #footer><el-button :disabled="Boolean(pending)" @click="emit('close')">{{ t('common.cancel') }}</el-button><el-button type="primary" :loading="pending === 'save'" :disabled="Boolean(pending) || authPending" @click="save">{{ t('common.confirm') }}</el-button></template>
  </el-dialog>
</template>
<style scoped>
.mount-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 16px; }
.mount-form .el-form-item { min-width: 0; margin-bottom: 0; }
.wide { grid-column: 1 / -1; }
.actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.actions .el-button { margin: 0; }
.threshold-row { display: flex; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
.threshold-row span { color: var(--text-secondary); }
@media (max-width: 600px) { .mount-form { grid-template-columns: minmax(0, 1fr); } }
</style>
