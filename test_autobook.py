from main import *
from unittest.mock import patch
tom = dt.datetime.now(MSK).date()+dt.timedelta(days=1)
stamp = dt.datetime.combine(tom, dt.time(9,48), MSK)
other = stamp.replace(hour=10, minute=0)
doc={"path":["Район","Клиника","Специальность","Врач Тестовый"], "doctor_id":"1",
     "url":URL+"#synthetic", "windows":[[tom.isoformat(),"09:00","10:30","10:00"]]}
profile={"fields":{"lastName":"Тестов","firstName":"Тест","middleName":"Тестович","birthdate":"01.01.1990","email":"fake@example.invalid","phone":"+79990000000"},"consent":CONSENT,"cancellation_notice":CANCEL_NOTICE}
assert preference(other,doc)<preference(stamp,doc)
assert preference(stamp.replace(hour=14),doc) is None
assert windows(f"{tom:%d.%m.%Y} 09:00-11:00@10:00")[0][3]=="10:00"
assert windows(f"{tom:%d.%m.%Y} 09:48")[0][1:]==["09:48","09:48"]
assert next_scan(dt.datetime.combine(tom,dt.time(7,50),MSK),dt.time(8),dt.time(9)).hour==8
assert next_scan(dt.datetime.combine(tom,dt.time(9,1),MSK),dt.time(8),dt.time(9)).date()==tom+dt.timedelta(days=1)
date_ms=int(dt.datetime.combine(tom,dt.time(),dt.timezone.utc).timestamp()*1000)
slot=stamp.strftime("%Y-%m-%dT%H:%M:%S")
msg=f"Вы собираетесь записаться на {tom.day} {MONTHS[tom.month-1]} {stamp:%H:%M}"
html=f'''<!doctype html><html><body><div id="doctorsOutput">
<div class="service-doctor" data-doctor-id="1" data-doctor-name="Врач Тестовый">
<div class="service-doctor-top"><div class="service-doctor-top__list_numbers">Доступных номерков: 1</div><button onclick="document.getElementById('cal').hidden=false">Выбрать</button></div>
<div id="cal" hidden><div class="datepicker-days"><table><tbody><tr><td class="day datepicker-slot active" data-date="{date_ms}">{tom.day}</td></tr></tbody></table></div>
<div class="js-slots"><li class="js-slot" data-visit-start="{slot}" onclick="document.querySelector('.service-doctor-info-panel__msg').textContent='{msg}';document.querySelector('.service-doctor__sign-up').disabled=false">09:48, свободно, Адрес</li></div>
<div class="service-doctor-info-panel__msg"></div><button class="service-doctor__sign-up" disabled onclick="document.getElementById('doctorsOutput').hidden=true;document.getElementById('checkPatientForm').hidden=false">Записаться</button></div></div></div>
<form id="checkPatientForm" hidden>
<input name="lastName" required><input name="firstName" required><input name="middleName">
<input name="birthdate" required><input name="email"><input name="phone">
<label class="service-record-agreement"><input type="checkbox" name="agreement">{CONSENT}</label>
<button type="button" onclick="document.getElementById('checkPatientForm').hidden=true;document.getElementById('confirm').hidden=false">Далее</button></form>
<div id="confirm" hidden><p>Врач Тестовый; {tom:%d.%m.%Y} 09:48; Тестов Тест Тестович</p>
<label><input type="checkbox">{CANCEL_NOTICE} на прием</label><button onclick="document.getElementById('confirm').hidden=true;document.getElementById('success').hidden=false">Записаться</button></div>
<div id="success" hidden>Вы успешно записаны на прием к врачу.</div>
</body></html>'''
with sync_playwright() as pw:
    with launch(pw) as b:
        c=b.new_context()
        c.route("**/*",lambda r:r.fulfill(status=200,content_type="text/html;charset=utf-8",body=html))
        p=page(c)
        states=[]
        assert complete_booking(p,doc,stamp,profile,states.append)
        assert states==["pending","complete"],states
        print("PASS: synthetic booking, preference, time window, success state")
        p.close()
        bad=c.new_page()
        c.unroute("**/*")
        c.route("**/*",lambda r:r.fulfill(status=200,content_type="text/html;charset=utf-8",body=html.replace("09:48; Тестов","10:48; Тестов")))
        states=[]
        try:
            complete_booking(bad,doc,stamp,profile,states.append)
        except RuntimeError as e:
            assert "Не удалось подтвердить" in str(e),e
        else:
            raise AssertionError("incorrect time was accepted")
        assert states==[]
        print("PASS: mismatched final summary blocks booking")
        bad.close()
