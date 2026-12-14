import os
import sqlite3
import tempfile
import unittest
import hashlib
import hmac
import base64
import struct
import zlib
from contextlib import closing
from pathlib import Path
from dataclasses import replace
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag

from plugin.src.rewind_core import Snapshot, Policy, Repository, QueryCancelled


class TestCrypto:
    def __init__(self):
        self.key = AESGCM.generate_key(bit_length=256)
        self.mac_key = os.urandom(32)
    def seal(self, data, aad):
        nonce = os.urandom(12)
        return nonce + AESGCM(self.key).encrypt(nonce, data, aad)
    def open(self, blob, aad):
        return AESGCM(self.key).decrypt(blob[:12], blob[12:], aad)
    def token(self, data):
        return hmac.digest(self.mac_key, data, 'sha256')


def avatar_fixture(color=32):
    def chunk(name,data):
        return struct.pack(">I",len(data))+name+data+struct.pack(">I",zlib.crc32(name+data))
    header=struct.pack(">IIBBBBB",16,16,8,6,0,0,0)
    pixels=(b"\x00"+bytes((color,50,80,255))*16)*16
    image=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",header)+chunk(b"IDAT",zlib.compress(pixels))+chunk(b"IEND",b"")
    return base64.b64encode(image).decode("ascii")


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'history.sqlite'
        self.crypto = TestCrypto()
        self.repo = Repository(self.path, self.crypto)
        self.policy = Policy(consent=True, recording=True, accounts=frozenset({'a', 'b'}), retention_days=None, limit=3)
        self.snap = Snapshot(account='a', dialog='d', message='m1', event='e1', category='personal', kind='message', title='Кириллица', sender='Test', text='SYNTHETIC_уникальный_маркер', published_ms=1000, revision='1')

    def tearDown(self):
        self.repo.close()
        self.tmp.cleanup()

    def test_isolation_dedup_revision_and_search(self):
        self.assertEqual(self.repo.add(self.snap, self.policy), 'saved')
        self.assertEqual(self.repo.add(self.snap, self.policy), 'duplicate')
        self.assertEqual(self.repo.add(replace(self.snap, account='b'), self.policy), 'saved')
        self.assertEqual(self.repo.add(replace(self.snap, revision='2'), self.policy), 'saved')
        rows, total = self.repo.query(('a',), search='КИРИЛЛИЦА')
        self.assertEqual(total, 2)
        self.assertEqual({r['revision'] for r in rows}, {'1', '2'})
        self.assertEqual(self.repo.query(())[1], 0)
        self.assertIsNone(self.repo.get(rows[0]['id'], ('b',)))

    def test_aad_fast_path_is_byte_identical_and_reads_legacy_ciphertext(self):
        from dataclasses import asdict
        from plugin.src.rewind_core import _json
        account=self.repo._account(self.snap.account)
        dedup=self.repo._dedup(self.snap)
        for id_ in ('123abc', '0'*32, 'legacy"id', 'кириллица', ''):
            for ts in (0, -1, 1000, 253402300799999):
                old=b"rewind:record:1\0"+_json([id_,account.hex(),dedup.hex(),ts])
                self.assertEqual(self.repo._aad(id_,account,dedup,ts),old)
        id_='a'*32
        payload=asdict(self.snap)
        payload.pop('archived')  # Old payload may omit the default.
        old=b"rewind:record:1\0"+_json([id_,account.hex(),dedup.hex(),self.snap.published_ms])
        with self.repo.conn:
            self.repo.conn.execute('INSERT INTO notifications VALUES (?,?,?,?,?,?,?)',
                (id_,account,dedup,self.snap.published_ms,self.crypto.seal(_json(payload),old),0,0))
        result=self.repo.get(id_,('a',))
        self.assertEqual(result['text'],self.snap.text)
        self.assertIs(result['archived'],False)

    def test_utf8_limits_and_search_fields(self):
        from plugin.src.rewind_core import _string
        for value in ('a'*4, 'ёё', '😀'):
            _string(value,4)
        for value in ('a'*5, 'ёёё', '😀a'):
            with self.assertRaises(ValueError):
                _string(value,4)
        self.repo.add(replace(self.snap,title='Alpha',sender='Бета',text='Straße'),self.policy)
        for term in ('ALPHA','БЕТА','STRASSE'):
            self.assertEqual(self.repo.query(('a',),search=term)[1],1)
        self.assertEqual(self.repo.query(('b',),search='STRASSE')[1],0)

    def test_search_filter_matches_uncached_unicode_sort_scope_and_updates(self):
        from unittest.mock import patch
        policy=replace(self.policy,limit=30)
        samples=(
            ("a","Straße","Бета","Ёжик 😀 123"),
            ("a","alpha","Beta","needle"+"z"*1100),
            ("a","a","bc","def"),
            ("b","Straße","Бета","Ёжик 😀 123"),
            ("a","КИРИЛЛИЦА","Σίσυφος","quote \" escape \\ needle"),
        )
        for i,(account,title,sender,body) in enumerate(samples):
            self.repo.add(replace(self.snap,account=account,event=str(i),message=str(i),
                title=title,sender=sender,text=body,published_ms=1000+i),policy)
        for scope in (("a",),("a","b"),("b",)):
            for term in ("strasse","БЕТА","😀 1","ЁЖИ","needle","abc","def","ΣΊΣ","\\ n","a","", "not present"):
                for sort in ("newest","oldest","source"):
                    # Disabling retention of entries is a full authenticated
                    # scan oracle, independent of warmed filter decisions.
                    self.repo.clear_search_filter()
                    with patch("plugin.src.rewind_core.SEARCH_FILTER_LIMIT",0):
                        expected=self.repo.query(scope,search=term,sort=sort,offset=0,limit=2)
                    self.repo.query(scope,search="initial warm")
                    self.assertEqual(self.repo.query(scope,search=term,sort=sort,offset=0,limit=2),expected)
        self.repo.query(("a",),search="needle")
        row=self.repo.query(("a",),search="needle")[0][0]
        self.repo.set_favorite([row["id"]],True,("a",))
        self.assertEqual(self.repo.query(("a",),search="needle",favorite=True)[1],1)
        self.repo.delete([row["id"]],("a",))
        self.assertEqual(self.repo.query(("a",),search="needle",favorite=True)[1],0)
        self.repo.add(replace(self.snap,event="fresh",text="needle new"),policy)
        self.assertTrue(any(x["event"]=="fresh" for x in self.repo.query(("a",),search="needle")[0]))

    def test_warm_negative_filter_does_not_hide_tampered_ciphertext(self):
        self.repo.add(self.snap,self.policy)
        self.assertEqual(self.repo.query(("a",),search="absent")[1],0)
        self.assertEqual(len(self.repo._search_filter.entries),1)
        with self.repo.conn:
            self.repo.conn.execute("UPDATE notifications SET payload=zeroblob(length(payload))")
        with self.assertRaises(InvalidTag):
            self.repo.query(("a",),search="absent")

    def test_filter_bound_expiration_and_scope_reset(self):
        from unittest.mock import patch
        for i in range(3):
            self.repo.add(replace(self.snap,event=str(i)),self.policy)
        with patch("plugin.src.rewind_core.SEARCH_FILTER_LIMIT",1):
            self.assertEqual(self.repo.query(("a",),search="маркер")[1],3)
            self.assertEqual(len(self.repo._search_filter.entries),1)
        old_key=self.repo._search_filter.key
        self.repo.query(("b",),search="m")
        self.assertIsNone(self.repo._search_filter.key)
        self.repo.query(("a",),search="маркер")
        self.assertNotEqual(old_key,self.repo._search_filter.key)
        self.repo._search_filter.deadline=0
        self.repo.expire_search_filter()
        self.assertEqual(self.repo._search_filter.entries,{})
        self.assertIsNone(self.repo._search_filter.key)

    def test_chunk_mask_matches_full_mask_at_every_unicode_boundary(self):
        from random import Random
        rng=Random(20261203)
        alphabet="абвёABCßİΣ😀𐍈 123"
        filt=self.repo._search_filter
        filt.prepare(("a",))
        gram_memo={}
        chunk_memo={}
        for size in range(1,130):
            value="".join(rng.choice(alphabet) for _ in range(size)).casefold()
            self.assertEqual(filt._chunk_mask(value,gram_memo,chunk_memo),
                             filt.mask(value,gram_memo))

    def test_cancelled_cold_search_remains_correct_on_resume(self):
        policy=replace(self.policy,limit=100)
        for i in range(100):
            self.repo.add(replace(self.snap,event=str(i),text="needle" if i%2 else "other"),policy)
        checks=iter((False,False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.query(("a",),search="needle",cancelled=lambda:next(checks))
        self.assertLess(len(self.repo._search_filter.entries),100)
        actual=self.repo.query(("a",),search="needle")
        self.repo.clear_search_filter()
        self.assertEqual(actual,self.repo.query(("a",),search="needle"))

    def test_negative_term_memo_prefix_rotation_and_integrity_without_bloom(self):
        from unittest.mock import patch
        policy=replace(self.policy,limit=10)
        self.repo.add(replace(self.snap,event="one",text="Straße needle"),policy)
        self.repo.add(replace(self.snap,event="two",text="needle 19"),policy)
        self.repo.add(replace(self.snap,event="three",text="ordinary"),policy)
        with patch("plugin.src.rewind_core.SEARCH_FILTER_BUILD_BUDGET",0),patch("plugin.src.rewind_core.SEARCH_FILTER_TERMS",2):
            for term,count in (("strasse",1),("strasse needle",1),("needle",2),
                               ("ordinary",1),("needle 19",1),("STRASSE",1)):
                self.assertEqual(self.repo.query(("a",),search=term)[1],count)
            self.repo.query(("a",),search="absent")
            self.assertTrue(self.repo._search_filter.entries)
            with self.repo.conn:
                self.repo.conn.execute("UPDATE notifications SET payload=zeroblob(length(payload))")
            with self.assertRaises(InvalidTag):
                self.repo.query(("a",),search="absent")

    def test_policy_exclusions_and_favorite_capacity(self):
        self.assertEqual(self.repo.add(self.snap, Policy()), 'excluded')
        self.assertEqual(self.repo.add(self.snap, replace(self.policy, exclusions=frozenset({('a','d')}))), 'excluded')
        one = replace(self.policy, limit=1)
        self.assertEqual(self.repo.add(self.snap, one), 'saved')
        rid = self.repo.query(('a',))[0][0]['id']
        self.assertEqual(self.repo.set_favorite([rid], True, ('a',)), 1)
        self.assertTrue(self.repo.protected_capacity(one))
        self.assertEqual(self.repo.add(replace(self.snap, message='m2', event='e2'), one), 'capacity')
        self.assertEqual(self.repo.count(), 1)
        self.assertEqual(self.repo.set_favorite([rid], False, ('a',)), 1)
        self.assertFalse(self.repo.protected_capacity(one))
        self.assertEqual(self.repo.add(replace(self.snap, message='m2', event='e2'), one), 'saved')
        self.assertIsNone(self.repo.get(rid, ('a',)))

    def test_import_cancellation_rolls_back(self):
        from dataclasses import asdict
        rows=[asdict(self.snap),asdict(replace(self.snap,event="e2",message="2"))]
        checks=iter((False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.import_rows(rows,("a",),self.policy,cancelled=lambda:next(checks))
        self.assertEqual(self.repo.count(),0)

    def test_import_retention_rejects_expired_rows_atomically(self):
        from dataclasses import asdict
        import time
        policy=replace(self.policy,retention_days=7)
        fresh=asdict(replace(self.snap,published_ms=int(time.time()*1000),event="fresh"))
        old=asdict(self.snap)
        with self.assertRaisesRegex(ValueError,"import_expired"):
            self.repo.import_rows([fresh,old],("a",),policy)
        self.assertEqual(self.repo.count(),0)
        self.assertEqual(self.repo.import_rows([dict(old,favorite=True)],("a",),policy)["saved"],1)
        self.assertEqual(self.repo.import_rows([old],("a",),policy)["duplicates"],1)
        self.assertTrue(self.repo.query(("a",))[0][0]["favorite"])

    def test_delete_cancellation_rolls_back(self):
        self.repo.add(self.snap,self.policy)
        rid=self.repo.query(("a",))[0][0]["id"]
        checks=iter((False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.delete([rid],("a",),cancelled=lambda:next(checks))
        self.assertIsNotNone(self.repo.get(rid,("a",)))

    def test_cancelled_page_category_clear_and_export_do_not_complete(self):
        self.repo.add(self.snap,self.policy)
        for action in (
            lambda cancel:self.repo.query(("a",),cancelled=cancel),
            lambda cancel:self.repo.clear(("a",),category="personal",cancelled=cancel),
            lambda cancel:self.repo.export_rows(("a",),cancelled=cancel),
        ):
            with self.assertRaises(QueryCancelled):
                action(lambda:True)
        self.assertEqual(self.repo.count(),1)

    def test_statistics_calendar_boundaries_and_scope(self):
        from datetime import datetime,timezone,timedelta
        tz=timezone(timedelta(hours=4))
        midnight=datetime(2026,12,3,tzinfo=tz)
        start=int(midnight.timestamp()*1000)
        end=int((midnight+timedelta(days=1)).timestamp()*1000)
        policy=replace(self.policy,limit=10)
        for i,(account,stamp) in enumerate((("a",start-1),("a",start),("a",end-1),("a",end),("b",start))):
            self.repo.add(replace(self.snap,account=account,event=str(i),published_ms=stamp),policy)
        stats=self.repo.stats(("a",),start_ms=start,end_ms=end,tz=tz)
        self.assertEqual(stats["total"],2)
        self.assertEqual(stats["days"],{"2026-12-03":2})
        self.assertEqual(stats["hours"],{"0":1,"23":1})
        self.assertEqual(stats["accounts"],{"a":2})

    def test_avatar_dedup_encrypted_reference_and_lazy_page_materialization(self):
        from unittest.mock import patch
        from plugin.src.rewind_core import AVATAR_AAD
        image=avatar_fixture()
        other=avatar_fixture(64)
        policy=replace(self.policy,limit=20)
        for i in range(10):
            self.repo.add(replace(self.snap,event=str(i),published_ms=1000+i,
                avatar_png=other if i==0 else image),policy)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],2)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatar_links").fetchone()[0],10)
        raw=self.repo.conn.execute("SELECT * FROM notifications ORDER BY published_ms DESC LIMIT 1").fetchone()
        aad=self.repo._aad(raw["id"],raw["account_token"],raw["dedup"],raw["published_ms"])
        payload=self.crypto.open(raw["payload"],aad)
        self.assertNotIn(image.encode(),payload)
        self.assertNotIn(b'"avatar_png"',payload)
        self.assertIn(b'"avatar_ref"',payload)
        png=base64.b64decode(image)
        for ref,encrypted in self.repo.conn.execute("SELECT ref,payload FROM rewind_avatars"):
            self.assertNotEqual(ref,hashlib.sha256(png).digest())
            self.assertNotIn(png,encrypted)
        with patch.object(self.crypto,"open",wraps=self.crypto.open) as opened:
            page,total=self.repo.query(("a",),search="маркер",limit=3)
            self.assertEqual(total,10)
            self.assertEqual([row["avatar_png"] for row in page],[image]*3)
            self.assertTrue(all("avatar_ref" not in row for row in page))
            self.assertEqual(sum(call.args[1].startswith(AVATAR_AAD) for call in opened.call_args_list),1)
            opened.reset_mock()
            self.assertEqual(self.repo.stats(("a",),product=True)["total"],10)
            self.assertFalse(any(call.args[1].startswith(AVATAR_AAD) for call in opened.call_args_list))
            opened.reset_mock()
            self.assertEqual(self.repo.query(("a",),search="absent")[1],0)
            self.assertFalse(any(call.args[1].startswith(AVATAR_AAD) for call in opened.call_args_list))
            opened.reset_mock()
            self.assertEqual(self.repo.get(page[0]["id"],("a",))["avatar_png"],image)
            self.assertEqual(sum(call.args[1].startswith(AVATAR_AAD) for call in opened.call_args_list),1)
        self.repo.close()
        for file in self.path.parent.iterdir():
            contents=file.read_bytes()
            self.assertNotIn(png,contents)
            self.assertNotIn(image.encode(),contents)
            self.assertNotIn(hashlib.sha256(png).digest(),contents)
        self.repo=Repository(self.path,self.crypto)
        self.assertEqual(self.repo.query(("a",),sort="oldest",limit=1)[0][0]["avatar_png"],other)

    def test_avatar_additive_migration_keeps_legacy_inline_ciphertext(self):
        from dataclasses import asdict
        from plugin.src.rewind_core import _json
        image=avatar_fixture()
        snapshot=replace(self.snap,avatar_png=image)
        id_="b"*32
        account=self.repo._account(snapshot.account)
        dedup=self.repo._dedup(snapshot)
        payload=self.crypto.seal(_json(asdict(snapshot)),self.repo._aad(id_,account,dedup,snapshot.published_ms))
        with self.repo.conn:
            self.repo.conn.execute("DROP TRIGGER rewind_avatar_unlink")
            self.repo.conn.execute("DROP TABLE rewind_avatar_links")
            self.repo.conn.execute("DROP TABLE rewind_avatars")
            self.repo.conn.execute("INSERT INTO notifications VALUES (?,?,?,?,?,?,?)",
                (id_,account,dedup,snapshot.published_ms,payload,1,1))
        self.repo.close()
        self.repo=Repository(self.path,self.crypto)
        self.assertEqual(self.repo.get(id_,("a",))["avatar_png"],image)
        self.assertEqual(self.repo.add(replace(snapshot,event="new"),self.policy),"saved")
        self.assertEqual(self.repo.conn.execute("SELECT payload FROM notifications WHERE id=?",(id_,)).fetchone()[0],payload)
        self.assertEqual(self.repo.conn.execute("PRAGMA user_version").fetchone()[0],2)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],1)
        self.assertEqual([r["avatar_png"] for r in self.repo.export_rows(("a",))],[image,image])
        self.assertEqual(self.repo.stats(("a",),product=True)["sources"][0]["avatar_png"],image)

    def _make_legacy_avatar_database(self,snapshots):
        from dataclasses import asdict
        from plugin.src.rewind_core import _json
        records={}
        with self.repo.conn:
            self.repo.conn.execute("DROP TRIGGER rewind_avatar_unlink")
            self.repo.conn.execute("DROP TABLE rewind_avatar_links")
            self.repo.conn.execute("DROP TABLE rewind_avatars")
            for i,snapshot in enumerate(snapshots):
                id_=f"{i+1:032x}"
                account=self.repo._account(snapshot.account)
                dedup=self.repo._dedup(snapshot)
                aad=self.repo._aad(id_,account,dedup,snapshot.published_ms)
                payload=self.crypto.seal(_json(asdict(snapshot)),aad)
                self.repo.conn.execute("INSERT INTO notifications VALUES (?,?,?,?,?,?,?)",
                    (id_,account,dedup,snapshot.published_ms,payload,0,0))
                records[id_]=payload
        # Remove the free pages from dropped tables, so the extension
        # genuinely fails to allocate its required pages.
        self.repo.conn.execute("VACUUM")
        self.repo.close()
        return records

    def _open_legacy_at_page_limit(self):
        from unittest.mock import patch
        connect=sqlite3.connect
        def limited(*args,**kwargs):
            conn=connect(*args,**kwargs)
            pages=conn.execute("PRAGMA page_count").fetchone()[0]
            conn.execute("PRAGMA max_page_count="+str(pages))
            return conn
        with patch("plugin.src.rewind_core.sqlite3.connect",side_effect=limited):
            self.repo=Repository(self.path,self.crypto)
        self.assertFalse(self.repo.avatar_schema_ready)
        self.assertFalse(self.repo._avatar_schema_objects())

    def test_avatar_schema_full_fallback_preserves_history_and_retries(self):
        image=avatar_fixture()
        records=self._make_legacy_avatar_database((
            replace(self.snap,event="first",avatar_png=image),
            replace(self.snap,event="second",avatar_png=image,published_ms=2000),
        ))
        self._open_legacy_at_page_limit()
        self.assertEqual(self.repo.query(("a",))[1],2)
        self.assertEqual(self.repo.stats(("a",),product=True)["sources"][0]["avatar_png"],image)
        self.assertEqual(self.repo.get("00000000000000000000000000000001",("a",))["avatar_png"],image)
        first_id,second_id=records
        self.assertEqual(self.repo.delete([first_id],("a",)),1)
        with self.assertRaises(sqlite3.OperationalError) as error:
            self.repo.ensure_avatar_schema()
        self.assertEqual(error.exception.sqlite_errorcode,sqlite3.SQLITE_FULL)
        self.assertFalse(self.repo.avatar_schema_ready)
        with self.assertRaises(sqlite3.OperationalError) as error:
            self.repo.add(replace(self.snap,event="third",avatar_png=image),self.policy)
        self.assertEqual(error.exception.sqlite_errorcode,sqlite3.SQLITE_FULL)
        self.assertFalse(self.repo._avatar_schema_objects())
        self.assertEqual(self.repo.count(),1)
        self.assertEqual(self.repo.conn.execute("SELECT payload FROM notifications WHERE id=?",(second_id,)).fetchone()[0],records[second_id])
        self.repo.conn.execute("PRAGMA max_page_count=100000")
        self.repo.ensure_avatar_schema()
        self.assertTrue(self.repo.avatar_schema_ready)
        self.assertEqual(self.repo.add(replace(self.snap,event="third",avatar_png=image),self.policy),"saved")
        self.assertEqual(self.repo.conn.execute("SELECT payload FROM notifications WHERE id=?",(second_id,)).fetchone()[0],records[second_id])
        self.assertEqual(self.repo.query(("a",))[1],2)
        self.assertEqual(self.repo.stats(("a",),product=True)["sources"][0]["avatar_png"],image)
        self.repo.close()
        self.repo=Repository(self.path,self.crypto)
        self.assertTrue(self.repo.avatar_schema_ready)
        self.assertEqual([row["avatar_png"] for row in self.repo.query(("a",))[0]],[image,image])

    def test_avatar_schema_deferred_clear_and_lazy_migration_rollback(self):
        image=avatar_fixture()
        self._make_legacy_avatar_database((replace(self.snap,avatar_png=image),))
        self._open_legacy_at_page_limit()
        self.assertEqual(self.repo.clear_all_local(cancelled=None,expected_count=1),1)
        self.assertFalse(self.repo.avatar_schema_ready)
        self.assertFalse(self.repo._avatar_schema_objects())
        self.repo.conn.execute("PRAGMA max_page_count=100000")
        checks=iter((False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.add(replace(self.snap,event="cancelled",avatar_png=image),self.policy,
                          cancelled=lambda:next(checks))
        self.assertFalse(self.repo.avatar_schema_ready)
        self.assertFalse(self.repo._avatar_schema_objects())
        self.assertEqual(self.repo.count(),0)
        self.assertEqual(self.repo.add(replace(self.snap,event="saved",avatar_png=image),self.policy),"saved")
        self.assertTrue(self.repo.avatar_schema_ready)
        self.assertEqual(self.repo.query(("a",))[0][0]["avatar_png"],image)
        self.assertEqual(self.repo.clear_all_local(cancelled=None,expected_count=1),1)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],0)

    def test_avatar_schema_deferred_import_rollback(self):
        from dataclasses import asdict
        image=avatar_fixture()
        self._make_legacy_avatar_database((self.snap,))
        self._open_legacy_at_page_limit()
        self.repo.conn.execute("PRAGMA max_page_count=100000")
        rows=[asdict(replace(self.snap,event="new",avatar_png=image)),{"invalid":True}]
        with self.assertRaises(ValueError):
            self.repo.import_rows(rows,("a",),self.policy)
        self.assertFalse(self.repo.avatar_schema_ready)
        self.assertFalse(self.repo._avatar_schema_objects())
        self.assertEqual(self.repo.count(),1)
        rows=[asdict(replace(self.snap,event=str(i),avatar_png=image)) for i in range(2)]
        self.assertEqual(self.repo.import_rows(rows,("a",),self.policy),{"saved":2,"duplicates":0})
        self.assertTrue(self.repo.avatar_schema_ready)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],1)

    def test_avatar_schema_missing_or_partial_extension_rejects_ref_history(self):
        image=avatar_fixture()
        self.repo.add(self.snap,self.policy)
        self.repo.add(replace(self.snap,event="with-avatar",avatar_png=image),self.policy)
        self.repo.close()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TRIGGER rewind_avatar_unlink")
        with self.assertRaisesRegex(ValueError,"avatar_schema_integrity"):
            Repository(self.path,self.crypto)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TABLE rewind_avatar_links")
            conn.execute("DROP TABLE rewind_avatars")
        with self.assertRaisesRegex(ValueError,"avatar_schema_integrity"):
            Repository(self.path,self.crypto)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0],2)

    def test_stats_inline_and_cas_consensus_is_image_based(self):
        image=avatar_fixture()
        policy=replace(self.policy,limit=20)
        self._make_legacy_avatar_database((
            replace(self.snap,event="legacy",avatar_png=image),
            replace(self.snap,event="legacy-repeat",avatar_png=image),
        ))
        self.repo=Repository(self.path,self.crypto)
        self.repo.add(replace(self.snap,event="cas",avatar_png=image,published_ms=2000),policy)
        self.repo.add(replace(self.snap,dialog="separate",event="other",avatar_png=avatar_fixture(64)),policy)
        from unittest.mock import patch
        with patch.object(self.repo,"_avatar_token",wraps=self.repo._avatar_token) as token:
            stats=self.repo.stats(("a",),product=True)
            sources={row["dialog"]:row for row in stats["sources"]}
            self.assertEqual(sources["d"]["avatar_png"],image)
            self.assertEqual(sources["d"]["count"],3)
            self.assertEqual(sources["separate"]["avatar_png"],avatar_fixture(64))
            # One legacy HMAC plus one materialization per distinct source.
            self.assertEqual(token.call_count,3)
        self.repo.add(replace(self.snap,event="different",avatar_png=avatar_fixture(96),published_ms=3000),policy)
        self.repo.add(replace(self.snap,event="same-again",avatar_png=image,published_ms=4000),policy)
        self.assertNotIn("avatar_png",self.repo.stats(("a",),product=True)["sources"][0])

    def test_avatar_reference_rejects_projection_swap_and_ciphertext_swap(self):
        from plugin.src.rewind_core import AVATAR_AAD
        for i,color in enumerate((32,64)):
            self.repo.add(replace(self.snap,event=str(i),published_ms=1000+i,avatar_png=avatar_fixture(color)),self.policy)
        first,second=self.repo.query(("a",),sort="oldest")[0]
        def link(id_):
            return self.repo.conn.execute("SELECT avatar_ref FROM rewind_avatar_links WHERE notification_id=?",(id_,)).fetchone()[0]
        first_ref,second_ref=link(first["id"]),link(second["id"])
        with self.repo.conn:
            self.repo.conn.execute("UPDATE rewind_avatar_links SET avatar_ref=? WHERE notification_id=?",(second_ref,first["id"]))
        with self.assertRaisesRegex(ValueError,"avatar_integrity"):
            self.repo.get(first["id"],("a",))
        with self.repo.conn:
            self.repo.conn.execute("UPDATE rewind_avatar_links SET avatar_ref=? WHERE notification_id=?",(first_ref,first["id"]))
            blob=self.repo.conn.execute("SELECT payload FROM rewind_avatars WHERE ref=?",(second_ref,)).fetchone()[0]
            self.repo.conn.execute("UPDATE rewind_avatars SET payload=? WHERE ref=?",(blob,first_ref))
        with self.assertRaises(InvalidTag):
            self.repo.get(first["id"],("a",))
        with self.repo.conn:
            forged=self.crypto.seal(base64.b64decode(second["avatar_png"]),AVATAR_AAD+first_ref)
            self.repo.conn.execute("UPDATE rewind_avatars SET payload=? WHERE ref=?",(forged,first_ref))
        with self.assertRaisesRegex(ValueError,"avatar_integrity"):
            self.repo.get(first["id"],("a",))
        with self.repo.conn:
            self.repo.conn.execute("DELETE FROM rewind_avatar_links WHERE notification_id=?",(first["id"],))
        with self.assertRaisesRegex(ValueError,"avatar_integrity"):
            self.repo.get(first["id"],("a",))
        self.assertEqual(self.repo.get(second["id"],("a",)),second)

    def test_avatar_orphan_cleanup_and_rollback(self):
        image=avatar_fixture()
        policy=replace(self.policy,limit=10)
        self.repo.add(replace(self.snap,avatar_png=image),policy)
        self.repo.add(replace(self.snap,account="b",avatar_png=image),policy)
        self.repo.add(replace(self.snap,event="unique",avatar_png=avatar_fixture(64)),policy)
        def counts():
            return tuple(self.repo.conn.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]
                for table in ("notifications","rewind_avatar_links","rewind_avatars"))
        self.assertEqual(counts(),(3,3,2))
        checks=iter((False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.add(replace(self.snap,event="cancelled",avatar_png=avatar_fixture(96)),policy,
                          cancelled=lambda:next(checks))
        self.assertEqual(counts(),(3,3,2))
        first=self.repo.query(("a",),limit=2)[0]
        shared=next(row for row in first if row["avatar_png"]==image)
        checks=iter((False,True))
        with self.assertRaises(QueryCancelled):
            self.repo.delete([shared["id"]],("a",),cancelled=lambda:next(checks))
        self.assertEqual(counts(),(3,3,2))
        self.assertEqual(self.repo.delete([shared["id"]],("a",)),1)
        self.assertEqual(counts(),(2,2,2))
        self.assertEqual(self.repo.clear(("a",)),1)
        self.assertEqual(counts(),(1,1,1))
        with self.repo.conn:
            self.repo._store_avatar(base64.b64decode(avatar_fixture(128)))
        self.assertEqual(counts(),(1,1,2))
        self.assertEqual(self.repo.clear_all_local(cancelled=None,expected_count=1),1)
        self.assertEqual(counts(),(0,0,0))

    def test_avatar_cleanup_with_legacy_sqlite_connection(self):
        image=avatar_fixture()
        self.repo.add(replace(self.snap,avatar_png=image),self.policy)
        self.repo.close()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("DELETE FROM notifications")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rewind_avatar_links").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],0)
        self.repo=Repository(self.path,self.crypto)
        self.assertEqual(self.repo.count(),0)

    def test_avatar_noncanonical_legacy_value_roundtrips(self):
        image=avatar_fixture()
        # A redundant pad on an otherwise unpadded base64 string is accepted
        # by the legacy validator. Preserve the exact bytes if encountered.
        raw=base64.b64decode(image)
        if image.endswith("="):
            alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
            pos=len(image.rstrip("="))-1
            image=image[:pos]+alphabet[alphabet.index(image[pos])+1]+image[pos+1:]
        else:
            image+="="
        self.assertEqual(base64.b64decode(image,validate=True),raw)
        self.repo.add(replace(self.snap,avatar_png=image),self.policy)
        self.assertEqual(self.repo.query(("a",))[0][0]["avatar_png"],image)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],0)

    def test_avatar_backup_import_preserves_exact_values_and_dedups(self):
        image=avatar_fixture()
        policy=replace(self.policy,limit=10)
        self.repo.add(replace(self.snap,avatar_png=image),policy)
        rows=self.repo.export_rows(("a",))
        self.assertEqual(rows[0]["avatar_png"],image)
        self.assertEqual(self.repo.import_rows(rows,("a",),policy),{"saved":0,"duplicates":1})
        duplicate_content=dict(rows[0],event="another")
        self.assertEqual(self.repo.import_rows([duplicate_content],("a",),policy),{"saved":1,"duplicates":0})
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],1)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatar_links").fetchone()[0],2)
        self.assertEqual(self.repo.prune(replace(policy,limit=1)),True)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatars").fetchone()[0],1)
        self.assertEqual(self.repo.conn.execute("SELECT COUNT(*) FROM rewind_avatar_links").fetchone()[0],1)

    def test_multi_account_pages_and_search_match_single_account_order(self):
        policy=replace(self.policy,accounts=frozenset({"a","b","c"}),limit=300)
        for i in range(150):
            self.repo.add(replace(self.snap,account=("a","b","c")[i%3],
                event=str(i),published_ms=1000+i//7,
                text="needle" if i%2 else "other"),policy)
        for account in ("a","b"):
            for row in self.repo.query((account,),limit=500)[0][::3]:
                self.repo.mark_viewed(row["id"],(account,))
        for sort in ("newest","oldest"):
            for search in ("","needle"):
                for viewed in (None,True):
                    options=dict(search=search,viewed=viewed,start_ms=1003,end_ms=1019,sort=sort)
                    expected=[]
                    for account in ("a","b"):
                        expected.extend(self.repo.query((account,),limit=500,**options)[0])
                    expected.sort(key=lambda row:(row["published_ms"],row["id"]),reverse=sort=="newest")
                    for offset in (0,7,30,100000):
                        rows,total=self.repo.query(("a","b"),offset=offset,limit=9,**options)
                        self.assertEqual(total,len(expected))
                        self.assertEqual(rows,expected[offset:offset+9])
        with self.assertRaises(QueryCancelled):
            self.repo.query(("a","b"),search="needle",cancelled=lambda:True)

    def test_product_stats_preserve_source_latest_and_hide_legacy_flags(self):
        policy=replace(self.policy,limit=10)
        for i,(account,dialog,title,stamp) in enumerate((
                ("a","d","Old",1000),("a","d","New",2000),
                ("a","e","Other",3000),("b","d","Separate",4000))):
            self.repo.add(replace(self.snap,account=account,dialog=dialog,
                title=title,event=str(i),published_ms=stamp),policy)
        result=self.repo.stats(iter(("a","b")),product=True)
        self.assertEqual(result["total"],4)
        self.assertEqual(result["sources"][0],dict(account="a",dialog="d",title="New",count=2))
        self.assertEqual(result["accounts"],{"a":3,"b":1})
        self.assertFalse({"viewed","favorites","categories"} & set(result))

    def test_capture_cancellation_rolls_back_insert_and_capacity_prune(self):
        policy = replace(self.policy, limit=1)
        self.assertEqual(self.repo.add(self.snap, policy), 'saved')
        original = self.repo.query(('a',))[0][0]
        other = replace(self.snap, event='new', message='new')
        # Simulate a revoked capture authorization after encryption/insert.
        with self.assertRaises(QueryCancelled):
            self.repo.add(other, policy, cancelled=lambda: self.repo.conn.execute(
                'SELECT COUNT(*) FROM notifications WHERE id=?', (original['id'],)
            ).fetchone()[0] == 0)
        self.assertEqual(self.repo.count(), 1)
        self.assertEqual(self.repo.get(original['id'], ('a',)), original)

    def test_capacity_refusal_preserves_existing_nonfavorite_records(self):
        for i in range(3):
            self.assertEqual(self.repo.add(replace(self.snap,event=str(i)),self.policy),"saved")
        before=self.repo.query(("a",))[0]
        self.repo.set_favorite([before[0]["id"],before[1]["id"]],True,("a",))
        before=self.repo.query(("a",))[0]
        self.assertEqual(self.repo.add(replace(self.snap,event="new"),
                                      replace(self.policy,limit=1)),"capacity")
        self.assertEqual(self.repo.query(("a",))[0],before)

    def test_commit_guard_covers_final_cancel_and_durable_commit(self):
        from contextlib import contextmanager
        entered=[]
        @contextmanager
        def guard():
            entered.append("enter")
            try:
                yield
                self.assertFalse(self.repo.conn.in_transaction)
            finally:
                entered.append("exit")
        def cancel():
            # The first check is before insertion; the final one must be
            # inside the same guard as the actual commit.
            if self.repo.count():
                self.assertEqual(entered,["enter"])
            return False
        self.assertEqual(self.repo.add(self.snap,self.policy,cancelled=cancel,
                                      commit_guard=guard()),"saved")
        self.assertEqual(entered,["enter","exit"])
        self.assertEqual(self.repo.count(),1)

    def test_commit_guard_rechecks_cancellation_and_rolls_back(self):
        from contextlib import contextmanager
        revoked=False
        @contextmanager
        def guard():
            nonlocal revoked
            revoked=True
            yield
        with self.assertRaises(QueryCancelled):
            self.repo.add(self.snap,self.policy,cancelled=lambda:revoked,
                          commit_guard=guard())
        self.assertEqual(self.repo.count(),0)

    def test_persistence_encryption_and_tamper(self):
        self.repo.add(self.snap, self.policy)
        self.repo.set_settings({'secret':'SYNTHETIC_уникальный_маркер'})
        self.repo.close()
        for f in self.path.parent.iterdir():
            self.assertNotIn(self.snap.text.encode(), f.read_bytes())
        self.repo = Repository(self.path, self.crypto)
        self.assertEqual(self.repo.get_settings()['secret'], self.snap.text)
        self.assertEqual(self.repo.query(('a',))[0][0]['text'], self.snap.text)
        self.repo.close()
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("UPDATE notifications SET payload = zeroblob(length(payload))")
        # A corrupt record is detected even before the UI can query it.
        with self.assertRaises(InvalidTag):
            Repository(self.path, self.crypto)
        with closing(sqlite3.connect(self.path)) as con, con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 1)

    def test_schema_migration_preserves_data(self):
        self.repo.add(self.snap, self.policy)
        self.repo.close()
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("DROP INDEX idx_notifications_account_time")
            con.execute("DROP INDEX idx_notifications_time")
            con.execute("PRAGMA user_version=1")
        self.repo = Repository(self.path, self.crypto)
        self.assertEqual(self.repo.query(('a',))[0][0]['text'], self.snap.text)
        self.assertEqual(self.repo.conn.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_wrong_key_never_overwrites(self):
        self.repo.add(self.snap, self.policy)
        self.repo.close()
        with self.assertRaises(InvalidTag):
            Repository(self.path, TestCrypto())
        self.repo = Repository(self.path, self.crypto)
        self.assertEqual(self.repo.count(), 1)

    def test_flags_stats_and_clear(self):
        self.repo.add(self.snap, self.policy)
        rid = self.repo.query(('a',))[0][0]['id']
        self.assertFalse(self.repo.mark_viewed(rid, ('b',)))
        self.assertTrue(self.repo.mark_viewed(rid, ('a',)))
        self.repo.set_favorite([rid], True, ('a',))
        stats = self.repo.stats(('a',))
        self.assertEqual((stats['total'], stats['viewed'], stats['favorites']), (1,1,1))
        self.assertEqual(self.repo.query(('a',), viewed=False)[1], 0)
        self.assertEqual(self.repo.clear(('b',)), 0)
        self.assertEqual(self.repo.clear(('a',), category='personal'), 1)
        self.assertEqual(self.repo.count(), 0)

    def test_import_atomic_reject_malformed_or_wrong_account(self):
        self.repo.add(self.snap, self.policy)
        rows = self.repo.export_rows(('a',))
        self.assertEqual(self.repo.import_rows(rows, ('a',), self.policy)['duplicates'], 1)
        wrong = dict(rows[0], account='b', event='other')
        with self.assertRaises(ValueError):
            self.repo.import_rows([wrong], ('a',), self.policy)
        good = dict(rows[0], event='new', message='new')
        with self.assertRaises(ValueError):
            self.repo.import_rows([good, {'invalid': True}], ('a',), self.policy)
        self.assertEqual(self.repo.count(), 1)


if __name__ == '__main__':
    unittest.main()
