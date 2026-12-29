#!/usr/bin/env python3
"""
Personal Runner – Telegram bot + Mini App
Live host/project monitoring, balance system, Groq AI auto-heal, auto WebApp.
"""

import os
import re
import sys
import ast
import json
import time
import shutil
import asyncio
import logging
import zipfile
import functools
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List

import psutil
import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    WebAppInfo,
    MenuButtonWebApp,
)
from aiogram.client.default import DefaultBotProperties

# ----------------------------------------------------
# CONFIGURATION
# ----------------------------------------------------
DEFAULT_BOT_TOKEN = "9117264833:AAFqJN3ldtBpy3ZRK2P5rH4d2WYEydjgBCg"
DEFAULT_ADMIN_ID = 7907603451

BOT_TOKEN = (DEFAULT_BOT_TOKEN or os.getenv("BOT_TOKEN", "")).strip()
try:
    ADMIN_ID = int(str(DEFAULT_ADMIN_ID) or os.getenv("ADMIN_ID", "0"))
except ValueError:
    ADMIN_ID = 0

# Groq API for auto-heal
GROQ_API_KEY = os.getenv(
    "GROQ_API_KEY",
    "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",
)
GROQ_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.3-70b-versatile",
]

DB_FILE = "running_db.json"
BALANCE_FILE = "balance.json"
HOST_INFO_CACHE = {"data": None, "ts": 0}
HOST_INFO_TTL = 300  # 5 min for geo IP

# Pricing (USD)
INITIAL_BALANCE = 25.0
COST_PER_HOUR = 0.05          # base cost per running hour
COST_PER_GB_RAM_HOUR = 0.02   # extra per GB RAM average
COST_PER_GB_TRAFFIC = 0.01

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("runner")

if not BOT_TOKEN:
    logger.critical("BOT_TOKEN is not set.")
    sys.exit(1)
if not ADMIN_ID:
    logger.critical("ADMIN_ID is not set or invalid.")
    sys.exit(1)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="Markdown"))
dp = Dispatcher(storage=MemoryStorage())

RUNNING_PROCESSES: Dict[int, Dict[str, Any]] = {}
START_TIME = time.time()
WEBAPP_URL: Optional[str] = None

# ----------------------------------------------------
# BALANCE HELPERS
# ----------------------------------------------------
def load_balance() -> float:
    try:
        if os.path.exists(BALANCE_FILE):
            with open(BALANCE_FILE, "r") as f:
                return float(json.load(f).get("balance", INITIAL_BALANCE))
    except Exception:
        pass
    return INITIAL_BALANCE


def save_balance(val: float):
    try:
        with open(BALANCE_FILE, "w") as f:
            json.dump({"balance": round(val, 4)}, f)
    except Exception:
        logger.exception("save_balance failed")


BALANCE = load_balance()


def deduct_cost(amount: float):
    global BALANCE
    BALANCE = max(0.0, BALANCE - amount)
    save_balance(BALANCE)


# ----------------------------------------------------
# DATABASE HELPERS
# ----------------------------------------------------
def save_db():
    try:
        data = {}
        for pid, info in RUNNING_PROCESSES.items():
            data[str(pid)] = {
                "file_name": info["file_name"],
                "work_dir": info["work_dir"],
                "user_id": info["user_id"],
                "end_time": info["end_time"].strftime("%Y-%m-%d %H:%M:%S"),
                "start_time": info.get("start_time", datetime.now()).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "cost": info.get("cost", 0.0),
                "traffic_start": info.get("traffic_start", 0),
            }
        with open(DB_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        logger.exception("save_db failed")


def cleanup_stale_state():
    try:
        if os.path.exists(DB_FILE):
            os.remove(DB_FILE)
    except Exception:
        pass
    try:
        for entry in os.listdir(os.getcwd()):
            if entry.startswith("run_") and os.path.isdir(entry):
                shutil.rmtree(entry, ignore_errors=True)
    except Exception:
        pass


# ----------------------------------------------------
# HOST / GEO INFO
# ----------------------------------------------------
async def fetch_public_ip_info() -> dict:
    now = time.time()
    if HOST_INFO_CACHE["data"] and now - HOST_INFO_CACHE["ts"] < HOST_INFO_TTL:
        return HOST_INFO_CACHE["data"]
    info = {
        "ip": "unknown",
        "country": "—",
        "country_code": "",
        "city": "—",
        "org": "—",
        "isp": "—",
    }
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            for url in (
                "https://ipapi.co/json/",
                "http://ip-api.com/json/?fields=status,message,country,countryCode,city,isp,org,query",
            ):
                try:
                    r = await client.get(url)
                    if r.status_code == 200:
                        j = r.json()
                        if "query" in j or "ip" in j:
                            info["ip"] = j.get("query") or j.get("ip", "unknown")
                            info["country"] = j.get("country", "—")
                            info["country_code"] = j.get("countryCode") or j.get(
                                "country_code", ""
                            )
                            info["city"] = j.get("city", "—")
                            info["org"] = j.get("org", "—")
                            info["isp"] = j.get("isp", j.get("org", "—"))
                            break
                except Exception:
                    continue
    except Exception:
        logger.debug("geo ip fetch failed", exc_info=True)
    HOST_INFO_CACHE["data"] = info
    HOST_INFO_CACHE["ts"] = now
    return info


def get_process_stats(pid: int) -> dict:
    """Return cpu%, ram bytes, traffic bytes for a PID."""
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            cpu = p.cpu_percent(interval=0.0)
            mem = p.memory_info().rss
            try:
                io = p.io_counters()
                traffic = (io.read_bytes or 0) + (io.write_bytes or 0)
            except Exception:
                traffic = 0
        return {"cpu": cpu, "ram": mem, "traffic": traffic}
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return {"cpu": 0.0, "ram": 0, "traffic": 0}


def collect_host_stats() -> dict:
    cpu = psutil.cpu_percent(interval=0.15)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    return {
        "cpu_percent": cpu,
        "ram_used": ram.used,
        "ram_total": ram.total,
        "ram_percent": ram.percent,
        "disk_free": disk.free,
        "disk_total": disk.total,
        "disk_percent": disk.percent,
        "net_recv": net.bytes_recv,
        "net_sent": net.bytes_sent,
        "uptime_sec": int(time.time() - START_TIME),
    }


# ----------------------------------------------------
# KEYBOARDS
# ----------------------------------------------------
def kbtn(text, style=None):
    if style:
        try:
            return KeyboardButton(text=text, style=style)
        except Exception:
            pass
    return KeyboardButton(text=text)


def get_main_keyboard():
    buttons = [
        [kbtn("📤 Upload & Run Project", "primary")],
        [kbtn("📁 My Projects", "primary"), kbtn("🖥 Server Status", "primary")],
        [kbtn("💰 Balance & Billing", "success")],
        [kbtn("📖 Tutorial", "success")],
    ]
    # Add Mini App button when URL is known
    if WEBAPP_URL:
        try:
            buttons.insert(
                0,
                [
                    KeyboardButton(
                        text="🚀 Open Mini App",
                        web_app=WebAppInfo(url=WEBAPP_URL),
                    )
                ],
            )
        except Exception:
            pass
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


def get_cancel_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[kbtn("❌ Cancel", "danger")]],
        resize_keyboard=True,
    )


