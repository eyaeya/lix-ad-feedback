"""本机数据目录：只让本人可读写，写一半不会留下坏文件。"""

import os
import stat
import tempfile
import unittest
from unittest import mock

import lix_test_support  # noqa: F401  把 scripts/ 加进导入路径
from lix import session
from lix.errors import LixError


class HomeFilesTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = session.Home(os.path.join(self.temporary.name, "lix-home"))

    def modes(self):
        return (stat.S_IMODE(self.home.path.stat().st_mode),
                {path.name: stat.S_IMODE(path.stat().st_mode) for path in self.home.path.iterdir()})

    def test_saved_file_round_trips_and_is_readable_by_the_owner_only(self):
        self.home.save_json(session.SESSION_FILE, {"note": "中文内容", "n": 1})
        self.assertEqual(self.home.load_json(session.SESSION_FILE), {"note": "中文内容", "n": 1})
        self.assertEqual(self.modes(), (0o700, {session.SESSION_FILE: 0o600}))

    def test_missing_or_unusable_file_reads_as_absent(self):
        path = self.home.path
        path.mkdir(parents=True)
        for content in (None, b'{"partial": ', b"[]", b"not json at all", b""):
            if content is not None:
                path.joinpath(session.SESSION_FILE).write_bytes(content)
            with self.subTest(content=content):
                self.assertIsNone(self.home.load_json(session.SESSION_FILE))

    def test_saving_again_replaces_the_whole_file_and_leaves_no_temp_files(self):
        self.home.save_json(session.SESSION_FILE, {"version": 1})
        self.home.save_json(session.SESSION_FILE, {"version": 2})
        self.assertEqual(self.home.load_json(session.SESSION_FILE), {"version": 2})
        self.assertEqual([path.name for path in self.home.path.iterdir()], [session.SESSION_FILE])

    def test_failed_save_keeps_the_previous_file_and_reports_nothing_private(self):
        self.home.save_json(session.SESSION_FILE, {"version": 1})
        with mock.patch.object(session.json, "dumps", side_effect=ValueError("private-detail")):
            with self.assertRaises(LixError) as caught:
                self.home.save_json(session.SESSION_FILE, {"version": 2})
        self.assertEqual(caught.exception.status, "upstream")
        self.assertNotIn("private-detail", str(caught.exception))
        self.assertEqual(self.home.load_json(session.SESSION_FILE), {"version": 1})
        self.assertEqual([path.name for path in self.home.path.iterdir()], [session.SESSION_FILE])

    @unittest.skipIf(os.name != "posix", "权限位只在类 Unix 系统上有意义")
    def test_existing_loose_directory_is_tightened(self):
        self.home.path.mkdir(parents=True, mode=0o755)
        os.chmod(self.home.path, 0o755)
        self.home.save_json(session.SESSION_FILE, {})
        self.assertEqual(self.modes(), (0o700, {session.SESSION_FILE: 0o600}))

    def test_delete_removes_only_the_named_file(self):
        self.home.save_json(session.SESSION_FILE, {"a": 1})
        self.home.save_json(session.IDENTITY_FILE, {"b": 2})
        self.home.delete(session.SESSION_FILE)
        self.home.delete(session.SESSION_FILE)
        self.assertIsNone(self.home.load_json(session.SESSION_FILE))
        self.assertEqual(self.home.load_json(session.IDENTITY_FILE), {"b": 2})

    def test_path_helpers_point_into_the_home_directory(self):
        self.assertEqual(self.home.session_path(), self.home.path / "session.json")
        self.assertEqual(self.home.identity_path(), self.home.path / "identity.json")
        self.assertEqual(self.home.pending_path(), self.home.path / "pending-login.json")


if __name__ == "__main__":
    unittest.main()
