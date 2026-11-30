"""Explicit MongoDB persistence; Django log models are validation/display objects only."""
from functools import lru_cache
from datetime import datetime, timezone as datetime_timezone
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.http import JsonResponse, HttpResponse
from pymongo import MongoClient
from pymongo.errors import PyMongoError, DuplicateKeyError

from .models import Player, PlaySession, LearningTask, TaskRun, SolveAttempt, BehaviorEvent

LOG_MODELS = (PlaySession, LearningTask, TaskRun, SolveAttempt, BehaviorEvent)


@lru_cache(maxsize=4)
def _client(uri):
    return MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000,
                       socketTimeoutMS=10000)


def database():
    if not settings.MONGODB_URI:
        raise ImproperlyConfigured('MONGODB_URI를 설정하세요.')
    return _client(settings.MONGODB_URI)[settings.MONGODB_DATABASE]


def collection(model):
    return database()[model._meta.db_table]


def initialize_indexes():
    db = database()
    db.game_sessions.create_index([('player_id', 1), ('started_at', 1)])
    db.game_sessions.create_index([('topic', 1), ('started_at', 1)])
    db.game_problems.create_index([('task_id', 1), ('content_version', 1)], unique=True)
    db.problem_runs.create_index([('session_id', 1), ('started_at', 1)])
    db.problem_runs.create_index([('task_id', 1), ('started_at', 1)])
    db.problem_runs.create_index([('started_at', 1)])  # period-limited session lookup (load_snapshot)
    db.solution_attempts.create_index([('run_id', 1), ('number', 1)], unique=True)
    db.gameplay_events.create_index([('session_id', 1), ('sequence', 1)], unique=True)
    db.gameplay_events.create_index([('run_id', 1), ('occurred_at', 1)])
    db.gameplay_events.create_index([('occurred_at', 1), ('event_type', 1)])
    # Real-time collections written by the pipeline (read-only for Django).
    db.rt_minigame_1m.create_index([('window_start', 1)])
    db.rt_alerts.create_index([('window_start', 1)])
    db.rt_updates.create_index([('window_start', 1)])
    # Raw learning events (pipeline writes them, staff screens read them): member page, events tab, overview.
    db.pipeline_learning_events.create_index([('player_id', 1), ('occurred_at', -1)])
    db.pipeline_learning_events.create_index([('occurred_at', -1)])
    db.pipeline_learning_events.create_index([('minigame_id', 1), ('occurred_at', -1)])
    db.pipeline_learning_events.create_index([('run_id', 1)])


