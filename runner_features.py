"""
Runner AI tools, one switch per customer: hsc.customers.<column> = 1 (2026-12-16).
SQL: hscphlebobackend/runner/sql/2026-12-16_runner_ai_features_hsc.sql. Column missing
or any DB error = off, the same as the CRM, which hides the feature until it is on.
"""

import os

import pymysql
from flask import jsonify

COLUMNS = {
    'runner_delay_alert_feature': 'Delay alert',
    'runner_plan_check_feature': 'Plan check',
    'runner_move_tasks_feature': 'Move tasks',
    'runner_performance_feature': 'Performance report',
}


def feature_on(customer_id, column):
    if column not in COLUMNS:
        return False
    conn = None
    try:
        conn = pymysql.connect(
            host=os.environ['DB_HOST'], port=int(os.environ.get('DB_PORT', 3306)),
            user=os.environ['DB_USER'], password=os.environ['DB_PASSWORD'],
            database=os.environ['DB_NAME'], cursorclass=pymysql.cursors.DictCursor, connect_timeout=10,
        )
        with conn.cursor() as cur:
            cur.execute('select `%s` v from customers where id = %%s' % column, (customer_id,))
            row = cur.fetchone()
        return bool(row and int(row['v'] or 0) == 1)
    except Exception as e:  # noqa: BLE001 - missing column / DB down = off
        print('runner feature check (%s) failed: %r' % (column, e))
        return False
    finally:
        if conn:
            conn.close()


def feature_off_response(column):
    return jsonify({'success': False, 'feature': column,
                    'message': '%s is not turned on for this lab.' % COLUMNS.get(column, 'This feature')}), 403
