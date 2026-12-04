"""Verify a disposable handoff using the deployed API; run only on lenny."""
from http.client import HTTPSConnection
import json
from pathlib import Path
from secrets import token_hex
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit

from a2a import ops


def smoke(base_url):
    url = urlsplit(base_url)
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.path not in ('','/') or url.query or url.fragment:
        raise ValueError('expected an HTTPS origin')
    store = ops.load(Path('state'))
    suffix = token_hex(8)
    a, b, other = [f'smoke-{label}-{suffix}' for label in ('a','b','other')]
    tokens = {}

    def request(method, path, who=None, *, key=None, body=None):
        connection = HTTPSConnection(url.hostname,url.port, timeout=5)
        try:
            headers = {} if who is None else {'Authorization':'Bearer '+tokens[who].read_text().strip()}
            if key is not None:
                headers['Idempotency-Key'] = key
            payload = None if body is None else json.dumps(body).encode()
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            connection.request(method,'/v1/mailboxes'+path,body=payload,headers=headers)
            reply = connection.getresponse()
            if reply.status in (502,503,504):
                raise OSError("mailbox temporarily unavailable")
            return reply.status, json.loads(reply.read())
        finally:
            connection.close()

    with TemporaryDirectory(prefix='a2a-smoke-') as temp:
        box = None
        try:
            for who in (a,b,other):
                ops.register(store,'smoke',who)
                file = Path(temp)/who
                ops.issue_file(store,who,file)
                tokens[who] = file
            ops.allow(store,a,b)
            sticky = request('POST','',a,key='sticky',body={'type':'sticky'})
            assert sticky[0] == 200
            created = request('POST','',a,key='temporary',body={'type':'temporary','participants':[b]})
            assert created[0] == 201
            box = '/'+created[1]['id']
            path = box+'/messages'
            assert request('GET',path,other)[0] == 404
            assert request('GET','',other)[1]['items'] == []
            hello = request('POST',path,a,key='send',body={'text':'handoff for smoke test'})
            assert hello[0] == 201
            assert request('GET',path,b)[1]['items'] == [hello[1]]
            answer = request('POST',path,b,key='answer',body={'text':'handoff received'})
            assert answer[0] == 201
            assert request('GET',path,a)[1]['items'] == [hello[1],answer[1]]
            assert request('POST',path+'/'+hello[1]['id']+'/ack',b,key='receipt')[0] == 200
            subprocess.run(['docker','compose','restart','mailbox'],check=True)
            expires = monotonic()+15
            while True:
                try:
                    if request('GET','')[0] == 401:
                        break
                except OSError:
                    pass
                if monotonic() >= expires:
                    raise RuntimeError('mailbox did not return after restart')
                sleep(0.5)
            assert request('POST','',a,key='sticky-after-restart',body={'type':'sticky'}) == sticky
            assert request('GET',path,a)[1]['items'] == [hello[1],answer[1]]
            ops.revoke_file(store,tokens[b])
            assert request('GET',path,b)[0] == 401
            assert request('GET',path,a)[0] == 200
            assert request('POST',box+'/close',a,key='close')[0] == 200
            assert request('GET',path,a)[0] == 404
            box = None
            print('PASS: live HTTPS handoff, isolation, restart, sticky resume, revocation, close')
        finally:
            try:
                if box is not None:
                    try:
                        request('POST',box+'/close',a,key='close')
                    except (OSError, ValueError):
                        print('Test mailbox close unconfirmed; it will expire', file=sys.stderr)
            finally:
                for file in tokens.values():
                    ops.revoke_file(store,file)


if __name__ == '__main__':
    smoke(sys.argv[1])