def normalized(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        # BSON stores milliseconds, always compare at that same precision.
        value = value.astimezone(datetime_timezone.utc)
        return value.replace(microsecond=value.microsecond // 1000 * 1000)
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalized(item) for item in value]
    return value


def document(instance):
    return {'_id' if field.primary_key else field.attname: normalized(getattr(instance, field.attname))
            for field in instance._meta.concrete_fields}


def from_document(model, data):
    fields = {}
    for field in model._meta.concrete_fields:
        value = data.get('_id' if field.primary_key else field.attname, field.get_default())
        if value is not None and (field.primary_key or field.is_relation):
            value = UUID(value)
        fields[field.attname] = value
    return model(**fields)


def get_record(model, record_id):
    result = collection(model).find_one({'_id': str(record_id)})
    if result is None:
        raise ValidationError(f'{model.__name__} 기록이 없습니다.')
    return from_document(model, result)


def insert_record(instance):
    """Immutable identity; exact retries are idempotent, conflicting retries fail."""
    data = document(instance)
    try:
        collection(type(instance)).insert_one(data)
        return instance, True
    except DuplicateKeyError:
        existing = collection(type(instance)).find_one({'_id': data['_id']})
        if existing == data:
            return from_document(type(instance), existing), False
        raise ValidationError('기록 ID 또는 순서가 기존 내용과 충돌합니다.') from None


class Records(list):
    """Small in-memory result view used after indexed MongoDB filtering."""
    def all(self):
        return self

    def count(self):
        return len(self)

    def filter(self, **conditions):
        def attribute(record, path):
            for name in path.split('__'):
                record = getattr(record, name)
                if record is None:
                    return None
            return record
        def matches(record):
            for path, expected in conditions.items():
                if path.endswith('__isnull'):
                    if (attribute(record, path[:-8]) is None) != expected:
                        return False
                elif attribute(record, path) != expected:
                    return False
            return True
        return Records(record for record in self if matches(record))

    def order_by(self, *fields):
        result = Records(self)
        for field in reversed(fields):
            result.sort(key=lambda record: getattr(record, field.lstrip('-')), reverse=field.startswith('-'))
        return result

    def select_related(self, *args):
        return self  # Relationships are attached in a single snapshot load below.

    prefetch_related = select_related

    def iterator(self):
        return iter(self)

    def values_list(self, field, flat=False):
        return Records(getattr(record, field) if flat else (getattr(record, field),) for record in self)


def run_from_document(doc):
    """TaskRun from a problem_runs document.

    The pipeline marks a run completed with ended_at but leaves active_ms empty. Until it fills it in,
    use started_at -> ended_at, the same rule the raw-event path uses (pipeline_events), so both
    paths report the same solve time. Pauses are not reported by the game, so they are included.
    """
    run = from_document(TaskRun, doc)
    if run.status == 'completed' and run.active_ms is None and run.started_at and run.ended_at and run.ended_at >= run.started_at:
        run.active_ms = int((run.ended_at - run.started_at).total_seconds() * 1000)
    return run


def load_snapshot(members, start, end, filters):
    """Two time scopes: event window and started-run cohort followed to current outcome."""
    member_map = {str(member.pk): member for member in members}
    db = database()
    # Period limit: read only the sessions that have a run started or an event in the window (both looked up
    # by time indexes), not every session of every player. Runs and events outside the window were never used
    # except to follow a cohort run's later outcome, and those runs' sessions are in this set by definition.
    window = {'$gte': start, '$lt': end}
    session_ids = set(db.problem_runs.distinct('session_id', {'started_at': window}))
    session_ids.update(db.gameplay_events.distinct('session_id', {'occurred_at': window}))
    sessions = {doc['_id']: from_document(PlaySession, doc) for doc in db.game_sessions.find({
        '_id': {'$in': sorted(session_ids)}, 'player_id': {'$in': list(member_map)},
        **({'topic': filters['topic']} if filters['topic'] else {})})}
    problem_query = {key: filters[key] for key in ('task_id', 'content_version') if filters[key]}
    catalog_filter = bool(filters.get('category') or filters.get('game_id'))
    if catalog_filter:
        from .catalog import selected_codes
        pattern = '^(' + '|'.join(selected_codes(filters)) + ')$'
        problem_query['$and'] = [{'task_id': {'$regex': pattern, '$options': 'i'}}]
    if filters['topic']:
        problem_query['topic'] = filters['topic']
    problems = {doc['_id']: from_document(LearningTask, doc) for doc in db.game_problems.find(problem_query)}
    run_query = {'session_id': {'$in': list(sessions)}, 'task_id': {'$in': list(problems)}}
    matching_session_ids = None
    if filters['task_id'] or filters['content_version'] or catalog_filter:
        matching_session_ids = set(db.problem_runs.distinct('session_id', run_query))
    cohort_docs = list(db.problem_runs.find({**run_query, 'started_at': {'$gte': start, '$lt': end}}))
    runs = {doc['_id']: run_from_document(doc) for doc in cohort_docs}
    event_query = {'session_id': {'$in': list(sessions)}, 'occurred_at': {'$gte': start, '$lt': end}}
    if filters['task_id'] or filters['content_version'] or catalog_filter:
        event_query['run_id'] = {'$in': db.problem_runs.distinct('_id', run_query)}
    window_events = list(db.gameplay_events.find(event_query))
    extra_run_ids = {doc.get('run_id') for doc in window_events} - {None} - set(runs)
    for doc in db.problem_runs.find({'_id': {'$in': list(extra_run_ids)}}):
        runs[doc['_id']] = run_from_document(doc)
    missing_problem_ids = {str(run.task_id) for run in runs.values()} - set(problems)
    for doc in db.game_problems.find({'_id': {'$in': list(missing_problem_ids)}}):
        problems[doc['_id']] = from_document(LearningTask, doc)
    attempts = {doc['_id']: from_document(SolveAttempt, doc) for doc in db.solution_attempts.find({'run_id': {'$in': list(runs)}})}
    event_docs = {doc['_id']: doc for doc in window_events}
    event_docs.update({doc['_id']: doc for doc in db.gameplay_events.find({'run_id': {'$in': list(runs)}})})
    events = {key: from_document(BehaviorEvent, doc) for key, doc in event_docs.items()}
    for key, session in sessions.items():
        session.player = member_map[str(session.player_id)]
    for key in [k for k, r in runs.items() if str(r.session_id) not in sessions or str(r.task_id) not in problems]:
        runs.pop(key)
    cohort_docs = [doc for doc in cohort_docs if doc['_id'] in runs]
    for run in runs.values():
        run.session = sessions[str(run.session_id)]
        run.task = problems[str(run.task_id)]
        run._prefetched_objects_cache = {'attempts': Records(), 'events': Records()}
    # The pipeline writes these collections while this page reads them, so a row can reference a run or
    # attempt that was inserted after the query above. Skip such links instead of failing the page (500).
    attempts = {k: a for k, a in attempts.items() if str(a.run_id) in runs}
    for attempt in attempts.values():
        attempt.run = runs[str(attempt.run_id)]
        attempt.run._prefetched_objects_cache['attempts'].append(attempt)
    for key in [k for k, e in events.items() if str(e.session_id) not in sessions]:
        events.pop(key)
    window_events = [doc for doc in window_events if doc['_id'] in events]
    for event in events.values():
        event.session = sessions[str(event.session_id)]
        if event.run_id and str(event.run_id) in runs:
            event.run = runs[str(event.run_id)]
            event.run._prefetched_objects_cache['events'].append(event)
        if event.attempt_id and str(event.attempt_id) in attempts:
            event.attempt = attempts[str(event.attempt_id)]
    # Real game play arrives only in pipeline_learning_events; add it to the same analytics.
    from .pipeline_events import analytics_snapshot, completion_times
    p_sessions, _, p_events, p_cohort = analytics_snapshot(members, start, end, filters)
    cohort = [runs[doc['_id']] for doc in cohort_docs]
    mark_replays([*cohort, *p_cohort], problems, end, completion_times)
    return (
        Records([*(session for key, session in sessions.items() if start <= session.started_at < end
                   and (matching_session_ids is None or key in matching_session_ids)), *p_sessions.values()]),
        Records([*(events[doc['_id']] for doc in window_events), *p_events]),
        Records([*cohort, *p_cohort]),
    )


def game_key(task_id):
    """Catalog code of a task ID (any content version), or the upper-cased ID when it is not in the catalog."""
    from .catalog import game_for
    game = game_for(task_id)
    return game['code'] if game else str(task_id or '').upper()


def mark_replays(runs, problems, end, pipeline_completions):
    """Set run.is_replay: the same player had already completed the same game in an earlier run.

    Earlier means a completed run whose end is at or before this run's start; it may be before the
    selected window, so completions are looked up up to `end` regardless of the start date. Both stores
    are read once per page: problem_runs (legacy and projected runs) and pipeline problem_completed events.
    """
    for run in runs:
        run.is_replay = False
    if not runs:
        return
    players = {str(run.session.player.pk) for run in runs}
    codes = {game_key(run.task.task_id) for run in runs}
    first = {}

    def seen(player, code, at):  # keep the earliest completion per (player, game)
        key = (player, code)
        if at is not None and code in codes and (key not in first or at < first[key]):
            first[key] = at

    db = database()
    # Earlier completions can be in sessions before the selected window: look up the players' session owners
    # directly (ids only, index player_id+started_at) instead of the window's sessions.
    owner = {doc['_id']: str(doc['player_id']) for doc in db.game_sessions.find(
        {'player_id': {'$in': sorted(players)}, 'started_at': {'$lt': end}}, {'player_id': 1})}
    if owner:
        done = list(db.problem_runs.find({'status': 'completed', 'session_id': {'$in': list(owner)}, 'ended_at': {'$lt': end}},
                                         {'session_id': 1, 'task_id': 1, 'ended_at': 1}))
        missing = {doc['task_id'] for doc in done} - set(problems)
        task_ids = {key: task.task_id for key, task in problems.items()}
        if missing:
            task_ids.update({doc['_id']: doc.get('task_id') for doc in db.game_problems.find({'_id': {'$in': list(missing)}}, {'task_id': 1})})
        for doc in done:
            seen(owner[doc['session_id']], game_key(task_ids.get(doc['task_id'])), doc.get('ended_at'))
    for player, code, at in pipeline_completions(players, codes, end):
        seen(player, code, at)
    for run in runs:
        at = first.get((str(run.session.player.pk), game_key(run.task.task_id)))
        run.is_replay = at is not None and at <= run.started_at


class MongoAvailabilityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if not isinstance(exception, (PyMongoError, ImproperlyConfigured)):
            return None
        if request.path.startswith('/api/'):
            return JsonResponse({'error': 'log_storage_unavailable'}, status=503)
        return HttpResponse('로그 저장소에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.', status=503)
