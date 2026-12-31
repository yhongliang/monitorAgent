"""Offline dashboard snapshots. No application, scheduler or client is started."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile

from dashboard.store import SCHEMA
from monitor import lock_job


DATABASE = "control.sqlite3"
MANIFEST = "manifest.json"
FORMAT = 1
TRANSIENT = {"dashboard.lock", DATABASE + "-wal", DATABASE + "-shm", DATABASE + "-journal"}


def files(root):
    """Enumerate physical files, never interpreting manifest keys as paths."""
    for entry in root.iterdir():
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("数据目录包含链接或重解析点")
        if stat.S_ISDIR(info.st_mode):
            yield from files(entry)
        elif stat.S_ISREG(info.st_mode):
            yield entry
        else:
            raise ValueError("数据目录包含特殊文件")


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def inventory(root):
    return {file.relative_to(root).as_posix(): digest(file) for file in files(root)}


def inspect_database(path):
    # Snapshots are standalone SQLite files. Reading them must not create WAL sidecars.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db, \
            closing(sqlite3.connect(":memory:")) as reference:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("数据库完整性检查失败")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("数据库存在失效的关联记录")
        reference.executescript(SCHEMA)
        for (name,) in reference.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            sql = f'PRAGMA table_info("{name}")'
            if db.execute(sql).fetchall() != reference.execute(sql).fetchall():
                raise ValueError(f"工作台表结构不兼容：{name}")
        return {
            "jobs": db.execute("SELECT count(*) FROM jobs").fetchone()[0],
            "events": db.execute("SELECT count(*) FROM events").fetchone()[0],
            "pending_jobs": db.execute("SELECT count(*) FROM jobs WHERE monitor_state IN "
                                       "('scheduled','queued','monitoring','pausing')").fetchone()[0],
            "enabled_guards": db.execute("SELECT count(*) FROM session_guards WHERE enabled=1").fetchone()[0],
        }


@contextmanager
def new_directory(source, target):
    target = target.expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise ValueError("目标已存在，请选择全新的目录")
    target = target.parent.resolve(strict=True) / target.name
    if target.is_relative_to(source):
        raise ValueError("目标不能位于源目录内")
    # Failed copies remain private and never appear under the requested name.
    staging = Path(tempfile.mkdtemp(prefix=".monitor-partial-", dir=target.parent))
    yield staging
    if target.exists() or target.is_symlink():
        raise ValueError("目标目录已被占用")
    staging.rename(target)


def copy_file(root, relative, destination):
    output = destination / relative
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(root / relative, output)


def companion_files(source):
    for file in files(source):
        relative = file.relative_to(source)
        if relative.as_posix() in TRANSIENT or relative == Path(DATABASE):
            continue
        if relative.parent == Path("jobs/.monitor-state") and relative.suffix == ".lock":
            continue
        yield relative


def create(source, target):
    source = source.expanduser().resolve(strict=True)
    database = source / DATABASE
    if not database.is_file() or (source / "dashboard.lock").is_symlink():
        raise ValueError("请指定已初始化的工作台数据目录")
    with lock_job(source / "dashboard.lock"), new_directory(source, target) as staging:
        entries = list(companion_files(source))
        data = staging / "data"
        data.mkdir(mode=0o700)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            version = db.execute("PRAGMA data_version").fetchone()
            with closing(sqlite3.connect(data / DATABASE)) as snapshot:
                db.backup(snapshot)
                snapshot.execute("PRAGMA journal_mode=DELETE")
            for relative in entries:
                copy_file(source, relative, data)
            # Batch journals and external editors do not hold the dashboard lock.
            hashes = {path.as_posix(): digest(source / path) for path in companion_files(source)}
            if db.execute("PRAGMA data_version").fetchone() != version:
                raise ValueError("备份期间数据库发生变化，请停机后重试")
        hashes[DATABASE] = digest(data / DATABASE)
        manifest = {"format": FORMAT, "created_at": datetime.now(timezone.utc).isoformat(), "files": hashes}
        (staging / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return verify(staging)


def checked_files(source):
    # Reject links even in the top-level manifest or data directory.
    entries = list(files(source))
    if {path.name for path in source.iterdir()} != {MANIFEST, "data"} or not (source / "data").is_dir():
        raise ValueError("备份目录结构无效")
    manifest = json.loads((source / MANIFEST).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or type(manifest.get("format")) is not int or manifest["format"] != FORMAT:
        raise ValueError("不支持的备份格式")
    data = source / "data"
    hashes = {file.relative_to(data).as_posix(): digest(file) for file in entries if file.parent != source}
    if DATABASE not in hashes or hashes.keys() & TRANSIENT or hashes != manifest.get("files"):
        raise ValueError("备份文件缺失、增加或内容不一致")
    return hashes, {"files": len(hashes), **inspect_database(data / DATABASE)}


def verify(source):
    return checked_files(source.expanduser().resolve(strict=True))[1]


def restore(source, target):
    source = source.expanduser().resolve(strict=True)
    hashes, result = checked_files(source)
    data = source / "data"
    with new_directory(source, target) as staging:
        for file in files(data):
            copy_file(data, file.relative_to(data), staging)
        if inventory(staging) != hashes:
            raise ValueError("还原文件校验失败")
        inspect_database(staging / DATABASE)
    return result


def main():
    parser = argparse.ArgumentParser(description="离线备份工作台数据，包含任务原文和本机密钥配置，请妥善保管")
    commands = parser.add_subparsers(required=True)
    for action, help_text in [(create, "停机备份"), (verify, "校验备份"), (restore, "还原至全新目录")]:
        command = commands.add_parser(action.__name__, help=help_text)
        command.set_defaults(action=action)
        command.add_argument("source", type=Path)
        if action != verify:
            command.add_argument("target", type=Path)
    args = vars(parser.parse_args())
    action = args.pop("action")
    try:
        result = action(**args)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"操作失败：{error}\n")
    print(json.dumps(result))
    if result["pending_jobs"] or result["enabled_guards"]:
        print("存在排期、队列、运行中任务或启用的守护。启动前请核对，避免重复派发。")


if __name__ == "__main__":
    main()
