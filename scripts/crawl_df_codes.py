#!/usr/bin/env python3
"""Crawl Delta Force redeem codes from curated & discovered web sources.

Updates ``api/df-codes.json`` with newly discovered, validated CDKeys and can
optionally commit and push changes to GitHub Pages (``hlpdata.com``).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

try:
    from curl_cffi import requests as curl_requests  # type: ignore
except ImportError:
    curl_requests = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSON_PATH = REPO_ROOT / "api" / "df-codes.json"
DEFAULT_LOCK_PATH = Path("/tmp/df-codes-crawl.lock")
VN_TZ = timezone(timedelta(hours=7))

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CURATED_SOURCES: list[str] = [
    "https://codemoi.net/games/delta-force/",
    "https://www.thegioididong.com/game-app/code-delta-force-garena-moi-nhat-1585264",
    "https://www.dienmayxanh.com/kinh-nghiem-hay/code-delta-force-garena-moi-nhat-1591472",
    "https://fpt.vn/tin-tuc/code-delta-force-garena-moi-nhat-15350.html",
    "https://viettelstore.vn/tin-tuc/code-delta-force-moi-nhat",
    "https://fptshop.com.vn/tin-tuc/giai-tri/code-delta-force-184570",
    "https://cellphones.com.vn/sforum/code-delta-force-garena",
    "https://24hstore.vn/huong-dan-ky-thuat/code-delta-force-n10087",
    "https://www.gamsgo.com/blog/delta-force-codes",
    "https://timesaver.gg/blog/delta-force-codes",
    "https://thegoop.io/game/delta-force",
    "https://nerdschalk.com/delta-force-codes/",
    "https://www.ign.com/wikis/delta-force/Delta_Force_Codes",
]

DISCOVERY_QUERIES: list[str] = [
    "code delta force garena moi nhat",
    "delta force redeem codes active",
]

TRUSTED_DISCOVERY_DOMAINS: set[str] = {
    "codemoi.net",
    "thegioididong.com",
    "dienmayxanh.com",
    "fpt.vn",
    "viettelstore.vn",
    "fptshop.com.vn",
    "cellphones.com.vn",
    "24hstore.vn",
    "maytinhdaiviet.com",
    "quantrimang.com",
    "thethao247.vn",
    "gamevui.vn",
    "gamsgo.com",
    "timesaver.gg",
    "thegoop.io",
    "nerdschalk.com",
    "ign.com",
    "eurogamer.net",
    "destructoid.com",
    "progameguides.com",
    "rockpapershotgun.com",
    "bluestacks.com",
    "lootbar.gg",
}

BAD_URL_SUBSTRINGS = (
    "loadout",
    "weapon",
    "gunsmith",
    "build",
    "sung",
    "thiet-lap",
    "cau-hinh",
    "apk",
    "tai-game",
)

CODE_TAG_DOMAINS = ("codemoi.net", "gamsgo.com", "nerdschalk.com")
DATA_CODE_DOMAINS = ("thegoop.io",)

STOPLIST = {
    "ACTIVE",
    "ADMIN",
    "ANDROID",
    "BLOG",
    "COMING",
    "COPY",
    "CODE",
    "CODES",
    "DATE",
    "DELTA",
    "DELTAFORCE",
    "DESKTOP",
    "DISCORD",
    "EXPIRED",
    "FALSE",
    "FREE",
    "GAME",
    "GAMING",
    "GARENA",
    "GIFTCODE",
    "GIFTCODES",
    "GLOBAL",
    "HOME",
    "HTML",
    "HTTP",
    "HTTPS",
    "INFO",
    "INVALID",
    "IPHONE",
    "JSON",
    "LINK",
    "LOGIN",
    "MAIL",
    "MENU",
    "MOBILE",
    "MORE",
    "NEWS",
    "NONE",
    "NULL",
    "PENDING",
    "REDEEM",
    "REDEEMCODE",
    "REWARD",
    "REWARDS",
    "SAOCHEP",
    "SERVER",
    "SIGNUP",
    "SOON",
    "STATUS",
    "TEST",
    "TRUE",
    "UNKNOWN",
    "VALID",
    "VIETNAM",
    "VIEW",
    "WEBSITE",
    "WORKING",
    "YOUTUBE",
}

CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,28}$")
EXPIRED_STATUS_WORDS = (
    "expired",
    "het han",
    "hết hạn",
    "ngung",
    "ngừng",
    "khong con",
    "không còn",
    "het luot",
    "hết lượt",
    "inactive",
)


class TableAndTagParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting tables, <code>, [data-code], and DDG links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self.code_tags: list[str] = []
        self.data_codes: list[str] = []
        self.anchors: list[tuple[str, str, str]] = []  # (class_str, href, text)

        self._skip_depth = 0
        self._in_table = False
        self._current_table: list[list[str]] = []
        self._in_row = False
        self._current_row: list[str] = []
        self._in_cell = False
        self._cell_parts: list[str] = []

        self._in_code = False
        self._code_parts: list[str] = []

        self._in_anchor = False
        self._anchor_href = ""
        self._anchor_class = ""
        self._anchor_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        data_code = attr_map.get("data-code")
        if data_code:
            self.data_codes.append(data_code)

        if tag == "table" and not self._in_table:
            self._in_table = True
            self._current_table = []
        elif tag == "tr" and self._in_table:
            self._in_row = True
            self._current_row = []
        elif tag in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell_parts = []
        elif tag == "code":
            self._in_code = True
            self._code_parts = []
        elif tag == "a":
            self._in_anchor = True
            self._anchor_href = attr_map.get("href") or ""
            self._anchor_class = attr_map.get("class") or ""
            self._anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if tag in ("td", "th") and self._in_cell:
            self._in_cell = False
            text = " ".join("".join(self._cell_parts).split())
            self._current_row.append(text)
        elif tag == "tr" and self._in_row:
            self._in_row = False
            if self._current_row:
                self._current_table.append(self._current_row)
        elif tag == "table" and self._in_table:
            self._in_table = False
            if self._current_table:
                self.tables.append(self._current_table)
        elif tag == "code" and self._in_code:
            self._in_code = False
            text = " ".join("".join(self._code_parts).split())
            if text:
                self.code_tags.append(text)
        elif tag == "a" and self._in_anchor:
            self._in_anchor = False
            text = " ".join("".join(self._anchor_parts).split())
            if self._anchor_href:
                self.anchors.append((self._anchor_class, self._anchor_href, text))

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_cell:
            self._cell_parts.append(data)
        if self._in_code:
            self._code_parts.append(data)
        if self._in_anchor:
            self._anchor_parts.append(data)


def normalize_code(raw: str) -> str | None:
    """Return a clean code string if valid, otherwise None."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().strip("\"'`[]()")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    if not CODE_PATTERN.match(cleaned):
        return None
    if cleaned.isdigit() or cleaned.count("-") > 2:
        return None
    if not any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in cleaned):
        return None
    has_special_or_digit = any(ch.isdigit() or ch in "_-" for ch in cleaned)
    if len(cleaned) < 6 and not has_special_or_digit:
        return None
    if cleaned.upper() in STOPLIST:
        return None
    return cleaned


