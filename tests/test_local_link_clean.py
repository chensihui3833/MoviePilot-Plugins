import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).parents[1] / 'plugins.v3/locallinkclean'


def load_plugin():
    modules = {name: types.ModuleType(name) for name in ('app', 'app.runtime', 'app.runtime.log', 'app.sdk', 'app.sdk.plugin', 'app.sdk.plugin.base')}
    modules['app.runtime.log'].logger = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, error=lambda *a: None)
    modules['app.sdk.plugin.base']._PluginBase = object
    spec = importlib.util.spec_from_file_location('local_clean_test', ROOT / '__init__.py', submodule_search_locations=[str(ROOT)])
    plugin = importlib.util.module_from_spec(spec)
    modules['local_clean_test'] = plugin
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(plugin)
    return plugin


class FakeQB:
    def __init__(self, files):
        self.files = sorted(files)
        self.paused = False
        self.removed = False
    def tasks_for(self, candidates, known_retired=None):
        return [] if self.removed or not (set(candidates) & set(self.files)) else [{'hash': 'a' * 40, 'files': self.files}]
    def pause(self, task): self.paused = True; return True
    def verify_task(self, task): return self.paused and not self.removed
    def remove(self, task): self.removed = self.verify_task(task); return self.removed
    def get_task(self, tid): return None if self.removed else {'hash': tid, 'files': self.files}


class TransferHistoryFixture:
    def __init__(self, storage):
        self.storage = storage
        self.records = {}

    def save(self, src, dest, episode=1, **overrides):
        record = SimpleNamespace(id=len(self.records) + 1, src=str(src), dest=str(dest),
                                 src_storage=self.storage, dest_storage=self.storage,
                                 status=True, mode="link", media_source="tmdb", media_id="1234",
                                 type="电视剧", seasons="S01", episodes=f"E{episode:02d}",
                                 episode_group=None, origin=None)
        for key, value in overrides.items():
            setattr(record, key, value)
        self.records[record.id] = record
        return record

    def get(self, history_id):
        return self.records.get(history_id)

    def get_success_by_src(self, src, storage):
        return next((record for record in self.records.values()
                     if record.src == src and record.src_storage == storage and record.status), None)


def deliver(plugin, record, when, success=True):
    event = SimpleNamespace(event_data={"transfer_history_id": record.id,
                                        "transferinfo": SimpleNamespace(success=success)})
    with patch.object(time, "monotonic", return_value=when):
        plugin.transfer_completed(event)


