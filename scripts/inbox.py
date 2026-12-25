"""Preview or copy a finished batch of local media. Python 3.10+."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time


PHOTOS = ".jpg .jpeg .png .webp .gif .heic .heif .dng .avif".split()
VIDEOS = ".mov .mp4 .m4v .mkv .webm .avi .3gp".split()
PARTS = (".part", ".partial", ".download", ".tmp", ".crdownload", ".inprogress")


class Stop(Exception):
    """An incomplete batch or an unsafe path."""


def checked(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise Stop("发现链接或重解析点，请改用普通目录和文件")
    return info


def root(path):
    if ".." in path.parts:
        raise Stop("请直接指定目录，路径不要包含上级引用")
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        if not stat.S_ISDIR(checked(part).st_mode):
            raise Stop("请指定两个已存在的目录")
    return path.resolve(strict=True)


def stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def scan(folder, layout=None):
    items = {}
    stack = [folder]
    while stack:
        parent = stack.pop()
        if not stat.S_ISDIR(checked(parent).st_mode):
            raise Stop("目录发生变化")
        for path in parent.iterdir():
            info = checked(path)
            if layout is not None:
                key = path.relative_to(folder).as_posix().casefold()
                layout.add((key, stat.S_ISDIR(info.st_mode)))
            if path.name.lower().endswith(PARTS):
                raise Stop("有临时文件或未完成传输")
            if stat.S_ISDIR(info.st_mode):
                stack.append(path)
            elif not stat.S_ISREG(info.st_mode):
                raise Stop("发现特殊文件")
            elif path.suffix.lower() in PHOTOS + VIDEOS:
                if not info.st_size:
                    raise Stop("有零字节媒体文件")
                items[path] = stamp(info)
    return items


def digest(path, expected, output=None):
    changed = Stop("文件在读取期间发生变化")
    if stamp(checked(path)) != expected:
        raise changed
    h = hashlib.sha256()
    with path.open("rb") as stream:
        if stamp(os.fstat(stream.fileno())) != expected:
            raise changed
        while block := stream.read(1024 * 1024):
            h.update(block)
            if output is not None:
                output.write(block)
        if stream.tell() != expected[2] or stamp(os.fstat(stream.fileno())) != expected:
            raise changed
    if stamp(checked(path)) != expected:
        raise changed
    return h.digest()


def destination(archive, path, state):
    day = datetime.fromtimestamp(state[3] // 1_000_000_000, timezone.utc)
    kind = "photos" if path.suffix.lower() in PHOTOS else "videos"
    return archive / day.strftime("%Y-%m") / kind / path.name


def copy_one(source, state, target, expected):
    for folder in (target.parent.parent, target.parent):
        root(folder.parent)
        folder.mkdir(exist_ok=True)
        root(folder)
    # Create in the same directory and verify before publishing the final name.
    temp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False)
    scratch = Path(temp.name)
    try:
        with temp:
            if digest(source, state, temp) != expected:
                raise Stop("源文件内容已经改变")
            temp.flush()
            os.fsync(temp.fileno())
        if digest(scratch, stamp(checked(scratch))) != expected:
            raise Stop("临时副本校验失败")
        root(target.parent)
        if os.name == "nt":
            os.rename(scratch, target)  # Windows rejects an existing target.
        else:
            os.link(scratch, target)  # Exclusive creation on POSIX.
    finally:
        scratch.unlink(missing_ok=True)
    if digest(target, stamp(checked(target))) != expected:
        raise Stop("归档副本回读不一致")


def archive_batch(inbox, archive, wait, apply=False, paths=False):
    inbox, archive = root(inbox), root(archive)
    if inbox.samefile(archive) or inbox.is_relative_to(archive) or archive.is_relative_to(inbox):
        raise Stop("两个目录必须独立，不能相同或互相包含")
    incoming = scan(inbox)
    if not incoming:
        raise Stop("未发现支持的媒体，请核对收件目录和扩展名")
    time.sleep(wait)
    if incoming != scan(inbox):
        raise Stop("收件目录尚未稳定")
    layout = set()
    existing = scan(archive, layout)
    known = {digest(p, state) for p, state in existing.items()}
    # A directory can occupy a final filename. An ordinary file can block
    # creation of either the month folder or the media type folder.
    occupied = {key for key, _ in layout}
    pending = []
    counts = Counter()
    for src, state in sorted(incoming.items()):
        value = digest(src, state)
        dst = destination(archive, src, state)
        key = dst.relative_to(archive).as_posix().casefold()
        if value in known:
            action = "内容重复"
        elif (key in occupied or (key.split("/")[0], False) in layout
              or (key.rsplit("/", 1)[0], False) in layout):
            action = "重名冲突"
        else:
            action = "待复制"
            occupied.add(key)
            known.add(value)
            pending.append((src, state, dst, value))
        counts[action] += 1
        if paths:
            label = json.dumps(src.relative_to(inbox).as_posix(), ensure_ascii=False)
            if action == "内容重复":
                print(action, label)
            else:
                print(action, label, "→", json.dumps(dst.relative_to(archive).as_posix(), ensure_ascii=False))
    current_layout = set()
    if incoming != scan(inbox) or existing != scan(archive, current_layout) or layout != current_layout:
        raise Stop("目录在预检期间变化")
    print(f"待复制 {counts['待复制']} ｜ 内容重复 {counts['内容重复']} ｜ 重名冲突 {counts['重名冲突']}")
    if counts["重名冲突"]:
        print("整批暂缓，请先核实重名文件。")
        return 1
    if apply:
        for job in pending:
            copy_one(*job)
        if incoming != scan(inbox):
            raise Stop("复制期间收件目录变化，请重新预演")
        print(f"已复制并回读校验 {len(pending)} 份，保留原件。")
    else:
        print("仅预演，未复制。")
    return 0


def demo(conflict):
    with tempfile.TemporaryDirectory() as tmp:
        inbox, archive = (Path(tmp).resolve() / n for n in ("inbox", "archive"))
        inbox.mkdir()
        archive.mkdir()
        samples = {"a.jpg": b"photo", "b.jpg": b"photo", "c.mov": b"clip"}
        for name, content in samples.items():
            p = inbox / name
            p.write_bytes(content)
            os.utime(p, (1738368000, 1738368000))
        if conflict:
            old = archive / "2025-02" / "photos" / "a.jpg"
            old.parent.mkdir(parents=True)
            old.write_bytes(b"other")
            return archive_batch(inbox, archive, 0, True, True)
        archive_batch(inbox, archive, 0, False, True)
        archive_batch(inbox, archive, 0, True)
        return archive_batch(inbox, archive, 0)


def main():
    parser = argparse.ArgumentParser(description="本地照片与视频分月归档，默认只预演", allow_abbrev=False)
    parser.add_argument("inbox", nargs="?", type=Path)
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--apply", action="store_true", help="执行复制并回读，保留原件")
    parser.add_argument("--paths", action="store_true", help="打印相对路径，仅供本机复核")
    parser.add_argument("--wait", type=int, default=5, help="两次收件扫描间隔秒数，默认 5")
    parser.add_argument("--demo", choices=["repeat", "conflict"], help="运行隔离的合成示例")
    args = parser.parse_args()
    try:
        if args.demo:
            if args.inbox or args.archive or args.apply:
                parser.error("演示不接受真实目录或复制参数")
            return demo(args.demo == "conflict")
        if not args.inbox or not args.archive or not 1 <= args.wait <= 3600:
            parser.error("请指定收件和归档目录，等待时间限定为 1 至 3600 秒")
        return archive_batch(args.inbox, args.archive, args.wait, args.apply, args.paths)
    except (Stop, OSError, OverflowError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, Stop) else type(exc).__name__
        print(f"未完成｜{reason}。若已经开始复制，请检查留存的副本，重新预演。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
