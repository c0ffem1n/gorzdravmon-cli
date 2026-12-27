import argparse
import contextlib
import fcntl
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import os
import ssl
import subprocess
import tempfile
import datetime as dt
import json
import re
import select
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, Error

URL = "https://gorzdrav.spb.ru/service-free-schedule"
LEGACY_CONFIG = Path(__file__).with_name("config.json")
MSK = dt.timezone(dt.timedelta(hours=3))
PRIVATE = Path.home() / ".config" / "gorzdravmon-cli"
CONFIG = PRIVATE / "config.json"
PATIENT = PRIVATE / "patient.json"
BOOKING_STATE = PRIVATE / "booking-state.json"
LOGFILE = PRIVATE / "monitor.log"
LOG = logging.getLogger("gorzdravmon")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False
ROOT_CA = Path(__file__).with_name("russian_trusted_root_ca.pem")
ROOT_FINGERPRINT = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
CONSENT = ("Я даю согласие на обработку своих персональных данных "
           "(имя, отчество, фамилия, дата рождения, почта, телефон) "
           "в соответствии с требованиями Федерального закона №152-ФЗ от 27.07.2006.")
CANCEL_NOTICE = "Я проинформирован о необходимости отменить данную запись в случае невозможности явиться"
SUCCESS = "Вы успешно записаны на прием к врачу"
MONTHS = ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def day(text):
    now = dt.datetime.now(MSK).date()
    d, m, *years = map(int, text.split("."))
    if len(years) > 1:
        raise ValueError
    return dt.date(years[0] if years else now.year + ((m, d) < (now.month, now.day)), m, d)


def windows(text):
    result = []
    for part in text.split(",") if text.strip() else []:
        pieces = part.split()
        if not 1 <= len(pieces) <= 2:
            raise ValueError
        date = pieces[0]
        hours, _, preferred = (pieces[1] if len(pieces) > 1 else "-").partition("@")
        lo, hi = hours.split("-") if "-" in hours else (hours, hours)
        lo = dt.time.fromisoformat(lo or "00:00")
        hi = dt.time.fromisoformat(hi or "23:59")
        prefer = dt.time.fromisoformat(preferred) if preferred else None
        if lo > hi or (prefer and not lo <= prefer <= hi):
            raise ValueError
        window = [day(date).isoformat(), lo.strftime("%H:%M"), hi.strftime("%H:%M")]
        if prefer:
            window.append(prefer.strftime("%H:%M"))
        result.append(window)
    return result



WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def format_date(date):
    return f"{date:%d.%m.%Y} ({WEEKDAYS[date.weekday()]})"


def parse_date_choice(text, today=None):
    today = today or dt.datetime.now(MSK).date()
    text = text.strip().lower()
    if text == "сегодня":
        return today
    if text == "завтра":
        return today + dt.timedelta(days=1)
    if re.fullmatch(r"\d{1,2}", text):
        d = int(text)
        for offset in range(12):
            month_index = today.year * 12 + today.month - 1 + offset
            y, m = divmod(month_index, 12)
            try:
                candidate = dt.date(y, m + 1, d)
            except ValueError:
                continue
            if candidate >= today:
                return candidate
        raise ValueError("Нет такого числа месяца")
    if re.fullmatch(r"\d{1,2}\.\d{1,2}", text):
        d, m = map(int, text.split("."))
        for y in range(today.year, today.year + 5):
            try:
                candidate = dt.date(y, m, d)
            except ValueError:
                continue
            if candidate >= today:
                return candidate
        raise ValueError("Некорректная дата")
    if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", text):
        d, m, y = map(int, text.split("."))
        candidate = dt.date(y, m, d)
    else:
        candidate = dt.date.fromisoformat(text)
    if candidate < today:
        raise ValueError("Дата уже прошла")
    return candidate


def parse_clock(text, default=None):
    text = text.strip().replace(".", ":")
    if not text:
        return default
    if re.fullmatch(r"\d{1,2}", text):
        return dt.time(int(text), 0)
    match = re.fullmatch(r"(\d{1,2}):(\d{1,2})", text)
    if not match:
        raise ValueError("Неверное время")
    return dt.time(int(match.group(1)), int(match.group(2)))


def ask_clock(prompt, default=None, minimum=None, maximum=None):
    while True:
        try:
            value = parse_clock(input(prompt), default)
            if value is not None and ((minimum is not None and value < minimum)
                                      or (maximum is not None and value > maximum)):
                raise ValueError("Время вне диапазона")
            return value
        except ValueError:
            print("Введите время от 00:00 до 23:59, например 9, 15:30 или 17.")


def format_window(win):
    date, lo, hi = win[:3]
    text = f"{format_date(dt.date.fromisoformat(date))}, {lo}–{hi}"
    if len(win) == 4:
        text += f", желательно {win[3]}"
    return text


