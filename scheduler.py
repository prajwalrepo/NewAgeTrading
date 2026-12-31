# =============================================================================
# CENTRAL SCHEDULER - Coordinates all 4 stock scanner scripts
# 
# Features:
# 1. Runs scripts based on specific days & times to avoid rate limiting
# 2. Configurable schedule for each script (e.g., NIFTY only on Fri 9:15-3:30)
# 3. Dry-run mode (logs without sending broker requests)
# 4. Staggered API calls with delay between scripts
# 5. Central logging for all scripts
# 6. Easy to add more scripts
# =============================================================================

import os
import sys
import json
import logging
import threading
import subprocess
import time
import smtplib
import mimetypes
import re
import hashlib
from collections import deque
from datetime import datetime, timedelta, time as dt_time, timezone
from email.message import EmailMessage
from html import escape as html_escape
from pathlib import Path
from enum import Enum

from openpyxl import Workbook
from openpyxl import load_workbook
from openpyxl.styles import Font

# Configure central logging
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
RUN_LOG_DIR = LOG_DIR / "script_runs"
RUN_LOG_DIR.mkdir(exist_ok=True)
CONFIG_FILE = Path(__file__).parent / "scheduler_config.json"
ENV_FILE = Path(__file__).parent / ".env"
MONTHLY_REPORT_DIR = RUN_LOG_DIR / "monthly"
MONTHLY_REPORT_DIR.mkdir(exist_ok=True)

log_file = LOG_DIR / f"scheduler_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(name)s] - %(message)s',
    handlers=[
        logging.FileHandler(log_file),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("SCHEDULER")


class DayOfWeek(Enum):
    """Day enumeration"""
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


# ============================================================================
# SCHEDULE CONFIGURATION - Define when each script should run
# ============================================================================
SCRIPTS_SCHEDULE = {
    "NIFTYIntra": {
        "script_name": "NIFTYIntra.py",
        "description": "NIFTY Intraday FNO Strategy",
        "enabled": False,
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.FRIDAY],
        "run_time_start": "09:13",  # IST
        "run_time_end": "15:30",
        "api_delay_seconds": 10,  # Delay before starting this script (to space out API calls)
        "send_signal_emails": True,  # Email alerts on buy/sell signals
    },
    
    "SENSEXINTRA": {
        "script_name": "SENSEXINTRA.py",
        "description": "SENSEX Intraday FNO Strategy",
        "enabled": False,
        "run_days": [DayOfWeek.WEDNESDAY, DayOfWeek.THURSDAY],
        "run_days_of_month": None,  # Every day of month
        "run_time_start": "09:30",
        "run_time_end": "15:16",
        "api_delay_seconds": 10,  # Start 30 sec after NIFTY to avoid rate limit
        "send_signal_emails": True,  # Email alerts on buy/sell signals
    },

    "320trade": {
        "script_name": "320trade.py",
        "description": "Expiry-day 3:20 ATM CE+PE Straddle Strategy",
        "enabled": True,
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY, DayOfWeek.THURSDAY, DayOfWeek.FRIDAY],
        "run_time_start": "15:18",
        "run_time_end": "15:30",
        "api_delay_seconds": 0,
        "send_signal_emails": False,  # One final summary after close, not every signal
    },
    
    "OILMINI": {
        "script_name": "OILMINI.py",
        "description": "Crude Oil Mini Options Strategy",
        "enabled": False,
        "exclusive_group": "MCX_COMMODITY",
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY, 
                     DayOfWeek.THURSDAY, DayOfWeek.FRIDAY],
        "run_days_of_month": [1, 4, 5, 6, 7, 8, 11, 12, 13, 14, 15],
        "run_time_start": "16:00",
        "run_time_end": "23:30",  # MCX trades longer
        "api_delay_seconds": 10,  # Start 60 sec after NIFTY
        "send_signal_emails": True,  # Email alerts on buy/sell signals
    },
    
    "NATGASMINI": {
        "script_name": "NATGASMINI.py",
        "description": "Natural Gas Mini Options Strategy",
        "enabled": True,
        "exclusive_group": "MCX_COMMODITY",
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY, 
                     DayOfWeek.THURSDAY, DayOfWeek.FRIDAY],
        "run_days_of_month": [1, 4, 5, 6, 11, 12, 18, 19, 20, 21],
        "run_time_start": "16:00",
        "run_time_end": "23:30",  # MCX trades longer
        "api_delay_seconds": 10,  # Start 90 sec after NIFTY
        "send_signal_emails": True,  # Email alerts on buy/sell signals
    },

    "SupperWeekScan": {
        "script_name": "SupperWeekScan.py",
        "description": "Weekly stock scanner using supertrend logic",
        "enabled": False,
        "run_days": [DayOfWeek.FRIDAY],
        "run_time_start": "23:00",
        "run_time_end": "23:05",
        "api_delay_seconds": 0,
        "send_signal_emails": True,
    },

    "SupperDayScan": {
        "script_name": "SupperDayScan.py",
        "description": "Daily stock scanner using Groww daily candles",
        "enabled": False,
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY,
                     DayOfWeek.THURSDAY, DayOfWeek.FRIDAY, DayOfWeek.SATURDAY,
                     DayOfWeek.SUNDAY],
        "run_time_start": "23:30",
        "run_time_end": "23:59",
        "run_once_per_window": True,
        "api_delay_seconds": 0,
        "send_signal_emails": True,
        "send_daily_summary_on_stop": False,
    },

    "yfday": {
        "script_name": "yfday.py",
        "description": "Daily Yahoo Finance Supertrend scanner",
        "enabled": False,
        "run_days": [DayOfWeek.MONDAY, DayOfWeek.TUESDAY, DayOfWeek.WEDNESDAY, DayOfWeek.THURSDAY, DayOfWeek.FRIDAY],
        "run_time_start": "20:00",
        "run_time_end": "21:00",
        "run_once_per_window": True,
        "api_delay_seconds": 0,
        "send_signal_emails": True,
        "send_daily_summary_on_stop": False,
    },

    "yfweek": {
        "script_name": "yfweek.py",
        "description": "Weekly Yahoo Finance Supertrend scanner",
        "enabled": False,
        "run_days": [DayOfWeek.FRIDAY],
        "run_time_start": "20:00",
        "run_time_end": "20:30",
        "run_once_per_window": True,
        "api_delay_seconds": 0,
        "send_signal_emails": True,
        "send_daily_summary_on_stop": False,
    },
}


# ============================================================================
# GLOBAL CONFIGURATION
# ============================================================================
CONFIG = {
    "timezone_offset_minutes": 330,  # IST (UTC+5:30)
    "check_interval_seconds": 60,    # Check every 60 seconds if script should run
    "dry_run": False,                # Set True to test without sending broker requests
    "enable_all_day_logging": True,  # Keep logs running all day
    "restart_crashed_scripts": False,  # Auto-restart if script crashes
    "api_rate_limit_spacing": True,  # Space out API calls
    "log_retention_days": 2,
    "email_notifications": {
        "enabled": False,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "use_ssl": True,
        "smtp_username": "",
        "smtp_password": "",
        "from_email": "",
        "to_emails": [],
        "send_on_signals": False,
        "send_daily_summary_on_stop": True,
        "scan_report_recipients": [],  # Recipients for scan reports
    },
}


# ============================================================================
# Helper Functions
# ============================================================================

def get_ist_time():
    """Get current time in IST"""
    offset = timedelta(minutes=CONFIG["timezone_offset_minutes"])
    return datetime.now(timezone(offset))


