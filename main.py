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


# Read only visible controls. Associate a time with the nearest unambiguous date.
SCAN = r"""() => {
 const rows = [], root = document.querySelector('main') || document.body
 const date = /\b\d{1,2}\.\d{1,2}(?:\.\d{4})?\b/g
 const active = e => e.matches('a[href],button,[role=button],[role=option],[role=combobox],[onclick],summary') ||
    (getComputedStyle(e).cursor==='pointer' && getComputedStyle(e.parentElement).cursor!=='pointer')
 const key = e => {
   let id = String(rows.length)
   e.dataset.gzkey=id
   return id
 }
 document.querySelectorAll('[data-gzkey]').forEach(e=>delete e.dataset.gzkey)
 for (const e of root.querySelectorAll('*')) {
   if (!(e instanceof HTMLElement) || !e.getClientRects().length ||
       getComputedStyle(e).visibility!=='visible' ||
       e.closest('footer,nav,:disabled,[aria-disabled=true],.disabled,[hidden]')) continue
   if (e.matches('select')) {
     for (const o of e.options) if (!o.disabled && o.value && !o.selected)
       rows.push([o.text.trim(), key(o), 'option', ''])
     continue
   }
   if (!active(e) || e.matches('option') || e.closest('a[href]')?.origin &&
       e.closest('a[href]').origin!==location.origin) continue
   let label=(e.innerText || e.getAttribute('aria-label') || e.placeholder || '').trim().replace(/\s+/g,' ')
   if (!label || label.length>350 || /подтвердить|оформить|записаться|отменить запись|удалить|войти|отправить/i.test(label)) continue
   let stamp=''
   if (/^\d{1,2}:\d\d$/.test(label)) {
     for(let p=e;p && p!==document.body;p=p.parentElement) {
       const dates=new Set([p.title,p.getAttribute('aria-label'),Array.from(p.childNodes,n=>n.innerText || n.textContent).join(' ')].join(' ').match(date))
       if(dates.size) { if(dates.size===1) stamp=[...dates][0]; break }
     }
   }
   rows.push([label,key(e),'click',stamp])
 }
 return rows
}"""


def scan(p):
    p.wait_for_timeout(650)
    try:
        p.wait_for_load_state("networkidle", timeout=5000)
    except Error:
        pass
    if not p.url.startswith("https://gorzdrav.spb.ru/"):
        raise SystemExit("Переход с портала. Проверка остановлена.")
    if any(s in (401, 403, 429) for s in p.failures) or p.locator(
        'iframe[src*="captcha" i]:visible').count() or re.search(
            r'капч|captcha|вы не робот|доступ ограничен|слишком много запросов',
            p.locator("body").inner_text(), re.I):
        raise SystemExit("Ограничение доступа или CAPTCHA. Проверка остановлена.")
    if p.failures:
        raise RuntimeError(f"HTTP {p.failures[0]}")
    return p.evaluate(SCAN)


def start(p):
    p.failures = []
    def response(r):
        if r.request.resource_type in ("document", "xhr", "fetch") and r.status >= 400:
            p.failures.append(r.status)
    p.on("response", response)
    p.goto(URL, wait_until="domcontentloaded")
    return scan(p)


def node(p, row):
    return p.locator(f'[data-gzkey="{row[1]}"]')


def choose(p, row):
    target = node(p, row)
    if row[2] == "option":
        target.locator("..").select_option(label=row[0])
    else:
        target.click(timeout=5000)
    return scan(p)


def setup(p):
    rows = start(p)
    path = []
    while True:
        menu = [r for r in rows if not re.fullmatch(r'\d{1,2}:\d\d', r[0])]
        print(" → ".join(path))
        for i, row in enumerate(menu, 1):
            print(i, row[0])
        if not menu and not path:
            raise RuntimeError("Меню не распознано")
        cmd = input("Номер пункта, 0 после выбора врача, r обновить список: ").strip()
        if cmd == "0" and path:
            break
        if cmd == "r":
            rows = scan(p)
        elif cmd.isdecimal() and 1 <= int(cmd) <= len(menu):
            item = menu[int(cmd)-1]
            if sum(r[0] == item[0] for r in menu) != 1:
                print("Неоднозначное название")
                continue
            path.append(item[0])
            rows = choose(p, item)
    while True:
        try:
            limits = windows(input("28.12 -17:00, 29.12 15:00- или Enter для всех: "))
            return dict(path=path, windows=limits)
        except ValueError:
            print("Проверьте даты и время")


def schedule(p, doctor):
    rows = start(p)
    for name in doctor["path"]:
        matches = [r for r in rows if r[0] == name and not r[3]]
        if len(matches) != 1:
            raise RuntimeError("Пункт меню изменился или неоднозначен")
        rows = choose(p, matches[0])
    result = {}
    seen = False
    now = dt.datetime.now(MSK)
    for row in rows:
        if not row[3]:
            continue
        date = day(row[3])
        clock = dt.datetime.strptime(row[0], "%H:%M").time()
        stamp = dt.datetime.combine(date, clock, MSK)
        seen = True
        if stamp <= now:
            continue
        if not doctor["windows"] or any(
            date.isoformat() == d and lo <= stamp.strftime("%H:%M") <= hi
            for d, lo, hi in doctor["windows"]
        ):
            if stamp in result:
                raise RuntimeError("Время неоднозначно")
            result[stamp] = row
    if not seen and not re.search(r'нет свободных|талонов нет|талоны отсутствуют|нет талонов',
                                  p.locator("body").inner_text(), re.I):
        raise RuntimeError("Расписание не распознано")
    return result


def launch(pw, visible=False):
    return pw.chromium.launch(headless=not visible, executable_path=shutil.which("chromium")
                              or shutil.which("chromium-browser"))


def page(browser):
    return browser.new_page(locale="ru-RU", timezone_id="Europe/Moscow")


def show(pw, doctor, stamp):
    browser = launch(pw, True)
    try:
        p = page(browser)
        row = schedule(p, doctor).get(stamp)
        if not row:
            print("Талон больше не доступен")
            return
        target = node(p, row)
        target.scroll_into_view_if_needed()
        target.evaluate("e=>e.style.outline='4px solid orange'")
        print(doctor["path"][-1], stamp.strftime("%d.%m.%Y %H:%M"))
        if input("Открыть время на сайте? [да/нет] ") == "да":
            if target.inner_text().strip() == row[0]:
                target.click(timeout=5000)
                input("Проверьте и подтвердите запись вручную на сайте. Enter закроет окно.")
    finally:
        browser.close()


def monitor(pw, browser, cfg, once):
    old = set()
    interval = int(cfg["interval"])
    if interval < 1:
        raise ValueError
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
                    raise SystemExit("Ошибка сертификата")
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
                    show(pw, doctors[i], stamp)
                except (Error, RuntimeError, ValueError):
                    print("Не удалось открыть или проверить талон")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--add", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    cfg = json.loads(CONFIG.read_text())
    with sync_playwright() as pw:
        browser = launch(pw)
        if args.add or not cfg["doctors"]:
            p = page(browser)
            doctor = setup(p)
            p.close()
            cfg["doctors"].append(doctor)
            CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
            if args.add:
                return 0
        return monitor(pw, browser, cfg, args.once)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(0)
    except Error as exc:
        sys.exit("Ошибка сертификата" if "ERR_CERT" in str(exc) else "Ошибка Chromium или сети")
    except (ValueError, KeyError, TypeError, OSError):
        sys.exit("Проверьте config.json и права доступа")
    except RuntimeError as exc:
        sys.exit(str(exc))
