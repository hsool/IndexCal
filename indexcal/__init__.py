from pathlib import Path
import os

from flask import Flask, jsonify
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

csrf = CSRFProtect()


def create_app(config=None):
    app = Flask(__name__)
    data_dir = Path(os.environ.get('DATA_DIR', './data')).resolve()
    app.config.from_mapping(
        DATA_DIR=data_dir,
        SECRET_KEY=os.environ.get('SECRET_KEY'),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', '1') == '1',
        TRUSTED_HOSTS=[host.strip() for host in os.environ.get('TRUSTED_HOSTS', '').split(',') if host.strip()] or None,
        WRITE_GRANT_TTL_SECONDS=int(os.environ.get('WRITE_GRANT_TTL_SECONDS', '28800')),
        MAX_CONTENT_LENGTH=21 * 1024 * 1024,
        MAX_FORM_PARTS=200,
        MAX_FILES=20,
        MAX_BATCH_ITEMS=500,
        MAX_FILE_BYTES=2 * 1024 * 1024,
        MAX_BATCH_BYTES=20 * 1024 * 1024,
        MAX_ROWS=20000,
        MANIFEST_SLOT_RECEIVE_SECONDS=300,
        MANIFEST_SLOT_LEASE_SECONDS=300,
    )
    if config:
        app.config.update(config)
    if not app.config['SECRET_KEY']:
        raise RuntimeError('SECRET_KEY must be configured')
    Path(app.config['DATA_DIR']).mkdir(parents=True, exist_ok=True)
    csrf.init_app(app)

    from .db import init_db, db_session
    from .auth import configure_operator_password
    from .models import Company
    from .notebook import BATCH_MEMO_LIMIT
    from .services import (
        backfill_experimental_indices,
        recover_expired_manifest_attempts,
    )
    from .routes import bp
    from .validation_routes import bp as validation_bp
    init_db(app)
    app.jinja_env.globals['batch_memo_limit'] = BATCH_MEMO_LIMIT
    app.register_blueprint(bp)
    app.register_blueprint(validation_bp)
    with app.app_context():
        configure_operator_password(os.environ.get('OPERATOR_PASSWORD'))
        recover_expired_manifest_attempts()
        backfill_experimental_indices()

    @app.get('/healthz')
    def health():
        try:
            with db_session() as db:
                db.execute(select(Company.id).limit(1))
        except SQLAlchemyError:
            return jsonify(status='unavailable'), 503
        return jsonify(status='ok')

    return app
