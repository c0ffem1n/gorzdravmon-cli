from main import *
from unittest.mock import patch
tom = dt.datetime.now(MSK).date()+dt.timedelta(days=1)
after = tom+dt.timedelta(days=1)
def ms(d):
    return int(dt.datetime.combine(d, dt.time(), dt.timezone.utc).timestamp()*1000)
d1,d2=ms(tom),ms(after)
fixture = f'''<!doctype html><html><body>
<div id="districts"><div class="service-districts-list__item" data-district-name="Кировский" onclick="step('districts','serviceMoOutput')">Кировский</div></div>
<div id="serviceMoOutput" hidden><div class="service-mo-1" data-lpu-name="Клиника 13" data-lpu-address="Адрес"><button class="service-mo-1__button" onclick="step('serviceMoOutput','specialitiesOutput')">Выбрать</button></div></div>
<div id="specialitiesOutput" hidden><div class="service-speciality" data-speciality-name="Гинекология"><button class="service-speciality__button" onclick="step('specialitiesOutput','doctorsOutput');location.hash='example'">Выбрать</button></div></div>
<div id="doctorsOutput" hidden>
<div class="service-doctor" data-doctor-id="1" data-doctor-name="Врач 1"><div class="service-doctor-top"><div class="service-doctor-top__list_numbers">Доступных номерков: 3</div><button onclick="document.getElementById('cal').hidden=false">Выбрать</button></div>
<div id="cal" hidden><div class="datepicker-days"><table><tbody><tr><td class="day datepicker-slot active" data-date="{d1}" onclick="setday(this)">{tom.day}</td><td class="day datepicker-slot" data-date="{d2}" onclick="setday(this)">{after.day}</td></tr></tbody></table></div><div class="js-slots" id="slots"></div></div></div>
<div class="service-doctor" data-doctor-id="2" data-doctor-name="Врач 2"><div class="service-doctor-top"><div class="service-doctor-top__list_numbers"></div><button onclick="document.getElementById('empty').hidden=false">Выбрать</button></div><div class="service-doctor-journal-drop__title" id="empty" hidden>Не найдено свободных талонов.</div></div>
</div><script>
function step(a,b){{document.getElementById(a).hidden=true;document.getElementById(b).hidden=false}}
function setday(td){{document.querySelectorAll('td').forEach(x=>x.classList.remove('active'));td.classList.add('active');let x=td.dataset.date=='{d1}'?'{tom}':'{after}';let times=x=='{tom}'?['08:30','09:48']:['10:16'];document.getElementById('slots').innerHTML=times.map(t=>'<li class="js-slot" data-visit-start="'+x+'T'+t+':00">'+t+', свободно, Адрес</li>').join('')}}
setday(document.querySelector('td'));if(location.hash){{step('districts','doctorsOutput')}}
</script></body></html>'''
with sync_playwright() as pw:
    with launch(pw) as b:
        c=b.new_context(locale="ru-RU",timezone_id="Europe/Moscow")
        c.route("https://gorzdrav.spb.ru/**",lambda r:r.fulfill(status=200,content_type="text/html;charset=utf-8",body=fixture))
        p=page(c)
        with patch("builtins.input",side_effect=["1","1","1","1",""]):
            d=setup(p)
        print("setup:",d,flush=True)
        assert d["doctor_id"]=="1"
        p.close(); p=page(c)
        result=schedule(p,d)
        print("multi-day:",list(result),flush=True)
        assert len(result)==3
        p.close(); p=page(c)
        d["windows"]=[[after.isoformat(),"10:00","10:30"]]
        result=schedule(p,d)
        assert len(result)==1
        print("time filter OK",flush=True)
        p.close(); p=page(c)
        d2=dict(d,doctor_id="2",path=["Врач 2"])
        assert schedule(p,d2)=={}
        print("no tickets OK",flush=True)
        p.close()
        assert stamp_from_slot("2026-12-30T08:30:00").utcoffset()==dt.timedelta(hours=3)
        assert public_request_label(URL + "?patient=PRIVATE#PRIVATE") == "/service-free-schedule"
        assert public_request_label("https://gorzdrav.spb.ru/_api/api/v2/schedule/lpu/18/speciality/49278/doctors?token=PRIVATE") == "/_api/api/v2/schedule/lpu/18/speciality/49278/doctors"
        assert public_request_label("https://gorzdrav.spb.ru/_api/api/v2/schedule/patient/PRIVATE/slots") == "(путь скрыт)"
        # A visible no-slots message cannot override a positive counter.
        c.unroute("https://gorzdrav.spb.ru/**")
        inconsistent = fixture.replace('data-doctor-name="Врач 2"><div class="service-doctor-top"><div class="service-doctor-top__list_numbers"></div>',
                                       'data-doctor-name="Врач 2"><div class="service-doctor-top"><div class="service-doctor-top__list_numbers">Доступных номерков: 2</div>')
        c.route("https://gorzdrav.spb.ru/**",lambda r:r.fulfill(status=200,content_type="text/html;charset=utf-8",body=inconsistent))
        p=page(c)
        try:
            schedule(p,d2)
        except RuntimeError as exc:
            assert "противоречат" in str(exc), exc
        else:
            raise AssertionError("positive counter incorrectly treated as zero")
        p.close()
        # Check actual diagnostics from a full schedule scan, not just helper functions.
        c.unroute("https://gorzdrav.spb.ru/**")
        c.route("https://gorzdrav.spb.ru/**",lambda r:r.fulfill(status=200,content_type="text/html;charset=utf-8",body=fixture))
        import io
        stream=io.StringIO()
        handler=logging.StreamHandler(stream)
        old_level=LOG.level
        LOG.addHandler(handler)
        LOG.setLevel(logging.INFO)
        try:
            p=page(c)
            assert len(schedule(p,d))==1
            p.close()
            p=page(c)
            assert not schedule(p,d2)
            p.close()
        finally:
            LOG.removeHandler(handler)
            LOG.setLevel(old_level)
        log=stream.getvalue()
        assert "HTTP 200" in log and "всего 3, подходит 1" in log and "подтверждено 0 до фильтрации" in log, log
        print("PASS: safe HTTP diagnostics, counters, filtering and inconsistent schedule")
        print("all fixture tests passed",flush=True)
