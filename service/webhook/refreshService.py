import re
import os
import time
import logging
import threading

from common.LNG import G
from service.openlist import openlistService
from service.notify import notifyService


def _refresh_path(client, path):
    logger = logging.getLogger()
    try:
        if not path.endswith('/'):
            path = path + '/'
        client.fileListApi(path, 0, 0, None, path)
        logger.info(f"Refresh success: {path}")
        return True, None
    except Exception as e:
        logger.error(f"Refresh failed: {path}, error: {str(e)}")
        return False, str(e)


def _list_seasons(client, base_path):
    try:
        if not base_path.endswith('/'):
            base_path = base_path + '/'
        content = client.fileListApi(base_path, 0, 0, None, base_path)
        seasons = []
        for name in content.keys():
            if name.endswith('/'):
                m = re.fullmatch(r"Season\s+(\d+)/", name)
                if m:
                    seasons.append(int(m.group(1)))
        return seasons
    except Exception:
        return []


def _season_parent(path):
    """Return the direct parent, including its trailing slash, only for Season N paths."""
    match = re.search(r"/Season\s+\d+$", path.rstrip('/'))
    return path[:match.start() + 1] if match else None


def _resolve_season_path(client, base_path):
    base_path = base_path.rstrip('/')
    if _season_parent(base_path):
        return base_path + '/'
    ss = _list_seasons(client, base_path)
    if ss:
        return f"{base_path}/Season {max(ss)}/"
    return base_path + '/'

def _resolve_season_paths(client, base_path):
    base_path = base_path.rstrip('/')
    if _season_parent(base_path):
        return [base_path + '/']
    ss = _list_seasons(client, base_path)
    if ss:
        return [f"{base_path}/Season {n}/" for n in sorted(ss)]
    return [base_path + '/']

def _find_max_dir(client, parent_dir, prefix):
    """
    通用函数：查找指定目录下以 prefix 为前缀的子目录中，数字后缀最大的那个。
    """
    try:
        # 确保父目录以 / 开头
        if not parent_dir.startswith('/'):
            parent_dir = '/' + parent_dir
        
        dirs = client.filePathList(parent_dir)
        best = None
        best_n = -1
        
        for it in dirs:
            name = it.get('path') or ''
            # name 是纯文件名，不带路径
            if name.startswith(prefix):
                # 提取数字后缀
                m = re.search(r"(\d+)$", name)
                n = int(m.group(1)) if m else 0
                if n > best_n:
                    best_n = n
                    best = name
        return best or f"{prefix}1"
    except Exception:
        return f"{prefix}1"


def _dir_path(path):
    # Canonical trailing slash makes equality and descendant checks use the same directory boundary.
    return re.sub(r'/+', '/', f'/{path}/')


def _target_templates(setting):
    return [_dir_path(p.strip()) for p in re.split(r'[,;:]', setting or '') if p.strip()]


def _expand_target(template, client):
    def replace(match):
        parent, prefix = match.groups()
        return parent + _find_max_dir(client, parent or '/', prefix)

    return re.sub(r'(^|.*?/)([^/]*)\{max\}', replace, template)


def _matches_targets(setting, dsts, client):
    # A static match needs no storage lookup, even if a dynamic template was listed first.
    for template in sorted(_target_templates(setting), key=lambda p: '{max}' in p):
        if '{max}' in template:
            possible = re.compile('[^/]*'.join(re.escape(part) for part in template.split('{max}')))
            if not any(possible.match(d) for d in dsts):
                continue
            template = _expand_target(template, client)
        if any(d.startswith(template) for d in dsts):
            return True
    return False


def _missing_path(message):
    text = (message or '').strip().lower()
    return text == '404 storage entry not found' or re.search(r'(?:^|[:：]\s*)(?:404\s+)?object not found$', text) is not None


_recent_refresh = {}
_recent_refresh_lock = threading.Lock()