class LocalCleanTests(unittest.TestCase):
    def setUp(self):
        self.plugin = load_plugin()
        self.history = TransferHistoryFixture("local")
        history_patch = patch.object(self.plugin, "history_repository", return_value=self.history)
        history_patch.start()
        self.addCleanup(history_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.source, self.library = self.root/'source', self.root/'library'
        self.source.mkdir(); self.library.mkdir()
        self.old33, self.old34 = self.source/'33.mkv', self.source/'34.mkv'
        self.lib33, self.lib34 = self.library/'33.mkv', self.library/'34.mkv'
        self.old33.write_bytes(b'old33'); self.old34.write_bytes(b'old34')
        os.link(self.old33, self.lib33); os.link(self.old34, self.lib34)
        self.history.save(self.old33, self.lib33, 33)
        self.history.save(self.old34, self.lib34, 34)
    def tearDown(self): self.tmp.cleanup()
    def replace(self, library):
        tmp = library.with_suffix('.tmp')
        tmp.write_bytes(b'new version')
        os.replace(tmp, library)
    def organize(self, plugin, library, episode, when, **overrides):
        incoming = self.source / f"better-{episode}.mkv"
        incoming.write_bytes(b"new version")
        library.unlink(missing_ok=True)
        os.link(incoming, library)
        record = self.history.save(incoming, library, episode, **overrides)
        deliver(plugin, record, when)
        return record

    def test_native_hardlink_replacement_detected_despite_ctime_change(self):
        prev = {'scope': 'x', 'session': 's', 'sources': self.plugin.scan_tree(str(self.source)), 'library': self.plugin.scan_tree(str(self.library)), 'epoch': 1}
        self.replace(self.lib33)
        current = {'scope': 'x', 'session': 's', 'sources': self.plugin.scan_tree(str(self.source)), 'library': self.plugin.scan_tree(str(self.library)), 'epoch': 2}
        candidates = self.plugin.calculate(prev, current)
        self.assertEqual([x['source'] for x in candidates], [str(self.old33)])
    def test_symlink_fails_closed(self):
        (self.library/'link').symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(ValueError): self.plugin.scan_tree(str(self.library))
    def test_verified_delete_requires_matching_identity_and_recheck(self):
        original = {'path': str(self.old33), **self.plugin.local_identity(os.lstat(self.old33))}
        self.assertFalse(self.plugin.delete_verified(str(self.old33), original, lambda: False))
        changed = {**original, 'ino': original['ino'] + 1}
        self.assertFalse(self.plugin.delete_verified(str(self.old33), changed, lambda: True))
        self.assertTrue(self.old33.exists())
        self.assertTrue(self.plugin.delete_verified(str(self.old33), original, lambda: True))
        self.assertFalse(self.old33.exists()); self.assertTrue(self.lib33.exists())
    def test_file_replacement_during_recheck_is_not_deleted(self):
        original = {'path': str(self.old33), **self.plugin.local_identity(os.lstat(self.old33))}
        def replace_source():
            self.replace(self.old33)
            return True
        self.assertFalse(self.plugin.delete_verified(str(self.old33), original, replace_source))
        self.assertEqual(self.old33.read_bytes(), b'new version')

    def test_missing_torrent_retains_old_source(self):
        instance = self.plugin.LocalLinkClean(); saved = {}
        instance._config = {'enabled': True, 'auto_delete': True, 'qb_names': ['local QB'], 'pairs': f'{self.source}|{self.library}'}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        qb = FakeQB([])
        with patch.object(self.plugin, 'existing_qb', lambda name: qb):
            with patch.object(self.plugin.time, 'monotonic', return_value=1000): instance.scan()
            self.organize(instance, self.lib33, 33, 1001)
            with patch.object(self.plugin.time, 'monotonic', return_value=1001): instance.scan()
            with patch.object(self.plugin.time, 'monotonic', return_value=1601): instance.scan()
        self.assertEqual(self.old33.read_bytes(), b'old33')
        self.assertEqual(saved['status']['skipped'], 1)
        self.assertFalse(qb.paused)
    def test_real_bridge_matches_mapped_local_save_path(self):
        tid = 'b' * 40
        class Client:
            def get_torrents(self, ids=None):
                return ([{'hash': tid, 'save_path': '/downloads', 'state': 'uploading', 'progress': 1.0}], False)
            def get_files(self, tid):
                return [{'name': 'pack/33.mkv'}, {'name': 'pack/34.mkv'}]
        client = Client()
        class Module:
            def get_instance(self, name): return client
            def normalize_return_path(self, path, name): return '/video/源数据/电视剧'
        qb = self.plugin.qb_bridge.QBBridge(Module(), 'local QB')
        tasks = qb.tasks_for(['/video/源数据/电视剧/pack/33.mkv'])
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['files'], ['/video/源数据/电视剧/pack/33.mkv', '/video/源数据/电视剧/pack/34.mkv'])
    def test_real_hardlinks_two_episode_pause_then_remove_task(self):
        instance = self.plugin.LocalLinkClean(); saved = {}
        instance._config = {'enabled': True, 'auto_delete': True, 'qb_names': ['local QB'], 'pairs': f'{self.source}|{self.library}'}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        qb = FakeQB([str(self.old33), str(self.old34)])
        with patch.object(self.plugin, 'existing_qb', lambda name: qb):
            with patch.object(self.plugin.time, 'monotonic', return_value=1000): instance.scan()
            self.organize(instance, self.lib33, 33, 1001)
            with patch.object(self.plugin.time, 'monotonic', return_value=1001): instance.scan()
            with patch.object(self.plugin.time, 'monotonic', return_value=1601): instance.scan()
            self.assertFalse(self.old33.exists()); self.assertTrue(self.old34.exists())
            self.assertTrue(qb.paused); self.assertFalse(qb.removed)
            self.organize(instance, self.lib34, 34, 1602)
            with patch.object(self.plugin.time, 'monotonic', return_value=1602): instance.scan()
            with patch.object(self.plugin.time, 'monotonic', return_value=2202): instance.scan()
            self.assertFalse(self.old34.exists()); self.assertTrue(qb.removed)
            self.assertEqual(self.lib33.read_bytes(), b'new version'); self.assertEqual(self.lib34.read_bytes(), b'new version')
            self.assertTrue(saved['status']['ok'])

    def test_previously_missing_pack_file_does_not_block_final_torrent_removal(self):
        instance = self.plugin.LocalLinkClean(); saved = {}
        instance._config = {'enabled': True, 'auto_delete': True, 'qb_names': ['local QB'], 'pairs': f'{self.source}|{self.library}'}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        # 模拟整季中 38 集从未选中或已手工清理，只有两集源文件还存在。
        missing = [str(self.source / f'absent-{n:02d}.mkv') for n in range(1, 39)]
        qb = FakeQB([*missing, str(self.old33), str(self.old34)])
        with patch.object(self.plugin, 'existing_qb', lambda name: qb):
            with patch.object(self.plugin.time, 'monotonic', return_value=1000): instance.scan()
            self.organize(instance, self.lib33, 33, 1001)
            with patch.object(self.plugin.time, 'monotonic', return_value=1001): instance.scan()
            with patch.object(self.plugin.time, 'monotonic', return_value=1601): instance.scan()
            self.assertFalse(self.old33.exists()); self.assertTrue(self.old34.exists())
            self.assertTrue(qb.paused); self.assertFalse(qb.removed)
            self.organize(instance, self.lib34, 34, 1602)
            with patch.object(self.plugin.time, 'monotonic', return_value=1602): instance.scan()
            with patch.object(self.plugin.time, 'monotonic', return_value=2202): instance.scan()
            self.assertFalse(self.old34.exists()); self.assertTrue(qb.removed)
            self.assertEqual(self.lib33.read_bytes(), b'new version')
            self.assertEqual(self.lib34.read_bytes(), b'new version')


    def test_qb_temporary_names_with_40_episodes_protect_unchanged_sources(self):
        instance = self.plugin.LocalLinkClean()
        saved = {}
        instance._config = {"enabled": True, "auto_delete": True, "qb_names": ["local QB"],
                            "pairs": f"{self.source}|{self.library}"}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        episodes = {33: (self.old33, self.lib33), 34: (self.old34, self.lib34)}
        for number in range(1, 41):
            if number not in episodes:
                source, library = (root / f"{number:02d}.mkv" for root in (self.source, self.library))
                source.write_bytes(f"episode {number}".encode())
                os.link(source, library)
                self.history.save(source, library, number)
                episodes[number] = source, library
        qb = FakeQB([str(source) for source, _ in episodes.values()])
        with patch.object(self.plugin, "existing_qb", return_value=qb):
            with patch.object(self.plugin.time, "monotonic", return_value=1000):
                instance.scan()
            for number in range(1, 38):
                source, library = episodes[number]
                source.rename(str(source) + ".!qB")
                library.rename(str(library) + ".!qB")
            # A real completion for E38 must not grant permission for E1–E37.
            self.organize(instance, episodes[38][1], 38, 1001)
            for when in (1001, 1602):
                with patch.object(self.plugin.time, "monotonic", return_value=when):
                    instance.scan()
            self.assertEqual(saved["status"]["removed"], 1)
            self.assertTrue(qb.paused)
            self.assertFalse(qb.removed)
            for number in range(1, 38):
                source, library = episodes[number]
                self.assertTrue(Path(str(source) + ".!qB").is_file())
                self.assertTrue(Path(str(library) + ".!qB").is_file())
            self.assertTrue(episodes[39][0].is_file())
            self.assertTrue(episodes[40][0].is_file())

    def test_failed_unrelated_or_stale_receipt_never_arms_cleanup(self):
        instance = self.plugin.LocalLinkClean()
        saved = {}
        instance._config = {"enabled": True, "auto_delete": True, "qb_names": ["local QB"],
                            "pairs": f"{self.source}|{self.library}"}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        qb = FakeQB([str(self.old33), str(self.old34)])
        with patch.object(self.plugin, "existing_qb", return_value=qb):
            with patch.object(self.plugin.time, "monotonic", return_value=1000):
                instance.scan()
            incoming = self.source / "incoming.mkv"
            incoming.write_bytes(b"new version")
            self.lib33.unlink()
            os.link(incoming, self.lib33)
            deliver(instance, self.history.save(incoming, self.lib33, 34), 1001)
            deliver(instance, self.history.save(incoming, self.lib33, 33), 1001, success=False)
            stale = self.history.save(incoming, self.lib33, 33)
            deliver(instance, stale, 900)
            deliver(instance, stale, 1001)  # replay keeps the first observation time
            for when in (1002, 1603):
                with patch.object(self.plugin.time, "monotonic", return_value=when):
                    instance.scan()
        self.assertTrue(self.old33.exists())
        self.assertFalse(qb.paused)
        self.assertEqual(saved["status"]["candidate_count"], 0)

    def test_late_receipt_for_renamed_target_requires_fresh_confirmation(self):
        instance = self.plugin.LocalLinkClean()
        saved = {}
        instance._config = {"enabled": True, "auto_delete": True, "qb_names": ["local QB"],
                            "pairs": f"{self.source}|{self.library}"}
        instance.get_data = lambda key: deepcopy(saved.get(key))
        instance.save_data = lambda key, value: saved.__setitem__(key, deepcopy(value))
        qb = FakeQB([str(self.old33), str(self.old34)])
        new_dest = self.library / '33 - HDR.mkv'
        new_src = self.source / 'hdr.mkv'
        new_src.write_bytes(b"HDR")
        with patch.object(self.plugin, "existing_qb", return_value=qb):
            with patch.object(self.plugin.time, "monotonic", return_value=1000):
                instance.scan()
            self.lib33.unlink()
            os.link(new_src, new_dest)
            for when in (1001, 1601):
                with patch.object(self.plugin.time, "monotonic", return_value=when):
                    instance.scan()
            self.assertTrue(self.old33.exists())
            self.assertFalse(qb.paused)
            deliver(instance, self.history.save(new_src, new_dest, 33), 1602)
            with patch.object(self.plugin.time, "monotonic", return_value=1602):
                instance.scan()
            self.assertTrue(self.old33.exists())
            with patch.object(self.plugin.time, "monotonic", return_value=2202):
                instance.scan()
            self.assertFalse(self.old33.exists())
            self.assertEqual(new_dest.read_bytes(), b"HDR")
            self.assertTrue(qb.paused)
            self.assertFalse(qb.removed)


if __name__ == '__main__': unittest.main()