def get_time_unit_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [kbtn("⏱ Hours", "primary"), kbtn("📅 Days", "success")],
            [kbtn("❌ Cancel", "danger")],
        ],
        resize_keyboard=True,
    )


# ----------------------------------------------------
# MIDDLEWARE / SAFETY
# ----------------------------------------------------
@dp.message.outer_middleware()
async def admin_only_middleware(handler, event: types.Message, data):
    if event.from_user and event.from_user.id == ADMIN_ID:
        return await handler(event, data)
    await event.answer("⛔ This bot is private.")
    return


def safe_handler(func):
    @functools.wraps(func)
    async def wrapper(message: types.Message, *args, **kwargs):
        try:
            return await func(message, *args, **kwargs)
        except Exception:
            logger.exception("Handler error in %s", func.__name__)
            try:
                await message.answer(
                    "⚠️ An unexpected error occurred. The team has been notified.",
                    reply_markup=get_main_keyboard(),
                )
            except Exception:
                pass

    return wrapper


@dp.error()
async def global_error_handler(event: types.ErrorEvent):
    logger.exception("Unhandled error: %s", event.exception)
    return True


# ----------------------------------------------------
# STATES
# ----------------------------------------------------
class UploadState(StatesGroup):
    waiting_for_file = State()
    waiting_for_entry_choice = State()
    waiting_for_duration_unit = State()
    waiting_for_duration_value = State()


class ProjectManageState(StatesGroup):
    waiting_for_project_selection = State()
    waiting_for_action = State()
    waiting_for_extend_time = State()


# ----------------------------------------------------
# PROJECT HELPERS
# ----------------------------------------------------
IMPORT_TO_PIP = {
    "cv2": "opencv-python",
    "PIL": "Pillow",
    "yaml": "PyYAML",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodome",
    "sklearn": "scikit-learn",
    "telebot": "pyTelegramBotAPI",
    "telegram": "python-telegram-bot",
    "jwt": "PyJWT",
    "MySQLdb": "mysqlclient",
    "psycopg2": "psycopg2-binary",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "fitz": "PyMuPDF",
    "socks": "PySocks",
    "OpenSSL": "pyOpenSSL",
    "serial": "pyserial",
    "telethon": "Telethon",
    "pyrogram": "pyrogram",
    "tgcrypto": "TgCrypto",
    "aiohttp": "aiohttp",
    "httpx": "httpx",
    "requests": "requests",
    "flask": "flask",
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "numpy": "numpy",
    "pandas": "pandas",
}

try:
    STDLIB_MODULES = set(sys.stdlib_module_names)
except AttributeError:
    STDLIB_MODULES = set(sys.builtin_module_names)

IGNORED_DIR_NAMES = {
    "__pycache__",
    "__MACOSX",
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "webapp",
}

ENTRY_CONFIG = {
    "python": (
        ["main.py", "bot.py", "run.py", "app.py", "start.py", "runner.py"],
        (".py",),
    ),
    "node": (
        [
            "index.js",
            "main.js",
            "app.js",
            "server.js",
            "bot.js",
            "index.ts",
            "main.ts",
            "app.ts",
            "server.ts",
            "bot.ts",
        ],
        (".js", ".ts"),
    ),
    "go": (["main.go", "bot.go", "app.go"], (".go",)),
    "java": (["Main.java", "App.java", "Bot.java", "Runner.java"], (".java",)),
    "php": (["index.php", "main.php", "app.php", "bot.php"], (".php",)),
    "rust": (["main.rs", "bot.rs"], (".rs",)),
}