def select_windows(today=None):
    today = today or dt.datetime.now(MSK).date()
    print("\nБлижайшие даты (московское время):")
    for start in range(0, 14, 7):
        print(" | ".join(f"{d:%d.%m} {WEEKDAYS[d.weekday()]}"
                        for d in (today + dt.timedelta(days=i) for i in range(start, start + 7))))
    print("Вводите даты в порядке предпочтения.")
    limits = []
    while True:
        prompt = "\nДата (например 28, 28.12 или завтра; Enter — "
        prompt += "закончить): " if limits else "все даты, только мониторинг): "
        raw = input(prompt).strip()
        if not raw:
            if limits:
                print("\nВыбранные интервалы:")
                for i, win in enumerate(limits, 1):
                    print(f"{i}. {format_window(win)}")
            else:
                print("Все даты. Для автозаписи нужно выбрать хотя бы одну конкретную дату.")
            return limits
        try:
            date = parse_date_choice(raw, today)
        except ValueError:
            # Also keep the original compact syntax for experienced users.
            if " " in raw:
                try:
                    parsed = windows(raw)
                    if parsed and all(dt.date.fromisoformat(w[0]) >= today for w in parsed):
                        limits.extend(parsed)
                        print("Добавлено:", "; ".join(format_window(w) for w in parsed))
                        continue
                except (ValueError, OverflowError):
                    pass
            print("Некорректная дата. Пример: 28, 28.12 или 28.12.2026.")
            continue
        print("Выбрано:", format_date(date))
        lo = ask_clock("С какого времени? [Enter = 00:00]: ", dt.time(0, 0))
        hi = ask_clock("До какого времени? [Enter = 23:59]: ", dt.time(23, 59), minimum=lo)
        preferred = ask_clock("Желаемое время? [Enter = самое раннее]: ", minimum=lo, maximum=hi)
        win = [date.isoformat(), lo.strftime("%H:%M"), hi.strftime("%H:%M")]
        if preferred is not None:
            win.append(preferred.strftime("%H:%M"))
        limits.append(win)
        print("Добавлено:", format_window(win))


# Selectors verified against the portal's visible interface.
DISTRICTS = "#districts .service-districts-list__item"
CLINICS = "#serviceMoOutput .service-mo-1"
SPECIALITIES = "#specialitiesOutput .service-speciality"
DOCTORS = "#doctorsOutput .service-doctor"
NO_SLOTS = ".service-doctor-journal-drop__title"
CALENDAR = ".datepicker-days"
SLOT = ".js-slots li.js-slot[data-visit-start]"


def guard(p):
    if not p.url.startswith("https://gorzdrav.spb.ru/"):
        raise RuntimeError("Переход с портала")
    if any(s in (401, 403, 429) for s in p.failures):
        LOG.warning("Остановка: HTTP 401/403/429")
        raise SystemExit("Ограничение доступа. Проверка остановлена.")
    if any(s >= 500 for s in p.failures):
        raise RuntimeError(f"HTTP {next(s for s in p.failures if s >= 500)}")
    if p.locator('iframe[src*="captcha" i]:visible').count() or re.search(
        r'капч|captcha|вы не робот|доступ ограничен|слишком много запросов',
        p.locator("body").inner_text(), re.I):
        LOG.warning("Остановка: ограничение доступа или CAPTCHA")
        raise SystemExit("Ограничение доступа или CAPTCHA. Проверка остановлена.")


def public_request_label(url):
    # Never log query strings, fragments, bodies, headers or arbitrary paths.
    path = urlsplit(url).path
    if path == "/service-free-schedule":
        return path
    if re.fullmatch(r"/_api/api/v2/(?:shared/(?:districts|lpus|district/[0-9]+/lpus)|schedule/lpu/[0-9]+/(?:specialties|speciality/[0-9]+/doctors))", path):
        return path
    return "(путь скрыт)"


def start(p, url=URL):
    if not hasattr(p, "failures"):
        p.failures = []
        def response(r):
            if (r.url.startswith("https://gorzdrav.spb.ru/") and
                r.request.resource_type in ("document", "xhr", "fetch")):
                if getattr(p, "monitor_diagnostics", False):
                    LOG.info("HTTP %d | %s %s | %s", r.status,
                             r.request.method, public_request_label(r.url),
                             r.request.resource_type)
                if r.status in (401, 403, 429) or r.status >= 500:
                    p.failures.append(r.status)
        def request_failed(r):
            if (getattr(p, "monitor_diagnostics", False) and
                r.url.startswith("https://gorzdrav.spb.ru/") and
                r.resource_type in ("document", "xhr", "fetch")):
                failure = re.search(r"\bERR_[A-Z_]+\b", r.failure or "")
                LOG.warning("HTTP без ответа | %s %s | %s", r.method,
                            public_request_label(r.url),
                            failure.group(0) if failure else "сетевая ошибка")
        p.on("response", response)
        p.on("requestfailed", request_failed)
    p.failures.clear()
    LOG.info("Загрузка страницы портала")
    try:
        p.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Error as exc:
        if "ERR_CERT" not in str(exc) or not getattr(p.context, "manual", False):
            raise
        print("Chrome не доверяет сертификату сайта. Проверьте соединение и сертификат в открытом окне. Не вводите личные данные на непроверенном соединении.")
        if input("После восстановления доступа нажмите Enter, или q для выхода: ").strip().lower() == "q":
            raise SystemExit(0)
        if p.url.startswith("chrome-error:"):
            raise SystemExit("Ошибка сертификата")
    guard(p)


def dismiss_notice(p):
    dialog = p.locator(".fancybox-is-open:visible")
    if dialog.count() == 1 and "Доступен новый способ записи к врачу" in dialog.inner_text():
        close = dialog.locator("#max-countdown-modal .js-modal-close:visible")
        try:
            close.wait_for(state="visible", timeout=15000)
        except Error:
            if not dialog.count():
                return
            raise RuntimeError("Информационное окно MAX не закрылось")
        close.click(timeout=5000)
        dialog.wait_for(state="hidden", timeout=5000)


def wait_visible(p, locator):
    try:
        locator.first.wait_for(state="visible", timeout=15000)
    finally:
        guard(p)
    dismiss_notice(p)


def menu(p, selector, name_attr, prompt, subtitle_attr=None):
    rows = p.locator(selector + ":visible")
    wait_visible(p, rows)
    choices = [(r, r.get_attribute(name_attr)) for r in rows.all()]
    choices = [(r, n) for r, n in choices if n]
    if not choices:
        raise RuntimeError("Список пуст: " + prompt)
    while True:
        print("\n" + prompt)
        for i, (row, label) in enumerate(choices, 1):
            subtitle = row.get_attribute(subtitle_attr) if subtitle_attr else None
            print(f"{i}. {label}" + (f" — {subtitle}" if subtitle else ""))
        cmd = input("Номер (q — выход): ").strip()
        if cmd.lower() == "q":
            raise SystemExit(0)
        if cmd.isdecimal() and 1 <= int(cmd) <= len(choices):
            chosen = choices[int(cmd)-1]
            LOG.info("Выбор %s: %s", prompt, chosen[1])
            return chosen


