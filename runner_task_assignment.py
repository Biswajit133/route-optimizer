"""
Runner task suggestions - which runner should take each unassigned task of a day.

POST /runner-task-suggest   {date: "yyyy-mm-dd", task_ids?: [..], max_per_runner?: 4, today?: "yyyy-mm-dd",
                             include_assigned?: false, exclude_runner_ids?: [..], max_options?: 8}

include_assigned (with task_ids): also suggest for those tasks when they already
have a runner (Assign modal reassign, Move tasks). Such a task is taken out of
its runner's day first, so it is not counted twice.
exclude_runner_ids: never suggest these runners (Move tasks: the runner being
relieved), and their tasks named in task_ids leave their day.
from_runner_id (Move tasks): task_ids = that runner's open tasks of the date,
include_assigned on, and the runner excluded.

Only suggests: nothing is written. The CRM shows the answer in a popup, the user
may change any row, and the CRM assigns the confirmed rows through the runner
task service's own task/assign-task API.

How a runner is picked (no Google call anywhere - straight-line km only):
  1. Candidates for a task: the customer's active runners who serve the task's
     city (runner_cities, or the serving_city_id list), have a roster row for
     that weekday and no approved leave on that date. Nobody? Runners of other
     cities who are rostered and not on leave are offered instead (fallback),
     and the row comes back unticked so the user checks it.
  2. Tasks are handled in start-time order (tasks without a time last). For
     each candidate the engine knows where the runner is free from: the end of
     the runner's last task before this one (already assigned, or suggested a
     moment ago), else the runner's start point - live GPS when the date is
     today and the fix is at most 15 min old, else the home pin
     (runner_home_geo), else the last GPS point ever seen.
  3. Travel = km x 1.3 at 25 km/h; a task lasts its legs at that speed plus
     5 min per stop. A runner fits when
        free-from + travel to the first stop + 10 min buffer <= task start
     Up to 10 min late is a warning; more is a time clash. The runner's next
     booked task is checked the same way.
  4. Score (lower is better): km + 3 per task already held + lateness +
     clash / over-limit / outside-roster penalties - a bonus for having run
     the same route template in the last 30 days. Best one is suggested, its
     day is updated, then the next task.

The limit per runner (max_per_runner, default 4) is soft: going over it only
costs score and shows a warning.

DB: reads hsc_runner (RUNNER_DB_NAME, same host/user/password as DB_*).
Times in hsc_runner are written by Sequelize at +05:30, so "how old is this
GPS fix" is measured against IST now.
"""

import math
import os
import re
from datetime import datetime, timedelta, timezone, date as date_cls

import jwt
import pymysql
from dotenv import load_dotenv
import db_pool
from flask import Blueprint, jsonify, request

from runner_features import feature_off_response, feature_on

load_dotenv()

bp = Blueprint('runner_task_assignment', __name__)

IST = timezone(timedelta(hours=5, minutes=30))
ROAD_FACTOR = 1.3          # straight line -> road km
SPEED_KMPH = 25.0
STOP_MIN = 5               # time spent at each stop
BUFFER_MIN = 10            # gap kept between two tasks
LATE_OK_MIN = 10           # later than this = time clash
LIVE_MAX_AGE_MIN = 15
DEFAULT_CAP = 4
UNKNOWN_KM = 15.0          # distance assumed when we cannot measure it
MAX_OPTIONS = 8
WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']


# ---------------------------------------------------------------- helpers

def runner_db():
    return pymysql.connect(
        host=os.environ['DB_HOST'],
        port=int(os.environ.get('DB_PORT', 3306)),
        user=os.environ['DB_USER'],
        password=os.environ['DB_PASSWORD'],
        database=os.environ.get('RUNNER_DB_NAME', 'hsc_runner'),
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=15,
    )


def customer_id_from_token():
    """customer_id from the caller's CRM JWT (same secret as the other
    blueprints). Returns (customer_id, error)."""
    secret = os.environ.get('JWT_SECRET')
    if not secret:
        return None, 'JWT_SECRET is not configured on this service'
    header = request.headers.get('Authorization', '')
    if header[:7].lower() != 'bearer ':
        return None, 'Token is required'
    try:
        claims = jwt.decode(header[7:].strip(), secret, algorithms=['HS256'], options={'verify_sub': False})  # CRM tokens carry a numeric sub
    except jwt.ExpiredSignatureError:
        return None, 'Token has expired'
    except jwt.InvalidTokenError:
        return None, 'Token is invalid'
    customer_id = claims.get('customer_id')
    if not customer_id:
        return None, 'Token carries no customer_id'
    try:
        return int(customer_id), None
    except (TypeError, ValueError):
        return None, 'Token carries no customer_id'


def point(lat, lng):
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if lat == 0 and lng == 0:
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return (lat, lng)


def km_between(a, b):
    if not a or not b:
        return None
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = p2 - p1
    dl = math.radians(b[1] - a[1])
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(x), math.sqrt(1 - x))


def drive_min(km):
    return 0 if km is None else km * ROAD_FACTOR / SPEED_KMPH * 60


