#!/usr/bin/env python3
"""
Maritime Job Agent — точка входа.

Последовательно вызывает все парсеры из parsers/, фильтрует результаты по
config.yaml, дедуплицирует по seen_vacancies.json и, если есть новые
подходящие вакансии, отправляет ОДИН email-дайджест через mailer.py.

Падение одного парсера НЕ останавливает остальные — каждый вызов обёрнут
в try/except с логированием (см. run_all_parsers()).
"""
from __future__ import annotations

import re
from datetime import date, datetime
import importlib
import json
import logging
import pkgutil
import sys
from pathlib import Path

import yaml

import parsers as parsers_pkg
from parsers.base import priority_label, Vacancy, evaluate_vessel, matches_any, parse_salary_usd, polite_sleep, position_matches, posted_days_ago, is_capesize
from mailer import send_digest, MailerConfigError
from telegram_notify import send_telegram, telegram_configured

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.yaml"
SEEN_PATH = ROOT_DIR / "seen_vacancies.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("maritime_job_agent")


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_seen() -> dict:
    if not SEEN_PATH.exists():
        return {}
    try:
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Не удалось прочитать %s (%s) — начинаем с чистого списка.", SEEN_PATH, exc)
        return {}


def save_seen(seen: dict) -> None:
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=2, sort_keys=True)


def discover_parser_modules():
    """Находит все модули в пакете parsers/, кроме служебных (base, __init__)."""
    modules = []
    for _, name, is_pkg in pkgutil.iter_modules(parsers_pkg.__path__):
        if is_pkg or name in ("base",):
            continue
        modules.append(name)
    return sorted(modules)


def run_all_parsers(config: dict) -> list[Vacancy]:
    """Вызывает fetch_vacancies() каждого источника. Ошибка одного источника
    логируется и не мешает остальным (двойная защита: try/except тут И
    внутри каждого парсера)."""
    all_vacancies: list[Vacancy] = []
    sources_cfg = config.get("sources", {})

    for module_name in discover_parser_modules():
        source_cfg = sources_cfg.get(module_name, {})
        if source_cfg.get("enabled", True) is False:
            logger.info("[%s] Источник отключён в config.yaml — пропускаем.", module_name)
            continue

        logger.info("[%s] Запускаю парсер...", module_name)
        try:
            module = importlib.import_module(f"parsers.{module_name}")
            vacancies = module.fetch_vacancies(config)
            if vacancies is None:
                vacancies = []
            logger.info("[%s] Получено вакансий: %d", module_name, len(vacancies))
            all_vacancies.extend(vacancies)
        except Exception:
            logger.exception(
                "[%s] Парсер упал с ошибкой — пропускаем источник, остальные продолжают работу.",
                module_name,
            )
        finally:
            polite_sleep(config)

    return all_vacancies


