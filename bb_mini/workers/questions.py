"""Attempt-scoped questions exchanged between a monitored worker and the Board."""
import json
import os
from pathlib import Path
from time import sleep, time
from uuid import uuid4

from bb_mini.workers.monitor import monitor_active, process_start_marker, read_runtime
from bb_mini.store import HANDOFF_FILE, WorkflowError, atomic_write, attempt_path, load_attempts, ticket_id, write_lock


MAX_OPTIONS = 6


def question_path(handoff):
    return handoff.with_suffix('.questions.runtime.json')


def read_questions(handoff):
    try:
        value = json.loads(question_path(handoff).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    if not isinstance(value, list):
        raise WorkflowError('Invalid worker questions record.')
    return value


def save_questions(handoff, questions):
    atomic_write(question_path(handoff), json.dumps(questions, ensure_ascii=False) + '\n', mode=0o600)


def worker_context():
    context = os.environ.get('BB_HANDOFF_PATH', '')
    handoff = Path(context)
    name = HANDOFF_FILE.fullmatch(handoff.name)
    if not handoff.is_absolute() or len(handoff.parents) < 3 or name is None:
        raise WorkflowError('Use bb ask from a monitored worker.')
    identifier = ticket_id(handoff.parent.name)
    sequence = int(name[1])
    root = handoff.parents[2]
    if handoff != attempt_path(root, identifier, sequence):
        raise WorkflowError('Invalid worker handoff context.')
    return root, identifier, sequence, handoff


def question_alive(entry):
    pid, marker = entry.get("ask_pid"), entry.get("ask_start_marker")
    return type(pid) is int and bool(marker) and process_start_marker(pid) == marker


def ask_worker(question, options=()):
    options = [option.strip() for option in options]
    root, identifier, sequence, handoff = worker_context()
    if not question.strip() or len(question) > 4000:
        raise WorkflowError('Question must contain 1 to 4000 characters.')
    if options and (not 2 <= len(options) <= MAX_OPTIONS or len(set(options)) != len(options)
                    or not all(0 < len(option) <= 300 for option in options)):
        raise WorkflowError(f'Give 2 to {MAX_OPTIONS} different options of 1 to 300 characters each.')
    with write_lock(root):
        attempts = load_attempts(root, identifier)
        runtime = read_runtime(handoff)
        if not attempts or attempts[-1][0]['attempt'] != sequence or attempts[-1][0]['result'] is not None or not monitor_active(runtime):
            raise WorkflowError('The worker attempt or monitor is no longer active.')
        questions = read_questions(handoff)
        for q in questions:
            if q.get('status') in ('waiting', 'answered'):
                if question_alive(q):
                    raise WorkflowError('This attempt already has a pending question.')
                q['status'] = 'interrupted'
        marker = process_start_marker(os.getpid())
        if not marker:
            raise WorkflowError('Cannot verify the question process identity.')
        entry = {'id': uuid4().hex, 'monitor': runtime['monitor_id'], 'question': question.strip(), 'options': options,
                 'status': 'waiting', 'asked_at': time(), 'ask_pid': os.getpid(), 'ask_start_marker': marker}
        questions.append(entry)
        save_questions(handoff, questions)
    while True:
        sleep(0.5)
        with write_lock(root):
            questions = read_questions(handoff)
            entry = next((q for q in questions if q.get('id') == entry['id']), None)
            if entry is None:
                raise WorkflowError('Worker question is no longer available.')
            if entry['status'] == 'answered':
                entry['status'] = 'received'
                entry['received_at'] = time()
                save_questions(handoff, questions)
                return entry['answer']
            if entry['status'] != 'waiting':
                raise WorkflowError('Worker question is no longer waiting for an answer.')
            try:
                runtime = read_runtime(handoff)
            except (OSError, ValueError):
                runtime = None
            if not monitor_active(runtime) or runtime.get('monitor_id') != entry['monitor']:
                entry.update(status='interrupted', interrupted_at=time())
                save_questions(handoff, questions)
                raise WorkflowError('The monitor is no longer active. The worker question was interrupted.')


def answer_worker(root, identifier, sequence, monitor, question_id, answer, option=None):
    """Record a written answer, or the text of the option at this index."""
    handoff = attempt_path(root, identifier, sequence)
    with write_lock(root):
        attempts = load_attempts(root, identifier)
        runtime = read_runtime(handoff)
        if (not attempts or attempts[-1][0]['attempt'] != sequence or attempts[-1][0]['result'] is not None
                or not monitor_active(runtime) or runtime.get('monitor_id') != monitor):
            raise WorkflowError('This worker or monitor is no longer active.')
        questions = read_questions(handoff)
        entry = next ( (q for q in questions if q.get('id') == question_id), None)
        if not entry or entry.get('monitor') != monitor or entry.get('status') != 'waiting' or not question_alive(entry):
            raise WorkflowError('This question is no longer waiting for an answer.')
        if option is not None:
            options = entry.get('options') or []
            if not 0 <= option < len(options):
                raise WorkflowError('This option is not available.')
            answer = options[option]
        if not answer.strip() or len(answer) > 4000:
            raise WorkflowError('Answer must contain 1 to 4000 characters.')
        entry.update(status='answered', answer=answer.strip(), answered_at=time())
        save_questions(handoff, questions)
