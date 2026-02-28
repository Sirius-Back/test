#!/usr/bin/env python3

import argparse
import dns.resolver
import re
import smtplib
import socket
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


# ── Константы ────────────────────────────────────────────────────────────────

SMTP_TIMEOUT = 10          # секунды на подключение/ответ SMTP-сервера
SENDER_EMAIL = "verify@gmail.com"  # адрес отправителя для RCPT TO проверки
DNS_LIFETIME = 10          # таймаут DNS-запроса


# ── Модель результата ────────────────────────────────────────────────────────

class DomainStatus(Enum):
    VALID = "домен валиден"
    NOT_FOUND = "домен отсутствует"
    NO_MX = "MX-записи отсутствуют или некорректны"


class MailboxStatus(Enum):
    EXISTS = "почтовый ящик существует (SMTP подтвердил)"
    REJECTED = "почтовый ящик отклонён сервером"
    CATCH_ALL = "сервер принимает все адреса (catch-all)"
    UNKNOWN = "невозможно определить (сервер не отвечает / greylist)"
    SKIPPED = "SMTP-проверка пропущена (нет MX)"


@dataclass
class VerificationResult:
    email: str
    domain_status: DomainStatus
    mailbox_status: MailboxStatus = MailboxStatus.SKIPPED
    mx_records: list[str] = field(default_factory=list)
    smtp_banner: Optional[str] = None
    error_detail: Optional[str] = None


# ── Валидация формата ────────────────────────────────────────────────────────

EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)


def is_valid_format(email: str) -> bool:
    """Базовая проверка формата email по RFC 5321 (упрощённая)."""
    return bool(EMAIL_RE.match(email))


# ── DNS/MX ───────────────────────────────────────────────────────────────────

def get_mx_records(domain: str) -> tuple[DomainStatus, list[str]]:
    """
    Запрашиваем MX-записи домена.
    Возвращаем (статус_домена, [список_MX_хостов_по_приоритету]).
    """
    try:
        # Сначала проверим, что домен вообще существует (SOA / A / AAAA)
        answers = dns.resolver.resolve(domain, "MX", lifetime=DNS_LIFETIME)
        # Сортируем по приоритету (меньше = лучше)
        mx_hosts = sorted(
            [(r.preference, str(r.exchange).rstrip(".")) for r in answers],
            key=lambda x: x[0],
        )
        hosts = [host for _, host in mx_hosts]
        if not hosts:
            return DomainStatus.NO_MX, []
        return DomainStatus.VALID, hosts

    except dns.resolver.NoAnswer:
        # Домен есть, но MX-записей нет — пробуем fallback на A-запись
        return _fallback_a_record(domain)

    except dns.resolver.NXDOMAIN:
        # Домен не существует в DNS
        return DomainStatus.NOT_FOUND, []

    except dns.resolver.NoNameservers:
        return DomainStatus.NO_MX, []

    except dns.exception.Timeout:
        return DomainStatus.NO_MX, []

    except Exception as e:
        return DomainStatus.NO_MX, []


def _fallback_a_record(domain: str) -> tuple[DomainStatus, list[str]]:
    """
    По RFC 5321, если MX нет — можно попробовать A-запись самого домена.
    """
    try:
        dns.resolver.resolve(domain, "A", lifetime=DNS_LIFETIME)
        return DomainStatus.VALID, [domain]
    except Exception:
        return DomainStatus.NO_MX, []


# ── SMTP Handshake ───────────────────────────────────────────────────────────

