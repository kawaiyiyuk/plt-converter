import os
import threading
import time
import logging

from rq import Worker

from app.job_queue import (
    cleanup_expired_job_files,
    conversion_queue,
    pdf_layout_queue,
    redis_connection,
)
from app.tasks import mark_work_horse_exit, reconcile_finalizing_jobs


LOGGER = logging.getLogger(__name__)


def worker_queues(connection, role=None):
    """Return the single queue assigned to this worker process."""
    selected_role = (role or os.getenv('PLT_WORKER_ROLE', 'conversion')).strip().lower()
    if selected_role == 'conversion':
        return [conversion_queue(connection)]
    if selected_role == 'layout':
        return [pdf_layout_queue(connection)]
    raise ValueError(f'不支持的 Worker 角色：{selected_role}')


def on_conversion_child_exit(job, _pid, _status, _usage):
    try:
        mark_work_horse_exit(job)
    except Exception:
        # Let RQ finish recording the failed attempt. The cleanup loop can
        # reconcile the application status once Redis is available again.
        LOGGER.exception('Failed to settle terminated conversion %s', job.id)


def worker_for_role(connection, role):
    return Worker(
        worker_queues(connection, role), connection=connection,
        work_horse_killed_handler=on_conversion_child_exit if role == 'conversion' else None,
    )


def cleanup_loop():
    while True:
        try:
            cleanup_expired_job_files()
            reconcile_finalizing_jobs()
        except Exception as error:
            LOGGER.warning('Temporary job cleanup failed: %s', error)
        time.sleep(300)


if __name__ == '__main__':
    connection = redis_connection(blocking=True)
    role = os.getenv('PLT_WORKER_ROLE', 'conversion').strip().lower()
    if role == 'conversion':
        threading.Thread(target=cleanup_loop, daemon=True).start()
    worker_for_role(connection, role).work(with_scheduler=False)
