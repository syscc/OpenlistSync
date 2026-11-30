import { onScopeDispose } from 'vue';

// Follow only retry rows on the visible page, not an entire history table forever.
export function useRetryRefresh(refresh) {
  let timer, mounted = true;
  onScopeDispose(() => { mounted = false; clearTimeout(timer); });
  return (rows = [], justQueued = false) => {
    clearTimeout(timer);
    if (mounted && (justQueued || rows.some(row => row.retryStatus === 0 || row.retryStatus === 1))) {
      timer = setTimeout(refresh, justQueued ? 300 : 1500);
    }
  };
}
