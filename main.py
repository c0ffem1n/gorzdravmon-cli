import argparse
import datetime as dt
import json
import re
import select
import shutil
import sys
import time
from pathlib import Path
from playwright.sync_api import sync_playwright, Error

URL = "https://gorzdrav.spb.ru/service-free-schedule"
CONFIG = Path(__file__).with_name("config.json")
MSK = dt.timezone(dt.timedelta(hours=3))


def day(text):
    now = dt.datetime.now(MSK).date()
    d, m, *years = map(int, text.split("."))
    if len(years) > 1:
        raise ValueError
    return dt.date(years[0] if years else now.year + ((m, d) < (now.month, now.day)), m, d)


def windows(text):
    result = []
    for part in text.split(",") if text.strip() else []:
        date, hours = part.split()
        lo, hi = hours.split("-")
        lo = dt.time.fromisoformat(lo or "00:00")
        hi = dt.time.fromisoformat(hi or "23:59")
        if lo > hi:
            raise ValueError
        result.append([day(date).isoformat(), lo.strftime("%H:%M"), hi.strftime("%H:%M")])
    return result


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
        raise SystemExit("Ограничение доступа. Проверка остановлена.")
    if any(s >= 500 for s in p.failures):
        raise RuntimeError(f"HTTP {next(s for s in p.failures if s >= 500)}")
    if p.locator('iframe[src*="captcha" i]:visible').count() or re.search(
        r'капч|captcha|вы не робот|доступ ограничен|слишком много запросов',
        p.locator("body").inner_text(), re.I):
        raise SystemExit("Ограничение доступа или CAPTCHA. Проверка остановлена.")


def start(p, url=URL):
    if not hasattr(p, "failures"):
        p.failures = []
        def response(r):
            if (r.url.startswith("https://gorzdrav.spb.ru/") and
                r.request.resource_type in ("document", "xhr", "fetch") and
                r.status in (401, 403, 429, 500, 502, 503, 504)):
                p.failures.append(r.status)
        p.on("response", response)
    p.failures.clear()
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
            return choices[int(cmd)-1]


def setup(p):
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
    while True:
        try:
            limits = windows(input("28.12 -17:00, 29.12 15:00- или Enter для всех: "))
            return dict(path=[dn, cn, sn, name], doctor_id=doctor_id,
                        url=url, windows=limits)
        except (ValueError, OverflowError):
            print("Проверьте даты и время")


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
    card.locator(".service-doctor-top").get_by_text("Выбрать", exact=True).click()
    empty = card.locator(NO_SLOTS + ":visible")
    calendar = card.locator(CALENDAR + ":visible")
    wait_visible(p, empty.or_(calendar))
    if empty.count():
        if "Не найдено свободных талонов" not in empty.inner_text():
            raise RuntimeError("Не распознано отсутствие талонов")
        return card, 0
    return card, int(expected.group(1)) if expected else None


def schedule(p, doctor):
    card, expected = open_doctor(p, doctor)
    if expected == 0:
        return {}
    result = {}
    visited = set()
    for _ in range(12):
        dates = card.locator(CALENDAR + " td.datepicker-slot[data-date]:visible")
        values = sorted({r.get_attribute("data-date") for r in dates.all()}, key=int)
        for value in values:
            if value not in visited:
                result.update(read_day(p, card, value))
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
        raise RuntimeError(f"Расписание изменилось: прочитано {len(result)} из {expected}; повторите позже")
    now = dt.datetime.now(MSK)
    return {stamp: value for stamp, value in result.items() if stamp > now
            and (not doctor["windows"] or any(
                stamp.date().isoformat() == d and lo <= stamp.strftime("%H:%M") <= hi
                for d, lo, hi in doctor["windows"]))}


def launch(pw, visible=False):
    executable = (shutil.which("chromium") or shutil.which("chromium-browser")
                  or shutil.which("google-chrome") or shutil.which("google-chrome-stable"))
    return pw.chromium.launch(headless=not visible, executable_path=executable)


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
                print(doctor["path"][-1], exc if isinstance(exc, RuntimeError) else "Ошибка загрузки или формата")
            finally:
                p.close()
        if found - old:
            print("\a", end="")
        old = found | {pair for pair in old if pair[1] in failed}
        items = sorted(found)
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--add", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--visible", action="store_true", help="показывать окно браузера")
    parser.add_argument("--insecure-monitor", action="store_true", help="не проверять TLS только при чтении публичных талонов (без персональных данных)")
    args = parser.parse_args()
    if args.insecure_monitor and args.visible:
        parser.error("--insecure-monitor нельзя сочетать с --visible")
    if args.insecure_monitor:
        print("ВНИМАНИЕ: подлинность расписания не проверяется по TLS. Только чтение публичных данных; окно оформления всегда проверяет сертификат.", flush=True)
    cfg = json.loads(CONFIG.read_text())
    with sync_playwright() as pw:
        browser = launch(pw, args.visible)
        context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow",
                                      ignore_https_errors=args.insecure_monitor)
        context.manual = args.visible
        if args.add or not cfg["doctors"]:
            p = page(context)
            doctor = setup(p)
            p.close()
            cfg["doctors"].append(doctor)
            CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
            if args.add:
                return 0
        return monitor(pw, context, cfg, args.once)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(0)
    except Error as exc:
        sys.exit("Ошибка сертификата. Проверьте доверие к сертификату сайта; для диагностики запустите --visible." if "ERR_CERT" in str(exc) else "Ошибка Chromium или сети")
    except (ValueError, KeyError, TypeError, OSError):
        sys.exit("Проверьте config.json и права доступа")
    except RuntimeError as exc:
        sys.exit(str(exc))
