import time
import re
import threading
import os
from common.LNG import G, set_context_lang
from service.notify import notifyService


def handleWebhook(req):
    result = {
        'job': None,
        'refresh': []
    }
    title = None
    text = None
    if isinstance(req, dict):
        # 兼容 apikey 在第一层的情况，无论是否在 title/text 中找到
        if 'apikey' in req:
            req_apikey_val = str(req.get('apikey')).strip()
            # 临时存入 req 以便后续验证逻辑使用（虽然 req 本身就是 dict，但为了逻辑清晰）
            req['apikey'] = req_apikey_val

    # API Key 验证逻辑（前置）
    # 只要配置了 API Key，无论是否解析出 remark，都要验证
    # 注意：必须在 parse_tv_title_to_remark 之前验证，因为如果 title/text 为 None，
    # 之前的逻辑会直接跳过。但现在我们需要在这里拦截。
    # 从 req 中获取 apikey（如果是 dict）
    req_key = None
    if isinstance(req, dict):
        req_key = (req.get('apikey') or '').strip()
    
    api_key_env = (os.getenv('WEBHOOK_APIKEY') or '').strip()
    # 只有当环境变量中有值，且值不为空时，才进行验证
    # 如果环境变量配置了但为空（如 WEBHOOK_APIKEY=），则视为不启用验证
    if api_key_env:
        if req_key != api_key_env:
            try:
                import logging
                logging.getLogger().warning("Webhook ignored: apikey mismatch")
            except Exception:
                pass
            result['job'] = 'ignored: apikey mismatch'
            return result

    if isinstance(req, dict):
        title = req.get('title')
        text = req.get('text')
        if title is None and text is None:
            for k in ['message', 'msg', 'body']:
                v = req.get(k)
                if v:
                    text = str(v)
                    break
    def parse_tv_title_to_remark(s):
        if not s:
            return None
        if '已入库' not in s:
            return None
        # 优化正则：支持 "剧名 (年份) S01 E01 已入库" 或 "剧名 (年份) S01E01 已入库" 等多种格式
        # 只要能提取出 "剧名 (年份)" 即可，中间的内容不做严格限制
        m = re.search(r"\s*(.+?\(\d{4}\)).*?已入库", s)
        if m:
            return m.group(1).strip()
        m2 = re.search(r"^\s*(.+?\(\d{4}\))", s)
        if m2:
            return m2.group(1).strip()
        return None
    remark = parse_tv_title_to_remark(title) or parse_tv_title_to_remark(text)
    
    def parse_second_level(s):
        if not s:
            return None
        m = re.search(r"类别[:：]\s*([^\n\r，,；;]+)", s)
        if m:
            val = m.group(1).strip()
            # 清理可能的括号说明等
            val = re.sub(r"\s+", " ", val)
            return val if val else None
        return None
    
    if remark:
        delay = req.get('delay', None)
        def _read_env_file(key):
            try:
                with open(os.path.join('data', 'env'), 'r', encoding='utf-8') as f:
                    for line in f:
                        s = line.strip()
                        if not s or s.startswith('#') or '=' not in s:
                            continue
                        k, v = s.split('=', 1)
                        if k.strip() == key:
                            return v.strip()
            except Exception:
                return None
        if delay is None:
            raw = os.getenv('WEBHOOK_DELAY') or _read_env_file('WEBHOOK_DELAY') or '30'
            try:
                delay = int(raw)
            except Exception:
                delay = 30
        else:
            try:
                delay = int(delay)
            except Exception:
                delay = 30
        def _trigger():
            nonlocal remark
            trigger_started = time.monotonic()
            try:
                if req.get('__lang'):
                    set_context_lang(req['__lang'])
                import logging
                lg = logging.getLogger()
                try:
                    lg.info(f"Webhook trigger start: remark={remark}")
                except Exception:
                    pass
                from mapper import jobMapper
                jobs = jobMapper.getJobList()
                target = next((j for j in jobs if j.get('remark') == remark), None)
                if target and int(target.get('enable', 0)) == 1:
                    from service.syncJob import jobService
                    jobService.doJobManual(int(target['id']))
                    try:
                        lg.info(f"Webhook manual run existing job id={int(target['id'])}")
                    except Exception:
                        pass
                else:
                    from mapper import openlistMapper
                    openlists = openlistMapper.getExternalOpenlistList()
                    if not openlists:
                        try:
                            notify_list = notifyService.getNotifyList(True)
                            if notify_list:
                                for n in notify_list:
                                    try:
                                        notifyService.sendNotify(
                                            n,
                                            G('webhook_no_engine_title'),
                                            G('webhook_no_engine_content'),
                                            False)
                                    except Exception:
                                        pass
                        except Exception:
                            pass
                        return
                    
                    openlistId = None
                    webhook_engine_name = os.getenv('WEBHOOK_OPENLIST_NAME')
                    
                    if webhook_engine_name:
                        webhook_engine_name = webhook_engine_name.strip()
                        target_op = next((op for op in openlists if op.get('remark') == webhook_engine_name), None)
                        if target_op:
                            openlistId = int(target_op['id'])
                        else:
                            # 如果指定了引擎但未找到，发送通知并停止
                            try:
                                lg.error(f"Webhook configured engine '{webhook_engine_name}' not found")
                                notify_list = notifyService.getNotifyList(True)
                                if notify_list:
                                    for n in notify_list:
                                        try:
                                            notifyService.sendNotify(
                                                n,
                                                G('webhook_error_title'),
                                                G('webhook_engine_not_found').format(webhook_engine_name),
                                                False)
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            return
                    else:
                        # 默认使用第一个引擎
                        openlistId = int(openlists[0]['id'])

                    from service.openlist import openlistService
                    client = None
                    try:
                        client = openlistService.getClientById(openlistId)
                    except Exception:
                        client = None
                    def _is_tv(s):
                        if not s:
                            return False
                        return bool(re.search(r"\bS\d{1,2}\b", s, re.I) or re.search(r"\bE\d{1,3}\b", s, re.I) or re.search(r"E\d{1,3}-E?\d{1,3}", s, re.I))
                    def _directory_exists(path):
                        try:
                            return client.pathExists(path, True)
                        except Exception:
                            return False
                    tv_flag = _is_tv(title) or _is_tv(text)
                    tv_src = os.getenv('TVsource') or ''
                    mov_src = os.getenv('MOVsource') or ''
                    media_root = tv_src if tv_flag else mov_src
                    # 二级目录开关
                    second_level_enable = (os.getenv('SECOND', 'false').lower() in ['1','true','yes'])
                    second_level = parse_second_level(title or '') or parse_second_level(text or '')
                    has_src = False
                    
                    # 尝试查找源目录，支持半角冒号转全角冒号
                    final_remark = remark
                    if client is not None:
                        source_check_started = time.monotonic()
                        # 精确检查媒体目录，避免强制刷新并扫描大型父目录。
                        root_for_list = media_root
                        if second_level_enable and second_level:
                            root_for_list = re.sub(r"/{2,}", "/", f"{media_root.rstrip('/')}/{second_level}")
                        if _directory_exists(f"{root_for_list.rstrip('/')}/{remark}"):
                            has_src = True
                        elif ':' in remark:
                            remark_cn = remark.replace(':', '：')
                            if _directory_exists(f"{root_for_list.rstrip('/')}/{remark_cn}"):
                                has_src = True
                                final_remark = remark_cn
                        elif '：' in remark:
                            remark_en = remark.replace('：', ':')
                            if _directory_exists(f"{root_for_list.rstrip('/')}/{remark_en}"):
                                has_src = True
                                final_remark = remark_en
                        lg.info(
                            "Webhook stage source_check: remark=%s, exists=%s, elapsed=%.3fs",
                            remark, has_src, time.monotonic() - source_check_started)
                    
                    # 更新 remark 为实际存在的目录名（如果有替换）
                    remark = final_remark
                    
                    force_create = False
                    try:
                        force_create = bool(req.get('force', False)) or (os.getenv('WEBHOOK_FORCE_CREATE', 'false').lower() in ['1','true','yes'])
                    except Exception:
                        force_create = False
                    if not has_src and not force_create:
                        try:
                            notify_list = notifyService.getNotifyList(True)
                            if notify_list:
                                title2 = G('webhook_source_missing_title')
                                content2 = G('webhook_source_path').format(
                                    f"{media_root.rstrip('/')}/{remark}")
                                for n in notify_list:
                                    try:
                                        notifyService.sendNotify(n, title2, content2, False)
                                    except Exception:
                                        pass
                        except Exception:
                            pass
                        return
                    def _pick(prefix):
                        if client is None:
                            return f"{prefix}1"
                        try:
                            # 1. 如果 prefix 包含路径分隔符，则解析出父目录和前缀
                            if '/' in prefix:
                                parent_dir = os.path.dirname(prefix)
                                search_prefix = os.path.basename(prefix)
                                if not parent_dir.startswith('/'):
                                    parent_dir = '/' + parent_dir
                            else:
                                parent_dir = '/'
                                search_prefix = prefix
                                
                            dirs = client.filePathList(parent_dir)
                            best = None
                            best_n = -1
                            for it in dirs:
                                name = it.get('path') or ''
                                if name.startswith(search_prefix):
                                    m = re.search(r"(\d+)$", name)
                                    n = int(m.group(1)) if m else 0
                                    if n > best_n:
                                        best_n = n
                                        best = name
                            return best or f"{search_prefix}1"
                        except Exception:
                            if '/' in prefix:
                                return os.path.basename(prefix) + "1"
                            return f"{prefix}1"

                    # 辅助函数：统一替换 {max}
                    def _resolve_max_placeholder(path_str):
                        def max_replacer(match):
                            parent = match.group(1) # e.g. "/a/b/" or ""
                            prefix = match.group(2) # e.g. "disk"
                            
                            # 构造 _pick 需要的参数：如果是 / 下的，传文件名；否则传完整路径前缀
                            
                            arg = prefix
                            if parent:
                                arg = parent + prefix
                            
                            best_name = _pick(arg)
                            
                            # _pick 返回的是纯文件名 (best_name)
                            # 我们需要重新组装
                            if not parent:
                                return f"/{best_name}"
                            return f"{parent}{best_name}"

                        return re.sub(r"(^|.*?/)([^/]*)\{max\}", max_replacer, path_str)

                    # 组装源目录（支持二级目录）
                    if second_level_enable and second_level:
                        srcPath = f"{media_root.rstrip('/')}/{second_level}/{remark}/"
                    else:
                        srcPath = f"{media_root.rstrip('/')}/{remark}/"
                    dst_env = os.getenv('DST_TV_TARGETS') if tv_flag else os.getenv('DST_MOV_TARGETS')
                    dsts = []
                    if dst_env and client is not None:
                        target_check_started = time.monotonic()
                        try:
                            raw_dst = [p.strip() for p in re.split(r"[,;:]", dst_env) if p and p.strip() != '']
                            for base in raw_dst:
                                # 支持 {max} 语法
                                base = _resolve_max_placeholder(base)
                                if not base.startswith('/'):
                                    base = '/' + base
                                base = re.sub(r"/{2,}", "/", base).rstrip('/')
                                # 二级目录下的存在性检测
                                base_for_list = base
                                if second_level_enable and second_level:
                                    base_for_list = f"{base}/{second_level}"
                                if _directory_exists(f"{base_for_list.rstrip('/')}/{remark}"):
                                    if second_level_enable and second_level:
                                        dsts = [f"{base}/{second_level}/{remark}/"]
                                    else:
                                        dsts = [f"{base}/{remark}/"]
                                    break
                        except Exception:
                            pass
                        lg.info(
                            "Webhook stage target_check: remark=%s, matched=%s, elapsed=%.3fs",
                            remark, bool(dsts), time.monotonic() - target_check_started)
                    if not dsts:
                        sync_env = os.getenv('SYNC_TV_TARGETS') if tv_flag else os.getenv('SYNC_MOV_TARGETS')
                        if sync_env:
                            raw = [p.strip() for p in re.split(r"[,;:]", sync_env) if p and p.strip() != '']
                            for base in raw:
                                # 支持 {max} 语法
                                base = _resolve_max_placeholder(base)
                                if not base.startswith('/'):
                                    base = '/' + base
                                base = re.sub(r"/{2,}", "/", base).rstrip('/')
                                if second_level_enable and second_level:
                                    dsts.append(f"{base}/{second_level}/{remark}/")
                                else:
                                    dsts.append(f"{base}/{remark}/")
                        else:
                            try:
                                notify_list = notifyService.getNotifyList(True)
                                if notify_list:
                                    for n in notify_list:
                                        try:
                                            notifyService.sendNotify(
                                                n,
                                                G('webhook_no_targets_title'),
                                                G('webhook_no_targets_content'),
                                                False)
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            return
                    from service.syncJob import jobService
                    payload = {
                        'enable': 1,
                        'remark': remark,
                        'srcPath': srcPath,
                        'dstPath': ':'.join(dsts),
                        'openlistId': openlistId,
                        'useCacheT': 1,
                        'scanIntervalT': 1,
                        'useCacheS': 0,
                        'scanIntervalS': 0,
                        'method': 0,
                        'isCron': 2,
                        'interval': None,
                        'exclude': None,
                        'year': None,
                        'month': None,
                        'day': None,
                        'week': None,
                        'day_of_week': None,
                        'hour': None,
                        'minute': None,
                        'second': None,
                        'start_date': None,
                        'end_date': None
                    }
                    try:
                        lg.info(f"Webhook create payload: dstPath={payload['dstPath']}")
                    except Exception:
                        pass
                    create_started = time.monotonic()
                    jobService.addJobClient(payload)
                    jobs2 = jobMapper.getJobList()
                    created = next((j for j in jobs2 if j.get('remark') == remark and int(j.get('openlistId', 0)) == openlistId), None)
                    if created:
                        jobService.doJobManual(int(created['id']))
                        try:
                            lg.info(
                                "Webhook created and manual run job id=%s, create_elapsed=%.3fs, total_elapsed=%.3fs",
                                int(created['id']), time.monotonic() - create_started,
                                time.monotonic() - trigger_started)
                        except Exception:
                            pass
            except Exception:
                try:
                    import logging
                    logging.getLogger().exception(
                        "Webhook trigger error after %.3fs", time.monotonic() - trigger_started)
                except Exception:
                    pass
        try:
            threading.Timer(int(delay), _trigger).start()
            result['job'] = {'remark': remark, 'scheduled_after_sec': int(delay)}
        except Exception as e:
            result['job'] = str(e)
    if 'jobId' in req and req['jobId'] is not None and str(req['jobId']).strip() != '':
        try:
            from service.syncJob import jobService
            jobService.doJobManual(int(req['jobId']))
            result['job'] = 'triggered'
        except Exception as e:
            result['job'] = str(e)
    if 'openlistId' in req and 'paths' in req and req['openlistId'] is not None and req['paths']:
        from service.openlist import openlistService
        client = openlistService.getClientById(int(req['openlistId']))
        for p in req['paths']:
            if p is None:
                continue
            path = str(p).strip()
            if path == '':
                continue
            if not path.startswith('/'):
                path = '/' + path
            if not path.endswith('/'):
                path = path + '/'
            status = 'ok'
            msg = None
            try:
                client.fileListApi(path, 0, 0, None, path)
            except Exception as e:
                status = 'error'
                msg = str(e)
            result['refresh'].append({'path': path, 'status': status, 'msg': msg})
            time.sleep(0.01)
    return result