def setup(p, ask_dates=True):
    start(p)
    by_district = p.locator("#byDistrictsBtn:visible")
    if by_district.count() and not p.locator(DISTRICTS + ":visible").count():
        by_district.click()
    district, dn = menu(p, DISTRICTS, "data-district-name", "Район")
    dismiss_notice(p)
    district.click(timeout=8000)
    clinic, cn = menu(p, CLINICS, "data-lpu-name", "Медорганизация", "data-lpu-address")
    clinic.locator(".service-mo-1__button").click(timeout=8000)
    spec, sn = menu(p, SPECIALITIES, "data-speciality-name", "Специальность")
    spec.locator(".service-speciality__button").click(timeout=8000)
    doc, name = menu(p, DOCTORS, "data-doctor-name", "Врач")
    doctor_id = doc.get_attribute("data-doctor-id")
    url = p.url
    if not url.startswith(URL + "#"):
        raise RuntimeError("Не удалось сохранить адрес списка врачей")
    limits = select_windows() if ask_dates else []
    return dict(path=[dn, cn, sn, name], doctor_id=doctor_id, url=url, windows=limits)


def doctor_card(p, doctor):
    if not doctor.get("url", "").startswith(URL + "#"):
        raise RuntimeError("Старый формат настроек: добавьте врача заново через --add")
    start(p, doctor["url"])
    wait_visible(p, p.locator(DOCTORS + ":visible"))
    cards = p.locator(DOCTORS + ":visible")
    matches = [r for r in cards.all()
               if r.get_attribute("data-doctor-id") == doctor["doctor_id"]
               and r.get_attribute("data-doctor-name") == doctor["path"][-1]]
    if len(matches) != 1:
        raise RuntimeError("Карточка врача не найдена или неоднозначна")
    return matches[0]


def stamp_from_slot(value):
    stamp = dt.datetime.fromisoformat(value)
    return stamp.replace(tzinfo=MSK) if stamp.tzinfo is None else stamp.astimezone(MSK)


def calendar_day(value):
    # bootstrap-datepicker stores the selected calendar date as UTC midnight.
    return dt.datetime.fromtimestamp(int(value) / 1000, dt.timezone.utc).date()


def read_slots(card):
    result = {}
    for li in card.locator(SLOT + ":visible").all():
        value = li.get_attribute("data-visit-start")
        stamp = stamp_from_slot(value)
        label = li.inner_text().strip()
        if not re.match(r"^\d{1,2}:\d\d,\s*свободно(?:,|$)", label, re.I):
            raise RuntimeError("Неизвестный формат талона")
        if stamp in result:
            raise RuntimeError("Два талона на одно время; выберите на сайте вручную")
        result[stamp] = value
    return result


def active_date(card):
    cell = card.locator(CALENDAR + " td.day.active[data-date]:visible")
    if not cell.count():
        return None
    if cell.count() != 1:
        raise RuntimeError("Не определена дата календаря")
    return calendar_day(cell.get_attribute("data-date"))


def read_day(p, card, value):
    day = calendar_day(value)
    if active_date(card) != day:
        cell = card.locator(CALENDAR + " td.datepicker-slot[data-date]:visible")
        cell = cell.filter(has_text=re.compile(r"^\s*" + str(day.day) + r"\s*$"))
        found = [r for r in cell.all() if r.get_attribute("data-date") == value]
        if len(found) != 1:
            raise RuntimeError("Дата пропала или неоднозначна")
        found[0].click(timeout=5000)
    # The calendar highlights dates with tickets. Wait for the scoped slots to
    # actually correspond to the clicked date; old DOM must not count.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        guard(p)
        if active_date(card) == day:
            slots = read_slots(card)
            if slots and all(stamp.date() == day for stamp in slots):
                return slots
        p.wait_for_timeout(250)
    raise RuntimeError("Талоны на выбранную дату не загрузились")


def open_doctor(p, doctor):
    card = doctor_card(p, doctor)
    count_text = card.locator(".service-doctor-top__list_numbers").inner_text()
    expected = re.search(r"Доступных номерков:\s*(\d+)", count_text)
    counter = int(expected.group(1)) if expected else None
    if getattr(p, "monitor_diagnostics", False):
        LOG.info("Карточка совпала: ID %s; счётчик сайта: %s",
                 doctor["doctor_id"], counter if counter is not None else "не указан")
    card.locator(".service-doctor-top").get_by_text("Выбрать", exact=True).click()
    empty = card.locator(NO_SLOTS + ":visible")
    calendar = card.locator(CALENDAR + ":visible")
    wait_visible(p, empty.or_(calendar))
    if empty.count():
        if "Не найдено свободных талонов" not in empty.inner_text():
            raise RuntimeError("Не распознано отсутствие талонов")
        if counter is not None and counter > 0:
            LOG.warning("Расхождение: счётчик сайта %d, но расписание сообщает об отсутствии талонов", counter)
            raise RuntimeError("Счётчик и расписание противоречат друг другу")
        if getattr(p, "monitor_diagnostics", False):
            LOG.info("Ответ сайта: «Не найдено свободных талонов»; подтверждено 0 до фильтрации")
        return card, 0
    if counter == 0:
        LOG.warning("Расхождение: счётчик сайта 0, но календарь доступен")
        raise RuntimeError("Счётчик и расписание противоречат друг другу")
    return card, counter