def flatten_single_subdir(work_dir):
    try:
        items = [
            i
            for i in os.listdir(work_dir)
            if i not in IGNORED_DIR_NAMES and not i.startswith(".")
        ]
        if len(items) == 1:
            inner = os.path.join(work_dir, items[0])
            if os.path.isdir(inner):
                for item in os.listdir(inner):
                    shutil.move(os.path.join(inner, item), os.path.join(work_dir, item))
                shutil.rmtree(inner, ignore_errors=True)
    except Exception:
        logger.exception("flatten_single_subdir failed")


def walk_files(work_dir, suffixes):
    if isinstance(suffixes, str):
        suffixes = (suffixes,)
    matches = []
    for root, dirs, files in os.walk(work_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
        for f in files:
            if f.endswith(suffixes):
                matches.append(os.path.join(root, f))
    return matches


def find_entry_file(work_dir, candidates, suffixes):
    for c in candidates:
        p = os.path.join(work_dir, c)
        if os.path.isfile(p):
            return p
    for root, dirs, files in os.walk(work_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
        for c in candidates:
            if c in files:
                return os.path.join(root, c)
    matches = walk_files(work_dir, suffixes)
    if len(matches) == 1:
        return matches[0]
    if matches:
        matches.sort(key=lambda p: p.count(os.sep))
        return matches
    return None


def detect_project_type(work_dir):
    if os.path.exists(os.path.join(work_dir, "requirements.txt")) or walk_files(
        work_dir, ".py"
    ):
        return "python"
    if (
        os.path.exists(os.path.join(work_dir, "package.json"))
        or walk_files(work_dir, ".js")
        or walk_files(work_dir, ".ts")
    ):
        return "node"
    if walk_files(work_dir, ".go"):
        return "go"
    if walk_files(work_dir, ".java"):
        return "java"
    if walk_files(work_dir, ".php"):
        return "php"
    if walk_files(work_dir, ".rs"):
        return "rust"
    return None


def extract_py_imports(path):
    modules = set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            source = f.read()
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for n in node.names:
                    modules.add(n.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module and node.level == 0:
                    modules.add(node.module.split(".")[0])
    except Exception:
        pass
    return modules


def find_missing_python_packages(work_dir):
    local_names = set()
    for root, dirs, files in os.walk(work_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
        for f in files:
            if f.endswith(".py"):
                local_names.add(os.path.splitext(f)[0])
        for d in dirs:
            local_names.add(d)

    all_modules = set()
    for path in walk_files(work_dir, ".py"):
        all_modules |= extract_py_imports(path)

    to_install = []
    for mod in all_modules:
        if not mod or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", mod):
            continue
        if mod in STDLIB_MODULES or mod in local_names:
            continue
        try:
            if importlib.util.find_spec(mod) is not None:
                continue
        except Exception:
            pass
        to_install.append(IMPORT_TO_PIP.get(mod, mod))
    return sorted(set(to_install))


def find_missing_node_packages(work_dir):
    declared = set()
    pkg_json = os.path.join(work_dir, "package.json")
    if os.path.exists(pkg_json):
        try:
            with open(pkg_json, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f)
            declared |= set(data.get("dependencies", {}).keys())
            declared |= set(data.get("devDependencies", {}).keys())
        except Exception:
            pass

    required = set()
    require_re = re.compile(r"require\(\s*['\"]([^./][^'\"]*)['\"]\s*\)")
    import_re = re.compile(r"from\s+['\"]([^./][^'\"]*)['\"]")
    for path in walk_files(work_dir, ".js") + walk_files(work_dir, ".ts"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            for match in require_re.findall(content) + import_re.findall(content):
                pkg = (
                    match.split("/")[0]
                    if not match.startswith("@")
                    else "/".join(match.split("/")[:2])
                )
                required.add(pkg)
        except Exception:
            continue
    return sorted(required - declared)


async def run_and_log(cmd, cwd):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return proc.returncode, (out or b"").decode("utf-8", errors="replace")
    except Exception as e:
        return 1, str(e)


async def ensure_system_runtime(project_type, status_message: types.Message):
    return True


async def install_dependencies(work_dir, project_type, status_message: types.Message):
    if project_type == "python":
        req = os.path.join(work_dir, "requirements.txt")
        if os.path.exists(req):
            await status_message.edit_text("📦 Installing from requirements.txt…")
            code, out = await run_and_log(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    "--disable-pip-version-check",
                    "-r",
                    "requirements.txt",
                ],
                work_dir,
            )
            if code != 0:
                logger.warning("pip requirements failed: %s", out[-500:])
        missing = find_missing_python_packages(work_dir)
        if missing:
            await status_message.edit_text(
                f"📦 Installing detected packages: {', '.join(missing[:8])}…"
            )
            code, out = await run_and_log(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    "--disable-pip-version-check",
                    *missing,
                ],
                work_dir,
            )
            if code != 0:
                logger.warning("pip missing failed: %s", out[-500:])
    elif project_type == "node":
        missing = find_missing_node_packages(work_dir)
        if os.path.exists(os.path.join(work_dir, "package.json")):
            await status_message.edit_text("📦 npm install…")
            code, out = await run_and_log(["npm", "install", "--prefer-offline"], work_dir)
            if code != 0:
                logger.warning("npm install failed: %s", out[-500:])
        elif missing:
            await status_message.edit_text(f"📦 npm install {', '.join(missing[:6])}…")
            code, out = await run_and_log(
                ["npm", "install", "--prefer-offline", *missing], work_dir
            )


def build_run_command(entry_path, project_type):
    if project_type == "python":
        return [sys.executable, "-u", entry_path], os.path.dirname(entry_path) or "."
    if project_type == "node":
        if entry_path.endswith(".ts"):
            return ["npx", "ts-node", entry_path], os.path.dirname(entry_path) or "."
        return ["node", entry_path], os.path.dirname(entry_path) or "."
    if project_type == "go":
        return ["go", "run", entry_path], os.path.dirname(entry_path) or "."
    if project_type == "php":
        return ["php", entry_path], os.path.dirname(entry_path) or "."
    if project_type == "java":
        return ["java", entry_path.replace(".java", "")], os.path.dirname(entry_path) or "."
    if project_type == "rust":
        return ["cargo", "run"], os.path.dirname(entry_path) or "."
    return None, None


# ----------------------------------------------------
# AI AUTO-HEAL (Groq)
# ----------------------------------------------------
async def call_groq(prompt: str, system: str = "You are a senior Python/Node debugger.") -> Optional[str]:
    if not GROQ_API_KEY:
        return None
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    for model in GROQ_MODELS:
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 2048,
                    },
                )
                if r.status_code == 200:
                    j = r.json()
                    content = (
                        j.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                    )
                    if content:
                        logger.info("Groq model %s succeeded", model)
                        return content
                else:
                    logger.warning(
                        "Groq model %s failed: %s %s", model, r.status_code, r.text[:200]
                    )
        except Exception as e:
            logger.warning("Groq model %s exception: %s", model, e)
            continue
    return None


async def try_auto_heal(pid: int, info: dict, exit_code: int, log_tail: str):
    """Attempt to fix a crashed project using Groq and restart it."""
    work_dir = info["work_dir"]
    file_name = info["file_name"]
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🩺 **Auto-heal started** for `{file_name}` (PID {pid}, exit {exit_code})",
        )
    except Exception:
        pass

    sources = []
    for path in walk_files(work_dir, (".py", ".js", ".ts"))[:4]:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                src = f.read()[:4000]
            sources.append(f"### {os.path.relpath(path, work_dir)}\n```\n{src}\n```")
        except Exception:
            pass

    prompt = (
        f"A project crashed with exit code {exit_code}.\n"
        f"Log tail:\n```\n{log_tail[-2500:]}\n```\n\n"
        f"Source files:\n" + "\n\n".join(sources) + "\n\n"
        "Reply with ONLY a JSON object: "
        '{"fixed_file": "relative/path", "new_content": "full new file content", "explanation": "short reason"}. '
        "If you cannot fix, return {\"fixed_file\": null, \"explanation\": \"reason\"}."
    )

    reply = await call_groq(prompt)
    if not reply:
        try:
            await bot.send_message(ADMIN_ID, "❌ Auto-heal: all Groq models failed.")
        except Exception:
            pass
        return

    try:
        m = re.search(r"\{[\s\S]*\}", reply)
        if not m:
            raise ValueError("no json")
        data = json.loads(m.group(0))
    except Exception:
        try:
            await bot.send_message(
                ADMIN_ID, f"🤖 AI suggestion (raw):\n```\n{reply[:1500]}\n```"
            )
        except Exception:
            pass
        return

    if not data.get("fixed_file") or not data.get("new_content"):
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🤖 AI could not auto-patch: {data.get('explanation', 'unknown')}",
            )
        except Exception:
            pass
        return

    target = os.path.join(work_dir, data["fixed_file"])
    if not os.path.abspath(target).startswith(os.path.abspath(work_dir)):
        return
    try:
        if os.path.exists(target):
            shutil.copy2(target, target + ".bak")
        with open(target, "w", encoding="utf-8") as f:
            f.write(data["new_content"])
        await bot.send_message(
            ADMIN_ID,
            f"✅ **Patched** `{data['fixed_file']}`\n_{data.get('explanation', '')}_\nRestarting…",
        )
        remaining = max(60, (info["end_time"] - datetime.now()).total_seconds())
        project_type = info.get("project_type", "python")
        entry_path = info.get("entry_path")
        if not entry_path:
            return
        cmd, run_dir = build_run_command(entry_path, project_type)
        if not cmd:
            return
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=run_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        new_pid = process.pid
        task = asyncio.create_task(
            monitor_and_auto_stop(new_pid, remaining, file_name, work_dir)
        )
        RUNNING_PROCESSES[new_pid] = {
            "process": process,
            "file_name": file_name,
            "work_dir": work_dir,
            "user_id": info["user_id"],
            "end_time": datetime.now() + timedelta(seconds=remaining),
            "start_time": datetime.now(),
            "task": task,
            "cost": info.get("cost", 0.0),
            "traffic_start": 0,
            "entry_path": entry_path,
            "project_type": project_type,
            "log_buffer": [],
        }
        save_db()
        await bot.send_message(
            ADMIN_ID, f"🚀 Restarted as PID `{new_pid}` (remaining {int(remaining // 60)}m)"
        )
    except Exception as e:
        logger.exception("auto-heal apply failed")
        try:
            await bot.send_message(ADMIN_ID, f"❌ Auto-heal apply error: `{e}`")
        except Exception:
            pass