def is_expired_status(status_text: str, status_header: str = "") -> bool:
    """Return True only when a row explicitly indicates an expired/inactive code."""
    s = (status_text or "").strip().lower()
    if not s:
        return False
    if "expired" in (status_header or "").lower() and s in ("yes", "true", "1", "✓"):
        return True
    return any(tok in s for tok in EXPIRED_STATUS_WORDS)


def _match_header_columns(headers: list[str]) -> tuple[int | None, int | None]:
    code_col = None
    status_col = None
    for idx, raw_h in enumerate(headers):
        h = raw_h.lower()
        is_bad_code_col = any(
            bad in h
            for bad in ("qr", "barcode", "thưởng", "phần thưởng", "quà", "reward", "trạng thái", "status", "stt", "hạn")
        )
        if code_col is None and not is_bad_code_col and any(k in h for k in ("code", "giftcode", "mã", "cdk")):
            code_col = idx
        if status_col is None and any(k in h for k in ("trạng thái", "status", "expired", "tình trạng")):
            status_col = idx
    return code_col, status_col


def extract_codes_from_html(url: str, html: str) -> list[str]:
    """Extract and validate candidate Delta Force codes from an HTML document."""
    parser = TableAndTagParser()
    parser.feed(html)
    parser.close()

    domain = urllib.parse.urlsplit(url).netloc.lower()
    raw_candidates: list[str] = []

    if any(d in domain for d in CODE_TAG_DOMAINS):
        raw_candidates.extend(parser.code_tags)

    if any(d in domain for d in DATA_CODE_DOMAINS):
        raw_candidates.extend(parser.data_codes)

    for rows in parser.tables:
        if len(rows) < 2:
            continue
        headers = rows[0]
        code_col, status_col = _match_header_columns(headers)
        if code_col is None:
            continue
        status_header = headers[status_col] if status_col is not None and status_col < len(headers) else ""
        for row in rows[1:]:
            if code_col >= len(row):
                continue
            if status_col is not None and status_col < len(row):
                if is_expired_status(row[status_col], status_header):
                    continue
            cell = row[code_col].strip()
            # Split multi-code cells separated by commas/slashes/spaces only if each looks code-like.
            tokens = re.split(r"[,/|]+", cell) if any(sep in cell for sep in (",", "/", "|")) else [cell]
            for tok in tokens:
                raw_candidates.append(tok.strip())

    # Deduplicate in order while preserving original case.
    result: list[str] = []
    seen_upper: set[str] = set()
    for cand in raw_candidates:
        valid = normalize_code(cand)
        if valid and valid.upper() not in seen_upper:
            seen_upper.add(valid.upper())
            result.append(valid)
    return result


