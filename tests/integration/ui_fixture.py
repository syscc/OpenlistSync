"""Loopback backend for source_ui.mjs. Refuse to write outside its fresh temporary cwd."""
import asyncio
import json
import os
import secrets
import sqlite3
from pathlib import Path

from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from common import config, httpApp, sqlInit
from service.storage import storageService


def main():
    runtime = Path.cwd().resolve()
    checkout = Path(__file__).resolve().parents[2]
    if (runtime != Path(os.environ['SOURCE_UI_RUNTIME']).resolve() or runtime.name != 'runtime'
            or not runtime.parent.name.startswith('source-ui-') or runtime.is_relative_to(checkout)
            or any(runtime.iterdir())):
        raise RuntimeError('Refusing to use a nonempty or non-fixture working directory')
    for module in (config, httpApp, sqlInit, storageService):
        if not Path(module.__file__).resolve().is_relative_to(checkout):
            raise RuntimeError('Backend module is outside the candidate checkout')
    data = runtime / 'data'
    data.mkdir(mode=0o700)
    db = data / 'fixture.sqlite'
    config.sysConfig = {'db': {'dbname': str(db)}, 'server': {
        'port': 18194, 'password': os.environ['SOURCE_UI_ADMIN_PASSWORD'], 'passwdStr': secrets.token_urlsafe(48),
        'expires': 1, 'log_level': 1, 'console_level': 2, 'log_save': 0, 'task_save': 0, 'timeout': 1,
        'source_full_scan_days': 0, 'aliyun_auth_server': 'http://127.0.0.1:18194', 'max_copy': 2, 'anonymous_stats': False}}
    sqlInit.init_sql()
    with sqlite3.connect(db) as conn:
        engine, = conn.execute("select id from list where systemKey='builtin'").fetchone()
        conn.executemany("insert into job(id,openlistId,remark,enable,isCron,interval,srcPath,dstPath,method) "
                         "values(?,?,?,1,?,1440,?,'/target/',0)",
                         [(31, engine, 'Timer fixture', 0, '/source/timer/'), (32, engine, 'Manual fixture', 2, '/source/')])
        conn.execute('insert into job_task(id,jobId,status) values(80,32,3)')
        conn.executemany("insert into job_task_item(taskId,srcPath,dstPath,fileName,fileSize,isPath,type,status,rapidUpload) "
                         "values(80,'/source/','/target/',?,4,0,0,?,?)", [('rapid.bin',2,1), ('retry.bin',7,0)])
    for name in ('source', 'target'):
        directory = runtime.parent / name
        directory.mkdir()
        storageService.addMount(dict(engineId=engine, name=name, driverType='local', config={'root_path': str(directory)}))
    (runtime.parent / 'source' / 'retry.bin').write_bytes(b'demo')
    app = httpApp.make_app(config.sysConfig['server'], front_dir=str(runtime))

    async def serve():
        sockets = bind_sockets(18194, address='127.0.0.1')
        server = HTTPServer(app)
        server.add_sockets(sockets)
        print(json.dumps({'ready': True}), flush=True)
        await asyncio.Event().wait()

    asyncio.run(serve())


if __name__ == '__main__':
    main()