def smtp_check(email: str, mx_hosts: list[str]) -> tuple[MailboxStatus, Optional[str], Optional[str]]:
    """
    Выполняем SMTP Handshake с первым доступным MX-сервером:
      EHLO → MAIL FROM → RCPT TO → анализируем код ответа → QUIT

    Возвращаем (статус_ящика, banner, error_detail).
    """
    for mx_host in mx_hosts:
        try:
            # Подключаемся к SMTP-серверу на порт 25
            smtp = smtplib.SMTP(timeout=SMTP_TIMEOUT)
            smtp.connect(mx_host, 25)
            banner = smtp.ehlo_resp.decode(errors="replace") if smtp.ehlo_resp else ""

            # Представляемся
            code, _ = smtp.ehlo(socket.getfqdn())
            if code >= 400:
                smtp.quit()
                continue

            # MAIL FROM — фиктивный отправитель
            code, _ = smtp.mail(SENDER_EMAIL)
            if code >= 400:
                smtp.quit()
                continue

            # RCPT TO — проверяемый адрес. Именно здесь сервер говорит,
            # существует ли ящик (250) или нет (550 и подобные)
            code, message = smtp.rcpt(email)
            smtp.quit()

            if code == 250:
                return MailboxStatus.EXISTS, banner, None
            elif code == 550:
                detail = message.decode(errors="replace")
                return MailboxStatus.REJECTED, banner, detail
            else:
                detail = f"RCPT TO code={code}: {message.decode(errors='replace')}"
                return MailboxStatus.UNKNOWN, banner, detail

        except smtplib.SMTPServerDisconnected:
            continue
        except smtplib.SMTPConnectError:
            continue
        except socket.timeout:
            continue
        except OSError:
            continue

    return MailboxStatus.UNKNOWN, None, "Не удалось подключиться ни к одному MX-серверу"


# ── Основная проверка ────────────────────────────────────────────────────────

def verify_email(email: str) -> VerificationResult:
    """Полная проверка одного email-адреса."""
    email = email.strip().lower()

    # Формат
    if not is_valid_format(email):
        return VerificationResult(
            email=email,
            domain_status=DomainStatus.NOT_FOUND,
            error_detail="Некорректный формат email",
        )

    domain = email.split("@")[1]

    # MX-записи
    domain_status, mx_hosts = get_mx_records(domain)

    result = VerificationResult(
        email=email,
        domain_status=domain_status,
        mx_records=mx_hosts,
    )

    # SMTP Handshake (только если домен валиден и есть MX)
    if domain_status == DomainStatus.VALID and mx_hosts:
        mailbox_status, banner, error = smtp_check(email, mx_hosts)
        result.mailbox_status = mailbox_status
        result.smtp_banner = banner
        result.error_detail = error
    else:
        result.mailbox_status = MailboxStatus.SKIPPED

    return result


# ── Красивый вывод ───────────────────────────────────────────────────────────

def print_result(r: VerificationResult) -> None:
    """Форматированный вывод результата проверки."""
    print(f"\n{'─' * 60}")
    print(f"  Email:    {r.email}")
    print(f"  Домен:    {r.domain_status.value}")
    if r.mx_records:
        print(f"  MX:       {', '.join(r.mx_records)}")
    print(f"  Ящик:     {r.mailbox_status.value}")
    if r.error_detail:
        print(f"  Детали:   {r.error_detail}")
    print(f"{'─' * 60}")


# ── CLI ──────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Проверка email-адресов: MX-записи + SMTP Handshake"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "file",
        nargs="?",
        help="Путь к .txt файлу (один email на строку)",
    )
    group.add_argument(
        "--emails", "-e",
        nargs="+",
        help="Email-адреса через пробел",
    )
    group.add_argument(
        "--stdin",
        action="store_true",
        help="Читать email-адреса из stdin",
    )
    return parser.parse_args()


def load_emails(args: argparse.Namespace) -> list[str]:
    """Загрузка email-адресов из выбранного источника."""
    if args.emails:
        return args.emails
    if args.stdin:
        return [line.strip() for line in sys.stdin if line.strip()]
    # Чтение из файла
    with open(args.file, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]


def main():
    args = parse_args()
    emails = load_emails(args)

    if not emails:
        print("Список email пуст. Нечего проверять.")
        sys.exit(1)

    print(f"\n Проверяю {len(emails)} адрес(ов)...\n")

    for email in emails:
        result = verify_email(email)
        print_result(result)


if __name__ == "__main__":
    main()
