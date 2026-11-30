export function remoteFullPath(base, relative) {
  const parts = [base, relative].filter(Boolean).join("/").split("/").filter(Boolean);
  return `/${parts.join("/")}`;
}

export function remoteBrowsePage(data, folder) {
  const relativePath = folder.path || "/";
  const browseBase = folder.browseBase || "/";
  const directories = (data.directories || []).map(item => {
    const name = item.name || item.path;
    const path = remoteFullPath(relativePath, name);
    return { ...item, name, path, browseBase };
  });
  return { current: { path: relativePath, browseBase, displayPath: remoteFullPath(browseBase, relativePath) }, directories };
}

export function remoteBrowseRequest(driverType, connection, config, folder) {
  return {
    ...connection,
    driverType,
    config: { ...config, root_path: folder.browseBase || "/" },
    path: folder.path || "/",
  };
}

export function remoteMkdirRequest(driverType, connection, config, parent, name) {
  return { ...remoteBrowseRequest(driverType, connection, config, parent), name };
}

export function sftpConnectionSignature(config) {
  return JSON.stringify([config.host, config.port, config.username, config.auth_type, config.host_key_fingerprint]);
}

export function remoteSelectionPath(folder) {
  return remoteFullPath(folder.browseBase || "/", folder.path || "/");
}

export function alternateBrowseRoot(current, configuredRoot) {
  return { path: "/", browseBase: current?.browseBase === "/" ? remoteFullPath("/", configuredRoot) : "/" };
}

export async function runFolderCreate({ create, parent, name, isCurrent, select }) {
  if (!isCurrent()) return null;
  const created = await create(parent, name);
  if (!isCurrent()) return null;
  select(created);
  return created;
}

export function remoteCreatedDirectory(data, parent, name) {
  const directory = data.directory || {};
  return {
    ...directory,
    name: directory.name || name,
    path: remoteFullPath(parent.path, directory.name || name),
    browseBase: parent.browseBase,
  };
}