# ----------------------------------------------------
# PROCESS MONITOR + AUTO STOP + COST
# ----------------------------------------------------
async def monitor_and_auto_stop(pid, delay, file_name, work_dir):
    info = RUNNING_PROCESSES.get(pid)
    if not info:
        return
    start = time.time()
    log_buffer: List[str] = info.setdefault("log_buffer", [])

    async def drain_stdout():
        proc = info.get("process")
        if not proc or not proc.stdout:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                log_buffer.append(text)
                if len(log_buffer) > 200:
                    del log_buffer[:-150]
        except Exception:
            pass

    drain_task = asyncio.create_task(drain_stdout())

    try:
        while True:
            elapsed = time.time() - start
            if elapsed >= delay:
                break
            await asyncio.sleep(min(30, delay - elapsed))

            try:
                stats = get_process_stats(pid)
                hours = 30 / 3600
                ram_gb = stats["ram"] / (1024**3)
                cost = COST_PER_HOUR * hours + COST_PER_GB_RAM_HOUR * ram_gb * hours
                info["cost"] = info.get("cost", 0.0) + cost
                deduct_cost(cost)
            except Exception:
                pass

            proc = info.get("process")
            if proc and proc.returncode is not None:
                exit_code = proc.returncode
                log_tail = "\n".join(log_buffer[-80:])
                if exit_code != 0:
                    await try_auto_heal(pid, info, exit_code, log_tail)
                break
    except asyncio.CancelledError:
        drain_task.cancel()
        return
    finally:
        drain_task.cancel()

    if pid in RUNNING_PROCESSES:
        p_info = RUNNING_PROCESSES[pid]
        try:
            p = p_info["process"]
            if p.returncode is None:
                p.terminate()
                try:
                    await asyncio.wait_for(p.wait(), timeout=5)
                except Exception:
                    p.kill()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)
        del RUNNING_PROCESSES[pid]
        save_db()
        try:
            await bot.send_message(
                ADMIN_ID,
                f"⏰ **Time Expired / Stopped** Project `{file_name}` (PID: `{pid}`)",
            )
        except Exception:
            pass