def schedule(p, doctor):
    p.monitor_diagnostics = True
    LOG.info("Проверка расписания: %s", doctor["path"][-1])
    card, expected = open_doctor(p, doctor)
    if expected == 0:
        LOG.info("Врач %s: свободных талонов нет; всего 0, подходит 0", doctor["path"][-1])
        return {}
    result = {}
    visited = set()
    for _ in range(12):
        dates = card.locator(CALENDAR + " td.datepicker-slot[data-date]:visible")
        values = sorted({r.get_attribute("data-date") for r in dates.all()}, key=int)
        for value in values:
            if value not in visited:
                daily = read_day(p, card, value)
                LOG.info("Дата %s: талонов до фильтрации %d", calendar_day(value).strftime("%d.%m.%Y"), len(daily))
                result.update(daily)
                visited.add(value)
        if expected is not None and len(result) >= expected:
            break
        # The portal's first calendar view includes neighbouring-month dates.
        # Only advance if the reported count indicates more tickets to find.
        if expected is None:
            raise RuntimeError("Сайт не указал количество талонов; полнота не подтверждена")
        next_button = card.locator(CALENDAR + " th.next:visible")
        month = card.locator(CALENDAR + " th.datepicker-switch:visible")
        before = month.inner_text()
        if next_button.count() != 1 or "disabled" in (next_button.get_attribute("class") or ""):
            break
        next_button.click()
        deadline = time.monotonic() + 5
        while month.inner_text() == before and time.monotonic() < deadline:
            p.wait_for_timeout(200)
        if month.inner_text() == before:
            break
    if expected is None or len(result) != expected:
        LOG.warning("Неполное расписание: прочитано %d, счётчик сайта %s", len(result), expected)
        raise RuntimeError(f"Расписание изменилось: прочитано {len(result)} из {expected}; повторите позже")
    now = dt.datetime.now(MSK)
    filtered = {stamp: value for stamp, value in result.items() if stamp > now
                and preference(stamp, doctor) is not None}
    LOG.info("Врач %s: всего %d, подходит %d; исключено истекших %d, по дате/времени %d",
             doctor["path"][-1], len(result), len(filtered),
             sum(stamp <= now for stamp in result),
             sum(stamp > now and preference(stamp, doctor) is None for stamp in result))
    return filtered


def launch(pw, visible=False, env=None):
    executable = (shutil.which("chromium") or shutil.which("chromium-browser")
                  or shutil.which("google-chrome") or shutil.which("google-chrome-stable"))
    return pw.chromium.launch(headless=not visible, executable_path=executable, env=env)


def page(context):
    return context.new_page()


def show(pw, doctor, stamp, context):
    browser = None
    if not getattr(context, "manual", False):
        browser = launch(pw, True)
        context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow")
        context.manual = True
    p = page(context)
    try:
        card, expected = open_doctor(p, doctor)
        if expected == 0:
            print("Талон больше не доступен")
            return
        value = str(int(dt.datetime.combine(stamp.date(), dt.time(), dt.timezone.utc).timestamp() * 1000))
        calendar = card.locator(CALENDAR + ":visible")
        # Find the date on the displayed calendar, advancing only if needed.
        for _ in range(12):
            if calendar.locator(f'td.datepicker-slot[data-date="{value}"]').count():
                break
            before = calendar.locator("th.datepicker-switch").inner_text()
            next_button = calendar.locator("th.next:visible")
            if next_button.count() != 1 or "disabled" in (next_button.get_attribute("class") or ""):
                print("Талон больше не доступен")
                return
            next_button.click()
            if calendar.locator("th.datepicker-switch").inner_text() == before:
                print("Талон больше не доступен")
                return
        else:
            print("Талон больше не доступен")
            return
        slot_value = read_day(p, card, value).get(stamp)
        if not slot_value:
            print("Талон больше не доступен")
            return
        target = card.locator(SLOT + f'[data-visit-start="{slot_value}"]:visible')
        target.scroll_into_view_if_needed()
        print(doctor["path"][-1], stamp.strftime("%d.%m.%Y %H:%M"))
        if input("Открыть время на сайте? [да/нет] ").strip().lower() == "да":
            if target.count() == 1 and stamp_from_slot(target.get_attribute("data-visit-start")) == stamp:
                target.click(timeout=5000)
                input("Проверьте и подтвердите запись вручную на сайте. Enter закроет окно.")
    finally:
        p.close()
        if browser:
            browser.close()


def monitor(pw, browser, cfg, once):
    old = set()
    interval = int(cfg["interval"])
    if interval < 180:
        raise RuntimeError("Интервал должен быть не меньше 180 секунд")
    delay = interval
    doctors = cfg["doctors"]
    while True:
        found = set()
        failed = set()
        for i, doctor in enumerate(doctors):
            p = page(browser)
            try:
                found.update((stamp, i) for stamp in schedule(p, doctor))
            except (Error, RuntimeError, ValueError) as exc:
                if "ERR_CERT" in str(exc):
                    raise SystemExit("Ошибка сертификата. Проверьте доверие к сертификату сайта; для диагностики запустите --visible.")
                failed.add(i)
                LOG.warning("Ошибка врача %s: %s", doctor["path"][-1], safe_error(exc))
                print(doctor["path"][-1], exc if isinstance(exc, RuntimeError) else "Ошибка загрузки или формата")
            finally:
                p.close()
        if found - old:
            print("\a", end="")
        old = found | {pair for pair in old if pair[1] in failed}
        items = sorted(found)
        LOG.info("Проверка завершена: подходит %d, ошибок %d", len(items), len(failed))
        print(dt.datetime.now(MSK).strftime("%H:%M:%S"), "Подходит:", len(items), "Ошибок:", len(failed))
        for n, (stamp, i) in enumerate(items, 1):
            print(n, doctors[i]["path"][-1], stamp.strftime("%d.%m.%Y %H:%M"))
        if once:
            return int(bool(failed))
        delay = min(delay * 2, max(interval, 1800)) if failed else interval
        print(f"Номер для открытия или q для выхода. Следующая проверка через {delay} с.", flush=True)
        end = time.monotonic() + delay
        while select.select([sys.stdin], [], [], max(0, end-time.monotonic()))[0]:
            line = sys.stdin.readline()
            if not line or line.strip() == "q":
                return 0
            if line.strip().isdecimal() and 1 <= int(line) <= len(items):
                stamp, i = items[int(line)-1]
                try:
                    show(pw, doctors[i], stamp, browser)
                except (Error, RuntimeError, ValueError):
                    print("Не удалось открыть или проверить талон")



