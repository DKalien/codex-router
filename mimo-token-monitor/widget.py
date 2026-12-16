from PyQt6.QtCore import Qt, QTimer, QThread, pyqtSignal, QPoint, QRect, QRectF, QPointF, QEvent, QObject
from PyQt6.QtGui import QColor, QPainter, QBrush, QPen, QAction, QFont, QFontMetrics, QIcon, QCursor, QPolygonF, QPainterPath
from PyQt6.QtWidgets import (
    QWidget, QMenu, QDialog, QFormLayout,
    QLineEdit, QSpinBox, QDoubleSpinBox, QPushButton,
    QCheckBox, QHBoxLayout, QVBoxLayout, QLabel, QMessageBox,
    QApplication, QSystemTrayIcon, QComboBox, QDialogButtonBox, QStyle,
)
from datetime import datetime, timedelta, timezone
from copy import deepcopy
import hashlib
import json
import math
import os
import sys
import tempfile
import api_client
import code_sync
from claude_profiles import (
    ClaudeProfileError,
    PROFILE_ENV_KEYS,
    apply_profile,
    current_profile_name,
    load_profiles,
    save_profiles,
)
from config import save_config
import provider_keys
import router_control
import snapshot_writer
import supergpt_balance
import usage_url
import usage_history
from usage_dialog import UsageDialog
import window_snap

SNAP_THRESHOLD = 15  # px, 距屏幕边缘多少像素内触发吸附
# (pid, event, log path) already written: keeps the startup heartbeat to one line
# per process even when a test process constructs many TokenWidget instances.
_PROBE_ONCE: set[tuple[int, str, str]] = set()

MIMO_MODE = "mimo"
THIRD_PARTY_MODE = "third_party"
OVERVIEW_MODE = "overview"

BASE_HEIGHT = 140
# Overview keeps the same compact footprint as the other display modes.
OVERVIEW_HEIGHT = BASE_HEIGHT
DUAL_BAR_GAP = 6

# ── Colors ──────────────────────────────────────────────────────
BG_COLOR = QColor(30, 30, 30, 220)
TEXT_COLOR = QColor(230, 230, 230)
ACCENT_GREEN = QColor(76, 175, 80)
ACCENT_YELLOW = QColor(255, 193, 7)
ACCENT_RED = QColor(244, 67, 54)
BAR_BG = QColor(60, 60, 60)
DIM = QColor(150, 150, 150)
BALANCE_LAYER_COLORS = (
    ACCENT_GREEN, QColor(100, 181, 246), QColor(206, 147, 216), QColor(77, 208, 225),
)


def _bar_color(pct: float) -> QColor:
    if pct > 0.5:
        return ACCENT_GREEN
    if pct > 0.2:
        return ACCENT_YELLOW
    return ACCENT_RED


