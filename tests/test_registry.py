import tempfile
import unittest
from pathlib import Path
from a2a.identity import Identity, allow_peer, register
from a2a.registry import connect, install, open_sticky, open_temporary, list_active, get_active, UnapprovedPeer, UnknownPeer

class RegistryTest(unittest.TestCase):
    def test_open_temporary_without_grant_when_not_required(self):
        with tempfile.TemporaryDirectory() as directory:
            with connect(Path(directory) / 'mail.sqlite') as db:
                install(db)
                for s in ('owner','other'):
                    register(db, Identity(s,s))
                box = open_temporary(db,'owner',['other'],0)
                self.assertEqual([m.id for m in list_active(db,'other',1,0)],[box.id])
            db.close()

    def test_open_temporary_unknown_peer_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            with connect(Path(directory) / 'mail.sqlite') as db:
                install(db)
                register(db, Identity('owner','owner'))
                for grants in (False, True):
                    with self.assertRaises(UnknownPeer):
                        open_temporary(db,'owner',['nobody'],0,require_grants=grants)
            db.close()

    def test_restart_and_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mail.sqlite'
            with connect(path) as db:
                install(db)
                for s in ('owner','peer','other'):
                    register(db, Identity(s,s))
                allow_peer(db,'owner','peer')
                sticky = open_sticky(db,'owner',0)
                temp = open_temporary(db,'owner',['peer'],0,require_grants=True)
                with self.assertRaises(UnapprovedPeer):
                    open_temporary(db,'owner',['other'],0,require_grants=True)
            db.close()
            with connect(path) as db:
                self.assertEqual(open_sticky(db,'owner',1).id,sticky.id)
                self.assertEqual([m.id for m in list_active(db,'peer',1,0)],[temp.id])
                self.assertEqual(list_active(db,'other',1,0),[])
                self.assertIsNone(get_active(db,'other',temp.id,1))
                self.assertIsNone(get_active(db,'peer',sticky.id,1))
                self.assertIsNotNone(get_active(db,'peer',temp.id,86_400_000-1))
                self.assertIsNone(get_active(db,'peer',temp.id,86_400_000))
            db.close()
