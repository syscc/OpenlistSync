export const successfulOperations = ['copy', 'move', 'delete'];

export function successfulFileTotals(stats) {
  return successfulOperations.reduce((sum, key) => ({
    count: sum.count + (stats?.[key]?.count ?? 0), size: sum.size + (stats?.[key]?.size ?? 0),
  }), { count: 0, size: 0 });
}

export function taskDetailQuery(params) {
  const query = { ...params };
  for (const key of ['status', 'type']) if (query[key] == null || query[key] === '') delete query[key];
  if (query.rapidUpload !== 1) delete query.rapidUpload;
  return query;
}
