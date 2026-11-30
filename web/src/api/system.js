import request from "@/utils/request";

export function getSystemConfig() {
  return request({
    url: "/system/config",
    method: "get",
    headers: { isMask: false },
  });
}

export function saveSystemConfig(data) {
  return request({
    url: "/system/config",
    method: "post",
    headers: { isMask: false },
    data,
  });
}

export function revealProxyServer() {
  return request({
    url: "/system/proxy/reveal",
    method: "get",
    headers: { isMask: false },
  });
}

export function testProxyServer(data = {}) {
  return request({
    url: "/system/proxy/test",
    method: "post",
    headers: { isMask: false },
    data,
  });
}

export function getSettings() {
  return request({ url: "/settings", method: "get", headers: { isMask: false } });
}

export function saveSettings(settings) {
  return request({ url: "/settings", method: "put", headers: { isMask: false }, data: { settings } });
}

export function getApiKey(scope = "general") {
  return request({ url: "/settings/api-key", method: "get", params: { scope }, headers: { isMask: false } });
}

export function updateApiKey(data) {
  return request({ url: "/settings/api-key", method: "put", headers: { isMask: false }, data });
}

export function saveLanguage(language) {
  return request({
    url: "/language",
    method: "post",
    headers: { isMask: false },
    data: { language },
  });
}
