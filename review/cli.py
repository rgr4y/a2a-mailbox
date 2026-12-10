"""Local Rakazo review entry point using the same HTTPS client as the plugin."""
import argparse
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from uuid import UUID

from .coordinator import UNSUPPORTED, MailboxGone, Review

bridge = import_module('plugin.a2a.bridge')


class MailboxApi:
    def __init__(self, client):
        self.client = client

    def call(self, *args, **kwargs):
        try:
            return self.client.call(*args, **kwargs)
        except bridge.Problem as error:
            if error.result['code'] == 'not_found':
                raise MailboxGone from None
            raise

    def open(self, key, peers):
        return self.call('POST', key=key, body={'type':'temporary','participants':peers})

    def read(self, box, after):
        return self.call('GET',f'/{box}/messages',after=after)

    def ack(self, box, message, key):
        return self.call('POST',f'/{box}/messages/{message}/ack',key=key)

    def close(self, box, key):
        return self.call('POST',f'/{box}/close',key=key)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile',type=UUID,required=True)
    parser.add_argument('--records',type=Path,required=True)
    cmd = parser.add_subparsers(dest='command',required=True)
    prepare = cmd.add_parser('prepare')
    prepare.add_argument('attempt')
    prepare.add_argument('reviewer')
    prepare.add_argument('head')
    prepare.add_argument('review_prompt',type=Path)
    prepare.add_argument('launch_prompt',type=Path)
    for name in ('poll','findings'):
        cmd.add_parser(name).add_argument('attempt')
    cfg = parser.parse_args()
    try:
        review = Review(cfg.records,MailboxApi(bridge.Client(str(cfg.profile))))
        if cfg.command == 'prepare':
            plan = review.prepare(cfg.attempt,cfg.reviewer,cfg.head,cfg.review_prompt.read_text(encoding='utf-8'))
            with cfg.launch_prompt.open('x',encoding='utf-8') as output:
                output.write(plan.prompt)
            print(f'a2a: {UNSUPPORTED}',file=sys.stderr)
            value = {'status':'launch unconfirmed','mailbox':plan.mailbox,'warning':UNSUPPORTED}
        elif cfg.command == 'poll':
            value = {'status':review.poll(cfg.attempt)}
        else:
            value = {'notice':bridge.UNTRUSTED,'findings':review.findings(cfg.attempt)}
    except bridge.Problem as error:
        print(json.dumps(error.result))
        raise SystemExit(1) from None
    except MailboxGone:
        print(json.dumps({'status':'mailbox unavailable'}))
        raise SystemExit(1) from None
    print(json.dumps(value))


if __name__ == '__main__':
    main()
