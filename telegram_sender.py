#!/usr/bin/env python3

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional
import requests


# ── Константы ────────────────────────────────────────────────────────────────

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}"
MAX_MESSAGE_LENGTH = 4096  # Лимит Telegram на одно сообщение
RETRY_ATTEMPTS = 3         # Кол-во повторных попыток при ошибке сети
RETRY_DELAY = 2            # Секунды между попытками


# ── Telegram Client ──────────────────────────────────────────────────────────

class TelegramSender:
    """
    Обёртка над Telegram Bot API для отправки текстовых сообщений.
    """

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.base_url = TELEGRAM_API_BASE.format(token=token)

    def _request(self, method: str, payload: dict) -> dict:
        """
        Выполняет POST-запрос к Telegram API с retry-логикой.
        """
        url = f"{self.base_url}/{method}"

        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                response = requests.post(url, json=payload, timeout=30)
                data = response.json()

                if data.get("ok"):
                    return data

                # Обработка rate-limit (429)
                if response.status_code == 429:
                    retry_after = data.get("parameters", {}).get("retry_after", 5)
                    print(f"  ⏳ Rate limit. Жду {retry_after}с...")
                    time.sleep(retry_after)
                    continue

                # Другие ошибки API
                error_desc = data.get("description", "Unknown error")
                raise RuntimeError(
                    f"Telegram API error ({response.status_code}): {error_desc}"
                )

            except requests.exceptions.ConnectionError:
                if attempt < RETRY_ATTEMPTS:
                    print(f"  Ошибка сети (попытка {attempt}/{RETRY_ATTEMPTS}). Повтор...")
                    time.sleep(RETRY_DELAY)
                else:
                    raise

        raise RuntimeError("Все попытки отправки исчерпаны")

    def send_message(
        self,
        text: str,
        parse_mode: Optional[str] = None,
        disable_preview: bool = True,
    ) -> dict:
        """
        Отправляет одно текстовое сообщение.
        parse_mode: "HTML", "Markdown", "MarkdownV2" или None (plain text).
        """
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode

        return self._request("sendMessage", payload)

    def send_long_text(
        self,
        text: str,
        parse_mode: Optional[str] = None,
        chunk_delay: float = 0.5,
    ) -> list[dict]:
        """
        Разбивает длинный текст на части по MAX_MESSAGE_LENGTH
        и отправляет последовательно. Разбиение по строкам,
        чтобы не резать слова/предложения.
        """
        chunks = self._split_text(text, MAX_MESSAGE_LENGTH)
        results = []

        for i, chunk in enumerate(chunks, 1):
            if len(chunks) > 1:
                print(f"  Отправляю часть {i}/{len(chunks)}...")
            result = self.send_message(chunk, parse_mode=parse_mode)
            results.append(result)
            if i < len(chunks):
                time.sleep(chunk_delay)  # Пауза между частями

        return results

    @staticmethod
    def _split_text(text: str, max_len: int) -> list[str]:
        """
        Разбивает текст на куски ≤ max_len символов.
        Старается резать по переводу строки, а не посреди слова.
        """
        if len(text) <= max_len:
            return [text]

        chunks = []
        while text:
            if len(text) <= max_len:
                chunks.append(text)
                break

            # Ищем последний перевод строки в допустимом диапазоне
            split_pos = text.rfind("\n", 0, max_len)
            if split_pos == -1:
                # Нет переноса — ищем пробел
                split_pos = text.rfind(" ", 0, max_len)
            if split_pos == -1:
                # Крайний случай — режем жёстко
                split_pos = max_len

            chunks.append(text[:split_pos])
            text = text[split_pos:].lstrip("\n")

        return chunks

    def verify_bot(self) -> bool:
        """Проверяет, что токен бота валиден (getMe)."""
        try:
            data = self._request("getMe", {})
            bot_info = data.get("result", {})
            print(f"  Бот: @{bot_info.get('username', '???')}")
            return True
        except Exception as e:
            print(f"  Ошибка проверки бота: {e}")
            return False


# ── Загрузка конфигурации ────────────────────────────────────────────────────

def get_config(args: argparse.Namespace) -> tuple[str, str]:
    """
    Получает token и chat_id из аргументов CLI или переменных окружения.
    CLI-аргументы имеют приоритет.
    """
    token = args.token or os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = args.chat_id or os.environ.get("TELEGRAM_CHAT_ID")

    if not token:
        print("Ошибка: укажите токен бота через --token или TELEGRAM_BOT_TOKEN")
        sys.exit(1)
    if not chat_id:
        print("Ошибка: укажите chat_id через --chat-id или TELEGRAM_CHAT_ID")
        sys.exit(1)

    return token, chat_id


# ── CLI ──────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Отправка текста из .txt файла в Telegram-чат через бота"
    )
    parser.add_argument(
        "file",
        type=Path,
        help="Путь к .txt файлу с текстом для отправки",
    )
    parser.add_argument(
        "--token", "-t",
        help="Telegram Bot Token (или env: TELEGRAM_BOT_TOKEN)",
    )
    parser.add_argument(
        "--chat-id", "-c",
        help="Telegram Chat ID (или env: TELEGRAM_CHAT_ID)",
    )
    parser.add_argument(
        "--parse-mode", "-p",
        choices=["HTML", "Markdown", "MarkdownV2"],
        default=None,
        help="Режим форматирования сообщения (по умолчанию: plain text)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    # Проверяем файл
    if not args.file.exists():
        print(f"Файл не найден: {args.file}")
        sys.exit(1)

    if not args.file.suffix == ".txt":
        print(f"Предупреждение: файл не .txt ({args.file.suffix}), продолжаю...")

    # Читаем содержимое
    text = args.file.read_text(encoding="utf-8").strip()
    if not text:
        print("Файл пуст. Нечего отправлять.")
        sys.exit(1)

    print(f"  Файл: {args.file} ({len(text)} символов)")

    # Подключаемся к Telegram
    token, chat_id = get_config(args)
    sender = TelegramSender(token, chat_id)

    # Проверяем бота
    if not sender.verify_bot():
        sys.exit(1)

    # Отправляем
    print(f"  Отправляю в чат {chat_id}...")
    results = sender.send_long_text(text, parse_mode=args.parse_mode)

    print(f"\n  Готово! Отправлено сообщений: {len(results)}")


if __name__ == "__main__":
    main()
