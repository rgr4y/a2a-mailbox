"""Exercise the coordinator and reviewer MCP over the live API, without a GUI."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import time_ns
from uuid import uuid4

from a2a import ops
from review.cli import MailboxApi, bridge
from review.coordinator import REVIEWER_TRANSPORT, UNSUPPORTED


def smoke(origin):
    if not REVIEWER_TRANSPORT:
        # Its reviewer half calls the bind and mailbox send tools that plugin a2a 0.5.0 removed.
        raise SystemExit(f'a2a: {UNSUPPORTED}')
    store = ops.load(Path('state'))
    with TemporaryDirectory(prefix='a2a-review-smoke-') as directory:
        root = Path(directory)
        os.environ['A2A_CONFIG_DIR'] = str(root)
        os.environ['A2A_STATE_DIR'] = str(root/'local')
        coordinator, reviewer = str(uuid4()), str(uuid4())
        files = []
        box = None
        control = None
        try:
            for profile in (coordinator,reviewer):
                (root/f'{profile}.json').write_text(json.dumps({'origin':origin}))
                path = root/f'{profile}.token'
                ops.register(store,'review-smoke',profile)
                ops.issue_file(store,profile,path)
                files.append(path)
            ops.allow(store,coordinator,reviewer)
            control = MailboxApi(bridge.Client(coordinator))
            records = root/'reviews.sqlite'
            head = 'a'*40
            prompt, launch = root/'prompt', root/'launch'
            prompt.write_text('Disposable PR review fixture. Review this pinned head.')
            os.environ['A2A_CLAUDE_SESSION'] = reviewer

            def cli(*args):
                return json.loads(subprocess.check_output([sys.executable,'-m','review.cli',
                    '--profile',coordinator,'--records',str(records),*args],text=True))

            def mcp(name, **args):
                request = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}}
                out = subprocess.check_output([sys.executable,'plugin/a2a/bridge.py','mcp'],
                                              text=True,input=json.dumps(request)+'\n')
                result = json.loads(out)['result']
                assert not result['isError']
                return json.loads(result['content'][0]['text'])

            created = cli('prepare','attempt',reviewer,head,str(prompt),str(launch))
            box = created['mailbox']
            assert created['status'] == 'launch unconfirmed'
            assert box in launch.read_text() and head in launch.read_text()
            assert mcp('doctor')['ok'] and mcp('bind',mailbox=box)['bound']
            assert cli('poll','attempt')['status'] == 'launch unconfirmed'
            mcp('send',mailbox=box,key='start',text='Review started',data={'type':'review.started','payload':{'head':head}})
            mcp('send',mailbox=box,key='wrong',text='Wrong SHA',data={'type':'review.findings','payload':{'head':'b'*40}})
            assert cli('poll','attempt')['status'] == 'started'
            assert cli('findings','attempt')['findings'] is None
            accepted = mcp('send',mailbox=box,key='right',text='Pinned review findings',
                           data={'type':'review.findings','payload':{'head':head}})
            assert cli('poll','attempt')['status'] == 'acknowledged'
            store.prune(time_ns()//1_000_000)
            try:
                control.read(box,None)
            except Exception as error:
                from review.coordinator import MailboxGone
                assert isinstance(error,MailboxGone)
            else:
                raise AssertionError('completed review mailbox is still active')
            assert cli('findings','attempt')['findings'] == accepted
            box = None
            print('PASS: deployed HTTPS review exchange via MCP; wrong SHA rejected; findings survived cleanup (no iTerm2 launch)')
        finally:
            try:
                if box is not None and control is not None:
                    from review.coordinator import MailboxGone
                    try:
                        control.close(box,'smoke-cleanup')
                    except MailboxGone:
                        pass
            finally:
                for file in files:
                    ops.revoke_file(store,file)


if __name__ == '__main__':
    smoke(sys.argv[1])
