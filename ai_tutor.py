"""Optional local AI tutor client for LM Studio Bionic's OpenAI-compatible API."""
import asyncio
import json
import os
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

SETTINGS_PATH = Path(os.getenv("AI_SETTINGS_FILE", "ai_settings.json"))
DEFAULTS = {
    "enabled": False,
    "base_url": "http://127.0.0.1:1234/v1",
    "model": "",
    "timeout_seconds": 90,
    "max_history": 12,
}
SYSTEM_PROMPT = (
    "You are a friendly English conversation tutor. Speak mainly in English at the "
    "learner's level. After each learner message, respond naturally, then briefly show "
    "a corrected version if there are mistakes and explain the most important mistake "
    "in Russian. Offer a more natural expression when useful. Adapt vocabulary and "
    "grammar complexity gradually. Do not invent or add entries to the learner's "
    "official vocabulary, phrase library, courses, or lessons. You may use examples "
    "inside this conversation only. Keep replies concise and encouraging."
)


def get_settings():
    settings = dict(DEFAULTS)
    try:
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            settings.update({key: saved[key] for key in DEFAULTS if key in saved})
    except (OSError, ValueError, TypeError):
        pass
    return settings


def save_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("Ожидается объект настроек")
    current = get_settings()
    enabled = raw.get("enabled", current["enabled"])
    if not isinstance(enabled, bool):
        raise ValueError("Параметр enabled должен быть логическим")
    base_url = str(raw.get("base_url", current["base_url"])).strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Укажите корректный URL локального API")
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Для локального режима разрешён только localhost / 127.0.0.1")
    if parsed.query or parsed.fragment:
        raise ValueError("URL API не должен содержать query или fragment")
    model = str(raw.get("model", current["model"])).strip()
    if len(model) > 200:
        raise ValueError("Название модели слишком длинное")
    try:
        timeout = int(raw.get("timeout_seconds", current["timeout_seconds"]))
    except (TypeError, ValueError):
        raise ValueError("Таймаут должен быть числом")
    if not 10 <= timeout <= 240:
        raise ValueError("Таймаут должен быть от 10 до 240 секунд")
    clean = {
        "enabled": enabled,
        "base_url": base_url,
        "model": model,
        "timeout_seconds": timeout,
        "max_history": DEFAULTS["max_history"],
    }
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="ai-settings-", suffix=".tmp", dir=str(SETTINGS_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(clean, stream, ensure_ascii=False, indent=2)
        os.replace(temp_name, SETTINGS_PATH)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return clean


def chat_sync(history):
    settings = get_settings()
    if not settings["enabled"]:
        raise RuntimeError("AI-собеседник отключён в веб-панели.")
    if not settings["model"]:
        raise RuntimeError("В веб-панели не указана модель Bionic.")
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history[-settings["max_history"]:])
    payload = json.dumps({
        "model": settings["model"],
        "messages": messages,
        "temperature": 0.7,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("BIONIC_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(
        settings["base_url"] + "/chat/completions",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=settings["timeout_seconds"]) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read(1000).decode("utf-8", errors="replace")
        raise RuntimeError(f"Bionic API вернул HTTP {exc.code}: {detail}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            "Не удалось подключиться к локальному Bionic API. Проверь, что Bionic запущен "
            "и Local Server включён."
        ) from exc
    try:
        answer = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Bionic вернул ответ в неизвестном формате")
    if not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("AI-модель вернула пустой ответ")
    return answer.strip()


async def chat(history):
    return await asyncio.to_thread(chat_sync, history)