def fetch_html(url: str, timeout: int = 15) -> str:
    """Fetch URL body text using curl_cffi (Chrome TLS impersonation) or urllib fallback."""
    if curl_requests is not None:
        resp = curl_requests.get(url, impersonate="chrome", timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        return resp.text

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _decode_ddg_href(href: str) -> str:
    if "uddg=" in href:
        encoded = href.split("uddg=", 1)[1].split("&", 1)[0]
        return urllib.parse.unquote(encoded)
    return href


def _is_relevant_discovery_url(url: str, title: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if not any(host == d or host.endswith("." + d) for d in TRUSTED_DISCOVERY_DOMAINS):
        return False
    combined = f"{parsed.path} {title}".lower()
    if any(bad in combined for bad in BAD_URL_SUBSTRINGS):
        return False
    return "delta" in combined and "code" in combined


def discover_urls(
    fetch_fn: Callable[[str], str],
    existing_urls: set[str],
    limit: int = 6,
) -> list[str]:
    """Discover additional Delta Force code pages via DuckDuckGo HTML search."""
    discovered: list[str] = []
    seen = set(existing_urls)
    for query in DISCOVERY_QUERIES:
        search_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        try:
            html = fetch_fn(search_url)
        except Exception:
            continue
        parser = TableAndTagParser()
        parser.feed(html)
        parser.close()
        for cls_str, href, title in parser.anchors:
            if "result__a" not in cls_str:
                continue
            target = _decode_ddg_href(href)
            if target in seen:
                continue
            if _is_relevant_discovery_url(target, title):
                seen.add(target)
                discovered.append(target)
                if len(discovered) >= limit:
                    return discovered
    return discovered


def merge_and_save_codes(
    json_path: Path,
    candidates: list[str],
    now: datetime | None = None,
    apply: bool = False,
) -> tuple[list[str], int]:
    """Merge new unique codes into df-codes.json. Returns (added_codes, total_count)."""
    if json_path.exists():
        data = json.loads(json_path.read_text(encoding="utf-8"))
    else:
        data = {"version": "1.0.2", "last_updated": "", "count": 0, "codes": []}

    existing_codes: list[str] = list(data.get("codes", []))
    existing_upper = {c.upper() for c in existing_codes}

    added: list[str] = []
    for code in candidates:
        valid = normalize_code(code)
        if valid and valid.upper() not in existing_upper:
            existing_codes.append(valid)
            existing_upper.add(valid.upper())
            added.append(valid)

    total = len(existing_codes)
    if added and apply:
        ts = (now or datetime.now(VN_TZ)).strftime("%Y-%m-%d %H:%M:%S")
        data["codes"] = existing_codes
        data["count"] = total
        data["last_updated"] = ts
        json_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".df-codes-", suffix=".json", dir=str(json_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                json.dump(data, tmp_f, indent=2, ensure_ascii=False)
            os.replace(tmp_name, json_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    return added, total


def _run_git(repo_root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo_root), check=True, capture_output=True, text=True)


def git_pull_ff(repo_root: Path) -> None:
    _run_git(repo_root, "fetch", "origin")
    _run_git(repo_root, "merge", "--ff-only", "origin/main")


def git_commit_and_push(repo_root: Path, json_path: Path, added_count: int, total_count: int) -> None:
    rel = os.path.relpath(json_path, repo_root)
    _run_git(repo_root, "add", rel)
    msg = f"Update Delta Force codes: +{added_count} codes (Total: {total_count})"
    _run_git(repo_root, "commit", "-m", msg)
    _run_git(repo_root, "push", "origin", "main")


def crawl_all(
    fetch_fn: Callable[[str], str] = fetch_html,
    discover: bool = True,
) -> dict:
    """Crawl curated and optionally discovered URLs and return structured stats."""
    urls = list(CURATED_SOURCES)
    discovered: list[str] = []
    if discover:
        discovered = discover_urls(fetch_fn, set(urls))
        urls.extend(discovered)

    by_source: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    merged_candidates: list[str] = []
    seen_upper: set[str] = set()

    for url in urls:
        try:
            html = fetch_fn(url)
            extracted = extract_codes_from_html(url, html)
            by_source[url] = extracted
            for code in extracted:
                if code.upper() not in seen_upper:
                    seen_upper.add(code.upper())
                    merged_candidates.append(code)
        except Exception as exc:
            errors[url] = str(exc)

    return {
        "urls_checked": len(urls),
        "discovered_urls": discovered,
        "by_source": by_source,
        "errors": errors,
        "candidates": merged_candidates,
    }


def _load_state(path: Path | None) -> dict:
    if path and path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"consecutive_failures": 0}


def _save_state(path: Path | None, state: dict) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-path", type=Path, default=DEFAULT_JSON_PATH)
    parser.add_argument("--state-file", type=Path, default=None)
    parser.add_argument("--apply", action="store_true", help="Write new codes to df-codes.json locally.")
    parser.add_argument("--push", action="store_true", help="Pull origin/main, write, commit, and push.")
    parser.add_argument("--no-discover", action="store_true", help="Skip DuckDuckGo dynamic URL discovery.")
    parser.add_argument("--cron", action="store_true", help="Silent stdout unless new codes added or repeated failures.")
    args = parser.parse_args(argv)

    do_apply = args.apply or args.push

    lock_f = open(DEFAULT_LOCK_PATH, "w")
    try:
        try:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not args.cron:
                print("Another crawl is already running.")
            return 0

        if args.push:
            try:
                git_pull_ff(REPO_ROOT)
            except subprocess.CalledProcessError as exc:
                msg = f"⚠️ [DF Codes] git pull --ff-only thất bại: {exc.stderr.strip() or exc}"
                print(msg)
                return 1

        report = crawl_all(discover=not args.no_discover)
        added, total = merge_and_save_codes(args.json_path, report["candidates"], apply=do_apply)

        pushed = False
        push_error = None
        if args.push and added:
            try:
                git_commit_and_push(REPO_ROOT, args.json_path, len(added), total)
                pushed = True
            except subprocess.CalledProcessError as exc:
                push_error = exc.stderr.strip() or str(exc)

        state = _load_state(args.state_file)
        ok_sources = len(report["by_source"])
        err_sources = len(report["errors"])
        all_failed = ok_sources == 0 and err_sources > 0
        state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1 if all_failed else 0
        state["last_run"] = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        state["last_ok_sources"] = ok_sources
        state["last_error_sources"] = err_sources
        state["last_candidates"] = len(report["candidates"])
        state["last_added"] = added
        state["total_codes"] = total
        _save_state(args.state_file, state)

        if args.cron:
            if push_error:
                print(f"⚠️ [DF Codes] Tìm thấy {len(added)} mã mới nhưng git push lỗi: {push_error}")
                return 1
            if added:
                preview = ", ".join(added[:25]) + (" ..." if len(added) > 25 else "")
                status_tag = "đã push lên hlpdata.com" if pushed else "đã cập nhật cục bộ"
                print(
                    f"🎯 [DF Codes] +{len(added)} mã mới ({status_tag}, tổng {total}):\n{preview}"
                )
            elif state["consecutive_failures"] >= 3:
                print(
                    f"⚠️ [DF Codes] Crawler lỗi toàn bộ {err_sources} nguồn "
                    f"({state['consecutive_failures']} lượt liên tiếp)."
                )
            return 0

        mode = "PUSH" if args.push else ("APPLY" if args.apply else "DRY-RUN")
        print(
            f"[{mode}] checked={report['urls_checked']} ok={ok_sources} err={err_sources} "
            f"discovered={len(report['discovered_urls'])} candidates={len(report['candidates'])} "
            f"new={len(added)} total={total}"
        )
        if report["discovered_urls"]:
            print("Discovered URLs:")
            for u in report["discovered_urls"]:
                print(" -", u)
        if report["errors"]:
            print("Errors:")
            for u, err in report["errors"].items():
                print(f" - {u}: {err}")
        if added:
            print("New codes:", ", ".join(added))
        if push_error:
            print("Push error:", push_error, file=sys.stderr)
            return 1
        return 0
    finally:
        lock_f.close()


if __name__ == "__main__":
    raise SystemExit(main())
