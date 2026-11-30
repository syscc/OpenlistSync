import request from "@/utils/request";

const send = (method, values) => request({
  url: "/storage", headers: { isMask: false }, method,
  [method === "get" ? "params" : "data"]: values,
});

export const storageTypes = () => send("get", { types: 1 });
export const storageList = engineId => send("get", { engineId });
export const storageCreate = data => send("post", data);
export const storageUpdate = data => send("put", data);
export const storageRemove = id => send("delete", { id });
export const storageLocalBrowse = path => send("get", { action: "localBrowse", ...(path ? { path } : {}) });
export const storageSmbDiscover = () => send("get", { action: "smbDiscover" });
export const storageAction = (action, data) => send("post", { ...data, action });
