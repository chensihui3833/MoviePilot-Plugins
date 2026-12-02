import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


SUBMISSION = Path(__file__).resolve().parents[1] / "plugins.v3/qbpreselect/submission.py"
SPEC = importlib.util.spec_from_file_location("qb_preselection_test", SUBMISSION)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
TORRENT_ID = "1" * 40
TORRENT_FILES = [
    {"path": "Season/Show.S01E38.mkv", "length": 123},
    {"path": "Season/Show.S01E39.mkv", "length": 456},
    {"path": "Season/Show.S01E40.mkv", "length": 789},
    {"path": "Season/Show.S01E40.srt", "length": 35},
]


class FakeDownloader:
    def __init__(self, files=None):
        self.files = files if files is not None else TORRENT_FILES
        self.priorities = [0] * len(self.files)
        self.task = None
        self.calls = []
        self.ignore_priorities = False
        self.remap = None
        self.qbc = self

    def _post(self, namespace, operation, **options):
        self.calls.append((operation, options))
        return SimpleNamespace(json=lambda: [{"infohash_v1": TORRENT_ID, "info": {"files": self.files}}])

    def get_torrents(self, ids):
        return ([self.task] if self.task else []), False

    def get_files(self, tid, **_retry):
        return [{"index": index, "name": item["path"], "size": item["length"], "priority": priority}
                for index, (item, priority) in enumerate(zip(self.files, self.priorities, strict=True))]

    def add_torrent(self, **data):
        self.calls.append(("add", data))
        self.task = {"hash": TORRENT_ID, "save_path": self.remap or data["download_dir"],
                     "state": "stoppedDL"}
        if not self.ignore_priorities:
            self.priorities = [int(p) for p in data["filePriorities"][1].split(",")]
        return True, [TORRENT_ID]

    def set_files(self, torrent_hash, file_ids, priority):
        self.calls.append(("set_files", file_ids))
        for index in file_ids:
            self.priorities[index] = priority
        return True

    def is_force_resume(self):
        return False

    def start_torrents(self, tid):
        self.calls.append(("start", tid))
        self.task["state"] = "downloading"
        return True


class FakeHost:
    def normalize_path(self, path, _name):
        return f"/qb{path}"

    def normalize_return_path(self, path, _name):
        return path.as_posix().removeprefix("/qb")


def episodes_in(name):
    return {int(match) for match in re.findall(r"E(\d+)", name)}


