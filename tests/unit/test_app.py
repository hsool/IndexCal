import pytest
from indexcal import create_app


def test_missing_secret(tmp_path, monkeypatch):
    monkeypatch.delenv('SECRET_KEY', raising=False)
    with pytest.raises(RuntimeError, match='SECRET_KEY'):
        create_app({'DATA_DIR': tmp_path})


def test_health(tmp_path):
    app = create_app({'SECRET_KEY': 'test', 'DATA_DIR': tmp_path, 'TESTING': True})
    assert app.test_client().get('/healthz').json == {'status': 'ok'}