def _merge_dict(base, updates):
    """Recursively merge updates into base."""
    for key, value in (updates or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge_dict(base[key], value)
        else:
            base[key] = value
    return base


def load_env_file():
    """Load private SMTP and broker credentials from .env or process environment."""
    if ENV_FILE.exists():
        try:
            with ENV_FILE.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key and not os.getenv(key):
                        os.environ[key] = value
        except Exception as exc:
            logger.error(f"[CONFIG] Failed to read {ENV_FILE.name}: {exc}")

    email_cfg = CONFIG["email_notifications"]
    smtp_password = (
        os.getenv("SMTP_PASSWORD", "").strip()
        or os.getenv("GMAIL_APP_PASSWORD", "").strip()
        or os.getenv("EMAIL_PASSWORD", "").strip()
        or os.getenv("SMTP_APP_PASSWORD", "").strip()
    )
    smtp_username = (
        os.getenv("SMTP_USERNAME", "").strip()
        or os.getenv("GMAIL_USERNAME", "").strip()
        or os.getenv("EMAIL_USERNAME", "").strip()
    )
    if smtp_password:
        email_cfg["smtp_password"] = smtp_password
    if smtp_username:
        email_cfg["smtp_username"] = smtp_username


def _normalize_run_day(day_value):
    """Convert configured day values to weekday integers."""
    if isinstance(day_value, DayOfWeek):
        return day_value.value
    if isinstance(day_value, int):
        return day_value
    if isinstance(day_value, str):
        enum_value = DayOfWeek.__members__.get(day_value.strip().upper())
        if enum_value is not None:
            return enum_value.value
    return None


def load_scheduler_config():
    """Load optional scheduler overrides from scheduler_config.json."""
    load_env_file()
    if not CONFIG_FILE.exists():
        logger.info(f"[CONFIG] Using in-file schedule defaults (missing {CONFIG_FILE.name})")
        return

    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as config_handle:
            data = json.load(config_handle)
    except Exception as exc:
        logger.error(f"[CONFIG] Failed to read {CONFIG_FILE.name}: {exc}")
        return

    global_settings = data.get("global_settings")
    if isinstance(global_settings, dict):
        _merge_dict(CONFIG, {k: v for k, v in global_settings.items() if k != "email_notifications"})
        if isinstance(global_settings.get("email_notifications"), dict):
            _merge_dict(CONFIG["email_notifications"], global_settings["email_notifications"])

    email_settings = data.get("email_notifications")
    if isinstance(email_settings, dict):
        _merge_dict(CONFIG["email_notifications"], email_settings)

    scripts_data = data.get("scripts")
    if isinstance(scripts_data, dict):
        for script_key, overrides in scripts_data.items():
            if not isinstance(overrides, dict):
                continue
            if script_key not in SCRIPTS_SCHEDULE:
                SCRIPTS_SCHEDULE[script_key] = {}
            previous_enabled = SCRIPTS_SCHEDULE[script_key].get("enabled")
            _merge_dict(SCRIPTS_SCHEDULE[script_key], overrides)
            current_enabled = SCRIPTS_SCHEDULE[script_key].get("enabled")
            if "enabled" in overrides and previous_enabled != current_enabled:
                logger.info(
                    f"[CONFIG] {script_key}.enabled overridden from {previous_enabled} to {current_enabled} by {CONFIG_FILE.name}"
                )

    logger.info(f"[CONFIG] Loaded scheduler settings from {CONFIG_FILE.name}")


def parse_time(time_str):
    """Parse HH:MM format to time object"""
    return datetime.strptime(time_str, "%H:%M").time()


def _format_date_component(ts):
    return ts.strftime("%d%b")


def _format_time_component(ts):
    return ts.strftime("%H%M").lstrip("0") or "0"


def _use_single_daily_run_log(config_key):
    """Return True when a script should append to one daily run log file."""
    return str(config_key).upper() == "320TRADE"


def build_daily_run_log_path(config_key, ts):
    """Build a single per-day run log filename for scripts that avoid per-run files."""
    return RUN_LOG_DIR / f"{config_key}{_format_date_component(ts)}.log"


def build_temp_run_log_path(config_key, started_at):
    """Create a temporary log path until the script ends and we know the stop time."""
    if _use_single_daily_run_log(config_key):
        return build_daily_run_log_path(config_key, started_at)
    return RUN_LOG_DIR / f"{config_key}{_format_date_component(started_at)}{_format_time_component(started_at)}_RUNNING.log"


def build_final_run_log_path(config_key, started_at, ended_at):
    """Build the final per-run log filename using the end time for the completed run."""
    return RUN_LOG_DIR / f"{config_key}{_format_date_component(started_at)}{_format_time_component(ended_at)}.log"


def _dedupe_path(path_obj):
    """Avoid overwriting an existing path by appending a counter."""
    if not path_obj.exists():
        return path_obj

    counter = 1
    while True:
        candidate = path_obj.with_name(f"{path_obj.stem}_{counter}{path_obj.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def append_run_log(log_path, message):
    """Append a line to the per-run log file."""
    try:
        with Path(log_path).open("a", encoding="utf-8") as log_handle:
            log_handle.write(f"{message}\n")
    except Exception as exc:
        logger.error(f"[LOG] Failed to write run log {log_path}: {exc}")


def cleanup_old_logs():
    """Delete scheduler logs older than the configured retention window."""
    retention_days = int(CONFIG.get("log_retention_days", 2) or 2)
    cutoff = datetime.now() - timedelta(days=retention_days)
    deleted_count = 0

    for directory in (LOG_DIR, RUN_LOG_DIR):
        try:
            for entry in directory.iterdir():
                if not entry.is_file():
                    continue
                try:
                    modified_at = datetime.fromtimestamp(entry.stat().st_mtime)
                    if modified_at < cutoff:
                        entry.unlink()
                        deleted_count += 1
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    logger.error(f"[LOG] Failed to remove old log {entry.name}: {exc}")
        except FileNotFoundError:
            continue

    if deleted_count:
        logger.info(f"[LOG] Deleted {deleted_count} log file(s) older than {retention_days} day(s)")


def send_email_notification(
    subject,
    body,
    attachment_path=None,
    html_body=None,
    recipients=None,
    high_priority=False,
    attachment_paths=None,
):
    """Send an email notification if SMTP is configured."""
    email_cfg = CONFIG.get("email_notifications", {})
    if not email_cfg.get("enabled", False):
        return False

    recipients = recipients or email_cfg.get("to_emails") or []
    smtp_host = str(email_cfg.get("smtp_host", "") or "").strip()
    smtp_username = str(email_cfg.get("smtp_username", "") or "").strip()
    smtp_password = str(email_cfg.get("smtp_password", "") or "").strip()
    from_email = str(email_cfg.get("from_email", smtp_username) or smtp_username).strip()
    smtp_port = int(email_cfg.get("smtp_port", 465) or 465)

    if not smtp_host or not from_email or not recipients:
        logger.warning("[EMAIL] Skipping email; SMTP host, sender, or recipients are missing")
        return False

    if not smtp_username or not smtp_password:
        logger.warning("[EMAIL] Skipping email; SMTP credentials are missing")
        return False

    unique_recipients = []
    seen_recipients = set()
    for recipient in recipients:
        normalized_recipient = str(recipient).strip()
        recipient_key_part = normalized_recipient.lower()
        if normalized_recipient and recipient_key_part not in seen_recipients:
            unique_recipients.append(normalized_recipient)
            seen_recipients.add(recipient_key_part)
    recipients = unique_recipients
    if not recipients:
        logger.warning("[EMAIL] Skipping email; SMTP host, sender, or recipients are missing")
        return False

    recipient_key = tuple(sorted(seen_recipients))
    is_daily_summary = str(subject).startswith("[DAILY SUMMARY]")
    attachment_key = []
    for attachment_path in list(attachment_paths or []) + (
        [attachment_path] if attachment_path is not None else []
    ):
        attachment = Path(attachment_path)
        if attachment.exists():
            stat = attachment.stat()
            attachment_key.append((str(attachment), stat.st_size, stat.st_mtime_ns))
        else:
            attachment_key.append(str(attachment))

    if is_daily_summary:
        email_key = (subject, recipient_key)
    else:
        payload_key = hashlib.sha256(
            json.dumps(
                [
                    str(body),
                    str(html_body or ""),
                    attachment_key,
                ],
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        email_key = (subject, recipient_key, payload_key)

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = from_email
    message["To"] = ", ".join(recipients)
    if high_priority:
        message["X-Priority"] = "1"
        message["X-MSMail-Priority"] = "High"
        message["Importance"] = "high"

    message.set_content(body)
    if html_body:
        message.add_alternative(str(html_body), subtype="html")

    attachments = list(attachment_paths or [])
    if attachment_path is not None:
        attachments.append(attachment_path)
    for attachment_path in attachments:
        attachment = Path(attachment_path)
        if attachment.exists():
            content_type, _ = mimetypes.guess_type(attachment.name)
            maintype, subtype = (content_type or "application/octet-stream").split("/", 1)
            with attachment.open("rb") as file_handle:
                message.add_attachment(
                    file_handle.read(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=attachment.name,
                )

    now = time.monotonic()
    with EMAIL_SEND_GUARD_LOCK:
        expired_keys = [
            key for key, sent_at in EMAIL_SEND_GUARD.items()
            if now - sent_at >= (
                86400 if str(key[0]).startswith("[DAILY SUMMARY]") else 300
            )
        ]
        for key in expired_keys:
            EMAIL_SEND_GUARD.pop(key, None)
        if email_key in EMAIL_SEND_GUARD:
            logger.info("[EMAIL] Suppressed duplicate email: %s", subject)
            return False
        EMAIL_SEND_GUARD[email_key] = now

    try:
        if email_cfg.get("use_ssl", True):
            with smtplib.SMTP_SSL(smtp_host, smtp_port) as smtp:
                smtp.login(smtp_username, smtp_password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(smtp_host, smtp_port) as smtp:
                smtp.starttls()
                smtp.login(smtp_username, smtp_password)
                smtp.send_message(message)
        with EMAIL_SEND_GUARD_LOCK:
            EMAIL_SEND_GUARD[email_key] = time.monotonic()
        logger.info(f"[EMAIL] Sent: {subject}")
        return True
    except KeyboardInterrupt:
        with EMAIL_SEND_GUARD_LOCK:
            EMAIL_SEND_GUARD.pop(email_key, None)
        logger.warning(f"[EMAIL] Interrupted while sending '{subject}'")
        return False
    except Exception as exc:
        with EMAIL_SEND_GUARD_LOCK:
            EMAIL_SEND_GUARD.pop(email_key, None)
        logger.error(f"[EMAIL] Failed to send '{subject}': {exc}")
        return False


def finalize_run_log(run_context, ended_at, reason, exit_code=None):
    """Finalize a per-script run log by appending stop status and renaming it."""
    run_log_path = Path(run_context["run_log_path"])
    append_run_log(
        run_log_path,
        f"[{ended_at.strftime('%Y-%m-%d %H:%M:%S %Z')}] [STOPPED] Reason={reason} ExitCode={exit_code}",
    )

    if _use_single_daily_run_log(run_context["config_key"]):
        # For daily consolidated logs we keep appending to the same file.
        run_context["run_log_path"] = run_log_path
        return Path(run_context["run_log_path"])

    final_path = _dedupe_path(build_final_run_log_path(run_context["config_key"], run_context["started_at"], ended_at))
    try:
        run_log_path.rename(final_path)
        run_context["run_log_path"] = final_path
    except Exception as exc:
        logger.error(f"[LOG] Failed to finalize run log for {run_context['config_key']}: {exc}")
    return Path(run_context["run_log_path"])


def stop_script(run_context, script_config, reason, terminate_process=True):
    """Stop a running script and finalize its log."""
    process = run_context["process"]

    if terminate_process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    output_thread = run_context.get("output_thread")
    if output_thread is not None:
        output_thread.join()

    ended_at = get_ist_time()
    exit_code = process.poll()
    final_log_path = finalize_run_log(run_context, ended_at, reason, exit_code=exit_code)
    logger.info(f"[STOPPED] {run_context['config_key']} stopped | Reason={reason} | ExitCode={exit_code} | Log={final_log_path.name}")
    if reason not in {"Scheduler stopped by user", "Process exited unexpectedly"}:
        email_daily_trade_summary(run_context, reason, script_config)
    return exit_code


def classify_process_exit(run_context, exit_code):
    """Classify script exits so fatal repeated errors can be suppressed for the current window."""
    recent_output = [line.strip() for line in run_context.get("recent_output", []) if str(line).strip()]
    normalized_output = "\n".join(recent_output[-10:]).lower()

    if (
        "authentication failed" in normalized_output
        or "authorisation failed" in normalized_output
        or "required permissions" in normalized_output
    ):
        return "auth_failure", "Authentication failed / API permission issue", True

    if recent_output:
        for line in reversed(recent_output):
            if "[ERROR]" in line or "traceback" in line.lower():
                return f"exit_{exit_code}:{line[:120]}", line[:200], False

    if exit_code == 0:
        return "unexpected_exit_0", "Process exited early without staying alive", False

    return f"exit_{exit_code}", f"Process exited with code {exit_code}", False


def clear_failure_block_if_needed(config_key, script_config, blocked_failures):
    """Allow retries again after the active run window has ended."""
    if config_key in blocked_failures and not should_script_run_now(script_config):
        blocked_failures.pop(config_key, None)


def get_conflicting_running_script(config_key, script_config, running_processes):
    """Return another running script in the same exclusive group, if any."""
    exclusive_group = str(script_config.get("exclusive_group") or "").strip()
    if not exclusive_group:
        return None

    for other_key, run_context in running_processes.items():
        if other_key == config_key:
            continue
        if run_context["process"].poll() is not None:
            continue
        other_group = str(SCRIPTS_SCHEDULE.get(other_key, {}).get("exclusive_group") or "").strip()
        if other_group == exclusive_group:
            return other_key
    return None


def handle_process_state_changes(running_processes, script_launch_logged, blocked_failures):
    """Detect exited child scripts promptly and trigger stop email/restart flow."""
    for config_key in list(running_processes.keys()):
        run_context = running_processes.get(config_key)
        if run_context is None:
            continue

        process = run_context["process"]
        if process.poll() is None:
            continue

        returncode = process.returncode
        failure_signature, failure_summary, is_fatal = classify_process_exit(run_context, returncode)

        if is_fatal:
            run_context["failure_signature"] = failure_signature
            run_context["failure_summary"] = failure_summary
            logger.error(f"[CRASH] {config_key} crashed (exit code: {returncode})")
            stop_script(
                run_context,
                SCRIPTS_SCHEDULE[config_key],
                reason="Process exited unexpectedly",
                terminate_process=False,
            )
            crash_subject = f"[SCRIPT CRASH] {config_key}"
            crash_body = (
                f"Script: {config_key}\n"
                f"Exit code: {returncode}\n"
                f"Failure: {failure_summary}\n"
                f"Stopped at: {get_ist_time().strftime('%Y-%m-%d %H:%M:%S IST')}"
            )
            recipients = CONFIG.get("email_notifications", {}).get("error_recipients")
            send_email_notification(crash_subject, crash_body, recipients=recipients, high_priority=True)

            del running_processes[config_key]
            script_launch_logged.discard(config_key)
            blocked_failures[config_key] = {
                "signature": failure_signature,
                "summary": failure_summary,
                "blocked_at": get_ist_time(),
            }
            logger.error(f"[BLOCKED] {config_key} blocked for current run window: {failure_summary}")
            continue

        if returncode == 0 and _is_scan_script(config_key, run_context.get("script_name", "")):
            logger.info(f"[COMPLETE] {config_key} completed normally")
            stop_script(
                run_context,
                SCRIPTS_SCHEDULE[config_key],
                reason="Scanner completed normally",
                terminate_process=False,
            )
            del running_processes[config_key]
            script_launch_logged.discard(config_key)
            continue

        if returncode == 0:
            logger.info(f"[COMPLETE] {config_key} completed normally")
            stop_script(
                run_context,
                SCRIPTS_SCHEDULE[config_key],
                reason="Script completed normally",
                terminate_process=False,
            )
            del running_processes[config_key]
            script_launch_logged.discard(config_key)
            continue

        failure_signature, failure_summary, is_fatal = classify_process_exit(run_context, returncode)
        run_context["failure_signature"] = failure_signature
        run_context["failure_summary"] = failure_summary
        logger.error(f"[CRASH] {config_key} crashed (exit code: {returncode})")
        stop_script(
            run_context,
            SCRIPTS_SCHEDULE[config_key],
            reason="Process exited unexpectedly",
            terminate_process=False,
        )
        crash_subject = f"[SCRIPT CRASH] {config_key}"
        crash_body = (
            f"Script: {config_key}\n"
            f"Exit code: {returncode}\n"
            f"Failure: {failure_summary}\n"
            f"Stopped at: {get_ist_time().strftime('%Y-%m-%d %H:%M:%S IST')}"
        )
        recipients = CONFIG.get("email_notifications", {}).get("signal_recipients")
        send_email_notification(crash_subject, crash_body, recipients=recipients, high_priority=True)

        del running_processes[config_key]
        script_launch_logged.discard(config_key)

        if is_fatal:
            blocked_failures[config_key] = {
                "signature": failure_signature,
                "summary": failure_summary,
                "blocked_at": get_ist_time(),
            }
            logger.error(f"[BLOCKED] {config_key} blocked for current run window: {failure_summary}")
            continue

        if CONFIG.get("restart_crashed_scripts") and should_script_run_now(SCRIPTS_SCHEDULE[config_key]):
            logger.info(f"[RESTART] Restarting {config_key}...")
            time.sleep(5)
            relaunched = launch_script(
                SCRIPTS_SCHEDULE[config_key]["script_name"],
                config_key,
            )
            if relaunched:
                running_processes[config_key] = relaunched
                script_launch_logged.add(config_key)


def monitored_sleep(seconds, running_processes, script_launch_logged, blocked_failures):
    """Sleep in short intervals so crash handling is not delayed."""
    end_time = time.time() + max(float(seconds), 0)
    while time.time() < end_time:
        handle_process_state_changes(running_processes, script_launch_logged, blocked_failures)
        remaining = end_time - time.time()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))


def get_run_window_key(script_config):
    """Build a stable key for a one-shot daily run window."""
    now = get_ist_time()
    return (
        now.date().isoformat(),
        str(script_config.get("run_time_start", "00:00")),
        str(script_config.get("run_time_end", "23:59")),
    )


def should_script_run_now(script_config):
    """Determine if a script should run at this moment"""
    if not script_config.get("enabled", True):
        return False
    
    now = get_ist_time()
    current_day = now.weekday()
    current_day_of_month = now.day
    current_time = now.time()
    
    allowed_days = script_config.get("run_days", [])
    run_start = parse_time(script_config.get("run_time_start", "00:00"))
    run_end = parse_time(script_config.get("run_time_end", "23:59"))
    
    # Check if today (weekday) is an allowed day
    normalized_days = [day for day in (_normalize_run_day(item) for item in allowed_days) if day is not None]
    if normalized_days and current_day not in normalized_days:
        return False

    # Check if today (day of month) is allowed
    run_days_of_month = script_config.get("run_days_of_month")
    if run_days_of_month is not None:
        # If specific days are configured, check if today is one of them
        if current_day_of_month not in run_days_of_month:
            return False
    # If run_days_of_month is None, allow any day of month
    
    # Check if current time is within trading window
    if not (run_start <= current_time <= run_end):
        return False
    
    return True


TRADE_SIGNAL_FIELDS = (
    "Script", "Side", "Time", "Symbol", "Strike", "Price", "Reason",
    "Lots", "LotSize", "Qty", "OrderPlaced", "BuyAt", "SellAt", "PnL", "HighestPrice",
)
TRADE_SIGNAL_FIELD_PATTERN = re.compile(
    r"(?:^|\s)(" + "|".join(TRADE_SIGNAL_FIELDS) + r")="
)
PRICE_MILESTONE_FIELDS = (
    "Script", "Basis", "Time", "Symbol", "Side", "Strike", "Qty", "OrderPlaced",
    "Entry", "Price", "Move", "Direction", "Peak",
)
PRICE_MILESTONE_FIELD_PATTERN = re.compile(
    r"(?:^|\s)(" + "|".join(PRICE_MILESTONE_FIELDS) + r")="
)
NEXT_CANDLE_WARNING_FIELDS = (
    "Script", "Time", "Symbol", "Side", "Strike", "Entry", "Open", "Close",
    "Qty", "OrderPlaced",
)
NEXT_CANDLE_WARNING_FIELD_PATTERN = re.compile(
    r"(?:^|\s)(" + "|".join(NEXT_CANDLE_WARNING_FIELDS) + r")="
)
BASE_TRADE_REPORT_COLUMNS = (
    "Script", "Side", "Time", "Symbol", "Strike", "Price", "Reason", "Lots",
    "Lot Size", "Qty", "Order Placed",
)
LEGACY_TRADE_REPORT_COLUMNS = BASE_TRADE_REPORT_COLUMNS
TRADE_REPORT_COLUMNS = (*BASE_TRADE_REPORT_COLUMNS, "Highest Price", "PnL")
MONTHLY_TRADE_COLUMNS = (
    "#", "Trade Date", "Strike", "CE/PE", "Buy Time", "Buy Price",
    "Buy Reason", "Sell Time", "Sell Price", "Sell Reason", "Quantity",
    "Real Order (YES/NO)", "Max Price", "Max Price Time",
    "First Red Candle Time", "PnL (INR)",
)
MONTHLY_TRADE_KEY_COLUMN = "Trade Key"
DAILY_SUMMARY_COLUMNS = (
    "Side (CE/PE)", "Action", "Time", "Strike", "Price", "Reason", "Qty",
    "PnL", "Order Placed", "Highest Price Observed",
)
TRADE_REPORT_LOCK = threading.Lock()
PRICE_MILESTONE_EMAIL_GUARD = {}
NEXT_CANDLE_WARNING_EMAIL_GUARD = {}
TRADE_EVENT_EMAIL_GUARD = {}
DAILY_LIMIT_EMAIL_GUARD = {}
EMAIL_SEND_GUARD = {}
EMAIL_SEND_GUARD_LOCK = threading.Lock()


def _initialize_trade_report_sheet(workbook):
    sheet = workbook.active
    sheet.title = "Trades"
    sheet.append((*TRADE_REPORT_COLUMNS, "Event Key"))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"
    for index, width in enumerate((18, 12, 24, 36, 12, 14, 48, 12, 12, 12, 16, 18), start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.column_dimensions[sheet.cell(row=1, column=len(TRADE_REPORT_COLUMNS) + 1).column_letter].hidden = True
    return sheet


def parse_trade_signal(line):
    """Parse one structured trade event from script output."""
    if "[TRADE SIGNAL]" not in line:
        return None

    matches = list(TRADE_SIGNAL_FIELD_PATTERN.finditer(line))
    fields = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
        fields[match.group(1)] = line[start:end].strip()

    required_fields = ("Script", "Side", "Time", "Symbol", "Strike", "Price", "Reason", "OrderPlaced")
    if any(not fields.get(field) for field in required_fields):
        return None
    if fields["Side"].upper() not in {"BUY", "SELL"} or fields["OrderPlaced"].upper() not in {"YES", "NO"}:
        return None

    return {
        "Script": fields["Script"],
        "Side": fields["Side"].upper(),
        "Time": fields["Time"],
        "Symbol": fields["Symbol"],
        "Strike": fields["Strike"],
        "Price": fields["Price"],
        "Reason": fields["Reason"],
        "Lots": fields.get("Lots", ""),
        "Lot Size": fields.get("LotSize", ""),
        "Qty": fields.get("Qty", ""),
        "Order Placed": fields["OrderPlaced"].upper(),
        "Buy At": fields.get("BuyAt", ""),
        "Sell At": fields.get("SellAt", ""),
        "PnL": fields.get("PnL", ""),
        "Highest Price": fields.get("HighestPrice", ""),
        "Highest Price Observed": fields.get("HighestPrice", ""),
    }


def parse_price_milestone(line):
    """Parse one price milestone event from script output."""
    if "[PRICE MILESTONE]" not in line:
        return None

    matches = list(PRICE_MILESTONE_FIELD_PATTERN.finditer(line))
    fields = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
        fields[match.group(1)] = line[start:end].strip()

    required_fields = (
        "Script", "Time", "Symbol", "Side", "Strike", "OrderPlaced", "Entry", "Price", "Move", "Direction"
    )
    if any(not fields.get(field) for field in required_fields):
        return None

    if fields["OrderPlaced"].upper() not in {"YES", "NO"}:
        return None

    return {
        "Script": fields["Script"],
        "Time": fields["Time"],
        "Symbol": fields["Symbol"],
        "Side": fields["Side"],
        "Strike": fields["Strike"],
        "Qty": fields.get("Qty", ""),
        "Order Placed": fields["OrderPlaced"].upper(),
        "Entry": fields["Entry"],
        "Price": fields["Price"],
        "Move": fields["Move"],
        "Direction": fields["Direction"].upper(),
        "Peak": fields.get("Peak", ""),
    }


def parse_next_candle_warning(line):
    """Parse a red next-option-candle warning emitted by a SuperBuy strategy."""
    if "[NEXT CANDLE WARNING]" not in line:
        return None

    matches = list(NEXT_CANDLE_WARNING_FIELD_PATTERN.finditer(line))
    fields = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
        fields[match.group(1)] = line[start:end].strip()

    if any(not fields.get(field) for field in NEXT_CANDLE_WARNING_FIELDS):
        return None
    if fields["OrderPlaced"].upper() not in {"YES", "NO"}:
        return None

    warning = {field: fields[field] for field in NEXT_CANDLE_WARNING_FIELDS[:-1]}
    warning["Order Placed"] = fields["OrderPlaced"].upper()
    return warning


def _extract_option_side(symbol):
    symbol_upper = str(symbol or "").upper()
    if symbol_upper.endswith("-CE"):
        return "CE"
    if symbol_upper.endswith("-PE"):
        return "PE"
    return "NA"


def _format_signal_time_short(iso_or_text):
    try:
        dt = datetime.fromisoformat(str(iso_or_text).replace("Z", "+00:00"))
        return dt.strftime("%H:%M")
    except ValueError:
        text = str(iso_or_text)
        if "T" in text and len(text.split("T", 1)[1]) >= 5:
            return text.split("T", 1)[1][:5]
        return text


def _format_script_display_name(script_name):
    name = str(script_name or "").strip()
    if not name:
        return "UNKNOWN"
    if len(name) > 1 and name[1:].upper() == name[1:]:
        return name.upper()
    return name


def _superbuy_instrument(script_name):
    normalized = re.sub(r"[^A-Z]", "", str(script_name or "").upper())
    if normalized == "SENSEXSUPPERBUY":
        return "SENSEX"
    if normalized == "NIFTYSUPPERBUY":
        return "NIFTY"
    return None


def _email_instrument(script_name):
    return _superbuy_instrument(script_name) or _commodity_instrument(script_name)


def _commodity_instrument(script_name):
    normalized = re.sub(r"[^A-Z]", "", str(script_name or "").upper())
    return {
        "OILMINI": "OIL",
        "GOLDMINI": "GOLD",
        "NATGASMINI": "NATGAS",
    }.get(normalized)


def _add_instrument_email_heading(script_name, title, html_body):
    if _email_instrument(script_name) is None:
        return html_body
    heading = html_escape(title)
    return (
        f'<h1 style="font-size: 24px; font-weight: 700;">{heading}</h1>\n'
        f"{html_body}"
    )


def _to_float_text(value):
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value or "")


def _compact_float(value):
    try:
        number = float(value)
        return str(int(number)) if number.is_integer() else str(number)
    except (TypeError, ValueError):
        return str(value or "")


def _to_int_text(value):
    try:
        number = float(value)
        return str(int(number)) if number.is_integer() else str(number)
    except (TypeError, ValueError):
        return str(value or "")


def _build_trade_email_subject(trade):
    instrument = _email_instrument(trade.get("Script"))
    if instrument:
        side = _extract_option_side(trade.get("Symbol"))
        action = trade.get("Side", "NA").upper()
        return f"{instrument} {trade.get('Strike', 'NA')} {side} {action}"

    live_prefix = "LIVE TRADE" if trade.get("Order Placed", "NO") == "YES" else "PAPER TRADE"
    script_name = _format_script_display_name(trade.get("Script"))
    side = _extract_option_side(trade.get("Symbol"))
    strike = trade.get("Strike", "NA")
    action = trade.get("Side", "NA").upper()
    short_time = _format_signal_time_short(trade.get("Time"))
    return f"[{live_prefix}] {script_name} {action} {side} {strike} at {short_time}"


def _build_trade_email_content(trade):
    action = trade.get("Side", "NA").upper()
    action_label = "BUY" if action == "BUY" else "SELL"
    side = _extract_option_side(trade.get("Symbol"))
    script_name = _format_script_display_name(trade.get("Script"))
    real_order_text = "Yes" if trade.get("Order Placed", "NO") == "YES" else "No"

    lines = [
        f"Script name: {script_name}",
        f"Time: {_format_signal_time_short(trade.get('Time'))}",
        f"Side: {side}",
        f"Strike: {trade.get('Strike', '')}",
    ]

    if action_label == "BUY":
        buy_price = _to_float_text(trade.get("Price"))
        lines.extend([
            f"Entry: {buy_price}",
            "Signal: BUY",
            f"Buy price: {buy_price}",
            f"Quantity: {_to_int_text(trade.get('Qty'))}",
            f"Real order: {real_order_text}",
        ])
    else:
        entry_value = trade.get("Buy At") or trade.get("Entry") or ""
        lines.extend([
            f"Entry: {_to_float_text(entry_value)}" if entry_value else "Entry:",
            "Signal: SELL",
            f"Sell price: {_to_float_text(trade.get('Sell At') or trade.get('Price'))}",
            f"Quantity: {_to_int_text(trade.get('Qty'))}",
            f"Real order: {real_order_text}",
        ])

    highest = trade.get("Highest Price")
    pnl = trade.get("PnL")

    html_lines = [
        "<table>",
        f"<tr><td>Script name</td><td>{script_name}</td></tr>",
        f"<tr><td>Time</td><td>{_format_signal_time_short(trade.get('Time'))}</td></tr>",
        f"<tr><td>Side</td><td>{side}</td></tr>",
        f"<tr><td>Strike</td><td>{trade.get('Strike', '')}</td></tr>",
    ]

    if action_label == "BUY":
        buy_price = _to_float_text(trade.get("Price"))
        html_lines.extend([
            f"<tr><td>Entry</td><td>{buy_price}</td></tr>",
            "<tr><td>Signal</td><td>BUY</td></tr>",
            f"<tr><td>Buy price</td><td>{buy_price}</td></tr>",
            f"<tr><td>Quantity</td><td>{_to_int_text(trade.get('Qty'))}</td></tr>",
            f"<tr><td>Real order</td><td>{real_order_text}</td></tr>",
        ])
    else:
        entry_value = trade.get("Buy At") or trade.get("Entry") or ""
        html_lines.extend([
            f"<tr><td>Entry</td><td>{_to_float_text(entry_value)}</td></tr>",
            "<tr><td>Signal</td><td>SELL</td></tr>",
            f"<tr><td>Sell price</td><td>{_to_float_text(trade.get('Sell At') or trade.get('Price'))}</td></tr>",
            f"<tr><td>Quantity</td><td>{_to_int_text(trade.get('Qty'))}</td></tr>",
            f"<tr><td>Real order</td><td>{real_order_text}</td></tr>",
            f"<tr><td>MA price recorded</td><td>{_to_float_text(highest)}</td></tr>",
            f"<tr><td>PNL</td><td>{_to_int_text(pnl)}</td></tr>",
        ])

    html_lines.append("</table>")
    return "\n".join(lines), "\n".join(html_lines)


def _build_price_milestone_subject(milestone):
    instrument = _email_instrument(milestone.get("Script"))
    if instrument:
        try:
            move_text = f"{float(milestone.get('Move')):+g}"
        except (TypeError, ValueError):
            move_text = str(milestone.get("Move") or "")
        return (
            f"{instrument} {milestone.get('Side')} {milestone.get('Strike')} "
            f"Moved ({move_text})"
        )

    move_text = _to_float_text(milestone.get("Move"))
    direction = milestone.get("Direction", "NA")
    try:
        action = "BUY" if float(milestone.get("Move") or 0) >= 0 else "SELL"
    except (TypeError, ValueError):
        action = "BUY"
    return (
        f"[PRICE MOVE] {milestone.get('Script')} Option "
        f"{move_text} points ({direction}) - {action} "
        f"{milestone.get('Side')} {milestone.get('Strike')} at {milestone.get('Time')}"
    )


def _build_price_milestone_content(milestone):
    script_name = _format_script_display_name(milestone.get("Script"))
    real_order_text = "Yes" if milestone.get("Order Placed", "NO") == "YES" else "No"
    move_raw = str(milestone.get("Move", "") or "")
    try:
        move_value = float(move_raw)
    except (TypeError, ValueError):
        move_value = None

    if move_value is None:
        move_text = _to_float_text(move_raw)
        action = "BUY"
        move_color = "#666666"
    else:
        move_text = f"{move_value:+.2f}"
        action = "BUY" if move_value >= 0 else "SELL"
        move_color = "#16803c" if move_value > 0 else "#c62828" if move_value < 0 else "#666666"
    move_html = (
        f'<strong style="color: {move_color};">'
        f'{html_escape(move_text)} points</strong>'
    )

    lines = [
        f"Script name: {script_name}",
        f"Time: {milestone.get('Time')}",
        f"Side: {milestone.get('Side')}",
        f"Strike: {milestone.get('Strike')}",
        f"Entry: {_to_float_text(milestone.get('Entry'))}",
        f"Current price: {_to_float_text(milestone.get('Price'))}",
        f"Signal: {action}",
        f"Quantity: {_to_int_text(milestone.get('Qty'))}",
        f"Real order: {real_order_text}",
        f"Price move: {move_text} points",
    ]

    html_lines = [
        "<table>",
        f"<tr><td>Script name</td><td>{script_name}</td></tr>",
        f"<tr><td>Time</td><td>{milestone.get('Time')}</td></tr>",
        f"<tr><td>Side</td><td>{milestone.get('Side')}</td></tr>",
        f"<tr><td>Strike</td><td>{milestone.get('Strike')}</td></tr>",
        f"<tr><td>Entry</td><td>{_to_float_text(milestone.get('Entry'))}</td></tr>",
        f"<tr><td>Current price</td><td>{_to_float_text(milestone.get('Price'))}</td></tr>",
        f"<tr><td>Signal</td><td>{action}</td></tr>",
        f"<tr><td>Quantity</td><td>{_to_int_text(milestone.get('Qty'))}</td></tr>",
        f"<tr><td>Real order</td><td>{real_order_text}</td></tr>",
        f"<tr><td>Price move</td><td>{move_html}</td></tr>",
        "</table>",
    ]
    return "\n".join(lines), "\n".join(html_lines)


def _build_next_candle_warning_subject(warning):
    return (
        f"[RED CANDLE WARNING] {warning['Script']} {warning['Side']} "
        f"{warning['Strike']} at {warning['Time']}"
    )


def _build_next_candle_warning_content(warning):
    script_name = _format_script_display_name(warning["Script"])
    real_order_text = "Yes" if warning["Order Placed"] == "YES" else "No"
    lines = [
        "The first closed 2-minute option candle after the BUY confirmation closed red.",
        f"Script name: {script_name}",
        f"Time: {warning['Time']}",
        f"Symbol: {warning['Symbol']}",
        f"Side: {warning['Side']}",
        f"Strike: {warning['Strike']}",
        f"Entry: {_to_float_text(warning['Entry'])}",
        f"Next candle open: {_to_float_text(warning['Open'])}",
        f"Next candle close: {_to_float_text(warning['Close'])}",
        f"Quantity: {_to_int_text(warning['Qty'])}",
        f"Real order: {real_order_text}",
    ]
    html_lines = [
        "<p><strong style='color: #c62828;'>Red candle warning</strong>: "
        "the first closed 2-minute option candle after the BUY confirmation closed red.</p>",
        "<table>",
        f"<tr><td>Script name</td><td>{html_escape(script_name)}</td></tr>",
        f"<tr><td>Time</td><td>{html_escape(warning['Time'])}</td></tr>",
        f"<tr><td>Symbol</td><td>{html_escape(warning['Symbol'])}</td></tr>",
        f"<tr><td>Side</td><td>{html_escape(warning['Side'])}</td></tr>",
        f"<tr><td>Strike</td><td>{html_escape(warning['Strike'])}</td></tr>",
        f"<tr><td>Entry</td><td>{html_escape(_to_float_text(warning['Entry']))}</td></tr>",
        f"<tr><td>Next candle open</td><td>{html_escape(_to_float_text(warning['Open']))}</td></tr>",
        f"<tr><td>Next candle close</td><td>{html_escape(_to_float_text(warning['Close']))}</td></tr>",
        f"<tr><td>Quantity</td><td>{html_escape(_to_int_text(warning['Qty']))}</td></tr>",
        f"<tr><td>Real order</td><td>{real_order_text}</td></tr>",
        "</table>",
    ]
    return "\n".join(lines), "\n".join(html_lines)


def _prepare_trade_report_sheet(workbook, sheet, report_name=""):
    """Upgrade legacy trade sheets in place without losing existing rows."""
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    if "Highest Price" not in headers:
        peak_column = headers.index("Event Key") + 1 if "Event Key" in headers else len(headers) + 1
        sheet.insert_cols(peak_column)
        sheet.cell(row=1, column=peak_column, value="Highest Price")
        sheet.column_dimensions[sheet.cell(row=1, column=peak_column).column_letter].width = 18
        headers.insert(peak_column - 1, "Highest Price")
    if "PnL" not in headers:
        pnl_column = headers.index("Event Key") + 1 if "Event Key" in headers else len(headers) + 1
        sheet.insert_cols(pnl_column)
        sheet.cell(row=1, column=pnl_column, value="PnL")
        headers.insert(pnl_column - 1, "PnL")
    for index, header in enumerate(TRADE_REPORT_COLUMNS, start=1):
        sheet.cell(row=1, column=index, value=header)
    event_column = len(TRADE_REPORT_COLUMNS) + 1
    sheet.cell(row=1, column=event_column, value="Event Key")
    sheet.column_dimensions[sheet.cell(row=1, column=event_column).column_letter].hidden = True
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True)


def _trade_report_rows(report_path, sheet_name="Trades"):
    if not Path(report_path).exists():
        return []
    workbook = load_workbook(report_path, read_only=True, data_only=True)
    try:
        sheet = workbook[sheet_name]
        headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
        rows = []
        for values in sheet.iter_rows(min_row=2, values_only=True):
            if not any(value is not None for value in values[:len(headers)]):
                continue
            row = dict(zip(headers, values))
            rows.append(row)
        return rows
    finally:
        workbook.close()


def _trade_report_path(config_key, trade_time):
    try:
        trade_date = datetime.fromisoformat(trade_time.replace("Z", "+00:00")).strftime("%Y%m%d")
    except ValueError:
        trade_date = get_ist_time().strftime("%Y%m%d")
    return RUN_LOG_DIR / f"trades_{config_key}_{trade_date}.xlsx"


def append_trade_to_report(config_key, trade):
    """Append a unique trade event to that script's daily Excel report."""
    event_data = json.dumps(trade, sort_keys=True, separators=(",", ":"))
    event_key = hashlib.sha256(event_data.encode("utf-8")).hexdigest()
    report_path = _trade_report_path(config_key, trade["Time"])
    with TRADE_REPORT_LOCK:
        if report_path.exists():
            workbook = load_workbook(report_path)
            sheet = workbook["Trades"]
            _prepare_trade_report_sheet(workbook, sheet, report_path.name)
            key_column = len(TRADE_REPORT_COLUMNS) + 1
            if any(
                row[0].value == event_key
                for row in sheet.iter_rows(min_row=2, min_col=key_column, max_col=key_column)
            ):
                workbook.close()
                return report_path, False
            if (
                str(trade.get("Side", "")).upper() == "SELL"
                and trade.get("PnL") not in (None, "")
            ):
                header_indexes = {
                    cell.value: index
                    for index, cell in enumerate(sheet[1], start=1)
                }
                matching_rows = []
                matching_result_exists = False
                for row_index in range(2, sheet.max_row + 1):
                    if (
                        str(sheet.cell(row_index, header_indexes["Side"]).value or "").upper() == "SELL"
                        and str(sheet.cell(row_index, header_indexes["Symbol"]).value or "") == str(trade.get("Symbol") or "")
                        and str(sheet.cell(row_index, header_indexes["Strike"]).value or "") == str(trade.get("Strike") or "")
                    ):
                        existing_pnl = sheet.cell(row_index, header_indexes["PnL"]).value
                        if existing_pnl in (None, ""):
                            matching_rows.append(row_index)
                        else:
                            try:
                                matching_result_exists |= float(existing_pnl) == float(trade["PnL"])
                            except (TypeError, ValueError):
                                pass
                if matching_rows:
                    row_index = matching_rows[-1]
                    for column in TRADE_REPORT_COLUMNS:
                        value = trade.get(column)
                        if value in (None, "") or (column == "Reason" and value == "Trade result"):
                            continue
                        if column in {"Strike", "Price", "Lots", "Lot Size", "Qty", "Highest Price", "PnL"}:
                            try:
                                number = float(value)
                                value = int(number) if number.is_integer() else number
                            except (TypeError, ValueError):
                                pass
                        sheet.cell(row_index, header_indexes[column], value)
                    sheet.cell(row_index, key_column, event_key)
                    workbook.save(report_path)
                    workbook.close()
                    return report_path, True
                if matching_result_exists:
                    workbook.save(report_path)
                    workbook.close()
                    return report_path, False
        else:
            workbook = Workbook()
            sheet = _initialize_trade_report_sheet(workbook)

        row = []
        for column in TRADE_REPORT_COLUMNS:
            value = trade[column]
            if column in {"Strike", "Price", "Lots", "Lot Size", "Qty", "Highest Price", "PnL"} and value:
                try:
                    number = float(value)
                    value = int(number) if number.is_integer() else number
                except ValueError:
                    pass
            row.append(value)
        sheet.append(tuple(row) + (event_key,))
        sheet.auto_filter.ref = sheet.dimensions
        workbook.save(report_path)
    return report_path, True


def _trade_report_for_run(run_context):
    trade_date = run_context["started_at"].strftime("%Y%m%d")
    return RUN_LOG_DIR / f"trades_{run_context['config_key']}_{trade_date}.xlsx"


def _ensure_trade_report_exists(report_path):
    with TRADE_REPORT_LOCK:
        if report_path.exists():
            return
        workbook = Workbook()
        _initialize_trade_report_sheet(workbook)
        workbook.save(report_path)


def _parse_report_datetime(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    report_timezone = timezone(timedelta(minutes=CONFIG["timezone_offset_minutes"]))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=report_timezone)
    return parsed.astimezone(report_timezone)


def _monthly_instrument(config_key, trade=None):
    text = f"{config_key or ''} {(trade or {}).get('Symbol', '')}".upper()
    if "SENSEX" in text:
        return "SENSEX"
    if "NIFTY" in text:
        return "NIFTY"
    return None


def _monthly_report_path(instrument, report_month):
    return MONTHLY_REPORT_DIR / (
        f"{instrument}_{report_month.year}_{report_month.month:02d}.xlsx"
    )


def _monthly_option_side(symbol):
    normalized = str(symbol or "").upper()
    if normalized.endswith("CE"):
        return "CE"
    if normalized.endswith("PE"):
        return "PE"
    return "NA"


def _initialize_monthly_report_sheet(sheet):
    sheet.title = "Trades"
    sheet.append((*MONTHLY_TRADE_COLUMNS, MONTHLY_TRADE_KEY_COLUMN))
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{sheet.cell(row=1, column=len(MONTHLY_TRADE_COLUMNS)).column_letter}1"
    widths = (6, 14, 12, 10, 12, 14, 36, 12, 14, 36, 12, 22, 14, 16, 22, 16, 38)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.column_dimensions[
        sheet.cell(row=1, column=len(MONTHLY_TRADE_COLUMNS) + 1).column_letter
    ].hidden = True
    for cell in sheet[1]:
        cell.font = Font(bold=True)


def _ensure_monthly_report(instrument, report_month):
    MONTHLY_REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path = _monthly_report_path(instrument, report_month)
    if report_path.exists():
        return report_path
    workbook = Workbook()
    _initialize_monthly_report_sheet(workbook.active)
    workbook.save(report_path)
    workbook.close()
    return report_path


def _monthly_trade_key(script, symbol, strike, buy_time):
    return "|".join((str(script).upper(), str(symbol), str(strike), str(buy_time)))


def _monthly_row_number(sheet, key_column, key):
    for row_index in range(2, sheet.max_row + 1):
        if sheet.cell(row_index, key_column).value == key:
            return row_index
    return None


def append_trade_to_monthly_report(config_key, trade):
    """Create or update one NIFTY/SENSEX trade row in its monthly workbook."""
    instrument = _monthly_instrument(config_key, trade)
    trade_time = _parse_report_datetime(trade.get("Time"))
    if instrument is None or trade_time is None:
        return None

    MONTHLY_REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path = _monthly_report_path(instrument, trade_time)
    script = str(trade.get("Script") or config_key).upper()
    symbol = str(trade.get("Symbol") or "")
    strike = str(trade.get("Strike") or "")
    side = str(trade.get("Side") or "").upper()
    key_column = len(MONTHLY_TRADE_COLUMNS) + 1

    with TRADE_REPORT_LOCK:
        if report_path.exists():
            workbook = load_workbook(report_path)
            sheet = workbook["Trades"] if "Trades" in workbook.sheetnames else workbook.active
        else:
            workbook = Workbook()
            sheet = workbook.active
            _initialize_monthly_report_sheet(sheet)

        try:
            headers = {
                cell.value: index
                for index, cell in enumerate(sheet[1], start=1)
            }
            if MONTHLY_TRADE_KEY_COLUMN not in headers:
                _initialize_monthly_report_sheet(sheet)
                headers = {
                    cell.value: index
                    for index, cell in enumerate(sheet[1], start=1)
                }
            event_key = _monthly_trade_key(
                script, symbol, strike, trade_time.isoformat(timespec="seconds")
            )

            if side == "BUY":
                row_index = _monthly_row_number(sheet, key_column, event_key)
                if row_index is None:
                    row_index = sheet.max_row + 1
                    sheet.cell(row_index, headers["#"], row_index - 1)
                    sheet.cell(row_index, headers["Trade Date"], trade_time.strftime("%Y-%m-%d"))
                    sheet.cell(row_index, headers["Strike"], _numeric_value(strike))
                    sheet.cell(row_index, headers["CE/PE"], _monthly_option_side(symbol))
                    sheet.cell(row_index, headers["Buy Time"], trade_time.strftime("%H:%M"))
                    sheet.cell(row_index, headers["Buy Price"], _numeric_value(trade.get("Price")))
                    sheet.cell(row_index, headers["Buy Reason"], trade.get("Reason", ""))
                    sheet.cell(row_index, headers["Quantity"], _numeric_value(trade.get("Qty")))
                    sheet.cell(row_index, headers["Real Order (YES/NO)"], trade.get("Order Placed", "NO"))
                    sheet.cell(row_index, headers["Max Price"], _numeric_value(trade.get("Price")))
                    sheet.cell(row_index, headers["Max Price Time"], trade_time.strftime("%H:%M"))
                    sheet.cell(row_index, key_column, event_key)
            elif side == "SELL":
                prefix = "|".join((script, symbol, strike)) + "|"
                open_rows = []
                for candidate in range(2, sheet.max_row + 1):
                    buy_time = _parse_report_datetime(
                        f"{sheet.cell(candidate, headers['Trade Date']).value}T"
                        f"{sheet.cell(candidate, headers['Buy Time']).value}:00"
                    )
                    if (
                        str(sheet.cell(candidate, key_column).value or "").startswith(prefix)
                        and not sheet.cell(candidate, headers["Sell Time"]).value
                        and buy_time is not None
                        and buy_time < trade_time
                    ):
                        open_rows.append(candidate)
                row_index = open_rows[-1] if open_rows else None
                sell_key = f"{prefix}SELL|{trade_time.isoformat(timespec='seconds')}"
                if row_index is None:
                    row_index = _monthly_row_number(sheet, key_column, sell_key)
                if row_index is None and trade.get("Reason") == "Trade result":
                    reported_sell_price = _numeric_value(
                        trade.get("Sell At") or trade.get("Price")
                    )
                    for candidate in range(sheet.max_row, 1, -1):
                        candidate_key = str(sheet.cell(candidate, key_column).value or "")
                        if not candidate_key.startswith(prefix):
                            continue
                        candidate_sell_price = _numeric_value(
                            sheet.cell(candidate, headers["Sell Price"]).value
                        )
                        if (
                            sheet.cell(candidate, headers["Sell Time"]).value
                            and candidate_sell_price == reported_sell_price
                        ):
                            row_index = candidate
                            break
                if row_index is None:
                    row_index = sheet.max_row + 1
                    sheet.cell(row_index, headers["#"], row_index - 1)
                    sheet.cell(row_index, headers["Trade Date"], trade_time.strftime("%Y-%m-%d"))
                    sheet.cell(row_index, headers["Strike"], _numeric_value(strike))
                    sheet.cell(row_index, headers["CE/PE"], _monthly_option_side(symbol))
                    sheet.cell(row_index, headers["Real Order (YES/NO)"], trade.get("Order Placed", "NO"))
                    sheet.cell(row_index, key_column, sell_key)
                sheet.cell(row_index, headers["Sell Time"], trade_time.strftime("%H:%M"))
                sheet.cell(row_index, headers["Sell Price"], _numeric_value(trade.get("Sell At") or trade.get("Price")))
                sheet.cell(row_index, headers["Sell Reason"], trade.get("Reason", ""))
                if trade.get("Qty"):
                    sheet.cell(row_index, headers["Quantity"], _numeric_value(trade["Qty"]))
                if trade.get("PnL") not in (None, ""):
                    sheet.cell(row_index, headers["PnL (INR)"], _numeric_value(trade["PnL"]))
                highest_price = _numeric_value(trade.get("Highest Price"))
                current_max = _numeric_value(sheet.cell(row_index, headers["Max Price"]).value)
                if highest_price is not None and (current_max is None or highest_price > current_max):
                    sheet.cell(row_index, headers["Max Price"], highest_price)
                    sheet.cell(row_index, headers["Max Price Time"], None)
                if trade.get("Order Placed") == "YES":
                    sheet.cell(row_index, headers["Real Order (YES/NO)"], "YES")

            sheet.auto_filter.ref = (
                f"A1:{sheet.cell(row=1, column=len(MONTHLY_TRADE_COLUMNS)).column_letter}"
                f"{sheet.max_row}"
            )
            workbook.save(report_path)
        finally:
            workbook.close()
    return report_path


def _update_monthly_open_trade(
    instrument,
    script,
    symbol,
    strike,
    event_time,
    current_price=None,
    red_candle=False,
    side=None,
    match_symbol_fallback=False,
):
    if event_time is None:
        return
    prefix = "|".join((str(script).upper(), str(symbol)))
    if strike not in (None, ""):
        prefix += f"|{strike}"
    prefix += "|"
    with TRADE_REPORT_LOCK:
        for report_path in sorted(MONTHLY_REPORT_DIR.glob(f"{instrument}_????_??.xlsx")):
            workbook = load_workbook(report_path)
            try:
                if "Trades" not in workbook.sheetnames:
                    continue
                sheet = workbook["Trades"]
                headers = {
                    cell.value: index
                    for index, cell in enumerate(sheet[1], start=1)
                }
                if MONTHLY_TRADE_KEY_COLUMN not in headers:
                    continue
                key_column = headers[MONTHLY_TRADE_KEY_COLUMN]
                matching_rows = []
                for row_index in range(2, sheet.max_row + 1):
                    row_key = str(sheet.cell(row_index, key_column).value or "")
                    exact_match = row_key.startswith(prefix)
                    fallback_match = (
                        match_symbol_fallback
                        and row_key.startswith(f"{str(script).upper()}|")
                        and str(sheet.cell(row_index, headers["CE/PE"]).value or "").upper()
                        == str(side or "").upper()
                    )
                    if not (exact_match or fallback_match) or sheet.cell(
                        row_index, headers["Sell Time"]
                    ).value:
                        continue
                    buy_time = _parse_report_datetime(
                        f"{sheet.cell(row_index, headers['Trade Date']).value}T"
                        f"{sheet.cell(row_index, headers['Buy Time']).value}:00"
                    )
                    if buy_time is not None and buy_time < event_time:
                        matching_rows.append(row_index)
                if not matching_rows:
                    continue

                row_index = matching_rows[-1]
                changed = False
                if current_price is not None:
                    high_column = headers["Max Price"]
                    current_high = _numeric_value(sheet.cell(row_index, high_column).value)
                    if current_high is None or current_price > current_high:
                        sheet.cell(row_index, high_column, current_price)
                        sheet.cell(
                            row_index,
                            headers["Max Price Time"],
                            event_time.strftime("%H:%M"),
                        )
                        changed = True
                red_column = headers["First Red Candle Time"]
                if red_candle and not sheet.cell(row_index, red_column).value:
                    sheet.cell(row_index, red_column, event_time.strftime("%H:%M"))
                    changed = True
                if changed:
                    workbook.save(report_path)
            finally:
                workbook.close()


def process_monthly_red_candle(warning):
    """Record the first red-candle warning available in the existing script output."""
    instrument = _monthly_instrument(warning.get("Script"), warning)
    event_time = _parse_report_datetime(warning.get("Time"))
    try:
        is_red = float(warning["Close"]) < float(warning["Open"])
    except (KeyError, TypeError, ValueError):
        return
    if instrument and is_red:
        _update_monthly_open_trade(
            instrument,
            warning.get("Script"),
            warning.get("Symbol"),
            warning.get("Strike"),
            event_time,
            red_candle=True,
        )


def process_monthly_option_snapshot(config_key, output_line):
    if "[OPTION]" not in output_line:
        return
    timestamp_match = re.search(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", output_line)
    symbol_match = re.search(r"\[OPTION\]\s+(\S+)", output_line)
    if not timestamp_match or not symbol_match:
        return
    fields = dict(re.findall(r"(\w+)=(\S+)", output_line))
    if not fields.get("Price") or not fields.get("Open"):
        return
    try:
        close_price = float(fields["Price"])
        open_price = float(fields["Open"])
    except ValueError:
        return

    symbol = symbol_match.group(1)
    instrument = _monthly_instrument(config_key, {"Symbol": symbol})
    strike_match = re.search(r"-(\d+)-(?:CE|PE)$", symbol, re.IGNORECASE)
    if instrument:
        _update_monthly_open_trade(
            instrument,
            config_key,
            symbol,
            strike_match.group(1) if strike_match else None,
            _parse_report_datetime(timestamp_match.group(1)),
            current_price=close_price,
            red_candle=close_price < open_price,
        )


def process_monthly_position_track(config_key, output_line):
    if "[POSITION TRACK]" in output_line:
        fields = dict(re.findall(r"(\w+)=(\S+)", output_line))
        symbol = fields.get("Symbol")
        timestamp = fields.get("Time")
        price_text = fields.get("CurrentPrice")
        side = fields.get("Side")
    elif "[POSITION RISK]" in output_line:
        match = re.search(
            r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
            r"\[POSITION RISK\]\s+(\S+)\s+\|\s+Price=(\S+)",
            output_line,
        )
        if match is None:
            return
        timestamp, symbol, price_text = match.groups()
        side = None
    else:
        return
    if not all((timestamp, symbol, price_text)):
        return
    instrument = _monthly_instrument(config_key, {"Symbol": symbol})
    event_time = _parse_report_datetime(timestamp)
    try:
        current_price = float(price_text)
    except ValueError:
        return
    if instrument:
        strike_match = re.search(r"-(\d+)-(?:CE|PE)$", symbol, re.IGNORECASE)
        _update_monthly_open_trade(
            instrument,
            config_key,
            symbol,
            fields.get("Strike") if "[POSITION TRACK]" in output_line else (
                strike_match.group(1) if strike_match else None
            ),
            event_time,
            current_price=current_price,
            side=side,
            match_symbol_fallback="[POSITION TRACK]" in output_line,
        )


def _numeric_value(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return None


def _ensure_monthly_reports(report_month):
    return [
        _ensure_monthly_report(instrument, report_month)
        for instrument in ("NIFTY", "SENSEX")
    ]


def send_due_monthly_reports(now=None):
    """Email last month's NIFTY and SENSEX workbooks after 09:00 IST on day one."""
    now = now or get_ist_time()
    report_timezone = timezone(timedelta(minutes=CONFIG["timezone_offset_minutes"]))
    if now.tzinfo is None:
        now = now.replace(tzinfo=report_timezone)
    else:
        now = now.astimezone(report_timezone)
    if now.day != 1 or now.hour < 9:
        return False

    current_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    previous_month = current_month - timedelta(days=1)
    previous_month = previous_month.replace(day=1)
    month_id = previous_month.strftime("%Y_%m")
    MONTHLY_REPORT_DIR.mkdir(parents=True, exist_ok=True)
    sent_marker = MONTHLY_REPORT_DIR / f"emailed_{month_id}.json"
    if sent_marker.exists():
        return False

    attachments = _ensure_monthly_reports(previous_month)
    email_cfg = CONFIG.get("email_notifications", {})
    recipients = (
        email_cfg.get("monthly_summary_recipients")
        or email_cfg.get("daily_summary_recipients")
        or email_cfg.get("to_emails")
    )
    sent = send_email_notification(
        f"[MONTHLY TRADES] NIFTY and SENSEX {previous_month.strftime('%B %Y')}",
        f"Attached are the NIFTY and SENSEX trade reports for {previous_month.strftime('%B %Y')}.",
        recipients=recipients,
        attachment_paths=attachments,
    )
    if not sent:
        attachment_list = "\n".join(str(path) for path in attachments)
        logger.error(
            "[MONTHLY REPORT] Failed to email %s reports; workbooks retained: %s",
            month_id,
            attachment_list,
        )
        failure_marker = MONTHLY_REPORT_DIR / f"failure_alert_attempted_{month_id}.json"
        if not failure_marker.exists():
            error_recipients = email_cfg.get("error_recipients") or recipients
            alert_sent = send_email_notification(
                f"[MONTHLY REPORT ERROR] {previous_month.strftime('%B %Y')}",
                f"Unable to email the monthly NIFTY and SENSEX trade reports for "
                f"{previous_month.strftime('%B %Y')}.\n"
                f"The Excel files were kept in the logs directory:\n{attachment_list}",
                recipients=error_recipients,
                high_priority=True,
            )
            if not alert_sent:
                logger.error(
                    "[MONTHLY REPORT] Failed to email the delivery error alert for %s",
                    month_id,
                )
            try:
                failure_marker.write_text(
                    json.dumps(
                        {
                            "attempted_at": now.isoformat(),
                            "alert_sent": bool(alert_sent),
                        },
                        separators=(",", ":"),
                    ),
                    encoding="utf-8",
                )
            except OSError as exc:
                logger.error(
                    "[MONTHLY REPORT] Failed to record error-alert attempt for %s: %s",
                    month_id,
                    exc,
                )
        return False

    temporary_marker = sent_marker.with_suffix(".tmp")
    temporary_marker.write_text(
        json.dumps({"sent_at": now.isoformat()}, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary_marker.replace(sent_marker)
    for attachment in attachments:
        try:
            attachment.unlink(missing_ok=True)
        except OSError as exc:
            logger.error(f"[MONTHLY REPORT] Failed to remove {attachment.name}: {exc}")
    _ensure_monthly_reports(current_month)
    return True


def _trade_rows_text(rows, columns=None):
    if columns is None:
        columns = LEGACY_TRADE_REPORT_COLUMNS
        text_rows = [" | ".join(str(column) for column in columns)]
        for row in rows:
            values = [
                str(row.get(column, "") if row.get(column, "") is not None else "")
                for column in columns
            ]
            text_rows.append(" | ".join(values))
        return "\n".join(text_rows)

    text_rows = [" | ".join(columns)]
    rows_with_pnl, _ = _summary_trade_rows(rows)
    for row in rows_with_pnl:
        side = _extract_option_side(row.get("Symbol"))
        action = str(row.get("Side", "")).upper()
        time_value = str(row.get("Time", "") or "")
        if "T" in time_value:
            time_value = time_value.split("T", 1)[1][:8]
        values = (
            side,
            action,
            time_value,
            str(row.get("Strike", "")),
            _to_float_text(row.get("Price")),
            str(row.get("Reason", "") or ""),
            _to_int_text(row.get("Qty")),
            _to_float_text(row.get("Summary PnL")) if row.get("Summary PnL") != "" else "",
            str(row.get("Order Placed", "") or ""),
            _compact_float(row.get("Highest Price Observed") or row.get("Highest Price")),
        )
        text_rows.append(" | ".join(values))
    return "\n".join(text_rows)


def _trade_report_values(trade):
    values = [
        trade.get("Script", ""),
        trade.get("Side", ""),
        trade.get("Time", ""),
        trade.get("Symbol", ""),
        trade.get("Strike", ""),
        trade.get("Price", ""),
        trade.get("Reason", ""),
        trade.get("Lots", ""),
        trade.get("Lot Size", ""),
        trade.get("Qty", ""),
        trade.get("Order Placed", ""),
        float(trade.get("Highest Price Observed") or trade.get("Highest Price") or 0),
        trade.get("PnL", ""),
    ]
    return tuple(values)


def _summary_trade_rows(rows):
    """Return report rows with a realized P&L value on completed SELL rows."""
    open_buys = {}
    enriched_rows = []
    total_pnl = 0.0
    has_pnl = False

    for source_row in rows:
        row = dict(source_row)
        symbol = str(row.get("Symbol", "") or "")
        side = str(row.get("Side", "")).upper()
        row["Summary PnL"] = ""

        if side == "BUY":
            try:
                open_buys.setdefault(symbol, []).append([
                    float(row.get("Price", 0) or 0),
                    int(float(row.get("Qty", 0) or 0)),
                ])
            except (TypeError, ValueError):
                pass
        elif side == "SELL":
            pnl_value = row.get("PnL")
            try:
                pnl = float(pnl_value) if pnl_value not in (None, "") else None
            except (TypeError, ValueError):
                pnl = None

            try:
                quantity = int(float(row.get("Qty", 0) or 0))
                sell_price = float(row.get("Sell At") or row.get("Price") or 0)
            except (TypeError, ValueError):
                quantity = 0
                sell_price = 0.0
            remaining = quantity
            calculated_pnl = 0.0
            matched_quantity = 0
            for buy in open_buys.get(symbol, []):
                if remaining <= 0:
                    break
                matched = min(remaining, buy[1])
                calculated_pnl += (sell_price - buy[0]) * matched
                buy[1] -= matched
                remaining -= matched
                matched_quantity += matched
            if pnl is None and quantity > 0 and matched_quantity == quantity:
                pnl = calculated_pnl

            if pnl is not None:
                row["Summary PnL"] = pnl
                total_pnl += pnl
                has_pnl = True

        enriched_rows.append(row)

    return enriched_rows, total_pnl if has_pnl else None


def _completed_pnl(rows):
    return _summary_trade_rows(rows)[1]


def _trade_report_summary(report_path):
    workbook = load_workbook(report_path, read_only=True, data_only=True)
    try:
        sheet = workbook["Trades"]
        headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
        side_index = headers.index("Side")
        order_index = headers.index("Order Placed")
        total = buys = sells = orders_placed = 0
        for row in sheet.iter_rows(min_row=2, values_only=True):
            if not any(value is not None for value in row[:len(TRADE_REPORT_COLUMNS)]):
                continue
            total += 1
            side = str(row[side_index] or "").upper()
            buys += side == "BUY"
            sells += side == "SELL"
            orders_placed += str(row[order_index] or "").upper() == "YES"
        return total, buys, sells, orders_placed
    finally:
        workbook.close()


def _extract_320trade_summary(run_context):
    """Extract the final CE/PE executed outcome from the script run log."""
    config_key = str(run_context.get("config_key") or "").upper()
    if config_key != "320TRADE":
        return None

    log_path = run_context.get("run_log_path")
    if not log_path:
        return None

    path = Path(log_path)
    if not path.exists():
        return None

    pattern = re.compile(
        r"\[TRADE RESULT\]\s+Script=\S+\s+Side=(?P<side>\S+)\s+"
        r"Symbol=(?P<symbol>\S+)\s+Strike=(?P<strike>\S+)\s+"
        r"BuyAt=(?P<buy>[-+]?\d*\.?\d+)\s+"
        r"SellAt=(?P<sell>[-+]?\d*\.?\d+)\s+"
        r"PnL=(?P<pnl>[-+]?\d*\.?\d+)"
    )

    latest_by_symbol = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = pattern.search(line.strip())
                if not match:
                    continue
                symbol = match.group("symbol")
                row = {
                    "side": match.group("side"),
                    "buy": float(match.group("buy")),
                    "sell": float(match.group("sell")),
                    "pnl": float(match.group("pnl")),
                }
                latest_by_symbol[symbol] = row
    except Exception as exc:
        logger.warning(f"[REPORT] Failed to parse 320trade result summary: {exc}")
        return None

    if not latest_by_symbol:
        return None

    summary_lines = []
    total_pnl = 0.0
    for symbol in sorted(latest_by_symbol):
        row = latest_by_symbol[symbol]
        total_pnl += row["pnl"]
        summary_lines.append(
            f"{symbol}: BUY={row['buy']:.2f}, SELL={row['sell']:.2f}, PnL={row['pnl']:.2f}"
        )
    summary_lines.append(f"Net PnL: {total_pnl:.2f}")
    return "\n".join(summary_lines)


def email_daily_trade_summary(run_context, reason, script_config=None):
    """Send one daily workbook summary when a trading script stops."""
    email_cfg = CONFIG.get("email_notifications", {})
    if not email_cfg.get("enabled", False) or not email_cfg.get("send_daily_summary_on_stop", True):
        return
    if script_config is not None and not script_config.get("send_daily_summary_on_stop", True):
        return
    if run_context.get("daily_summary_email_sent"):
        return
    run_context["daily_summary_email_sent"] = True

    report_path = _trade_report_for_run(run_context)
    try:
        _ensure_trade_report_exists(report_path)
        total, buys, sells, orders_placed = _trade_report_summary(report_path)
    except Exception as exc:
        logger.error(f"[REPORT] Failed to prepare daily summary for {run_context['config_key']}: {exc}")
        return

    trading_date = run_context["started_at"].strftime("%Y-%m-%d")
    subject = f"[DAILY SUMMARY] {run_context['config_key']} {trading_date}"
    config_key = str(run_context["config_key"]).upper()
    tabular_summary_scripts = {
        "SENSEXINTRA", "NIFTYINTRA", "SENSEXSUPPERBUY", "NIFTYSUPPERBUY",
        "OILMINI", "GOLDMINI", "NATGASMINI",
    }
    if config_key in tabular_summary_scripts:
        rows = _trade_report_rows(report_path)
        summary_rows, pnl = _summary_trade_rows(rows)
        body_lines = [
            "## Daily trading summary",
            f"Daily trading summary: {run_context['config_key']}",
            f"Trading date: {trading_date}",
            f"Stop reason: {reason}",
        ]
        if pnl is not None:
            body_lines.append(f"Today PNL: {pnl:.2f}")
        elif not rows:
            body_lines.append("No completed live or paper CE/PE trade outcomes were recorded.")
        body_lines.append("")
        body_lines.append(_trade_rows_text(summary_rows, columns=DAILY_SUMMARY_COLUMNS))
        body = "\n".join(body_lines)
    elif config_key == "320TRADE":
        body = (
            f"{run_context['config_key']} completed\n"
            f"Trading date: {trading_date}\n"
            f"Stop reason: {reason}\n"
            "No completed live or paper CE/PE trade outcomes were recorded."
        )
    else:
        body = (
            f"Daily trading summary\n"
            f"Script: {run_context['config_key']}\n"
            f"Trading date: {trading_date}\n"
            f"Stop reason: {reason}\n"
            f"Trade signals: {total}\n"
            f"Buy signals: {buys}\n"
            f"Sell signals: {sells}\n"
            f"Orders placed: {orders_placed}"
        )

    if str(run_context.get("config_key") or "").upper() == "320TRADE":
        extra_summary = _extract_320trade_summary(run_context)
        if extra_summary:
            body = f"{body}\n\nExecuted 3:20 CE/PE outcome:\n{extra_summary}"

    html_body = None
    if config_key in tabular_summary_scripts:
        html_rows = "".join(
            "<tr>"
            f"<td>{html_escape(str(_extract_option_side(row.get('Symbol'))))}</td>"
            f"<td>{html_escape(str(row.get('Side', '')).upper())}</td>"
            f"<td>{html_escape(_format_signal_time_short(row.get('Time')))}</td>"
            f"<td>{html_escape(str(row.get('Strike', '') or ''))}</td>"
            f"<td>{html_escape(_to_float_text(row.get('Price')))}</td>"
            f"<td>{html_escape(str(row.get('Reason', '') or ''))}</td>"
            f"<td>{html_escape(_to_int_text(row.get('Qty')))}</td>"
            f"<td>{html_escape(_to_float_text(row.get('Summary PnL')) if row.get('Summary PnL') != '' else '')}</td>"
            f"<td>{html_escape(str(row.get('Order Placed', '') or ''))}</td>"
            f"<td>{html_escape(_to_float_text(row.get('Highest Price Observed') or row.get('Highest Price')))}</td>"
            "</tr>"
            for row in summary_rows
        )
        html_body = (
            "<h2>Daily trading summary</h2>"
            f"<p><strong>Daily trading summary:</strong> {html_escape(str(run_context['config_key']))}<br>"
            f"<strong>Trading date:</strong> {html_escape(trading_date)}<br>"
            f"<strong>Stop reason:</strong> {html_escape(reason)}"
            f"{('<br><strong>Today PNL:</strong> ' + html_escape(f'{pnl:.2f}') if pnl is not None else '')}</p>"
            "<table border='1' cellpadding='4' cellspacing='0'>"
            "<tr><th>Side (CE/PE)</th><th>Action</th><th>Time</th><th>Strike</th>"
            "<th>Price</th><th>Reason</th><th>Qty</th><th>PnL</th><th>Order Placed</th>"
            "<th>Highest Price Observed</th></tr>"
            f"{html_rows}</table>"
        )
    send_email_notification(
        subject,
        body,
        html_body=html_body,
        recipients=email_cfg.get("daily_summary_recipients"),
    )


def email_trade_signal(config_key, trade, report_path=None):
    """Email one trade signal in a standard format used by every script."""
    _ = config_key
    subject = _build_trade_email_subject(trade)
    body, html_body = _build_trade_email_content(trade)
    html_body = _add_instrument_email_heading(trade.get("Script"), subject, html_body)
    recipients = CONFIG.get("email_notifications", {}).get("signal_recipients")
    send_email_notification(subject, body, html_body=html_body, recipients=recipients, high_priority=True)


def process_trade_signal(config_key, output_line, script_config=None, suppress_email=False):
    """Record each unique trade signal and optionally email it immediately."""
    trade = parse_trade_signal(output_line)
    if trade is None:
        return
    if _monthly_instrument(config_key, trade) is not None:
        try:
            append_trade_to_monthly_report(config_key, trade)
        except Exception as exc:
            logger.error(
                f"[MONTHLY REPORT] Failed to record trade signal for {config_key}: {exc}"
            )
    try:
        report_path, is_new = append_trade_to_report(config_key, trade)
    except Exception as exc:
        logger.error(f"[REPORT] Failed to record trade signal for {config_key}: {exc}")
        return

    dedupe_key = (
        str(trade.get("Script") or config_key).upper(),
        str(trade.get("Symbol") or ""),
        str(trade.get("Side") or ""),
        str(trade.get("Time") or ""),
        str(trade.get("Strike") or ""),
        str(trade.get("Price") or ""),
    )
    if TRADE_EVENT_EMAIL_GUARD.get(dedupe_key):
        return

    send_on_signals = CONFIG.get("email_notifications", {}).get("send_on_signals", False)
    script_emails_enabled = not script_config or script_config.get("send_signal_emails", True)
    should_email = (
        (is_new or str(trade.get("Reason", "")) == "Trade result")
        and send_on_signals
        and script_emails_enabled
        and not suppress_email
    )
    if should_email and _matching_trade_email_was_sent(
        trade.get("Script") or config_key,
        trade.get("Symbol"),
        trade.get("Side"),
        trade.get("Strike"),
        trade.get("Price"),
        trade.get("Time"),
    ):
        return
    if should_email:
        TRADE_EVENT_EMAIL_GUARD[dedupe_key] = time.monotonic()
        if len(TRADE_EVENT_EMAIL_GUARD) > 5000:
            for old_key in list(TRADE_EVENT_EMAIL_GUARD.keys())[:1000]:
                TRADE_EVENT_EMAIL_GUARD.pop(old_key, None)
        email_trade_signal(config_key, trade, report_path)


def process_daily_limit_paper_mode(config_key, output_line, script_config=None):
    """Email once when a strategy disables real entries after its daily P&L cap."""
    match = re.search(
        r"\[DAILY LIMIT PAPER MODE\] Script=(\S+) Time=(\S+) "
        r"Reason=(.*?) RealOrders=(\S+) PaperTracking=(\S+)",
        output_line,
    )
    if not match:
        return

    script_name, event_time, reason, real_orders, paper_tracking = match.groups()
    if real_orders.upper() != "NO" or paper_tracking.upper() != "YES":
        return
    email_cfg = CONFIG.get("email_notifications", {})
    if (
        not email_cfg.get("send_on_signals", False)
        or (script_config is not None and not script_config.get("send_signal_emails", True))
    ):
        return

    dedupe_key = (script_name.upper(), event_time[:10])
    if DAILY_LIMIT_EMAIL_GUARD.get(dedupe_key):
        return
    DAILY_LIMIT_EMAIL_GUARD[dedupe_key] = True
    subject = f"[DAILY LIMIT] {script_name} switched to paper trading"
    body = (
        f"Strategy: {script_name}\n"
        f"Time: {event_time}\n"
        f"Daily limit: {reason}\n"
        "Real orders: NO\n"
        "Paper trading: YES; the strategy will continue tracking signals and paper positions."
    )
    send_email_notification(
        subject,
        body,
        recipients=email_cfg.get("signal_recipients"),
        high_priority=True,
    )


def _matching_trade_email_was_sent(script_name, symbol, side, strike, price, event_time):
    event_datetime = _parse_report_datetime(event_time)
    now = time.monotonic()
    for key, sent_at in TRADE_EVENT_EMAIL_GUARD.items():
        if (
            key[0] != str(script_name or "").upper()
            or key[1] != symbol
            or key[2] != side
            or key[4] != strike
            or _to_float_text(key[5]) != _to_float_text(price)
        ):
            continue
        if (
            not isinstance(sent_at, bool)
            and isinstance(sent_at, (int, float))
            and now - sent_at <= 10
        ):
            return True
        sent_datetime = _parse_report_datetime(key[3])
        if event_datetime is not None and sent_datetime is not None and abs(
            (event_datetime - sent_datetime).total_seconds()
        ) <= 10:
            return True
    return False


def process_price_milestone(config_key, output_line, script_config=None):
    """Email one price milestone while suppressing duplicates for the same symbol+timestamp."""
    milestone = parse_price_milestone(output_line)
    if milestone is None:
        return

    send_on_signals = CONFIG.get("email_notifications", {}).get("send_on_signals", False)
    script_emails_enabled = not script_config or script_config.get("send_signal_emails", True)
    if not send_on_signals or not script_emails_enabled:
        return

    dedupe_key = (
        str(milestone.get("Script") or config_key).upper(),
        str(milestone.get("Symbol") or ""),
        str(milestone.get("Time") or ""),
    )
    if PRICE_MILESTONE_EMAIL_GUARD.get(dedupe_key):
        return
    PRICE_MILESTONE_EMAIL_GUARD[dedupe_key] = True

    # Prevent unbounded growth for very long scheduler uptime.
    if len(PRICE_MILESTONE_EMAIL_GUARD) > 5000:
        for old_key in list(PRICE_MILESTONE_EMAIL_GUARD.keys())[:1000]:
            PRICE_MILESTONE_EMAIL_GUARD.pop(old_key, None)

    subject = _build_price_milestone_subject(milestone)
    body, html_body = _build_price_milestone_content(milestone)
    html_body = _add_instrument_email_heading(milestone.get("Script"), subject, html_body)
    recipients = CONFIG.get("email_notifications", {}).get("signal_recipients")
    send_email_notification(subject, body, html_body=html_body, recipients=recipients, high_priority=True)


def process_next_candle_warning(config_key, output_line, script_config=None):
    """Email one red next-candle warning while suppressing duplicate output."""
    warning = parse_next_candle_warning(output_line)
    if warning is None:
        return
    process_monthly_red_candle(warning)

    send_on_signals = CONFIG.get("email_notifications", {}).get("send_on_signals", False)
    script_emails_enabled = not script_config or script_config.get("send_signal_emails", True)
    if not send_on_signals or not script_emails_enabled:
        return

    dedupe_key = (
        warning["Script"].upper(),
        warning["Symbol"],
        warning["Time"],
    )
    if NEXT_CANDLE_WARNING_EMAIL_GUARD.get(dedupe_key):
        return
    NEXT_CANDLE_WARNING_EMAIL_GUARD[dedupe_key] = True
    if len(NEXT_CANDLE_WARNING_EMAIL_GUARD) > 5000:
        for old_key in list(NEXT_CANDLE_WARNING_EMAIL_GUARD.keys())[:1000]:
            NEXT_CANDLE_WARNING_EMAIL_GUARD.pop(old_key, None)

    subject = _build_next_candle_warning_subject(warning)
    body, html_body = _build_next_candle_warning_content(warning)
    recipients = CONFIG.get("email_notifications", {}).get("signal_recipients")
    send_email_notification(subject, body, html_body=html_body, recipients=recipients, high_priority=True)


def process_trade_result(config_key, output_line, script_config=None):
    """Normalize a [TRADE RESULT] line and route it through the trade report/email path."""
    if "[TRADE RESULT]" not in output_line:
        return
    fields = dict(re.findall(r"(\w+)=(\S+)", output_line))
    if not all(fields.get(key) for key in ("Script", "Side", "Symbol", "Strike", "SellAt")):
        return
    time_value = fields.get("Time")
    if not time_value:
        time_value = get_ist_time().isoformat(timespec="seconds")
    matching_signal_was_emailed = _matching_trade_email_was_sent(
        fields["Script"],
        fields["Symbol"],
        "SELL",
        fields["Strike"],
        fields["SellAt"],
        time_value,
    )
    synthetic = (
        "[TRADE SIGNAL] "
        f"Script={fields['Script']} Side=SELL Time={time_value} "
        f"Symbol={fields['Symbol']} Strike={fields['Strike']} Price={fields['SellAt']} "
        f"{f'BuyAt={fields['BuyAt']} ' if fields.get('BuyAt') else ''}"
        f"{f'SellAt={fields['SellAt']} ' if fields.get('SellAt') else ''}"
        f"{f'Qty={fields['Qty']} ' if fields.get('Qty') else ''}"
        f"{f'PnL={fields['PnL']} ' if fields.get('PnL') else ''}"
        f"{f'HighestPrice={fields['HighestPrice']} ' if fields.get('HighestPrice') else ''}"
        f"Reason=Trade result OrderPlaced={fields.get('OrderPlaced', 'NO')}"
    )
    process_trade_signal(
        config_key,
        synthetic,
        script_config,
        suppress_email=matching_signal_was_emailed,
    )


def process_order_confirmation(config_key, output_line, script_config=None):
    """Convert paper/order confirmation lines into a standard BUY trade email."""
    match = re.search(
        r"\[(?:PAPER BUY TRACKED|BUY CONFIRMED)\]\s+(\S+)\s+Qty=(\S+)\s+Price=(\S+)",
        output_line,
    )
    if not match:
        return
    symbol, qty, price = match.groups()
    timestamp_match = re.search(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]", output_line)
    time_value = (
        timestamp_match.group(1).replace(" ", "T")
        if timestamp_match
        else get_ist_time().isoformat(timespec="seconds")
    )
    strike_match = re.search(r"-(\d+)-(?:CE|PE)$", symbol)
    strike = strike_match.group(1) if strike_match else "NA"
    if _matching_trade_email_was_sent(
        config_key, symbol, "BUY", strike, price, time_value
    ):
        return
    synthetic = (
        "[TRADE SIGNAL] "
        f"Script={config_key} Side=BUY Time={time_value} "
        f"Symbol={symbol} Strike={strike} "
        f"Price={price} Qty={qty} Reason=PAPER BUY CONFIRMED OrderPlaced=NO"
    )
    process_trade_signal(config_key, synthetic, script_config)


def capture_script_output(config_key, process, run_log_path, run_context, script_config=None):
    """Read and log script output in real-time"""
    try:
        with Path(run_log_path).open("a", encoding="utf-8") as script_log_handle:
            while True:
                line = process.stdout.readline()
                if not line:
                    break
                output = str(line).rstrip("\r\n")
                if output:
                    run_context["recent_output"].append(output)
                    logger.info(f"[{config_key}] {output}")
                    script_log_handle.write(f"{output}\n")
                    script_log_handle.flush()
                    process_daily_limit_paper_mode(config_key, output, script_config)
                    process_trade_signal(config_key, output, script_config)
                    process_price_milestone(config_key, output, script_config)
                    process_next_candle_warning(config_key, output, script_config)
                    process_monthly_position_track(config_key, output)
                    process_monthly_option_snapshot(config_key, output)
                    process_trade_result(config_key, output, script_config)
                    process_order_confirmation(config_key, output, script_config)
                    process_scan_results(config_key, output, script_config)
    except Exception as e:
        logger.error(f"[{config_key}] Error reading output: {e}")


def _is_scan_script(config_key, script_name=""):
    """Identify scan scripts that finish normally with exit code 0."""
    text = f"{config_key} {script_name}".upper()
    return "SCAN" in text or "YFDAY" in text or "YFWEEK" in text


def process_scan_results(script_name, output, script_config=None):
    """Email scan reports, including every Yahoo Finance BUY/SELL signal."""
    if "[SCAN RESULTS]" not in output:
        return

    script_match = re.search(r"Script=([^\s]+)", output)
    period_match = re.search(r"Period=([^\s]+)", output)
    date_match = re.search(r"ScanDate=([^\s]+)", output)
    json_match = re.search(r"Results=(\[.*\])\s*$", output)
    if not all((script_match, period_match, date_match, json_match)):
        logger.warning(f"[{script_name}] Could not parse scanner result line")
        return

    try:
        results = json.loads(json_match.group(1))
        if not isinstance(results, list):
            raise ValueError("Results must be a JSON list")
    except Exception as exc:
        logger.error(f"[{script_name}] Invalid scan result JSON: {exc}")
        return

    scan_script = script_match.group(1)
    period = period_match.group(1).lower()
    scan_date = date_match.group(1)

    if script_config is not None and not script_config.get("send_signal_emails", True):
        return

    is_yahoo_scan = scan_script.lower() in {"yfday", "yfweek"}
    buys = [row for row in results if isinstance(row, dict) and str(row.get("side", "")).upper() == "BUY"]
    report_rows = (
        [row for row in results if isinstance(row, dict)]
        if is_yahoo_scan
        else buys
    )
    if not report_rows and not is_yahoo_scan:
        logger.info(f"[{script_name}] Scan completed with no BUY signals; skipping email")
        return

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Scan Results"
    sheet.append(("Stock Name", "Price", "ST Value", "Signal", "Generated Date"))
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for row in report_rows:
        if isinstance(row, dict):
            try:
                generated_date = datetime.strptime(str(row.get("date", "") or ""), "%Y-%m-%d")
            except (TypeError, ValueError):
                try:
                    generated_date = datetime.strptime(scan_date, "%Y-%m-%d")
                except (TypeError, ValueError):
                    generated_date = None
            sheet.append((
                row.get("symbol", ""),
                row.get("price", ""),
                row.get("supertrend", ""),
                str(row.get("side", "")).upper(),
                generated_date,
            ))

    for index, width in enumerate((20, 14, 14, 10, 14), start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=index).column_letter].width = width
    sheet.column_dimensions["E"].width = 14
    for cell in sheet["E"][1:]:
        cell.number_format = "yyyy-mm-dd"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    attachment_path = RUN_LOG_DIR / f"{period}_scan_{scan_date.replace('-', '')}.xlsx"
    workbook.save(attachment_path)

    subject = f"[{period.upper()} SCAN REPORT] {scan_script} {scan_date}"
    report_title = "Signals" if is_yahoo_scan else "BUY signals"
    body_lines = [subject, "", f"{report_title} ({len(report_rows)})"]
    for row in report_rows:
        body_lines.append(
            f"{str(row.get('side', '')).upper()} | {row.get('symbol', '')} | Date={row.get('date', '')} | "
            f"Price={row.get('price', '')} | Supertrend={row.get('supertrend', '')} | "
            f"RSI={row.get('rsi', '')}"
        )

    html_rows = "".join(
        "<tr>"
        f"<td>{row.get('symbol', '')}</td>"
        f"<td>{row.get('side', '')}</td>"
        f"<td>{row.get('date', '')}</td>"
        f"<td>{row.get('price', '')}</td>"
        f"<td>{row.get('supertrend', '')}</td>"
        f"<td>{row.get('rsi', '')}</td>"  # Add RSI value
        "</tr>"
        for row in report_rows
    )
    html_body = (
        f"<h2>{subject}</h2>"
        f"<p>{report_title}: {len(report_rows)}</p>"
        "<table border='1' cellpadding='5' cellspacing='0'>"
        "<tr><th>Symbol</th><th>Side</th><th>Date</th><th>Price</th><th>Supertrend</th><th>RSI</th></tr>"
        f"{html_rows}</table>"
    )

    recipients = CONFIG.get("email_notifications", {}).get("scan_report_recipients")
    send_email_notification(
        subject,
        "\n".join(body_lines),
        attachment_path=attachment_path,
        html_body=html_body,
        recipients=recipients,
    )


def launch_script(script_name, config_key):
    """Launch a script in a separate process"""
    script_path = Path(__file__).parent / script_name
    
    if not script_path.exists():
        logger.error(f"[ERROR] Script not found: {script_path}")
        return None
    
    try:
        logger.info(f"[SELECTED] {config_key} selected for running")
        started_at = get_ist_time()
        run_log_path = build_temp_run_log_path(config_key, started_at)
        append_run_log(
            run_log_path,
            f"[{started_at.strftime('%Y-%m-%d %H:%M:%S %Z')}] [STARTED] {config_key} -> {script_name}",
        )
        
        # Build command with dry-run flag if enabled
        cmd = [sys.executable, str(script_path)]
        
        if CONFIG.get("dry_run"):
            cmd.append("--dry-run")
        
        # Start process with real-time output capture
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # Merge stderr into stdout
            cwd=Path(__file__).parent,
            bufsize=1,  # Line buffered
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
        
        logger.info(f"[STARTED] {config_key} started (PID {process.pid})")

        run_context = {
            "process": process,
            "config_key": config_key,
            "script_name": script_name,
            "started_at": started_at,
            "run_log_path": run_log_path,
            "recent_output": deque(maxlen=25),
            "failure_signature": None,
            "failure_summary": None,
        }
        
        # Start output capture in a separate thread
        script_config = SCRIPTS_SCHEDULE.get(config_key, {})
        output_thread = threading.Thread(
            target=capture_script_output,
                                                                                        
            args=(config_key, process, run_log_path, run_context, script_config),
            daemon=True
        )
        output_thread.start()

        run_context["output_thread"] = output_thread
        return run_context
    
    except Exception as e:
        logger.error(f"[ERROR] Failed to launch {script_name}: {e}")
        return None


def log_startup_status():
    """Log startup status once"""
    now = get_ist_time()
    cleanup_old_logs()
    logger.info("=" * 80)
    logger.info(f"[SCHEDULER] Started at {now.strftime('%Y-%m-%d %H:%M:%S IST')}")
    logger.info(f"[MODE] {'DRY RUN' if CONFIG['dry_run'] else 'LIVE'}")
    logger.info(f"[SCRIPTS] {len(SCRIPTS_SCHEDULE)} scripts configured")
    for key, config in SCRIPTS_SCHEDULE.items():
        logger.info(f"  - {key}: {'ENABLED' if config.get('enabled') else 'DISABLED'}")
    
    email_cfg = CONFIG.get("email_notifications", {})
    if email_cfg.get("enabled") and email_cfg.get("smtp_username") and email_cfg.get("smtp_password"):
        logger.info("[EMAIL] SMTP credentials loaded")
        # Test email sending
        send_email_notification(
            "Scheduler Startup Test",
            "If you can read this, the scheduler has started successfully.",
            recipients=["basappafamily6@gmail.com"],
        )
    else:
        logger.warning("[EMAIL] Scheduler startup email skipped; SMTP credentials are not configured")
    logger.info("=" * 80)


def scheduler_loop():
    """Main scheduler loop - runs continuously"""
    log_startup_status()

    running_processes = {}
    script_launch_logged = set()
    launched_run_windows = set()
    blocked_failures = {}

    try:
        _ensure_monthly_reports(get_ist_time().replace(day=1))
        while True:
            try:
                send_due_monthly_reports()
            except Exception as exc:
                logger.error(f"[MONTHLY REPORT] Monthly delivery failed: {exc}")
            cleanup_old_logs()
            handle_process_state_changes(running_processes, script_launch_logged, blocked_failures)

            for config_key, script_config in SCRIPTS_SCHEDULE.items():
                clear_failure_block_if_needed(config_key, script_config, blocked_failures)
                should_run = should_script_run_now(script_config)
                is_running = config_key in running_processes and running_processes[config_key]["process"].poll() is None

                if should_run and not is_running:
                    run_window_key = get_run_window_key(script_config)
                    if script_config.get("run_once_per_window") and run_window_key in launched_run_windows:
                        continue
                    if config_key in blocked_failures:
                        continue

                    conflicting_script = get_conflicting_running_script(config_key, script_config, running_processes)
                    if conflicting_script is not None:
                        logger.info(f"[SKIP] {config_key} not started because {conflicting_script} is already running")
                        continue

                    delay_sec = script_config.get("api_delay_seconds", 0)
                    if delay_sec > 0:
                        logger.info(f"[DELAY] Waiting {delay_sec}s before {config_key}...")
                        monitored_sleep(delay_sec, running_processes, script_launch_logged, blocked_failures)

                    handle_process_state_changes(running_processes, script_launch_logged, blocked_failures)
                    if config_key in blocked_failures:
                        continue
                    if config_key in running_processes and running_processes[config_key]["process"].poll() is None:
                        continue

                    conflicting_script = get_conflicting_running_script(config_key, script_config, running_processes)
                    if conflicting_script is not None:
                        logger.info(f"[SKIP] {config_key} not started because {conflicting_script} is already running")
                        continue

                    process = launch_script(script_config["script_name"], config_key)
                    if process:
                        running_processes[config_key] = process
                        script_launch_logged.add(config_key)
                        if script_config.get("run_once_per_window"):
                            launched_run_windows.add(run_window_key)

                elif not should_run and is_running:
                    logger.info(f"[STOP] Stopping {config_key} (trading hours ended)")
                    stop_script(running_processes[config_key], script_config, reason="Trading window ended")
                    del running_processes[config_key]
                    script_launch_logged.discard(config_key)
                    blocked_failures.pop(config_key, None)

                elif not should_run and config_key in script_launch_logged:
                    script_launch_logged.discard(config_key)
                    blocked_failures.pop(config_key, None)

            handle_process_state_changes(running_processes, script_launch_logged, blocked_failures)
            monitored_sleep(CONFIG["check_interval_seconds"], running_processes, script_launch_logged, blocked_failures)

    except KeyboardInterrupt:
        logger.info("[STOP] Scheduler stopped by user")
        for config_key, run_context in list(running_processes.items()):
            logger.info(f"[STOP] Terminating {config_key}...")
            stop_script(run_context, SCRIPTS_SCHEDULE[config_key], reason="Scheduler stopped by user")
        sys.exit(0)


def print_schedule():
    """Print the configured schedule in a readable format"""
    print("\n" + "=" * 80)
    print("[SCHEDULE] CONFIGURED SCHEDULE")
    print("=" * 80)
    
    for config_key, script_config in SCRIPTS_SCHEDULE.items():
        status = "[OK] ENABLED" if script_config.get("enabled") else "[ERROR] DISABLED"
        day_names = []
        for day in script_config.get("run_days", []):
            if isinstance(day, DayOfWeek):
                day_names.append(day.name)
            else:
                day_names.append(str(day))
        days = ", ".join(day_names)
        start = script_config.get("run_time_start", "N/A")
        end = script_config.get("run_time_end", "N/A")
        delay = script_config.get("api_delay_seconds", 0)
        days_of_month = script_config.get("run_days_of_month")
        
        print(f"\n{config_key:20} {status}")
        print(f"  Script:  {script_config.get('script_name')}")
        print(f"  Desc:    {script_config.get('description')}")
        print(f"  Days:    {days}")
        
        # Show day-of-month info if configured
        if days_of_month is not None:
            if isinstance(days_of_month, list) and len(days_of_month) > 0:
                # Show specific days of month
                print(f"  Of Month: Days {min(days_of_month)}-{max(days_of_month)}")
            else:
                print(f"  Of Month: Every day")
        else:
            print(f"  Of Month: Every day")
        
        print(f"  Time:    {start} - {end} IST")
        if delay > 0:
            print(f"  Delay:   {delay} seconds (before API call)")
    
    print("\n" + "=" * 80)
    print(f"Mode: {'DRY RUN' if CONFIG['dry_run'] else 'LIVE'}")
    email_cfg = CONFIG.get("email_notifications", {})
    print(f"Email: {'ENABLED' if email_cfg.get('enabled') else 'DISABLED'}")
    print("=" * 80 + "\n")


def modify_schedule(script_key, days=None, start_time=None, end_time=None, enabled=None):
    """Modify schedule for a specific script"""
    if script_key not in SCRIPTS_SCHEDULE:
        logger.error(f"Script '{script_key}' not found in schedule")
        return False
    
    config = SCRIPTS_SCHEDULE[script_key]
    
    if days is not None:
        config["run_days"] = days
        logger.info(f"Updated {script_key} run days: {[d.name for d in days]}")
    
    if start_time is not None:
        config["run_time_start"] = start_time
        logger.info(f"Updated {script_key} start time: {start_time}")
    
    if end_time is not None:
        config["run_time_end"] = end_time
        logger.info(f"Updated {script_key} end time: {end_time}")
    
    if enabled is not None:
        config["enabled"] = enabled
        logger.info(f"Updated {script_key} enabled: {enabled}")
    
    return True


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(
        description="Central Scheduler for Stock Scanner Scripts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scheduler.py                    # Run in live mode
  python scheduler.py --dry-run         # Test without broker calls
  python scheduler.py --show-schedule    # Display configured schedule
  python scheduler.py --logs             # Show log directory
        """
    )
    
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run in dry-run mode (no broker requests sent)"
    )
    
    parser.add_argument(
        "--show-schedule",
        action="store_true",
        help="Display the current schedule and exit"
    )
    
    parser.add_argument(
        "--logs",
        action="store_true",
        help="Show log file location and exit"
    )
    
    parser.add_argument(
        "--disable-script",
        type=str,
        help="Disable a specific script (e.g., NIFTY)"
    )
    
    parser.add_argument(
        "--enable-script",
        type=str,
        help="Enable a specific script"
    )
    
    args = parser.parse_args()
    load_scheduler_config()
    
    # Handle CLI arguments
    if args.dry_run:
        CONFIG["dry_run"] = True
        logger.info("[DRY_RUN] DRY RUN MODE ENABLED - No broker requests will be sent")
    
    if args.show_schedule:
        print_schedule()
        sys.exit(0)
    
    if args.logs:
        print(f"\n[LOG_DIR] Log directory: {LOG_DIR}")
        print(f"[LOG_FILE] Current log: {log_file}\n")
        sys.exit(0)
    
    if args.disable_script:
        if args.disable_script in SCRIPTS_SCHEDULE:
            SCRIPTS_SCHEDULE[args.disable_script]["enabled"] = False
            logger.info(f"Disabled: {args.disable_script}")
        else:
            logger.error(f"Script not found: {args.disable_script}")
    
    if args.enable_script:
        if args.enable_script in SCRIPTS_SCHEDULE:
            SCRIPTS_SCHEDULE[args.enable_script]["enabled"] = True
            logger.info(f"Enabled: {args.enable_script}")
        else:
            logger.error(f"Script not found: {args.enable_script}")
    
    # Start the main scheduler
    scheduler_loop()
