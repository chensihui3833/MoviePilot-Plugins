"""选集任务的目录、文件索引和下载器回执核对。"""

from __future__ import annotations

import re
import stat
import time
from pathlib import Path, PurePosixPath
from uuid import uuid4


ISOLATION_DIR = "选集下载"
VIDEO_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".ts", ".m2ts", ".mpeg", ".mpg", ".avi", ".wmv", ".m4v",
    ".mov", ".webm", ".rmvb", ".iso", ".flv", ".vob",
})
STOPPED = frozenset({"pauseddl", "pausedup", "stoppeddl", "stoppedup"})


class PreselectionError(RuntimeError):
    """能在 MoviePilot 下载记录安全展示的拒绝原因。"""


def _metadata(client, content):
    if isinstance(content, bytes) and not content.startswith(b"magnet:"):
        response = client._post("torrents", "parseMetadata",
                                files={"file": ("selection.torrent", content, "application/x-bittorrent")})
        result = response.json()
        if isinstance(result, list) and len(result) == 1:
            return result[0]
    elif ((isinstance(content, str) and content.startswith("magnet:"))
          or (isinstance(content, bytes) and content.startswith(b"magnet:"))):
        source = content.decode("utf-8") if isinstance(content, bytes) else content
        for attempt in range(5):
            response = client._post("torrents", "fetchMetadata", data={"source": source})
            if response.status_code == 200:
                metadata = response.json()
                if metadata.get("info"):
                    return metadata
            if attempt < 4:
                time.sleep(1)
        raise PreselectionError("磁力链接的文件清单还未就绪，请稍后重试")
    raise PreselectionError("无法取得种子文件清单")


