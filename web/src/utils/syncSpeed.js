export function averageSyncSpeed(current, doneSize) {
  const duration = Number(current.transferDuration ?? current.syncDuration ?? (current.firstSync == null
    ? 0 : current.duration + current.createTime - current.firstSync));
  const rapidBytes = Number(current.rapidUploadSize ?? current.rapidUploadBytes ?? 0);
  const transferredBytes = Math.max(0, Number(doneSize || 0) - (Number.isFinite(rapidBytes) ? rapidBytes : 0));
  return Number.isFinite(duration) && duration > 0 ? transferredBytes / duration : 0;
}
