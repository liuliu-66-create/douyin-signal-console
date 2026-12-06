#!/usr/bin/env python3
"""Read an authorized Douyin account and render a self-contained dashboard."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from time import sleep
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ("https://lf-aihub.douyinpic.com/obj/developer/"
         "douyin-open-cli/douyin-open-cli-installation-guide.md")
FIELDS = {
    "likes": "DiggCountI64", "saves": "CollectCount",
    "comments": "CommentCountI64", "shares": "ShareCountI64",
}
SCOPES = {"user.video.list.info", "user.video.engagement.records"}
COVER_PLACEHOLDER = (
    "data:image/svg+xml;base64," + base64.b64encode(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 400">'
        b'<rect width="300" height="400" fill="#152522"/>'
        b'<rect x="103" y="152" width="94" height="82" rx="8" fill="none" '
        b'stroke="#86aa9a" stroke-width="3"/>'
        b'<path d="M115 218l26-25 20 16 21-23" fill="none" '
        b'stroke="#86aa9a" stroke-width="4"/><circle cx="171" cy="177" r="8" '
        b'fill="#86aa9a"/></svg>'
    ).decode("ascii")
)


class WorkflowError(Exception):
    """A failure that can be reported without exposing request contents."""


def cli_path(override: str | None) -> Path:
    if override:
        path = Path(override).expanduser().resolve()
        if path.is_file():
            return path
        raise WorkflowError("指定的 CLI 文件不存在。")
    command = "douyin-open-cli.exe" if os.name == "nt" else "douyin-open-cli"
    resolved = shutil.which(command)
    candidates = [Path(resolved)] if resolved else []
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "douyin-open-cli" / "bin" / command)
    else:
        candidates.extend(Path(directory).expanduser() / command for directory in
                          ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise WorkflowError(f"未找到 douyin-open-cli。请按官方指南安装后重试。{GUIDE}")


def request_cli(cli: Path, args: list[str], stage: str) -> dict:
    for retry in range(3):
        try:
            result = subprocess.run([str(cli), *args], capture_output=True, timeout=55)
            payload = json.loads(result.stdout.decode("utf-8-sig"))
        except subprocess.TimeoutExpired:
            if retry == 2:
                raise WorkflowError(f"{stage}超时，稍后可重试。") from None
            sleep(1 + retry)
            continue
        except (OSError, UnicodeError, ValueError):
            raise WorkflowError(f"{stage}未收到有效的 CLI 响应，请确认安装版本。") from None

        if not isinstance(payload, dict):
            raise WorkflowError(f"{stage}的响应格式有误。")
        body = payload.get("data") or {}
        error = payload.get("error") or {}
        if payload.get("ok") is True and body.get("err_no", 0) == 0:
            return body
        code = error.get("code", "")
        if code in {"AUTH_REQUIRED", "AUTH_SCOPE_INSUFFICIENT", "SCOPE_INSUFFICIENT"}:
            raise WorkflowError(f"{stage}需要授权。请发起官方 CLI 扫码登录，确认后再运行。")
        if code == "AUTH_REFRESH_FAILED":
            raise WorkflowError(f"{stage}的登录续期失败。请检查网络与授权状态，必要时重新扫码。")
        if code in {"REQUEST_TIMEOUT", "NETWORK_ERROR", "HTTP_REQUEST_FAILED"} and retry < 2:
            sleep(1 + retry)
            continue
        detail = code or body.get("err_no") or result.returncode
        raise WorkflowError(f"{stage}失败（{detail}）。请检查官方 CLI 的状态和接口权限。")
    raise WorkflowError(f"{stage}失败。")


def check_auth(cli: Path) -> None:
    status = request_cli(cli, ["auth", "status"], "检查登录")
    state = status.get("credential_status")
    missing = SCOPES.intersection(status.get("missing_scopes") or [])
    if missing or (not status.get("logged_in") and state != "expired"):
        raise WorkflowError("当前 CLI 缺少有效登录或所需权限。请先使用官方 CLI 扫码授权。")
    if state == "expired":
        print("访问票据已过期，读取时由 CLI 尝试续期。", file=sys.stderr, flush=True)


def item_key(value: object) -> str | None:
    text = str(value)
    return text if re.fullmatch(r"[0-9]{1,24}", text) and int(text) > 0 else None


def obtain_pages(cli: Path, name: str, items_key: str, limit: int | None) -> tuple[list[dict], dict]:
    # video list uses milliseconds; user favorites uses microseconds.
    # Each next request receives the server's cursor string without conversion.
    rows: dict[str, dict] = {}
    ids: set[str] = set()
    cursor = None
    page = 0
    while True:
        page += 1
        args = name.split() + ["--count", "30"]
        if cursor is not None:
            args += ["--max-time", cursor]
        envelope = request_cli(cli, args, f"{name} 第 {page} 页")
        data = envelope.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("HasMore"), bool):
            raise WorkflowError(f"{name} 第 {page} 页缺少分页状态。")
        batch = data.get(items_key) or []
        if not isinstance(batch, list):
            raise WorkflowError(f"{name} 第 {page} 页的作品列表格式有误。")
        ids.update(key for value in (data.get("ItemIds") or []) if (key := item_key(value)))
        for row in batch:
            if not isinstance(row, dict):
                continue
            base = (row.get("ItemInfo") or {}).get("BaseInfo") or {}
            key = item_key(base.get("Id"))
            if key is not None:
                rows.setdefault(key, row)
        has_more = data["HasMore"]
        print(f"{name} · 第 {page} 页 · 已取得 {len(rows)} 条去重详情", file=sys.stderr, flush=True)
        if not has_more or limit is not None and len(rows) >= limit:
            break
        new_cursor = str(data.get("Cursor") or "")
        if not new_cursor.isdecimal() or int(new_cursor) <= 0 or (
            cursor is not None and int(new_cursor) >= int(cursor)
        ):
            raise WorkflowError(f"{name} 的游标缺失或没有向前翻页，已停止。")
        cursor = new_cursor
    return list(rows.values())[:limit], {
        "pages": page, "omitted": len(ids - rows.keys()), "more": has_more,
    }


def author_name(row: dict, key: str) -> str | None:
    profiles = row.get("RelatedUserInfo") or {}
    for match, profile in profiles.items():
        if match.split(".", 1)[0] != key or not isinstance(profile, dict):
            continue
        name = (profile.get("BaseInfo") or {}).get("Nickname") or profile.get("Nickname")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def normalize(row: dict) -> dict:
    info = row["ItemInfo"]
    base = info["BaseInfo"]
    key = str(base["Id"])
    caption = base.get("Caption") or ""
    title = base.get("ItemTitle") or base.get("Desc") or caption
    stats = info.get("StatisticsInfo") or {}
    covers = ((info.get("VideoInfo") or {}).get("Cover") or {}).get("UrlList") or []
    return {
        "id": key, "title": title, "caption": caption, "author": author_name(row, key),
        "time": base.get("CreateTime"),
        **{key: metric_integer(stats.get(name)) for key, name in FIELDS.items()},
        "sourceUrls": [url for url in covers if isinstance(url, str) and urlsplit(url).scheme == "https"],
    }


def metric_integer(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 9_007_199_254_740_991:
        return value
    if isinstance(value, str) and value.isdecimal():
        return metric_integer(int(value))
    return None


def json_write(file: Path, data: object) -> None:
    file.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")


def json_read(file: Path) -> dict:
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise WorkflowError(f"无法读取 {file.name}，请检查当前会话目录中的文件。") from None
    if not isinstance(data, dict):
        raise WorkflowError(f"{file.name} 的根结构必须是 JSON 对象。")
    return data


def prepare(args: argparse.Namespace) -> None:
    cli = cli_path(args.cli)
    check_auth(cli)
    works_raw, work_stats = obtain_pages(cli, "video list", "AwemeList", None)
    favorites_raw, favorite_stats = obtain_pages(cli, "user favorites", "Items", 60)
    work_rows = [normalize(row) for row in works_raw]
    favorites = [normalize(row) for row in favorites_raw]
    names = Counter(row["author"] for row in work_rows if row["author"])
    if not names:
        own_ids = {row["id"] for row in work_rows}
        names = Counter(row["author"] for row in favorites if row["id"] in own_ids and row["author"])
    works = [row for row in work_rows if isinstance(row["time"], int) and 0 < row["time"] < 4_102_444_800]
    work_stats["omitted"] += len(work_rows) - len(works)
    if args.session:
        session = Path(args.session).expanduser().resolve()
        if session.exists():
            raise WorkflowError("请使用一个尚不存在的会话目录，避免混入上次数据。")
        session.mkdir(parents=True, mode=0o700)
    else:
        session = Path(tempfile.mkdtemp(prefix="douyin-signal-"))
    stamp = datetime.now(timezone.utc).isoformat()
    json_write(session / "snapshot.json", {
        "account": names.most_common(1)[0][0] if names else None,
        "fetchedAt": stamp, "works": works, "workStats": work_stats,
        "favorites": favorites, "favoriteStats": favorite_stats,
    })
    json_write(session / "analysis-input.json", {
        "favorites": [{k: row[k] for k in ("id", "title", "caption", "author", *FIELDS)} for row in favorites],
    })
    print(json.dumps({"session": str(session), "works": len(works), "favorites": len(favorites),
                      "works_missing_details": work_stats["omitted"]}, ensure_ascii=False), flush=True)


def clean_text(value: object, maximum: int, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise WorkflowError(f"analysis.json 中的 {label} 必须是 1–{maximum} 字的文本。")
    return value.strip()


def apply_analysis(session: Path, favorites: list[dict]) -> None:
    if not favorites:
        return
    document = json_read(session / "analysis.json")
    reviews = document.get("reviews")
    if not isinstance(reviews, dict) or set(reviews) != {row["id"] for row in favorites}:
        raise WorkflowError("analysis.json 的 reviews 必须恰好覆盖本次全部收藏 ID。")
    for row in favorites:
        entry = reviews[row["id"]]
        if not isinstance(entry, dict) or not isinstance(entry.get("filtered"), bool):
            raise WorkflowError("每条收藏须提供布尔类型的 filtered。")
        topic = clean_text(entry.get("topic"), 20, "topic")
        hook = clean_text(entry.get("hook"), 150, "hook")
        angles = entry.get("angles")
        if not isinstance(angles, list) or not (
            len(angles) == 2 or entry["filtered"] and not angles
        ):
            raise WorkflowError("有效收藏须提供两个切入角度，杂项可留空。")
        angles = [clean_text(angle, 180, "angles 条目") for angle in angles]
        row.update(filtered=entry["filtered"], topic=topic, hook=hook, angles=angles)


def identify_image(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff") and data.rstrip().endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"IEND" in data[-16:]:
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 <= len(data):
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return "image/gif"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def download_cover(urls: list[str]) -> str | None:
    limit = 8 * 1024 * 1024
    for attempt in range(2):
        for url in urls:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.douyin.com/"})
            try:
                with urlopen(request, timeout=8) as response:
                    data = response.read(limit + 1)
                mime = identify_image(data)
                if mime and len(data) <= limit:
                    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
            except (URLError, OSError, ValueError):
                continue
        if not urls:
            break
    return None


def work_diagnoses(works: list[dict]) -> None:
    complete = [row for row in works if all(row[key] is not None for key in FIELDS)]
    totals = {row["id"]: sum(row[key] for key in FIELDS) for row in complete}
    ratio = lambda row: row["saves"] / row["likes"] if row["likes"] else -1
    complete.sort(key=lambda row: (totals[row["id"]], ratio(row), row["time"], row["id"]), reverse=True)
    for row in works:
        row["diagnosis"] = "这条作品的互动字段未返回完整，可查看已取得的指标。"
    for rank, row in enumerate(complete, 1):
        sentence = f"综合互动 {totals[row['id']]:,} 次，排名第 {rank}，其中收藏 {row['saves']:,} 次。"
        if ratio(row) >= 1:
            sentence = f"综合互动排第 {rank}，藏赞比 {ratio(row):.1%}，累计获得 {row['saves']:,} 次收藏。"
        row["diagnosis"] = sentence


def public_row(row: dict, *, favorite: bool) -> dict:
    keys = ("id", "title", *FIELDS)
    keys += ("caption", "author", "topic", "filtered", "hook", "angles") if favorite else ("time", "diagnosis")
    return {key: row[key] for key in keys}


def inject(template: str, key: str, data: dict) -> str:
    value = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    tag = re.compile(r'(<script type="application/json" id="' + re.escape(key) + r'">).*?(</script>)', re.DOTALL)
    html, n = tag.subn(lambda match: match[1] + value + match[2], template)
    if n != 1:
        raise WorkflowError(f"模板的 {key} 数据区格式错误。")
    return html


def build(args: argparse.Namespace) -> None:
    session = Path(args.session).expanduser().resolve()
    snapshot = json_read(session / "snapshot.json")
    works, favorites = snapshot["works"], snapshot["favorites"]
    apply_analysis(session, favorites)
    work_diagnoses(works)
    sources = {row["id"]: row["sourceUrls"] for row in works}
    for row in favorites:
        sources[row["id"]] = sources.get(row["id"]) or row["sourceUrls"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        covers = dict(zip(sources, pool.map(download_cover, sources.values())))
    cover_count = sum(bool(cover) for cover in covers.values())
    fallback_count = len(covers) - cover_count
    covers = {key: cover or COVER_PLACEHOLDER for key, cover in covers.items()}

    data = {
        **snapshot["workStats"], "account": snapshot["account"], "fetchedAt": snapshot["fetchedAt"],
        "works": [public_row(row, favorite=False) for row in works],
        "covers": {row["id"]: covers[row["id"]] for row in works},
        "missingCovers": sum(covers[row["id"]] == COVER_PLACEHOLDER for row in works),
    }
    library = {
        **snapshot["favoriteStats"], "fetchedAt": snapshot["fetchedAt"],
        "items": [public_row(row, favorite=True) for row in favorites],
        "covers": {row["id"]: covers[row["id"]] for row in favorites},
        "missingCovers": sum(covers[row["id"]] == COVER_PLACEHOLDER for row in favorites),
    }
    template = (ROOT / "assets" / "dashboard_template.html").read_text(encoding="utf-8")
    html = inject(inject(template, "snapshot", data), "favorite-snapshot", library)
    output = Path.cwd() / "创作信号台.html"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, suffix=".tmp",
                                     prefix="signal-", delete=False) as handle:
        provisional = Path(handle.name)
        handle.write(html)
    try:
        provisional.replace(output)
    finally:
        if provisional.exists():
            provisional.unlink()
    print(json.dumps({"output": str(output), "works": len(works), "favorites": len(favorites),
                      "downloaded_covers": cover_count, "fallback_covers": fallback_count}, ensure_ascii=False))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="Locate CLI and inspect authorization")
    doctor.add_argument("--cli", help="Override CLI path")
    prep = sub.add_parser("prepare", help="Fetch account data and write analysis input to a private session")
    prep.add_argument("--cli", help="Override CLI path")
    prep.add_argument("--session", help="A fresh private directory; a system temp directory is used by default")
    final = sub.add_parser("build", help="Read analysis.json and render HTML into the current working directory")
    final.add_argument("--session", required=True, help="Directory returned by prepare")
    args = parser.parse_args()
    try:
        if args.command == "doctor":
            cli = cli_path(args.cli)
            check_auth(cli)
            print("已找到抖音官方 CLI，可以尝试只读查询。")
        elif args.command == "prepare":
            prepare(args)
        else:
            build(args)
    except (WorkflowError, OSError, ValueError, KeyError, TypeError) as error:
        print(str(error) if isinstance(error, WorkflowError) else f"本地执行失败（{type(error).__name__}）。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
