import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.chain.storage import StorageChain
from app.schemas import FileItem
from app.schemas.types import EventType
from app.sdk import scheduler as scheduler_sdk
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper


class AB115Helper(_PluginBase):
    """AutoBangumi 联动 MoviePilot 自动化上传 115 网盘插件（V3）。"""

    plugin_name = "AB115助手"
    plugin_desc = "AutoBangumi 联动 MoviePilot 自动化管理 115 网盘。"
    plugin_icon = "https://raw.githubusercontent.com/yufelix1/MoviePilot-Plugins/main/icons/AutoBangumi.png"
    plugin_version = "3.1.7"
    plugin_author = "yufelix"
    plugin_config_prefix = "ab115helper_"
    author_url = "https://github.com/yufelix1"
    plugin_order = 51
    auth_level = 1

    # 定时任务 Cron 表达式（代码常量，按需直接修改代码调整定时周期）
    SCHEDULE_CRON: str = "5,35 * * * *"
    # 宿主一次性任务 ID
    ONCE_JOB_ID: str = "upload_once"
    # 远程命令名称与动作标识
    COMMAND_NAME: str = "/ab"
    COMMAND_ACTION: str = "ab115helper_archive"
    # 单次定时任务最多读取的待处理记录数
    BATCH_SIZE: int = 20
    # 默认 115 存储标识
    DEFAULT_STORAGE: str = "u115"
    # 待处理记录数据表名
    TABLE_NAME: str = "organized_files"
    # SQLite 连接与锁等待超时时间（秒）
    SQLITE_TIMEOUT: int = 10
    # AutoBangumi REST API 请求超时时间（秒）
    HTTP_TIMEOUT: int = 15
    # 删种后等待下载器删除数据文件的最长时间与轮询间隔（秒），超时后仍只删除空目录
    DIR_CLEANUP_WAIT_SECONDS: float = 10
    DIR_CLEANUP_POLL_SECONDS: float = 0.5

    # 运行时配置状态
    _enabled: bool = False
    _onlyonce: bool = False
    _db_path: str = ""
    _upload_dir: str = ""
    _ab_url: str = ""
    _ab_token: str = ""
    _path: str = ""
    _path_mappings: List[Tuple[str, str]] = []
    _scheduler: Optional[BackgroundScheduler] = None
    _lock: Optional[threading.Lock] = None

    def init_plugin(self, config: dict = None) -> None:
        """根据配置初始化插件运行状态、AutoBangumi 接口配置、路径映射与一次性立即执行任务。"""
        self.stop_service()
        self._enabled = False
        self._onlyonce = False
        self._db_path = ""
        self._upload_dir = ""
        self._ab_url = ""
        self._ab_token = ""
        self._path = ""
        self._path_mappings = []

        if not config:
            return

        self._enabled = bool(config.get("enabled"))
        self._onlyonce = bool(config.get("onlyonce"))
        self._db_path = str(config.get("db_path") or "").strip()
        self._upload_dir = self._normalize_remote_dir(str(config.get("upload_dir") or ""))
        self._ab_url = self._normalize_ab_url(str(config.get("ab_url") or ""))
        self._ab_token = str(config.get("ab_token") or "").strip()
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
        """注册插件远程命令：按番剧名上传 115、归档、禁用 RSS 并清理种子。"""
        return [
            {
                "cmd": AB115Helper.COMMAND_NAME,
                "event": EventType.PluginAction,
                "desc": "AB115 番剧归档清理",
                "category": "",
                "data": {"action": AB115Helper.COMMAND_ACTION},
            }
        ]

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
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "ab_url",
                                            "label": "AB 地址",
                                            "placeholder": "http://127.0.0.1:7892",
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
                                            "model": "ab_token",
                                            "label": "AB Token",
                                            "placeholder": "AutoBangumi API Token",
                                            "type": "password",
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
            "ab_url": "",
            "ab_token": "",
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

    @eventmanager.register(EventType.PluginAction)
    def handle_command(self, event: Event) -> None:
        """响应 /ab <番剧名> 远程命令，执行上传、归档、禁用 RSS、删种及状态更新。"""
        if not event or not event.event_data:
            return
        event_data = event.event_data
        if event_data.get("action") != self.COMMAND_ACTION:
            return
        if not self.get_state():
            logger.warning("插件未启用，忽略 /ab 命令")
            return

        channel = event_data.get("channel")
        user = event_data.get("user")
        raw_arg = str(event_data.get("arg_str") or "").strip()
        bangumi_name = self._normalize_bangumi_name(raw_arg)
        if not bangumi_name:
            logger.warning("收到 /ab 命令但未提供番剧名称")
            self.post_message(
                channel=channel,
                title=f"{self.plugin_name}命令参数缺失",
                text=f"请指定番剧名称，例如：{self.COMMAND_NAME} JOJO的奇妙冒险",
                userid=user,
            )
            return

        if bangumi_name != raw_arg:
            logger.info(f"番剧名称已清洗：{raw_arg} -> {bangumi_name}")

        self.post_message(
            channel=channel,
            title=f"{self.plugin_name}开始处理",
            userid=user,
        )
        summary = self.run_bangumi_archive(bangumi_name)
        title, text = self._format_archive_reply(bangumi_name, summary)
        self.post_message(
            channel=channel,
            title=title,
            text=text,
            userid=user,
        )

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

    def run_bangumi_archive(
        self, bangumi_name: str, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """按番剧名称执行全量上传 115、AB 归档、禁用 RSS、删除种子与数据文件并标记 status=2。"""
        clean_name = self._normalize_bangumi_name(bangumi_name)
        lock = self._get_lock()
        if not lock.acquire(blocking=False):
            logger.warning(f"当前有任务正在运行，跳过番剧「{clean_name}」的归档清理")
            return {"status": "busy", "bangumi_name": clean_name}

        try:
            return self._execute_bangumi_archive(clean_name, now=now)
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
            "ab_url": self._ab_url,
            "ab_token": self._ab_token,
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

        self._upload_file_paths(
            db_path=db_path,
            file_paths=pending_paths,
            summary=summary,
            now=now,
            defer_failed=True,
        )
        return summary

    def _execute_bangumi_archive(
        self, bangumi_name: str, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """执行按番剧名上传 115、调用 AB 归档与禁用 RSS、删种删文件及写回 status=2 的完整流程。"""
        run_dt = now or datetime.now()
        summary: Dict[str, Any] = {
            "status": "ok",
            "bangumi_name": bangumi_name,
            "run_time": run_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "fetched": 0,
            "uploaded": 0,
            "already_uploaded": 0,
            "skipped": 0,
            "failed": 0,
            "archived_bangumi_ids": [],
            "disabled_rss_ids": [],
            "deleted_torrents": 0,
            "missing_torrents": 0,
            "updated_records": 0,
            "removed_dirs": 0,
            "error": "",
        }

        if not bangumi_name:
            summary["status"] = "invalid_args"
            summary["error"] = "番剧名称不能为空"
            logger.error(summary["error"])
            return summary

        missing_configs: List[str] = []
        if not self._db_path:
            missing_configs.append("数据库路径")
        if not self._upload_dir:
            missing_configs.append("115 上传目录")
        if not self._path_mappings:
            missing_configs.append("路径映射")
        if not self._ab_url:
            missing_configs.append("AB 地址")
        if not self._ab_token:
            missing_configs.append("AB Token")
        if missing_configs:
            summary["status"] = "invalid_config"
            summary["error"] = (
                f"配置不完整，无法处理番剧「{bangumi_name}」，请设置{'、'.join(missing_configs)}"
            )
            logger.error(summary["error"])
            return summary

        db_path = Path(self._db_path)
        if not db_path.is_file():
            summary["status"] = "db_not_found"
            summary["error"] = f"数据库文件不存在：{db_path}"
            logger.error(summary["error"])
            return summary

        logger.info(f"开始检查番剧「{bangumi_name}」待处理记录 ...")
        try:
            records = self._fetch_bangumi_records(db_path, bangumi_name)
        except sqlite3.Error as err:
            summary["status"] = "db_error"
            summary["error"] = f"读取番剧「{bangumi_name}」记录失败：{err}"
            logger.error(summary["error"])
            return summary

        summary["fetched"] = len(records)
        if not records:
            summary["status"] = "not_found"
            summary["error"] = f"未找到番剧「{bangumi_name}」的待处理记录"
            logger.info(summary["error"])
            return summary

        file_paths = [str(record["file_path"]) for record in records]
        # status=1 的记录此前已上传成功，本地文件不存在时无需重传，避免归档流程永久中止
        uploaded_paths = {
            str(record["file_path"]) for record in records if record.get("status") == 1
        }
        self._upload_file_paths(
            db_path=db_path,
            file_paths=file_paths,
            summary=summary,
            now=now,
            uploaded_paths=uploaded_paths,
        )

        if summary["failed"] > 0 or summary["skipped"] > 0:
            summary["status"] = "upload_incomplete"
            summary["error"] = (
                f"番剧「{bangumi_name}」上传阶段未全部完成"
                f"（成功 {summary['uploaded']}，跳过 {summary['skipped']}，失败 {summary['failed']}），"
                "已中止后续归档、禁用 RSS 与删种操作"
            )
            logger.error(summary["error"])
            return summary

        # 归档 AB 之前先确认种子所在下载器可用，离线时不执行任何归档与删种操作
        torrent_targets = self._collect_torrent_targets(records)
        located, missing, err_msg = self._locate_torrents(torrent_targets)
        if err_msg:
            summary["status"] = "downloader_unavailable"
            summary["error"] = f"{err_msg}，已中止番剧「{bangumi_name}」的归档、禁用 RSS 与删种操作"
            logger.error(summary["error"])
            return summary

        bangumi_ids = self._unique_ints(record.get("bangumi_id") for record in records)
        for bangumi_id in bangumi_ids:
            ok, err_msg = self._archive_bangumi(bangumi_id)
            if not ok:
                summary["status"] = "ab_archive_failed"
                summary["error"] = f"AutoBangumi 归档番剧 {bangumi_id} 失败：{err_msg}"
                logger.error(summary["error"])
                return summary
            summary["archived_bangumi_ids"].append(bangumi_id)

        rss_ids = self._unique_ints(record.get("rss_id") for record in records)
        if not rss_ids:
            logger.warning(f"番剧「{bangumi_name}」记录中未包含 rss_id，跳过禁用 RSS")
        for rss_id in rss_ids:
            ok, err_msg = self._disable_rss(rss_id)
            if not ok:
                summary["status"] = "ab_rss_disable_failed"
                summary["error"] = f"AutoBangumi 禁用 RSS {rss_id} 失败：{err_msg}"
                logger.error(summary["error"])
                return summary
            summary["disabled_rss_ids"].append(rss_id)

        ok, deleted_count, missing_count, err_msg = self._delete_torrents_with_files(
            located, missing
        )
        summary["deleted_torrents"] = deleted_count
        summary["missing_torrents"] = missing_count
        if not ok:
            summary["status"] = "delete_torrents_failed"
            summary["error"] = f"删除种子与数据文件失败：{err_msg}"
            logger.error(summary["error"])
            return summary

        updated_at = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        try:
            updated_rows = self._mark_records_archived(db_path, file_paths, updated_at)
        except sqlite3.Error as err:
            summary["status"] = "db_error"
            summary["error"] = f"更新番剧「{bangumi_name}」数据库状态为 2 失败：{err}"
            logger.error(summary["error"])
            return summary

        summary["updated_records"] = updated_rows
        if updated_rows <= 0:
            summary["status"] = "db_error"
            summary["error"] = f"更新番剧「{bangumi_name}」数据库状态为 2 时未匹配到记录"
            logger.error(summary["error"])
            return summary

        summary["removed_dirs"] = self._remove_empty_local_dirs(file_paths)

        missing_torrents = summary.get("missing_torrents", 0) or 0
        missing_suffix = f"（未找到 {missing_torrents} 个）" if missing_torrents > 0 else ""
        logger.info(
            f"番剧「{bangumi_name}」处理完成：上传 {summary['uploaded']} 个，"
            f"归档番剧 {summary['archived_bangumi_ids']}，"
            f"禁用 RSS {summary['disabled_rss_ids']}，"
            f"删除种子 {summary['deleted_torrents']} 个{missing_suffix}，"
            f"清理空目录 {summary['removed_dirs']} 个，"
            f"更新状态为 2 共 {summary['updated_records']} 条"
        )
        return summary

    def _remove_empty_local_dirs(self, db_file_paths: List[str]) -> int:
        """删种后自深向浅删除记录所在的空目录（如 Season 1 及番剧目录），路径映射目录及其上级永不删除，返回删除数量。"""
        # 所有路径映射的 MoviePilot 目录及其上级目录均受保护，即使为空也不删除
        protected: set[Path] = set()
        for _, mp_prefix in self._path_mappings:
            mp_root = self._resolve_local_dir(mp_prefix)
            if mp_root is None:
                continue
            protected.add(mp_root)
            protected.update(mp_root.parents)

        targets: List[Tuple[Path, Path]] = []
        for db_file_path in db_file_paths:
            mapped = self._map_file_path(db_file_path)
            if not mapped:
                continue
            local_path, rel_path = mapped
            # 含 . 或 .. 的相对路径可能越出映射目录，直接跳过
            if any(part in (".", "..") for part in rel_path.parts):
                logger.warning(f"{db_file_path} 含有相对路径片段，跳过空目录清理")
                continue
            mapping_root = local_path
            for _ in rel_path.parts:
                mapping_root = mapping_root.parent
            resolved_root = self._resolve_local_dir(str(mapping_root))
            if resolved_root is None:
                continue
            targets.append((local_path, resolved_root))
        if not targets:
            return 0

        # 下载器删除数据文件可能是异步的，等待文件消失后再检查目录
        deadline = time.monotonic() + max(float(self.DIR_CLEANUP_WAIT_SECONDS), 0.0)
        while any(path.exists() for path, _ in targets) and time.monotonic() < deadline:
            time.sleep(max(float(self.DIR_CLEANUP_POLL_SECONDS), 0.05))

        candidates: set[Path] = set()
        for local_path, mapping_root in targets:
            current = self._resolve_local_dir(str(local_path.parent))
            # 仅清理严格位于映射目录之下的子目录
            while (
                current is not None
                and current != mapping_root
                and mapping_root in current.parents
                and current not in protected
            ):
                candidates.add(current)
                current = current.parent

        removed = 0
        # 按路径深度降序处理，保证子目录先于父目录删除
        for dir_path in sorted(candidates, key=lambda item: len(item.parts), reverse=True):
            try:
                if dir_path.is_symlink() or not dir_path.is_dir():
                    continue
                if any(dir_path.iterdir()):
                    logger.debug(f"{dir_path} 不是空目录，保留")
                    continue
                dir_path.rmdir()
            except OSError as err:
                logger.warning(f"删除空目录 {dir_path} 失败：{err}")
                continue
            removed += 1
            logger.info(f"{dir_path} 已无文件，已删除空目录")
        return removed

    @staticmethod
    def _resolve_local_dir(raw_path: str) -> Optional[Path]:
        """将本地目录路径规范化为绝对真实路径（解析 .. 与符号链接），失败时返回 None。"""
        try:
            return Path(raw_path).resolve(strict=False)
        except (OSError, RuntimeError):
            return None

    def _upload_file_paths(
        self,
        db_path: Path,
        file_paths: List[str],
        summary: Dict[str, Any],
        now: Optional[datetime] = None,
        uploaded_paths: Optional[set[str]] = None,
        defer_failed: bool = False,
    ) -> None:
        """依次上传给定文件至 115 并更新 status=1；uploaded_paths 中本地文件已不存在的记录视为已完成。"""
        total = len(file_paths)
        logger.info(f"开始上传队列处理，当前共 {total} 个文件 ...")

        storage_chain = StorageChain()
        dir_cache: Dict[str, FileItem] = {}
        defer_updated_at: Optional[str] = None

        def _defer_record(target_path: str) -> None:
            """定时上传模式下将跳过或失败的 status=0 记录沉到队列末尾，避免阻塞后续新剧集。"""
            nonlocal defer_updated_at
            if not defer_failed:
                return
            try:
                if defer_updated_at is None:
                    base_ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
                    defer_updated_at = self._compute_defer_updated_at(db_path, base_ts)
                self._touch_pending_record(db_path, target_path, defer_updated_at)
            except sqlite3.Error as err:
                logger.warning(f"更新 {target_path} 重试排序时间失败：{err}")

        for db_file_path in file_paths:
            mapped = self._map_file_path(db_file_path)
            if not mapped:
                logger.warning(f"{db_file_path} 未匹配到路径映射或路径越界，跳过上传")
                summary["skipped"] += 1
                _defer_record(db_file_path)
                continue

            local_path, rel_path = mapped
            if not local_path.is_file():
                if uploaded_paths and db_file_path in uploaded_paths:
                    logger.info(f"{local_path} 文件不存在，但此前已上传，无需重新上传")
                    summary["already_uploaded"] += 1
                    continue
                logger.warning(f"{local_path} 文件不存在，跳过上传")
                summary["skipped"] += 1
                _defer_record(db_file_path)
                continue

            logger.info(f"正在上传 {local_path.name} ...")

            target_dir_posix = self._build_remote_dir_path(self._upload_dir, rel_path)
            if not self._is_remote_dir_inside(target_dir_posix, self._upload_dir):
                logger.warning(
                    f"{local_path.name} 的 115 目标目录 {target_dir_posix} "
                    f"越出上传目录 {self._upload_dir}，跳过上传"
                )
                summary["skipped"] += 1
                _defer_record(db_file_path)
                continue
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
                _defer_record(db_file_path)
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
                _defer_record(db_file_path)
                continue

            if not uploaded_item:
                logger.error(f"{local_path.name} 上传失败：115 未返回文件信息")
                summary["failed"] += 1
                _defer_record(db_file_path)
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

        already_uploaded = summary.get("already_uploaded", 0) or 0
        already_text = f"此前已上传 {already_uploaded} 个，" if already_uploaded > 0 else ""
        logger.info(
            f"上传队列处理完成，共 {summary['fetched']} 个文件，"
            f"成功 {summary['uploaded']} 个，{already_text}"
            f"跳过 {summary['skipped']} 个，"
            f"失败 {summary['failed']} 个"
        )

    def _connect_sqlite(self, db_path: Path) -> sqlite3.Connection:
        """打开 SQLite 数据库连接并配置锁等待超时。"""
        conn = sqlite3.connect(str(db_path), timeout=self.SQLITE_TIMEOUT)
        conn.execute(f"PRAGMA busy_timeout = {self.SQLITE_TIMEOUT * 1000}")
        return conn

    def _fetch_pending_file_paths(self, db_path: Path, limit: int) -> List[str]:
        """按 updated_at 升序读取最早待处理记录（支持失败沉底轮转），仅返回 file_path 字段列表。"""
        sql = (
            f"SELECT file_path FROM {self.TABLE_NAME} "
            "WHERE status = 0 "
            "ORDER BY updated_at ASC, created_at ASC, rowid ASC "
            "LIMIT ?"
        )
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.execute(sql, (limit,))
            return [str(row[0]) for row in cursor.fetchall() if row and row[0]]
        finally:
            conn.close()

    def _compute_defer_updated_at(self, db_path: Path, base_updated_at: str) -> str:
        """计算失败沉底时间戳：保证严格晚于当前所有待处理记录的 updated_at，兼容时区差异与同秒重试。"""
        sql = (
            "SELECT COALESCE("
            "CASE WHEN MAX(updated_at) >= ? "
            "THEN datetime(MAX(updated_at), '+1 second') "
            "ELSE ? END, ?"
            f") FROM {self.TABLE_NAME} WHERE status = 0"
        )
        conn = self._connect_sqlite(db_path)
        try:
            row = conn.execute(
                sql, (base_updated_at, base_updated_at, base_updated_at)
            ).fetchone()
            return str(row[0]) if row and row[0] else base_updated_at
        finally:
            conn.close()

    def _touch_pending_record(
        self, db_path: Path, file_path: str, updated_at: str
    ) -> int:
        """保持 status=0 不变，仅后移 updated_at 使跳过或失败记录沉到队列末尾。"""
        sql = (
            f"UPDATE {self.TABLE_NAME} "
            "SET updated_at = ? "
            "WHERE file_path = ? AND status = 0"
        )
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.execute(sql, (updated_at, file_path))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()

    def _fetch_bangumi_records(
        self, db_path: Path, bangumi_name: str
    ) -> List[Dict[str, Any]]:
        """按番剧名称读取所有 status 为 0 或 1 的记录。"""
        sql = (
            f"SELECT file_path, bangumi_id, rss_id, torrent_hash, downloader_id, status "
            f"FROM {self.TABLE_NAME} "
            "WHERE bangumi_name = ? AND status IN (0, 1) "
            "ORDER BY created_at ASC, rowid ASC"
        )
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.execute(sql, (bangumi_name,))
            rows: List[Dict[str, Any]] = []
            for row in cursor.fetchall():
                if not row or not row[0]:
                    continue
                rows.append(
                    {
                        "file_path": str(row[0]),
                        "bangumi_id": row[1],
                        "rss_id": row[2],
                        "torrent_hash": str(row[3] or "").strip(),
                        "downloader_id": str(row[4] or "").strip(),
                        "status": row[5],
                    }
                )
            return rows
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

    def _mark_records_archived(
        self, db_path: Path, file_paths: List[str], updated_at: str
    ) -> int:
        """将指定记录批量标记为已归档清理（status=2）并更新 updated_at 字段。"""
        if not file_paths:
            return 0
        sql = (
            f"UPDATE {self.TABLE_NAME} "
            "SET status = 2, updated_at = ? "
            "WHERE file_path = ?"
        )
        params = [(updated_at, path) for path in file_paths]
        conn = self._connect_sqlite(db_path)
        try:
            cursor = conn.executemany(sql, params)
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()

    def _archive_bangumi(self, bangumi_id: int) -> Tuple[bool, str]:
        """调用 AutoBangumi REST API 归档指定番剧。"""
        url = self._build_ab_api_url(f"bangumi/archive/{bangumi_id}")
        ok, err_msg = self._call_ab_patch(url)
        if ok:
            logger.info(f"AutoBangumi 已归档番剧 ID={bangumi_id}")
        return ok, err_msg

    def _disable_rss(self, rss_id: int) -> Tuple[bool, str]:
        """调用 AutoBangumi REST API 禁用指定 RSS 订阅。"""
        url = self._build_ab_api_url(f"rss/disable/{rss_id}")
        ok, err_msg = self._call_ab_patch(url)
        if ok:
            logger.info(f"AutoBangumi 已禁用 RSS ID={rss_id}")
        return ok, err_msg

    def _call_ab_patch(self, url: str) -> Tuple[bool, str]:
        """向 AutoBangumi API 发起带 Bearer Token 鉴权的 PATCH 请求。"""
        headers = {"Authorization": self._build_ab_auth_header(self._ab_token)}
        try:
            response = RequestUtils(
                headers=headers,
                timeout=self.HTTP_TIMEOUT,
            ).request(
                method="patch",
                url=url,
                raise_exception=False,
            )
        except Exception as err:
            return False, str(err)

        if response is None:
            return False, "接口无响应"

        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and 200 <= status_code < 300:
            return True, ""

        body_text = ""
        raw_text = getattr(response, "text", None)
        if isinstance(raw_text, str):
            body_text = raw_text.strip()[:200]
        detail = f"HTTP {status_code}"
        if body_text:
            detail = f"{detail}: {body_text}"
        return False, detail

    def _build_ab_api_url(self, endpoint: str) -> str:
        """将配置的 AB 地址与接口路径拼接为完整的 /api/v1 请求 URL。"""
        base = self._normalize_ab_url(self._ab_url)
        if not base.endswith("/api/v1"):
            base = f"{base}/api/v1"
        return f"{base}/{endpoint.lstrip('/')}"

    @staticmethod
    def _normalize_bangumi_name(raw_name: str) -> str:
        """清洗番剧名称，剥离 Telegram 富文本链接、Markdown/HTML 超链接及附带 URL。"""
        text = str(raw_name or "").replace("\u200b", "").replace("\ufeff", "").strip()
        if not text:
            return ""
        # 剥离 HTML <a> 标签，仅保留可见文本
        text = re.sub(
            r"<a\b[^>]*>(.*?)</a>",
            r"\1",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        # 剥离 Markdown 链接 [番剧名](https://...)，仅保留标题文本
        text = re.sub(
            r"\[([^\]]+)\]\(\s*https?://[^\s)]+\s*\)",
            r"\1",
            text,
            flags=re.IGNORECASE,
        )
        # 剥离 Telegram text_link 展开后的附带链接，如 番剧名(http://...) 或 番剧名（http://...）
        text = re.sub(
            r"\s*[(\[（<]\s*https?://[^\s)\]）>]+\s*[)\]）>]",
            "",
            text,
            flags=re.IGNORECASE,
        )
        # 剥离空白分隔的裸 URL 或整段裸 URL
        text = re.sub(
            r"(?:^|\s+)https?://\S+",
            "",
            text,
            flags=re.IGNORECASE,
        )
        return text.strip()

    @staticmethod
    def _normalize_ab_url(raw_url: str) -> str:
        """规范化 AutoBangumi 地址，去除首尾空白及多余尾部斜杠。"""
        return str(raw_url or "").strip().rstrip("/")

    @staticmethod
    def _build_ab_auth_header(raw_token: str) -> str:
        """构造 AutoBangumi Bearer 鉴权请求头，避免重复拼接 Bearer 前缀。"""
        token = str(raw_token or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return f"Bearer {token}"

    @staticmethod
    def _unique_ints(values: Any) -> List[int]:
        """按原顺序去重提取非空整数 ID 列表。"""
        seen: set[int] = set()
        result: List[int] = []
        for value in values:
            if value is None or isinstance(value, bool):
                continue
            try:
                int_val = int(value)
            except (TypeError, ValueError):
                continue
            if int_val not in seen:
                seen.add(int_val)
                result.append(int_val)
        return result

    @staticmethod
    def _collect_torrent_targets(records: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
        """按种子哈希去重提取 (torrent_hash, downloader_id) 列表。"""
        seen: set[str] = set()
        targets: List[Tuple[str, str]] = []
        for record in records:
            torrent_hash = str(record.get("torrent_hash") or "").strip()
            if not torrent_hash:
                continue
            key = torrent_hash.lower()
            if key in seen:
                continue
            seen.add(key)
            downloader_id = str(record.get("downloader_id") or "").strip()
            targets.append((torrent_hash, downloader_id))
        return targets

    def _locate_torrents(
        self, torrent_targets: List[Tuple[str, str]]
    ) -> Tuple[List[Tuple[str, Any, List[str]]], List[str], str]:
        """
        查询种子所在下载器，返回 (待删除列表 [(下载器名, 客户端, 哈希列表)], 未找到的哈希, 错误信息)。

        记录的下载器离线或查询失败时返回错误；它在线且确认无此种子时，其他下载器离线不影响结果。
        记录的下载器不在 MoviePilot 中时，未找到种子且有任一下载器不可用即返回错误。
        """
        if not torrent_targets:
            return [], [], ""

        helper = DownloaderHelper()
        services: List[Tuple[str, Any]] = [
            (str(name), service)
            for name, service in (helper.get_services() or {}).items()
            if getattr(service, "instance", None)
        ]
        # 已启用但初始化失败的下载器不会出现在运行实例中，同样视为不可用
        running_names = {name for name, _ in services}
        services.extend(
            (str(name), SimpleNamespace(instance=None, config=config))
            for name, config in (helper.get_configs() or {}).items()
            if str(name) not in running_names
        )
        if not services:
            return [], [], "未找到可用的下载器实例"

        grouped: Dict[str, List[str]] = {}
        for torrent_hash, downloader_id in torrent_targets:
            grouped.setdefault(downloader_id, []).append(torrent_hash)

        located: List[Tuple[str, Any, List[str]]] = []
        missing: List[str] = []
        for downloader_id, hashes in grouped.items():
            remaining = list(hashes)
            unavailable: List[str] = []
            has_recorded = False

            for service_name, service in self._order_downloader_services(
                services, downloader_id
            ):
                if not remaining:
                    break
                is_recorded = self._is_recorded_downloader(
                    service_name, service, downloader_id
                )
                has_recorded = has_recorded or is_recorded
                found = self._query_torrent_hashes(service_name, service.instance, remaining)
                if found is None:
                    if is_recorded:
                        return [], [], f"下载器 {service_name} 离线或查询失败"
                    unavailable.append(service_name)
                    continue

                matched = [item for item in remaining if item.lower() in found]
                if matched:
                    located.append((service_name, service.instance, matched))
                    remaining = [item for item in remaining if item.lower() not in found]

            if remaining and unavailable and not has_recorded:
                return (
                    [],
                    [],
                    f"下载器 {'、'.join(unavailable)} 离线或查询失败，"
                    f"有 {len(remaining)} 个种子无法确认所在下载器",
                )
            missing.extend(remaining)

        return located, missing, ""

    def _query_torrent_hashes(
        self, service_name: str, client: Any, hashes: List[str]
    ) -> Optional[set[str]]:
        """查询下载器中存在的种子哈希（小写），下载器离线或查询失败时返回 None。"""
        is_inactive = getattr(client, "is_inactive", None)
        try:
            if not client or (callable(is_inactive) and is_inactive()):
                logger.warning(f"下载器 {service_name} 未连接")
                return None
            torrents, error = client.get_torrents(ids=hashes)
        except Exception as err:
            logger.warning(f"下载器 {service_name} 查询异常：{err}")
            return None
        if error:
            logger.warning(f"下载器 {service_name} 查询种子失败")
            return None
        return {
            extracted
            for torrent in (torrents or [])
            if (extracted := self._extract_torrent_hash(torrent))
        }

    def _delete_torrents_with_files(
        self, located: List[Tuple[str, Any, List[str]]], missing: List[str]
    ) -> Tuple[bool, int, int, str]:
        """删除归档前已定位的种子及其数据文件，返回 (是否成功, 已删数, 未找到数, 错误信息)。"""
        deleted_count = 0
        for service_name, client, hashes in located:
            is_inactive = getattr(client, "is_inactive", None)
            try:
                if not client or (callable(is_inactive) and is_inactive()):
                    return (
                        False,
                        deleted_count,
                        len(missing),
                        f"下载器 {service_name} 未连接",
                    )
                deleted = client.delete_torrents(True, hashes)
            except Exception as err:
                return (
                    False,
                    deleted_count,
                    len(missing),
                    f"下载器 {service_name} 删除种子异常：{err}",
                )
            if not deleted:
                return (
                    False,
                    deleted_count,
                    len(missing),
                    f"下载器 {service_name} 删除种子返回失败",
                )
            deleted_count += len(hashes)
            logger.info(f"下载器 {service_name} 已删除 {len(hashes)} 个种子及数据文件")

        if missing:
            logger.warning(
                f"以下种子未在已启用的下载器中找到，跳过删种：{', '.join(missing)}"
            )
        return True, deleted_count, len(missing), ""

    @staticmethod
    def _is_recorded_downloader(service_name: str, service: Any, downloader_id: str) -> bool:
        """判断下载器是否为数据库 downloader_id 记录的下载器（忽略大小写匹配名称）。"""
        target = downloader_id.strip().lower()
        config_name = str(getattr(getattr(service, "config", None), "name", "") or "")
        return bool(target) and target in (
            service_name.strip().lower(),
            config_name.strip().lower(),
        )

    @classmethod
    def _order_downloader_services(
        cls, active_services: List[Tuple[str, Any]], downloader_id: str
    ) -> List[Tuple[str, Any]]:
        """按数据库 downloader_id、默认下载器、其余下载器的优先级排序候选下载器。"""

        def _sort_key(item: Tuple[str, Any]) -> Tuple[int, int]:
            """计算下载器候选排序键：精确匹配优先，其次默认下载器。"""
            service_name, service = item
            config = getattr(service, "config", None)
            is_exact = cls._is_recorded_downloader(service_name, service, downloader_id)
            is_default = bool(getattr(config, "default", False))
            return (0 if is_exact else 1, 0 if is_default else 1)

        return sorted(active_services, key=_sort_key)

    @staticmethod
    def _extract_torrent_hash(torrent: Any) -> str:
        """兼容 qBittorrent/Transmission/rTorrent 种子对象，提取小写哈希字符串。"""
        if isinstance(torrent, dict):
            for key in ("hash", "hashString", "info_hash"):
                value = torrent.get(key)
                if value:
                    return str(value).strip().lower()
        for attr in ("hash", "hashString", "info_hash"):
            value = getattr(torrent, attr, None)
            if value:
                return str(value).strip().lower()
        return ""

    def _format_archive_reply(
        self, bangumi_name: str, summary: Dict[str, Any]
    ) -> Tuple[str, str]:
        """将番剧归档清理执行摘要格式化为可读通知标题与正文。"""
        status = summary.get("status")
        if status == "ok":
            missing_torrents = summary.get("missing_torrents", 0) or 0
            missing_suffix = (
                f"（未找到 {missing_torrents} 个）" if missing_torrents > 0 else ""
            )
            already_uploaded = summary.get("already_uploaded", 0) or 0
            already_suffix = (
                f"（此前已上传 {already_uploaded} 个）" if already_uploaded > 0 else ""
            )
            removed_dirs = summary.get("removed_dirs", 0) or 0
            removed_dirs_line = (
                f"清理空目录：{removed_dirs} 个\n" if removed_dirs > 0 else ""
            )
            return (
                f"{self.plugin_name}处理完成",
                (
                    f"番剧：{bangumi_name}\n"
                    f"上传 115：{summary.get('uploaded', 0)}/{summary.get('fetched', 0)}{already_suffix}\n"
                    f"归档番剧 ID：{summary.get('archived_bangumi_ids') or []}\n"
                    f"禁用 RSS ID：{summary.get('disabled_rss_ids') or []}\n"
                    f"删除种子：{summary.get('deleted_torrents', 0)} 个{missing_suffix}\n"
                    f"{removed_dirs_line}"
                    f"数据库更新：{summary.get('updated_records', 0)} 条"
                ),
            )
        if status == "busy":
            return (
                f"{self.plugin_name}任务繁忙",
                f"当前有任务正在运行，请稍后重试番剧「{bangumi_name}」。",
            )
        if status == "not_found":
            return (
                f"{self.plugin_name}无匹配记录",
                f"未找到番剧「{bangumi_name}」的待处理记录。",
            )
        return (
            f"{self.plugin_name}处理失败",
            summary.get("error") or f"番剧「{bangumi_name}」处理失败（状态：{status}）。",
        )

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
        """将数据库中的 AB 路径转换为 MoviePilot 本地路径并返回相对子路径，越出映射目录的路径一律拒绝。"""
        normalized_src = str(db_file_path or "").strip().replace("\\", "/")
        if not normalized_src:
            return None

        for ab_prefix, mp_prefix in self._path_mappings:
            rel_str: Optional[str] = None
            if ab_prefix == "/":
                if normalized_src.startswith("/"):
                    rel_str = normalized_src
            elif normalized_src == ab_prefix:
                rel_str = ""
            elif normalized_src.startswith(f"{ab_prefix}/"):
                rel_str = normalized_src[len(ab_prefix) + 1 :]

            if rel_str is None:
                continue

            # 合并重复斜杠、去除开头斜杠与 . 片段，避免相对路径被当作绝对路径拼接
            segments = [seg for seg in rel_str.split("/") if seg and seg != "."]
            if not segments:
                return None
            if ".." in segments:
                logger.warning(f"{db_file_path} 含有 .. 路径片段，可能越出映射目录，已拒绝")
                return None

            mp_root = Path(mp_prefix)
            local_path = mp_root.joinpath(*segments)
            # 解析符号链接后仍须严格位于映射目录之内
            if not self._is_local_path_inside(local_path, mp_root):
                logger.warning(
                    f"{db_file_path} 映射后的本地路径 {local_path} 越出映射目录 {mp_root}"
                    "（可能经由符号链接），已拒绝"
                )
                return None
            return local_path, PurePosixPath(*segments)

        return None

    @staticmethod
    def _is_local_path_inside(path: Path, root: Path) -> bool:
        """判断本地路径解析 .. 与符号链接后是否严格位于根目录之内。"""
        try:
            resolved_path = path.resolve(strict=False)
            resolved_root = root.resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        return resolved_root in resolved_path.parents

    @staticmethod
    def _is_remote_dir_inside(target_dir: str, upload_dir: str) -> bool:
        """判断 115 目标目录是否位于上传目录（含其本身）之内，且不含 . 或 .. 片段。"""
        target = PurePosixPath(str(target_dir or ""))
        base = PurePosixPath(str(upload_dir or ""))
        if not target.is_absolute() or not base.is_absolute():
            return False
        if any(part in (".", "..") for part in target.parts):
            return False
        return target == base or base in target.parents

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