def preference(stamp, doctor):
    """Priority is window order; within a preferred range choose nearest time."""
    if not doctor["windows"]:
        return (0, 0)
    for i, win in enumerate(doctor["windows"]):
        d, lo, hi = win[:3]
        clock = stamp.strftime("%H:%M")
        if d == stamp.date().isoformat() and lo <= clock <= hi:
            if len(win) == 4:
                pref = dt.datetime.combine(stamp.date(), dt.time.fromisoformat(win[3]), MSK)
                return (i, abs((stamp - pref).total_seconds()))
            return (i, 0)
    return None


def private_dir():
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if PRIVATE.is_symlink() or PRIVATE.stat().st_uid != os.getuid() or PRIVATE.stat().st_mode & 0o077:
        raise RuntimeError("Каталог личных данных должен принадлежать вам и иметь права 700")



class PrivateLogHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")


class MoscowLogFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return dt.datetime.fromtimestamp(record.created, MSK).strftime("%Y-%m-%d %H:%M:%S МСК")


def configure_logging():
    private_dir()
    handler = PrivateLogHandler(LOGFILE, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(MoscowLogFormatter("%(asctime)s | %(levelname)s | %(message)s"))
    for old in LOG.handlers[:]:
        LOG.removeHandler(old)
        old.close()
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)


def safe_error(exc):
    # No raw Playwright exception text or form values in persistent logs.
    code = re.search(r"\b(?:HTTP [45]\d\d|ERR_[A-Z_]+)\b", str(exc))
    return type(exc).__name__ + (": " + code.group(0) if code else "")


def write_private(path, data):
    private_dir()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=PRIVATE, delete=False) as f:
        os.chmod(f.name, 0o600)
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def load_private(path):
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise RuntimeError("Локальный файл должен принадлежать вам и иметь права 600")
    return json.loads(path.read_text(encoding="utf-8"))


def load_config():
    if CONFIG.parent == PRIVATE:
        private_dir()
        if not CONFIG.exists():
            initial = json.loads(LEGACY_CONFIG.read_text()) if LEGACY_CONFIG.exists() else {"interval": 180, "doctors": []}
            write_private(CONFIG, initial)
        return load_private(CONFIG)
    return json.loads(CONFIG.read_text())


def save_config(cfg):
    if CONFIG.parent == PRIVATE:
        write_private(CONFIG, cfg)
    else:
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))


PATIENT_FIELDS = (
    ("lastName", "Фамилия"),
    ("firstName", "Имя"),
    ("middleName", "Отчество (если есть)"),
    ("birthdate", "Дата рождения (ДД.ММ.ГГГГ)"),
    ("email", "Почта для талона (необязательно)"),
    ("phone", "Телефон (необязательно)"),
)


def validate_patient_field(key, value):
    value = value.strip()
    if key in ("lastName", "firstName") and not value:
        raise ValueError("Это поле обязательно.")
    if key == "birthdate":
        try:
            birthday = dt.datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            raise ValueError("Введите дату в формате ДД.ММ.ГГГГ, например 01.02.1990.")
        if birthday >= dt.datetime.now(MSK).date():
            raise ValueError("Дата рождения должна быть в прошлом.")
        return birthday.strftime("%d.%m.%Y")
    if key == "email" and value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ValueError("Проверьте адрес электронной почты.")
    if key == "phone" and value:
        if not re.fullmatch(r"[+\d\s()-]+", value) or not 10 <= len(re.sub(r"\D", "", value)) <= 12:
            raise ValueError("Введите телефон, например +7 900 000-00-00.")
    return value


def input_patient_field(key, label):
    while True:
        try:
            return validate_patient_field(key, input(label + ": "))
        except ValueError as exc:
            print(exc)


def setup_patient():
    private_dir()
    print("Данные передаются только официальному сайту gorzdrav.spb.ru при автоматической записи.")
    print("Вводите свои данные или данные пациента, давшего согласие. Файл остаётся в ~/.config/gorzdravmon-cli.")
    print("Ввод виден в терминале; убедитесь, что никто не смотрит на экран.")
    fields = {key: input_patient_field(key, label) for key, label in PATIENT_FIELDS}
    while True:
        print("\nПроверьте данные пациента перед сохранением:")
        for i, (key, label) in enumerate(PATIENT_FIELDS, 1):
            print(f"{i}. {label}: {fields[key] or 'не указано'}")
        choice = input("Номер поля для исправления, Enter — продолжить, q — отменить: ").strip().lower()
        if choice == "q":
            print("Отменено. Ранее сохранённые данные не изменились.")
            return False
        if not choice:
            break
        if choice.isdecimal() and 1 <= int(choice) <= len(PATIENT_FIELDS):
            key, label = PATIENT_FIELDS[int(choice)-1]
            fields[key] = input_patient_field(key, label)
        else:
            print("Введите номер от 1 до 6, Enter или q.")
    print("\n" + CONSENT)
    print("Также вы обязуетесь отменить запись, если не сможете явиться.")
    if input('Пациент согласен с этим и разрешает автоматическую запись? Введите "да": ').strip().lower() != "да":
        print("Согласие не получено; ранее сохранённые данные не изменились.")
        return False
    write_private(PATIENT, dict(fields=fields, consent=CONSENT, cancellation_notice=CANCEL_NOTICE))
    LOG.info("Профиль пациента сохранён локально (без содержимого полей)")
    print("Данные сохранены локально с правами 600.")
    return True