class NativeSelectionTest(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name)
        self.qb = FakeDownloader()
        self.host = FakeHost()

    def submit(self, episodes, root=None, hashes=frozenset({TORRENT_ID})):
        return MODULE.preselect(self.qb, self.host, "qb", root or self.root,
                                b"fixture", episodes, episodes_in, lambda _: hashes, "MP")

    def test_submits_priorities_in_first_addition_with_verified_independent_directory(self):
        self.assertEqual(self.submit({39, 40}), (TORRENT_ID, "Original", False))
        self.assertEqual([call[0] for call in self.qb.calls], ["parseMetadata", "add", "start"])
        data = self.qb.calls[1][1]
        self.assertEqual(data["filePriorities"], (None, "0,1,1,1"))
        self.assertTrue(data["is_paused"])
        self.assertFalse(data["use_download_path"])
        self.assertFalse(data["ignore_category_check"])
        remote = Path(data["download_dir"])
        self.assertEqual(remote.parent, Path(f"/qb{self.root}") / MODULE.ISOLATION_DIR)
        self.assertRegex(remote.name, f"^{TORRENT_ID}-[a-f0-9]{{12}}$")
        self.assertEqual(data["tag"], "MP")

    def test_missing_episode_and_wrong_torrent_id_never_add_a_task(self):
        with self.assertRaisesRegex(MODULE.PreselectionError, "找不到目标正片"):
            self.submit({39, 41})
        with self.assertRaisesRegex(MODULE.PreselectionError, "无法核实种子"):
            self.submit({39}, hashes={"0" * 40})
        self.assertFalse(self.qb.task)

    def test_subtitle_cannot_satisfy_missing_video(self):
        self.qb = FakeDownloader([TORRENT_FILES[-1]])
        with self.assertRaisesRegex(MODULE.PreselectionError, "找不到目标正片"):
            self.submit({40})
        self.assertFalse(self.qb.task)

    def test_inconsistent_priorities_hold_new_task_paused(self):
        self.qb.ignore_priorities = True
        with self.assertRaisesRegex(MODULE.PreselectionError, "保持暂停"):
            self.submit({39})
        self.assertEqual(self.qb.task["state"], "stoppedDL")
        self.assertEqual([call[0] for call in self.qb.calls], ["parseMetadata", "add"])

    def test_wrong_return_path_never_starts_task(self):
        self.qb.remap = f"/qb{self.root}/elsewhere"
        with self.assertRaisesRegex(MODULE.PreselectionError, "指定的独立目录"):
            self.submit({39})
        self.assertEqual(self.qb.task["state"], "stoppedDL")

    def test_old_task_in_normal_directory_is_not_mutated(self):
        self.qb.task = {"hash": TORRENT_ID, "save_path": f"/qb{self.root}", "state": "uploading"}
        with self.assertRaisesRegex(MODULE.PreselectionError, "现有任务保持原样"):
            self.submit({39, 40})
        self.assertEqual([call[0] for call in self.qb.calls], ["parseMetadata"])
        self.assertEqual(self.qb.task["state"], "uploading")

    def test_existing_independent_task_only_adds_requested_indexes_and_never_demotes(self):
        self.submit({39})
        first_dir = self.qb.task["save_path"]
        self.assertEqual(self.submit({40}), (TORRENT_ID, "Original", False))
        self.assertEqual(self.qb.priorities, [0, 1, 1, 1])
        self.assertEqual(self.qb.calls[-2], ("set_files", [2, 3]))
        self.assertEqual(self.qb.task["save_path"], first_dir)
        self.assertEqual(self.submit({39, 40}), (TORRENT_ID, "Original", True))
        self.assertEqual(self.qb.calls[-1][0], "parseMetadata")

    def test_unmapped_smb_is_rejected_before_contact_with_downloader(self):
        with self.assertRaisesRegex(MODULE.PreselectionError, "本地绝对路径"):
            self.submit({39}, root=Path("smb:/源数据"))
        self.assertEqual(self.qb.calls, [])

    def test_formal_provider_handles_configured_default_and_declines_other_tasks(self):
        namespace = "qb_preselect_package_test"
        paths = {
            "app": {},
            "app.domain": {},
            "app.domain.torrent": {"download_hashes": lambda _: {TORRENT_ID}},
            "app.domain.metainfo": {"MetaInfo": lambda name, **_: SimpleNamespace(episode_list=episodes_in(name))},
            "app.runtime.extensions.module.manager": {"ModuleManager": lambda: manager},
            "app.runtime.log": {"logger": SimpleNamespace(error=lambda *_: None)},
            "app.runtime.settings": {"get_runtime_setting": lambda _: "MP"},
            "app.schemas.download": {"DOWNLOAD_TASK_ALREADY_EXISTS": "现有任务"},
            "app.schemas.types": {"DownloaderType": SimpleNamespace(Qbittorrent="qb")},
            "app.sdk.plugin.base": {"_PluginBase": object},
            "app.sdk.services": {},
        }
        host = self.host
        host.get_default_config_name = lambda: "qb"
        host.get_instance = lambda _: self.qb
        manager = SimpleNamespace(get_running_subtype_module=lambda _: iter([host]))
        modules = {name: ModuleType(name) for name in paths}
        for name, symbols in paths.items():
            vars(modules[name]).update(symbols)
        modules["app.domain"].torrent = modules["app.domain.torrent"]
        modules["app.sdk.services"].ServiceConfigHelper = SimpleNamespace(get_downloader_configs=lambda: [])
        spec = importlib.util.spec_from_file_location(namespace, SUBMISSION.parent / "__init__.py",
                                                      submodule_search_locations=[str(SUBMISSION.parent)])
        package = importlib.util.module_from_spec(spec)
        modules[namespace] = package
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(package)
            plugin = package.QbPreselect()
            self.assertEqual(plugin.get_module(), {})
            plugin.init_plugin({"enabled": True, "qb_names": ["qb"]})
            download = plugin.get_module()["download"]
            self.assertIsNone(download(b"fixture", self.root, episodes=None))
            self.assertIsNone(download(b"fixture", self.root, episodes={39}, downloader="Transmission"))
            self.assertEqual(download(b"fixture", self.root, episodes={39})[:3], ("qb", TORRENT_ID, "Original"))
            rejection = download(b"fixture", self.root, episodes={41})
            self.assertEqual(rejection[:3], (None, None, None))
            self.assertIn("找不到目标正片", rejection[3])
