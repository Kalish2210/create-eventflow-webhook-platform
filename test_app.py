import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
import app


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DATABASE_URL=os.getenv('TEST_DATABASE_URL',''), DB_FILE=tmp.name+'/events.db', EVENTFLOW_KEY='test', LLM_URL='')
        env.start()
        self.addCleanup(env.stop)
        app.init()
        if os.getenv('DATABASE_URL'):
            # Only use a dedicated CI database.
            self.assertTrue(os.getenv('TEST_DATABASE_URL'))
            with app.db() as q:
                q('DELETE FROM feed')
                q('DELETE FROM inbox')
        self.api = TestClient(app.app, headers={'x-api-key':'test'})
        self.addCleanup(self.api.close)
        self.msg = dict(id='x', kind='meeting.started', room='studio')

    def send(self, **changes):
        return self.api.post('/webhooks', json=self.msg | changes)

    def row(self):
        return self.api.get('/events').json()['events'][0]

    def test_auth(self):
        self.assertEqual(self.api.get('/events', headers={'x-api-key':'bad'}).status_code, 401)

    def test_schema(self):
        self.assertEqual(self.send(room='').status_code, 422)

    def test_collision(self):
        self.assertEqual(self.send().status_code, 202)
        self.assertEqual(self.send(room='other').status_code, 409)

    def test_concurrent_duplicates(self):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: app.receive(app.Event(**self.msg)), range(12)))
            list(pool.map(lambda _: app.step(), range(6)))
        self.assertEqual(sum(x['duplicate'] for x in results), 11)
        self.assertEqual(self.row()['attempts'], 1)
        self.assertEqual(self.row()['activity'], 'studio / meeting.started')

    def test_backoff(self):
        self.send(mode='timeout_once')
        now = self.row()['due']
        app.step(now)
        self.assertFalse(app.step(now+1))
        app.step(now+2)
        self.assertEqual(self.row()['state'], 'done')

    def test_lease_recovery(self):
        self.send()
        with app.db() as q:
            q("UPDATE inbox SET state='running',due=5,attempts=1")
        self.assertFalse(app.step(4))
        app.step(6)
        self.assertEqual(self.row()['attempts'], 2)

    def test_dead_letter(self):
        self.send(mode='outage')
        for _ in range(3):
            app.step(self.row()['due'])
        self.assertFalse(app.step(1e12))
        self.assertEqual(self.row()['state'], 'dead')
        self.assertIsNone(self.row()['activity'])
        self.assertEqual(app.diagnose('x')['source'], 'local rules')

    @patch.dict(os.environ, LLM_URL='https://example.invalid', LLM_MODEL='demo')
    @patch('app.httpx.post')
    def test_advisor(self, post):
        self.send(mode='outage')
        app.step()
        post.return_value.json.return_value={'choices':[{'message':{'content':'Check timeout'}}]}
        self.assertEqual(app.diagnose('x')['advice'], 'Check timeout')
        self.assertNotIn('studio', str(post.call_args))
        post.side_effect=httpx.TimeoutException('offline')
        self.assertEqual(app.diagnose('x')['source'], 'local rules')
        self.assertEqual(self.row()['attempts'], 1)