# ----------------------------------------------------
# HANDLERS
# ----------------------------------------------------
@dp.message(CommandStart())
@safe_handler
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    extra = ""
    if WEBAPP_URL:
        extra = f"\n\n🚀 **Mini App ready:** open the button below for live dashboard."
    await message.answer(
        f"👋 **Personal Runner** is online.\n"
        f"Balance: `${BALANCE:.2f}`\n"
        f"Active projects: `{len(RUNNING_PROCESSES)}`"
        + extra,
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text == "❌ Cancel")
@safe_handler
async def cancel_action(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Cancelled.", reply_markup=get_main_keyboard())


@dp.message(F.text == "📖 Tutorial")
@safe_handler
async def show_tutorial(message: types.Message):
    await message.answer(
        "📖 **Tutorial**\n\n"
        "• **Supported:** Python, Node.js / TypeScript, Go, Java, PHP, Rust\n"
        "• **ZIP:** multi-file projects supported\n"
        "• **Duration:** hours or days – auto stop + delete when expired\n"
        "• **Live Mini App:** real-time CPU / RAM / traffic / cost every 2 s\n"
        "• **AI Auto-Heal:** if a project crashes, Groq models try to patch & restart\n"
        "• **Balance:** deducted by runtime + RAM usage\n"
        "• Upload a file → choose entry (if needed) → set duration → done\n",
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text == "💰 Balance & Billing")
@safe_handler
async def show_balance(message: types.Message):
    total_cost = sum(p.get("cost", 0) for p in RUNNING_PROCESSES.values())
    await message.answer(
        f"💰 **Balance & Billing**\n\n"
        f"• Remaining balance: `${BALANCE:.4f}`\n"
        f"• Running projects cost so far: `${total_cost:.4f}`\n"
        f"• Rate: `${COST_PER_HOUR}/h` base + `${COST_PER_GB_RAM_HOUR}/GB-RAM-h`\n"
        f"• Projects auto-delete when time expires\n",
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text == "🖥 Server Status")
@safe_handler
async def server_status(message: types.Message):
    host = collect_host_stats()
    geo = await fetch_public_ip_info()
    status_msg = (
        "🖥 **Detailed Server Status**\n\n"
        f"🌐 **IP:** `{geo['ip']}`\n"
        f"🏳️ **Country:** `{geo['country']}` (`{geo['country_code']}`)\n"
        f"🏙 **City:** `{geo['city']}`\n"
        f"🏢 **ISP / Org:** `{geo['isp'] or geo['org']}`\n\n"
        f"💻 **CPU:** `{host['cpu_percent']:.1f}%`\n"
        f"🧠 **RAM:** `{host['ram_used'] // (1024**2)} MB` / `{host['ram_total'] // (1024**2)} MB` "
        f"(`{host['ram_percent']:.0f}%`)\n"
        f"💾 **Disk Free:** `{host['disk_free'] // (1024**3)} GB`\n"
        f"📡 **Net:** ↓ `{host['net_recv'] // (1024**2)} MB`  ↑ `{host['net_sent'] // (1024**2)} MB`\n"
        f"⏱ **Uptime:** `{host['uptime_sec'] // 60} min`\n"
        f"⚙️ **Active Projects:** `{len(RUNNING_PROCESSES)}`\n"
        f"💰 **Balance:** `${BALANCE:.2f}`"
    )
    await message.answer(status_msg, reply_markup=get_main_keyboard())


@dp.message(F.text == "📤 Upload & Run Project")
@safe_handler
async def start_upload(message: types.Message, state: FSMContext):
    await state.set_state(UploadState.waiting_for_file)
    await message.answer(
        "📤 Send a single file (`.py .js .ts .go .java .php .rs`) or a `.zip` archive.",
        reply_markup=get_cancel_keyboard(),
    )


@dp.message(UploadState.waiting_for_file, F.document)
@safe_handler
async def handle_file(message: types.Message, state: FSMContext):
    doc = message.document
    file_name = doc.file_name or "project"
    ext = os.path.splitext(file_name)[1].lower()
    allowed_exts = [".py", ".js", ".ts", ".go", ".java", ".php", ".rs", ".zip"]
    if ext not in allowed_exts:
        await message.answer("❌ Unsupported file type.")
        return

    work_dir = f"run_{int(time.time())}_{message.from_user.id}"
    os.makedirs(work_dir, exist_ok=True)
    file_path = os.path.join(work_dir, file_name)

    await bot.download(doc, destination=file_path)

    if ext == ".zip":
        try:
            with zipfile.ZipFile(file_path, "r") as zip_ref:
                zip_ref.extractall(work_dir)
            os.remove(file_path)
            flatten_single_subdir(work_dir)
        except Exception as e:
            shutil.rmtree(work_dir, ignore_errors=True)
            await message.answer(f"❌ Zip extraction failed: `{str(e)[:200]}`")
            await state.clear()
            return

    project_type = detect_project_type(work_dir)
    if not project_type:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer("❌ Could not detect project type.")
        await state.clear()
        return

    candidates, suffixes = ENTRY_CONFIG[project_type]
    entry = find_entry_file(work_dir, candidates, suffixes)

    if isinstance(entry, list):
        buttons = [[kbtn(os.path.relpath(p, work_dir), "primary")] for p in entry[:12]]
        buttons.append([kbtn("❌ Cancel", "danger")])
        await state.update_data(
            work_dir=work_dir,
            project_type=project_type,
            file_name=file_name,
            entry_candidates=entry,
        )
        await state.set_state(UploadState.waiting_for_entry_choice)
        await message.answer(
            "📂 Multiple runnable files found. Which one should I run?",
            reply_markup=ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True),
        )
        return

    if not entry:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer("❌ No entry point found.")
        await state.clear()
        return

    await state.update_data(
        work_dir=work_dir,
        project_type=project_type,
        entry_path=entry,
        file_name=file_name,
    )
    await state.set_state(UploadState.waiting_for_duration_unit)
    await message.answer(
        f"✅ Detected **{project_type}** · entry `{os.path.relpath(entry, work_dir)}`\n"
        "Choose duration unit:",
        reply_markup=get_time_unit_keyboard(),
    )


