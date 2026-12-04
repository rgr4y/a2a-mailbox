"""Production WSGI application and temporary mailbox maintenance loop."""
import logging
from threading import Thread
from time import sleep, time_ns

from . import http, ops

logging.basicConfig(level=logging.INFO, format='%(name)s %(message)s')
log = logging.getLogger('a2a.cleanup')
store = ops.load(ops.root_path())
app = http.application(store)


def cleanup():
    while True:
        try:
            count = store.prune(time_ns() // 1_000_000)
            if count:
                log.info('pruned=%d',count)
        except Exception:
            log.error('prune failed')
        sleep(60)


Thread(target=cleanup,name='mailbox-prune',daemon=True).start()
