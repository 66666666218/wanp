"""代理池批量导入：把一行行文本变成 mp_proxies。

支持三种写法（逗号/制表符/竖线分隔均可）：
    socks5://user:pass@1.2.3.4:1080
    上海电信,socks5://user:pass@1.2.3.4:1080,项目A
    上海电信,socks5://user:pass@1.2.3.4:1080,项目A,2026-12-31

也接受 JSON 数组（对象或纯字符串）。解析只做格式校验，不联网。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urlparse

from core import db

_SCHEMES = {"socks5", "socks5h", "http", "https"}


def _check_expiry(text: str) -> str:
    value = (text or "").strip()
    if not value:
        return ""
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("到期日格式应为 YYYY-MM-DD") from exc
    return value


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "created": self.created,
            "updated": self.updated,
            "skipped": self.skipped,
            "errors": self.errors,
            "count": self.created + self.updated,
        }


def validate_url(url: str) -> str:
    text = (url or "").strip()
    if not text:
        raise ValueError("代理 URL 为空")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in _SCHEMES:
        raise ValueError(f"不支持的协议 {parsed.scheme or '(空)'}（socks5/http/https）")
    if not parsed.hostname:
        raise ValueError("缺少主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("端口不合法") from exc
    if not port:
        raise ValueError("缺少端口")
    return text


def _split(line: str) -> list[str]:
    for sep in ("\t", "|", ","):
        if sep in line:
            return [x.strip() for x in line.split(sep)]
    return [line.strip()]


def _from_mapping(obj: dict) -> dict:
    url = validate_url(str(obj.get("url") or obj.get("proxy") or ""))
    return {
        "label": str(obj.get("label") or "").strip(),
        "url": url,
        "group": str(obj.get("group") or obj.get("group_name") or "").strip(),
        "note": str(obj.get("note") or "").strip(),
        "expires_on": _check_expiry(str(obj.get("expires_on") or "")),
        "extract_url": str(obj.get("extract_url") or "").strip(),
    }


def parse(text: str, default_group: str = "") -> tuple[list[dict], list[str]]:
    raw = (text or "").strip()
    if not raw:
        return [], ["内容为空"]

    items: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()

    if raw.startswith("["):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return [], [f"JSON 解析失败: {exc}"]
        for i, obj in enumerate(data, 1):
            try:
                item = _from_mapping(obj) if isinstance(obj, dict) else _from_mapping({"url": obj})
            except (ValueError, TypeError) as exc:
                errors.append(f"第 {i} 条: {exc}")
                continue
            if item["url"] in seen:
                errors.append(f"第 {i} 条: 重复 URL，已跳过")
                continue
            seen.add(item["url"])
            items.append(item)
        return items, errors

    for i, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = _split(line)
        try:
            if len(parts) == 1:
                url = validate_url(parts[0])
                item = {"label": "", "url": url, "group": default_group,
                        "note": "", "expires_on": "", "extract_url": ""}
            else:
                # 两种常见顺序：label,url,... 或 url,label,...
                if "://" in parts[0]:
                    url_idx = 0
                elif len(parts) > 1 and "://" in parts[1]:
                    url_idx = 1
                else:
                    url_idx = next((j for j, p in enumerate(parts) if "://" in p), -1)
                if url_idx < 0:
                    raise ValueError("找不到代理 URL（需含 socks5:// 或 http://）")
                url = validate_url(parts[url_idx])
                label_idx = 0 if url_idx != 0 else 1
                label = parts[label_idx] if len(parts) > label_idx else ""
                rest = [p for j, p in enumerate(parts)
                        if j not in (url_idx, label_idx)][:3]
                item = {
                    "label": label.strip(),
                    "url": url,
                    "group": (rest[0] if rest else default_group).strip() or default_group,
                    "expires_on": _check_expiry(rest[1]) if len(rest) > 1 else "",
                    "note": rest[2].strip() if len(rest) > 2 else "",
                    "extract_url": "",
                }
        except (ValueError, TypeError) as exc:
            errors.append(f"第 {i} 行: {exc}")
            continue
        if item["url"] in seen:
            errors.append(f"第 {i} 行: 重复 URL，已跳过")
            continue
        seen.add(item["url"])
        items.append(item)

    return items, errors


def import_text(text: str, default_group: str = "") -> ImportResult:
    items, errors = parse(text, default_group)
    result = ImportResult(errors=list(errors), skipped=len(errors))
    if not items:
        return result
    for item in items:
        try:
            _, created = db.add_proxy_ex(
                label=item["label"], url=item["url"], group_name=item["group"],
                expires_on=item["expires_on"], extract_url=item["extract_url"],
            )
        except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
            result.errors.append(f"{item['url']}: {exc}")
            result.skipped += 1
            continue
        if created:
            result.created += 1
        else:
            result.updated += 1
    return result


def days_left(expires_on: str) -> int | None:
    """距离到期的天数；空/非法返回 None。"""
    text = (expires_on or "").strip()
    if not text:
        return None
    from datetime import date, datetime

    try:
        return (date.fromisoformat(text) - date.today()).days
    except ValueError:
        try:
            return (datetime.fromisoformat(text).date() - date.today()).days
        except ValueError:
            return None