@dp.message(UploadState.waiting_for_entry_choice)
@safe_handler
async def entry_choice_selected(message: types.Message, state: FSMContext):
    data = await state.get_data()
    work_dir = data["work_dir"]
    choice = message.text.strip()
    full = os.path.join(work_dir, choice)
    if not os.path.isfile(full):
        await message.answer("❌ Invalid selection.")
        return
    await state.update_data(entry_path=full)
    await state.set_state(UploadState.waiting_for_duration_unit)
    await message.answer(
        "Choose duration unit:",
        reply_markup=get_time_unit_keyboard(),
    )


@dp.message(UploadState.waiting_for_duration_unit, F.text.in_(["⏱ Hours", "📅 Days"]))
@safe_handler
async def select_duration_unit(message: types.Message, state: FSMContext):
    unit = "hours" if "Hours" in message.text else "days"
    await state.update_data(time_unit=unit)
    await state.set_state(UploadState.waiting_for_duration_value)
    await message.answer(
        f"Send a positive number of {unit}:",
        reply_markup=get_cancel_keyboard(),
    )


@dp.message(UploadState.waiting_for_duration_value)
@safe_handler
async def run_project_final(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit() or int(message.text) <= 0:
        await message.answer("❌ Send a valid positive integer.")
        return

    duration_val = int(message.text.strip())
    data = await state.get_data()
    work_dir = data["work_dir"]
    project_type = data["project_type"]
    entry_path = data["entry_path"]
    file_name = data["file_name"]
    unit = data["time_unit"]

    duration_seconds = duration_val * 3600 if unit == "hours" else duration_val * 86400
    end_time = datetime.now() + timedelta(seconds=duration_seconds)

    if BALANCE <= 0:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer(
            "❌ Insufficient balance. Top up or wait.",
            reply_markup=get_main_keyboard(),
        )
        await state.clear()
        return

    status_message = await message.answer("⚙️ Installing packages and preparing runtime…")

    runtime_ok = await ensure_system_runtime(project_type, status_message)
    if not runtime_ok:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer(
            "❌ Could not run this project type.",
            reply_markup=get_main_keyboard(),
        )
        await state.clear()
        return

    await install_dependencies(work_dir, project_type, status_message)

    cmd, run_dir = build_run_command(entry_path, project_type)
    if not cmd:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer(
            "❌ This project type is not supported.",
            reply_markup=get_main_keyboard(),
        )
        await state.clear()
        return

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=run_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        pid = process.pid

        task = asyncio.create_task(
            monitor_and_auto_stop(pid, duration_seconds, file_name, work_dir)
        )

        RUNNING_PROCESSES[pid] = {
            "process": process,
            "file_name": file_name,
            "work_dir": work_dir,
            "user_id": message.from_user.id,
            "end_time": end_time,
            "start_time": datetime.now(),
            "task": task,
            "cost": 0.0,
            "traffic_start": 0,
            "entry_path": entry_path,
            "project_type": project_type,
            "log_buffer": [],
        }
        save_db()

        await message.answer(
            f"🚀 **Project is now Running!**\n\n"
            f"📄 **Name:** `{file_name}`\n"
            f"🆔 **PID:** `{pid}`\n"
            f"📅 **Expires At:** `{end_time.strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"💰 **Balance:** `${BALANCE:.2f}`\n"
            f"Open the **Mini App** for live stats.",
            reply_markup=get_main_keyboard(),
        )
    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        await message.answer(
            f"❌ Execution Error: `{str(e)[:300]}`",
            reply_markup=get_main_keyboard(),
        )

    await state.clear()


@dp.message(F.text == "📁 My Projects")
@safe_handler
async def my_projects(message: types.Message, state: FSMContext):
    if not RUNNING_PROCESSES:
        await message.answer(
            "ℹ️ No active projects currently running.",
            reply_markup=get_main_keyboard(),
        )
        return

    text = "📁 **Active Projects:**\n\n"
    buttons = []
    for pid, info in RUNNING_PROCESSES.items():
        rem = info["end_time"] - datetime.now()
        mins = max(0, int(rem.total_seconds() // 60))
        cost = info.get("cost", 0.0)
        stats = get_process_stats(pid)
        text += (
            f"🔹 **PID** `{pid}` | `{info['file_name']}`\n"
            f"   ⏱ `{mins}m` left · 💰 `${cost:.3f}` · "
            f"CPU `{stats['cpu']:.0f}%` · RAM `{stats['ram'] // 1024**2} MB`\n"
        )
        buttons.append([kbtn(f"Manage PID {pid}", "primary")])

    buttons.append([kbtn("❌ Cancel", "danger")])
    await state.set_state(ProjectManageState.waiting_for_project_selection)
    await message.answer(
        text,
        reply_markup=ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True),
    )


@dp.message(ProjectManageState.waiting_for_project_selection, F.text.startswith("Manage PID "))
@safe_handler
async def select_project(message: types.Message, state: FSMContext):
    try:
        pid = int(message.text.replace("Manage PID ", ""))
    except ValueError:
        await message.answer("❌ Invalid ID.")
        return

    if pid not in RUNNING_PROCESSES:
        await message.answer("❌ Project not found.")
        await state.clear()
        return

    await state.update_data(selected_pid=pid)
    await state.set_state(ProjectManageState.waiting_for_action)

    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [kbtn("🛑 Stop & Delete", "danger")],
            [kbtn("➕ Extend Time", "success")],
            [kbtn("❌ Cancel", "primary")],
        ],
        resize_keyboard=True,
    )
    await message.answer(f"⚙️ Action for PID `{pid}`:", reply_markup=keyboard)


