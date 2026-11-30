"""Independent receiver for anonymous aggregate synchronization counters."""
import asyncio
import json
import logging
import os
import sqlite3
import threading
from contextlib import closing

import tornado.ioloop
import tornado.web

MAX_BODY_SIZE = 256


class StatsStore:
    def __init__(self, database):
        self.database = os.path.abspath(database)
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(self.database), exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS totals (id INTEGER PRIMARY KEY CHECK(id=1), files TEXT NOT NULL, bytes TEXT NOT NULL)')
            db.execute("INSERT OR IGNORE INTO totals VALUES (1, '0', '0')")

    def add(self, files, byte_count):
        with self.lock, closing(sqlite3.connect(self.database)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT files, bytes FROM totals WHERE id=1').fetchone()
            db.execute('UPDATE totals SET files=?, bytes=? WHERE id=1',
                       (str(int(row[0]) + files), str(int(row[1]) + byte_count)))

    def get(self):
        with self.lock, closing(sqlite3.connect(self.database)) as db, db:
            files, byte_count = db.execute('SELECT files, bytes FROM totals WHERE id=1').fetchone()
        return {'files': str(files), 'bytes': str(byte_count)}


@tornado.web.stream_request_body
class StatsHandler(tornado.web.RequestHandler):
    def initialize(self, store):
        self.store = store

    def set_default_headers(self):
        self.set_header('Cache-Control', 'no-store')

    def log_exception(self, typ, value, tb):
        # Do not include the request (address, path or body) in logs.
        if self.request.method != 'POST':
            logging.getLogger(__name__).warning('Stats request failed')

    def prepare(self):
        self._body = bytearray()
        if self.request.query:
            raise tornado.web.HTTPError(400)
        if self.request.method == 'POST':
            if self.request.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise tornado.web.HTTPError(415)
            if int(self.request.headers.get('Content-Length', '0')) > MAX_BODY_SIZE:
                raise tornado.web.HTTPError(413)
        self.request.connection.set_max_body_size(MAX_BODY_SIZE)

    def data_received(self, chunk):
        if len(self._body) + len(chunk) > MAX_BODY_SIZE:
            if not self._finished:
                self.send_error(413)
        elif not self._finished:
            self._body.extend(chunk)

    def write_error(self, status_code, **kwargs):
        self.set_status(status_code)
        self.finish()

    async def get(self):
        self.set_header('Access-Control-Allow-Origin', '*')
        self.write(await asyncio.to_thread(self.store.get))

    async def post(self):
        try:
            payload = json.loads(self._body)
            if (not isinstance(payload, dict) or set(payload) != {'files', 'bytes'}
                    or any(type(value) is not int or not 0 <= value <= 2**63-1 for value in payload.values())
                    or (not payload['files'] and payload['bytes'])):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise tornado.web.HTTPError(400) from None
        await asyncio.to_thread(self.store.add, payload['files'], payload['bytes'])
        self.set_status(204)
        self.finish()


def make_stats_app(store):
    return tornado.web.Application([(r'/v1/stats', StatsHandler, {'store': store})],
                                   log_function=lambda handler: None, max_body_size=MAX_BODY_SIZE)


def main():
    database = os.environ['STATS_DB_PATH']
    host = os.environ.get('STATS_HOST', '127.0.0.1')
    port = int(os.environ.get('STATS_PORT', '8031'))
    make_stats_app(StatsStore(database)).listen(port, address=host)
    tornado.ioloop.IOLoop.current().start()


if __name__ == '__main__':
    main()
