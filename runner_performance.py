"""
Runner performance report - per runner, for a date range (read-only).

POST /runner-performance  {from: "yyyy-mm-dd", to: "yyyy-mm-dd"}   (at most 93 days)

Per runner (the customer's runners with any task, attendance or travel in the range):
  days_worked   distinct runner_attendance dates (check-in), else distinct task dates
  tasks         tasks given to the runner; tasks_done = live_status Completed
  stops_done    task_locations Completed / Collected / Delivered
  timed_stops   stops with a Reached time and a scheduled time
  on_time_pct   of timed_stops, reached no later than 15 min after the scheduled time
  avg_late_min  mean lateness (0 when early) over timed_stops
  planned_km    runner_stop_travel straight line x 1.3 (road estimate)
  actual_km     runner_stop_travel actual_distance_m (GPS path) - only legs the new app tracked
  mismatch      finished tasks where packets collected != packets delivered
  cities        the runner's serving cities [{id, name}] (Add / Edit Runner), for the
                city filter and the By city tab; on_time and late_sum are the raw
                counts behind on_time_pct / avg_late_min so cities add up exactly

The numbers fill only as runners use the app (Reached times, tracking). Nothing is written.
"""

from datetime import date as date_cls, datetime

from flask import Blueprint, jsonify, request

import db_pool
from runner_features import feature_off_response, feature_on

from runner_task_assignment import (
    IST, ROAD_FACTOR, customer_id_from_token, hm_to_min, runner_name,
)

bp = Blueprint('runner_performance', __name__)

ON_TIME_MIN = 15
DONE = ('completed', 'collected', 'delivered')


def serving_cities(r):
    """The runner's serving cities as [{id, name}], from runners.serving_city_id
    ("5,6,") and service_city_name ("Kolkata,Howrah,"), paired by position."""
    ids = [x.strip().replace('null', '') for x in str(r.get('serving_city_id') or '').split(',')]
    names = [x.strip() for x in str(r.get('service_city_name') or '').split(',')]
    out, seen = [], set()
    for i, cid in enumerate(ids):
        if cid.isdigit() and int(cid) > 0 and int(cid) not in seen:
            seen.add(int(cid))
            out.append({'id': int(cid), 'name': (names[i] if i < len(names) else '') or 'City #%s' % cid})
    return out