@dp.message(ProjectManageState.waiting_for_action, F.text == "🛑 Stop & Delete")
@safe_handler
async def stop_project_action(message: types.Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("selected_pid")
    if pid in RUNNING_PROCESSES:
        p_info = RUNNING_PROCESSES[pid]
        try:
            p_info["task"].cancel()
        except Exception:
            pass
        try:
            p_info["process"].terminate()
            await asyncio.wait_for(p_info["process"].wait(), timeout=5)
        except Exception:
            try:
                p_info["process"].kill()
            except Exception:
                pass
        shutil.rmtree(p_info["work_dir"], ignore_errors=True)
        del RUNNING_PROCESSES[pid]
        save_db()
        await message.answer(
            f"🛑 Project PID `{pid}` stopped and deleted.",
            reply_markup=get_main_keyboard(),
        )
    else:
        await message.answer("Project already gone.", reply_markup=get_main_keyboard())
    await state.clear()


@dp.message(ProjectManageState.waiting_for_action, F.text == "➕ Extend Time")
@safe_handler
async def extend_time_prompt(message: types.Message, state: FSMContext):
    await state.set_state(ProjectManageState.waiting_for_extend_time)
    await message.answer(
        "Send number of extra hours:",
        reply_markup=get_cancel_keyboard(),
    )


@dp.message(ProjectManageState.waiting_for_extend_time)
@safe_handler
async def extend_time_action(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        await message.answer("❌ Enter a valid number.")
        return

    extra_hours = int(message.text.strip())
    data = await state.get_data()
    pid = data.get("selected_pid")

    if pid in RUNNING_PROCESSES:
        p_info = RUNNING_PROCESSES[pid]
        p_info["end_time"] += timedelta(hours=extra_hours)
        try:
            p_info["task"].cancel()
        except Exception:
            pass
        rem_seconds = max(60, (p_info["end_time"] - datetime.now()).total_seconds())
        p_info["task"] = asyncio.create_task(
            monitor_and_auto_stop(
                pid, rem_seconds, p_info["file_name"], p_info["work_dir"]
            )
        )
        save_db()
        await message.answer(
            f"✅ Extended! New expiry: `{p_info['end_time'].strftime('%Y-%m-%d %H:%M:%S')}`",
            reply_markup=get_main_keyboard(),
        )
    await state.clear()


@dp.message()
@safe_handler
async def fallback_handler(message: types.Message, state: FSMContext):
    await message.answer(
        "🤔 I didn't recognize that. Tap /start or use the menu buttons.",
        reply_markup=get_main_keyboard(),
    )


# ----------------------------------------------------
# WEB APP (Mini App) + API
# ----------------------------------------------------
async def api_status(request: web.Request) -> web.Response:
    geo = await fetch_public_ip_info()
    host = collect_host_stats()
    host.update(geo)

    projects = []
    for pid, info in list(RUNNING_PROCESSES.items()):
        stats = get_process_stats(pid)
        remaining = max(0, (info["end_time"] - datetime.now()).total_seconds())
        traffic = stats["traffic"]
        projects.append(
            {
                "pid": pid,
                "file_name": info["file_name"],
                "cpu": stats["cpu"],
                "ram": stats["ram"],
                "traffic": traffic,
                "cost": round(info.get("cost", 0.0), 4),
                "remaining_sec": int(remaining),
                "started_at": info.get("start_time", datetime.now()).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                if isinstance(info.get("start_time"), datetime)
                else str(info.get("start_time", "—")),
                "expires_at": info["end_time"].strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    return web.json_response(
        {
            "ok": True,
            "balance": round(BALANCE, 4),
            "host": host,
            "projects": projects,
            "ts": int(time.time()),
        }
    )


async def api_stop_project(request: web.Request) -> web.Response:
    try:
        pid = int(request.match_info["pid"])
    except Exception:
        return web.json_response({"ok": False, "error": "bad pid"}, status=400)

    if pid not in RUNNING_PROCESSES:
        return web.json_response({"ok": False, "error": "not found"}, status=404)

    p_info = RUNNING_PROCESSES[pid]
    try:
        p_info["task"].cancel()
    except Exception:
        pass
    try:
        p_info["process"].terminate()
        await asyncio.wait_for(p_info["process"].wait(), timeout=5)
    except Exception:
        try:
            p_info["process"].kill()
        except Exception:
            pass
    shutil.rmtree(p_info["work_dir"], ignore_errors=True)
    del RUNNING_PROCESSES[pid]
    save_db()
    return web.json_response({"ok": True})


async def api_extend_project(request: web.Request) -> web.Response:
    try:
        pid = int(request.match_info["pid"])
    except Exception:
        return web.json_response({"ok": False, "error": "bad pid"}, status=400)

    try:
        body = await request.json()
        hours = int(body.get("hours", 1))
    except Exception:
        hours = 1

    if pid not in RUNNING_PROCESSES:
        return web.json_response({"ok": False, "error": "not found"}, status=404)

    p_info = RUNNING_PROCESSES[pid]
    p_info["end_time"] += timedelta(hours=hours)
    try:
        p_info["task"].cancel()
    except Exception:
        pass
    rem = max(60, (p_info["end_time"] - datetime.now()).total_seconds())
    p_info["task"] = asyncio.create_task(
        monitor_and_auto_stop(pid, rem, p_info["file_name"], p_info["work_dir"])
    )
    save_db()
    return web.json_response({"ok": True, "expires_at": p_info["end_time"].isoformat()})


async def index_handler(request: web.Request) -> web.FileResponse:
    path = Path(__file__).parent / "webapp" / "index.html"
    return web.FileResponse(path)


async def static_handler(request: web.Request) -> web.FileResponse:
    name = request.match_info["name"]
    if ".." in name or name.startswith("/"):
        raise web.HTTPNotFound()
    path = Path(__file__).parent / "webapp" / name
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


def create_web_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/{name:.*\\.(css|js|png|svg|ico)}", static_handler)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/project/{pid}/stop", api_stop_project)
    app.router.add_post("/api/project/{pid}/extend", api_extend_project)
    return app


async def start_web_server():
    global WEBAPP_URL
    port = int(os.getenv("PORT", "8080"))
    app = create_web_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Web server started on port %s", port)

    domain = (
        os.getenv("RAILWAY_PUBLIC_DOMAIN")
        or os.getenv("RAILWAY_STATIC_URL")
        or os.getenv("WEBAPP_URL")
        or ""
    )
    if domain:
        if not domain.startswith("http"):
            domain = "https://" + domain
        WEBAPP_URL = domain.rstrip("/")
    else:
        WEBAPP_URL = f"http://0.0.0.0:{port}"

    logger.info("Mini App URL candidate: %s", WEBAPP_URL)

    if WEBAPP_URL and WEBAPP_URL.startswith("https://"):
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="🚀 Dashboard",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            )
            logger.info("Menu button set to Mini App")
        except Exception as e:
            logger.warning("Could not set menu button: %s", e)


# ----------------------------------------------------
# MAIN
# ----------------------------------------------------
async def main():
    cleanup_stale_state()
    logger.info("Runner bot starting…")

    try:
        await start_web_server()
    except Exception:
        logger.exception("Web server failed to start – continuing with bot only")

    try:
        me = await bot.get_me()
        logger.info("Authenticated as @%s (id=%s)", me.username, me.id)
    except Exception:
        logger.critical("Could not authenticate with Telegram – check BOT_TOKEN")
        return

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception:
        logger.exception("delete_webhook failed")

    try:
        msg = (
            f"✅ **Personal Runner online**\n"
            f"Balance: `${BALANCE:.2f}`\n"
        )
        if WEBAPP_URL and WEBAPP_URL.startswith("https"):
            msg += f"Mini App: {WEBAPP_URL}"
        await bot.send_message(ADMIN_ID, msg)
    except Exception:
        pass

    while True:
        try:
            await dp.start_polling(bot)
            break
        except Exception:
            logger.exception("Polling crashed – restarting in 5 s")
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
