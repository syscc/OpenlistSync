import logging
import time

from common.LNG import G
from mapper import jobLinkMapper


def create(req):
    source, targets = req.get('source'), req.get('targets')
    condition, minutes = req.get('condition'), req.get('minutes', 0)
    if type(source) is not int or not isinstance(targets, list) or not targets or any(type(t) is not int for t in targets):
        raise ValueError(G('link_select_jobs'))
    if condition not in ('finished', 'success'):
        raise ValueError(G('link_invalid_condition'))
    if type(minutes) is not int or not 0 <= minutes <= 2147483647:
        raise ValueError(G('link_invalid_delay'))
    return jobLinkMapper.create(source, set(targets), condition, minutes)


def history(linkId, page):
    result = jobLinkMapper.history(linkId, page)
    for row in result['rows']:
        if row['detail'] in ('link_target_disabled', 'link_updating', 'link_start_failed', 'link_interrupted'):
            row['detail'] = G(row['detail'])
    return result


def dispatchDue(now=None):
    from service.syncJob import jobService

    now = int(time.time()) if now is None else int(now)
    for row in jobLinkMapper.due(now):
        if not jobLinkMapper.claim(row['id'], now):
            continue
        try:
            client = jobService.getJobClientById(row['target'])
        except Exception as exc:
            try:
                jobLinkMapper.setResult(row['id'], 'failed', str(exc))
            except Exception:
                logging.getLogger().exception(G('link_dispatch_failed'))
            continue
        if client.job.get('enable') != 1 or not client.runLock.acquire(False):
            try:
                jobLinkMapper.setResult(row['id'], 'skipped',
                                        'link_target_disabled' if client.job.get('enable') != 1 else 'link_updating')
            except Exception:
                logging.getLogger().exception(G('link_dispatch_failed'))
            continue
        # After doJob hands off to JobTask, the task owns the run lock. A failed
        # history write must never release that live execution's lock.
        try:
            started = client.doJob(lockAcquired=True)
        except Exception as exc:
            try:
                jobLinkMapper.setResult(row['id'], 'failed', str(exc))
            except Exception:
                logging.getLogger().exception(G('link_dispatch_failed'))
            client.finishRun()
            continue
        if not started:
            try:
                jobLinkMapper.setResult(row['id'], 'failed', 'link_start_failed')
            except Exception:
                logging.getLogger().exception(G('link_dispatch_failed'))
            continue
        try:
            jobLinkMapper.setResult(row['id'], 'executed')
        except Exception:
            logging.getLogger().exception(G('link_dispatch_failed'))


def startScheduler():
    from service.syncJob.jobClient import getScheduler

    jobLinkMapper.recoverInterrupted()
    getScheduler().add_job(dispatchDue, 'interval', seconds=5, id='job-links', replace_existing=True,
                           coalesce=True, max_instances=1)