@contextlib.contextmanager
def isolated_browser(pw, russian_ca, visible=False):
    if not russian_ca:
        b = launch(pw, visible)
        try:
            yield b
        finally:
            b.close()
        return
    if not shutil.which("certutil"):
        raise RuntimeError("Для изолированной проверки TLS установите nss-tools")
    der = ssl.PEM_cert_to_DER_cert(ROOT_CA.read_text())
    if hashlib.sha256(der).hexdigest() != ROOT_FINGERPRINT:
        raise RuntimeError("Контрольная сумма корневого сертификата не совпала")
    with tempfile.TemporaryDirectory(prefix="gorzdrav-browser-") as directory:
        home = Path(directory)
        db = home / ".pki" / "nssdb"
        db.mkdir(parents=True)
        for args in [
            ["certutil", "-N", "--empty-password", "-d", "sql:" + str(db)],
            ["certutil", "-A", "-d", "sql:" + str(db), "-n", "Russian Trusted Root CA",
             "-t", "C,,", "-i", str(ROOT_CA)]
        ]:
            subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                   XDG_DATA_HOME=str(home / ".local/share"))
        b = launch(pw, visible, env=env)
        try:
            yield b
        finally:
            b.close()


def find_selected_slot(p, doctor, stamp):
    if preference(stamp, doctor) is None or stamp <= dt.datetime.now(MSK):
        return None
    card, expected = open_doctor(p, doctor)
    if expected == 0:
        return None
    value = str(int(dt.datetime.combine(stamp.date(), dt.time(), dt.timezone.utc).timestamp() * 1000))
    calendar = card.locator(CALENDAR + ":visible")
    for _ in range(12):
        if calendar.locator(f'td.datepicker-slot[data-date="{value}"]').count():
            break
        month = calendar.locator("th.datepicker-switch")
        before = month.inner_text()
        next_button = calendar.locator("th.next:visible")
        if next_button.count() != 1 or "disabled" in (next_button.get_attribute("class") or ""):
            return None
        next_button.click()
        deadline = time.monotonic() + 5
        while month.inner_text() == before and time.monotonic() < deadline:
            p.wait_for_timeout(200)
        if month.inner_text() == before:
            return None
    else:
        return None
    slot_value = read_day(p, card, value).get(stamp)
    if not slot_value:
        return None
    target = card.locator(SLOT + f'[data-visit-start="{slot_value}"]:visible')
    if target.count() != 1 or stamp_from_slot(target.get_attribute("data-visit-start")) != stamp:
        return None
    return card, target


def normalized(text):
    return " ".join(text.split()).casefold().replace("ё", "е")


def summary_matches(text, doctor, stamp, patient):
    text = normalized(text)
    date_options = [stamp.strftime("%d.%m.%Y"), stamp.strftime("%d.%m"),
                    f"{stamp.day} {MONTHS[stamp.month-1]}"]
    return (normalized(doctor["path"][-1]) in text
            and stamp.strftime("%H:%M") in text
            and any(d in text for d in date_options)
            and all(normalized(patient[k]) in text for k in ("firstName", "lastName")))


def complete_booking(p, doctor, stamp, profile, record):
    """Use only the verified public website flow. No retry after final submission."""
    LOG.info("Повторная проверка кандидата: %s, %s", doctor["path"][-1], stamp.strftime("%d.%m.%Y %H:%M"))
    selected = find_selected_slot(p, doctor, stamp)
    if selected is None:
        return False
    card, target = selected
    target.click(timeout=5000)
    msg = card.locator(".service-doctor-info-panel__msg")
    expected = f"Вы собираетесь записаться на {stamp.day} {MONTHS[stamp.month-1]} {stamp:%H:%M}"
    if normalized(msg.inner_text()) != normalized(expected):
        raise RuntimeError("Портал показал другое время; запись не отправлена")
    guard(p)
    card.locator(".service-doctor__sign-up").click(timeout=5000)
    form = p.locator("#checkPatientForm:visible")
    wait_visible(p, form)
    LOG.info("Получена форма пациента, начинаю проверку полей")
    fields = profile["fields"]
    if profile.get("consent") != CONSENT or profile.get("cancellation_notice") != CANCEL_NOTICE:
        raise RuntimeError("Согласие не сохранено; выполните --patient-setup")
    label = form.locator("label.service-record-agreement")
    if normalized(label.inner_text()) != normalized(CONSENT):
        raise RuntimeError("Сайт изменил текст согласия; автоматическая запись остановлена")
    expected_names = {"lastName", "firstName", "middleName", "birthdate", "email", "phone"}
    required = {r.get_attribute("name") for r in form.locator("input[required]:visible").all()}
    if required - expected_names:
        raise RuntimeError("Появилось новое обязательное поле; автоматическая запись остановлена")
    for key in expected_names:
        guard(p)
        field = form.locator(f'input[name="{key}"]:visible')
        if field.count() != 1:
            raise RuntimeError("Форма пациента изменилась")
        value = fields[key]
        field.fill(value)
        actual = field.input_value()
        if key in ("birthdate", "phone"):
            # Phone input may format +7, parentheses and spaces.
            if re.sub(r"\D", "", actual) != re.sub(r"\D", "", value):
                raise RuntimeError("Сайт не принял формат даты рождения или телефона")
        elif normalized(actual) != normalized(value):
            raise RuntimeError("Сайт не принял значение поля")
    label.click()
    if not form.locator('input[name="agreement"]').is_checked():
        raise RuntimeError("Не удалось отметить ранее данное согласие")
    guard(p)
    form.get_by_role("button", name="Далее", exact=True).click(timeout=8000)
    # The next screen must explicitly show the chosen doctor, date, time,
    # and patient, with the known cancellation notice and final button.
    notice = p.get_by_text(re.compile("^" + re.escape(CANCEL_NOTICE), re.I)).filter(visible=True)
    wait_visible(p, notice)
    if notice.count() != 1:
        raise RuntimeError("Подтверждение записи неоднозначно")
    if not summary_matches(p.locator("body").inner_text(), doctor, stamp, fields):
        raise RuntimeError("Не удалось подтвердить врача, дату, время и пациента; запись не отправлена")
    label2 = notice.locator("xpath=ancestor-or-self::label[1]")
    if label2.count() != 1 or label2.locator('input[type="checkbox"]').count() != 1:
        raise RuntimeError("Не распознано уведомление об отмене записи")
    label2.click()
    if not label2.locator('input[type="checkbox"]').is_checked():
        raise RuntimeError("Уведомление об отмене записи не отмечено")
    button = p.get_by_role("button", name="Записаться", exact=True).filter(visible=True)
    if button.count() != 1 or not button.is_enabled():
        raise RuntimeError("Не найдена единственная кнопка окончательной записи")
    guard(p)
    # Persist before clicking: an interrupted response must never cause a duplicate.
    record("pending")
    LOG.info("Форма и сводка проверены, отправляю одну запись")
    button.click(timeout=8000)
    p.get_by_text(re.compile(r"^Вы успешно записаны на при[её]м к врачу", re.I)).filter(visible=True).first.wait_for(
        state="visible", timeout=20000)
    record("complete")
    LOG.info("Портал подтвердил запись")
    return True