def performance(conn, customer_id, d_from, d_to):
    cur = conn.cursor()
    cur.execute(
        """select id, runner_code, first_name, last_name, status, serving_city_id, service_city_name
             from runners where client_id = %s and deletedAt is null""",
        (customer_id,),
    )
    runners = {int(r['id']): r for r in cur.fetchall()}

    rows = {}

    def row(rid):
        if rid not in rows:
            r = runners.get(rid) or {}
            rows[rid] = {
                'runner_id': rid, 'name': runner_name(r) if r else 'Runner #%s' % rid,
                'code': r.get('runner_code'), 'active': (r.get('status') or 'Active') == 'Active',
                'cities': serving_cities(r),
                'days_worked': 0, 'task_days': set(), 'tasks': 0, 'tasks_done': 0, 'stops_done': 0,
                'timed_stops': 0, 'on_time': 0, 'late_sum': 0.0, 'planned_m': 0.0, 'actual_m': 0.0,
                'tracked_legs': 0, 'mismatch': 0,
            }
        return rows[rid]

    # tasks + their stops in one round trip (Old: tasks, then stops in 1000-id chunks).
    # One row per stop; a task with no stops comes once with s_task_id NULL.
    cur.execute(
        """select t.id, t.runner_id, t.date, t.live_status,
                  l.task_id s_task_id, l.status s_status, l.scheduled_time, l.reached,
                  l.packet_collected, l.packet_delivered
             from tasks t
             left join task_locations l on l.task_id = t.id and l.deletedAt is null
            where t.client_id = %s and t.deletedAt is null and t.runner_id > 0
              and t.date between %s and %s""",
        (customer_id, d_from, d_to),
    )
    task_runner = {}
    task_done = set()
    packets = {}
    for s in cur.fetchall():
        tid = int(s['id'])
        rid = int(s['runner_id'])
        if tid not in task_runner:  # first row of this task
            task_runner[tid] = rid
            r = row(rid)
            r['tasks'] += 1
            r['task_days'].add(str(s['date']))
            if (s.get('live_status') or '') == 'Completed':
                r['tasks_done'] += 1
                task_done.add(tid)
        if s.get('s_task_id') is None:
            continue
        r = rows[rid]
        if (s.get('s_status') or '').strip().lower() in DONE:
            r['stops_done'] += 1
        sched = hm_to_min(s.get('scheduled_time'))
        if s.get('reached') and sched is not None:
            reached = s['reached'].hour * 60 + s['reached'].minute
            late = max(0, reached - sched)
            r['timed_stops'] += 1
            r['late_sum'] += late
            if reached <= sched + ON_TIME_MIN:
                r['on_time'] += 1
        p = packets.setdefault(tid, [0, 0])
        p[0] += int(s.get('packet_collected') or 0)
        p[1] += int(s.get('packet_delivered') or 0)
    for tid, (c, d) in packets.items():
        if tid in task_done and c != d:
            rows[task_runner[tid]]['mismatch'] += 1

    # attendance days + tracked travel in one round trip (Old: two queries)
    try:
        cur.execute(
            """select 'att' k, runner_id, count(distinct date) n, null s, null a
                 from runner_attendance
                where customer_id = %s and deleted_at is null and clock_in_time is not null
                  and date between %s and %s group by runner_id
               union all
               select 'trv' k, runner_id, count(*) n, sum(straight_distance_m) s, sum(actual_distance_m) a
                 from runner_stop_travel
                where client_id = %s and reached_at is not null and actual_distance_m is not null
                  and reached_at >= %s and reached_at < %s + interval 1 day group by runner_id""",
            (customer_id, d_from, d_to, customer_id, d_from, d_to),
        )
        for t in cur.fetchall():
            r = row(int(t['runner_id']))
            if t['k'] == 'att':
                r['days_worked'] = int(t['n'])
            else:
                r['planned_m'] = float(t['s'] or 0) * ROAD_FACTOR
                r['actual_m'] = float(t['a'] or 0)
                r['tracked_legs'] = int(t['n'] or 0)
    except Exception as e:  # noqa: BLE001 - table missing on an old DB
        print('runner-performance attendance / travel skipped:', repr(e))

    out = []
    for r in rows.values():
        days = r['days_worked'] or len(r['task_days'])
        planned_km = round(r['planned_m'] / 1000.0, 1) if r['tracked_legs'] else None
        actual_km = round(r['actual_m'] / 1000.0, 1) if r['tracked_legs'] else None
        out.append({
            'runner_id': r['runner_id'], 'name': r['name'], 'code': r['code'], 'active': r['active'],
            'cities': r['cities'], 'on_time': r['on_time'], 'late_sum': round(r['late_sum']),
            'days_worked': days, 'days_from': 'attendance' if r['days_worked'] else 'tasks',
            'tasks': r['tasks'], 'tasks_done': r['tasks_done'], 'stops_done': r['stops_done'],
            'timed_stops': r['timed_stops'],
            'on_time_pct': round(100.0 * r['on_time'] / r['timed_stops']) if r['timed_stops'] else None,
            'avg_late_min': round(r['late_sum'] / r['timed_stops']) if r['timed_stops'] else None,
            'planned_km': planned_km, 'actual_km': actual_km, 'tracked_legs': r['tracked_legs'],
            'extra_pct': round(100.0 * (actual_km - planned_km) / planned_km) if planned_km else None,
            'mismatch': r['mismatch'],
        })
    out.sort(key=lambda x: (-x['tasks_done'], x['name']))

    def total(k):
        return sum(x[k] or 0 for x in out)
    timed = total('timed_stops')
    on_time = sum(round((x['on_time_pct'] or 0) * x['timed_stops'] / 100.0) for x in out)
    pk, ak = total('planned_km'), total('actual_km')
    return {
        'from': d_from, 'to': d_to, 'rows': out,
        'totals': {
            'tasks': total('tasks'), 'tasks_done': total('tasks_done'), 'stops_done': total('stops_done'),
            'timed_stops': timed, 'on_time_pct': round(100.0 * on_time / timed) if timed else None,
            'extra_pct': round(100.0 * (ak - pk) / pk) if pk else None, 'mismatch': total('mismatch'),
        },
    }


@bp.route('/runner-performance', methods=['POST'])
def runner_performance():
    customer_id, err = customer_id_from_token()
    if err:
        return jsonify({'success': False, 'message': err}), 401
    if not feature_on(customer_id, 'runner_performance_feature'):
        return feature_off_response('runner_performance_feature')
    body = request.get_json(silent=True) or {}
    try:
        d_from = date_cls.fromisoformat(str(body.get('from') or ''))
        d_to = date_cls.fromisoformat(str(body.get('to') or ''))
    except ValueError:
        return jsonify({'success': False, 'message': 'from and to must be yyyy-mm-dd'}), 422
    if d_to < d_from or (d_to - d_from).days > 93:
        return jsonify({'success': False, 'message': 'Pick at most 93 days, from before to'}), 422
    try:
        conn = db_pool.runner_conn()  # kept open (Old: runner_db() per request, ~1.3 s)
        return jsonify({'success': True, 'data': performance(conn, customer_id, d_from.isoformat(), d_to.isoformat())})
    except Exception as e:  # noqa: BLE001
        print('runner-performance failed:', repr(e))
        db_pool.drop()
        return jsonify({'success': False, 'message': 'Could not build the report'}), 500
