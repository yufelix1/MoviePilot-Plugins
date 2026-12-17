import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.chain.storage import StorageChain
from app.schemas import FileItem
from app.sdk import scheduler as scheduler_sdk
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase


class AB115Helper(_PluginBase):
    """AutoBangumi 联动 MoviePilot 自动化上传 115 网盘插件（V3）。"""

    plugin_name = "AB115助手"
    plugin_desc = "AutoBangumi 联动 MoviePilot 自动化管理 115 网盘。"
    plugin_icon = "https://raw.githubusercontent.com/yufelix1/MoviePilot-Plugins/main/icons/AutoBangumi.png"
    plugin_version = "3.0.0"
    plugin_author = "yufelix"
    plugin_config_prefix = "ab115helper_"
    author_url = "https://github.com/yufelix1"
    plugin_order = 51
    auth_level = 1

    # 定时任务 Cron 表达式（代码常量，按需直接修改代码调整定时周期）
    SCHEDULE_CRON: str = "5,35 * * * *"
    # 宿主一次性任务 ID
    ONCE_JOB_ID: str = "upload_once"
    # 单次定时任务最多读取的待处理记录数
    BATCH_SIZE: int = 20
    # 默认 115 存储标识
    DEFAULT_STORAGE: str = "u115"
    # 待处理记录数据表名
    TABLE_NAME: str = "organized_files"
    # SQLite 连接与锁等待超时时间（秒）
    SQLITE_TIMEOUT: int = 10

    # 运行时配置状态
    _enabled: bool = False
    _onlyonce: bool = False
    _db_path: str = ""
    _upload_dir: str = ""
    _path: str = ""
    _path_mappings: List[Tuple[str, str]] = []
    _scheduler: Optional[BackgroundScheduler] = None
    _lock: Optional[threading.Lock] = None

    def init_plugin(self, config: dict = None) -> None:
        """根据配置初始化插件运行状态、路径映射与一次性立即执行任务。"""
        self.stop_service()
        self._enabled = False
        self._onlyonce = False
        self._db_path = ""
        self._upload_dir = ""
        self._path = ""
        self._path_mappings = []

        if not config:
            return

        self._enabled = bool(config.get("enabled"))
        self._onlyonce = bool(config.get("onlyonce"))
        self._db_path = str(config.get("db_path") or "").strip()
        self._upload_dir = self._normalize_remote_dir(str(config.get("upload_dir") or ""))
        self._path = str(config.get("path") or "")
        self._path_mappings = self._parse_path_mappings(self._path)

        if self._onlyonce:
            self._onlyonce = False
            self.update_config(self._current_config())
            self._schedule_once()

    def get_state(self) -> bool:
        """返回插件当前启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """当前插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """当前插件不注册后端 API。"""
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """按代码常量 SCHEDULE_CRON 注册插件定时上传服务。"""
        if not self.get_state():
            return []

        try:
            trigger = CronTrigger.from_crontab(self.SCHEDULE_CRON)
        except Exception as err:
            logger.error(
                f"定时服务注册失败，SCHEDULE_CRON={self.SCHEDULE_CRON!r} 无效：{err}"
            )
            return []

        return [
            {
                "id": f"{self.__class__.__name__}.Upload",
                "name": f"{self.plugin_name}定时上传",
                "trigger": trigger,
                "func": self.run_upload,
                "kwargs": {},
            }
        ]

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回 Vuetify JSON 配置表单与默认配置模型。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即运行一次",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "db_path",
                                            "label": "数据库路径",
                                            "placeholder": "/organized-records/data.db",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "upload_dir",
                                            "label": "115 上传目录",
                                            "hint": "MoviePilot 115 网盘目标目录路径，上传时保留映射后的相对子目录",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "path",
                                            "rows": "3",
                                            "label": "路径映射（AB路径:MoviePilot路径，每行一条）",
                                            "placeholder": "/downloads/Bangumi:/media/Bangumi",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "db_path": "",
            "upload_dir": "",
            "path": "",
        }

    def get_page(self) -> Optional[List[dict]]:
        """当前插件不提供详情页。"""
        return None

    def stop_service(self) -> None:
        """取消宿主一次性任务并释放回退调度器资源。"""
        remove_once_job = getattr(scheduler_sdk, "remove_plugin_once_job", None)
        if callable(remove_once_job):
            try:
                remove_once_job(self.__class__.__name__, self.ONCE_JOB_ID)
            except Exception as err:
                logger.debug(f"取消一次性任务失败：{err}")

        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as err:
            logger.error(f"停止后台服务失败：{err}")

    def run_upload(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行一次批量读取待处理记录、上传至 115 并更新数据库状态的任务。"""
        lock = self._get_lock()
        if not lock.acquire(blocking=False):
            logger.warning("上一次上传任务仍在运行，跳过本次执行")
            return {"status": "busy"}

        try:
            return self._execute_upload(now=now)
        finally:
            lock.release()

    def _get_lock(self) -> threading.Lock:
        """延迟获取实例级互斥锁，避免绕过 __init__ 初始化时锁缺失。"""
        if self._lock is None:
            self._lock = threading.Lock()
        return self._lock

    def _current_config(self) -> Dict[str, Any]:
        """构造当前插件配置字典快照。"""
        return {
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "db_path": self._db_path,
            "upload_dir": self._upload_dir,
            "path": self._path,
        }

    def _schedule_once(self) -> None:
        """优先通过宿主调度器注册一次性立即执行任务，必要时回退本地调度器。"""
        add_once_job = getattr(scheduler_sdk, "add_plugin_once_job", None)
        if callable(add_once_job):
            logger.info("已触发立即运行一次，预计 3 秒后执行")
            accepted = add_once_job(
                self.__class__.__name__,
                self.ONCE_JOB_ID,
                self.run_upload,
                f"{self.plugin_name}立即上传",
                delay_seconds=3,
            )
            if not accepted:
                logger.warning("宿主调度器未就绪，本次立即运行一次未能注册")
            return

        self._scheduler = BackgroundScheduler(timezone=settings.TZ)
        run_date = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
        logger.info("已触发立即运行一次，预计 3 秒后执行")
        self._scheduler.add_job(
            func=self.run_upload,
            trigger="date",
            run_date=run_date,
            id=f"{self.__class__.__name__}.Once",
            name=f"{self.plugin_name}立即上传",
        )
        if self._scheduler.get_jobs():
            self._scheduler.start()

    def _execute_upload(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行核心上传流程并返回本次运行统计摘要。"""
        run_dt = now or datetime.now()
        summary: Dict[str, Any] = {
            "status": "ok",
            "run_time": run_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "fetched": 0,
            "uploaded": 0,
            "skipped": 0,
            "failed": 0,
        }

        missing_configs: List[str] = []
        if not self._db_path:
            missing_configs.append("数据库路径")
        if not self._upload_dir:
            missing_configs.append("115 上传目录")
        if not self._path_mappings:
            missing_configs.append("路径映射")
        if missing_configs:
            logger.error(f"配置不完整，无法上传文件，请设置{'、'.join(missing_configs)}")
            summary["status"] = "invalid_config"
            return summary

        db_path = Path(self._db_path)
        if not db_path.is_file():
            logger.error(f"数据库文件不存在：{db_path}")
            summary["status"] = "db_not_found"
            return summary

        logger.info("开始检查待上传的文件 ...")
        try:
            pending_paths = self._fetch_pending_file_paths(db_path, self.BATCH_SIZE)
        except sqlite3.Error as err:
            logger.error(f"读取待上传文件失败：{err}")
            summary["status"] = "db_error"
            return summary

        total = len(pending_paths)
        summary["fetched"] = total
        if not pending_paths:
            logger.info("没有待上传的文件")
            return summary

        logger.info(f"开始上传队列处理，当前共 {total} 个文件 ...")

        storage_chain = StorageChain()
        dir_cache: Dict[str, FileItem] = {}

        for db_file_path in pending_paths:
            mapped = self._map_file_path(db_file_path)
            if not mapped:
                logger.warning(f"{db_file_path} 未匹配到路径映射，跳过上传")
                summary["skipped"] += 1
                continue

            local_path, rel_path = mapped
            if not local_path.is_file():
                logger.warning(f"{local_path} 文件不存在，跳过上传")
                summary["skipped"] += 1
                continue

            logger.info(f"正在上传 {local_path.name} ...")

            target_dir_posix = self._build_remote_dir_path(self._upload_dir, rel_path)
            remote_file_posix = str(PurePosixPath(target_dir_posix) / local_path.name)
            target_dir_item = self._ensure_remote_dir(
                storage_chain=storage_chain,
                target_dir_posix=target_dir_posix,
                dir_cache=dir_cache,
            )
            if not target_dir_item:
                logger.error(
                    f"{local_path.name} 上传失败：无法定位或创建目录 "
                    f"【{self.DEFAULT_STORAGE}】{target_dir_posix}"
                )
                summary["failed"] += 1
                continue

            target_storage = getattr(target_dir_item, "storage", None) or self.DEFAULT_STORAGE
            logger.info(
                f"正在上传文件：{local_path} 到 【{target_storage}】{remote_file_posix}"
            )

            try:
                uploaded_item = storage_chain.upload_file(
                    target_dir_item,
                    local_path,
                    local_path.name,
                )
            except Exception as err:
                logger.error(f"{local_path.name} 上传失败：{err}")
                summary["failed"] += 1
                continue

            if not uploaded_item:
                logger.error(f"{local_path.name} 上传失败：115 未返回文件信息")
                summary["failed"] += 1
                continue

            updated_at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
            try:
                updated_rows = self._mark_record_uploaded(db_path, db_file_path, updated_at)
            except sqlite3.Error as err:
                logger.error(
                    f"{local_path.name} 已上传至 【{target_storage}】{remote_file_posix}，"
                    f"但更新数据库状态失败：{err}"
                )
                summary["failed"] += 1
                continue

            if updated_rows <= 0:
                logger.error(
                    f"{local_path.name} 已上传至 【{target_storage}】{remote_file_posix}，"
                    "但数据库未匹配到该记录"
                )
                summary["failed"] += 1
                continue

            summary["uploaded"] += 1
            logger.info(f"{local_path.name} 上传完成")

        logger.info(
            f"上传队列处理完成，共 {summary['fetched']} 个文件，"
            f"成功 {summary['uploaded']} 个，"
            f"跳过 {summary['skipped']} 个，"
            f"失败 {summary['failed']} 个"
        )
        return summary

    def _connect_sqlite(self, db_path: Path) -> sqlite3.Connection:
        """打开 SQLite 数据库连接并配置锁等待超时。"""
        conn = sqlite3.connect(str(db_path), timeout=self.SQLITE_TIMEOUT)
        conn.execute(f"PRAGMA busy_timeout = {self.SQLITE_TIMEOUT * 1000}")
        return conn

    def _fetch_pending_file_paths(self, db_path: Path, limit: int) -> List[str]:
        """读取数据库中最早的待处理记录，仅返回 file_path 字段列表。"""
        sql = (
            f"SELECT file_path FROM {self.TABLE_NAME} "
            "WHERE status = 0 "
            "ORDER BY created_at ASC, rowid ASC "
            "LIMIT ?"
        )
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.execute(sql, (limit,))
            return [str(row[0]) for row in cursor.fetchall() if row and row[0]]
        finally:
            conn.close()

    def _mark_record_uploaded(
        self, db_path: Path, file_path: str, updated_at: str
    ) -> int:
        """将指定记录标记为已上传（status=1）并更新 updated_at 字段。"""
        sql = (
            f"UPDATE {self.TABLE_NAME} "
            "SET status = 1, updated_at = ? "
            "WHERE file_path = ?"
        )
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.execute(sql, (updated_at, file_path))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()

    def _parse_path_mappings(self, raw_text: str) -> List[Tuple[str, str]]:
        """解析多行「AB路径:MoviePilot路径」配置并按源路径前缀长度降序排列。"""
        mappings: List[Tuple[str, str]] = []
        if not raw_text:
            return mappings

        for line_no, raw_line in enumerate(str(raw_text).splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                logger.warning(f"路径映射第 {line_no} 行格式无效，缺少冒号分隔符：{line}")
                continue

            src_raw, dst_raw = line.split(":", 1)
            src_prefix = self._normalize_prefix(src_raw)
            dst_prefix = self._normalize_prefix(dst_raw)
            if not src_prefix or not dst_prefix:
                logger.warning(
                    f"路径映射第 {line_no} 行格式无效，AB 路径或 MoviePilot 路径为空：{line}"
                )
                continue
            mappings.append((src_prefix, dst_prefix))

        # 最长前缀优先，避免子目录映射被父目录规则抢先命中
        mappings.sort(key=lambda item: len(item[0]), reverse=True)
        return mappings

    @staticmethod
    def _normalize_prefix(raw_path: str) -> str:
        """规范化路径前缀，统一使用正斜杠并去除多余末尾斜杠。"""
        text = str(raw_path or "").strip().replace("\\", "/")
        if not text:
            return ""
        if text == "/":
            return "/"
        return text.rstrip("/")

    @staticmethod
    def _normalize_remote_dir(raw_dir: str) -> str:
        """规范化 115 上传目录路径，确保以斜杠开头且无多余尾部斜杠。"""
        text = str(raw_dir or "").strip().replace("\\", "/")
        if not text:
            return ""
        if not text.startswith("/"):
            text = f"/{text}"
        if text == "/":
            return "/"
        return text.rstrip("/")

    def _map_file_path(self, db_file_path: str) -> Optional[Tuple[Path, PurePosixPath]]:
        """将数据库中的 AB 路径转换为 MoviePilot 本地路径，并返回相对子路径。"""
        normalized_src = str(db_file_path or "").strip().replace("\\", "/")
        if not normalized_src:
            return None

        for ab_prefix, mp_prefix in self._path_mappings:
            rel_str: Optional[str] = None
            if ab_prefix == "/":
                if normalized_src.startswith("/"):
                    rel_str = normalized_src.lstrip("/")
            elif normalized_src == ab_prefix:
                rel_str = ""
            elif normalized_src.startswith(f"{ab_prefix}/"):
                rel_str = normalized_src[len(ab_prefix) + 1 :]

            if rel_str is None:
                continue

            rel_path = PurePosixPath(rel_str)
            if not rel_str or rel_path.name == "":
                return None

            local_posix = (
                f"/{rel_str}" if mp_prefix == "/" else f"{mp_prefix}/{rel_str}"
            )
            return Path(local_posix), rel_path

        return None

    @staticmethod
    def _build_remote_dir_path(upload_dir: str, rel_path: PurePosixPath) -> str:
        """根据 115 上传根目录与映射后的相对路径拼装目标 115 目录路径。"""
        base = PurePosixPath(upload_dir)
        rel_parent = rel_path.parent
        if str(rel_parent) in ("", "."):
            return str(base)
        return str(base / rel_parent)

    def _ensure_remote_dir(
        self,
        storage_chain: StorageChain,
        target_dir_posix: str,
        dir_cache: Dict[str, FileItem],
    ) -> Optional[FileItem]:
        """定位 115 目标目录，不存在时自最深已存在祖先起逐级创建。"""
        normalized_target = self._normalize_remote_dir(target_dir_posix)
        if not normalized_target:
            return None

        cached = dir_cache.get(normalized_target)
        if cached:
            return cached

        existing = self._safe_get_remote_dir(storage_chain, normalized_target)
        if existing:
            dir_cache[normalized_target] = existing
            return existing

        if normalized_target == "/":
            root_item = FileItem(
                storage=self.DEFAULT_STORAGE,
                type="dir",
                fileid="0",
                path="/",
                name="/",
            )
            dir_cache["/"] = root_item
            return root_item

        # 自深向浅查找最近已存在的祖先目录，减少对根目录的列举开销
        target_pure = PurePosixPath(normalized_target)
        missing_segments: List[str] = []
        cursor_path = target_pure
        parent_item: Optional[FileItem] = None

        while str(cursor_path) != "/":
            missing_segments.append(cursor_path.name)
            cursor_path = cursor_path.parent
            cursor_str = str(cursor_path)
            if cursor_str in dir_cache:
                parent_item = dir_cache[cursor_str]
                break
            found = self._safe_get_remote_dir(storage_chain, cursor_str)
            if found:
                dir_cache[cursor_str] = found
                parent_item = found
                break

        if parent_item is None:
            parent_item = dir_cache.get("/") or self._safe_get_remote_dir(
                storage_chain, "/"
            )
            if parent_item is None:
                parent_item = FileItem(
                    storage=self.DEFAULT_STORAGE,
                    type="dir",
                    fileid="0",
                    path="/",
                    name="/",
                )
            dir_cache["/"] = parent_item

        current_item = parent_item
        current_path = cursor_path

        for segment in reversed(missing_segments):
            next_path = current_path / segment
            next_str = str(next_path)

            child_item = dir_cache.get(next_str)
            if not child_item:
                child_item = self._find_remote_subdir(
                    storage_chain, current_item, segment
                )
            if not child_item:
                create_err: Optional[Exception] = None
                try:
                    child_item = storage_chain.create_folder(current_item, segment)
                except Exception as err:
                    create_err = err
                    logger.debug(
                        f"创建目录 【{self.DEFAULT_STORAGE}】{next_str} 异常，尝试回查：{err}"
                    )
                    child_item = None

                if child_item:
                    logger.debug(f"已创建目录：【{self.DEFAULT_STORAGE}】{next_str}")
                else:
                    child_item = self._safe_get_remote_dir(
                        storage_chain, next_str
                    ) or self._find_remote_subdir(storage_chain, current_item, segment)

                if not child_item:
                    reason = create_err or "115 未返回目录信息"
                    logger.warning(
                        f"创建目录 【{self.DEFAULT_STORAGE}】{next_str} 失败：{reason}"
                    )
                    return None

            dir_cache[next_str] = child_item
            current_item = child_item
            current_path = next_path

        return current_item

    def _safe_get_remote_dir(
        self, storage_chain: StorageChain, dir_posix: str
    ) -> Optional[FileItem]:
        """安全获取 115 远程目录对象，路径不存在或非目录时返回 None。"""
        try:
            item = storage_chain.get_file_item(
                storage=self.DEFAULT_STORAGE, path=Path(dir_posix)
            )
        except Exception as err:
            logger.debug(
                f"查询目录 【{self.DEFAULT_STORAGE}】{dir_posix} 失败：{err}"
            )
            return None

        if item and getattr(item, "type", "dir") == "dir":
            return item
        return None

    def _find_remote_subdir(
        self, storage_chain: StorageChain, parent_item: FileItem, name: str
    ) -> Optional[FileItem]:
        """在指定 115 父目录下按名称查找直接子目录。"""
        try:
            entries = storage_chain.list_files(parent_item, recursion=False) or []
        except Exception as err:
            logger.debug(
                f"列举目录 【{self.DEFAULT_STORAGE}】{parent_item.path} 失败：{err}"
            )
            return None

        for entry in entries:
            if getattr(entry, "type", None) == "dir" and getattr(entry, "name", None) == name:
                return entry
        return None