def auto_target_remaining(doctor, now):
    return any(dt.datetime.combine(dt.date.fromisoformat(win[0]), dt.time.fromisoformat(win[2]), MSK) > now
               for win in doctor["windows"])


def next_scan(now, start_time, end_time):
    start = dt.datetime.combine(now.date(), start_time, MSK)
    end = dt.datetime.combine(now.date(), end_time, MSK)
    if now < start:
        return start
    if now >= end:
        return start + dt.timedelta(days=1)
    return now


def auto_monitor(pw, monitor_context, booking_context, cfg, profile, interval, scan_window):
    doctors = cfg["doctors"]
    if not doctors or any(not doc["windows"] for doc in doctors):
        raise RuntimeError("Автозапись требует конкретных дат и времени для каждого врача; настройте --add")
    lo, hi = [dt.time.fromisoformat(t) for t in scan_window.split("-")]
    if not lo < hi or interval < 15:
        raise RuntimeError("Окно должно быть в пределах суток, интервал не менее 15 секунд")
    private_dir()
    with open(PRIVATE / "booking.lock", "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Автозапись уже запущена")
        if BOOKING_STATE.exists():
            raise RuntimeError("Есть предыдущая или незавершённая запись. Проверьте её; для новой задачи используйте --new-booking")
        LOG.info("Автомониторинг: %s, пауза %d с, врачей %d", scan_window, interval, len(doctors))
        delay = interval
        while True:
            now = dt.datetime.now(MSK)
            if not any(auto_target_remaining(d, now) for d in doctors):
                print("Все допустимые даты и время истекли; запись не сделана.")
                return 1
            due = next_scan(now, lo, hi)
            if due > now:
                if not any(auto_target_remaining(d, due) for d in doctors):
                    print("До следующего окна все допустимые даты истекут.")
                    return 1
                LOG.info("Ожидание окна до %s", due.strftime("%d.%m.%Y %H:%M"))
                print(f"Ожидание {due:%d.%m.%Y %H:%M} МСК", flush=True)
                time.sleep((due - now).total_seconds())
                continue
            candidates = []
            failed = False
            for i, doctor in enumerate(doctors):
                now = dt.datetime.now(MSK)
                if next_scan(now, lo, hi) != now:
                    break
                if not auto_target_remaining(doctor, now):
                    continue
                p = page(monitor_context)
                try:
                    for stamp in schedule(p, doctor):
                        pref = preference(stamp, doctor)
                        if pref is not None:
                            candidates.append((i, *pref, stamp))
                except (Error, RuntimeError, ValueError) as exc:
                    if "ERR_CERT" in str(exc):
                        raise RuntimeError("Сертификат не проверен: для защищённой автозаписи используйте --russian-ca")
                    failed = True
                    LOG.warning("Ошибка проверки врача %s: %s", doctor["path"][-1], safe_error(exc))
                finally:
                    p.close()
            LOG.info("Цикл завершён: найдено %d, ошибки %d", len(candidates), int(failed))
            print(f"{dt.datetime.now(MSK):%H:%M:%S} МСК: найдено {len(candidates)}, ошибки: {int(failed)}", flush=True)
            now = dt.datetime.now(MSK)
            if candidates and not failed and next_scan(now, lo, hi) == now:
                i, _, _, stamp = min(candidates)
                doctor = doctors[i]
                def record(status):
                    write_private(BOOKING_STATE, {"status": status, "doctor": doctor["path"][-1],
                                                  "time": stamp.isoformat()})
                p = page(booking_context)
                try:
                    if complete_booking(p, doctor, stamp, profile, record):
                        print(f"\aЗапись подтверждена: {doctor['path'][-1]}, {stamp:%d.%m.%Y %H:%M} МСК. Мониторинг завершён.")
                        return 0
                    LOG.info("Талон исчез до отправки")
                    print("Талон исчез; следующая проверка по расписанию.")
                except (Error, RuntimeError, ValueError, SystemExit) as exc:
                    LOG.error("Автозапись остановлена: %s; повторной отправки не будет", safe_error(exc))
                    if "ERR_CERT" in str(exc):
                        print("Защищённая запись невозможна: используйте --russian-ca.")
                    elif isinstance(exc, RuntimeError):
                        print(str(exc))
                    print("Автозапись остановлена. Проверьте результат на сайте; повторная отправка не выполняется.")
                    return 2
                finally:
                    p.close()
            delay = min(max(delay * 2, 60), 1800) if failed else interval
            time.sleep(delay)


