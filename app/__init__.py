import os
from pathlib import Path

from flask import Flask, jsonify
from redis.exceptions import RedisError

from .job_queue import conversion_queue, pdf_layout_queue, queue_load, redis_connection

from .routes import pdf_bp, plt_bp, upload_too_large


def create_app():
    app = Flask(__name__)
    max_upload_mb = max(1, int(os.getenv('PLT_MAX_UPLOAD_MB', '20')))
    max_upload_bytes = max_upload_mb * 1024 * 1024
    pdf_to_plt_max_upload_mb = max(1, int(os.getenv('PDF_TO_PLT_MAX_UPLOAD_MB', '40')))
    pdf_to_plt_max_upload_bytes = pdf_to_plt_max_upload_mb * 1024 * 1024
    multipart_allowance = 1024 * 1024
    temp_folder = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter'))
    temp_folder.mkdir(parents=True, exist_ok=True)
    app.config.update(
        # Flask applies this limit to the complete multipart request, not just the
        # selected file. Keep room for multipart headers and enforce the exact file
        # limit in the upload validators.
        MAX_CONTENT_LENGTH=max_upload_bytes + multipart_allowance,
        PLT_MAX_UPLOAD_MB=max_upload_mb,
        PLT_MAX_UPLOAD_BYTES=max_upload_bytes,
        PDF_TO_PLT_MAX_UPLOAD_MB=pdf_to_plt_max_upload_mb,
        PDF_TO_PLT_MAX_UPLOAD_BYTES=pdf_to_plt_max_upload_bytes,
        PDF_TO_PLT_MAX_CONTENT_LENGTH=pdf_to_plt_max_upload_bytes + multipart_allowance,
        PLT_TEMP_FOLDER=str(temp_folder),
        PLT_TEMP_RETENTION_SECONDS=max(60, int(os.getenv('PLT_TEMP_RETENTION_SECONDS', '1800'))),
    )

    app.register_blueprint(plt_bp)
    app.register_blueprint(pdf_bp)

    def worker_status(connection):
        from rq import Worker

        workers = Worker.all(connection=connection)
        required_queues = {
            conversion_queue(connection).name,
            pdf_layout_queue(connection).name,
        }
        worker_queue_sets = [
            {queue.name for queue in worker.queues}
            for worker in workers
        ]
        active_queues = {
            queue_name
            for queue_names in worker_queue_sets
            for queue_name in queue_names
        }
        workers_ok = len(required_queues) == 2 and all(
            {queue_name} in worker_queue_sets
            for queue_name in required_queues
        )
        return workers, workers_ok, active_queues

    @app.get('/health')
    def health():
        redis_ok = False
        worker_count = 0
        workers_ok = False
        try:
            connection = redis_connection()
            redis_ok = bool(connection.ping())
            workers, workers_ok, _active_queues = worker_status(connection)
            worker_count = len(workers)
        except Exception:
            pass
        healthy = redis_ok and workers_ok
        return jsonify({
            'status': 'healthy' if healthy else 'degraded',
            'service': 'plt-converter',
            'conversion_engine': 'python_vector_pdf',
            'redis': 'healthy' if redis_ok else 'unavailable',
            'workers': worker_count,
        }), 200 if healthy else 503

    @app.get('/health/redis')
    def health_redis():
        try:
            redis_connection().ping()
            return jsonify({'status': 'healthy'})
        except Exception:
            return jsonify({'status': 'unavailable'}), 503

    @app.get('/health/worker')
    def health_worker():
        try:
            connection = redis_connection()
            workers, workers_ok, active_queues = worker_status(connection)
            if workers_ok:
                return jsonify({
                    'status': 'healthy',
                    'workers': len(workers),
                    'queues': sorted(active_queues),
                    'queue': queue_load(connection),
                })
        except Exception:
            pass
        return jsonify({'status': 'unavailable', 'workers': 0}), 503

    app.register_error_handler(413, upload_too_large)

    @app.errorhandler(RedisError)
    def redis_unavailable(_error):
        return jsonify({
            'error': '任务服务暂时不可用，请稍后重试',
            'status': 'unavailable',
        }), 503

    return app
