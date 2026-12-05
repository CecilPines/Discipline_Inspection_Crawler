# -*- coding: utf-8 -*-
"""备份目录迁移：为每个三级目录建立知识库，上传文件并维持 30 个解析窗口。

该任务与爬取/上传/索引任务相互独立，由前端手动启动；中纪检/校纪检目录
复用现有知识库，并把文件补登记进当前版本索引，保持与现有系统兼容。
"""
from __future__ import annotations

import copy
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from crawler_state import SOURCES, CrawlerState
from ragflow_kb_uploader import RagflowKbUploader

SUPPORTED_SUFFIXES = {
    ".pdf",
    ".doc",
    ".docx",
    ".txt",
    ".md",
    ".xlsx",
    ".xls",
    ".csv",
    ".pptx",
    ".ppt",
}
SOURCE_MARKERS = (
    ("中纪检", "ccdi"),
    ("校纪检", "bit"),
    ("党办规范", "dzb"),
)
SOURCE_LABELS = {"ccdi": "中纪检", "bit": "校纪检", "dzb": "党办规范"}
ACTIVE_STATUSES = {"RUNNING", "UNSTART", "PENDING", "RETRY"}


def _now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def _file_info(path: Path) -> dict[str, str]:
    """从备份文件名提取标题、分类、日期；兼容 [分类][年份] 与 _YYYYMMDD 命名。"""
    stem = path.stem
    name_category = ""
    name_year = ""
    match = re.match(r"^\[([^\]]+)\]\[(\d{4})\]\s*(.+)$", stem)
    if match:
        name_category, name_year, stem = match.groups()
    if not name_year:
        year_tag = re.match(r"^\[((?:19|20)\d{2})\]\s*(.+)$", stem)
        if year_tag:
            name_year, stem = year_tag.groups()
    day_match = re.search(
        r"_((?:19|20)\d{2})(\d{2})(\d{2})(?:_\d+)?$", path.stem
    )
    year_match = re.search(r"_((?:19|20)\d{2})(?:_\d+)?$", path.stem)
    stem = re.sub(r"_((?:19|20)\d{2})(\d{2})(\d{2})(?:_\d+)?$", "", stem)
    stem = re.sub(r"_((?:19|20)\d{2})(?:_\d+)?$", "", stem)
    stem = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", stem)
    title = stem.strip() or path.stem
    publish_date = ""
    precision = ""
    if day_match:
        publish_date = "-".join(day_match.groups())
        precision = "day"
    elif name_year:
        publish_date = name_year
        precision = "year"
    elif year_match:
        publish_date = year_match.group(1)
        precision = "year"
    return {
        "title": title,
        "name_category": name_category,
        "publish_date": publish_date,
        "date_precision": precision,
    }


def _detect_source(rel: Path) -> str:
    joined = "/".join(rel.parts)
    for marker, source in SOURCE_MARKERS:
        if marker in joined:
            return source
    return ""


def _safe_dataset_name(value: str) -> str:
    text = re.sub(r'[<>:"/\\|?*]+', "-", str(value or "")).strip(" .-")
    return text[:60] or "备份目录"


