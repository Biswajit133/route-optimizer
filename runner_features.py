"""
Runner AI tools, one switch per customer: hsc.customers.<column> = 1 (2026-12-16).
SQL: hscphlebobackend/runner/sql/2026-12-16_runner_ai_features_hsc.sql. Column missing
or any DB error = off, the same as the CRM, which hides the feature until it is on.
"""

import time

from flask import jsonify

import db_pool

COLUMNS = {
    'runner_delay_alert_feature': 'Delay alert',
    'runner_plan_check_feature': 'Plan check',
    'runner_move_tasks_feature': 'Move tasks',
    'runner_performance_feature': 'Performance report',
}


_cache = {}  # (customer_id, column) -> (on, time read)
CACHE_SECONDS = 60


def feature_on(customer_id, column):
    """Old: opened a new connection to the hsc DB on every call (~1.5 s). Now reads
    `<hsc>`.customers through the kept-open runner connection (same DB host) and keeps
    the answer for 60 s, so a console switch takes effect within a minute."""
    if column not in COLUMNS:
        return False
    key = (int(customer_id or 0), column)
    hit = _cache.get(key)
    if hit and time.time() - hit[1] < CACHE_SECONDS:
        return hit[0]
    try:
        conn = db_pool.runner_conn()
        with conn.cursor() as cur:
            cur.execute(
                'select `%s` v from `%s`.customers where id = %%s' % (column, db_pool.main_db_name()),
                (customer_id,),
            )
            row = cur.fetchone()
        on = bool(row and int(row['v'] or 0) == 1)
    except Exception as e:  # noqa: BLE001 - missing column / DB down = off
        print('runner feature check (%s) failed: %r' % (column, e))
        db_pool.drop()
        return False  # not cached: try again next call
    _cache[key] = (on, time.time())
    return on


def feature_off_response(column):
    return jsonify({'success': False, 'feature': column,
                    'message': '%s is not turned on for this lab.' % COLUMNS.get(column, 'This feature')}), 403