def _inventory(metadata, requested, episodes_in, expected_hashes):
    torrent_id = metadata.get("infohash_v2") or metadata.get("infohash_v1")
    if (not isinstance(torrent_id, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", torrent_id)
            or torrent_id not in expected_hashes):
        raise PreselectionError("无法核实种子标识")
    files = metadata.get("info", {}).get("files")
    if not isinstance(files, list) or not files:
        raise PreselectionError("种子没有可核对的文件清单")
    if not requested or any(type(episode) is not int or episode < 0 for episode in requested):
        raise PreselectionError("目标集数无效")

    inventory, wanted, matched, paths = [], set(), set(), set()
    for index, item in enumerate(files):
        name, length = item.get("path"), item.get("length")
        if (not isinstance(name, str) or not name or "\0" in name or "\\" in name
                or name.startswith("/") or any(part in ("", ".", "..") or ":" in part for part in name.split("/"))
                or type(length) is not int or length < 0 or name.casefold() in paths):
            raise PreselectionError("种子包含无效或冲突的文件路径")
        paths.add(name.casefold())
        path = PurePosixPath(name)
        inventory.append((path.name, length))
        recognized = episodes_in(path.name)
        if recognized and recognized <= requested:
            wanted.add(index)
            if path.suffix.casefold() in VIDEO_EXTENSIONS and length > 0:
                matched.update(recognized)
    missing = sorted(requested - matched)
    if missing:
        raise PreselectionError(f"找不到目标正片集数 {missing}")
    return torrent_id, inventory, wanted


def _read_task(qb, torrent_id):
    tasks, error = qb.get_torrents(ids=[torrent_id])
    if error or len(tasks) > 1 or (tasks and tasks[0].get("hash") != torrent_id):
        raise PreselectionError("无法核实 qBittorrent 中的任务")
    return tasks[0] if tasks else None


def _active_files(qb, torrent_id, inventory):
    files = qb.get_files(torrent_id, retry=5, interval=0.4)
    if not files or len(files) != len(inventory):
        raise PreselectionError("下载器的文件清单与种子不一致")
    actual, active = {}, set()
    for item in files:
        index = item.get("index")
        if index is None:
            index = item.get("id")
        filename, length, priority = item.get("name"), item.get("size"), item.get("priority")
        if (type(index) is not int or index in actual or not isinstance(filename, str)
                or type(length) is not int or type(priority) is not int or priority < 0):
            raise PreselectionError("无法核对下载器文件的编号或优先级")
        actual[index] = PurePosixPath(filename).name, length
        if priority:
            active.add(index)
    if actual != dict(enumerate(inventory)):
        raise PreselectionError("下载器的文件编号或名称与种子不一致")
    return active


def _isolation_root(root):
    if not root.is_absolute() or ".." in root.parts or root == Path("/"):
        raise PreselectionError("当前任务需要能回读本地绝对路径的保存目录")
    parent = root / ISOLATION_DIR
    root_device = None
    for ancestor in (root, *root.parents):
        try:
            info = ancestor.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise PreselectionError("保存目录不可用")
        root_device = info.st_dev
        break
    try:
        info = parent.lstat()
    except FileNotFoundError:
        return parent
    if not stat.S_ISDIR(info.st_mode) or info.st_dev != root_device:
        raise PreselectionError("独立目录必须是保存目录同一文件系统上的普通目录")
    return parent


def _mapped_path(host, name, path):
    remote = Path(host.normalize_path(path, name))
    if (not remote.is_absolute() or remote == Path("/") or ".." in remote.parts
            or Path(host.normalize_return_path(remote, name)) != path):
        raise PreselectionError("下载器目录映射无法往返核对")
    return remote


def _task_path(host, name, task):
    path = task.get("save_path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise PreselectionError("下载器没有返回有效保存路径")
    return Path(host.normalize_return_path(Path(path), name))


def _resume(qb, torrent_id):
    start = qb.torrents_set_force_start if qb.is_force_resume() else qb.start_torrents
    if not start(torrent_id):
        raise PreselectionError("下载器未确认启动，请核对已添加的独立任务")


def _reuse(qb, host, name, task, parent, torrent_id, inventory, wanted):
    path = _task_path(host, name, task)
    if path.parent != parent or not re.fullmatch(f"{torrent_id}-[a-f0-9]{{12}}", path.name):
        raise PreselectionError("同一种子已在普通目录中，现有任务保持原样")
    if task.get("state") in ("moving", "error", "missingFiles"):
        raise PreselectionError("独立任务正在移动或需要修复，无法追加选集")
    active = _active_files(qb, torrent_id, inventory)
    extra = wanted - active
    if extra:
        if not qb.set_files(torrent_hash=torrent_id, file_ids=sorted(extra), priority=1):
            raise PreselectionError("未确认追加集数")
        if _active_files(qb, torrent_id, inventory) != active | wanted:
            raise PreselectionError("追加后的文件优先级未通过核对")
        _resume(qb, torrent_id)
    return torrent_id, "Original", not extra


def preselect(qb, host, name, root, content, requested, episodes_in, download_hashes, tags):
    parent = _isolation_root(root)
    client = qb.qbc
    if client is None or not isinstance(content, (str, bytes)) or not content:
        raise PreselectionError("下载器未连接或种子为空")
    expected_hashes = download_hashes(content)
    if not expected_hashes:
        raise PreselectionError("种子标识不可用")
    metadata = _metadata(client, content)
    torrent_id, inventory, wanted = _inventory(metadata, requested, episodes_in, expected_hashes)
    task = _read_task(qb, torrent_id)
    if task is not None:
        return _reuse(qb, host, name, task, parent, torrent_id, inventory, wanted)

    target = parent / f"{torrent_id}-{uuid4().hex[:12]}"
    if target.exists() or target.is_symlink():
        raise PreselectionError("独立下载目录已存在")
    remote = _mapped_path(host, name, target)
    priorities = ",".join("1" if index in wanted else "0" for index in range(len(inventory)))
    success, hashes = qb.add_torrent(
        content=torrent_id, download_dir=str(remote), is_paused=True, tag=tags,
        ignore_category_check=False, content_layout="Original", use_download_path=False,
        filePriorities=(None, priorities),
    )
    if not success or (hashes and hashes != [torrent_id]):
        raise PreselectionError("下载器未确认按原生优先级添加任务")
    for attempt in range(9):
        task = _read_task(qb, torrent_id)
        if task is not None:
            if _task_path(host, name, task) != target:
                raise PreselectionError("下载器未使用指定的独立目录")
            if str(task.get("state") or "").casefold() in STOPPED:
                break
        if attempt < 8:
            time.sleep(0.25)
    else:
        raise PreselectionError("下载器未确认新任务处于暂停状态")
    if _active_files(qb, torrent_id, inventory) != wanted:
        raise PreselectionError("选集核对不匹配，独立任务保持暂停")
    _resume(qb, torrent_id)
    return torrent_id, "Original", False
