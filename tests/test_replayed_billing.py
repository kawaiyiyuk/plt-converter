import io
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app import create_app
from app.billing import BillingRejected
from app.job_queue import load_job
from app.routes import rollback_conversion_submission, settle_terminal_conversion_billing
import test_submission_identity as fixtures


class ReplayedBillingTest(unittest.TestCase):
    setUp = fixtures.SubmissionIdentityTest.setUp

    def test_retry_when_billing_temporarily_unavailable_never_cancels_original(self):
        with fitz.open() as doc:
            doc.new_page().draw_line((20,40),(280,40))
            pdf=doc.tobytes()
        client=create_app().test_client()
        for route,name,source in [('plt','a.plt',b'IN;PU0,0;PD400,300;'),('pdf','a.pdf',pdf),('pdf/repage','a.pdf',pdf)]:
            def post():
                return client.post('/api/v1/'+route+'/jobs',
                                   data={'file':(io.BytesIO(source),name),'paper_size':'A4'})
            auth={'user_id':42,'request_id':'retry-'+route,'access_method':'ad'}
            with self.subTest(route=route), patch('app.routes.authorize_job',return_value=auth), \
                    patch('app.routes.commit_conversion') as commit, patch('app.routes.release_conversion') as release:
                original=post()
                self.assertEqual(original.status_code,200,original.json)
                jid=original.json['job_id']
                commit.side_effect=BillingRejected('暂时不可用',503)
                self.assertEqual(post().status_code,503)
                self.assertEqual(load_job(jid,self.redis)['status'],'queued')
                release.assert_not_called()
                commit.side_effect=None
                replay=post()
                self.assertEqual(replay.status_code,200,replay.json)
                self.assertEqual(replay.json['job_id'],jid)
                self.assertTrue(replay.json['deduplicated'])

    def test_early_replay_error_cannot_release_an_existing_reservation(self):
        with patch('app.routes.release_conversion') as release:
            rollback_conversion_submission(dict(user_id=42,request_id='retry',idempotent=True),None)
            release.assert_not_called()
            rollback_conversion_submission(dict(user_id=42,request_id='new'),None)
            release.assert_called_once_with(42,'new',None)

    def test_expired_terminal_poll_cannot_release_reauthorized_request(self):
        job=dict(status='failed',billing_request_id='reused',billing_access_method='free',
                 user_key='user:42',job_id='old',billing_expired=True)
        with patch('app.routes.settle_release_with_conflict_guard',return_value=(job,True)) as settle:
            self.assertIs(settle_terminal_conversion_billing(job),job)
            settle.assert_not_called()

    def test_expired_billing_probe_has_no_write_fields_and_fails_closed(self):
        from app.billing import verify_completed_conversion
        with patch('app.billing.os.getenv', return_value='offline'), patch('app.billing._json_request') as send:
            send.return_value = (200, {'data': {'completed': True}})
            self.assertTrue(verify_completed_conversion(42, 'retry', 'original'))
            endpoint, body, headers = send.call_args.args
            self.assertEqual(endpoint, '/api/v1/points/conversion/commit')
            self.assertEqual(headers['X-Conversion-Service-Token'], 'offline')
            self.assertEqual(body, {'user_id': 42, 'request_id': 'retry', 'verify_completed_job_id': 'original'})
            for response, status in [((400, {}), 503), ((200, {}), 503),
                                     ((409, {}), 409), ((503, {}), 503)]:
                send.return_value = response
                with self.subTest(response=response), self.assertRaises(BillingRejected) as exc:
                    verify_completed_conversion(42, 'retry', 'original')
                self.assertEqual(exc.exception.status_code, status)

    def test_first_confirmation_preserves_server_deadline_and_replay_cannot_extend_it(self):
        from datetime import datetime, timedelta, timezone
        import time
        client = create_app().test_client()
        deadline = int(time.time()) + 8400
        def post():
            return client.post('/api/v1/plt/jobs', data={
                'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt')})
        with patch('app.routes.authorize_job', return_value={
                'user_id':42,'request_id':'deadline','access_method':'free'}), \
                patch('app.routes.commit_conversion') as commit, patch('app.routes.release_conversion'):
            for stamp in (deadline, deadline+250):
                commit.return_value = {'expires_at': datetime.fromtimestamp(
                    stamp, timezone(timedelta(hours=8))).replace(tzinfo=None).isoformat()}
                response = post()
                self.assertEqual(response.status_code, 200, response.json)
                job = load_job(response.json['job_id'], self.redis)
                self.assertEqual(job.get('billing_expires_at'), deadline)

    def test_late_failure_after_same_request_replay_does_not_cancel_confirmed_job(self):
        with fitz.open() as doc:
            doc.new_page().draw_line((10,10),(40,50))
            pdf=doc.tobytes()
        app=create_app()
        for route,access in (('plt','free'),('pdf','free'),('pdf/repage','ad')):
            auth={'user_id':42,'request_id':'overlap-'+route,'access_method':access,'status':'reserved'}
            name,source=('a.plt',b'IN;PU0,0;PD400,400;') if route=='plt' else ('a.pdf',pdf)
            def submit():
                return app.test_client().post('/api/v1/'+route+'/jobs',
                    data={'file':(io.BytesIO(source),name),'paper_size':'A4'})
            def confirm(uid,rid,jid):
                if 'job_id' not in auth:
                    auth.update(status='active',job_id=jid,idempotent=True)
                    response=submit()
                    self.assertEqual(response.status_code,200,response.json)
                    self.assertTrue(response.json['deduplicated'])
                    self.assertEqual(response.json['job_id'],jid)
                    raise BillingRejected('lost response',503)
                return {'idempotent':True}
            with self.subTest(route=route), patch('app.routes.authorize_job',side_effect=lambda _:dict(auth)), \
                    patch('app.routes.commit_conversion',side_effect=confirm), patch('app.routes.release_conversion') as release:
                self.assertEqual(submit().status_code,503)
                self.assertEqual(load_job(auth['job_id'],self.redis)['status'],'queued')
                release.assert_not_called()

    def test_ordinary_conflict_and_expired_result_use_different_codes(self):
        from app.routes import submission_conflict_response
        from app.job_queue import SubmissionConflict
        with create_app().app_context():
            error = SubmissionConflict('different options')
            self.assertNotIn('code', submission_conflict_response(error)[0].json)
            error.code = 'conversion_result_unavailable'
            self.assertEqual(submission_conflict_response(error)[0].json['code'], error.code)