def joining_date(text):
    match = re.search(
        r"\b(?:joining(?: date)?|start date|contract start time|join date|дата посадки|посадка|valabilitate)"
        r"\s*[:·\-]?\s*(?:\d{1,2}(?:\s+[a-z]{3,9}(?:\s+\d{4})?)?\s*[-–—]\s*)?(\d{1,2}(?:[./-]\d{1,2}[./-]|\s+[a-z]{3,9}\s+)\d{4}|\d{4}-\d\d-\d\d)\b",
        text, re.I)
    if match:
        for fmt in ("%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
            try:
                return datetime.strptime(match[1], fmt).date()
            except ValueError:
                continue
    return None


def calendar_age(text):
    """Rynda displays e.g. 'Posted 30 Nov', including across New Year."""
    match = re.search(r"\bposted\s*:?\s*(\d{1,2})\s+([a-z]{3,9})(?:,?\s+(\d{4}))?\b", text, re.I)
    if not match:
        return None
    today = date.today()
    for year in ([int(match[3])] if match[3] else range(today.year, today.year - 5, -1)):
        try:
            published = datetime.strptime(f"{match[1]} {match[2][:3]} {year}", "%d %b %Y").date()
        except ValueError:
            continue
        if published <= today:
            return (today - published).days
    return None


def stale(text, filters):
    start = joining_date(text)
    if start:
        return start < date.today()
    age = calendar_age(text)
    if age is None:
        age = posted_days_ago(text)
    return age is not None and age > filters.get("max_age_days", 21)


def priority(v, filters):
    text = " ".join((v.vessel_type, v.raw_text, v.company, v.title))
    label = priority_label(text, filters)
    company = matches_any(text, filters.get("companies", []))
    return (not v.is_capesize, not bool(label and label != "Cape+"), not company)


def matches_filters(vacancy: Vacancy, config: dict) -> bool:
    filters = config.get("filters", {})
    haystack = " ".join([vacancy.title, vacancy.vessel_type, vacancy.raw_text])

    if not position_matches(haystack, filters):
        return False

    if stale(vacancy.raw_text, filters):
        return False  # старое объявление, вакансия скорее всего закрыта

    vessel_matched, vessel_class_unknown = evaluate_vessel(haystack, filters)
    if not vessel_matched:
        return False
    vacancy.vessel_class_unknown = vessel_class_unknown
    vacancy.is_capesize = is_capesize(haystack, filters)

    flags = filters.get("flags") or []
    if flags and not matches_any(haystack, flags):
        return False

    contract_lengths = filters.get("contract_lengths") or []
    if contract_lengths and not matches_any(haystack, contract_lengths):
        return False

    salary = vacancy.salary_usd_month
    if salary is None:
        salary = parse_salary_usd(haystack)
        vacancy.salary_usd_month = salary

    # Кейпсайз — приоритет: по зарплате не фильтруем
    if vacancy.is_capesize and filters.get("capesize_ignore_salary", True):
        return True

    min_salary = filters.get("min_salary_usd", 0)
    if salary is not None:
        return salary >= min_salary

    return bool(filters.get("include_unknown_salary", True))


def rejection_reason(vacancy: Vacancy, config: dict) -> str:
    """Человекочитаемая причина, почему вакансия прошла/не прошла фильтр
    (для логов — чтобы было видно реальные данные, а не только счётчик)."""
    filters = config.get("filters", {})
    haystack = " ".join([vacancy.title, vacancy.vessel_type, vacancy.raw_text])
    if stale(vacancy.raw_text, filters):
        return "НЕТ: прошла дата посадки или объявление устарело"
    vessel_ok, unknown = evaluate_vessel(haystack, filters)
    if not vessel_ok:
        return "НЕТ: судно не балкер подходящего размера (или DWT/GT < порога)"
    if is_capesize(haystack, filters) and filters.get("capesize_ignore_salary", True):
        return "ДА: КЕЙПСАЙЗ"
    salary = vacancy.salary_usd_month
    if salary is None:
        salary = parse_salary_usd(haystack)
    if salary is not None and salary < filters.get("min_salary_usd", 0):
        return f"НЕТ: зарплата {salary:.0f} < {filters.get('min_salary_usd')}"
    return "ДА" + (" (класс судна не указан)" if unknown else "")


def log_candidates(vacancies: list[Vacancy], config: dict) -> None:
    """Логирует каждую вакансию капитана/мастера с причиной решения фильтра."""
    filters = config.get("filters", {})
    candidates = [
        v for v in vacancies
        if position_matches(" ".join([v.title, v.raw_text]), filters)
    ]
    logger.info("--- Кандидаты по должности (%d шт.) ---", len(candidates))
    for v in candidates:
        logger.info(
            "  [%s] %s | %s | %s | текст: %s",
            v.source, rejection_reason(v, config), v.title[:60], v.url, v.raw_text[:200],
        )


def main() -> int:
    config = load_config()
    import parsers.base as _base
    _base.EUR_TO_USD = float(config.get("filters", {}).get("eur_to_usd", _base.EUR_TO_USD))
    seen = load_seen()

    logger.info("=== Maritime Job Agent: старт сбора ===")
    all_vacancies = run_all_parsers(config)
    logger.info("Всего собрано вакансий со всех источников: %d", len(all_vacancies))

    matched = [v for v in all_vacancies if matches_filters(v, config)]
    log_candidates(all_vacancies, config)
    logger.info("Подходят под критерии фильтра: %d", len(matched))

    filters = config["filters"]
    matched.sort(key=lambda v: priority(v, filters))
    unique = {}
    long_cards = set()
    for v in matched:
        # A broken listing parser can assign the same table to many URLs.
        # Keep one representative, without collapsing short generic titles.
        if len(v.raw_text) >= 500:
            card = (v.source, " ".join(v.raw_text.split()))
            if card in long_cards:
                continue
            long_cards.add(card)
        unique.setdefault(v.id, v)
    matched = list(unique.values())
    for v in matched:
        label = priority_label(" ".join((v.title, v.vessel_type, v.raw_text)), filters)
        if label and label != "Cape+":
            v.title = f"{v.title} [{label}]"
    new_vacancies = [v for v in matched if v.id not in seen]
    # Кейпсайзы — первыми (в письме и в логе)
    new_vacancies.sort(key=lambda v: not v.is_capesize)
    logger.info("Из них кейпсайзов: %d", sum(v.is_capesize for v in new_vacancies))
    logger.info("Из них новых (ещё не отправлялись ранее): %d", len(new_vacancies))

    # Ручной режим: прислать в Telegram ВСЕ подходящие сейчас вакансии, включая
    # уже отправленные ранее (seen_vacancies.json не меняется).
    if "--resend-telegram" in sys.argv:
        current = sorted(matched, key=lambda v: not v.is_capesize)
        if not current:
            logger.info("Подходящих вакансий сейчас нет — в Telegram отправлять нечего.")
            return 0
        send_telegram(current, config)
        return 0

    if not new_vacancies:
        logger.info("Новых подходящих вакансий нет — письмо не отправляется. Тишина.")
        return 0

    # Keep the cap without marking unsent links as delivered. Recheck them
    # against live listings on the next run, including expiry and salary.
    limit = config.get("filters", {}).get("max_new_per_run", 40)
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("max_new_per_run must be a positive integer")
    if len(new_vacancies) > limit:
        logger.warning("Новых вакансий %d, отправляем первые %d по приоритету. "
                       "Остальные не отмечаем отправленными.", len(new_vacancies), limit)
        new_vacancies = new_vacancies[:limit]

    # Доставка: почта и Telegram независимо друг от друга. Вакансии помечаются
    # отправленными, если дошли ХОТЯ БЫ по одному каналу; если не дошли никуда —
    # не помечаем, чтобы они пришли при следующем запуске.
    delivered = False
    failed = False
    try:
        send_digest(new_vacancies, config)
        delivered = True
    except MailerConfigError as exc:
        logger.warning("Почта не настроена: %s", exc)
    except Exception:
        failed = True
        logger.exception("Не удалось отправить письмо по неожиданной причине.")

    if telegram_configured():
        try:
            send_telegram(new_vacancies, config)
            delivered = True
        except Exception:
            failed = True
            logger.exception("Не удалось отправить вакансии в Telegram.")
    else:
        logger.info("Telegram не настроен (нет TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID) — пропускаю.")

    if not delivered:
        logger.error("Вакансии не доставлены ни одним каналом — повторю при следующем запуске.")
        return 1

    for v in new_vacancies:
        seen[v.id] = {
            "title": v.title,
            "source": v.source,
            "url": v.url,
        }
    save_seen(seen)
    logger.info("seen_vacancies.json обновлён (%d записей всего).", len(seen))

    # Один из каналов упал — пусть запуск будет красным в Actions, чтобы это заметить
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