class BackupMigrationController:
    """独立线程执行备份目录迁移，不占用 JobController 的爬取/上传状态。"""

    def __init__(self, controller: Any):
        self._job = controller
        self.state: CrawlerState = controller.state
        self.config: dict[str, Any] = controller.config
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._plan: list[dict[str, Any]] = []
        self._status: dict[str, Any] = self._empty_status()

    @staticmethod
    def _empty_status() -> dict[str, Any]:
        return {
            "running": False,
            "stopping": False,
            "root": "",
            "started_at": None,
            "finished_at": None,
            "message": "空闲",
            "error": "",
            "total_dirs": 0,
            "done_dirs": 0,
            "total_files": 0,
            "uploaded": 0,
            "skipped": 0,
            "parsed": 0,
            "failed": 0,
            "active_parsing": 0,
            "max_parsing": 30,
            "dirs": [],
        }

    def _update(self, **fields: Any) -> None:
        with self._lock:
            self._status.update(fields)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._status)

    def _max_parsing(self) -> int:
        upload = self.config.get("upload", {}) or {}
        try:
            value = int(upload.get("max_parsing_documents", 30) or 30)
        except (TypeError, ValueError):
            value = 30
        return max(1, min(30, value))

    def _poll_seconds(self) -> float:
        upload = self.config.get("upload", {}) or {}
        try:
            value = float(upload.get("parse_poll_seconds", 10) or 10)
        except (TypeError, ValueError):
            value = 10.0
        return max(1.0, min(60.0, value))

    def _retry_rounds(self) -> int:
        upload = self.config.get("upload", {}) or {}
        try:
            value = int(upload.get("parse_retry_rounds", 3) or 0)
        except (TypeError, ValueError):
            value = 0
        return max(0, min(3, value))

    def _dataset_defaults(self, source: str) -> tuple[str, str]:
        rag = self.config.get("ragflow", {}) or {}
        if source == "ccdi":
            return (
                str(rag.get("dataset_name_ccdi") or "中纪检"),
                str(rag.get("dataset_id_ccdi") or ""),
            )
        if source == "bit":
            return (
                str(rag.get("dataset_name_bit") or "校纪检"),
                str(rag.get("dataset_id_bit") or ""),
            )
        if source == "dzb":
            return (
                str(rag.get("dataset_name_dzb") or "党办规范性文件"),
                str(rag.get("dataset_id_dzb") or ""),
            )
        return "", ""

    def _list_files(self, directory: Path) -> list[Path]:
        result: list[Path] = []
        try:
            for path in directory.rglob("*"):
                if not path.is_file():
                    continue
                if path.name.startswith("~$"):
                    continue
                if path.suffix.lower() not in SUPPORTED_SUFFIXES:
                    continue
                result.append(path)
        except OSError:
            return []
        return sorted(result, key=lambda p: str(p).lower())

    def _build_plan(self, root: Path) -> list[dict[str, Any]]:
        plan: list[dict[str, Any]] = []
        used_names: set[str] = set()
        try:
            seconds = sorted(
                (p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=lambda p: p.name.lower(),
            )
        except OSError as exc:
            raise ValueError(f"读取文件夹失败：{exc}") from exc

        for second in seconds:
            try:
                thirds = sorted(
                    (
                        p
                        for p in second.iterdir()
                        if p.is_dir() and not p.name.startswith(".")
                    ),
                    key=lambda p: p.name.lower(),
                )
            except OSError:
                thirds = []
            if thirds:
                leaves = thirds
            else:
                leaves = [second] if self._list_files(second) else []
            for leaf in leaves:
                rel = leaf.relative_to(root)
                source = _detect_source(rel)
                files = self._list_files(leaf)
                if source:
                    dataset_name, configured_id = self._dataset_defaults(source)
                else:
                    dataset_name = ""
                    configured_id = ""
                if not dataset_name:
                    base = "备份-" + "-".join(rel.parts)
                    dataset_name = _safe_dataset_name(base)
                    candidate = dataset_name
                    index = 2
                    while candidate in used_names:
                        candidate = f"{dataset_name}-{index}"
                        index += 1
                    dataset_name = candidate
                used_names.add(dataset_name)
                plan.append(
                    {
                        "rel_path": rel.as_posix(),
                        "name": leaf.name,
                        "second": second.name,
                        "dataset_name": dataset_name,
                        "dataset_id": configured_id,
                        "source": source,
                        "files": files,
                        "total": len(files),
                    }
                )
        plan.sort(key=lambda item: (int(item["total"]), str(item["rel_path"]).lower()))
        for index, item in enumerate(plan):
            item["index"] = index
            item["status"] = "pending"
            item["message"] = ""
            item["uploaded"] = 0
            item["skipped"] = 0
            item["parsed"] = 0
            item["failed"] = 0
        return plan

    def _public_plan(self, plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for item in plan:
            result.append(
                {
                    "index": item["index"],
                    "rel_path": item["rel_path"],
                    "name": item["name"],
                    "second": item["second"],
                    "dataset_name": item["dataset_name"],
                    "dataset_id": item.get("dataset_id") or "",
                    "source": item["source"],
                    "total": item["total"],
                    "uploaded": item.get("uploaded", 0),
                    "skipped": item.get("skipped", 0),
                    "parsed": item.get("parsed", 0),
                    "failed": item.get("failed", 0),
                    "status": item.get("status", "pending"),
                    "message": item.get("message", ""),
                }
            )
        return result

    def scan(self, root_value: str) -> dict[str, Any]:
        with self._lock:
            if self._status["running"]:
                raise RuntimeError("备份迁移正在运行，不能重新扫描")
        raw = str(root_value or "").strip().strip('"')
        if not raw:
            raise ValueError("请填写服务器上的文件夹路径")
        root = Path(raw).expanduser()
        if not root.exists():
            raise ValueError(f"文件夹不存在：{root}")
        if not root.is_dir():
            raise ValueError(f"不是文件夹：{root}")
        root = root.resolve()
        plan = self._build_plan(root)
        if not plan:
            raise ValueError(
                "没有找到可迁移的三级目录（支持 PDF/Word/TXT/Excel/PPT 等文件）"
            )
        with self._lock:
            self._plan = plan
            self._status["root"] = str(root)
            self._status["total_dirs"] = len(plan)
            self._status["total_files"] = sum(item["total"] for item in plan)
            if not self._status["running"]:
                self._status["error"] = ""
                self._status["done_dirs"] = 0
                self._status["uploaded"] = 0
                self._status["skipped"] = 0
                self._status["parsed"] = 0
                self._status["failed"] = 0
                self._status["active_parsing"] = 0
                self._status["dirs"] = self._public_plan(plan)
                self._status["message"] = (
                    f"扫描到 {len(plan)} 个目录、{self._status['total_files']} 个文件"
                )
        return {
            "root": str(root),
            "total_dirs": len(plan),
            "total_files": sum(item["total"] for item in plan),
            "dirs": self._public_plan(plan),
        }

    def start(self, root_value: str) -> dict[str, Any]:
        with self._lock:
            if self._status["running"]:
                raise RuntimeError("备份迁移正在运行")
        scan_result = self.scan(root_value)
        root = Path(scan_result["root"])
        with self._lock:
            plan = self._plan
            self._stop.clear()
            self._status = {
                **self._empty_status(),
                "running": True,
                "root": str(root),
                "started_at": _now_iso(),
                "total_dirs": len(plan),
                "total_files": sum(item["total"] for item in plan),
                "max_parsing": self._max_parsing(),
                "dirs": self._public_plan(plan),
                "message": "正在启动备份迁移…",
            }
            self._thread = threading.Thread(
                target=self._run, args=(root, plan), daemon=True, name="backup-migration"
            )
            self._thread.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._status["running"]:
                return copy.deepcopy(self._status)
            self._status["stopping"] = True
            self._status["message"] = "正在停止备份迁移…"
        self._stop.set()
        return self.status()

    def _set_dir(self, plan_index: int, **fields: Any) -> None:
        with self._lock:
            if 0 <= plan_index < len(self._plan):
                item = self._plan[plan_index]
                item.update(fields)
                self._status["dirs"] = self._public_plan(self._plan)

    def _refresh_overall(self, active_count: int, **fields: Any) -> None:
        with self._lock:
            uploaded = sum(int(item.get("uploaded", 0)) for item in self._plan)
            skipped = sum(int(item.get("skipped", 0)) for item in self._plan)
            parsed = sum(int(item.get("parsed", 0)) for item in self._plan)
            failed = sum(int(item.get("failed", 0)) for item in self._plan)
            done_dirs = sum(
                1 for item in self._plan if item.get("status") == "done"
            )
            self._status.update(
                active_parsing=active_count,
                uploaded=uploaded,
                skipped=skipped,
                parsed=parsed,
                failed=failed,
                done_dirs=done_dirs,
                dirs=self._public_plan(self._plan),
                **fields,
            )

    def _sleep(self, seconds: float) -> bool:
        return not self._stop.wait(max(0.2, seconds))

    def _category_for(self, path: Path, source: str) -> str:
        root = Path(str(self._status.get("root") or ""))
        try:
            parts = list(path.relative_to(root).parts)
        except Exception:
            parts = []
        for marker, mark_source in SOURCE_MARKERS:
            if mark_source != source:
                continue
            for pos, part in enumerate(parts):
                if marker in part:
                    return "/".join(parts[pos + 1:-1])
        return ""

    def _run(self, root: Path, plan: list[dict[str, Any]]) -> None:
        max_parsing = self._max_parsing()
        poll_seconds = self._poll_seconds()
        retry_rounds = self._retry_rounds()
        active: dict[tuple[str, str], dict[str, Any]] = {}
        imported_sources: set[str] = set()
        key_by_path: dict[str, str] = {}
        try:
            rag = self.config.get("ragflow", {}) or {}
            base_url = str(rag.get("base_url") or "").rstrip("/")
            api_key = str(rag.get("api_key") or "")
            if not base_url or not api_key:
                raise RuntimeError("未配置 RAGFlow 地址或 API Key")
            uploader = RagflowKbUploader(base_url, api_key)
            chunk_method = str(rag.get("chunk_method") or "laws")
            chunk_token = int(rag.get("chunk_token_num") or 512)

            # 先把所有中纪检/校纪检 PDF 登记好，后续按文件复用 doc_key，避免逐目录重复扫描状态
            entries: list[dict[str, Any]] = []
            for plan_item in plan:
                if self._stop.is_set():
                    break
                source = str(plan_item.get("source") or "")
                if not source:
                    continue
                for path in plan_item.get("files") or []:
                    if path.suffix.lower() != ".pdf":
                        continue
                    info = _file_info(path)
                    entries.append(
                        {
                            "path": str(path),
                            "source": source,
                            "title": info["title"],
                            "category_path": self._category_for(path, source)
                            or info.get("name_category", ""),
                            "publish_date": info["publish_date"],
                            "date_precision": info["date_precision"],
                        }
                    )
            if entries:
                key_by_path = self.state.import_backup_files(
                    entries, rebuild_index=False
                )
                imported_sources.update(
                    str(item.get("source") or "")
                    for item in plan
                    if item.get("source")
                )

            for item in plan:
                if self._stop.is_set():
                    break
                index = int(item["index"])
                self._set_dir(index, status="running", message="准备中")
                self._refresh_overall(len(active), message=f"处理：{item['rel_path']}")
                try:
                    dataset_id = uploader.ensure_dataset_id(
                        item["dataset_name"],
                        str(item.get("dataset_id") or ""),
                        chunk_method=chunk_method,
                        chunk_token_num=chunk_token,
                    )
                    item["dataset_id"] = dataset_id
                    if item.get("source"):
                        self.config.setdefault("ragflow", {})[
                            f"dataset_id_{item['source']}"
                        ] = dataset_id
                except Exception as exc:
                    self._set_dir(
                        index,
                        status="error",
                        message=f"建立知识库失败：{type(exc).__name__}: {exc}",
                    )
                    continue
                try:
                    self._process_dir(
                        uploader,
                        item,
                        dataset_id,
                        active,
                        max_parsing,
                        poll_seconds,
                        retry_rounds,
                        key_by_path,
                    )
                except Exception as exc:
                    self._set_dir(
                        index,
                        status="error",
                        message=f"迁移失败：{type(exc).__name__}: {exc}",
                    )
                    self._refresh_overall(len(active))
            if not self._stop.is_set():
                self._refresh_overall(len(active), message="等待解析完成…")
                while active and not self._stop.is_set():
                    self._poll(
                        uploader,
                        active,
                        max_parsing,
                        retry_rounds,
                    )
                    if active:
                        self._sleep(poll_seconds)
            self._rebuild_imported_indexes(imported_sources)
            finished = _now_iso()
            if self._stop.is_set():
                for item in plan:
                    if item.get("status") in ("running", "uploading", "parsing"):
                        item["status"] = "stopped"
                with self._lock:
                    self._status.update(
                        running=False,
                        stopping=False,
                        finished_at=finished,
                        message="备份迁移已停止",
                        dirs=self._public_plan(self._plan),
                        active_parsing=len(active),
                    )
            else:
                for item in plan:
                    if item.get("status") not in ("error", "stopped"):
                        item["status"] = "done"
                with self._lock:
                    self._status.update(
                        running=False,
                        stopping=False,
                        finished_at=finished,
                        done_dirs=sum(
                            1 for item in plan if item.get("status") == "done"
                        ),
                        message="备份迁移完成",
                        dirs=self._public_plan(self._plan),
                        active_parsing=len(active),
                    )
        except Exception as exc:
            with self._lock:
                self._status.update(
                    running=False,
                    stopping=False,
                    finished_at=_now_iso(),
                    error=f"{type(exc).__name__}: {exc}",
                    message=f"备份迁移失败：{type(exc).__name__}: {exc}",
                    dirs=self._public_plan(self._plan),
                )

    def _process_dir(
        self,
        uploader: RagflowKbUploader,
        item: dict[str, Any],
        dataset_id: str,
        active: dict[tuple[str, str], dict[str, Any]],
        max_parsing: int,
        poll_seconds: float,
        retry_rounds: int,
        key_by_path: dict[str, str],
    ) -> None:
        index = int(item["index"])
        files: list[Path] = list(item.get("files") or [])

        try:
            remote_docs = uploader.list_document_objects(dataset_id)
        except Exception:
            remote_docs = []
        remote_by_name = {
            str(doc.get("name") or ""): doc
            for doc in remote_docs
            if isinstance(doc, dict) and doc.get("name") and doc.get("id")
        }

        missing: list[Path] = []
        for path in files:
            doc = remote_by_name.get(path.name)
            if not doc:
                missing.append(path)
                continue
            doc_id = str(doc.get("id") or "")
            doc_key = key_by_path.get(str(path))
            status = str(doc.get("run") or "").upper()
            item["skipped"] += 1
            if doc_key:
                self.state.mark_uploaded_many(
                    [
                        {
                            "doc_key": doc_key,
                            "dataset_id": dataset_id,
                            "ragflow_document_id": doc_id,
                        }
                    ]
                )
            if status == "DONE":
                item["parsed"] += 1
                if doc_key:
                    self.state.set_document_parse_states(
                        {doc_key: {"status": "DONE", "ragflow_document_id": doc_id}}
                    )
            elif status in ("FAIL", "CANCEL"):
                item["failed"] += 1
                if doc_key:
                    self.state.set_document_parse_states(
                        {doc_key: {"status": status, "ragflow_document_id": doc_id}}
                    )
            else:
                if status in ("", "UNSTART"):
                    if not self._wait_for_slot(
                        uploader, active, max_parsing, poll_seconds, retry_rounds
                    ):
                        return
                    try:
                        uploader.start_parsing(dataset_id, [doc_id])
                    except Exception:
                        item["failed"] += 1
                        continue
                active[(dataset_id, doc_id)] = {
                    "dataset_id": dataset_id,
                    "document_id": doc_id,
                    "doc_key": doc_key,
                    "dir_index": index,
                    "attempts": 0,
                    "status": status or "UNSTART",
                }
        self._set_dir(
            index,
            status="uploading",
            uploaded=item["uploaded"],
            skipped=item["skipped"],
            parsed=item["parsed"],
            failed=item["failed"],
            message=f"已有 {item['skipped']} 个，待上传 {len(missing)} 个",
        )

        while missing and not self._stop.is_set():
            if not self._wait_for_slot(
                uploader, active, max_parsing, poll_seconds, retry_rounds
            ):
                return
            slots = max_parsing - len(active)
            batch = missing[:slots]
            if not batch:
                continue
            try:
                uploaded_docs = uploader.upload_documents_detailed(
                    dataset_id, [str(path) for path in batch]
                )
            except Exception as exc:
                for path in batch:
                    item["failed"] += 1
                item["message"] = f"上传失败：{type(exc).__name__}: {exc}"
                missing = missing[len(batch):]
                continue
            by_name = {
                str(doc.get("name") or ""): doc
                for doc in uploaded_docs
                if isinstance(doc, dict) and doc.get("id")
            }
            if len(by_name) < len(batch):
                # 某些 RAGFlow 版本上传成功但响应没有文档 ID，按文件名回查一次
                try:
                    for doc in uploader.list_document_objects(dataset_id):
                        if not isinstance(doc, dict) or not doc.get("id"):
                            continue
                        name = str(doc.get("name") or "")
                        if name:
                            by_name.setdefault(name, doc)
                except Exception:
                    pass
            upload_updates = []
            parse_ids: list[str] = []
            for path in batch:
                doc = by_name.get(path.name)
                if not doc:
                    item["failed"] += 1
                    continue
                doc_id = str(doc.get("id") or "")
                item["uploaded"] += 1
                doc_key = key_by_path.get(str(path))
                if doc_key:
                    upload_updates.append(
                        {
                            "doc_key": doc_key,
                            "dataset_id": dataset_id,
                            "ragflow_document_id": doc_id,
                        }
                    )
                active[(dataset_id, doc_id)] = {
                    "dataset_id": dataset_id,
                    "document_id": doc_id,
                    "doc_key": doc_key,
                    "dir_index": index,
                    "attempts": 0,
                    "status": "UNSTART",
                }
                parse_ids.append(doc_id)
            if upload_updates:
                self.state.mark_uploaded_many(upload_updates)
            if parse_ids:
                try:
                    uploader.start_parsing(dataset_id, parse_ids)
                except Exception as exc:
                    item["message"] = f"启动解析失败：{type(exc).__name__}: {exc}"
                    for doc_id in parse_ids:
                        key = (dataset_id, doc_id)
                        if key in active:
                            active[key]["status"] = "FAIL"
            missing = missing[len(batch):]
            self._set_dir(
                index,
                status="uploading",
                uploaded=item["uploaded"],
                skipped=item["skipped"],
                parsed=item["parsed"],
                failed=item["failed"],
                message=f"已上传 {item['uploaded']} 个，解析中 {len(active)} 个",
            )
            self._refresh_overall(len(active))

        if self._stop.is_set():
            return
        item["upload_finished"] = True
        if active:
            self._set_dir(index, status="parsing", message="等待解析完成")
        else:
            self._set_dir(index, status="done", message="完成")
        self._mark_finished_dirs(active)

    def _mark_finished_dirs(
        self, active: dict[tuple[str, str], dict[str, Any]]
    ) -> None:
        active_dirs = {
            int(entry.get("dir_index", -1)) for entry in active.values()
        }
        with self._lock:
            changed = False
            for item in self._plan:
                if (
                    item.get("upload_finished")
                    and item.get("status") in ("uploading", "parsing")
                    and int(item.get("index", -1)) not in active_dirs
                ):
                    item["status"] = "done"
                    item["message"] = "完成"
                    changed = True
            if changed:
                self._status["dirs"] = self._public_plan(self._plan)

    def _poll(
        self,
        uploader: RagflowKbUploader,
        active: dict[tuple[str, str], dict[str, Any]],
        max_parsing: int,
        retry_rounds: int,
    ) -> None:
        if not active:
            return
        by_dataset: dict[str, list[str]] = {}
        for dataset_id, doc_id in active:
            by_dataset.setdefault(dataset_id, []).append(doc_id)
        state_updates: dict[str, dict[str, Any]] = {}
        for dataset_id, doc_ids in by_dataset.items():
            try:
                docs = uploader.list_document_objects(dataset_id)
            except Exception:
                continue
            status_by_id = {
                str(doc.get("id") or ""): str(doc.get("run") or "").upper()
                for doc in docs
                if isinstance(doc, dict) and doc.get("id")
            }
            for doc_id in doc_ids:
                key = (dataset_id, doc_id)
                entry = active.get(key)
                if entry is None:
                    continue
                dir_index = int(entry.get("dir_index", -1))
                status = status_by_id.get(doc_id, "")
                if not status:
                    entry["missing_polls"] = int(entry.get("missing_polls") or 0) + 1
                    if entry["missing_polls"] < 3:
                        continue
                    active.pop(key, None)
                    with self._lock:
                        if 0 <= dir_index < len(self._plan):
                            self._plan[dir_index]["failed"] += 1
                    if entry.get("doc_key"):
                        state_updates[entry["doc_key"]] = {
                            "status": "FAIL",
                            "ragflow_document_id": doc_id,
                        }
                    continue
                if status == "DONE":
                    active.pop(key, None)
                    with self._lock:
                        if 0 <= dir_index < len(self._plan):
                            self._plan[dir_index]["parsed"] += 1
                    if entry.get("doc_key"):
                        state_updates[entry["doc_key"]] = {
                            "status": "DONE",
                            "ragflow_document_id": doc_id,
                        }
                elif status in ("FAIL", "CANCEL"):
                    attempts = int(entry.get("attempts") or 0)
                    if status == "FAIL" and attempts < retry_rounds:
                        entry["attempts"] = attempts + 1
                        try:
                            uploader.start_parsing(dataset_id, [doc_id])
                            entry["status"] = "RETRY"
                            continue
                        except Exception:
                            pass
                    active.pop(key, None)
                    with self._lock:
                        if 0 <= dir_index < len(self._plan):
                            self._plan[dir_index]["failed"] += 1
                    if entry.get("doc_key"):
                        state_updates[entry["doc_key"]] = {
                            "status": status,
                            "ragflow_document_id": doc_id,
                        }
                else:
                    entry["status"] = status
        if state_updates:
            self.state.set_document_parse_states(state_updates)
        self._mark_finished_dirs(active)
        self._refresh_overall(len(active))

    def _wait_for_slot(
        self,
        uploader: RagflowKbUploader,
        active: dict[tuple[str, str], dict[str, Any]],
        max_parsing: int,
        poll_seconds: float,
        retry_rounds: int,
    ) -> bool:
        while len(active) >= max_parsing and not self._stop.is_set():
            self._poll(uploader, active, max_parsing, retry_rounds)
            if len(active) >= max_parsing:
                self._refresh_overall(
                    len(active), message=f"解析窗口已满（{len(active)}/{max_parsing}），等待…"
                )
                if not self._sleep(poll_seconds):
                    return False
        return not self._stop.is_set()

    def _rebuild_imported_indexes(self, sources: set[str]) -> None:
        for source in sorted(sources):
            try:
                self.state.rebuild_source_version_index(
                    source, ready=True, reason="备份文件迁移"
                )
                meta = self.state.snapshot().get("version_index_meta") or {}
                source_meta = (meta.get("sources") or {}).get(source) or {}
                if int(source_meta.get("missing") or 0) == 0:
                    self.state.set_maintenance_flag(source, True)
            except Exception:
                continue
