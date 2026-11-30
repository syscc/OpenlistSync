"""Migration recovery drills using only disposable local SQLite databases."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from common import config, sqlInit


REPO_ROOT = Path(__file__).resolve().parents[1]


class UpgradeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "upgrade.sqlite"
        self.config_patch = mock.patch.object(
            config,
            "sysConfig",
            {
                "server": {"passwdStr": "fixture-passphrase", "password": "fixture-password"},
                "db": {"dbname": str(self.db_path)},
            },
        )
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.assertEqual(REPO_ROOT / "common" / "sqlInit.py", Path(sqlInit.__file__).resolve())

    def create_current_database(self):
        sqlInit.init_sql()
        with sqlite3.connect(self.db_path) as db:
            db.execute("update user_list set id=41, userName='fixture-admin' where id=1")
            db.execute("insert into list(id, remark, url, userName, token) values "
                       "(17, 'legacy endpoint', 'https://fixture.invalid', 'fixture-user', 'token-marker')")
            db.execute("insert into job(id, srcPath, dstPath, openlistId, method, remark) "
                       "values (23, '/fixture/src/', '/fixture/dst/', 17, 1, 'job-marker')")
            db.execute("insert into job_task(id, jobId, status, errMsg, taskNum) "
                       "values (29, 23, 2, 'task-marker', '{\"allNum\":1}')")
            db.execute("insert into job_task_item(id, taskId, srcPath, dstPath, fileName, fileSize, "
                       "openlistTaskId, rapidUpload) values (31, 29, '/fixture/src/a', '/fixture/dst/a', "
                       "'a', 12, 'remote-task-marker', 1)")
            db.execute("insert into notify(id, enable, method, params, onlyFailed, remark) "
                       "values (37, 1, 1, '{\"fixture\":true}', 1, 'notify-marker')")
            db.execute("insert into system_config(key, value) values ('fixture-setting', 'setting-marker')")
            db.execute("insert into job_source_snapshot_meta(jobId, initialized, scanTime, entryCount, "
                       "fullScanTime, identity) values (23, 1, 100, 1, 90, 'snapshot-marker')")
            db.execute("insert into job_source_snapshot(jobId, path, isDir, size, fingerprint) "
                       "values (23, 'movie.mkv', 0, 12, 'fingerprint-marker')")
            db.execute("insert into media_scraping_job(id, groupKey, taskName, path, request) "
                       "values (43, 'media-group', 'media-job-marker', '/media', '{\"x\":1}')")
            db.execute("insert into media_scraping_task(id, jobId, taskName, request, updateTime) "
                       "values (47, 43, 'media-task-marker', '{\"y\":2}', 123)")
            db.execute("insert into media_scraping_task_item(id, taskId, srcPath, targetPath, title) "
                       "values (53, 47, '/in/movie', '/out/movie', 'media-item-marker')")
            db.execute("insert into api_key(slot, userId, digest) values (1, 41, 'key-digest-marker')")
            # Encryption is exercised by the crypt restore suite. Migration must preserve
            # stored bytes verbatim even when the optional driver is not installed.
            sealed = {'host': 'test.invalid', 'password': 'sealed:v1:opaque-test-record'}
            db.execute("insert into storage_mount(id, engineId, name, driverType, config) "
                       "select 59,id,'archive','sftp',? from list where systemKey='builtin'", (json.dumps(sealed),))
            db.commit()

    def assert_preserved_and_idempotent(self, version):
        with sqlite3.connect(self.db_path) as db:
            db.execute("update user_list set sqlVersion=? where id=41", (version,))
            if version < 260735:
                db.execute('drop table storage_directory_cache')
                db.execute('alter table storage_mount drop column cacheDays')
                db.execute('alter table storage_mount drop column cacheEpoch')
            if version < 260734:
                for column in ('retryStatus','retryProgress','retryTaskId','retryErrMsg','originalItemId','deleteFingerprint'):
                    db.execute('alter table job_task_item drop column ' + column)
        for _ in range(2):
            sqlInit.init_sql()
            with sqlite3.connect(self.db_path) as db:
                self.assertEqual((41, "fixture-admin", sqlInit.SCHEMA_VERSION), db.execute(
                    "select id, userName, sqlVersion from user_list where id=41").fetchone())
                self.assertEqual((17, "https://fixture.invalid", "fixture-user", "token-marker"), db.execute(
                    "select id, url, userName, token from list where id=17").fetchone())
                self.assertEqual((23, 17, "/fixture/src/", "/fixture/dst/", "job-marker"), db.execute(
                    "select id, openlistId, srcPath, dstPath, remark from job where id=23").fetchone())
                self.assertEqual((29, 23, "task-marker", '{"allNum":1}'), db.execute(
                    "select id, jobId, errMsg, taskNum from job_task where id=29").fetchone())
                self.assertEqual((31, 29, "remote-task-marker", 1), db.execute(
                    "select id, taskId, openlistTaskId, rapidUpload from job_task_item where id=31").fetchone())
                self.assertEqual((37, "{\"fixture\":true}", 1, "notify-marker"), db.execute(
                    "select id, params, onlyFailed, remark from notify where id=37").fetchone())
                self.assertEqual(("setting-marker",), db.execute(
                    "select value from system_config where key='fixture-setting'").fetchone())
                self.assertEqual((1, 100, 1, 90, "snapshot-marker"), db.execute(
                    "select initialized, scanTime, entryCount, fullScanTime, identity "
                    "from job_source_snapshot_meta where jobId=23").fetchone())
                self.assertEqual(("movie.mkv", 12, "fingerprint-marker"), db.execute(
                    "select path, size, fingerprint from job_source_snapshot where jobId=23").fetchone())
                self.assertEqual(("media-job-marker",), db.execute(
                    "select taskName from media_scraping_job where id=43").fetchone())
                self.assertEqual((43, "media-task-marker", '{"y":2}'), db.execute(
                    "select jobId, taskName, request from media_scraping_task where id=47").fetchone())
                self.assertEqual(("/in/movie", "media-item-marker"), db.execute(
                    "select srcPath, title from media_scraping_task_item where id=53").fetchone())
                self.assertEqual(("key-digest-marker",), db.execute(
                    "select digest from api_key where slot=1").fetchone())
                self.assertEqual(('archive', 30, 1), db.execute(
                    "select name,cacheDays,cacheEpoch from storage_mount where id=59").fetchone())
                self.assertEqual(0, db.execute('select count(*) from storage_directory_cache').fetchone()[0])
                stored = json.loads(db.execute("select config from storage_mount where id=59").fetchone()[0])
                self.assertEqual('sealed:v1:opaque-test-record', stored['password'])
                self.assertEqual(1, db.execute(
                    "select count(*) from list where systemKey='builtin'").fetchone()[0])
                self.assertEqual(2, db.execute("select count(*) from list").fetchone()[0])

    def test_old_schema_versions_and_same_version_restart_preserve_rows(self):
        for version in (260729, 260730, 260731, 260732, 260733, 260734, sqlInit.SCHEMA_VERSION):
            with self.subTest(version=version):
                self.db_path = self.root / f"upgrade-{version}.sqlite"
                config.sysConfig["db"]["dbname"] = str(self.db_path)
                self.create_current_database()
                self.assert_preserved_and_idempotent(version)

    def test_sqlite_failure_keeps_version_then_offline_backup_restores_and_migrates(self):
        self.create_current_database()
        with sqlite3.connect(self.db_path) as db:
            db.execute("update user_list set sqlVersion=260729 where id=41")
            db.execute("create table legacy_user_list(id integer primary key, userName text, passwd text, "
                       "sqlVersion integer, createTime integer)")
            db.execute("insert into legacy_user_list select id, userName, passwd, sqlVersion, createTime "
                       "from user_list")
            db.execute("drop table user_list")
            db.execute("alter table legacy_user_list rename to user_list")
            db.commit()
        backup_path = self.root / 'before-upgrade.sqlite'
        with sqlite3.connect(self.db_path) as source, sqlite3.connect(backup_path) as backup:
            source.backup(backup)
        with sqlite3.connect(self.db_path) as db:
            db.execute("create trigger refuse_upgrade before update of sqlVersion on user_list "
                       "begin select raise(abort, 'fixture migration interruption'); end")
            db.commit()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture migration interruption"):
            sqlInit.init_sql()
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual((260729,), db.execute(
                "select sqlVersion from user_list where id=41").fetchone())
            self.assertNotIn('sessionEpoch', {row[1] for row in db.execute('pragma table_info(user_list)')})

        # Restore the known-good pre-upgrade snapshot into a separate file and run again.
        restored = self.root / 'restored.sqlite'
        with sqlite3.connect(backup_path) as backup, sqlite3.connect(restored) as target:
            backup.backup(target)

        with mock.patch.dict(config.sysConfig["db"], {"dbname": str(restored)}):
            sqlInit.init_sql()
            sqlInit.init_sql()
        with sqlite3.connect(restored) as db:
            self.assertEqual((sqlInit.SCHEMA_VERSION,), db.execute(
                "select sqlVersion from user_list where id=41").fetchone())
            self.assertEqual(("key-digest-marker",), db.execute(
                "select digest from api_key where slot=1").fetchone())
            self.assertEqual(("movie.mkv",), db.execute(
                "select path from job_source_snapshot where jobId=23").fetchone())
            self.assertEqual(1, db.execute(
                "select count(*) from list where systemKey='builtin'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
