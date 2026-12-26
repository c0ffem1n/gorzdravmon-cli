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
        assert m.setup_patient() is True
    assert m.load_private(m.PATIENT)["fields"]["firstName"]=="Пётр"
    assert "1. Фамилия: Тестов" in out.getvalue()
    assert "2. Имя: Пётр" in out.getvalue()
    before=m.PATIENT.read_bytes()
    with patch("builtins.input",side_effect=["Другой","Тест","","01.01.1990","","","q"]),contextlib.redirect_stdout(io.StringIO()):
        assert m.setup_patient() is False
    assert m.PATIENT.read_bytes()==before
    log=m.LOGFILE.read_text()
    assert "Профиль пациента сохранён" in log
    assert "Тестов" not in log and "79990000000" not in log and "test@example.invalid" not in log
    assert stat.S_IMODE(m.LOGFILE.stat().st_mode)==0o600
    assert stat.S_IMODE(m.PATIENT.stat().st_mode)==0o600
    for handler in m.LOG.handlers: handler.close()
    print("PASS: visible input, per-field validation, edit, cancel, logging without patient data and 600 permissions")

# Test the CLI entry point with a synthetic config; no browser traffic.
from unittest.mock import MagicMock
with TemporaryDirectory() as temp:
    m.PRIVATE=Path(temp)/"private"
    m.PATIENT=m.PRIVATE/"patient.json"
    m.LOGFILE=m.PRIVATE/"monitor.log"
    m.BOOKING_STATE=m.PRIVATE/"booking-state.json"
    cfg={"doctors":[{"windows":[{"date":"2099-01-01"}]}]}
    browser=MagicMock()
    def save():
        m.write_private(m.PATIENT, {"fields":{}})
        return True
    with patch.object(m,"load_config",return_value=cfg), patch.object(m,"sync_playwright") as pw, patch.object(m,"isolated_browser") as ib, patch.object(m,"auto_monitor",return_value=0) as monitor, patch.object(m,"setup_patient",side_effect=save) as setup:
        ib.return_value.__enter__.return_value=browser
        with patch("sys.argv",["main.py","--auto-book","--russian-ca"]):
            assert m.main()==0
            setup.assert_called_once()
            monitor.assert_called_once()
            setup.reset_mock(); monitor.reset_mock()
            assert m.main()==0
            setup.assert_not_called(); monitor.assert_called_once()
        setup.reset_mock(); monitor.reset_mock(); setup.side_effect=None; setup.return_value=False
        with patch("sys.argv",["main.py","--auto-book","--patient-setup","--russian-ca"]):
            assert m.main()==1
            setup.assert_called_once(); monitor.assert_not_called()
    for handler in m.LOG.handlers: handler.close()
    print("PASS: one-step auto start, saved-profile reuse, cancelled editing stops booking")
