import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.chain.storage import StorageChain
from app.chain.transfer import TransferChain
from app.core.config import settings
from app.helper.directory import DirectoryHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import FileItem


class CMS115Organizer(_PluginBase):
    plugin_name = "CMS115自动整理"
    plugin_desc = "基于 CMS 同步事件，自动识别并整理 115 网盘。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Frontend/refs/heads/v2/src/assets/images/misc/u115.png"
    plugin_version = "1.0.8"
    plugin_author = "yufelix"
    author_url = "https://github.com/yufelix1"
    plugin_config_prefix = "cms115organizer_"
    plugin_order = 50
    auth_level = 1

    # 默认定时任务 Cron 表达式
    DEFAULT_CRON = "25,55 8-23 * * *"
    # 无法从 Cron 推算上一调度点时的回退窗口（分钟）
    FALLBACK_WINDOW_MINUTES = 30
    # 默认 115 存储标识
    DEFAULT_STORAGE = "u115"

    # 运行时配置状态
    _enabled: bool = False
    _onlyonce: bool = False
    _cron: str = DEFAULT_CRON
    _cms_db_path: str = ""
    _watch_dir_id: str = ""
    _scheduler: Optional[BackgroundScheduler] = None
    _lock: Optional[threading.Lock] = None

    def init_plugin(self, config: dict = None) -> None:
        """根据配置初始化插件状态与一次性立即执行任务。"""
        self.stop_service()
        self._enabled = False
        self._onlyonce = False
        self._cron = self.DEFAULT_CRON
        self._cms_db_path = ""
        self._watch_dir_id = ""

        if not config:
            return

        self._enabled = bool(config.get("enabled"))
        self._onlyonce = bool(config.get("onlyonce"))
        self._cron = str(config.get("cron") or "").strip() or self.DEFAULT_CRON
        self._cms_db_path = str(config.get("cms_db_path") or "").strip()
        self._watch_dir_id = str(config.get("watch_dir_id") or "").strip()

        if self._onlyonce:
            self._schedule_once()
            self._onlyonce = False
            self.update_config(self._current_config())

    def get_state(self) -> bool:
        """返回插件当前启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_service(self) -> List[Dict[str, Any]]:
        """注册插件定时整理服务。"""
        if not self.get_state():
            return []

        trigger = self._build_cron_trigger()

        return [
            {
                "id": f"{self.__class__.__name__}.Organize",
                "name": f"{self.plugin_name}定时整理",
                "trigger": trigger,
                "func": self.run_organize,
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
                                "props": {"cols": 12, "md": 4},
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
                                "props": {"cols": 12, "md": 4},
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
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VCronField",
                                        "props": {
                                            "model": "cron",
                                            "label": "执行周期",
                                            "placeholder": self.DEFAULT_CRON,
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
                                            "model": "cms_db_path",
                                            "label": "CMS 数据库位置",
                                            "placeholder": "/cms/config/cms-online.db",
                                            "persistentHint": True,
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
                                            "model": "watch_dir_id",
                                            "label": "115 待整理目录 ID",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "cron": self.DEFAULT_CRON,
            "cms_db_path": "",
            "watch_dir_id": "",
        }

    def get_page(self) -> List[dict]:
        pass

    def stop_service(self) -> None:
        """停止插件内部调度器并释放资源。"""
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as err:
            logger.error(f"停止后台服务失败：{err}")

    def run_organize(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """按当前 Cron 调度窗口执行一次 CMS 记录扫描与 115 待整理目录整理任务。"""
        lock = self._get_lock()
        if not lock.acquire(blocking=False):
            logger.warning("上一次整理任务仍在运行，跳过本次触发")
            return {"status": "busy"}

        try:
            return self._execute_organize(now=now)
        finally:
            lock.release()

    def _build_cron_trigger(self, timezone: Any = None) -> CronTrigger:
        """按当前配置的 Cron 表达式构建触发器，无效时回退默认表达式。"""
        cron_expr = str(self._cron or "").strip() or self.DEFAULT_CRON
        kwargs = {"timezone": timezone} if timezone is not None else {}
        try:
            return CronTrigger.from_crontab(cron_expr, **kwargs)
        except Exception as err:
            logger.warning(
                f"Cron 表达式 {cron_expr!r} 无效（{err}），"
                f"回退默认表达式：{self.DEFAULT_CRON}"
            )
            return CronTrigger.from_crontab(self.DEFAULT_CRON, **kwargs)

    def _calculate_window(
        self, now: Optional[datetime] = None
    ) -> Tuple[datetime, datetime]:
        """按当前 Cron 表达式计算本次扫描时间窗口 [window_start, window_end]。"""
        window_end = self._normalize_datetime(now) if now else datetime.now()
        trigger = self._build_cron_trigger(timezone=pytz.UTC)
        window_start = self._find_previous_fire_time(
            trigger, window_end.replace(second=0, microsecond=0)
        )
        if window_start is None:
            logger.warning(
                f"无法根据 Cron 表达式 {self._cron!r} 推算上一调度点，"
                f"回退默认 {self.FALLBACK_WINDOW_MINUTES} 分钟窗口"
            )
            window_start = window_end - timedelta(
                minutes=self.FALLBACK_WINDOW_MINUTES
            )
        return window_start, window_end

    @staticmethod
    def _find_previous_fire_time(
        trigger: CronTrigger, ref_minute: datetime
    ) -> Optional[datetime]:
        """利用 CronTrigger 反向查找严格早于 ref_minute 的最近一次触发时间。"""
        target = ref_minute.replace(second=0, microsecond=0, tzinfo=pytz.UTC)
        lookbacks = (
            timedelta(hours=2),
            timedelta(days=1),
            timedelta(days=7),
            timedelta(days=35),
            timedelta(days=400),
            timedelta(days=1500),
        )

        high = target
        best: Optional[datetime] = None
        for lookback in lookbacks:
            low = target - lookback
            candidate = trigger.get_next_fire_time(None, low)
            if candidate is not None and candidate < high:
                best = candidate
                break
            high = low

        if best is None:
            return None

        while best + timedelta(minutes=1) < high:
            span_minutes = int((high - best).total_seconds() // 60)
            if span_minutes <= 1:
                break
            mid = best + timedelta(minutes=span_minutes // 2)
            candidate = trigger.get_next_fire_time(None, mid)
            if candidate is not None and candidate < high:
                if candidate <= best:
                    break
                best = candidate
            else:
                high = mid

        return best.replace(tzinfo=None)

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
            "cron": self._cron,
            "cms_db_path": self._cms_db_path,
            "watch_dir_id": self._watch_dir_id,
        }

    def _schedule_once(self) -> None:
        """调度一次性立即执行的后台任务。"""
        self._scheduler = BackgroundScheduler(timezone=settings.TZ)
        run_date = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
        logger.info("已触发立即运行一次，预计 3 秒后执行")
        self._scheduler.add_job(
            func=self.run_organize,
            trigger="date",
            run_date=run_date,
            id=f"{self.__class__.__name__}.Once",
            name=f"{self.plugin_name}立即整理",
        )
        if self._scheduler.get_jobs():
            self._scheduler.start()

    def _execute_organize(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行核心整理流程并返回本次运行统计摘要。"""
        window_start, window_end = self._calculate_window(now=now)
        window_text = self._format_window(window_start, window_end)
        summary: Dict[str, Any] = {
            "status": "ok",
            "run_time": window_end.strftime("%Y-%m-%d %H:%M:%S"),
            "window": window_text,
            "total_rows": 0,
            "dedup_count": 0,
            "candidates": 0,
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
        }

        if not self._cms_db_path or not self._watch_dir_id:
            logger.warning(
                "配置不完整，请设置 CMS 数据库位置与 115 待整理目录 ID"
            )
            summary["status"] = "invalid_config"
            return summary

        db_path = Path(self._cms_db_path)
        if not db_path.is_file():
            logger.error(f"CMS 数据库文件不存在：{db_path}")
            summary["status"] = "db_not_found"
            return summary

        try:
            rows = self._read_window_rows(db_path, window_start, window_end)
        except sqlite3.Error as err:
            logger.error(f"读取 CMS 数据库失败：{err}")
            summary["status"] = "db_error"
            return summary

        summary["total_rows"] = len(rows)
        if not rows:
            logger.info(f"扫描窗口 {window_text}：无 CMS 记录")
            return summary

        dedup_records = self._deduplicate_records(rows, window_start, window_end)
        summary["dedup_count"] = len(dedup_records)

        candidates, skipped, skip_counts = self._filter_records(
            dedup_records, self._watch_dir_id
        )
        summary["candidates"] = len(candidates)
        summary["skipped"] = len(skipped)
        filter_skip_detail = self._format_skip_breakdown(skip_counts)

        if not candidates:
            logger.info(
                f"扫描窗口 {window_text}：读取 {summary['total_rows']} 条，"
                f"去重 {summary['dedup_count']} 条，跳过 {summary['skipped']} 条"
                f"{filter_skip_detail}，无待整理条目"
            )
            return summary

        logger.info(
            f"扫描窗口 {window_text}：读取 {summary['total_rows']} 条，"
            f"去重 {summary['dedup_count']} 条，跳过 {summary['skipped']} 条"
            f"{filter_skip_detail}，待整理 {summary['candidates']} 条"
        )

        storage_chain = StorageChain()
        watch_dir_item = self._resolve_watch_dir_item(storage_chain, self._watch_dir_id)
        entries_by_id = self._list_watch_dir_entries(storage_chain, watch_dir_item)

        transfer_chain = TransferChain()
        for record in candidates:
            file_id = str(record.get("file_id") or "").strip()
            file_name = str(record.get("file_name") or file_id)
            entry = entries_by_id.get(file_id)
            if not entry:
                logger.warning(
                    f"跳过未找到项：{file_name}"
                    f"（115 目录 {watch_dir_item.path} 中不存在，file_id={file_id}）"
                )
                skip_counts["not_found"] = skip_counts.get("not_found", 0) + 1
                summary["skipped"] += 1
                continue

            type_label = "目录" if entry.type == "dir" else "文件"
            target_display = entry.path or file_name
            logger.info(f"提交整理 [{type_label}]：{target_display}")
            logger.debug(
                f"提交整理详情：file_name={file_name}, file_id={file_id}, "
                f"type={entry.type}, path={entry.path}"
            )
            try:
                transfer_chain.do_transfer(fileitem=entry)
                summary["submitted"] += 1
            except Exception as err:
                summary["failed"] += 1
                logger.error(
                    f"提交整理失败 [{type_label}]：{target_display}"
                    f"（file_id={file_id}），错误：{err}"
                )

        final_skip_detail = self._format_skip_breakdown(skip_counts)
        logger.info(
            f"整理完成：提交 {summary['submitted']} 条，"
            f"跳过 {summary['skipped']} 条{final_skip_detail}，"
            f"失败 {summary['failed']} 条"
        )
        return summary

    def _read_window_rows(
        self, db_path: Path, window_start: datetime, window_end: datetime
    ) -> List[Tuple[Any, Any]]:
        """以只读方式从 lift_list 表读取时间窗口内的 item_json 与 create_time 字段。"""
        query_start = (window_start - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
        query_end = (window_end + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
        sql = (
            "SELECT item_json, create_time FROM lift_list "
            "WHERE create_time >= ? AND create_time <= ?"
        )
        conn = self._open_sqlite_readonly(db_path)
        try:
            cursor = conn.execute(sql, (query_start, query_end))
            return cursor.fetchall()
        finally:
            conn.close()

    @staticmethod
    def _open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
        """优先使用 SQLite 只读 URI 模式打开数据库，避免影响 CMS 写入。"""
        uri = f"file:{quote(str(db_path))}?mode=ro"
        try:
            return sqlite3.connect(uri, uri=True, timeout=10)
        except sqlite3.OperationalError:
            return sqlite3.connect(str(db_path), timeout=10)

    def _deduplicate_records(
        self,
        rows: List[Tuple[Any, Any]],
        window_start: datetime,
        window_end: datetime,
    ) -> List[Dict[str, Any]]:
        """解析记录并按 item_json.file_id 去重，保留最新 item_json.update_time_str 的记录。"""
        latest_by_file_id: Dict[str, Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}

        for row_idx, (raw_item_json, raw_create_time) in enumerate(rows):
            create_dt = self._parse_datetime(raw_create_time)
            if create_dt is None:
                logger.warning(
                    f"忽略无法解析 create_time 的记录：{raw_create_time!r}"
                )
                continue
            if not (window_start <= create_dt <= window_end):
                continue

            item = self._parse_item_json(raw_item_json)
            if not item:
                continue

            file_id = str(item.get("file_id") or "").strip()
            if not file_id:
                file_name = str(item.get("file_name") or "未知文件")
                logger.debug(
                    f"跳过记录：{file_name}（原因：缺少 item_json.file_id）"
                )
                continue

            sort_key = self._build_dedup_sort_key(item, create_dt, row_idx)
            existing = latest_by_file_id.get(file_id)
            if existing is None or sort_key >= existing[0]:
                latest_by_file_id[file_id] = (sort_key, item)

        ordered = sorted(latest_by_file_id.values(), key=lambda pair: pair[0])
        return [item for _, item in ordered]

    def _filter_records(
        self, records: List[Dict[str, Any]], watch_dir_id: str
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
        """按 behavior_type 与 parent_id 过滤去重后的记录，并按原因统计跳过数量。"""
        expected_dir_id = str(watch_dir_id).strip()
        candidates: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        skip_counts: Dict[str, int] = {
            "delete_file": 0,
            "parent_mismatch": 0,
        }

        for item in records:
            file_id = str(item.get("file_id") or "").strip()
            file_name = str(item.get("file_name") or file_id or "未知文件")
            behavior_type = str(item.get("behavior_type") or "").strip()
            parent_id = str(item.get("parent_id") or "").strip()

            if behavior_type == "delete_file":
                logger.debug(
                    f"跳过文件：{file_name}（原因：删除事件，file_id={file_id}）"
                )
                skip_counts["delete_file"] += 1
                skipped.append(item)
                continue

            if parent_id != expected_dir_id:
                logger.debug(
                    f"跳过文件：{file_name}"
                    f"（原因：非目标目录 parent_id={parent_id}，file_id={file_id}）"
                )
                skip_counts["parent_mismatch"] += 1
                skipped.append(item)
                continue

            candidates.append(item)

        return candidates, skipped, skip_counts

    def _resolve_watch_dir_item(
        self, storage_chain: StorageChain, watch_dir_id: str
    ) -> FileItem:
        """优先从 MoviePilot 目录设置匹配 115 待整理目录真实路径，未匹配时回退按 ID 构造目录项。"""
        expected_dir_id = str(watch_dir_id).strip()
        candidate_dirs = self._collect_115_configured_dirs()

        for storage_name, dir_path in candidate_dirs:
            try:
                item = storage_chain.get_file_item(
                    storage=storage_name, path=Path(dir_path)
                )
            except Exception as err:
                logger.debug(
                    f"探测 115 目录 {storage_name}:{dir_path} 失败：{err}"
                )
                continue

            if item and str(item.fileid or "").strip() == expected_dir_id:
                logger.debug(
                    "已匹配 MoviePilot 115 目录配置："
                    f"{storage_name}:{item.path}（file_id={expected_dir_id}）"
                )
                return item

        logger.warning(
            f"未在 MoviePilot 目录设置中匹配到 115 待整理目录 ID={expected_dir_id}，"
            f"回退按目录 ID 直接列举（存储：{self.DEFAULT_STORAGE}）"
        )
        return FileItem(
            storage=self.DEFAULT_STORAGE,
            type="dir",
            fileid=expected_dir_id,
            path=f"/{expected_dir_id}/",
            name=expected_dir_id,
            basename=expected_dir_id,
        )

    def _collect_115_configured_dirs(self) -> List[Tuple[str, str]]:
        """收集 MoviePilot 目录设置中与 115 相关的待整理源目录候选列表。"""
        try:
            dirs = DirectoryHelper().get_dirs() or []
        except Exception as err:
            logger.debug(f"读取 MoviePilot 目录设置失败：{err}")
            return []

        primary: List[Tuple[str, str]] = []
        secondary: List[Tuple[str, str]] = []
        seen = set()

        for dir_conf in dirs:
            storage_name = str(getattr(dir_conf, "storage", "") or "").strip()
            download_path = str(getattr(dir_conf, "download_path", "") or "").strip()
            if not storage_name or not download_path:
                continue

            key = (storage_name, download_path)
            if key in seen:
                continue

            if storage_name == self.DEFAULT_STORAGE:
                seen.add(key)
                primary.append(key)
            elif "115" in storage_name.lower():
                seen.add(key)
                secondary.append(key)

        return primary + secondary

    def _list_watch_dir_entries(
        self, storage_chain: StorageChain, watch_dir_item: FileItem
    ) -> Dict[str, FileItem]:
        """列举 115 待整理目录下的直接子条目并按 fileid 建立索引。"""
        try:
            entries = storage_chain.list_files(watch_dir_item, recursion=False) or []
        except Exception as err:
            logger.error(
                "列举 115 待整理目录失败"
                f"（storage={watch_dir_item.storage}, fileid={watch_dir_item.fileid}, "
                f"path={watch_dir_item.path}）：{err}"
            )
            return {}

        entries_by_id: Dict[str, FileItem] = {}
        for entry in entries:
            entry_id = str(getattr(entry, "fileid", "") or "").strip()
            if entry_id:
                entries_by_id[entry_id] = entry
        return entries_by_id

    def _parse_item_json(self, raw_item_json: Any) -> Optional[Dict[str, Any]]:
        """将数据库中的 item_json 解析为字典对象。"""
        if isinstance(raw_item_json, dict):
            return raw_item_json
        if not isinstance(raw_item_json, str) or not raw_item_json.strip():
            logger.warning("忽略空的 item_json 记录")
            return None
        try:
            parsed = json.loads(raw_item_json)
        except json.JSONDecodeError as err:
            logger.warning(f"解析 item_json 失败：{err}")
            return None
        if not isinstance(parsed, dict):
            logger.warning("忽略非 JSON 对象的 item_json 记录")
            return None
        return parsed

    @classmethod
    def _build_dedup_sort_key(
        cls, item: Dict[str, Any], create_dt: datetime, row_idx: int
    ) -> Tuple[datetime, str, int, datetime, int]:
        """构造按 item_json.update_time_str 取最新记录的比较键。"""
        update_time_str = str(item.get("update_time_str") or "").strip()
        update_dt = cls._parse_datetime(update_time_str) or datetime.min
        raw_update_ts = item.get("update_time")
        try:
            update_ts = int(raw_update_ts) if raw_update_ts is not None else 0
        except (TypeError, ValueError):
            update_ts = 0
        return (update_dt, update_time_str, update_ts, create_dt, row_idx)

    @classmethod
    def _parse_datetime(cls, value: Any) -> Optional[datetime]:
        """将 SQLite 或 JSON 中的时间值解析为本地 naive datetime。"""
        if value is None:
            return None
        if isinstance(value, datetime):
            return cls._normalize_datetime(value)
        text = str(value).strip()
        if not text:
            return None
        try:
            return cls._normalize_datetime(datetime.fromisoformat(text.replace("Z", "+00:00")))
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    @staticmethod
    def _format_window(window_start: datetime, window_end: datetime) -> str:
        """格式化扫描时间窗口，同日省略重复日期以保持日志简洁。"""
        if window_start.date() == window_end.date():
            return f"{window_start:%H:%M:%S} ~ {window_end:%H:%M:%S}"
        return (
            f"{window_start:%Y-%m-%d %H:%M:%S} ~ "
            f"{window_end:%Y-%m-%d %H:%M:%S}"
        )

    @staticmethod
    def _format_skip_breakdown(skip_counts: Dict[str, int]) -> str:
        """将各类跳过原因计数格式化为括号内的分类摘要。"""
        labels = (
            ("delete_file", "删除事件"),
            ("parent_mismatch", "非目标目录"),
            ("not_found", "目录中未找到"),
        )
        parts = [
            f"{label} {skip_counts[key]}"
            for key, label in labels
            if skip_counts.get(key, 0) > 0
        ]
        if not parts:
            return ""
        return f"（{'、'.join(parts)}）"

    @staticmethod
    def _normalize_datetime(value: datetime) -> datetime:
        """统一将时间对象规范化为 naive datetime 以便窗口比较。"""
        if value.tzinfo is not None:
            return value.replace(tzinfo=None)
        return value
