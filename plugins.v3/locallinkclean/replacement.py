"""把文件变化与 MoviePilot 已提交的整理回执关联，文件消失本身无权触发清理。"""

import re
from pathlib import PurePosixPath

from .core import file_key

try:
    from app.schemas.types import EventType
    from app.sdk.events import eventmanager
except ImportError:
    register_completion = lambda handler: handler
else:
    register_completion = eventmanager.register(EventType.TransferComplete)

MIN_OBSERVATION_SECONDS = 7200
MAX_RECEIPTS = 4096


def scan_minutes(interval):
    try:
        return max(10, min(int(interval or 30), 1440))
    except (TypeError, ValueError):
        return 30


def remember_completion(receipts, event, now):
    payload = getattr(event, "event_data", None)
    if not isinstance(payload, dict):
        return
    history_id = payload.get("transfer_history_id")
    if (type(history_id) is int and history_id > 0
            and getattr(payload.get("transferinfo"), "success", None) is True):
        receipts.setdefault(history_id, now)
        if len(receipts) > MAX_RECEIPTS:
            receipts.pop(next(iter(receipts)))


def history_repository():
    try:
        from app.db.oper.transferhistory import TransferHistoryOper
    except ImportError:
        return None
    return TransferHistoryOper()


def path_in_pair(source, dest, pairs):
    return any(source.startswith(src + "/") and dest.startswith(library + "/")
               for src, library in pairs)


def media_key(record, storage):
    if (not record or record.status is not True or record.mode != "link"
            or record.src_storage != storage or record.dest_storage != storage
            or getattr(record, "origin", None) == "external"
            or not record.media_source or not record.media_id):
        return None
    key = (record.media_source, record.media_id, record.type)
    if record.type == "电影":
        return key
    if record.type == "电视剧":
        season = re.fullmatch(r"S(\d+)", record.seasons or "")
        episode = re.fullmatch(r"E(\d+)", record.episodes or "")
        if season and episode:
            return (*key, int(season[1]), int(episode[1]), record.episode_group or "")
    return None


def replacement_present(candidate, sources, library):
    """新下载与媒体库必须仍指向扫描时核实的同一文件。"""
    proof = candidate["replacement"]
    return (library.get(proof["dest"].casefold()) == proof["dest_item"]
            and sources.get(proof["src"].casefold()) == proof["src_item"]
            and (candidate["library"] == proof["dest"]
                 or candidate["library_key"] not in library))


def confirmed_replacements(observed, previous, current, receipts, repository, storage, pairs):
    if not observed or not receipts or repository is None:
        return []
    new_records = {}
    for history_id, completed in receipts.items():
        record = repository.get(history_id)
        key = media_key(record, storage)
        if not key or not record.src or not record.dest or not path_in_pair(record.src, record.dest, pairs):
            continue
        source = current["sources"].get(record.src.casefold())
        dest = current["library"].get(record.dest.casefold())
        if (not source or not dest or source["path"] != record.src or dest["path"] != record.dest
                or source["size"] <= 0 or file_key(source) != file_key(dest)):
            continue
        new_records.setdefault(key, []).append((completed, record, source, dest))

    prior = {
        (item["source_key"], item["library_key"]): item
        for item in (previous or {}).get("candidates", [])
        if "replacement" in item
    }
    verified = []
    for candidate in observed:
        old = repository.get_success_by_src(candidate["source"], storage)
        key = media_key(old, storage)
        if not key or old.dest != candidate["library"] or not path_in_pair(old.src, old.dest, pairs):
            continue
        matches = []
        for completed, new, source, dest in new_records.get(key, []):
            if (completed < candidate["after_epoch"] or new.id <= old.id
                    or file_key(source) == file_key(candidate["identity"])
                    or PurePosixPath(new.dest).parent != PurePosixPath(old.dest).parent):
                continue
            proof = {"id": new.id, "src": new.src, "dest": new.dest,
                     "src_item": source, "dest_item": dest}
            verified_item = {**candidate, "reason": "已核实洗版", "replacement": proof}
            if replacement_present(verified_item, current["sources"], current["library"]):
                matches.append(verified_item)
        if len(matches) == 1:
            match = matches[0]
            last = prior.get((match["source_key"], match["library_key"]))
            if last and last["replacement"] == match["replacement"]:
                match.update(first_seen=last["first_seen"], observations=last["observations"] + 1)
            else:
                match.update(first_seen=current["epoch"], observations=1)
            verified.append(match)
    return verified
