"""北京理工大学党委办公室/行政办公室「规范性文件」爬虫。

站点：https://dzb.bit.edu.cn/xxgw/index.htm

页面上的列表不是静态 HTML，而是前端 JS 调 CMS 接口渲染出来的。接口只返回
``articleID / title / wjzl`` 三个字段，没有发布日期；点开的"详情"本身就是 PDF
文件。因此这里的抓法与中纪检/校纪检（渲染页面再打印 PDF）不同：

1. 目录：POST ``/cms/web/gw/search``（表单编码、``status=7``），``rows=1000``
   一次就能拿全量，不需要按 10 条翻页；
2. 年份：用 ``year=YYYY年`` 过滤逐年后拉，一年一个请求，顺带给每条打上发布
   年份（接口不直接给日期，这是站点唯一稳定的年份口径）；
3. 文件：GET ``/cms/web/search/download.jsp?id=<articleID>`` 直接下载原始 PDF，
   不用浏览器、不用打印，文件更小且保留文本层。

落盘结构：``<输出目录>/党办规范/<文件种类>/[文件种类][年份] 标题.pdf``。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import requests

from crawl_common import (
    ensure_unique_path,
    fit_filename,
    normalize_seconds_range,
    path_exists,
    random_delay,
    sanitize_filename,
    sleep_with_stop,
    wait_while_paused,
)
from crawler_state import CrawlerState
from regulation_versions import parse_date_value

logger = logging.getLogger(__name__)

DZB_BASE = "https://dzb.bit.edu.cn"
DZB_API = DZB_BASE + "/cms/web/gw/search"
DZB_DETAIL = DZB_BASE + "/cms/web/search/download.jsp"
DZB_INDEX = DZB_BASE + "/xxgw/index.htm"

# 顶层目录与站点栏目同名，下面按「文件种类」建二级目录
DZB_ROOT_NAME = "党办规范"
# 站点下拉框只列了 5 类，但库里实际还有「校办文件 / 学校令 / 办公便函」3 类；
# 这 3 类只在「不限」里出现，用户要求同样各建一个子目录。
DZB_CATEGORIES = (
    "党委文件",
    "校发文件",
    "纪委文件",
    "党办文件",
    "行政文件",
    "校办文件",
    "学校令",
    "办公便函",
)
DZB_OTHER_CATEGORY = "其他"
DZB_MIN_YEAR = 2000
# 接口 pageSize 实测可到 1000；留一个常量方便站点以后收紧时改
DZB_PAGE_ROWS = 1000
# 接口里 status=7 才只返回"已发布"的规范性文件；不带 status 会返回 3830 条全站数据
DZB_STATUS_PUBLISHED = 7

SESSION_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": DZB_INDEX,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}


class DzbError(RuntimeError):
    """目录接口异常（改版、限流、返回格式不对等）。"""


class DzbDownloadError(RuntimeError):
    """单个 PDF 下载失败。"""


class DzbAttachmentMissing(DzbDownloadError):
    """列表里有条目，但服务器上的附件已不存在（站点提示"当前附件不存在"）。"""


@dataclass(frozen=True)
class DzbItem:
    article_id: str
    title: str
    category: str
    year: int

    @property
    def detail_url(self) -> str:
        return f"{DZB_DETAIL}?id={self.article_id}"

    @property
    def year_text(self) -> str:
        return str(self.year) if self.year > 0 else "年份未知"

    def signature(self) -> dict[str, str]:
        return {
            "title": self.title,
            "category": self.category,
            "publish_date": str(self.year) if self.year > 0 else "",
            "url": self.detail_url,
        }


def _year_start() -> int:
    """年份枚举的起点：当前年份（站点年份菜单是静态的，2026 年的文件不在菜单里）。"""
    return max(datetime.now().year, DZB_MIN_YEAR)


def _search(
    payload: dict,
    *,
    attempts: int = 4,
    timeout: float = 60.0,
    session: requests.Session | None = None,
) -> dict:
    """调用目录接口，返回解析后的 JSON。

    必须用表单编码提交：用 JSON body 时服务端会静默忽略全部筛选条件，
    直接返回全站 3830 条，看起来"成功"但数据是错的。
    """
    last_error: Exception | None = None
    client = session or requests
    for attempt in range(1, max(1, attempts) + 1):
        try:
            resp = client.post(
                DZB_API,
                data=payload,
                headers=SESSION_HEADERS,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise DzbError(f"目录接口返回格式异常：{type(data).__name__}")
            if str(data.get("status")) not in {"0", "None"}:
                raise DzbError(
                    f"目录接口返回 status={data.get('status')}：{data.get('msg') or ''}"
                )
            if not isinstance(data.get("object"), list):
                raise DzbError("目录接口缺少 object 列表")
            return data
        except (requests.RequestException, ValueError, DzbError) as exc:
            last_error = exc
            logger.warning(
                "党办规范目录读取失败（第 %s/%s 次，条件 %s）：%s",
                attempt,
                attempts,
                payload,
                exc,
            )
            if attempt < attempts:
                time.sleep((3, 8, 20)[min(attempt - 1, 2)])
    raise DzbError(f"党办规范目录读取失败（已重试 {attempts} 次）：{last_error}")


def _iter_search(
    payload: dict,
    *,
    rows: int = DZB_PAGE_ROWS,
    session: requests.Session | None = None,
    stop_event: threading.Event | None = None,
) -> list[dict]:
    """按接口返回的 pageSize 翻页，返回全部行。"""
    params = {**payload, "rows": rows, "page": 1}
    first = _search(params, session=session)
    page = first.get("page") or {}
    rows_out = list(first.get("object") or [])
    try:
        page_size = max(1, int(page.get("pageSize") or rows))
        count_page = max(1, int(page.get("countPage") or 1))
    except (TypeError, ValueError):
        page_size, count_page = rows, 1
    # 服务端可能把 pageSize 压小，按它自己的分页信息继续翻
    for page_no in range(2, count_page + 1):
        if stop_event is not None and stop_event.is_set():
            break
        data = _search({**params, "page": page_no}, session=session)
        rows_out.extend(data.get("object") or [])
    return rows_out


def _row_category(row: dict) -> str:
    """文件种类 → 目录名。站点值是固定的 8 类；异常值统一落到「其他」，避免目录穿越。"""
    raw = str(row.get("wjzl") or "").strip()
    if not raw or raw in {".", ".."} or any(sep in raw for sep in ("/", "\\")):
        return DZB_OTHER_CATEGORY
    return sanitize_filename(raw) or DZB_OTHER_CATEGORY


def _row_title(row: dict) -> str:
    return re.sub(r"\s+", " ", str(row.get("title") or "")).strip()


def fetch_catalog(
    *,
    stop_event: threading.Event | None = None,
) -> tuple[list[DzbItem], int]:
    """抓取全量目录：返回 ``(条目列表, 站点声明总数)``。

    先按"不限"拿全量（标题/分类以它为准），再按年份逐年后拉补充 ``year``。
    两者对账：年份合计应等于总数，不等时只告警不中断（个别条目年份缺失不影响抓取）。
    """
    session = requests.Session()
    base = {
        "status": DZB_STATUS_PUBLISHED,
        "order": 1,
        "sortFiled": "publishDate",
    }
    logger.info("党办规范：正在读取全量目录…")
    rows = _iter_search(base, session=session, stop_event=stop_event)
    try:
        total = int((_search(base, session=session).get("page") or {}).get("count") or 0)
    except (DzbError, TypeError, ValueError):
        total = len(rows)
    if not rows:
        raise DzbError("党办规范目录为空，疑似站点接口改版")

    seen: dict[str, dict] = {}
    for row in rows:
        article_id = str(row.get("articleID") or "").strip()
        if article_id:
            seen.setdefault(article_id, row)

    year_map: dict[str, int] = {}
    year_counts: dict[int, int] = {}
    for year in range(_year_start(), DZB_MIN_YEAR - 1, -1):
        if stop_event is not None and stop_event.is_set():
            break
        bucket = _iter_search(
            {**base, "year": f"{year}年"},
            session=session,
            stop_event=stop_event,
        )
        year_counts[year] = len(bucket)
        for row in bucket:
            article_id = str(row.get("articleID") or "").strip()
            if not article_id:
                continue
            year_map[article_id] = year
            # 全量列表和年份列表理论上一致；若期间有新发布，补进来避免漏抓
            seen.setdefault(article_id, row)

    items: list[DzbItem] = []
    for article_id, row in seen.items():
        items.append(
            DzbItem(
                article_id=article_id,
                title=_row_title(row) or article_id,
                category=_row_category(row),
                year=year_map.get(article_id, 0),
            )
        )
    year_sum = sum(year_counts.values())
    if year_sum != total:
        logger.warning(
            "党办规范目录对账不一致：全量 %s 条，年份合计 %s 条；"
            "年份缺失的条目会以「年份未知」落盘",
            total,
            year_sum,
        )
    missing_year = sum(1 for item in items if item.year <= 0)
    if missing_year:
        logger.warning("党办规范有 %s 条无法确定发布年份", missing_year)
    logger.info(
        "党办规范目录：站点声明 %s 条，实际解析 %s 条，年份缺失 %s 条",
        total,
        len(items),
        missing_year,
    )
    return items, max(total, len(items))


def dzb_filename(item: DzbItem) -> str:
    """文件名：``[文件种类][年份] 标题.pdf``（用户指定的命名方式）。"""
    prefix = f"[{item.category}][{item.year_text}] "
    return fit_filename(prefix, sanitize_filename(item.title))


def _category_rows(
    catalog_counts: Counter,
    crawled_counts: Counter,
    *,
    current: str = "",
    failures: Counter | None = None,
) -> list[dict]:
    """给界面用的「文件种类进度」：总数、已登记数、状态、待重试数。"""
    names = [name for name in DZB_CATEGORIES if catalog_counts.get(name, 0)]
    names.extend(
        sorted(
            name
            for name in catalog_counts
            if name not in DZB_CATEGORIES and catalog_counts[name]
        )
    )
    rows = []
    for name in names:
        total = int(catalog_counts.get(name, 0))
        crawled = int(crawled_counts.get(name, 0))
        if name == current:
            status = "running"
        elif total and crawled >= total:
            status = "done"
        elif crawled:
            status = "partial"
        else:
            status = "pending"
        rows.append(
            {
                "name": name,
                "total": total,
                "crawled": crawled,
                "status": status,
                "retry": int((failures or {}).get(name, 0)),
            }
        )
    return rows


def _looks_like_pdf(content: bytes) -> bool:
    return content[:4] == b"%PDF"


def download_pdf(
    item: DzbItem,
    dest: Path,
    *,
    attempts: int = 3,
    timeout: float = 120.0,
    session: requests.Session | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """下载单个 PDF：先写 ``.part`` 再原子改名，避免中断留下半个文件。"""
    last_error: DzbDownloadError | None = None
    client = session or requests
    for attempt in range(1, max(1, attempts) + 1):
        if stop_event is not None and stop_event.is_set():
            raise DzbDownloadError("已终止")
        try:
            resp = client.get(
                item.detail_url,
                headers=SESSION_HEADERS,
                timeout=timeout,
            )
            resp.raise_for_status()
            content = resp.content
            content_type = str(resp.headers.get("Content-Type") or "")
            if not _looks_like_pdf(content):
                text = content[:200].decode("utf-8", "ignore").strip()
                if "附件不存在" in text:
                    raise DzbAttachmentMissing(
                        f"服务器上没有该附件（{text[:40]}）"
                    )
                raise DzbDownloadError(
                    f"返回的不是 PDF（{content_type or '未知类型'}，"
                    f"{len(content)} 字节）：{text[:80]}"
                )
            if len(content) < 1024:
                raise DzbDownloadError(f"PDF 体积异常（{len(content)} 字节）")
            tmp = dest.with_name(dest.name + ".part")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(content)
            tmp.replace(dest)
            return
        except DzbAttachmentMissing:
            raise
        except (requests.RequestException, OSError, DzbDownloadError) as exc:
            last_error = (
                exc if isinstance(exc, DzbDownloadError) else DzbDownloadError(str(exc))
            )
            logger.warning(
                "党办规范下载失败（第 %s/%s 次）：%s：%s",
                attempt,
                attempts,
                item.detail_url,
                exc,
            )
            if attempt < attempts:
                time.sleep((2, 6)[min(attempt - 1, 1)])
    raise DzbDownloadError(str(last_error) if last_error else "下载失败")


def crawl_dzb_regulations(
    output_dir: Path,
    state: CrawlerState,
    *,
    request_delay_seconds: float | list | tuple = 0.5,
    progress_callback: Callable[[int, int, str], None] | None = None,
    max_items: int | None = None,
    stop_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> int:
    """抓取「规范性文件」并下载 PDF，返回本次新增/更新的数量。

    每日增量：每次运行都重新核对全量目录（28 个请求，几十秒），只下载新增或
    标题/分类/年份发生变化的条目；失败（含附件缺失）的条目不会登记，下一轮
    会自动重试。
    """
    root = Path(output_dir) / DZB_ROOT_NAME
    delay_range = normalize_seconds_range(
        request_delay_seconds, default=(0.5, 1.0)
    )

    state.set_progress("dzb", status="running", message="正在读取目录…", note="")
    items, declared_total = fetch_catalog(stop_event=stop_event)
    if stop_event is not None and stop_event.is_set():
        state.set_progress("dzb", status="idle", message="已终止，本次新增 0 个")
        return 0

    root.mkdir(parents=True, exist_ok=True)
    categories = set(DZB_CATEGORIES)
    categories.update(item.category for item in items)
    for category in sorted(categories):
        (root / category).mkdir(parents=True, exist_ok=True)

    known = state.snapshot().get("documents", {})
    catalog_counts = Counter(item.category for item in items)
    crawled_ids: set[str] = set()
    for item in items:
        meta = known.get(f"dzb:{item.article_id}")
        if isinstance(meta, dict) and path_exists(
            Path(str(meta.get("pdf_path") or ""))
        ):
            crawled_ids.add(item.article_id)
    crawled_counts: Counter = Counter(
        item.category for item in items if item.article_id in crawled_ids
    )
    failures_by_cat: Counter = Counter()
    state.set_progress(
        "dzb",
        extra={
            "categories": _category_rows(catalog_counts, crawled_counts),
            "category_total": sum(catalog_counts.values()),
        },
    )
    old_signatures = state.get_source_entry_signatures("dzb")
    signatures: dict[str, dict] = {}
    stable_signatures: dict[str, dict] = {}
    pending: list[tuple[DzbItem, bool]] = []
    metadata_updates = 0
    changed_count = 0

    for item in items:
        key = f"dzb:{item.article_id}"
        signature = item.signature()
        signatures[item.article_id] = signature
        existing = known.get(key)
        if existing and path_exists(Path(str(existing.get("pdf_path") or ""))):
            old_signature = old_signatures.get(item.article_id) or {}
            if old_signature:
                changed = any(
                    old_signature.get(name) != value
                    for name, value in signature.items()
                )
            else:
                old_date = parse_date_value(
                    existing.get("publish_date"), existing.get("publish_year")
                )
                changed = bool(
                    str(existing.get("title") or "") != item.title
                    or old_date != signature["publish_date"]
                )
            if changed:
                pending.append((item, True))
                changed_count += 1
                continue
            # 未变化：只补写标题/分类/日期，不重下文件
            stable_signatures[item.article_id] = signature
            updates: dict[str, str] = {
                "title": item.title,
                "url": item.detail_url,
                "category_path": f"{DZB_ROOT_NAME}/{item.category}",
            }
            if item.year > 0:
                updates["publish_date"] = str(item.year)
                updates["date_precision"] = "year"
            before = (
                str(existing.get("title") or ""),
                parse_date_value(existing.get("publish_date")),
            )
            state.update_document_metadata(key, updates)
            after = state.snapshot()["documents"].get(key) or {}
            if before != (
                str(after.get("title") or ""),
                parse_date_value(after.get("publish_date")),
            ):
                metadata_updates += 1
        else:
            pending.append((item, bool(existing)))

    base_count = sum(
        1
        for doc in known.values()
        if isinstance(doc, dict) and doc.get("source") == "dzb"
    )
    logger.info(
        "党办规范待抓 %s 条（目录 %s 条，已登记 %s 条，标题/年份/分类变更 %s 条）",
        len(pending),
        len(items),
        base_count,
        changed_count,
    )

    if not pending:
        state.set_progress(
            "dzb",
            status="idle",
            current=base_count,
            total=max(declared_total, base_count),
            message=(
                f"完成，本次新增 0 个（已逐条核对 {len(items)} 条标题与年份）"
            ),
            extra={
                "categories": _category_rows(
                    catalog_counts, crawled_counts, failures=failures_by_cat
                ),
                "current_category": "",
            },
        )
        if max_items is None:
            state.set_source_total("dzb", declared_total)
        state.set_source_entry_signatures(
            "dzb", {**old_signatures, **stable_signatures, **signatures}
        )
        state.mark_pass_done("dzb")
        state.set_last_crawl("dzb")
        state.clear_alert("dzb_attachment_missing")
        return 0

    if max_items and max_items > 0:
        catalog = pending[:max_items]
        done = 0
        total = min(max_items, len(pending))
        if declared_total > len(pending):
            state.set_progress(
                "dzb", note=f"本次只抓取前 {total} 条（测试模式）"
            )
    else:
        catalog = pending
        done = base_count
        # 变更条目也会让 done+1，分母至少留出本次要处理的条数，避免出现 935/934
        total = max(declared_total, base_count + len(pending))

    state.set_progress(
        "dzb", total=total, current=done, message=f"共 {total} 条待处理"
    )

    confirmed = {**old_signatures, **stable_signatures}
    session = requests.Session()
    new_count = 0
    failures: list[tuple[DzbItem, str]] = []
    aborted = False

    for item, changed in catalog:
        if stop_event is not None and stop_event.is_set():
            aborted = True
            break
        wait_while_paused(pause_event, stop_event)
        if stop_event is not None and stop_event.is_set():
            aborted = True
            break

        doc_key = f"dzb:{item.article_id}"
        message = f"[{done + 1}/{total}] {item.title}"
        state.set_progress(
            "dzb",
            current=done,
            message=message,
            extra={
                "current_category": item.category,
                "categories": _category_rows(
                    catalog_counts,
                    crawled_counts,
                    current=item.category,
                    failures=failures_by_cat,
                ),
            },
        )
        if progress_callback:
            progress_callback(done + 1, total, message)

        category_dir = root / item.category
        filename = dzb_filename(item)
        candidate = category_dir / filename
        record = state.snapshot()["documents"].get(doc_key)
        if candidate.exists() and not (
            record and Path(str(record.get("pdf_path") or "")) == candidate
        ):
            candidate = ensure_unique_path(candidate)

        try:
            download_pdf(
                item,
                candidate,
                session=session,
                stop_event=stop_event,
            )
        except DzbAttachmentMissing as exc:
            failures.append((item, str(exc)))
            failures_by_cat[item.category] += 1
            logger.warning("党办规范附件缺失：%s：%s", item.title, exc)
            state.set_progress(
                "dzb",
                message=f"跳过（附件缺失）：{item.title}",
                extra={
                    "failures": len(failures),
                    "categories": _category_rows(
                        catalog_counts,
                        crawled_counts,
                        failures=failures_by_cat,
                    ),
                },
            )
            continue
        except DzbDownloadError as exc:
            failures.append((item, str(exc)))
            failures_by_cat[item.category] += 1
            logger.error("党办规范下载失败：%s：%s", item.title, exc)
            state.set_progress(
                "dzb",
                message=f"失败：{item.title}（{exc}）",
                extra={
                    "failures": len(failures),
                    "categories": _category_rows(
                        catalog_counts,
                        crawled_counts,
                        failures=failures_by_cat,
                    ),
                },
            )
            continue

        existing_now = state.snapshot()["documents"].get(doc_key)
        category_path = f"{DZB_ROOT_NAME}/{item.category}"
        publish_date = str(item.year) if item.year > 0 else ""
        if existing_now:
            state.update_document_version(
                doc_key,
                source="dzb",
                title=item.title,
                url=item.detail_url,
                pdf_path=str(candidate.resolve()),
                category_path=category_path,
                publish_date=publish_date,
                date_precision="year" if publish_date else "",
                link_suffix=item.article_id,
                count_as_new=changed,
            )
            if changed:
                new_count += 1
                done += 1
                state.set_progress("dzb", current=done)
        elif state.register_document(
            doc_key,
            source="dzb",
            title=item.title,
            url=item.detail_url,
            pdf_path=str(candidate.resolve()),
            category_path=category_path,
            publish_date=publish_date,
            date_precision="year" if publish_date else "",
            link_suffix=item.article_id,
        ):
            new_count += 1
            done += 1
            state.set_progress("dzb", current=done)

        confirmed[item.article_id] = item.signature()
        if item.article_id not in crawled_ids:
            crawled_ids.add(item.article_id)
            crawled_counts[item.category] += 1

        if delay_range[1] > 0:
            if not sleep_with_stop(
                random_delay(delay_range), stop_event, pause_event
            ):
                aborted = True
                break

    if failures:
        state.set_alert(
            "dzb_attachment_missing",
            (
                f"党办规范有 {len(failures)} 条未能下载（多为站点附件缺失），"
                f"下一轮会自动重试；最近一条：{failures[-1][0].title}"
            ),
            level="warning",
        )
    else:
        state.clear_alert("dzb_attachment_missing")

    if aborted:
        state.set_progress(
            "dzb",
            status="idle",
            current=done,
            message=f"已终止，本次新增 {new_count} 个",
            extra={"failures": len(failures)},
        )
    else:
        state.set_progress(
            "dzb",
            status="idle",
            current=done,
            # 测试模式保持“本次计划条数”做分母，避免跑完变成 2/934 看着像没跑完
            total=(max(declared_total, done) if max_items is None else total),
            message=(
                f"完成，本次新增 {new_count} 个"
                + (f"，失败 {len(failures)} 个" if failures else "")
            ),
            extra={"failures": len(failures)},
        )
        if max_items is None:
            state.set_source_total("dzb", declared_total)
            state.mark_pass_done("dzb")
    state.set_source_entry_signatures("dzb", confirmed)
    state.set_progress(
        "dzb",
        extra={
            "categories": _category_rows(
                catalog_counts, crawled_counts, failures=failures_by_cat
            ),
            "current_category": "",
        },
    )
    state.set_last_crawl("dzb")
    logger.info(
        "党办规范完成：新增 %s，失败 %s，已核对 %s 条（元数据更新 %s 条）",
        new_count,
        len(failures),
        len(items),
        metadata_updates,
    )
    return new_count
