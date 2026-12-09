"""SQLiteで確認と更新をひと続きに行う。"""
from contextlib import contextmanager

from . import db


@contextmanager
def sqlite_transaction(*, write):
    # 読み取りを揃え、書き込みでは検証と保存の間に別の更新を挟ませない。
    try:
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield
    finally:
        db.session.rollback()
