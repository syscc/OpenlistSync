export const isBuiltin = row => row?.engineType === "builtin" && row?.systemKey === "builtin" && Number(row?.protected) === 1;
export const isProtected = row => row?.engineType === "builtin" || row?.systemKey === "builtin" || Number(row?.protected) === 1;
export const engineLabel = (row, t) => isBuiltin(row) ? t("engine.builtin") : [row.url || row.userName || "OpenList", row.remark].filter(Boolean).join(" · ");

const defaults = {
  local: { root_path: "" },
  smb: { host: "", port: 445, share: "", domain: "", username: "", password: "", root_path: "" },
  ftp: { host: "", port: 21, username: "", password: "", root_path: "", passive: true, tls: false },
  sftp: { host: "", port: 22, username: "", auth_type: "password", password: "", private_key: "", private_key_passphrase: "", host_key_fingerprint: "", timeout: 30, root_path: "/" },
  aliyun: { auth_mode: "service", auth_service_url: "", client_id: "", client_secret: "", refresh_token: "", refresh_proof: "", access_token: "", expires_at: 0, drive_type: "resource", root_folder_id: "root", root_folder_path: "/", remove_way: "trash", rapid_upload: true, rapid_upload_threshold: { value: 10, unit: "MB" } },
  crypt: { target_mount_id: null, target_path: "/", encryption_key: "", encrypt_dir_names: false },
};
export const supportedTypes = types => Array.isArray(types) ? types.filter(type => Object.hasOwn(defaults, type)) : [];
export const isSecret = key => ["password", "private_key", "private_key_passphrase", "client_secret", "refresh_token", "refresh_proof", "access_token", "encryption_key"].includes(key);

// Read only known non-secret fields from a listing; never echo saved credentials into a form.
export function draftConfig(type, saved = {}) {
  const config = { ...defaults[type] };
  for (const key of Object.keys(config)) if (!isSecret(key) && saved[key] != null) config[key] = saved[key];
  if (type === "aliyun" && !saved.auth_mode && saved.client_id && !saved.auth_service_url) config.auth_mode = "direct";
  if (type === "aliyun") config.rapid_upload_threshold = saved.rapid_upload_threshold
    ? { ...saved.rapid_upload_threshold }
    : { value: saved.rapid_upload_min_mb ?? 10, unit: "MB" };
  return config;
}

export function mountPayload(draft) {
  const { id, copyConcurrency = 5, cacheDays = 30, engineId, name, driverType, config, configVersion } = draft;
  if (id != null && (driverType === "crypt" || draft.configUnchanged === true)) return { id, cacheDays, copyConcurrency };
  return { ...(id == null ? {} : { id, ...(configVersion == null ? {} : { configVersion }) }),
    engineId, name: name.trim(), driverType, copyConcurrency, cacheDays,
    config: Object.fromEntries(Object.keys(defaults[driverType]).map(key => [key, config[key]])) };
}

export function mountConfigUnchanged(type, saved = {}, draft = {}) {
  const original = draftConfig(type, saved.config);
  const current = draft.config || {};
  return Object.keys(original).every(key => JSON.stringify(current[key]) === JSON.stringify(original[key]));
}

export function safeSegment(name) {
  return typeof name === "string" && name.trim() !== "" && name !== "." && name !== ".." &&
    !/[\\/]/.test(name) && !Array.from(name).some(c => c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127);
}
