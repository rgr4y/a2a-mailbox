"""Production WSGI application and temporary mailbox maintenance loop."""
import logging
import os
from threading import Thread
from time import sleep, time_ns

from . import audit, http, ops

logging.basicConfig(level=logging.INFO, format='%(name)s %(message)s')
log = logging.getLogger('a2a.cleanup')
store = ops.load(ops.root_path())
audit_store = audit.AuditStore(ops.root_path() / 'audit.sqlite')
audit_store.install()
app = http.application(store, audit_store=audit_store, public_origin=os.environ.get('A2A_PUBLIC_ORIGIN'),
                       self_register=os.environ.get('A2A_SELF_REGISTER') != '0')


def cleanup():
    while True:
        now = time_ns() // 1_000_000
        try:
            count = store.prune(now)
            if count:
                log.info('pruned=%d',count)
        except Exception:
            log.error('prune failed')
        try:
            audit_store.cleanup(now)
        except Exception:
            log.error('audit cleanup failed')
        sleep(60)


Thread(target=cleanup,name='mailbox-prune',daemon=True).start()