def refresh_after_task(job, status):
    logger = logging.getLogger()
    if status not in [2, 3]:
        logger.info(f"Refresh skipped: status {status} not in [2, 3]")
        return
    logger.info(f"Refresh start: job={job.get('remark')}, status={status}")

    openlistId = int(job['openlistId'])
    remark = job.get('remark') or ''
    src = job.get('srcPath') or ''
    dst_value = job.get('dstPath') or ''
    job_identity = job.get('id') or f"{openlistId}:{src}:{dst_value}"
    key = f"{job_identity}:{status}"
    now = time.time()
    with _recent_refresh_lock:
        for stale_key, refreshed_at in tuple(_recent_refresh.items()):
            if now - refreshed_at >= 60:
                _recent_refresh.pop(stale_key, None)
        last = _recent_refresh.get(key)
        if last and now - last < 60:
            logger.info(f"Refresh skipped: duplicate key={key}")
            return
        _recent_refresh[key] = now

    client = openlistService.getClientById(openlistId)
    dsts = [_dir_path(d.strip()) for d in dst_value.split(':') if d.strip()]
    src_norm = re.sub(r"/{2,}", "/", src).rstrip('/') + '/'
    tv_src_env = (os.getenv('TVsource') or '').strip()
    mov_src_env = (os.getenv('MOVsource') or '').strip()
    tv_src_norm = re.sub(r"/{2,}", "/", tv_src_env).rstrip('/') + '/' if tv_src_env else ''
    mov_src_norm = re.sub(r"/{2,}", "/", mov_src_env).rstrip('/') + '/' if mov_src_env else ''
    is_tv = bool(tv_src_norm and src_norm.startswith(tv_src_norm))
    logger.info(f"Refresh context: is_tv={is_tv}, src={src}, dsts={dsts}")
    name = remark
    # 解析二级目录：从源路径中提取根之后到剧名之前的第一级目录
    second_level = None
    try:
        root_norm = tv_src_norm if is_tv else mov_src_norm
        if root_norm and src_norm.startswith(root_norm):
            tail = src_norm[len(root_norm):]
            tail = tail.lstrip('/')
            segs = [s for s in tail.split('/') if s]
            if segs and segs[0] != name:
                second_level = segs[0]
    except Exception:
        second_level = None
    kind = 'TV' if is_tv else 'MOV'
    dst_used = _matches_targets(os.getenv(f'DST_{kind}_TARGETS'), dsts, client)
    env_refresh = os.getenv(f'DST_REFRESH_{kind}' if dst_used else f'SYNC_REFRESH_{kind}')
    logger.info(f"Refresh env config: dst_used={dst_used}, env_refresh={env_refresh}")
    roots = _target_templates(env_refresh)
    if not dst_used and (not roots or not _matches_targets(os.getenv(f'SYNC_{kind}_TARGETS'), dsts, client)):
        logger.info("Refresh skipped: no SYNC refresh roots or no matching SYNC target")
        return

    relative = f'{second_level}/{name}' if second_level else name
    base_paths = [_dir_path(_expand_target(t, client) + relative) for t in roots]
    if dst_used and not base_paths:
        media_root = tv_src_norm if is_tv else mov_src_norm
        if media_root:
            # A nonempty but unusable DST refresh setting historically falls back to root/name.
            base_paths.append(_dir_path(media_root + (name if env_refresh else relative)))

    if not base_paths:
        logger.info("Refresh skipped: no base_paths found")
        return
    
    logger.info(f"Refresh targets: {base_paths}")

    # Carry destination provenance through season expansion and both rounds of deduplication.
    actual = set(dsts)
    resolved = {}
    for base in dict.fromkeys(base_paths):
        required_base = base in actual or (is_tv and not dst_used and _season_parent(base) in actual)
        for path in (_resolve_season_paths(client, base) if is_tv else (base,)):
            path = _dir_path(path)
            resolved[path] = resolved.get(path, False) or required_base or path in actual

    ok_list = []
    failures = []
    for path, required in resolved.items():
        ok, msg = _refresh_path(client, path)
        if ok:
            ok_list.append(path)
        else:
            failures.append((path, msg, required))

    fail_list_str = []
    for path, msg, required in failures:
        if ok_list and not required and _missing_path(msg):
            logger.info(f"Optional refresh path missing (covered by other success): {path}")
        else:
            fail_list_str.append(f"{path} ❌ {msg}")

    logger.info(f"Refresh result: ok={len(ok_list)}, fail={len(fail_list_str)}")

    notify_list = notifyService.getNotifyList(True)
    if not notify_list:
        logger.info("Refresh notify skipped: no notify config")
        return
    title = G('refresh_success_title') if not fail_list_str else G('refresh_failure_title')
    content = (G('refresh_success_content').format("\n".join(ok_list)) if not fail_list_str
               else G('refresh_failure_content').format("\n".join(fail_list_str)))
    for notify in notify_list:
        if notify.get('onlyFailed') and not fail_list_str:
            continue
        try:
            notifyService.sendNotify(notify, title, content, False)
            logger.info(
                "Refresh notification sent: job=%s, notifyId=%s",
                job.get('id'), notify.get('id'))
        except Exception as e:
            logger.error(f"Refresh notify failed: {str(e)}")
            pass
