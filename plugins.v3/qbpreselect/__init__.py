"""把选集优先级与新 qBittorrent 任务一并提交。"""

from __future__ import annotations

import threading
from pathlib import Path

from app.domain import torrent as torrent_rules
from app.domain.metainfo import MetaInfo
from app.runtime.extensions.module.manager import ModuleManager
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting
from app.schemas.download import DOWNLOAD_TASK_ALREADY_EXISTS
from app.schemas.types import DownloaderType
from app.sdk.plugin.base import _PluginBase
from app.sdk.services import ServiceConfigHelper

from .submission import PreselectionError, preselect


class QbPreselect(_PluginBase):
    plugin_name = "QB 添加前选集"
    plugin_desc = "在 qBittorrent 添加请求中提交选集优先级，并用独立目录保护旧源。"
    plugin_version = "0.1.0"
    plugin_author = "chensihui3833"
    plugin_config_prefix = "qbpreselect_"
    plugin_order = 48
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._enabled = False
        self._downloaders = ()

    def init_plugin(self, config=None):
        config = config or {}
        names = config.get("qb_names", [])
        names = names if isinstance(names, list) else []
        with self._lock:
            self._downloaders = tuple(name for name in names if isinstance(name, str) and name)
            self._enabled = bool(config.get("enabled") and self._downloaders)

    def stop_service(self):
        with self._lock:
            self._enabled = False

    def get_state(self):
        return self._enabled

    def get_api(self):
        return []

    def get_module(self):
        return {"download": self.download} if self.get_state() else {}

    def download(self, content, download_dir, cookie=None, episodes=None, category=None,
                 label=None, downloader=None, custom_words=None):
        """只处理启用的 qB 下载器上的按集下载。"""
        with self._lock:
            if not self._enabled or not episodes:
                return None
            host = next(ModuleManager().get_running_subtype_module(DownloaderType.Qbittorrent), None)
            name = downloader or (host.get_default_config_name() if host else None)
            if name not in self._downloaders:
                return None
            if not host or not (qb := host.get_instance(name)):
                return None, None, None, "选集下载失败：所选 qBittorrent 下载器暂不可用"

            try:
                root = Path(download_dir)
                if isinstance(content, Path):
                    _, content = host._get_torrent_info(content)
                tags = label or get_runtime_setting("TORRENT_TAG") or None
                custom = custom_words.splitlines() if custom_words else []

                def episodes_in(filename):
                    return set(MetaInfo(filename, custom_words=custom).episode_list)

                tid, layout, reused = preselect(
                    qb, host, name, root, content, set(episodes), episodes_in,
                    torrent_rules.download_hashes, tags,
                )
            except PreselectionError as error:
                return None, None, None, f"选集下载失败：{error}"
            except Exception as error:
                # 客户端错误可能含站点地址或认证上下文，只保留异常类型。
                logger.error("QB 添加前选集失败（%s）", type(error).__name__)
                return None, None, None, "选集下载失败：qBittorrent 接口异常，请检查已有任务"
            return name, tid, layout, DOWNLOAD_TASK_ALREADY_EXISTS if reused else "已添加预选集任务"

    def get_form(self):
        qb_names = sorted({conf.name for conf in ServiceConfigHelper.get_downloader_configs()
                           if conf.enabled and conf.name and str(conf.type).lower() == "qbittorrent"}
                          | set(self._downloaders))
        return ([{"component": "VRow", "content": [
            {"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": "VAlert", "props": {"type": "info", "variant": "tonal"},
                 "text": "新选集任务采用手动保存目录，放入原保存路径下的「选集下载」。适用于 MoviePilot 能回读的本地绝对路径。"},
            ]},
            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                {"component": "VSwitch", "props": {"model": "enabled", "label": "启用添加前选集"}},
            ]},
            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                {"component": "VSelect", "props": {"model": "qb_names", "label": "应用到 qBittorrent 下载器",
                                                  "items": qb_names, "multiple": True, "chips": True}},
            ]},
        ]}], {"enabled": False, "qb_names": list(self._downloaders)})

    def get_page(self):
        return None
