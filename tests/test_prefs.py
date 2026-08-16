import errno
import io
import os
import pickle
import stat
import struct
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from configshell.prefs import Prefs
from configshell.shell import ConfigShell

ACCESS_ACL = 'system.posix_acl_access'
DEFAULT_ACL = 'system.posix_acl_default'


def unpickle(data):
    return pickle.loads(data)  # noqa: S301 data written by the test itself


class PrefsSaveTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'prefs.bin'
        borg_state = patch.object(Prefs, '_Prefs__borg_state', {'_prefs': {}})
        borg_state.start()
        self.addCleanup(borg_state.stop)
        self.prefs = Prefs(self.path)
        self.prefs['example'] = 'updated'

    def set_acl(self, path, name):
        if not hasattr(os, 'setxattr'):
            self.skipTest('POSIX ACL xattrs are unavailable')
        # Linux POSIX ACL xattr version 2 with a named user and a mask.
        acl = struct.pack('<I', 2)
        named_uid = os.geteuid()
        for tag, permissions, qualifier in (
            (1, 7, 0xFFFFFFFF),  # Owner
            (2, 4, named_uid),
            (4, 0, 0xFFFFFFFF),  # Owning group
            (16, 4, 0xFFFFFFFF),  # Mask
            (32, 0, 0xFFFFFFFF),  # Other
        ):
            acl += struct.pack('<HHI', tag, permissions, qualifier)
        try:
            os.setxattr(path, name, acl)
        except OSError as error:
            if error.errno in {errno.ENOSYS, errno.ENOTSUP}:
                self.skipTest('The temporary filesystem does not support POSIX ACLs')
            raise

    def test_save_syncs_parent_after_rename(self):
        synced = []
        fsync = os.fsync

        def record_sync(fd):
            synced.append(os.fstat(fd))
            if stat.S_ISDIR(synced[-1].st_mode):
                self.assertTrue(self.path.is_file())
            else:
                self.assertFalse(self.path.exists())
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=record_sync):
            self.prefs.save()

        file_stat, dir_stat = synced
        self.assertTrue(os.path.samestat(file_stat, self.path.stat()))
        self.assertTrue(os.path.samestat(dir_stat, self.path.parent.stat()))

    def test_save_preserves_existing_access_acl(self):
        self.path.touch()
        self.set_acl(self.path, ACCESS_ACL)
        expected = os.getxattr(self.path, ACCESS_ACL)

        self.prefs.save()

        self.assertEqual(os.getxattr(self.path, ACCESS_ACL), expected)

    def test_save_does_not_add_access_acl_to_existing_file(self):
        self.path.touch(mode=0o640)
        self.set_acl(self.path.parent, DEFAULT_ACL)
        probe = self.path.with_name('acl-probe')
        probe.touch(mode=0o640)
        self.assertTrue(os.getxattr(probe, ACCESS_ACL))

        self.prefs.save()

        self.assertNotIn(ACCESS_ACL, os.listxattr(self.path))

    def test_existing_file_replacement_starts_private(self):
        self.path.touch(mode=0o644)
        self.path.chmod(0o644)
        initial_modes = []
        original_open = os.open

        def record_mode(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if flags & os.O_CREAT:
                initial_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return fd

        old_umask = os.umask(0o022)
        try:
            with patch.object(os, 'open', side_effect=record_mode):
                self.prefs.save()
        finally:
            os.umask(old_umask)

        self.assertEqual(initial_modes, [0o600])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)

    def test_save_rejects_read_only_file(self):
        original = b'original preferences'
        self.path.write_bytes(original)
        self.path.chmod(0o444)
        if os.access(self.path, os.W_OK):
            self.skipTest('Current user can write to mode 0444 files')

        with self.assertRaises(PermissionError):
            self.prefs.save()

        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o444)

    def test_save_load_round_trip(self):
        self.prefs.save()
        self.prefs._prefs = {}
        self.prefs.load()
        self.assertEqual(self.prefs['example'], 'updated')

    def saved_prefs(self):
        return unpickle(self.path.read_bytes())

    def test_save_caps_path_history(self):
        history = [f'/path{i}' for i in range(25)]
        self.prefs['path_history'] = history
        self.prefs['path_history_index'] = 24

        self.prefs.save()

        saved = self.saved_prefs()
        self.assertEqual(saved['path_history'], history[-10:])
        self.assertEqual(saved['path_history_index'], 9)
        self.assertEqual(saved['example'], 'updated')
        # The in-memory history is left alone.
        self.assertIs(self.prefs['path_history'], history)
        self.assertEqual(len(history), 25)
        self.assertEqual(self.prefs['path_history_index'], 24)

    def test_save_keeps_current_path_after_going_back(self):
        history = [f'/path{i}' for i in range(25)]
        for index, expected in ((3, history[3:13]), (15, history[15:25]), (0, history[:10])):
            with self.subTest(index=index):
                self.prefs['path_history'] = history
                self.prefs['path_history_index'] = index

                self.prefs.save()

                saved = self.saved_prefs()
                self.assertEqual(saved['path_history'], expected)
                self.assertEqual(saved['path_history'][saved['path_history_index']], history[index])

    def test_save_keeps_at_least_one_path(self):
        self.prefs['path_history'] = ['/', '/a', '/b']
        self.prefs['path_history_index'] = 2
        for limit in (0, -1):
            with self.subTest(limit=limit), patch.object(Prefs, 'max_saved_path_history', limit):
                self.prefs.save()

                saved = self.saved_prefs()
                self.assertEqual(saved['path_history'], ['/b'])
                self.assertEqual(saved['path_history_index'], 0)

    def test_save_leaves_short_or_missing_history_alone(self):
        cases = {
            'short': {'path_history': ['/', '/a'], 'path_history_index': 1},
            'exactly at limit': {
                'path_history': [f'/path{i}' for i in range(10)],
                'path_history_index': 4,
            },
            'empty': {'path_history': [], 'path_history_index': 0},
            'unset': {'path_history': None, 'path_history_index': None},
            'missing': {},
        }
        for name, history_prefs in cases.items():
            with self.subTest(name):
                self.prefs._prefs = {'example': 'updated', **history_prefs}

                self.prefs.save()

                self.assertEqual(self.saved_prefs(), self.prefs._prefs)

    def test_save_shrinks_oversized_prefs_file(self):
        history = [f'/path{i}' for i in range(10_000)]
        self.path.write_bytes(pickle.dumps(
            {'path_history': history, 'path_history_index': 9_999}, 2))
        original_size = self.path.stat().st_size
        self.prefs.load()

        self.prefs.save()

        saved = self.saved_prefs()
        self.assertEqual(saved['path_history'], history[-10:])
        self.assertEqual(saved['path_history_index'], 9)
        self.assertLess(self.path.stat().st_size, original_size // 100)

    def test_new_file_mode_follows_umask(self):
        for umask, expected in ((0o022, 0o644), (0o077, 0o600), (0o002, 0o664)):
            with self.subTest(umask=oct(umask)):
                self.path.unlink(missing_ok=True)
                old_umask = os.umask(umask)
                try:
                    self.prefs.save()
                finally:
                    os.umask(old_umask)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), expected)

    def test_save_keeps_symlink(self):
        target = self.path.with_name('target.bin')
        target.write_bytes(b'')
        self.path.symlink_to(target.name)

        self.prefs.save()

        self.assertTrue(self.path.is_symlink())
        self.assertEqual(unpickle(target.read_bytes()), {'example': 'updated'})

    def test_failed_save_keeps_original_and_removes_temp_file(self):
        self.prefs.save()
        original = self.path.read_bytes()
        self.prefs._prefs['unpicklable'] = lambda: None

        with self.assertRaises((pickle.PicklingError, AttributeError)):
            self.prefs.save()

        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual([entry.name for entry in self.path.parent.iterdir()], [self.path.name])

    def test_save_writes_to_fifo_in_place(self):
        os.mkfifo(self.path)
        read_fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, read_fd)

        self.prefs.save()

        self.assertTrue(stat.S_ISFIFO(os.lstat(self.path).st_mode))
        self.assertEqual(unpickle(os.read(read_fd, 65536)), {'example': 'updated'})
        self.assertEqual([entry.name for entry in self.path.parent.iterdir()], [self.path.name])

    def test_save_skips_sync_of_unreadable_directory(self):
        self.path.parent.chmod(0o300)
        self.addCleanup(self.path.parent.chmod, 0o700)
        if os.access(self.path.parent, os.R_OK):
            self.skipTest('Current user can read mode 0300 directories')

        self.prefs.save()

        self.path.parent.chmod(0o700)
        self.assertEqual(unpickle(self.path.read_bytes()), {'example': 'updated'})

    def test_save_ignores_unsupported_directory_sync(self):
        fsync = os.fsync

        def fail_for_directories(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_for_directories):
            self.prefs.save()

        self.assertEqual(unpickle(self.path.read_bytes()), {'example': 'updated'})

    def test_save_keeps_group_when_owner_cannot_change(self):
        self.path.write_bytes(b'')
        original = self.path.stat()
        calls = []

        def deny_owner_change(_fd, uid, gid):
            calls.append((uid, gid))
            if uid != -1:
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

        with patch.object(os, 'fchown', side_effect=deny_owner_change):
            self.prefs.save()

        self.assertEqual(calls, [(original.st_uid, original.st_gid), (-1, original.st_gid)])


class ConfigShellPrefsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_starts_with_default_prefs_when_prefs_file_is_damaged(self):
        damaged_files = {
            'truncated': b'\x80\x02}q\x00(X\x05',
            'invalid UTF-8': b'\x80\x02X\x01\x00\x00\x00\xff.',
        }
        prefs_file = self.directory / 'prefs.bin'
        for name, content in damaged_files.items():
            fresh_prefs = patch.object(Prefs, '_Prefs__borg_state', {'_prefs': {}})
            with self.subTest(name), fresh_prefs, redirect_stdout(io.StringIO()):
                prefs_file.write_bytes(content)

                shell = ConfigShell(str(self.directory))

                self.assertEqual(shell.prefs['color_mode'], ConfigShell.default_prefs['color_mode'])
                self.assertIsInstance(unpickle(prefs_file.read_bytes()), dict)


if __name__ == '__main__':
    unittest.main()
