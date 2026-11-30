import sqlite3
import unittest
from unittest.mock import patch

from mapper import storageMapper


class StorageSchemaTests(unittest.TestCase):
    def test_init_schema_is_idempotent_and_preserves_legacy_rows(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            create table list(id integer primary key, remark, url, userName, token, engineType, systemKey);
            insert into list values(7,'legacy','https://a.invalid','u','keep','taosync',NULL),
                                   (8,'system','taosync://internal','TaoSync',NULL,'taosync','taosync'),
                                   (9,'legacy2','https://b.invalid','u','keep2',NULL,NULL);
            create table job(id integer primary key, openlistId integer);
            insert into job values(1,7),(2,8),(3,9);
        """)
        storageMapper.initSchema(conn.cursor())
        storageMapper.initSchema(conn.cursor())
        columns = {row[1] for row in conn.execute("PRAGMA table_info(list)")}
        mount_columns = {row[1] for row in conn.execute("PRAGMA table_info(storage_mount)")}
        rows = conn.execute('select job.id, list.id, token, engineType, systemKey, protected, url, userName '
                            'from job join list on openlistId=list.id order by job.id').fetchall()
        self.assertTrue({"engineType", "systemKey", "protected"} <= columns)
        self.assertTrue({"authVersion", "configVersion", "copyConcurrency"} <= mount_columns)
        self.assertEqual(rows, [(1,7,'keep','openlist',None,0,'https://a.invalid','u'),
                                (2,8,None,'builtin','builtin',1,'builtin://internal','OpenListSync'),
                                (3,9,'keep2','openlist',None,0,'https://b.invalid','u')])
        self.assertEqual(3, conn.execute('select count(*) from list').fetchone()[0])
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("insert into list(systemKey) values ('builtin')")

    def test_mount_secrets_are_domain_sealed_and_restored(self):
        config = {"server": {"passwdStr": "test-only-secret"}}
        with patch.object(storageMapper, "getConfig", return_value=config):
            sealed = storageMapper._transform_config("sftp", {"password": "private", "host": "host"}, True)
            self.assertNotIn("private", str(sealed))
            opened = storageMapper._transform_config("sftp", sealed, False)
            self.assertEqual(opened["password"], "private")
            with patch.object(storageMapper, "getConfig", return_value={"server": {"passwdStr": "other-secret"}}):
                with self.assertRaisesRegex(ValueError, "cannot open"):
                    storageMapper._transform_config("sftp", sealed, False)


if __name__ == "__main__":
    unittest.main()
