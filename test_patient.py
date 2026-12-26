import main as m
import io, contextlib, stat
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
with TemporaryDirectory() as temp:
    m.PRIVATE=Path(temp)/"private"
    m.PATIENT=m.PRIVATE/"patient.json"
    m.LOGFILE=m.PRIVATE/"monitor.log"
    m.configure_logging()
    out=io.StringIO()
    inputs=["","Тестов","Иван","","31.02.1990","01.02.1990","ошибка","test@example.invalid","+79990000000","2","Пётр","","да"]
    with patch("builtins.input",side_effect=inputs),contextlib.redirect_stdout(out):
        m.setup_patient()
    assert m.load_private(m.PATIENT)["fields"]["firstName"]=="Пётр"
    assert "1. Фамилия: Тестов" in out.getvalue()
    assert "2. Имя: Пётр" in out.getvalue()
    before=m.PATIENT.read_bytes()
    with patch("builtins.input",side_effect=["Другой","Тест","","01.01.1990","","","q"]),contextlib.redirect_stdout(io.StringIO()):
        m.setup_patient()
    assert m.PATIENT.read_bytes()==before
    log=m.LOGFILE.read_text()
    assert "Профиль пациента сохранён" in log
    assert "Тестов" not in log and "79990000000" not in log and "test@example.invalid" not in log
    assert stat.S_IMODE(m.LOGFILE.stat().st_mode)==0o600
    assert stat.S_IMODE(m.PATIENT.stat().st_mode)==0o600
    for handler in m.LOG.handlers: handler.close()
    print("PASS: visible input, per-field validation, edit, cancel, logging without patient data and 600 permissions")