def _fmt_tokens(n) -> str:
    if n is None:
        return "--"
    n = int(n)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _expiry_days_left(expiry_date):
    """按本地自然日计算剩余天数。"""
    expiry_text = str(expiry_date or "").strip()
    if not expiry_text:
        return None

    try:
        expiry = datetime.strptime(expiry_text, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (expiry - datetime.now().date()).days


def _format_expiry(expiry_date) -> str:
    remaining = _format_overview_expiry(expiry_date)
    return f"{expiry_date}（剩余{remaining}）" if remaining else "未设置"


def _format_overview_expiry(expiry_date) -> str:
    """Format a valid overview date as remaining days."""
    expiry_text = str(expiry_date or "").strip()
    days_left = _expiry_days_left(expiry_text)
    return f"{max(0, days_left)}天" if days_left is not None else ""


def _parse_reset_datetime(reset_at, reset_after=None, *, now=None):
    return usage_history.parse_reset(reset_at, reset_after, now=now or datetime.now())


def _reset_parts(window):
    """Return absolute and relative reset values from one usage window."""
    if not isinstance(window, dict):
        return None, None
    reset_after = window.get("reset_after_seconds")
    if reset_after is None:
        reset_after = window.get("reset_after")
    return window.get("reset_at"), reset_after


def _window_used_percent(window):
    """Return a window percentage, treating an absent rate limit as no data."""
    if not isinstance(window, dict) or window.get("has_rate_limit", True) is False:
        return None
    return window.get("used_percent")


def _gpt_window_label(window, default):
    """Name a GPT window after its declared duration."""
    seconds = window.get("window_seconds") if isinstance(window, dict) else None
    if not isinstance(seconds, int) or seconds <= 0:
        return default
    if seconds == 7 * 24 * 60 * 60:
        return "周限额"
    if seconds % 86400 == 0:
        return f"{seconds // 86400}天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}小时"
    return default


def _format_reset_datetime(reset_at, reset_after=None) -> str:
    """Format a reset timestamp for the full-detail views."""
    parsed = _parse_reset_datetime(reset_at, reset_after)
    if parsed is not None:
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return str(reset_at or "").strip()


def _format_overview_reset_time(reset_at, reset_after=None) -> str:
    """Format a reset time as HH:MM, or a clear placeholder."""
    parsed = _parse_reset_datetime(reset_at, reset_after)
    return parsed.strftime("%H:%M") if parsed is not None else "--:--"


def _format_overview_reset_remaining(reset_at, reset_after=None) -> str:
    """Format the time until reset for a compact overview label."""
    now = datetime.now()
    parsed = _parse_reset_datetime(reset_at, reset_after, now=now)
    if parsed is None:
        return "--天"
    remaining = max(timedelta(), parsed - now)
    if remaining.days:
        return f"{remaining.days}天"
    hours, minutes = divmod(remaining.seconds // 60, 60)
    return f"{hours}小时{minutes}分"


def _mimo_source_id(api_key, region):
    if not api_key:
        return None
    return f"{region}:{hashlib.sha256(api_key.encode()).hexdigest()}"


class FetchWorker(QThread):
    result_ready = pyqtSignal(str, dict)

    def __init__(self, api_key, region, source):
        super().__init__()
        self.api_key = api_key
        self.region = region
        self.source = source

    def run(self):
        result = api_client.fetch_mimo_quota(self.api_key, self.region)
        if result["ok"]:
            result["sample_date"] = datetime.now().date().isoformat()
        self.api_key = ""
        self.result_ready.emit(self.source, result)


# ── Third-party usage probe thread ──────────────────────────────
class ThirdPartyFetchWorker(QThread):
    """Background thread for third-party usage API fetch."""
    finished = pyqtSignal(dict)

    def __init__(self, base_url: str, window: str = "7d"):
        super().__init__()
        self.base_url = base_url
        self.window = window
        self.series = usage_history.new_series()

    def run(self):
        configured = None
        try:
            key = provider_keys.read_key("wlb-relay")
            configured = bool(key)
            result = api_client.fetch_third_party_usage(self.base_url, key, self.window) if key else {
                "ok": False, "data": None, "error": "请在设置中配置与 Router 共用的 WLB API Key",
            }
        except provider_keys.ProviderKeyError as exc:
            result = {"ok": False, "data": None, "error": str(exc)}
        except Exception:
            result = {"ok": False, "data": None, "error": "WLB 用量查询失败"}
        usage_history.record_result(usage_history.WLB, result, self.series)
        result["key_configured"] = configured
        self.finished.emit(result)

# -- GPT weekly usage probe thread --
class GPTFetchWorker(QThread):
    finished = pyqtSignal(dict)

    def __init__(self, session_cookie=""):
        super().__init__()
        self.session_cookie = session_cookie
        self.series = usage_history.new_series()

    def run(self):
        result = api_client.fetch_gpt_weekly_usage(self.session_cookie)
        usage_history.record_result(usage_history.OFFICIAL, result, self.series)
        self.finished.emit(result)


class SuperGPTBalanceWorker(QThread):
    result_ready = pyqtSignal(dict)

    def __init__(self, parent=None, *, base_url=""):
        super().__init__(parent)
        self.base_url = base_url
        self.series = usage_history.new_series()

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            result = supergpt_balance.fetch_balance(self.base_url)
        except Exception:
            result = {"ok": False, "balance": None, "currency": None, "error": "SuperGPT 余额查询失败"}
        if not self.isInterruptionRequested():
            usage_history.record_result(usage_history.SUPER, result, self.series)
            self.result_ready.emit(result)


class RouterWorker(QThread):
    completed = pyqtSignal(object)

    def __init__(self, operation: str, parent=None):
        super().__init__(parent)
        self.operation = operation

    def run(self):
        self.completed.emit(router_control.run_router_operation(self.operation))


class CodeSyncWorker(QThread):
    """显式代码更新：只检查或安全快进磁盘源码，不触碰 Node Router。"""

    completed = pyqtSignal(object)

    def __init__(self, mode: str, parent=None, expected_remote: str = ""):
        super().__init__(parent)
        self.mode = mode  # "check" | "apply"
        self.expected_remote = expected_remote

    def run(self):
        project_root = os.path.dirname(os.path.abspath(__file__))
        try:
            if self.mode == "check":
                result = code_sync.run_explicit_code_check(project_root)
            else:
                result = code_sync.run_explicit_code_update(
                    project_root, expected_remote=self.expected_remote
                )
        except Exception:
            result = code_sync.SyncResult(
                code_sync.SyncStatus.FAILED, "code_sync", "代码更新执行异常"
            )
        self.completed.emit(result)


# ── Settings dialog ─────────────────────────────────────────────
class ProviderKeysWorker(QThread):
    def __init__(self, keys: dict, parent=None):
        super().__init__(parent)
        self.keys = keys
        self.error = ""

    def run(self):
        try:
            provider_keys.save_keys(self.keys)
        except provider_keys.ProviderKeyError as exc:
            self.error = str(exc)
        except Exception:
            self.error = "共享密钥保存失败，请检查 Router 安装位置和文件权限"
        finally:
            self.keys = {}


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("MiMo Token 设置")
        self.setFixedSize(500, 600)
        self.cfg = dict(cfg)
        self._keys_worker = None

        layout = QFormLayout(self)

        self.mimo_region_combo = QComboBox()
        for region in api_client.MIMO_REGIONS:
            self.mimo_region_combo.addItem(region.upper(), region)
        self.mimo_region_combo.setCurrentIndex(
            self.mimo_region_combo.findData(cfg.get("mimo_region", "cn"))
        )
        layout.addRow("MiMo 套餐区域:", self.mimo_region_combo)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(60, 3600)
        self.interval_spin.setSingleStep(60)
        self.interval_spin.setValue(cfg.get("refresh_interval", 300))
        self.interval_spin.setSuffix(" 秒")
        layout.addRow("刷新间隔:", self.interval_spin)

        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(0.3, 1.0)
        self.opacity_spin.setSingleStep(0.05)
        self.opacity_spin.setValue(cfg.get("opacity", 0.85))
        layout.addRow("透明度:", self.opacity_spin)

        self.expiry_edit = QLineEdit(str(cfg.get("expiry_date", "") or ""))
        self.expiry_edit.setPlaceholderText("例如 2026-08-31")
        renew_btn = QPushButton("续费")
        renew_btn.setAutoDefault(False)
        renew_btn.clicked.connect(self._fill_renewed_expiry)
        expiry_row = QHBoxLayout()
        expiry_row.addWidget(self.expiry_edit, 1)
        expiry_row.addWidget(renew_btn)
        layout.addRow("备用到期日（手填）:", expiry_row)

        self.expiry_alert_check = QCheckBox("剩余 3 天及以内时在 MiMo 详情中标红")
        self.expiry_alert_check.setChecked(cfg.get("expiry_alert_enabled", True))
        layout.addRow("到期提醒:", self.expiry_alert_check)

        self.snapshot_edit = QLineEdit(cfg.get("snapshot_path", ""))
        self.snapshot_edit.setPlaceholderText("留空禁用 | 例: ~/.claude/plugins/claude-hud/mimo-snapshot.json")
        layout.addRow("快照路径:", self.snapshot_edit)

        # third-party usage settings
        self.tp_base_url_edit = QLineEdit(cfg.get("third_party_base_url", "https://codex.wlbclub.com"))
        self.tp_base_url_edit.setPlaceholderText("可填主域名、/v1 或完整 /v1/usage，程序会自动规范")
        layout.addRow("WLB Base URL:", self.tp_base_url_edit)

        self.tp_api_key_edit = QLineEdit()
        self.tp_api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.tp_api_key_edit.setPlaceholderText("与 Router 共用；留空保持现有密钥")
        layout.addRow("WLB API Key:", self.tp_api_key_edit)

        self.supergpt_base_url_edit = QLineEdit(
            cfg.get("supergpt_base_url", supergpt_balance.DEFAULT_BASE_URL)
        )
        self.supergpt_base_url_edit.setPlaceholderText("可填主域名、/v1 或完整 /v1/usage")
        layout.addRow("SuperGPT Base URL:", self.supergpt_base_url_edit)

        self.supergpt_api_key_edit = QLineEdit()
        self.supergpt_api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.supergpt_api_key_edit.setPlaceholderText("与 Router 共用；留空保持现有密钥")
        layout.addRow("SuperGPT API Key:", self.supergpt_api_key_edit)

        self.gpt_session_cookie_edit = QLineEdit(cfg.get("gpt_session_cookie", ""))
        self.gpt_session_cookie_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.gpt_session_cookie_edit.setPlaceholderText("可选: ChatGPT session-token cookie，用于获取周限额")
        layout.addRow("GPT Session Cookie:", self.gpt_session_cookie_edit)

        hint = QLabel(
            "MiMo：从启动悬浮窗的进程环境读取 MIMO_API_KEY。请使用个人 Token Plan 的 tp- 专属密钥，区域须与控制台 Base URL 一致。\n"
            "剩余天数优先按官方账期结束时间（本地日期）计算，获取失败时使用备用到期日。\n"
            "快照路径: 填写后会生成 JSON 供 claude-hud 读取显示用量\n"
            "WLB: 填写 Base URL 和 API Key 后可点击标题栏切换图标显示第三方用量\n"
            "WLB / SuperGPT API Key: 与 Router 共用，保存后双方生效；留空保持不变\n"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; font-size: 11px;")
        layout.addRow(hint)

        btn_row = QHBoxLayout()
        ok_btn = QPushButton("保存")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addRow(btn_row)

    def _fill_renewed_expiry(self):
        self.expiry_edit.setText((datetime.now().date() + timedelta(days=30)).isoformat())

    def _validate_base_urls(self) -> bool:
        """保存前统一校验 Base URL；非默认域名需用户显式确认。

        与请求路径共用 ``usage_url`` 规则：默认仅 HTTPS、禁止内嵌凭据、
        查询参数与片段；校验失败不发请求、不保存。
        """
        fields = (
            ("WLB", self.tp_base_url_edit, api_client.DEFAULT_THIRD_PARTY_BASE_URL),
            ("SuperGPT", self.supergpt_base_url_edit, supergpt_balance.DEFAULT_BASE_URL),
        )
        for label, edit, default in fields:
            try:
                normalized = usage_url.validate_base_url(
                    edit.text().strip(), default_base=default, label=label
                )
            except usage_url.UsageUrlError as exc:
                QMessageBox.warning(self, f"{label} Base URL 无效", str(exc))
                edit.setFocus()
                return False
            edit.setText(normalized)
            host = usage_url.endpoint_host(normalized)
            if host and host != usage_url.endpoint_host(default):
                answer = QMessageBox.question(
                    self,
                    f"{label} Base URL 确认",
                    f"{label} Base URL 不是官方默认域名，API Key 会发送到该主机。\n"
                    "确认这是你信任的自建或第三方中转地址吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return False
                approved = set(self.cfg.get("approved_base_url_hosts") or [])
                approved.add(host)
                self.cfg["approved_base_url_hosts"] = sorted(approved)
        return True

    def accept(self):
        if self._keys_worker is not None:
            return
        if not self._validate_base_urls():
            return
        keys = {provider: edit.text().strip() for provider, edit in (
            ("wlb-relay", self.tp_api_key_edit), ("supergpt-relay", self.supergpt_api_key_edit),
        ) if edit.text().strip()}
        if not keys:
            super().accept()
            return
        self._keys_worker = ProviderKeysWorker(keys, self)
        self._keys_worker.finished.connect(self._finish_key_save)
        self.setEnabled(False)
        self._keys_worker.start()

    def _finish_key_save(self):
        worker = self._keys_worker
        self._keys_worker = None
        self.setEnabled(True)
        error = worker.error
        worker.deleteLater()
        if error:
            QMessageBox.critical(self, "共享密钥保存失败", error)
            return
        self.tp_api_key_edit.clear()
        self.supergpt_api_key_edit.clear()
        super().accept()

    def reject(self):
        if self._keys_worker is None:
            super().reject()

    def get_config(self) -> dict:
        self.cfg["mimo_region"] = self.mimo_region_combo.currentData()
        self.cfg["refresh_interval"] = self.interval_spin.value()
        self.cfg["opacity"] = self.opacity_spin.value()
        self.cfg["expiry_date"] = self.expiry_edit.text().strip()
        self.cfg["expiry_alert_enabled"] = self.expiry_alert_check.isChecked()
        self.cfg["snapshot_path"] = self.snapshot_edit.text().strip()
        self.cfg["third_party_base_url"] = self.tp_base_url_edit.text().strip() or "https://codex.wlbclub.com"
        self.cfg["supergpt_base_url"] = self.supergpt_base_url_edit.text().strip() or supergpt_balance.DEFAULT_BASE_URL
        for field in provider_keys.KEY_FIELDS:
            self.cfg.pop(field, None)
        self.cfg["gpt_session_cookie"] = self.gpt_session_cookie_edit.text().strip()
        return self.cfg


class ClaudeProfilesDialog(QDialog):
    """Edit Claude profile templates without editing JSON by hand."""

    _FIELD_LABELS = {
        "ANTHROPIC_AUTH_TOKEN": "Auth Token:",
        "ANTHROPIC_BASE_URL": "Base URL:",
        "ANTHROPIC_DEFAULT_FABLE_MODEL": "Fable Model:",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "Opus Model:",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "Sonnet Model:",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "Haiku Model:",
        "CLAUDE_CODE_SUBAGENT_MODEL": "Subagent Model:",
    }

    def __init__(self, profiles: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Claude 配置模板")
        self.setMinimumSize(650, 470)
        self.resize(700, 520)
        self._profiles = deepcopy(profiles)
        self._current_index = -1

        root_layout = QVBoxLayout(self)
        intro = QLabel(
            "在这里填写配置模板。保存只更新模板文件，不会立即切换当前 Claude 配置；\n"
            "请在托盘的“切换 Claude 配置”菜单中选择要使用的配置。"
        )
        intro.setWordWrap(True)
        root_layout.addWidget(intro)

        profile_row = QHBoxLayout()
        profile_row.addWidget(QLabel("配置名称:"))
        self.profile_combo = QComboBox()
        self.profile_combo.setMinimumWidth(260)
        profile_row.addWidget(self.profile_combo, 1)
        new_button = QPushButton("新增")
        new_button.clicked.connect(self._add_profile)
        profile_row.addWidget(new_button)
        self.delete_button = QPushButton("删除")
        self.delete_button.clicked.connect(self._delete_profile)
        profile_row.addWidget(self.delete_button)
        root_layout.addLayout(profile_row)

        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如 API-GPT 或 Mimo")
        form.addRow("显示名称:", self.name_edit)

        self._env_edits: dict[str, QLineEdit] = {}
        for key in PROFILE_ENV_KEYS:
            edit = QLineEdit()
            edit.setClearButtonEnabled(True)
            if key == "ANTHROPIC_AUTH_TOKEN":
                edit.setEchoMode(QLineEdit.EchoMode.Password)
                edit.setPlaceholderText("填写 Auth Token")
                show_token = QCheckBox("显示")
                show_token.toggled.connect(
                    lambda checked, edit=edit: edit.setEchoMode(
                        QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
                    )
                )
                token_row = QHBoxLayout()
                token_row.addWidget(edit)
                token_row.addWidget(show_token)
                field = token_row
            elif key == "ANTHROPIC_BASE_URL":
                edit.setPlaceholderText("例如 https://api.example.com")
                field = edit
            else:
                edit.setPlaceholderText("填写模型名称")
                field = edit
            self._env_edits[key] = edit
            form.addRow(self._FIELD_LABELS[key], field)
        root_layout.addLayout(form)

        token_hint = QLabel("Auth Token 默认隐藏，可直接粘贴；其余 settings.json 内容不会被修改。")
        token_hint.setStyleSheet("color: gray; font-size: 11px;")
        root_layout.addWidget(token_hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root_layout.addWidget(buttons)

        self.profile_combo.currentIndexChanged.connect(self._profile_selection_changed)
        for profile in self._profiles:
            self.profile_combo.addItem(str(profile.get("name", "")))
        if self._profiles:
            self.profile_combo.setCurrentIndex(0)
        else:
            self._add_profile()

    def _collect_current(self) -> None:
        if not 0 <= self._current_index < len(self._profiles):
            return
        profile = self._profiles[self._current_index]
        profile["name"] = self.name_edit.text().strip()
        profile["env"] = {
            key: edit.text() for key, edit in self._env_edits.items()
        }
        self.profile_combo.setItemText(self._current_index, profile["name"])

    def _load_profile(self, index: int) -> None:
        if not 0 <= index < len(self._profiles):
            self.name_edit.clear()
            for edit in self._env_edits.values():
                edit.clear()
            self.delete_button.setEnabled(False)
            return

        profile = self._profiles[index]
        self.name_edit.setText(str(profile.get("name", "")))
        env = profile.get("env", {})
        for key, edit in self._env_edits.items():
            edit.setText(str(env.get(key, "")))
        self.delete_button.setEnabled(len(self._profiles) > 1)

    def _profile_selection_changed(self, index: int) -> None:
        self._collect_current()
        self._current_index = index
        self._load_profile(index)

    def _add_profile(self) -> None:
        self._collect_current()
        existing_names = {str(profile.get("name", "")) for profile in self._profiles}
        base_name = "新配置"
        name = base_name
        suffix = 2
        while name in existing_names:
            name = f"{base_name}{suffix}"
            suffix += 1
        profile = {
            "name": name,
            "env": {key: "" for key in PROFILE_ENV_KEYS},
        }
        self._profiles.append(profile)
        self.profile_combo.addItem(name)
        self.profile_combo.setCurrentIndex(len(self._profiles) - 1)

    def _delete_profile(self) -> None:
        if len(self._profiles) <= 1 or not 0 <= self._current_index < len(self._profiles):
            return
        answer = QMessageBox.question(
            self,
            "删除配置",
            f"确定删除配置“{self._profiles[self._current_index].get('name', '')}”吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        index = self._current_index
        self._profiles.pop(index)
        new_index = min(index, len(self._profiles) - 1)
        self.profile_combo.blockSignals(True)
        try:
            self.profile_combo.removeItem(index)
            self.profile_combo.setCurrentIndex(new_index)
        finally:
            self.profile_combo.blockSignals(False)
        self._current_index = new_index
        self._load_profile(new_index)

    def _save(self) -> None:
        self._collect_current()
        try:
            save_profiles(self._profiles)
        except ClaudeProfileError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.accept()


# ── Main widget ─────────────────────────────────────────────────
class _TrayMenuProbeFilter(QObject):
    """Record the popup's Show event so "no first-popup" can be interpreted."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self._owner = owner

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show:
            self._owner._write_tray_menu_probe("menu-show")
        elif event.type() == QEvent.Type.Resize:
            self._owner._log_tray_menu_resize()
        return False


class TokenWidget(QWidget):
    def __init__(self, cfg: dict, exit_callback=None):
        super().__init__()
        self.cfg = cfg
        self._exit_callback = exit_callback
        self._usage_series = usage_history.new_series()
        self._usage_errors = {}
        self._usage_dialog = None
        self._exit_requested = False
        self._restart_requested = False
        self._drag_pos: QPoint | None = None
        self._last_error = ""
        self._mimo_error = ""
        self._tp_error = ""
        # GPT weekly usage state
        self._gpt_data: dict | None = None
        self._gpt_data_time: datetime | None = None
        self._gpt_error = ""
        self._supergpt_balance: dict | None = None
        self._supergpt_error = ""
        self._supergpt_last_update = ""
        self._supergpt_worker: SuperGPTBalanceWorker | None = None
        self._last_update = "等待更新..."
        self._router_status = ""
        self._router_status_ok: bool | None = None
        self._router_status_timer = QTimer(self)
        self._router_status_timer.setSingleShot(True)
        self._router_status_timer.timeout.connect(self._clear_router_status)
        self._pin_btn_rect = QRect()  # placeholder, set in paintEvent
        self._router_worker: RouterWorker | None = None
        self._queued_router_operation: str | None = None
        self._code_sync_worker: CodeSyncWorker | None = None
        self._code_update_action: QAction | None = None
        self._base_url_declined: set[str] = set()
        self._router_actions: list[QAction] = []
        self._claude_profiles: list[dict] = []
        self._claude_profile_actions: dict[str, QAction] = {}
        self._claude_profile_menu: QMenu | None = None
        self._claude_profile_menu_action: QAction | None = None
        self._gpt_route: str | None = None
        self._effective_gpt_route: str | None = None
        self._route_direct = False
        self._route_issue = ""
        self._route_confirmed_at = ""
        self._router_poll_timer = QTimer(self)
        self._router_poll_timer.timeout.connect(self._refresh_router_state)
        self._worker: FetchWorker | None = None
        self._mimo_source = self._sync_mimo_baseline_source(
            os.environ.get("MIMO_API_KEY", "").strip(), cfg.get("mimo_region", "cn")
        )
        self._quota: dict | None = None
        self._mimo_checked_at: datetime | None = None
        self._daily_timer = QTimer(self)
        self._daily_timer.setSingleShot(True)
        self._daily_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._daily_timer.timeout.connect(self._on_daily_timer)

        # Third-party usage state
        self._tp_data: dict | None = None
        self._tp_key_configured = False
        self._switch_rect = QRect()

        # Always-on-top: controlled by cfg; default True for backward compat
        self._always_on_top = cfg.get("always_on_top", True)
        _flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._always_on_top:
            _flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(_flags)
        self.setWindowTitle("MiMo Token Monitor")  # native title for Win32 EnumWindows
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)
        self.setFixedWidth(260)
        self._apply_size_for_mode(cfg.get("display_mode", MIMO_MODE))
        pos = self._resolve_start_position(cfg.get("position", [100, 100]))
        self.move(*pos)
        if cfg.get("position") != list(pos):
            cfg["position"] = list(pos)
            save_config(cfg)
        self.setWindowOpacity(cfg.get("opacity", 0.85))

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._do_fetch)
        interval_ms = cfg.get("refresh_interval", 300) * 1000
        self._timer.start(interval_ms)

        # 系统托盘
        self._setup_tray()

        QTimer.singleShot(500, self._do_fetch)

    def _resolve_start_position(self, raw_position) -> tuple[int, int]:
        """Keep a previously saved position visible after monitor changes."""
        try:
            position = (int(raw_position[0]), int(raw_position[1]))
        except (TypeError, ValueError, IndexError):
            position = (100, 100)

        window_rect = QRect(position[0], position[1], self.width(), self.height())
        minimum_visible = 20
        for screen in QApplication.screens():
            visible_part = window_rect.intersected(screen.availableGeometry())
            if (
                visible_part.width() >= minimum_visible
                and visible_part.height() >= minimum_visible
            ):
                return position

        primary_screen = QApplication.primaryScreen()
        if primary_screen is None:
            return (100, 100)

        available = primary_screen.availableGeometry()
        margin = 20
        x = available.left() + min(
            100, max(0, available.width() - self.width() - margin)
        )
        y = available.top() + min(
            100, max(0, available.height() - self.height() - margin)
        )
        return (x, y)

    def _apply_size_for_mode(self, mode: str) -> None:
        """Resize the window consistently when switching display modes."""
        target_height = OVERVIEW_HEIGHT if mode == OVERVIEW_MODE else BASE_HEIGHT
        if self.height() == target_height:
            return
        top_left = self.geometry().topLeft()
        self.setFixedHeight(target_height)
        screen = QApplication.screenAt(top_left)
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = screen.availableGeometry()
        x = max(geometry.left(), min(top_left.x(), geometry.right() - self.width() + 1))
        y = max(geometry.top(), min(top_left.y(), geometry.bottom() - self.height() + 1))
        self.move(x, y)

    @staticmethod
    def _normalize_overview_percent(value):
        try:
            percent = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(percent):
            return None
        return max(0.0, min(100.0, percent))

    @classmethod
    def _format_overview_percent(cls, value, configured: bool) -> str:
        if not configured:
            return "未配置"
        percent = cls._normalize_overview_percent(value)
        if percent is None:
            return "--"
        return f"{100 - percent:.1f}%"

    @staticmethod
    def _overview_row_metrics(index: int):
        """Align the first-row bar and balance with the dual-bar columns."""
        row_x = 16
        label_y = 38 + index * 34
        bar_y = 44 + index * 34
        bar_width = (228 - DUAL_BAR_GAP) // 2 if index == 0 else 228
        return row_x, label_y, bar_y, bar_width, 14

    def _mimo_used_percent(self):
        if self._quota is None:
            return None
        quota = self._quota["quota"]
        total = quota["total_credits"]
        return (total - quota["remaining_credits"]) / total * 100 if total else None

    def _mimo_expiry(self) -> tuple[str, str]:
        # 查询失败时仍保留旧积分，倒计时则按手填日期计算。
        if self._quota is not None and not self._mimo_error:
            try:
                end = api_client.parse_mimo_utc(self._quota["period"]["end_at"])
                return "账期结束", end.astimezone().date().isoformat()
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                pass
        return "手填到期", str(self.cfg.get("expiry_date") or "").strip()

    def _mimo_renewal_text(self) -> str:
        renewal = self._quota.get("auto_renew") if self._quota and not self._mimo_error else None
        state = "开" if renewal is True else "关" if renewal is False else "未知"
        return f"自动续费：{state}"

    def _build_mimo_tooltip_lines(self) -> list:
        label, expiry = self._mimo_expiry()
        plan_lines = [f"{label}（本地）: {_format_expiry(expiry)}", self._mimo_renewal_text()]
        if self._quota is None:
            return plan_lines
        quota = self._quota["quota"]
        period = self._quota["period"]
        return [
            f"Token Plan: {self._quota['plan_code']}",
            f"已用: {quota['used_credits']:,} 积分",
            f"总额: {quota['total_credits']:,} 积分",
            f"剩余: {quota['remaining_credits']:,} 积分",
            f"今日估算: {_fmt_tokens(self._daily_used)} 积分（自本地当日首次成功采样起）",
            f"账期（UTC）: {period['start_at']} 至 {period['end_at']}",
            *plan_lines,
        ]

    def _build_third_party_tooltip_lines(self) -> list:
        lines = ["WLB"]
        if self._tp_data:
            d = self._tp_data
            remaining_pct = d.get("remaining_percent") if d.get("has_rate_limit", True) else None
            used_pct = _window_used_percent(d)
            lines.append(f"剩余: {remaining_pct:.2f}%" if remaining_pct is not None else "剩余: --")
            lines.append(f"已用: {used_pct:.2f}%" if used_pct is not None else "已用: --")
            lines.append(f"窗口: {d.get('window', '7d')}")
            lines.append(f"总额: {d.get('total_percent', 100)}%")
            reset_text = _format_reset_datetime(*_reset_parts(d))
            if reset_text:
                lines.append(f"7日重置: {reset_text}")
            lines.append(f"状态: {'Active' if d.get('is_valid') else 'Inactive'}")
        return lines

    def _build_overview_tooltip_lines(self) -> list:
        lines = ["总览", f"主代理线路：{self._overview_route_text()[1]}"]
        lines.append(f"SuperGPT 余额: {self._supergpt_balance_text()}")
        if self._supergpt_balance is not None:
            layers, fraction = self._supergpt_balance_layers()
            lines.append(
                f"SuperGPT 血条: 每层 100 {self._supergpt_balance['currency']}，"
                f"{layers} 层，当前层 {fraction * 100:.2f}%"
            )
        if self._supergpt_last_update:
            lines.append(f"SuperGPT 更新于: {self._supergpt_last_update}")
        if self._supergpt_error:
            stale = "（数据已过期，继续显示上次余额）" if self._supergpt_balance else ""
            detail = self._error_display_detail("SuperGPT", self._supergpt_error)
            lines.append(f"SuperGPT{stale}: {detail}")
        lines.append(f"Token Plan 剩余: {self._format_overview_percent(self._mimo_used_percent(), bool(self._mimo_source))}")
        lines.extend(self._build_mimo_tooltip_lines())
        has_api_key = self._tp_key_configured
        tp_weekly = self._tp_data if has_api_key and isinstance(self._tp_data, dict) else None
        tp_daily = tp_weekly.get("daily") if isinstance(tp_weekly, dict) else None
        tp_daily_pct = _window_used_percent(tp_daily)
        tp_weekly_pct = _window_used_percent(tp_weekly)
        lines.append(
            f"WLB 日限额剩余: {self._format_overview_percent(tp_daily_pct, has_api_key)}"
        )
        lines.append(
            f"WLB 周限额剩余: {self._format_overview_percent(tp_weekly_pct, has_api_key)}"
        )
        reset_text = _format_reset_datetime(*_reset_parts(tp_weekly))
        if reset_text:
            lines.append(f"WLB 周重置: {reset_text}")
        has_gpt = bool(self.cfg.get("gpt_session_cookie", "").strip()) or isinstance(self._gpt_data, dict)
        gpt_pct = self._gpt_data.get("used_percent") if isinstance(self._gpt_data, dict) else None
        gpt_primary = self._gpt_data.get("primary") if isinstance(self._gpt_data, dict) else None
        gpt_secondary = self._gpt_data.get("secondary") if isinstance(self._gpt_data, dict) else None
        primary_pct = _window_used_percent(gpt_primary)
        lines.append(
            f"GPT {_gpt_window_label(gpt_primary, '5小时')}剩余: "
            f"{self._format_overview_percent(primary_pct, has_gpt)}"
        )
        lines.append(
            f"GPT {_gpt_window_label(gpt_secondary, '周限额')}剩余: "
            f"{self._format_overview_percent(gpt_pct, has_gpt)}"
        )
        if gpt_secondary is None and isinstance(self._gpt_data, dict):
            plan_type = self._gpt_data.get("plan_type")
            if isinstance(plan_type, str) and plan_type:
                lines.append(f"GPT 套餐: {plan_type}")
        if self._gpt_data_time is not None:
            lines.append(f"GPT 数据时间: {self._gpt_data_time:%Y-%m-%d %H:%M:%S}")
        return lines

    @staticmethod
    def _error_display_detail(provider: str, error: str) -> str:
        detail = str(error or "").strip()
        for prefix in (f"{provider}:", f"{provider}：", f"{provider} "):
            if detail.casefold().startswith(prefix.casefold()):
                detail = detail[len(prefix):].strip()
                break
        if detail.casefold() == provider.casefold():
            detail = ""
        return detail or "未知错误"

    def _refresh_error_state(self):
        """按当前页面显示对应供应商错误，同时保留各来源原始错误。"""
        display_mode = self.cfg.get("display_mode", MIMO_MODE)
        if display_mode == MIMO_MODE:
            self._last_error = (
                f"MiMo: {self._error_display_detail('MiMo', self._mimo_error)}"
                if self._mimo_error
                else ""
            )
        elif display_mode == THIRD_PARTY_MODE:
            self._last_error = (
                f"WLB: {self._error_display_detail('WLB', self._tp_error)}"
                if self._tp_error
                else ""
            )
        else:
            errors = (
                ("MiMo", self._mimo_error),
                ("WLB", self._tp_error),
                ("GPT", self._gpt_error),
                ("SuperGPT", self._supergpt_error),
            )
            self._last_error = next(
                (
                    f"{name}: {self._error_display_detail(name, error)}"
                    for name, error in errors
                    if error
                ),
                "",
            )

    def _setup_tray(self):
        """Initialize system tray icon and menu."""
        # 兼容 PyInstaller 打包后的路径
        base_path = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
        icon = QIcon(os.path.join(base_path, "icon.ico"))
        if icon.pixmap(16, 16).isNull():
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        QApplication.setWindowIcon(icon)
        self.setWindowIcon(icon)
        self._tray_icon = QSystemTrayIcon(icon, self)

        # 托盘右键菜单
        tray_menu = QMenu(self)
        self._tray_menu = tray_menu
        self._write_tray_menu_probe("startup", path=self._tray_menu_probe_path())
        self._tray_menu_probe_filter = _TrayMenuProbeFilter(self, tray_menu)
        tray_menu.installEventFilter(self._tray_menu_probe_filter)

        show_act = QAction("显示主窗口", self)
        show_act.triggered.connect(self._show_window)
        tray_menu.addAction(show_act)

        refresh_act = QAction("刷新", self)
        refresh_act.triggered.connect(self._do_fetch)
        tray_menu.addAction(refresh_act)
        tray_menu.addAction("Token 与额度分析…", self._open_usage)

        self._setup_claude_profile_menu(tray_menu)

        tray_menu.addSeparator()

        router_menu = tray_menu.addMenu("路由控制（状态未知）")
        self._router_menu_action = router_menu.menuAction()
        self._gpt_route_actions = {}
        for route, title in (
            ("auto", "自动（WLB → GPT → SuperGPT）"),
            ("wlb", "切换到 WLB"),
            ("supergpt", "切换到 SuperGPT"),
            ("official", "切换到 GPT"),
        ):
            action = router_menu.addAction(title)
            action.setCheckable(True)
            action.setToolTip("切换主代理供应商。已识别的 Codex 原生 GPT 子代理固定使用官方路由")
            operation = f"route-{route}"
            action.triggered.connect(
                lambda _checked=False, operation=operation: self._start_router_operation(operation)
            )
            self._gpt_route_actions[route] = action
        router_menu.addSeparator()
        enable_act = router_menu.addAction("开启路由")
        enable_act.triggered.connect(
            lambda _checked=False: self._start_router_operation("enable")
        )
        disable_act = router_menu.addAction("关闭路由")
        disable_act.triggered.connect(
            lambda _checked=False: self._start_router_operation("disable")
        )
        router_menu.addSeparator()
        restart_act = router_menu.addAction("重启路由器")
        restart_act.triggered.connect(
            lambda _checked=False: self._start_router_operation("restart")
        )
        self._code_update_action = router_menu.addAction("检查并更新代码…")
        self._code_update_action.setToolTip(
            "显式检查并快进更新磁盘源码；不会重启正在运行的 Router"
        )
        self._code_update_action.triggered.connect(self._check_code_updates)
        self._router_actions = [
            enable_act, disable_act, restart_act,
            *self._gpt_route_actions.values(),
        ]
        tray_menu.aboutToHide.connect(
            lambda: QTimer.singleShot(0, self._refresh_router_state)
        )
        tray_menu.aboutToHide.connect(lambda: self._log_tray_menu_geometry("hidden"))
        tray_menu.aboutToShow.connect(self._on_tray_menu_about_to_show)

        tray_menu.addSeparator()

        restart_widget_act = QAction("重启悬浮窗", self)
        restart_widget_act.triggered.connect(
            lambda _checked=False: self._quit_app(restart=True)
        )
        tray_menu.addAction(restart_widget_act)

        quit_act = QAction("退出", self)
        quit_act.triggered.connect(self._quit_app)
        tray_menu.addAction(quit_act)

        self._tray_icon.setContextMenu(tray_menu)
        self._tray_icon.setToolTip("MiMo Token Monitor")

        # 双击托盘图标显示/隐藏窗口
        self._tray_icon.activated.connect(self._on_tray_activated)

        self._tray_icon.show()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._refresh_router_state()
            self._router_poll_timer.start(30_000)

    def _normalize_tray_menu_geometry(self) -> None:
        """Keep the reused tray menu compact.

        QMenu::sizeHint() adds QWidget::contentsMargins() right/bottom to the
        action rects while items are still laid out from the top-left corner,
        so a stale non-zero margin renders a blank CE_MenuEmptyArea strip.
        """
        menu = getattr(self, "_tray_menu", None)
        if menu is None:
            return
        margins = menu.contentsMargins()
        if margins.left() or margins.top() or margins.right() or margins.bottom():
            # stderr is os.devnull under pythonw: this line is the only record of
            # what the margins were before the popup computed its size.
            self._write_tray_menu_probe(
                f"margins-before-popup={margins.left()},{margins.top()},"
                f"{margins.right()},{margins.bottom()}"
            )
            menu.setContentsMargins(0, 0, 0, 0)

    def _on_tray_menu_about_to_show(self) -> None:
        """Normalize margins, prove the popup hook ran, then sample final geometry."""
        menu = getattr(self, "_tray_menu", None)
        if menu is not None:
            # The popup hook only sees the pre-show widget size; keeping it in
            # the anomaly record tells whether the next inflation started here.
            self._tray_menu_pre_show_size = menu.size()
        self._normalize_tray_menu_geometry()
        if not getattr(self, "_tray_menu_probe_seen", False):
            self._tray_menu_probe_seen = True
            self._write_tray_menu_probe("first-popup")
        QTimer.singleShot(0, lambda: self._log_tray_menu_geometry("shown"))

    def _tray_menu_probe_path(self) -> str:
        """Per-process heartbeat file, so "no log" can be told apart from "no anomaly"."""
        return os.path.join(
            tempfile.gettempdir(),
            f"mimo-token-monitor-tray-menu-probe-{os.getpid()}.log",
        )

    def _write_tray_menu_probe(self, event: str, path: str | None = None) -> bool:
        """Return False when the diagnostic itself cannot write, instead of failing silently."""
        target = path or self._tray_menu_probe_path()
        if event == "startup":
            key = (os.getpid(), event, target)
            if key in _PROBE_ONCE:
                return True
            _PROBE_ONCE.add(key)
        try:
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(
                    f"{datetime.now().isoformat(timespec='seconds')} "
                    f"pid={os.getpid()} event={event}\n"
                )
            return True
        except OSError:
            return False

    def _tray_menu_log_path(self) -> str:
        """Dedicated log file: pythonw redirects stderr to os.devnull."""
        return os.path.join(tempfile.gettempdir(), "mimo-token-monitor-tray-menu.log")

    def _tray_menu_shot_path(self) -> str:
        return os.path.join(tempfile.gettempdir(), "mimo-token-monitor-tray-menu.png")

    def _log_tray_menu_resize(self) -> None:
        """Timestamp every resize that disagrees with sizeHint (the anomaly moment)."""
        menu = getattr(self, "_tray_menu", None)
        if menu is None:
            return
        hint = menu.sizeHint()
        margins = menu.contentsMargins()
        dirty = margins.left() or margins.top() or margins.right() or margins.bottom()
        if menu.size() == hint and not dirty:
            return
        self._write_tray_menu_probe(
            f"resize={menu.width()}x{menu.height()} hint={hint.width()}x{hint.height()}"
            f" margins={margins.left()},{margins.top()},{margins.right()},{margins.bottom()}"
        )

    def _log_tray_menu_geometry(self, phase: str) -> None:
        """Record tray menu geometry whenever it exceeds sizeHint or has margins."""
        menu = getattr(self, "_tray_menu", None)
        if menu is None:
            return
        hint = menu.sizeHint()
        geo = menu.geometry()
        margins = menu.contentsMargins()
        content_bottom = 0
        for action in menu.actions():
            rect = menu.actionGeometry(action)
            if rect.height() > 0:
                content_bottom = max(content_bottom, rect.y() + rect.height())
        abnormal = bool(
            margins.left() or margins.top() or margins.right() or margins.bottom()
        )
        if not abnormal and menu.isVisible():
            abnormal = (
                geo.width() > hint.width()
                or geo.height() > hint.height()
                or (content_bottom > 0 and hint.height() - content_bottom > 8)
            )
        if not abnormal:
            return

        pre_show = "?"
        pre_show_size = getattr(self, "_tray_menu_pre_show_size", None)
        if phase == "shown" and pre_show_size is not None:
            pre_show = f"{pre_show_size.width()}x{pre_show_size.height()}"
        record = (
            f"{datetime.now().isoformat(timespec='seconds')} phase={phase}"
            f" geo={geo.x()},{geo.y()},{geo.width()}x{geo.height()}"
            f" hint={hint.width()}x{hint.height()}"
            f" content_h={content_bottom}"
            f" pre_show={pre_show}"
            f" margins={margins.left()},{margins.top()},{margins.right()},{margins.bottom()}"
            f" actions={len(menu.actions())}"
        )
        style = QApplication.style()
        if style is not None:
            record += f" style={style.objectName()}"
        screen = menu.screen()
        if screen is not None:
            available = screen.availableGeometry()
            record += (
                f" screen={screen.name()} dpr={screen.devicePixelRatio()}"
                f" avail={available.width()}x{available.height()}"
            )
        record += f" dpr_window={QApplication.instance().devicePixelRatio()}"
        record += f" native={self._popup_native_size(menu)}"

        inflated = menu.isVisible() and (
            geo.width() > hint.width() or geo.height() > hint.height()
        )
        try:
            with open(self._tray_menu_log_path(), "a", encoding="utf-8") as handle:
                handle.write(record + "\n")
            if phase == "shown":
                menu.grab().save(self._tray_menu_shot_path())
        except OSError:
            pass

        # Clearing margins does not shrink an already sized popup, so undo the
        # inflation explicitly; otherwise this show keeps the blank strip.
        # QWidget::resize() keeps the top-left corner, which would lift the
        # bottom edge off the tray/taskbar anchor by the same delta, so move by
        # that delta to keep the bottom-right corner where the popup put it.
        # A popup smaller than sizeHint was legitimately clamped by the screen
        # edge; it is not inflated, so its position is left alone.
        if inflated:
            target_x = geo.x() + geo.width() - hint.width()
            target_y = geo.y() + geo.height() - hint.height()
            menu.resize(hint)
            menu.move(target_x, target_y)
            final = menu.geometry()
            self._write_tray_menu_probe(
                f"corrected={geo.width()}x{geo.height()}@{geo.x()},{geo.y()}"
                f"->{final.width()}x{final.height()}@{final.x()},{final.y()}"
            )

    @staticmethod
    def _popup_native_size(menu: QMenu) -> str:
        """Return the Win32 client/window size of the popup, to separate Qt vs frame issues."""
        handle = menu.windowHandle()
        if handle is None or sys.platform != "win32":
            return "?"
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(int(handle.winId()), ctypes.byref(rect)):
                return "?"
            return f"{rect.right - rect.left}x{rect.bottom - rect.top}"
        except Exception:
            return "?"

    def _setup_claude_profile_menu(self, tray_menu: QMenu) -> None:
        """Add a tray submenu for switching Claude Code environment templates."""
        profile_menu = tray_menu.addMenu("切换 Claude 配置")
        self._claude_profile_menu = profile_menu
        self._claude_profile_menu_action = profile_menu.menuAction()
        profile_menu.aboutToShow.connect(self._reload_claude_profile_menu)
        self._reload_claude_profile_menu()

    def _reload_claude_profile_menu(self) -> None:
        """Reload templates so hand-edited additions work without restarting."""
        profile_menu = self._claude_profile_menu
        if profile_menu is None:
            return

        profile_menu.clear()
        self._claude_profiles = []
        self._claude_profile_actions.clear()

        edit_action = profile_menu.addAction("编辑配置…")
        edit_action.triggered.connect(self._open_claude_profiles_dialog)
        profile_menu.addSeparator()
        try:
            self._claude_profiles = load_profiles()
            active_name = current_profile_name(self._claude_profiles)
        except ClaudeProfileError as exc:
            if self._claude_profile_menu_action is not None:
                self._claude_profile_menu_action.setToolTip(str(exc))
            error_action = profile_menu.addAction("配置不可用")
            error_action.setEnabled(False)
            return

        if self._claude_profile_menu_action is not None:
            self._claude_profile_menu_action.setToolTip(
                "从 claude_profiles.json 读取；只替换 Claude settings.json 的 env 配置参数"
            )
        for profile in self._claude_profiles:
            name = profile["name"]
            action = profile_menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(name == active_name)
            action.setToolTip("只替换 Claude settings.json 的 env 配置参数")
            action.triggered.connect(
                lambda _checked=False, profile=profile: self._switch_claude_profile(profile)
            )
            self._claude_profile_actions[name] = action

    def _open_claude_profiles_dialog(self) -> None:
        """Open the form used to add and edit Claude profile templates."""
        try:
            profiles = load_profiles()
        except ClaudeProfileError as exc:
            self._tray_icon.showMessage(
                "Claude 配置",
                str(exc),
                QSystemTrayIcon.MessageIcon.Warning,
                5000,
            )
            return

        dialog = ClaudeProfilesDialog(profiles, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._reload_claude_profile_menu()
            self._tray_icon.showMessage(
                "Claude 配置",
                "配置模板已保存，可从菜单选择要使用的配置",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def _switch_claude_profile(self, profile: dict) -> None:
        """Apply a profile and refresh the menu only after a successful write."""
        name = profile.get("name", "未命名配置")
        try:
            apply_profile(profile)
            for profile_name, action in self._claude_profile_actions.items():
                action.setChecked(profile_name == name)
            self._tray_icon.showMessage(
                "Claude 配置",
                f"已切换到 {name}，重启 Claude Code 后生效",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )
        except ClaudeProfileError as exc:
            # QAction can become checked before its slot runs; restore the
            # actual state so a failed write is never shown as successful.
            try:
                active_name = current_profile_name(self._claude_profiles)
            except ClaudeProfileError:
                active_name = None
            for profile_name, action in self._claude_profile_actions.items():
                action.setChecked(profile_name == active_name)
            self._tray_icon.showMessage(
                "Claude 配置切换失败",
                str(exc),
                QSystemTrayIcon.MessageIcon.Warning,
                5000,
            )

    def _set_router_state(self, enabled: bool | None):
        state = "状态未知" if enabled is None else "已开启" if enabled else "已关闭"
        self._router_menu_action.setText(f"路由控制（{state}）")

    def _set_gpt_route(self, route: str | None, effective_route: str | None = None):
        self._gpt_route = route if route in {"official", "wlb", "supergpt", "auto"} else None
        self._effective_gpt_route = (
            effective_route if effective_route in {"official", "wlb", "supergpt"} else None
        ) if self._gpt_route == "auto" else self._gpt_route
        for name, action in self._gpt_route_actions.items():
            action.setChecked(name == self._gpt_route)

    def _overview_route_text(self) -> tuple[str, str]:
        """总览短标签和悬停说明。确认时间只来自线路结果，与额度检查时间无关。"""
        if self._effective_gpt_route is None:
            if self._route_issue:
                return "线路未知", f"线路未知（{self._route_issue}）"
            if self._route_direct:
                return "路由已关闭", "路由已关闭"
            label = "自动 · 待定档" if self._gpt_route == "auto" else "线路待确认"
            return label, label
        if self._route_direct:
            name = label = "官方直连"
        else:
            name = {"official": "GPT", "wlb": "WLB", "supergpt": "SuperGPT"}[self._effective_gpt_route]
            mode = "自动" if self._gpt_route == "auto" else "手动"
            label = f"{mode} · {name}"
        if self._route_issue:
            return f"上次 · {name}", f"{self._route_issue}，上次确认 {self._route_confirmed_at}（{label}）"
        return label, f"{label}（{self._route_confirmed_at} 确认）"

    def _apply_route_result(self, result: router_control.RouterResult, *, polling: bool):
        previous = self._overview_route_text()[0]
        # 仅后台查询失败或未就绪时保留勾选和高亮。明确关闭、自动待定档均取代旧线路。
        if polling and not result.ok:
            self._route_issue = "查询失败"
        elif polling and result.gpt_route is None and result.route_enabled is not False:
            self._route_issue = "路由未就绪" if result.route_enabled else "路由状态未知"
        else:
            self._route_issue = ""
            self._route_direct = result.ok and result.route_enabled is False
            self._set_gpt_route(result.gpt_route if result.ok else None, result.gpt_effective_route)
            self._route_confirmed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if self._effective_gpt_route else ""
        if self.cfg.get("display_mode") == OVERVIEW_MODE:
            self._apply_overview_tooltip_if_needed()
        # 主动操作已由 _set_router_status 触发重绘。轮询恢复到同一线路时也要去掉历史标记。
        if polling and previous != self._overview_route_text()[0]:
            self.update()

    def _refresh_router_state(self):
        if self._exit_requested:
            return
        if self._tray_menu.isVisible():
            return
        if self._router_worker is not None:
            return
        self._router_worker = RouterWorker("status", self)
        self._router_worker.completed.connect(self._on_router_status_done)
        self._router_worker.start()

    def _finish_router_worker(self):
        worker = self._router_worker
        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self._router_worker = None
        for action in self._router_actions:
            action.setEnabled(True)

    def _on_router_status_done(self, result: router_control.RouterResult):
        self._finish_router_worker()
        self._set_router_state(result.route_enabled if result.ok else None)
        self._apply_route_result(result, polling=True)
        if self._queued_router_operation is not None:
            operation = self._queued_router_operation
            self._queued_router_operation = None
            self._start_router_operation(operation)

    def _set_router_status(
        self, message: str, ok: bool | None = None, clear_after: int = 0
    ):
        self._router_status_timer.stop()
        self._router_status = str(message).splitlines()[0][:120]
        self._router_status_ok = ok
        if clear_after > 0:
            self._router_status_timer.start(clear_after)
        self.update()

    def _clear_router_status(self):
        if not self._router_status:
            return
        self._router_status = ""
        self._router_status_ok = None
        self._apply_overview_tooltip_if_needed()
        self.update()

    def _start_router_operation(self, operation: str):
        if self._exit_requested:
            return
        # QAction 点击会自动勾选；只展示已确认成功的实际路由。
        self._set_gpt_route(self._gpt_route, self._effective_gpt_route)
        if self._router_worker is not None:
            # 后台轮询不应吞掉菜单点击；检查结束后串行执行这次操作。
            if self._router_worker.operation == "status":
                self._queued_router_operation = operation
                for action in self._router_actions:
                    action.setEnabled(False)
                self._set_router_status("等待路由状态检查完成...")
                return
            self._tray_icon.showMessage(
                "Codex Router",
                "已有路由操作正在进行",
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
            return

        labels = {
            "enable": "正在开启路由...",
            "disable": "正在关闭路由...",
            "restart": "正在重启路由器...",
            "route-auto": "正在启用自动路由...",
            "route-wlb": "正在切换到 WLB...",
            "route-supergpt": "正在切换到 SuperGPT...",
            "route-official": "正在切换到 GPT...",
        }
        for action in self._router_actions:
            action.setEnabled(False)
        self._tray_icon.showMessage(
            "Codex Router",
            labels.get(operation, "正在执行路由操作..."),
            QSystemTrayIcon.MessageIcon.Information,
            2000,
        )
        self._set_router_status(
            labels.get(operation, "正在执行路由操作...").rstrip(".")
        )
        self._router_worker = RouterWorker(operation, self)
        self._router_worker.completed.connect(self._on_router_operation_done)
        self._router_worker.start()

    def _on_router_operation_done(self, result: router_control.RouterResult):
        self._finish_router_worker()
        if result.route_enabled is not None:
            self._set_router_state(result.route_enabled)
        elif not result.ok:
            self._set_router_state(None)
        summary = result.message or ("路由操作成功" if result.ok else "路由操作失败")
        self._set_router_status(summary, result.ok, clear_after=5000)
        self._apply_route_result(result, polling=False)

        message = result.message
        if result.detail:
            message = f"{message}\n{result.detail}"
        icon = (
            QSystemTrayIcon.MessageIcon.Information
            if result.ok
            else QSystemTrayIcon.MessageIcon.Warning
        )
        self._tray_icon.showMessage("Codex Router", message, icon, 5000)

    # ── 显式代码更新（检查并更新代码） ─────────────────────────────
    def _check_code_updates(self):
        if self._exit_requested:
            return
        if self._code_sync_worker is not None:
            self._tray_icon.showMessage(
                "代码更新",
                "已有代码更新任务正在进行",
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
            return
        if self._code_update_action is not None:
            self._code_update_action.setEnabled(False)
        self._set_router_status("正在检查代码更新...")
        self._code_sync_worker = CodeSyncWorker("check", self)
        self._code_sync_worker.completed.connect(self._on_code_check_done)
        self._code_sync_worker.start()

    def _finish_code_sync_worker(self):
        worker = self._code_sync_worker
        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self._code_sync_worker = None
        if self._code_update_action is not None:
            self._code_update_action.setEnabled(True)

    def _on_code_check_done(self, check):
        self._finish_code_sync_worker()
        if not check.result.ok:
            message = check.result.message or "代码更新检查失败"
            self._set_router_status(message, False, clear_after=5000)
            self._tray_icon.showMessage(
                "代码更新", message, QSystemTrayIcon.MessageIcon.Warning, 5000
            )
            return
        if not check.has_updates:
            self._set_router_status(check.result.message, True, clear_after=5000)
            return
        if not self._confirm_code_update(check):
            self._set_router_status("已取消代码更新", None, clear_after=5000)
            return
        self._set_router_status("正在快进更新代码...")
        self._code_sync_worker = CodeSyncWorker(
            "apply", self, expected_remote=check.remote_commit
        )
        self._code_sync_worker.completed.connect(self._on_code_update_done)
        self._code_sync_worker.start()

    def _confirm_code_update(self, check) -> bool:
        """快进前展示变更范围并要求确认；默认不更新。"""
        box = QMessageBox(
            QMessageBox.Icon.Question,
            "检查并更新代码",
            f"{check.result.message}。\n"
            f"更新范围：{check.scope}。\n"
            "更新只改变磁盘源码，不会重启正在运行的 Router；\n"
            "Router 核心变更需在「路由控制 → 重启路由器」后生效。\n"
            "确认快进更新？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _on_code_update_done(self, result):
        self._finish_code_sync_worker()
        message = result.message or ("代码已更新" if result.ok else "代码更新失败")
        self._set_router_status(message, result.ok, clear_after=5000)
        text = f"{message}\n{result.detail}" if result.detail else message
        icon = (
            QSystemTrayIcon.MessageIcon.Information
            if result.ok
            else QSystemTrayIcon.MessageIcon.Warning
        )
        self._tray_icon.showMessage("代码更新", text, icon, 6000)

    def show_startup_sync_result(self, result):
        """启动器执行过同步时展示结果；跳过/无变更不打扰用户。"""
        if result.status not in (
            code_sync.SyncStatus.SUCCESS,
            code_sync.SyncStatus.FAILED,
        ):
            return
        message = result.message or ("代码已更新" if result.ok else "代码更新失败")
        text = f"{message}\n{result.detail}" if result.detail else message
        icon = (
            QSystemTrayIcon.MessageIcon.Information
            if result.ok
            else QSystemTrayIcon.MessageIcon.Warning
        )
        self._tray_icon.showMessage("代码更新", text, icon, 6000)
        self._set_router_status(message, result.ok, clear_after=8000)

    # ── Painting ────────────────────────────────────────────────
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background
        p.setBrush(QBrush(BG_COLOR))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(0, 0, self.width(), self.height(), 12, 12)

        # Title + display mode switch icon
        display_mode = self.cfg.get("display_mode", MIMO_MODE)
        font_title = QFont("Microsoft YaHei", 10, QFont.Weight.Bold)
        p.setFont(font_title)
        title_text = "总览" if display_mode == OVERVIEW_MODE else ("MiMo Token" if display_mode == MIMO_MODE else "WLB")
        p.setPen(QPen(
            ACCENT_GREEN if display_mode == THIRD_PARTY_MODE and self._effective_gpt_route == "wlb"
            else TEXT_COLOR
        ))
        p.drawText(16, 22, title_text)

        # Mode switch icon right after title
        fm = p.fontMetrics()
        title_w = int(fm.horizontalAdvance(title_text))
        switch_x = 16 + title_w + 4
        switch_y = 22 - int(fm.ascent())
        switch_h = int(fm.height())
        self._switch_rect = QRect(int(switch_x), int(switch_y), 18, switch_h)
        self._draw_switch_icon(p, self._switch_rect)

        # 置顶按钮
        self._pin_btn_rect = self._draw_pin_button(p)

        # 刷新按钮
        self._refresh_btn_rect = self._draw_refresh_button(p)

        # 最小化按钮（右上角 ─ 符号）
        self._minimize_btn_rect = self._draw_minimize_button(p)

        # Content area
        font_small = QFont("Microsoft YaHei", 9)
        p.setFont(font_small)
        p.setPen(QPen(TEXT_COLOR))

        if display_mode == OVERVIEW_MODE:
            left = self._switch_rect.right() + 4
            renewal_rect = QRect(left, 7, self._pin_btn_rect.left() - left - 4, 20)
            renewal = f"MiMo {self._mimo_renewal_text()}"
            font = QFont("Microsoft YaHei", 8)
            if QFontMetrics(font).horizontalAdvance(renewal) > renewal_rect.width():
                font.setPointSize(7)
            p.setFont(font)
            p.drawText(renewal_rect, Qt.AlignmentFlag.AlignCenter, renewal)
            self._paint_overview(p)
        elif display_mode == THIRD_PARTY_MODE:
            self._paint_third_party(p)
        elif self._quota is not None:
            quota = self._quota["quota"]
            used_percent = self._mimo_used_percent()
            p.drawText(16, 42, f"Token Plan · {self._quota['plan_code']}")
            p.drawText(200, 42, self._format_overview_percent(used_percent, True))
            self._draw_usage_progress_bar(p, used_percent / 100 if used_percent is not None else None)

            p.setPen(QPen(TEXT_COLOR))
            p.drawText(16, 78, f"已用 {_fmt_tokens(quota['used_credits'])} / {_fmt_tokens(quota['total_credits'])}")
            p.drawText(133, 66, 111, 16, Qt.AlignmentFlag.AlignRight,
                       f"剩余 {_fmt_tokens(quota['remaining_credits'])}")
            p.setPen(QPen(ACCENT_GREEN))
            p.drawText(16, 94, f"今日估算: {_fmt_tokens(self._daily_used)} 积分")
        else:
            p.setPen(QPen(DIM))
            p.drawText(16, 50, "等待数据...")

        if display_mode == MIMO_MODE:
            label, expiry = self._mimo_expiry()
            days_left = _expiry_days_left(expiry)
            warn = self.cfg.get("expiry_alert_enabled", True) and days_left is not None and days_left <= 3
            p.setPen(QPen(ACCENT_RED if warn else DIM))
            p.drawText(16, 109, f"{label} {_format_expiry(expiry)}")
            p.setPen(QPen(TEXT_COLOR))
            p.drawText(16, 124, self._mimo_renewal_text())

        # Update time / error (bottom right)
        status_y = 136 if display_mode == OVERVIEW_MODE else 134
        self._paint_refresh_status(p, status_y)

        p.end()

    def _paint_refresh_status(self, p: QPainter, status_y: int):
        """Paint a persistent update time plus an optional elided error."""
        font_tiny = QFont("Microsoft YaHei", 7)
        p.setFont(font_tiny)
        update_text = f"检查于 {self._last_update}"
        update_x = max(16, self.width() - 16 - p.fontMetrics().horizontalAdvance(update_text))
        status_text = self._router_status or self._last_error
        status_x = 16
        if self.cfg.get("display_mode") == OVERVIEW_MODE:
            label, _ = self._overview_route_text()
            if not status_text or (self._route_issue and self._effective_gpt_route):
                p.setPen(QPen(ACCENT_YELLOW if self._route_issue else DIM))
                p.drawText(status_x, status_y, label)
                status_x += p.fontMetrics().horizontalAdvance(label) + 6
        if status_text:
            status_color = (
                ACCENT_GREEN
                if self._router_status and self._router_status_ok is True
                else ACCENT_RED
                if self._router_status and self._router_status_ok is False
                else ACCENT_YELLOW
                if self._router_status
                else ACCENT_RED
            )
            p.setPen(QPen(status_color))
            error_width = max(0, update_x - status_x - 6)
            error_text = p.fontMetrics().elidedText(
                status_text,
                Qt.TextElideMode.ElideRight,
                error_width,
            )
            p.drawText(status_x, status_y, error_text)
        p.setPen(QPen(DIM))
        p.drawText(update_x, status_y, update_text)

    def _draw_usage_progress_bar(self, p: QPainter, used_fraction: float | None):
        """按剩余量绘制详情进度条，输入仍为已用比例；未知数据留空。"""
        bar_x, bar_y, bar_w, bar_h = 16, 50, 228, 14
        percent = self._normalize_overview_percent(
            float(used_fraction) * 100 if used_fraction is not None else None
        )
        remaining_fraction = 0.0 if percent is None else (100 - percent) / 100.0

        p.setBrush(QBrush(BAR_BG))
        p.drawRoundedRect(bar_x, bar_y, bar_w, bar_h, 4, 4)

        fill_w = int(bar_w * remaining_fraction)
        if fill_w > 0:
            # 当填充宽度较小时，限制圆角半径，避免超出外框圆角范围。
            fill_radius = min(4, fill_w // 2)
            p.setBrush(QBrush(_bar_color(remaining_fraction)))

            # 将填充裁剪到外框路径内，确保小比例填充也不会露出外框圆角。
            p.save()
            bar_path = QPainterPath()
            bar_path.addRoundedRect(QRectF(bar_x, bar_y, bar_w, bar_h), 4, 4)
            p.setClipPath(bar_path)
            p.drawRoundedRect(bar_x, bar_y, fill_w, bar_h, fill_radius, fill_radius)
            p.restore()

    def _draw_minimize_button(self, p: QPainter):
        """绘制右上角最小化按钮，返回按钮区域 QRect。"""
        btn_size = 20
        btn_margin = 8
        btn_x = self.width() - btn_size - btn_margin
        btn_y = btn_margin
        btn_rect = QRect(btn_x, btn_y, btn_size, btn_size)

        # 按钮背景（悬停时高亮）
        mouse_pos = self.mapFromGlobal(self.cursor().pos())
        hovered = btn_rect.contains(mouse_pos)
        p.setBrush(QBrush(QColor(255, 255, 255, 40) if hovered else QColor(255, 255, 255, 20)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(btn_rect, 4, 4)

        # 绘制 ─ 符号
        p.setPen(QPen(QColor(190, 190, 190), 2))
        line_y = btn_y + btn_size // 2
        p.drawLine(btn_x + 6, line_y, btn_x + btn_size - 6, line_y)

        return btn_rect

    def _draw_refresh_button(self, p: QPainter):
        """绘制刷新按钮，返回按钮区域 QRect。"""
        btn_size = 20
        btn_margin = 8
        gap = 4  # 与最小化按钮的间距
        min_btn_x = self.width() - btn_size - btn_margin
        btn_x = min_btn_x - btn_size - gap
        btn_y = btn_margin
        btn_rect = QRect(btn_x, btn_y, btn_size, btn_size)

        # 按钮背景（悬停时高亮）
        mouse_pos = self.mapFromGlobal(self.cursor().pos())
        hovered = btn_rect.contains(mouse_pos)
        p.setBrush(QBrush(QColor(255, 255, 255, 50) if hovered else QColor(255, 255, 255, 20)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(btn_rect, 4, 4)

        # 绘制下载图标：向下箭头 + 底座横线
        cx = int(btn_x + btn_size / 2)
        cy = int(btn_y + btn_size / 2)
        icon_color = QColor(190, 190, 190)

        p.setPen(QPen(icon_color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        # 箭头竖线
        p.drawLine(cx, cy - 4, cx, cy + 2)
        # 箭头两边
        p.drawLine(cx, cy + 2, cx - 3, cy - 1)
        p.drawLine(cx, cy + 2, cx + 3, cy - 1)
        # 底座横线
        p.drawLine(cx - 4, cy + 4, cx + 4, cy + 4)

        return btn_rect

    def _set_always_on_top(self, enabled: bool):
        """Toggle WindowStaysOnTopHint while preserving window position."""
        if self._exit_requested:
            return
        self._always_on_top = enabled
        self.cfg["always_on_top"] = enabled
        save_config(self.cfg)
        pos = self.pos()
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if enabled:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.move(pos)
        self.show()
        if enabled:
            self.raise_()
        self.update()

    def _draw_pin_button(self, p: QPainter):
        """Draw pin/unpin toggle button; returns button QRect."""
        btn_size = 20
        btn_margin = 8
        gap = 4  # spacing between buttons
        # pin is leftmost: to the left of the refresh button
        refresh_btn_x = self.width() - btn_size - btn_margin - btn_size - gap
        btn_x = refresh_btn_x - btn_size - gap
        btn_y = btn_margin
        btn_rect = QRect(btn_x, btn_y, btn_size, btn_size)

        # Hover background (same style as minimize/refresh buttons)
        mouse_pos = self.mapFromGlobal(self.cursor().pos())
        hovered = btn_rect.contains(mouse_pos)
        p.setBrush(QBrush(QColor(255, 255, 255, 40) if hovered else QColor(255, 255, 255, 20)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(btn_rect, 4, 4)

        cx = int(btn_x + btn_size / 2)
        cy = int(btn_y + btn_size / 2)

        if self._always_on_top:
            pin_color = QColor(100, 200, 255)  # bright accent when pinned
        else:
            pin_color = QColor(120, 120, 120)  # dim when unpinned

        p.setPen(QPen(pin_color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        # Pin: circle (pin head)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(int(cx - 3), int(cy - 4), 6, 6)
        # Pin: vertical shaft
        p.drawLine(int(cx), int(cy + 2), int(cx), int(cy + 5))
        # Pin: base line
        p.drawLine(int(cx - 4), int(cy + 5), int(cx + 4), int(cy + 5))

        # Unpinned: diagonal slash overlay (red)
        if not self._always_on_top:
            p.setPen(QPen(QColor(244, 67, 54), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(int(btn_x + 4), int(btn_y + btn_size - 4),
                       int(btn_x + btn_size - 4), int(btn_y + 4))

        return btn_rect

    def _draw_switch_icon(self, p: QPainter, rect: QRect):
        """Draw a compact two-way circular-arrow display mode switch icon."""
        mouse_pos = self.mapFromGlobal(self.cursor().pos())
        hovered = rect.contains(mouse_pos)
        color = QColor(200, 200, 200) if hovered else DIM

        side = min(11, int(rect.width()) - 6, int(rect.height()) - 6)
        icon_rect = QRect(
            int(rect.center().x() - side // 2),
            int(rect.center().y() - side // 2),
            int(side),
            int(side),
        )
        cx = int(icon_rect.center().x())
        cy = int(icon_rect.center().y())

        p.save()
        p.setPen(QPen(color, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(icon_rect, 35 * 16, 135 * 16)
        p.drawArc(icon_rect, 215 * 16, 135 * 16)

        # Arrowheads point into the two gaps, making the cycle direction clear.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(color))
        p.drawPolygon(QPolygonF([
            QPointF(cx + 3, cy - 4),
            QPointF(cx + 6, cy - 3),
            QPointF(cx + 4, cy - 1),
        ]))
        p.drawPolygon(QPolygonF([
            QPointF(cx - 3, cy + 4),
            QPointF(cx - 6, cy + 3),
            QPointF(cx - 4, cy + 1),
        ]))
        p.restore()

    def _toggle_display_mode(self):
        """Cycle between MiMo Token, API Usage, and overview display modes."""
        current_mode = self.cfg.get("display_mode", MIMO_MODE)
        if current_mode == MIMO_MODE:
            next_mode = THIRD_PARTY_MODE
        elif current_mode == THIRD_PARTY_MODE:
            next_mode = OVERVIEW_MODE
        else:
            next_mode = MIMO_MODE
        self._set_display_mode(next_mode)

    def _set_display_mode(self, mode: str):
        """Switch display mode and refresh."""
        if self._exit_requested:
            return
        self.cfg["display_mode"] = mode
        save_config(self.cfg)
        self._refresh_error_state()
        self._apply_size_for_mode(mode)
        self._apply_overview_tooltip_if_needed()
        self._do_fetch()
        self.update()

    def _paint_overview(self, p: QPainter):
        """Paint the overview page listing all available data sources."""
        overview_font = QFont("Microsoft YaHei", 9)
        p.setFont(overview_font)
        has_api_key = self._tp_key_configured
        has_gpt = bool(self.cfg.get("gpt_session_cookie", "").strip()) or isinstance(self._gpt_data, dict)

        rows: list[tuple[str, bool, object]] = [
            (
                "Mimo",
                bool(self._mimo_source),
                self._mimo_used_percent(),
            ),
            (
                "WLB",
                has_api_key,
                _window_used_percent(self._tp_data) if has_api_key else None,
            ),
            (
                "GPT \u5468\u9650\u989d",
                has_gpt,
                self._gpt_data.get("used_percent")
                if has_gpt and self._gpt_data is not None
                else None,
            ),
        ]

        for idx, (name, configured, raw_percent) in enumerate(rows):
            cell_x, label_y, bar_y, bar_w, bar_h = self._overview_row_metrics(idx)

            label_rect = QRect(cell_x, label_y - 14, bar_w, 18)
            if idx in (1, 2):
                if idx == 1:
                    weekly = (
                        self._tp_data
                        if configured and isinstance(self._tp_data, dict)
                        else None
                    )
                    primary = weekly.get("daily") if isinstance(weekly, dict) else None
                    secondary = weekly
                    primary_reset_at, primary_reset_after = _reset_parts(primary)
                    primary_reset_text = _format_overview_reset_time(
                        primary_reset_at, primary_reset_after
                    )
                    primary_title = f"WLB - {primary_reset_text}"
                    primary_center_text = None
                else:
                    primary = self._gpt_data.get("primary") if isinstance(self._gpt_data, dict) else None
                    secondary = self._gpt_data.get("secondary") if isinstance(self._gpt_data, dict) else None
                    secondary = secondary or (self._gpt_data if isinstance(self._gpt_data, dict) else None)
                    primary_reset_at, primary_reset_after = _reset_parts(primary)
                    primary_reset_text = _format_overview_reset_time(
                        primary_reset_at, primary_reset_after
                    )
                    primary_title = f"GPT - {primary_reset_text}"
                    primary_center_text = None
                secondary_reset_at, secondary_reset_after = _reset_parts(secondary)
                secondary_title = _format_overview_reset_remaining(
                    secondary_reset_at, secondary_reset_after
                )
                primary_text = self._format_overview_percent(
                    _window_used_percent(primary),
                    configured,
                )
                secondary_text = self._format_overview_percent(
                    _window_used_percent(secondary),
                    configured,
                )
                active_route = "wlb" if idx == 1 else "official"
                p.setPen(QPen(ACCENT_GREEN if self._effective_gpt_route == active_route else TEXT_COLOR))
                segment_width = (bar_w - DUAL_BAR_GAP) // 2
                labels = (
                    (cell_x, primary_title, primary_center_text, primary_text),
                    (
                        cell_x + segment_width + DUAL_BAR_GAP,
                        secondary_title,
                        None,
                        secondary_text,
                    ),
                )
                for segment_x, title, center_text, percent_text in labels:
                    label_font = QFont(overview_font)
                    metrics = QFontMetrics(label_font)
                    label_gap = 4
                    # Reserve the widest percentage so digit changes do not move GPT's reset time.
                    reserved_percent_width = metrics.horizontalAdvance("100.0%")
                    content_width = (
                        sum(
                            metrics.horizontalAdvance(text)
                            for text in (title, center_text)
                            if text
                        )
                        + reserved_percent_width
                        + label_gap
                    )
                    if content_width > segment_width:
                        label_font.setLetterSpacing(
                            QFont.SpacingType.PercentageSpacing,
                            max(50, int(segment_width / content_width * 100) - 5),
                        )
                        metrics = QFontMetrics(label_font)
                    p.setFont(label_font)
                    segment_rect = QRect(segment_x, label_rect.y(), segment_width, label_rect.height())
                    percent_width = metrics.horizontalAdvance(percent_text)
                    title_width = max(0, segment_width - percent_width - label_gap)
                    p.drawText(
                        QRect(segment_rect.x(), segment_rect.y(), title_width, segment_rect.height()),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        metrics.elidedText(title, Qt.TextElideMode.ElideRight, title_width),
                    )
                    if center_text:
                        p.drawText(
                            segment_rect,
                            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter,
                            center_text,
                        )
                    p.drawText(
                        segment_rect,
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                        percent_text,
                    )
                self._draw_dual_usage_bar(p, cell_x, bar_y, bar_w, bar_h, primary, secondary)
                continue

            percent_text = self._format_overview_percent(raw_percent, configured)
            if idx == 0:
                self._paint_supergpt_balance(p, cell_x + bar_w + DUAL_BAR_GAP, label_y, bar_y, bar_w, bar_h)
                _, expiry = self._mimo_expiry()
                suffix = _format_overview_expiry(expiry)
                title_text = f"{name} {suffix}" if suffix else name
                metrics = QFontMetrics(overview_font)
                title_width = max(
                    0, label_rect.width() - metrics.horizontalAdvance(percent_text) - 4
                )
                title_rect = QRect(
                    label_rect.x(), label_rect.y(), title_width, label_rect.height()
                )
                p.setPen(QPen(TEXT_COLOR))
                title_font = QFont(overview_font)
                if metrics.horizontalAdvance(title_text) > title_width:
                    title_font.setPointSize(8)
                    metrics = QFontMetrics(title_font)
                p.setFont(title_font)
                p.drawText(
                    title_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics.elidedText(title_text, Qt.TextElideMode.ElideRight, title_width),
                )

                p.setPen(QPen(TEXT_COLOR))
                p.setFont(overview_font)
                p.drawText(
                    label_rect,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    percent_text,
                )
            p.setBrush(QBrush(BAR_BG))
            p.drawRoundedRect(cell_x, bar_y, bar_w, bar_h, 4, 4)

            percent = self._normalize_overview_percent(raw_percent)
            fraction = 0.0 if percent is None else (100 - percent) / 100.0
            fill_w = int(bar_w * fraction)
            if fill_w > 0:
                fill_radius = min(4, fill_w // 2)
                p.setBrush(QBrush(_bar_color(fraction)))
                p.save()
                bar_path = QPainterPath()
                bar_path.addRoundedRect(QRectF(cell_x, bar_y, bar_w, bar_h), 4, 4)
                p.setClipPath(bar_path)
                p.drawRoundedRect(cell_x, bar_y, fill_w, bar_h, fill_radius, fill_radius)
                p.restore()

    def _supergpt_balance_text(self):
        if self._supergpt_balance is None:
            return "--"
        symbol = "¥" if self._supergpt_balance["currency"] == "CNY" else "$"
        return f"{symbol}{self._supergpt_balance['balance']:.2f}"

    def _supergpt_balance_layers(self):
        """每 100 原币种为一层；整百余额停留在当前满层。"""
        if self._supergpt_balance is None:
            return 0, 0.0
        balance = self._supergpt_balance["balance"]
        if not math.isfinite(balance) or balance <= 0:
            return 0, 0.0
        complete, remainder = divmod(balance, 100)
        return int(complete) + int(remainder > 0), remainder / 100 if remainder else 1.0

    def _paint_supergpt_balance(self, p, x, label_y, bar_y, width, height):
        text = self._supergpt_balance_text()
        title = "API余额"
        font = QFont("Microsoft YaHei", 9)
        while font.pointSize() > 7 and QFontMetrics(font).horizontalAdvance(title + text) + 4 > width:
            font.setPointSize(font.pointSize() - 1)
        metrics = QFontMetrics(font)
        label_width = metrics.horizontalAdvance(title)
        value_x = x + label_width + 4
        value_width = max(0, width - label_width - 4)
        p.setFont(font)
        p.setPen(QPen(ACCENT_GREEN if self._effective_gpt_route == "supergpt" else TEXT_COLOR))
        p.drawText(QRect(x, label_y - 14, label_width, 18), Qt.AlignmentFlag.AlignVCenter, title)
        p.setPen(QPen(DIM if self._supergpt_balance is None else TEXT_COLOR))
        p.drawText(QRect(value_x, label_y - 14, value_width, 18),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   metrics.elidedText(text, Qt.TextElideMode.ElideRight, value_width))
        layers, fraction = self._supergpt_balance_layers()
        background = BAR_BG if layers <= 1 else BALANCE_LAYER_COLORS[(layers - 2) % len(BALANCE_LAYER_COLORS)]
        color = _bar_color(fraction) if layers <= 1 else BALANCE_LAYER_COLORS[(layers - 1) % len(BALANCE_LAYER_COLORS)]
        self._draw_overview_bar(p, x, bar_y, width, height, fraction, color, background)
        if layers > 1:
            p.save()
            marker_font = QFont("Microsoft YaHei", 7, QFont.Weight.Bold)
            p.setFont(marker_font)
            p.setPen(QPen(QColor(20, 20, 20)))
            marker_rect = QRect(x + 3, bar_y, max(0, width - 6), height)
            p.drawText(marker_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       QFontMetrics(marker_font).elidedText(
                           f"×{layers}", Qt.TextElideMode.ElideRight, marker_rect.width()))
            p.restore()

    def _draw_overview_bar(self, p, x, y, width, height, fraction, color, background=BAR_BG):
        p.setBrush(QBrush(background))
        p.setPen(QPen(TEXT_COLOR))
        p.drawRoundedRect(x, y, width, height, 4, 4)
        if fraction <= 0:
            return
        fill_width = max(1, int(width * fraction))
        fill_radius = min(4, fill_width // 2)
        p.setBrush(QBrush(color))
        p.save()
        path = QPainterPath()
        path.addRoundedRect(QRectF(x, y, width, height), 4, 4)
        p.setClipPath(path)
        p.drawRoundedRect(x, y, fill_width, height, fill_radius, fill_radius)
        p.restore()

    def _draw_dual_usage_bar(self, p: QPainter, x: int, y: int, width: int, height: int,
                             primary: dict | None, secondary: dict | None):
        """按剩余量绘制两个独立窗口，缺失窗口留空。"""
        gap = DUAL_BAR_GAP
        segment_width = (width - gap) // 2
        for segment_x, window in (
            (x, primary),
            (x + segment_width + gap, secondary),
        ):
            percent = self._normalize_overview_percent(_window_used_percent(window))
            fraction = 0.0 if percent is None else (100 - percent) / 100.0
            self._draw_overview_bar(p, segment_x, y, segment_width, height,
                                    fraction, _bar_color(fraction))

    def _paint_third_party(self, p: QPainter):
        """Paint third-party usage data in the content area."""
        d = self._tp_data or {}
        has_data = self._tp_data is not None
        is_valid = d.get("is_valid", False)
        used_pct = self._normalize_overview_percent(_window_used_percent(d))

        # Remaining percentage prominently
        p.setPen(QPen(ACCENT_GREEN if has_data and is_valid else DIM))
        font_accent = QFont("Microsoft YaHei", 10, QFont.Weight.Bold)
        p.setFont(font_accent)
        remaining_text = f"剩余 {100 - used_pct:.2f}%" if used_pct is not None else "剩余 --"
        p.drawText(16, 42, remaining_text)

        # 进度条始终可见，按剩余比例填充，未知数据留空。
        font_small = QFont("Microsoft YaHei", 9)
        p.setFont(font_small)
        used_frac = used_pct / 100.0 if used_pct is not None else None
        p.setPen(QPen(TEXT_COLOR))
        self._draw_usage_progress_bar(p, used_frac)

        # Details line
        p.setPen(QPen(TEXT_COLOR))
        if has_data:
            used_text = f"{used_pct:.2f}%" if used_pct is not None else "--"
            details = f"已用 {used_text} | {d.get('window', '7d')} | {d.get('total_percent', 100)}%"
        else:
            details = "等待 API 数据 | 7d | 100%"
        p.drawText(16, 80, details)

        # Status
        status_text = "Active" if is_valid else "Inactive" if has_data else "等待"
        p.setPen(QPen(ACCENT_GREEN if is_valid else ACCENT_RED if has_data else DIM))
        p.drawText(16, 98, f"状态: {status_text}")

        reset_text = _format_reset_datetime(*_reset_parts(d)) if has_data else ""
        if reset_text:
            p.setPen(QPen(DIM))
            reset_line = f"7日重置: {reset_text}"
            reset_line = p.fontMetrics().elidedText(
                reset_line,
                Qt.TextElideMode.ElideRight,
                228,
            )
            p.drawText(
                QRect(16, 104, 228, 16),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                reset_line,
            )

    def _confirm_base_url_first_use(
        self, label: str, base_url: str, default_base: str
    ) -> bool:
        """旧配置中的非默认域名首次使用前必须确认；确认前不发送共享 Key。

        已确认主机记入 ``approved_base_url_hosts`` 持久化；本会话内拒绝过的
        主机不再重复询问，但依旧不发送密钥。无效 URL 直接放行给请求层，
        由其在发送密钥前拒绝。
        """
        try:
            normalized = usage_url.validate_base_url(
                base_url, default_base=default_base, label=label
            )
        except usage_url.UsageUrlError:
            return True
        host = usage_url.endpoint_host(normalized)
        if not host or host == usage_url.endpoint_host(default_base):
            return True
        approved = set(self.cfg.get("approved_base_url_hosts") or [])
        if host in approved:
            return True
        if host in self._base_url_declined:
            return False
        answer = QMessageBox.question(
            self,
            f"{label} Base URL 首次使用确认",
            f"{label} Base URL 使用非默认域名 {host}（可能来自旧配置）。\n"
            "确认前不会向该主机发送共享 API Key。\n"
            "是否信任该地址并继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._base_url_declined.add(host)
            return False
        approved.add(host)
        self.cfg["approved_base_url_hosts"] = sorted(approved)
        save_config(self.cfg)
        return True

    def _do_fetch_supergpt_balance(self):
        if self._exit_requested or self.cfg.get("display_mode", MIMO_MODE) != OVERVIEW_MODE:
            return
        if self._supergpt_worker is not None:
            return
        if not self._confirm_base_url_first_use(
            "SuperGPT",
            self.cfg.get("supergpt_base_url", ""),
            supergpt_balance.DEFAULT_BASE_URL,
        ):
            self._on_supergpt_balance_done({
                "ok": False,
                "balance": None,
                "currency": None,
                "error": "SuperGPT Base URL 非默认域名未确认，已跳过查询（未发送共享 Key）",
            })
            return
        self._supergpt_worker = SuperGPTBalanceWorker(
            self,
            base_url=self.cfg.get("supergpt_base_url", ""),
        )
        self._supergpt_worker.series = self._usage_series
        self._supergpt_worker.result_ready.connect(self._on_supergpt_balance_done)
        self._supergpt_worker.finished.connect(self._finish_supergpt_worker)
        self._supergpt_worker.start()

    def _finish_supergpt_worker(self):
        worker = self._supergpt_worker
        self._supergpt_worker = None
        if worker is not None:
            worker.wait()
            worker.deleteLater()

    def _on_supergpt_balance_done(self, result: dict):
        if self._exit_requested:
            return
        self._usage_errors["SuperGPT"] = result.get("history_error")
        if result.get("ok") and result.get("balance") is not None:
            self._supergpt_balance = result
            self._supergpt_error = ""
            self._supergpt_last_update = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        else:
            self._supergpt_error = result.get("error") or "余额查询失败"
        self._refresh_error_state()
        self._apply_overview_tooltip_if_needed()
        self.update()

    def _do_fetch_third_party(self):
        """Dispatch third-party usage fetch."""
        if self._exit_requested:
            return
        worker = getattr(self, "_tp_worker", None)
        if worker is not None and worker.isRunning():
            return
        base_url = self.cfg.get("third_party_base_url", "https://codex.wlbclub.com")
        if not self._confirm_base_url_first_use(
            "WLB", base_url, api_client.DEFAULT_THIRD_PARTY_BASE_URL
        ):
            self._on_third_party_fetch_done({
                "ok": False,
                "error": "WLB Base URL 非默认域名未确认，已跳过查询（未发送共享 Key）",
            })
            return
        self._tp_worker = ThirdPartyFetchWorker(base_url)
        self._tp_worker.series = self._usage_series
        self._tp_worker.finished.connect(self._on_third_party_fetch_done)
        self._tp_worker.start()

    def _on_third_party_fetch_done(self, result: dict):
        """Handle third-party usage fetch result."""
        if self._exit_requested:
            return
        self._usage_errors["WLB"] = result.get("history_error")
        if result.get("key_configured") is not None:
            self._tp_key_configured = result["key_configured"]
        if result.get("ok"):
            self._tp_key_configured = True
            self._tp_data = result.get("data")
            self._tp_error = ""
        else:
            self._tp_error = result.get("error", "第三方用量查询失败")
        self._refresh_error_state()
        self._last_update = datetime.now().strftime("%H:%M:%S")
        self._apply_overview_tooltip_if_needed()
        self.update()

    # ── Mouse events ────────────────────────────────────────────
    def _do_fetch_gpt(self):
        """Dispatch GPT weekly usage fetch."""
        if self._exit_requested:
            return
        if hasattr(self, "_gpt_worker") and self._gpt_worker.isRunning():
            return
        session_cookie = self.cfg.get("gpt_session_cookie", "")
        self._gpt_worker = GPTFetchWorker(session_cookie)
        self._gpt_worker.series = self._usage_series
        self._gpt_worker.finished.connect(self._on_gpt_fetch_done)
        self._gpt_worker.start()

    def _on_gpt_fetch_done(self, result: dict):
        """Handle GPT weekly usage fetch result."""
        if self._exit_requested:
            return
        self._usage_errors["官方"] = result.get("history_error")
        if result.get("ok"):
            data = result.get("data")
            if isinstance(data, dict) and data.get("source") == "local_jsonl":
                observed_at = _parse_reset_datetime(data.get("observed_at"))
                if observed_at is not None and (
                    self._gpt_data_time is None or observed_at > self._gpt_data_time
                ):
                    self._gpt_data = data
                    self._gpt_data_time = observed_at
                details = "；".join(str(error) for error in data.get("source_errors", []) if error)
                self._gpt_error = "实时查询失败，数据已过期，显示本地历史数据或上次数据"
                if observed_at is None:
                    self._gpt_error += "；本地历史数据时间无效"
                if details:
                    self._gpt_error += f"：{details}"
            else:
                self._gpt_data = data
                self._gpt_data_time = datetime.now()
                self._gpt_error = ""
        else:
            detail = result.get("error", "GPT \u7528\u91cf\u67e5\u8be2\u5931\u8d25")
            self._gpt_error = (
                f"数据已过期，继续显示上次数据：{detail}"
                if self._gpt_data is not None
                else detail
            )
        self._refresh_error_state()
        self._last_update = datetime.now().strftime("%H:%M:%S")
        self._apply_overview_tooltip_if_needed()
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = None
            # 检测是否点击显示模式切换图标
            if hasattr(self, '_switch_rect') and self._switch_rect.contains(e.pos()):
                self._toggle_display_mode()
                e.accept()
                return
            # 检测是否点击置顶按钮
            if hasattr(self, '_pin_btn_rect') and self._pin_btn_rect.contains(e.pos()):
                self._set_always_on_top(not self._always_on_top)
                e.accept()
                return
            # 检测是否点击刷新按钮
            if hasattr(self, '_refresh_btn_rect') and self._refresh_btn_rect.contains(e.pos()):
                self._do_fetch()
                e.accept()
                return
            # 检测是否点击最小化按钮
            if hasattr(self, '_minimize_btn_rect') and self._minimize_btn_rect.contains(e.pos()):
                self.close()
                e.accept()
                return
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            e.accept()

    def mouseMoveEvent(self, e):
        if self._drag_pos is not None and e.buttons() & Qt.MouseButton.LeftButton:
            new_pos = e.globalPosition().toPoint() - self._drag_pos

            screen = QApplication.screenAt(e.globalPosition().toPoint())
            if screen:
                geo = screen.availableGeometry()
                w, h = self.width(), self.height()
                x, y = new_pos.x(), new_pos.y()

                geo_right = geo.x() + geo.width()
                geo_bottom = geo.y() + geo.height()
                if x < geo.x() + SNAP_THRESHOLD:
                    x = geo.x()
                elif x + w > geo_right - SNAP_THRESHOLD:
                    x = geo_right - w

                if y < geo.y() + SNAP_THRESHOLD:
                    y = geo.y()
                elif y + h > geo_bottom - SNAP_THRESHOLD:
                    y = geo_bottom - h

                new_pos = QPoint(x, y)

            # Inter-window snap (ETF Tracker / other MiMo instance)
            # Win32 GetWindowRect returns physical pixel coordinates.
            # On dpr>1 monitors these differ from Qt logical coordinates,
            # so we convert to physical space before snapping, then back.
            try:
                own_hwnd = int(self.winId())
                rects = window_snap.get_other_window_rects(own_hwnd)
                if rects:
                    # Determine the screen where the window currently is
                    snap_screen = QApplication.screenAt(new_pos) or screen
                    if snap_screen:
                        scr_geo = snap_screen.geometry()
                        scr_origin = (scr_geo.x(), scr_geo.y())
                        dpr = window_snap.normalize_dpr(snap_screen.devicePixelRatio())
                    else:
                        scr_origin = (0, 0)
                        dpr = 1.0

                    # Convert own position/size to physical pixels
                    phys_pos = window_snap.qt_to_physical_position(
                        (new_pos.x(), new_pos.y()), scr_origin, dpr,
                    )
                    phys_size = window_snap.qt_to_physical_size(
                        (self.width(), self.height()), dpr,
                    )
                    # Threshold in physical pixels
                    phys_threshold = max(1, round(SNAP_THRESHOLD * dpr))

                    # Snap in physical space (rects are already physical)
                    phys_snapped = window_snap.snap_position(
                        phys_pos, phys_size, rects, phys_threshold,
                    )

                    # Convert back to Qt logical coordinates
                    qt_pos = window_snap.physical_to_qt_position(
                        phys_snapped, scr_origin, dpr,
                    )
                    new_pos = QPoint(qt_pos[0], qt_pos[1])
            except Exception:
                pass

            self.move(new_pos)
            e.accept()
        else:
            # 鼠标悬停时更新按钮高亮状态，并切换光标
            pos = e.position().toPoint()
            on_btn = False
            if hasattr(self, '_minimize_btn_rect') and self._minimize_btn_rect.contains(pos):
                on_btn = True
            if hasattr(self, '_refresh_btn_rect') and self._refresh_btn_rect.contains(pos):
                on_btn = True
            if hasattr(self, '_pin_btn_rect') and self._pin_btn_rect.contains(pos):
                on_btn = True
            if hasattr(self, '_switch_rect') and self._switch_rect.contains(pos):
                on_btn = True
            new_cursor = Qt.CursorShape.PointingHandCursor if on_btn else Qt.CursorShape.ArrowCursor
            if self.cursor().shape() != new_cursor:
                self.setCursor(QCursor(new_cursor))
                self.update()

    def mouseReleaseEvent(self, e):
        if self._exit_requested:
            return
        if e.button() == Qt.MouseButton.LeftButton and self._drag_pos is not None:
            self._drag_pos = None
            self.cfg["position"] = [self.x(), self.y()]
            save_config(self.cfg)

    def mouseDoubleClickEvent(self, e):
        self._do_fetch()

    def closeEvent(self, event):
        """拦截关闭事件，最小化到系统托盘而非退出。"""
        event.ignore()
        self.hide()
        self._tray_icon.showMessage(
            "MiMo Token Monitor",
            "程序已最小化到系统托盘，双击图标可恢复窗口。",
            QSystemTrayIcon.MessageIcon.Information,
            2000
        )

    def _on_tray_activated(self, reason):
        """处理托盘图标点击事件。"""
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_window()

    def _show_window(self):
        """显示并激活窗口。"""
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def _quit_app(self, _checked=False, *, restart=False):
        """真正退出应用程序；退出请求发出后忽略重复请求。"""
        if self._exit_requested:
            return
        if any(dialog._keys_worker is not None for dialog in self.findChildren(SettingsDialog)):
            self._tray_icon.showMessage(
                "共享密钥", "密钥保存完成后再退出",
                QSystemTrayIcon.MessageIcon.Warning, 3000,
            )
            return
        if self._router_worker is not None and self._router_worker.isRunning():
            self._tray_icon.showMessage(
                "Codex Router",
                "路由操作完成后再退出",
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
            return
        self._restart_requested = restart
        self._exit_requested = True
        if self._usage_dialog:
            self._usage_dialog.stop()
        self.setEnabled(False)
        self._timer.stop()
        self._daily_timer.stop()
        self._router_poll_timer.stop()
        if self._worker is not None:
            self._worker.wait()
        if self._supergpt_worker is not None:
            self._supergpt_worker.requestInterruption()
            self._supergpt_worker.wait()
        if self._exit_callback is not None:
            self._exit_callback()
        else:
            self.finish_quit()

    def finish_quit(self):
        self._tray_icon.hide()
        QApplication.quit()

    def contextMenuEvent(self, e):
        menu = QMenu(self)

        refresh_act = QAction("刷新", self)
        refresh_act.triggered.connect(self._do_fetch)
        menu.addAction(refresh_act)
        menu.addAction("Token 与额度分析…", self._open_usage)

        settings_act = QAction("设置", self)
        settings_act.triggered.connect(self._open_settings)
        menu.addAction(settings_act)

        debug_act = QAction("查看原始数据", self)
        debug_act.triggered.connect(self._show_debug)
        menu.addAction(debug_act)

        menu.addSeparator()

        quit_act = QAction("退出", self)
        quit_act.triggered.connect(self._quit_app)
        menu.addAction(quit_act)

        pos = e.globalPos()
        # Position the popup before Qt creates its native window so it uses the click screen's DPI.
        menu.move(pos)
        menu.exec(pos)

    def _do_fetch(self):
        if self._exit_requested:
            return
        self._last_update = datetime.now().strftime("%H:%M:%S")
        self.update()
        display_mode = self.cfg.get("display_mode", MIMO_MODE)
        self._do_fetch_mimo()
        if display_mode in (THIRD_PARTY_MODE, OVERVIEW_MODE):
            self._do_fetch_third_party()
        if display_mode == OVERVIEW_MODE:
            self._do_fetch_supergpt_balance()
        self._do_fetch_gpt()

    def _sync_mimo_baseline_source(self, api_key, region):
        source = _mimo_source_id(api_key, region)
        baseline = self.cfg.get("mimo_quota_baseline")
        saved_source = baseline.get("source") if isinstance(baseline, dict) else None
        configured = region in api_client.MIMO_REGIONS and api_key.startswith("tp-") and len(api_key) > 3
        if configured and saved_source and saved_source != source:
            del self.cfg["mimo_quota_baseline"]
            save_config(self.cfg)
        return source

    def _do_fetch_mimo(self):
        if self._exit_requested:
            return
        api_key = os.environ.get("MIMO_API_KEY", "").strip()
        region = self.cfg.get("mimo_region", "cn")
        source = self._sync_mimo_baseline_source(api_key, region)
        if source != self._mimo_source:
            self._mimo_source = source
            self._quota = None
            self._daily_timer.stop()
            self._mimo_checked_at = None
            self._mimo_error = ""
            self._refresh_error_state()
            self._apply_overview_tooltip_if_needed()
            self._write_snapshot()
            self.update()
        if self.cfg.get("display_mode") == THIRD_PARTY_MODE and not self.cfg.get("snapshot_path"):
            return
        if source is None:
            self._on_fetch_done(source, {"ok": False, "error": "请设置环境变量 MIMO_API_KEY"})
        elif self._worker is None:
            self._worker = FetchWorker(api_key, region, source)
            self._worker.result_ready.connect(self._on_fetch_done)
            self._worker.finished.connect(self._finish_mimo_worker)
            self._worker.start()

    def _finish_mimo_worker(self):
        worker = self._worker
        self._worker = None
        worker.deleteLater()
        if worker.source != self._mimo_source:
            self._do_fetch_mimo()

    def _on_fetch_done(self, source, result: dict):
        if self._exit_requested or source != self._mimo_source:
            return
        self._mimo_checked_at = datetime.now(timezone.utc)
        if result["ok"]:
            self._quota = result["data"]
            sample_date = result.get("sample_date") or datetime.now().date().isoformat()
            self._update_daily_baseline(source, self._quota, sample_date)
            self._schedule_daily_timer()
            self._mimo_error = ""
        else:
            self._mimo_error = result.get("error") or "额度查询失败"
            if self._quota is not None:
                self._mimo_error = f"数据已过期：{self._mimo_error}"
        self._refresh_error_state()
        self._last_update = datetime.now().strftime("%H:%M:%S")
        self._apply_overview_tooltip_if_needed()
        self._write_snapshot()
        self.update()

    def _apply_overview_tooltip_if_needed(self):
        """Build tooltip for the current display mode."""
        display_mode = self.cfg.get("display_mode", MIMO_MODE)
        if display_mode == MIMO_MODE:
            lines = self._build_mimo_tooltip_lines()
        elif display_mode == THIRD_PARTY_MODE:
            lines = self._build_third_party_tooltip_lines()
        else:
            lines = self._build_overview_tooltip_lines()
        if display_mode == OVERVIEW_MODE:
            if self._mimo_error:
                lines.append(
                    "Token Plan 错误: "
                    f"{self._error_display_detail('MiMo', self._mimo_error)}"
                )
            if self._tp_error:
                lines.append(
                    f"WLB 错误: {self._error_display_detail('WLB', self._tp_error)}"
                )
            if self._gpt_error:
                lines.append(
                    "GPT \u5468\u9650\u989d \u9519\u8bef: "
                    f"{self._error_display_detail('GPT', self._gpt_error)}"
                )
        elif self._last_error:
            lines.append(f"错误: {self._last_error}")
        if self._router_status:
            lines.append(f"状态: {self._router_status}")
        tooltip_text = "\n".join(lines)
        self.setToolTip(tooltip_text)
        if hasattr(self, '_tray_icon'):
            self._tray_icon.setToolTip(tooltip_text[:128] if len(tooltip_text) > 128 else tooltip_text)

    @property
    def _daily_used(self):
        baseline = self.cfg.get("mimo_quota_baseline")
        if self._quota is not None and baseline and baseline["date"] == datetime.now().date().isoformat():
            return baseline["last"] - baseline["first"]
        return None

    def _schedule_daily_timer(self):
        now = datetime.now()
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        # Recheck the wall clock after sleep or a timezone change, without polling the API.
        delay_ms = math.ceil((midnight - now).total_seconds() * 1000)
        self._daily_timer.start(min(delay_ms, 60_000))

    def _on_daily_timer(self):
        if self._daily_used is not None:
            self._schedule_daily_timer()
            return
        self._apply_overview_tooltip_if_needed()
        self._write_snapshot()
        self.update()

    def _update_daily_baseline(self, source, data, today):
        used = data["quota"]["used_credits"]
        period = data["period"]
        identity = {"source": source, "date": today, "start": period["start_at"], "end": period["end_at"]}
        previous = self.cfg.get("mimo_quota_baseline")
        first = used
        if isinstance(previous, dict) and all(previous.get(k) == v for k, v in identity.items()):
            initial, last = previous.get("first"), previous.get("last")
            if type(initial) is int and type(last) is int and 0 <= initial <= last <= used:
                first = initial
        current = {**identity, "first": first, "last": used}
        if current != previous:
            self.cfg["mimo_quota_baseline"] = current
            save_config(self.cfg)
        return used - first

    def _write_snapshot(self):
        snapshot_path = self.cfg.get("snapshot_path")
        if snapshot_path:
            data = self._quota or {}
            quota = data.get("quota", {})
            snapshot_writer.write_snapshot(
                snapshot_path=snapshot_path,
                plan_code=data.get("plan_code"),
                plan_used=quota.get("used_credits"),
                plan_total=quota.get("total_credits"),
                daily_used=self._daily_used,
                updated_at=self._mimo_checked_at,
                expiry_date=self.cfg.get("expiry_date"),
                error=self._mimo_error or None,
            )

    # ── Actions ─────────────────────────────────────────────────
    def usage_warnings(self):
        for label, error in self._usage_errors.items():
            if error:
                yield f"{label} {error}"
        for label, error in (("WLB", self._tp_error), ("SuperGPT", self._supergpt_error),
                             ("官方", self._gpt_error)):
            if error:
                yield f"{label} 最近查询未取得实时数据"
        if self.cfg.get("display_mode") != OVERVIEW_MODE:
            yield "切到总览可定时采集全部线路"

    def _open_usage(self):
        if self._exit_requested:
            return
        if self._usage_dialog is None:
            self._usage_dialog = UsageDialog(self)
        dialog = self._usage_dialog
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()
        dialog.reload()

    def _open_settings(self):
        if self._exit_requested:
            return
        dlg = SettingsDialog(self.cfg, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            if self._exit_requested:
                return
            updated = dlg.get_config()
            # A refresh can finish while the settings dialog is open.
            if "mimo_quota_baseline" in self.cfg:
                updated["mimo_quota_baseline"] = self.cfg["mimo_quota_baseline"]
            self.cfg = updated
            self._usage_series = usage_history.new_series()
            save_config(self.cfg)
            self.setWindowOpacity(self.cfg.get("opacity", 0.85))
            self.update()
            interval_ms = self.cfg.get("refresh_interval", 300) * 1000
            self._timer.setInterval(interval_ms)
            self._do_fetch()

    def _show_debug(self):
        if self._quota is None:
            text = self._mimo_error or "尚无额度数据"
        else:
            text = json.dumps(self._quota, indent=2, ensure_ascii=False)
        QMessageBox.information(self, "最近一次成功的 MiMo 额度响应", text)