def hm_to_min(value):
    """'7:50', '07:50', '07:50:00', '7:50 AM' -> minutes after midnight."""
    if value is None:
        return None
    m = re.match(r'^\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp][Mm])?\s*$', str(value))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    ap = (m.group(3) or '').lower()
    if ap == 'pm' and h < 12:
        h += 12
    if ap == 'am' and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


def min_to_hm(value):
    if value is None:
        return None
    value = int(round(value))
    value = max(0, min(value, 24 * 60 - 1))
    return '%02d:%02d' % (value // 60, value % 60)


def parse_ids(value):
    out = []
    for v in value or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


def placeholders(n):
    return ','.join(['%s'] * n)


def runner_name(r):
    return ('%s %s' % (r.get('first_name') or '', r.get('last_name') or '')).strip() or r.get('runner_code') or ('#%s' % r['id'])


# ---------------------------------------------------------------- reading

def load_tasks(cur, customer_id, day):
    cur.execute(
        """select id, task_code, task_number, task_type, city_id, runner_id, tour_id, tour_name,
                  start_time, plan_by_time, live_status
             from tasks
            where client_id = %s and date = %s and deletedAt is null
              and (status is null or status <> 'Inactive')""",
        (customer_id, day),
    )
    return cur.fetchall()


def load_stops(cur, task_ids):
    stops = {}
    if not task_ids:
        return stops
    cur.execute(
        'select task_id, lat, `long` as lng, scheduled_time, location_code, address, location_address, status '
        'from task_locations where deletedAt is null and task_id in (%s) '
        'order by task_id, traversal_priority, id' % placeholders(len(task_ids)),
        task_ids,
    )
    for row in cur.fetchall():
        stops.setdefault(int(row['task_id']), []).append(row)
    return stops


def load_runners(cur, customer_id):
    cur.execute(
        """select id, runner_code, first_name, last_name, serving_city_id
             from runners
            where client_id = %s and deletedAt is null and (status is null or status = 'Active')""",
        (customer_id,),
    )
    runners = {int(r['id']): r for r in cur.fetchall()}
    if not runners:
        return runners
    ids = list(runners)
    for r in runners.values():
        r['cities'] = set(int(c) for c in re.findall(r'\d+', r.get('serving_city_id') or ''))
    cur.execute(
        'select runner_id, city_id from runner_cities where deletedAt is null '
        "and (status is null or status = 'Active') and runner_id in (%s)" % placeholders(len(ids)),
        ids,
    )
    for row in cur.fetchall():
        runners[int(row['runner_id'])]['cities'].add(int(row['city_id']))
    return runners


def load_rosters(cur, customer_id, weekday):
    """runner_id -> (shift start min, shift end min) for that weekday."""
    cur.execute(
        "select runner_id, start_time, end_time from rosters "
        "where client_id = %s and deletedAt is null and day = %s",
        (customer_id, weekday),
    )
    out = {}
    for row in cur.fetchall():
        if not (row.get('start_time') or '').strip():
            continue
        out[int(row['runner_id'])] = (hm_to_min(row['start_time']), hm_to_min(row['end_time']))
    return out


def load_leaves(cur, customer_id, day):
    cur.execute(
        """select runner_id from leaves
            where client_id = %s and deletedAt is null and is_approved = 'Approved'
              and (status is null or status = 'Active')
              and date(from_date) <= %s and date(to_date) >= %s""",
        (customer_id, day, day),
    )
    return set(int(r['runner_id']) for r in cur.fetchall())


def load_homes(cur, customer_id):
    cur.execute('select runner_id, lat, lng from runner_home_geo where client_id = %s', (customer_id,))
    out = {}
    for row in cur.fetchall():
        p = point(row['lat'], row['lng'])
        if p:
            out[int(row['runner_id'])] = p
    return out


def load_last_gps(cur, customer_id, runner_ids):
    """runner_id -> (point, createdAt) of the newest fix in the last 30 days."""
    if not runner_ids:
        return {}
    cur.execute(
        'select g.runner_id, g.lat, g.`long` as lng, g.createdAt from runner_gps g '
        'join (select runner_id, max(id) id from runner_gps '
        '       where client_id = %%s and createdAt >= %%s and runner_id in (%s) group by runner_id) x '
        '  on x.id = g.id' % placeholders(len(runner_ids)),
        [customer_id, (datetime.now(IST) - timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S')] + list(runner_ids),
    )
    out = {}
    for row in cur.fetchall():
        p = point(row['lat'], row['lng'])
        if p:
            out[int(row['runner_id'])] = (p, row['createdAt'])
    return out


def load_route_history(cur, customer_id, tour_ids, day):
    """(runner_id, tour_id) -> times run in the 30 days before the date."""
    if not tour_ids:
        return {}
    start = (datetime.strptime(day, '%Y-%m-%d') - timedelta(days=30)).strftime('%Y-%m-%d')
    cur.execute(
        'select runner_id, tour_id, count(*) n from tasks '
        'where client_id = %%s and deletedAt is null and runner_id > 0 '
        'and date >= %%s and date < %%s and tour_id in (%s) group by runner_id, tour_id' % placeholders(len(tour_ids)),
        [customer_id, start, day] + list(tour_ids),
    )
    return {(int(r['runner_id']), int(r['tour_id'])): int(r['n']) for r in cur.fetchall()}


def load_route_points(cur, customer_id, task_ids, tour_ids):
    """Saved start / end from the Optimise route popup (route_start_end).
    ('task', id) or ('tour', id) -> row. Missing table = nothing saved."""
    out = {}
    pairs = [('task', task_ids), ('tour', tour_ids)]
    try:
        for kind, ids in pairs:
            ids = list(set(ids))
            if not ids:
                continue
            cur.execute(
                'select * from route_start_end where client_id = %%s and owner_type = %%s and owner_id in (%s)'
                % placeholders(len(ids)),
                [customer_id, kind] + ids,
            )
            for r in cur.fetchall():
                out[(kind, int(r['owner_id']))] = r
    except pymysql.err.ProgrammingError as e:  # table not created yet
        print('route_start_end read skipped:', repr(e))
        return {}
    return out


def route_points_for(task, saved):
    """The task's own saved start / end, else its template's."""
    return saved.get(('task', int(task['id']))) or (saved.get(('tour', int(task['tour_id']))) if task.get('tour_id') else None)


# ---------------------------------------------------------------- planning

def task_shape(task, stops, rp=None):
    """start (min or None), duration (min), first/last point, stop count.

    rp = saved start / end (route_start_end). A fixed start (homebase / custom) is where the
    runner must be at the start time; the drive from it to the first stop is part of the task.
    A fixed end (homebase / custom) is where the runner is free from; the drive to it is part of
    the task. Runner home end depends on the runner, so evaluate() adds it. Runner home start
    and first stop / open / stop end need nothing extra: the runner goes to the first stop and
    is free at the last one.
    """
    pts = [point(s['lat'], s['lng']) for s in stops]
    first_pt = next((p for p in pts if p), None)
    last_pt = next((p for p in reversed(pts) if p), None)
    first_stop_pt, last_stop_pt = first_pt, last_pt

    rp = rp or {}
    start_type = rp.get('start_type') or 'first_stop'
    end_type = rp.get('end_type') or 'open'
    start_fixed = point(rp.get('start_lat'), rp.get('start_lng')) if start_type in ('homebase', 'custom') else None
    end_fixed = point(rp.get('end_lat'), rp.get('end_lng')) if end_type in ('homebase', 'custom') else None
    lead = drive_min(km_between(start_fixed, first_stop_pt)) if start_fixed and first_stop_pt else 0
    tail = drive_min(km_between(last_stop_pt, end_fixed)) if end_fixed and last_stop_pt else 0

    first_sched = next((hm_to_min(s.get('scheduled_time')) for s in stops if hm_to_min(s.get('scheduled_time')) is not None), None)
    if task.get('plan_by_time'):
        start = first_sched if first_sched is not None else hm_to_min(task.get('start_time'))
    else:
        start = hm_to_min(task.get('start_time'))
        if start is None:
            start = first_sched

    legs = 0.0
    prev = None
    for p in pts:
        if p and prev:
            legs += drive_min(km_between(prev, p))
        if p:
            prev = p
    duration = legs + STOP_MIN * max(len(stops), 1)
    shown_start = start

    # the time is at the first stop when stops are planned by time: be at a fixed start before it
    if start_fixed and start is not None and task.get('plan_by_time'):
        start = start - lead

    if task.get('plan_by_time') and start is not None:
        last_sched = None
        for s in stops:
            t = hm_to_min(s.get('scheduled_time'))
            if t is not None:
                last_sched = t
        if last_sched is not None:
            duration = max(duration, last_sched + STOP_MIN - (start + lead))

    duration += lead + tail

    return {
        'start': start,
        'shown_start': shown_start,
        'duration': duration,
        'end': None if start is None else start + duration,
        'first': start_fixed or first_pt,
        'last': end_fixed or last_pt,
        'last_stop': last_stop_pt,
        'stops': len(stops),
        'start_type': start_type if (start_type not in ('homebase', 'custom') or start_fixed) else 'first_stop',
        'start_name': (rp.get('start_name') or rp.get('start_address')) if start_fixed else None,
        'end_type': end_type if (end_type not in ('homebase', 'custom') or end_fixed) else 'open',
        'end_name': (rp.get('end_name') or rp.get('end_address')) if end_fixed else None,
        'end_home': end_type == 'runner_home',
    }


def runner_origin(rid, is_today, homes, gps, now_ist):
    """Where the runner starts the day: live / home / last seen / unknown."""
    g = gps.get(rid)
    if is_today and g and g[1]:
        age = (now_ist.replace(tzinfo=None) - g[1]).total_seconds() / 60.0
        if -5 <= age <= LIVE_MAX_AGE_MIN:
            return {'point': g[0], 'src': 'live', 'age_min': max(0, int(round(age)))}
    if rid in homes:
        return {'point': homes[rid], 'src': 'home'}
    if g:
        return {'point': g[0], 'src': 'last_seen', 'seen_at': g[1].strftime('%Y-%m-%d %H:%M') if g[1] else None}
    return {'point': None, 'src': 'unknown'}


def evaluate(rid, shape, day_plan, origin, shift, cap, history_n, now_min, home=None):
    """How well runner rid fits a task, given its day so far."""
    booked = day_plan['items']
    start = shape['start']

    prev = nxt = None
    if start is not None:
        for it in booked:
            if it['start'] is None:
                continue
            if it['start'] <= start and (prev is None or it['start'] >= prev['start']):
                prev = it
            if it['start'] > start and (nxt is None or it['start'] < nxt['start']):
                nxt = it
    else:
        timed = [it for it in booked if it['end'] is not None]
        prev = max(timed, key=lambda it: it['end']) if timed else None

    from_pt = prev['last'] if prev and prev.get('last') else origin['point']
    from_src = 'after_task' if prev and prev.get('last') else origin['src']
    km = km_between(from_pt, shape['first'])
    travel = drive_min(km if km is not None else UNKNOWN_KM)

    free_from = None
    if prev and prev.get('end') is not None:
        free_from = prev['end']
    elif shift and shift[0] is not None:
        free_from = shift[0]
    if now_min is not None:
        free_from = now_min if free_from is None else max(free_from, now_min)

    # a start time that has already passed today means "as soon as possible":
    # nobody can be on time, so lateness only counts the wait for a busy runner
    passed = start is not None and now_min is not None and start < now_min
    due = (now_min + travel) if passed else start

    late = 0.0
    arrive = None
    warnings = []
    if start is not None and free_from is not None:
        arrive = free_from + travel
        late = max(0.0, arrive + (BUFFER_MIN if prev and not passed else 0) - due)
    if start is None and free_from is not None:
        arrive = free_from + travel

    clash = None
    if start is not None and prev and late > LATE_OK_MIN:
        if passed:
            clash = 'busy on %s till ~%s' % (prev['code'], min_to_hm(prev['end']))
        else:
            clash = 'after %s (ends ~%s) reaches ~%s, this starts %s' % (
                prev['code'], min_to_hm(prev['end']), min_to_hm(arrive), min_to_hm(start))
    elif start is not None and not prev and not passed and shift and shift[0] is not None and start < shift[0]:
        warnings.append('Starts %s, before the shift (%s)' % (min_to_hm(start), min_to_hm(shift[0])))
    elif start is not None and late > LATE_OK_MIN:
        clash = 'cannot reach by %s (~%d min late)' % (min_to_hm(due), int(round(late)))
    elif late > 0:
        warnings.append('May be ~%d min late' % int(round(late)))

    # route ends at the runner's home: the drive home belongs to this task
    home_tail = 0
    free_at = shape['last']
    if shape.get('end_home') and home:
        home_tail = drive_min(km_between(shape.get('last_stop'), home)) if shape.get('last_stop') else 0
        free_at = home

    end = None
    if start is not None:
        end = max(due, arrive if arrive is not None else due) + shape['duration'] + home_tail
    elif arrive is not None:
        end = arrive + shape['duration'] + home_tail

    if nxt and end is not None and nxt['start'] is not None:
        gap = drive_min(km_between(free_at, nxt.get('first')) if free_at and nxt.get('first') else UNKNOWN_KM)
        if end + gap + BUFFER_MIN - nxt['start'] > LATE_OK_MIN and not clash:
            clash = 'this ends ~%s, %s starts %s' % (min_to_hm(end), nxt['code'], min_to_hm(nxt['start']))

    if shift and shift[1] is not None and end is not None and end > shift[1] + 15:
        warnings.append('Ends ~%s, after the shift (%s)' % (min_to_hm(end), min_to_hm(shift[1])))

    load_after = len(booked) + 1
    over = load_after > cap

    score = (km if km is not None else UNKNOWN_KM)
    score += 3 * len(booked)
    score += late * 0.8
    if clash:
        score += 60
    if over:
        score += 15 * (load_after - cap)
    if not shift:
        score += 25
    if shift and shift[1] is not None and end is not None and end > shift[1] + 15:
        score += 10
    score -= min(history_n, 10) * 0.5

    return {
        'score': round(score, 2),
        'km': None if km is None else round(km, 1),
        'from': from_src,
        'after_task': prev['code'] if prev and from_src == 'after_task' else None,
        'free_from': min_to_hm(free_from),
        'arrive_at': min_to_hm(arrive),
        'ends_at': min_to_hm(end),
        'late_min': int(round(late)),
        'clash': clash,
        'warnings': warnings,
        'over_cap': over,
        'load_after': load_after,
        'history': history_n,
        '_end': end,
        '_last': free_at,
    }


def suggest(conn, customer_id, day, task_ids, cap, today, include_assigned=False, exclude_ids=None,
            max_options=MAX_OPTIONS):
    cur = conn.cursor()
    tasks = load_tasks(cur, customer_id, day)
    stops = load_stops(cur, [int(t['id']) for t in tasks])
    runners = load_runners(cur, customer_id)
    weekday = WEEKDAYS[datetime.strptime(day, '%Y-%m-%d').weekday()]
    rosters = load_rosters(cur, customer_id, weekday)
    on_leave = load_leaves(cur, customer_id, day)
    homes = load_homes(cur, customer_id)
    gps = load_last_gps(cur, customer_id, list(runners))

    now_ist = datetime.now(IST)
    is_today = day == (today or now_ist.strftime('%Y-%m-%d'))
    now_min = now_ist.hour * 60 + now_ist.minute if is_today else None

    saved_points = load_route_points(cur, customer_id, [int(t['id']) for t in tasks],
                                     [int(t['tour_id']) for t in tasks if t.get('tour_id')])

    wanted = set(task_ids or [])
    moving = include_assigned and bool(wanted)
    exclude = set(exclude_ids or [])

    def shape_of(t):
        ss = stops.get(int(t['id']), [])
        # Move tasks: a running task is offered as its stops not started yet, from now
        if moving and int(t['id']) in wanted and (t.get('live_status') or '') == 'In progress':
            left = [x for x in ss if (x.get('status') or '').strip().lower() == 'not started']
            sh = task_shape(dict(t, plan_by_time=0, start_time=None), left or ss, None)
            sh['start'] = sh['shown_start'] = now_min
            sh['end'] = None if now_min is None else now_min + sh['duration']
            sh['moving_left'] = len(left)
            return sh
        return task_shape(t, ss, route_points_for(t, saved_points))

    shapes = {int(t['id']): shape_of(t) for t in tasks}

    def code_of(t):
        return t.get('task_code') or t.get('task_number') or ('#%s' % t['id'])

    plans = {rid: {'items': []} for rid in runners}
    for t in tasks:
        rid = int(t['runner_id'] or 0)
        if moving and int(t['id']) in wanted:
            continue  # being (re)assigned: not part of anyone's day yet
        if rid in plans:
            s = shapes[int(t['id'])]
            last = homes.get(rid) if s['end_home'] and homes.get(rid) else s['last']
            plans[rid]['items'].append({'task_id': int(t['id']), 'code': code_of(t), 'start': s['start'],
                                        'end': s['end'], 'first': s['first'], 'last': last})
    base_load = {rid: len(p['items']) for rid, p in plans.items()}

    open_tasks = [t for t in tasks
                  if (moving or not int(t['runner_id'] or 0))
                  and (t.get('live_status') or '') not in ('Completed', 'Cancelled')]
    if wanted:
        open_tasks = [t for t in open_tasks if int(t['id']) in wanted]

    tour_ids = list(set(int(t['tour_id']) for t in open_tasks if t.get('tour_id')))
    history = load_route_history(cur, customer_id, tour_ids, day)

    origins = {rid: runner_origin(rid, is_today, homes, gps, now_ist) for rid in runners}
    available = [rid for rid in runners if rid not in on_leave and rid not in exclude]

    # timed tasks first, by start; untimed after
    open_tasks.sort(key=lambda t: (shapes[int(t['id'])]['start'] is None,
                                   shapes[int(t['id'])]['start'] or 0, int(t['id'])))

    rows = []
    for t in open_tasks:
        tid = int(t['id'])
        shape = shapes[tid]
        city = int(t['city_id'] or 0)

        in_city = [rid for rid in available if city in runners[rid]['cities']]
        in_city_rostered = [rid for rid in in_city if rid in rosters]
        note = None
        fallback = False
        pool = in_city_rostered
        if not pool:
            fallback = True
            city_total = len([rid for rid in runners if city in runners[rid]['cities'] and rid not in exclude])
            leave_n = len([rid for rid in runners
                           if city in runners[rid]['cities'] and rid in on_leave and rid not in exclude])
            if not city_total:
                note = 'No runner serves this city.'
            elif leave_n == city_total:
                note = 'All %d runner(s) of this city are on leave.' % city_total
            else:
                note = 'No runner of this city is rostered on %s.' % weekday.capitalize()
            pool = [rid for rid in available if rid in rosters] or available
            note += ' Suggested from outside, please check.'

        options = []
        for rid in pool:
            hist = history.get((rid, int(t['tour_id']))) if t.get('tour_id') else 0
            ev = evaluate(rid, shape, plans[rid], origins[rid], rosters.get(rid), cap, hist or 0, now_min, homes.get(rid))
            o = origins[rid]
            options.append({
                'runner_id': rid,
                'name': runner_name(runners[rid]),
                'code': runners[rid].get('runner_code'),
                'outside_city': city not in runners[rid]['cities'],
                'rostered': rid in rosters,
                'src': ev['from'] if ev['from'] == 'after_task' else o['src'],
                'src_age_min': o.get('age_min'),
                'seen_at': o.get('seen_at'),
                **{k: v for k, v in ev.items() if not k.startswith('_')},
                '_end': ev['_end'],
                '_last': ev['_last'],
            })
        options.sort(key=lambda x: (x['score'], x['name']))

        best = options[0] if options else None
        if best:
            plans[best['runner_id']]['items'].append({
                'task_id': tid, 'code': code_of(t), 'start': shape['start'], 'end': best['_end'],
                'first': shape['first'], 'last': best['_last'],
            })
        for o in options:
            o.pop('_end', None)
            o.pop('_last', None)

        rows.append({
            'task_id': tid,
            'code': code_of(t),
            'name': t.get('tour_name') or '',
            'task_type': t.get('task_type'),
            'current_runner_id': int(t['runner_id'] or 0) or None,
            'live_status': t.get('live_status'),
            'city_id': city,
            'start_time': min_to_hm(shape['shown_start']),
            'route_start': {'type': shape['start_type'], 'name': shape['start_name']},
            'route_end': {'type': shape['end_type'], 'name': shape['end_name']},
            'start_passed': shape['start'] is not None and now_min is not None and shape['start'] < now_min,
            'stops': shape['stops'],
            'stops_left': shape.get('moving_left'),
            'no_map': shape['first'] is None,
            'suggested_runner_id': best['runner_id'] if best else None,
            'fallback': fallback,
            'note': note,
            'options': options[:max_options],
        })

    rows.sort(key=lambda r: (r['start_time'] is None, r['start_time'] or '', r['task_id']))
    return {
        'date': day,
        'is_today': is_today,
        'max_per_runner': cap,
        'runners': [{'runner_id': rid, 'name': runner_name(runners[rid]), 'base_load': base_load[rid],
                     'on_leave': rid in on_leave, 'rostered': rid in rosters} for rid in runners],
        'tasks': rows,
        'counts': {
            'tasks': len(rows),
            'suggested': len([r for r in rows if r['suggested_runner_id'] and not r['fallback']]),
            'needs_check': len([r for r in rows if r['fallback'] or not r['suggested_runner_id']]),
        },
    }


# ---------------------------------------------------------------- day check

def load_tour_runners(cur, customer_id, tour_ids):
    """tour_id -> template runner_id (for "template runner is on leave")."""
    if not tour_ids:
        return {}
    cur.execute(
        'select id, runner_id from tours where client_id = %%s and id in (%s)' % placeholders(len(tour_ids)),
        [customer_id] + list(tour_ids),
    )
    return {int(r['id']): int(r['runner_id'] or 0) for r in cur.fetchall()}


def day_check(conn, customer_id, day):
    """What is wrong with a day's plan: runner on leave, no runner, time clash, not rostered.

    Read-only. Every open task (not Completed / Cancelled) is checked once; a task is
    listed under its first problem only.
    """
    cur = conn.cursor()
    tasks = [t for t in load_tasks(cur, customer_id, day)
             if (t.get('live_status') or '') not in ('Completed', 'Cancelled')]
    stops = load_stops(cur, [int(t['id']) for t in tasks])
    runners = load_runners(cur, customer_id)
    weekday = WEEKDAYS[datetime.strptime(day, '%Y-%m-%d').weekday()]
    rosters = load_rosters(cur, customer_id, weekday)
    on_leave = load_leaves(cur, customer_id, day)
    tour_ids = list(set(int(t['tour_id']) for t in tasks if t.get('tour_id')))
    tour_runner = load_tour_runners(cur, customer_id, tour_ids)
    saved_points = load_route_points(cur, customer_id, [int(t['id']) for t in tasks], tour_ids)
    shapes = {int(t['id']): task_shape(t, stops.get(int(t['id']), []), route_points_for(t, saved_points))
              for t in tasks}

    def code_of(t):
        return t.get('task_code') or t.get('task_number') or ('#%s' % t['id'])

    def item(t, why):
        rid = int(t['runner_id'] or 0)
        return {'task_id': int(t['id']), 'code': code_of(t), 'name': t.get('tour_name') or '',
                'start_time': min_to_hm(shapes[int(t['id'])]['shown_start']),
                'runner_id': rid or None, 'runner': runner_name(runners[rid]) if rid in runners else None,
                'live_status': t.get('live_status'), 'why': why}

    groups = {'on_leave': [], 'no_runner': [], 'clash': [], 'no_roster': []}
    flagged = set()
    by_runner = {}
    for t in tasks:
        rid = int(t['runner_id'] or 0)
        tid = int(t['id'])
        if not rid:
            tr = tour_runner.get(int(t['tour_id'])) if t.get('tour_id') else 0
            if tr and tr in on_leave and tr in runners:
                why = 'Template runner %s is on leave.' % runner_name(runners[tr])
            elif t.get('tour_id') and not tr:
                why = 'The template has no fixed runner.'
            else:
                why = 'No runner yet.'
            groups['no_runner'].append(item(t, why))
            flagged.add(tid)
            continue
        if rid in on_leave:
            groups['on_leave'].append(item(t, 'Runner has approved leave on this day.'))
            flagged.add(tid)
            continue
        by_runner.setdefault(rid, []).append(t)

    for rid, ts in by_runner.items():
        timed = sorted([t for t in ts if shapes[int(t['id'])]['start'] is not None],
                       key=lambda t: shapes[int(t['id'])]['start'])
        for a, b in zip(timed, timed[1:]):
            sa, sb = shapes[int(a['id'])], shapes[int(b['id'])]
            gap = drive_min(km_between(sa['last'], sb['first']) if sa['last'] and sb['first'] else UNKNOWN_KM)
            late = sa['start'] + sa['duration'] + gap + BUFFER_MIN - sb['start']
            if late > LATE_OK_MIN and int(b['id']) not in flagged:
                groups['clash'].append(item(b, '%s ends ~%s, this starts %s (~%d min late).' % (
                    code_of(a), min_to_hm(sa['start'] + sa['duration']), min_to_hm(sb['start']), int(round(late)))))
                flagged.add(int(b['id']))
        if rid not in rosters:
            for t in ts:
                if int(t['id']) not in flagged:
                    groups['no_roster'].append(item(t, 'Runner has no roster on %s.' % weekday.capitalize()))
                    flagged.add(int(t['id']))

    return {
        'date': day,
        'tasks': len(tasks),
        'from_templates': len([t for t in tasks if t.get('tour_id')]),
        'groups': groups,
        'counts': {k: len(v) for k, v in groups.items()},
        'to_fix': len(flagged),
    }


# ---------------------------------------------------------------- live delays

DONE_STOP = ('Completed', 'Collected', 'Delivered')
LATE_MIN = 15          # behind more than this = late
BEHIND_MIN = 5         # behind more than this = a bit behind
NO_SIGNAL_MIN = 15     # running task without a GPS fix this long = no signal


def live_delays(conn, customer_id, day, now_ist=None):
    """Today's open tasks with a runner: where the runner is, the next stop, due vs ETA.

    state: late | no_signal | not_started | behind | on_time | no_time (no due time to compare).
    Running = live_status 'In progress'. An Assigned task whose start passed more than
    LATE_MIN ago is 'not_started'. ETA = now + drive from the runner's newest GPS fix to the
    next open stop (straight line x 1.3 at 25 km/h); already Reached there = now.
    """
    cur = conn.cursor()
    now_ist = now_ist or datetime.now(IST)
    now_min = now_ist.hour * 60 + now_ist.minute
    tasks = [t for t in load_tasks(cur, customer_id, day)
             if int(t['runner_id'] or 0) and (t.get('live_status') or '') in ('In progress', 'Assigned')]
    if not tasks:
        return {'date': day, 'now': min_to_hm(now_min), 'rows': [], 'counts': {}}
    ids = [int(t['id']) for t in tasks]
    cur.execute(
        'select id, task_id, lat, `long` as lng, scheduled_time, status, location_address, address, location_code '
        'from task_locations where deletedAt is null and task_id in (%s) '
        'order by task_id, traversal_priority, id' % placeholders(len(ids)),
        ids,
    )
    stops = {}
    for row in cur.fetchall():
        stops.setdefault(int(row['task_id']), []).append(row)
    runners = load_runners(cur, customer_id)
    gps = load_last_gps(cur, customer_id, list(set(int(t['runner_id']) for t in tasks)))

    rows = []
    for t in tasks:
        tid, rid = int(t['id']), int(t['runner_id'])
        ss = stops.get(tid, [])
        shape = task_shape(t, ss)
        done = len([s for s in ss if (s.get('status') or '') in DONE_STOP])
        nxt = next((s for s in ss if (s.get('status') or '') not in DONE_STOP), None)
        running = (t.get('live_status') or '') == 'In progress'
        g = gps.get(rid)
        age = None
        if g and g[1]:
            age = int(round((now_ist.replace(tzinfo=None) - g[1]).total_seconds() / 60.0))
        fresh = age is not None and -5 <= age <= NO_SIGNAL_MIN

        due = None
        if nxt is not None:
            due = hm_to_min(nxt.get('scheduled_time'))
        if (due is None and not running) or (not running and done == 0):
            due = shape['start'] if shape['start'] is not None else due

        eta = None
        km = None
        if nxt is not None:
            if (nxt.get('status') or '') == 'Reached':
                eta = now_min
            elif fresh:
                km = km_between(g[0], point(nxt['lat'], nxt['lng']))
                if km is not None:
                    eta = now_min + drive_min(km)

        state = 'no_time'
        delay = None
        if not running:
            if due is not None and now_min - due > LATE_MIN:
                state, delay = 'not_started', now_min - due
            elif due is not None:
                state = 'on_time'
        elif not fresh:
            state = 'no_signal'
        elif due is not None and eta is not None:
            delay = eta - due
            state = 'late' if delay > LATE_MIN else 'behind' if delay > BEHIND_MIN else 'on_time'

        rows.append({
            'task_id': tid,
            'code': t.get('task_code') or t.get('task_number') or ('#%s' % tid),
            'name': t.get('tour_name') or '',
            'task_type': t.get('task_type'),
            'live_status': t.get('live_status'),
            'runner_id': rid,
            'runner': runner_name(runners[rid]) if rid in runners else None,
            'stops': len(ss),
            'done': done,
            'next_stop': (nxt.get('location_address') or nxt.get('address') or nxt.get('location_code')) if nxt else None,
            'next_status': nxt.get('status') if nxt else None,
            'due': min_to_hm(due),
            'eta': min_to_hm(eta),
            'km': None if km is None else round(km, 1),
            'gps_age_min': age if age is not None and age >= 0 else (0 if age is not None else None),
            'state': state,
            'delay_min': None if delay is None else int(round(delay)),
        })

    order = {'late': 0, 'no_signal': 1, 'not_started': 2, 'behind': 3, 'no_time': 4, 'on_time': 5}
    rows.sort(key=lambda r: (order[r['state']], -(r['delay_min'] or 0), r['code']))
    counts = {}
    for r in rows:
        counts[r['state']] = counts.get(r['state'], 0) + 1
    return {'date': day, 'now': min_to_hm(now_min), 'rows': rows, 'counts': counts}


# ---------------------------------------------------------------- endpoint

@bp.route('/runner-task-suggest', methods=['POST'])
def runner_task_suggest():
    customer_id, err = customer_id_from_token()
    if err:
        return jsonify({'success': False, 'message': err}), 401

    body = request.get_json(silent=True) or {}
    day = str(body.get('date') or '').strip()
    try:
        date_cls.fromisoformat(day)
    except ValueError:
        return jsonify({'success': False, 'message': 'date must be yyyy-mm-dd'}), 422
    today = str(body.get('today') or '').strip() or None
    if today:
        try:
            date_cls.fromisoformat(today)
        except ValueError:
            today = None
    try:
        cap = int(body.get('max_per_runner') or DEFAULT_CAP)
    except (TypeError, ValueError):
        cap = DEFAULT_CAP
    cap = max(1, min(cap, 50))
    task_ids = parse_ids(body.get('task_ids'))
    include_assigned = body.get('include_assigned') in (True, 1, '1', 'true')
    exclude_ids = parse_ids(body.get('exclude_runner_ids'))
    try:
        from_runner = int(body.get('from_runner_id') or 0)
    except (TypeError, ValueError):
        from_runner = 0
    if from_runner and not feature_on(customer_id, 'runner_move_tasks_feature'):
        return feature_off_response('runner_move_tasks_feature')
    try:
        max_options = max(1, min(int(body.get('max_options') or MAX_OPTIONS), 50))
    except (TypeError, ValueError):
        max_options = MAX_OPTIONS

    conn = None
    try:
        conn = db_pool.runner_conn()  # kept open (Old: runner_db() per request, ~1.3 s)
        if from_runner:
            cur = conn.cursor()
            cur.execute(
                "select id from tasks where client_id = %s and date = %s and runner_id = %s and deletedAt is null "
                "and (live_status is null or live_status not in ('Completed', 'Cancelled'))",
                (customer_id, day, from_runner),
            )
            task_ids = [int(r['id']) for r in cur.fetchall()] or [0]
            include_assigned = True
            exclude_ids = list(set(exclude_ids + [from_runner]))
        data = suggest(conn, customer_id, day, task_ids, cap, today, include_assigned, exclude_ids, max_options)
        return jsonify({'success': True, 'data': data})
    except Exception as e:  # noqa: BLE001 - answer the popup, log for us
        print('runner-task-suggest failed:', repr(e))
        db_pool.drop()
        return jsonify({'success': False, 'message': 'Could not work out suggestions'}), 500


@bp.route('/runner-day-check', methods=['POST'])
def runner_day_check():
    """POST {date: yyyy-mm-dd} -> day_check(); read-only."""
    customer_id, err = customer_id_from_token()
    if err:
        return jsonify({'success': False, 'message': err}), 401
    if not feature_on(customer_id, 'runner_plan_check_feature'):
        return feature_off_response('runner_plan_check_feature')
    body = request.get_json(silent=True) or {}
    day = str(body.get('date') or '').strip()
    try:
        date_cls.fromisoformat(day)
    except ValueError:
        return jsonify({'success': False, 'message': 'date must be yyyy-mm-dd'}), 422
    conn = None
    try:
        conn = db_pool.runner_conn()  # kept open (Old: runner_db() per request, ~1.3 s)
        return jsonify({'success': True, 'data': day_check(conn, customer_id, day)})
    except Exception as e:  # noqa: BLE001
        print('runner-day-check failed:', repr(e))
        db_pool.drop()
        return jsonify({'success': False, 'message': 'Could not check the day'}), 500


@bp.route('/runner-live-delays', methods=['POST'])
def runner_live_delays():
    """POST {} -> live_delays() for today (IST); read-only."""
    customer_id, err = customer_id_from_token()
    if err:
        return jsonify({'success': False, 'message': err}), 401
    if not feature_on(customer_id, 'runner_delay_alert_feature'):
        return feature_off_response('runner_delay_alert_feature')
    conn = None
    try:
        conn = db_pool.runner_conn()  # kept open (Old: runner_db() per request, ~1.3 s)
        day = datetime.now(IST).strftime('%Y-%m-%d')
        return jsonify({'success': True, 'data': live_delays(conn, customer_id, day)})
    except Exception as e:  # noqa: BLE001
        print('runner-live-delays failed:', repr(e))
        db_pool.drop()
        return jsonify({'success': False, 'message': 'Could not work out delays'}), 500