def new_booking():
    if not BOOKING_STATE.exists():
        print("Нет предыдущего состояния.")
        return
    print("Убедитесь на Горздраве, что предыдущая запись оформлена или отменена.")
    if input("Начать отдельную новую задачу записи? [да/нет] ").strip().lower() == "да":
        private_dir()
        with open(PRIVATE / "booking.lock", "a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Сначала остановите работающую автозапись")
            BOOKING_STATE.rename(PRIVATE / ("booking-" + str(time.time_ns()) + ".json"))
            LOG.info("Начата отдельная задача записи; предыдущее состояние архивировано")
            print("Состояние предыдущей задачи сохранено в локальном архиве.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--add", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--edit-times", action="store_true", help="изменить допустимые даты и предпочтительное время")
    parser.add_argument("--patient-setup", action="store_true", help="ввести данные пациента один раз")
    parser.add_argument("--auto-book", action="store_true", help="оформить один подходящий талон автоматически")
    parser.add_argument("--scan-window", default="08:00-09:00", help="окно мониторинга МСК")
    parser.add_argument("--auto-interval", type=int, default=15, help="интервал автопроверки в секундах")
    parser.add_argument("--russian-ca", action="store_true", help="доверять официальному корневому УЦ только в отдельном временном браузере")
    parser.add_argument("--new-booking", action="store_true", help="начать отдельную задачу после проверки старой записи")
    parser.add_argument("--visible", action="store_true", help="показывать окно браузера")
    parser.add_argument("--insecure-monitor", action="store_true", help="не проверять TLS только при чтении публичных талонов (без персональных данных)")
    args = parser.parse_args()
    configure_logging()
    LOG.info("Запуск программы: %s", "автозапись" if args.auto_book else "настройка/мониторинг")
    if args.patient_setup and not args.auto_book:
        return 0 if setup_patient() else 1
    if args.new_booking:
        new_booking()
        return 0
    if args.auto_book and (args.add or args.once or args.visible):
        parser.error("--auto-book запускается самостоятельно, без --add, --once и --visible")
    if args.insecure_monitor and args.visible:
        parser.error("--insecure-monitor нельзя сочетать с --visible")
    if args.insecure_monitor:
        print("ВНИМАНИЕ: подлинность расписания не проверяется по TLS. Только чтение публичных данных; окно оформления всегда проверяет сертификат.", flush=True)
    cfg = load_config()
    if args.edit_times:
        for i, d in enumerate(cfg["doctors"], 1):
            print(f"{i}. " + " / ".join(d["path"]))
            for win in d["windows"]:
                print("   " + format_window(win))
        chosen = int(input("Номер врача: ")) - 1
        if not 0 <= chosen < len(cfg["doctors"]):
            raise RuntimeError("Нет такого врача")
        limits = select_windows()
        cfg["doctors"][chosen]["windows"] = limits
        save_config(cfg)
        return 0
    if args.add or not cfg["doctors"]:
        with sync_playwright() as pw, isolated_browser(pw, args.russian_ca, args.visible) as browser:
            context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow",
                                          ignore_https_errors=args.insecure_monitor)
            context.manual = args.visible
            p = page(context)
            try:
                doctor = setup(p, ask_dates=False)
            finally:
                p.close()
        # Browser is closed while waiting for terminal date input.
        doctor["windows"] = select_windows()
        cfg["doctors"].append(doctor)
        save_config(cfg)
        if args.add:
            return 0
    if args.auto_book:
        private_dir()
        if not cfg["doctors"] or any(not doc["windows"] for doc in cfg["doctors"]):
            raise RuntimeError("Автозапись требует конкретных дат и времени для каждого врача; настройте --edit-times")
        if BOOKING_STATE.exists():
            raise RuntimeError("Есть предыдущая или незавершённая запись. Проверьте её; для новой задачи используйте --new-booking")
        if args.patient_setup or not PATIENT.exists():
            if not setup_patient():
                print("Автозапись не запущена.")
                return 1
        print("Запускаю автозапись по сохранённым настройкам.", flush=True)
        profile = load_private(PATIENT)
        with sync_playwright() as pw, isolated_browser(pw, args.russian_ca) as browser:
            booking_context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow",
                                                  ignore_https_errors=False)
            # Do not transmit any patient information to another origin.
            booking_context.route("**/*", lambda route: route.continue_()
                                 if route.request.url.startswith("https://gorzdrav.spb.ru/")
                                 else route.abort())
            if args.insecure_monitor:
                monitor_browser = launch(pw)
                monitor_context = monitor_browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow",
                                                               ignore_https_errors=True)
            else:
                monitor_context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow")
            return auto_monitor(pw, monitor_context, booking_context, cfg, profile,
                                args.auto_interval, args.scan_window)
    with sync_playwright() as pw, isolated_browser(pw, args.russian_ca, args.visible) as browser:
        context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow",
                                      ignore_https_errors=args.insecure_monitor)
        context.manual = args.visible
        return monitor(pw, context, cfg, args.once)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        LOG.info("Остановлено пользователем")
        print("\nОстановлено.")
        sys.exit(0)
    except Error as exc:
        LOG.error("Ошибка браузера: %s", safe_error(exc))
        sys.exit("Ошибка сертификата. Проверьте доверие к сертификату сайта; для диагностики запустите --visible." if "ERR_CERT" in str(exc) else "Ошибка Chromium или сети")
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        LOG.error("Ошибка конфигурации: %s", safe_error(exc))
        sys.exit("Проверьте config.json и права доступа")
    except RuntimeError as exc:
        LOG.error("Остановка: %s", safe_error(exc))
        sys.exit(str(exc))
