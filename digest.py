"""Собирает новостную сводку по промпту из prompt.md и отправляет её в Telegram.

Какой CLI-агент (харнес: opencode, zcode, capy и др.) и какую модель запускать —
задано в settings.json. API-ключи харнесов — в .env, они пробрасываются
в окружение процесса харнеса.
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROMPT_FILE = ROOT / "prompt.md"
ENV_FILE = ROOT / ".env"
SETTINGS_FILE = ROOT / "settings.json"
LOG_FILE = ROOT / "digest.log"
OUT_FILE = ROOT / "last_digest.txt"

MAX_MESSAGE_LEN = 4000
NEWS_PER_MESSAGE = 5
MIN_NEWS = 20

# Промпт передаём файлом из папки проекта: файл вне папки (например, в Temp)
# заставил бы opencode запрашивать доступ к внешней папке и зависнуть в headless-режиме.
PROMPT_TMP = ROOT / ".digest-prompt.tmp.txt"

DEFAULT_HARNESS = "opencode"
DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
DEFAULT_TIMEOUT = 540
# Общий бюджет попыток: задачи Планировщика убиваются через 20 минут.
TIMEOUT_BUDGET_SECONDS = 1080

# Задание для агента: сам промпт лежит в прикреплённом файле, поэтому через
# аргумент командной строки передаём только короткое указание (в аргументе
# нельзя тащить переводы строк).
TASK_MESSAGE = (
    "Инструкция — в прикреплённом файле. Выполни её целиком и верни "
    "только итоговый список новостей в указанном там формате. "
    "Ничего не добавляй до списка и после него."
)


def log(text: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_env() -> dict[str, str]:
    """Переменные окружения процесса плюс значения из .env (если файл есть).

    На GitHub Actions секреты приходят как переменные окружения, а файла .env нет.
    Локально .env дополняет и перекрывает окружение.
    """
    data: dict[str, str] = dict(os.environ)
    if not ENV_FILE.exists():
        return data
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            data[key.strip()] = value
    return data


def load_settings() -> dict:
    """Читает settings.json; если файла нет — дефолтный харнес и модель."""
    defaults: dict = {
        "harness": DEFAULT_HARNESS,
        "timeout_seconds": DEFAULT_TIMEOUT,
        "harnesses": {
            DEFAULT_HARNESS: {
                "command": DEFAULT_HARNESS,
                "model": DEFAULT_MODEL,
                "args": [],
            }
        },
    }
    if not SETTINGS_FILE.exists():
        return defaults
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Не удалось прочитать settings.json: {error}") from error
    if not isinstance(data, dict):
        raise RuntimeError("settings.json должен быть объектом JSON.")
    return {**defaults, **data}


NPM_DIR = Path.home() / "AppData/Roaming/npm"


def find_cli(name: str) -> str:
    path = shutil.which(name)
    if path:
        return path
    # npm-шимы на Windows лежат вне PATH у некоторых пользователей
    if os.name == "nt":
        for candidate in (NPM_DIR / f"{name}.cmd", NPM_DIR / f"{name}.exe"):
            if candidate.exists():
                return str(candidate)
    raise RuntimeError(f"Не найден CLI «{name}». Установи его или поправь settings.json.")


def resolve_launch(command: str) -> list[str]:
    """Разворачивает npm-шим .cmd в настоящий запуск: реальный exe или node + js-скрипт.

    Запуск через cmd.exe портит аргументы (кавычки переживают лишний разбор
    в шиме), а убийство cmd.exe по таймауту не убивает потомка. Поэтому шим
    разворачиваем, и только если не получилось — остаётся cmd-обёртка.
    """
    cli = Path(find_cli(command))
    if os.name != "nt" or cli.suffix.lower() != ".cmd":
        return [str(cli)]
    # рядом с шимом: node_modules/<пакет>/bin/<имя>.exe и node_modules/<скоуп>/<пакет>/bin/<имя>.exe
    node_modules = cli.parent / "node_modules"
    for pattern in (f"*/bin/{command}.exe", f"*/*/bin/{command}.exe"):
        for exe in node_modules.glob(pattern):
            return [str(exe)]
    # в шиме прописан node-скрипт: "%dp0%\node_modules\<пакет>\bin\<имя>.js" (так устроен zcode)
    try:
        text = cli.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    match = re.search(r"node_modules\\[^\"\s]+\.js", text)
    if match:
        script = cli.parent / match.group(0)
        node = shutil.which("node")
        if script.exists() and node:
            return [node, str(script)]
    # развернуть не удалось — запускаем шим через cmd.exe
    return [str(cli)]


def run_cli(command: str, args: list[str], stdin_text: str | None, cwd: Path, timeout: int) -> str:
    """Запускает CLI и возвращает stdout; ненулевой код — RuntimeError с хвостом stderr."""
    launch = resolve_launch(command)
    if len(launch) == 1 and launch[0].lower().endswith(".cmd"):
        final_args = ["cmd.exe", "/d", "/c", subprocess.list2cmdline([launch[0], *args])]
    else:
        final_args = [*launch, *args]
    env = os.environ.copy()
    for key, value in load_env().items():
        # ключи Telegram харнесу не нужны, пустые значения не перекрываем
        if value and not key.startswith("TELEGRAM_"):
            env[key] = value
    try:
        result = subprocess.run(
            final_args,
            input=stdin_text if stdin_text is not None else "",
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{command} не уложился в {timeout} с.") from error
    if result.returncode != 0:
        raise RuntimeError(
            f"{command} завершился с ошибкой {result.returncode}: "
            f"{(result.stderr or result.stdout)[-1500:]}"
        )
    return result.stdout.strip()


def write_prompt_file(prompt: str) -> Path:
    PROMPT_TMP.write_text(prompt, encoding="utf-8")
    return PROMPT_TMP


def ask_opencode(prompt: str, cfg: dict, timeout: int) -> str:
    prompt_path = write_prompt_file(prompt)
    try:
        args = ["run", *cfg.get("args", [])]
        # В CI нужен отдельный сервер, иначе он не видит ключи из окружения.
        if os.environ.get("GITHUB_ACTIONS") == "true" and "--standalone" not in args:
            args.append("--standalone")
        model = str(cfg.get("model", "")).strip()
        if model:
            args += ["--model", model]
        args += ["--file", str(prompt_path), TASK_MESSAGE]
        # cwd — папка проекта сводки: здесь лежат opencode.json и сам промпт-файл
        return run_cli(str(cfg.get("command", "opencode")), args, None, ROOT, timeout)
    finally:
        PROMPT_TMP.unlink(missing_ok=True)


def ask_zcode(prompt: str, cfg: dict, timeout: int) -> str:
    prompt_path = write_prompt_file(prompt)
    try:
        args = [*cfg.get("args", [])]
        model = str(cfg.get("model", "")).strip()
        if model:
            args += ["--model", model]
        args += ["--attach", str(prompt_path), "--prompt", TASK_MESSAGE]
        return run_cli(str(cfg.get("command", "zcode")), args, None, ROOT, timeout)
    finally:
        PROMPT_TMP.unlink(missing_ok=True)


def ask_generic(prompt: str, cfg: dict, timeout: int) -> str:
    """Универсальный запуск для прочих харнесов (capy и др.): промпт через stdin."""
    command = str(cfg.get("command", "")).strip()
    if not command:
        raise RuntimeError("В settings.json у харнеса не задан command.")
    args = [*cfg.get("args", [])]
    model = str(cfg.get("model", "")).strip()
    if model:
        args += ["--model", model]
    return run_cli(command, args, prompt, ROOT, timeout)


RUNNERS = {"opencode": ask_opencode, "zcode": ask_zcode}


def get_timeout(settings: dict) -> int:
    try:
        return int(settings.get("timeout_seconds", DEFAULT_TIMEOUT))
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"Неверный timeout_seconds в settings.json: {error}") from error


def ask_harness(prompt: str, settings: dict) -> str:
    name = str(settings.get("harness", DEFAULT_HARNESS)).strip() or DEFAULT_HARNESS
    cfg = settings.get("harnesses", {}).get(name)
    if cfg is None:
        raise RuntimeError(f"В settings.json нет секции харнеса «{name}».")
    runner = RUNNERS.get(name, ask_generic)
    return runner(prompt, cfg, get_timeout(settings))


def is_item(line: str) -> bool:
    return bool(re.match(r"^\d{1,2}\.\s", line))


def is_heading(line: str) -> bool:
    if line.startswith(("(", "[", "```", "---", "***")):
        return False
    if line.endswith((".", "!", "?", ")", "»")):
        return False
    return len(line) <= 40


# Названия разделов из prompt.md: строки с точками внутри («Сбои и поломки. Уязвимости…»)
# не проходят общую эвристику is_heading, поэтому сверяемся с известным списком.
SECTION_TITLES: list[str] = []


def load_section_titles() -> None:
    titles: list[str] = []
    try:
        text = PROMPT_FILE.read_text(encoding="utf-8")
    except OSError:
        SECTION_TITLES[:] = []
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("- "):
            continue
        title = line[2:].split(" — ")[0].strip().rstrip(":")
        if title:
            titles.append(title.rstrip("."))
    SECTION_TITLES[:] = titles


def _title_key(title: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", "", title.lower())


def canonical_section_title(line: str) -> str | None:
    """Возвращает название раздела из prompt.md, если строка на него похожа."""
    if not SECTION_TITLES:
        return None
    key = _title_key(line.rstrip(":").rstrip(".").strip())
    if not key:
        return None
    for title in SECTION_TITLES:
        if key == _title_key(title):
            return title
    return None


def matches_section_title(line: str) -> bool:
    return canonical_section_title(line) is not None


def parse_sections(text: str) -> list[tuple[str, list[str]]]:
    """Возвращает разделы: [(название, [новости])]. Если разделов нет — один без названия."""
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_items: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        clean = line.strip("#*_ >").strip()
        if is_item(clean):
            numbered = re.sub(r"^(\d{1,2})[.)]\s*", r"\1. ", clean)
            current_items.append(numbered)
            continue
        if matches_section_title(clean):
            if current_items:
                sections.append((current_title or "", current_items))
                current_items = []
            if current_items:
                sections.append((current_title or "", current_items))
                current_items = []
            current_title = canonical_section_title(clean) or clean.rstrip(":")
            continue
        # строка без номера: либо продолжение новости, либо название раздела
        if current_items and (not is_heading(clean) or len(clean) > 40):
            current_items[-1] += " " + clean
            continue
        if current_items:
            sections.append((current_title or "", current_items))
            current_items = []
        current_title = clean.rstrip(":")
    if current_items:
        sections.append((current_title or "", current_items))
    return sections


def parse_items(text: str) -> list[list[str]]:
    items: list[list[str]] = []
    for _, section_items in parse_sections(text):
        items.extend([[item] for item in section_items])
    return items


def group_digest(text: str, per_message: int = NEWS_PER_MESSAGE) -> list[str]:
    """Запасной вариант: режет сплошной список новостей на сообщения по per_message штук."""
    items = parse_items(text)
    if not items:
        return split_message(text)
    messages = []
    for start in range(0, len(items), per_message):
        messages.append(
            "\n\n".join(" ".join(item) for item in items[start:start + per_message])
        )
    return messages


def fit_item(item: str, limit: int = 200) -> str:
    """Укладывает новость в limit знаков, сохраняя точную ссылку на новость:
    укорачивается только текст, ссылка до домена не обрезается."""
    if len(item) <= limit:
        return item
    match = re.search(r"\((https?://[^)\s]+)\)", item)
    if match is None:
        return item[: limit - 1].rstrip() + "…"
    link = match.group(0)
    text = " ".join((item[: match.start()] + item[match.end():]).split())
    # даже длинную ссылку не укорачиваем: точный адрес новости важнее лимита в 200 знаков
    allowed = limit - len(link) - 1
    if len(text) > allowed:
        if allowed < 30:
            return f"{text} {link}"
        text = text[: allowed - 1].rstrip(" ,;:.") + "…"
    return f"{text} {link}"


def build_messages(text: str) -> list[str]:
    """Одно сообщение на раздел: название раздела жирным шрифтом и его новости (HTML)."""
    sections = parse_sections(text)
    messages = []
    for title, items in sections:
        body = "\n\n".join(html.escape(fit_item(item)) for item in items)
        chunk = f"<b>{html.escape(title)}</b>\n\n{body}" if title else body
        messages.extend(split_message(chunk))
    return messages or [html.escape(t) for t in split_message(text)]


def split_message(text: str, limit: int = MAX_MESSAGE_LEN) -> list[str]:
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


def send_one(token: str, chat_id: str, text: str, parse_mode: str | None = None) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data: dict[str, object] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        data["parse_mode"] = parse_mode
    payload = json.dumps(data).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        raise RuntimeError(f"Telegram вернул {error.code}: {detail}") from error
    if not body.get("ok"):
        raise RuntimeError(f"Telegram отказал: {body}")


def send_digest(token: str, chat_id: str, text: str, now: datetime) -> None:
    # Первое сообщение — только дата и время, жирным шрифтом.
    stamp = f"<b>{html.escape(f'{now:%d.%m.%Y, %H:%M}')}</b>"
    send_one(token, chat_id, stamp, parse_mode="HTML")
    sections = parse_sections(text)
    if sections and any(title for title, _ in sections):
        for chunk in build_messages(text):
            send_one(token, chat_id, chunk, parse_mode="HTML")
    else:
        for chunk in group_digest(text):
            send_one(token, chat_id, chunk)


def main() -> int:
    no_send = "--no-send" in sys.argv[1:]
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        if not no_send:
            log("ОШИБКА: в .env не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID.")
            return 1
    if not PROMPT_FILE.exists():
        log("ОШИБКА: нет файла prompt.md.")
        return 1
    settings = load_settings()
    harness_name = str(settings.get("harness", DEFAULT_HARNESS))
    load_section_titles()

    now = datetime.now()
    prompt = (
        PROMPT_FILE.read_text(encoding="utf-8").strip()
        + f"\n\nСейчас: {now:%d.%m.%Y %H:%M} (местное время). "
        + "Учитывай эту дату при поиске новостей."
    )
    log(f"Запуск анализа новостей (харнес: {harness_name})...")
    try:
        answer = ""
        best_count = -1
        timeout = get_timeout(settings)
        started = time.monotonic()
        for attempt in range(1, 3):
            try:
                candidate = ask_harness(prompt, settings)
            except Exception as error:  # noqa: BLE001
                if not answer:
                    raise
                log(f"Попытка {attempt} не удалась: {error}. Оставляю прошлый ответ.")
                break
            sections = parse_sections(candidate)
            count = len(parse_items(candidate))
            titles = ", ".join(t for t, _ in sections)
            log(f"Попытка {attempt}: новостей — {count}; разделы: {titles}.")
            if count > best_count:
                best_count = count
                answer = candidate
            if count >= MIN_NEWS:
                break
            elapsed = time.monotonic() - started
            if elapsed + timeout > TIMEOUT_BUDGET_SECONDS:
                log(
                    f"Попытка {attempt + 1} пропущена: прошло {elapsed:.0f} с, "
                    f"на следующую нужно до {timeout} с, а бюджет {TIMEOUT_BUDGET_SECONDS} с."
                )
                break
            prompt += (
                f"\n\nВ прошлом ответе было только {count} новостей. "
                "Нужно 20–48 новостей: по 3–6 в каждом из восьми разделов. "
                "Сделай ещё несколько запросов и дополни разделы. "
                "Если свежих новостей не хватает — возьми новости за последние 72 часа "
                "с пометкой (72ч). Не отказывайся и не пиши пояснений. "
                "Верни весь список заново в нужном формате."
            )
        OUT_FILE.write_text(answer, encoding="utf-8")
        log(f"Ответ готов, символов: {len(answer)}.")
        if no_send:
            log("Отправка пропущена (--no-send).")
            return 0
        log("Отправка в Telegram...")
        send_digest(token, chat_id, answer, now)
        log("Сводка отправлена.")
    except Exception as error:  # noqa: BLE001
        log(f"ОШИБКА: {error}")
        if no_send:
            return 1
        try:
            send_one(token, chat_id, f"Не удалось сделать новостную сводку: {error}")
        except Exception:  # noqa: BLE001
            pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
