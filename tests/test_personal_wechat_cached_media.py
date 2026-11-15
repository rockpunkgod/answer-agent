"""Anonymous original-media cache fixtures, never client or network access."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from PIL import Image
from helpdesk.collector_storage import CollectorStore
from helpdesk.message_sources import MessageBatch,SyncMode
from helpdesk.personal_wechat_replica import cached_personal_original
from helpdesk.personal_wechat_source import PersonalWeChatSource,digest
from tests.test_personal_wechat_source import Reader,row


class CachedPersonalMediaTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.private=self.root/'data/private/runtime'
        self.attachments=self.private/'attachments';self.attachments.mkdir(parents=True)
        self.store=CollectorStore(self.private/'collector.sqlite')
        self.rooms={'100@chatroom':'测试','200@chatroom':'English B','300@chatroom':'English C'}
        xml='<msg><img md5="'+'ab'*16+'" length="120" hdlength="240" cdnhdwidth="12" cdnhdheight="16" /></msg>'
        reader=Reader();reader.value['rows']=[row(kind=3,text=xml),row(local_id=2,seq=11,kind=3,text=xml)]
        source=PersonalWeChatSource(reader,account_id='wxid_self',rooms=self.rooms,
            room_id='100@chatroom',test_room_ids=['100@chatroom'])
        batch=source.fetch_page(None,SyncMode.BACKFILL,10)
        self.origin,self.target=batch.messages
        self.store.persist_batch(source.source_name,SyncMode.BACKFILL,batch,None)
        folder=self.attachments/(digest(self.origin.raw_payload['locator'])+'-original');folder.mkdir()
        self.file=folder/'fixture.png';Image.new('RGB',(12,16),'white').save(self.file)
        self.hash=sha256(self.file.read_bytes()).hexdigest()
        with self.store.connect() as db:
            db.execute('UPDATE messages SET local_media_path=?,media_hash=? WHERE message_id=?',
                (str(self.file),self.hash,self.origin.message_id))
            db.execute("UPDATE message_media SET local_path=?,hash=?,size=?,downloaded_at=?,status='READY' WHERE message_id=?",
                (str(self.file),self.hash,self.file.stat().st_size,'2026-10-21T01:00:00+00:00',self.origin.message_id))

    def cached(self,**kw):
        return cached_personal_original(self.store,self.target.message_id,self.attachments,
            **(dict(account_id='wxid_self',room_id='100@chatroom')|kw))

    def test_same_declaration_reuses_verified_original_with_exact_origin(self):
        before=dict(self.store.get_message(self.target.message_id))
        result=self.cached()
        self.assertEqual(result['status'],'CACHED_ORIGINAL_REUSED')
        self.assertEqual(result['message_id'],self.target.message_id)
        self.assertEqual(result['cache_origin_message_id'],self.origin.message_id)
        self.assertEqual(result['sha256'],self.hash)
        self.assertFalse(result['new_original_downloaded'])
        self.assertTrue(result['original_attachment'])
        self.assertEqual(dict(self.store.get_message(self.target.message_id)),before)

    def test_changed_image_metadata_even_same_md5_cannot_reuse(self):
        with self.store.connect() as db:
            db.execute('UPDATE messages SET raw_content=replace(raw_content,?,?) WHERE message_id=?',
                ('hdlength="240"','hdlength="999"',self.target.message_id))
        self.assertIsNone(self.cached())

    def test_other_sender_and_derivatives_are_not_original_cache(self):
        with self.store.connect() as db:
            db.execute("UPDATE messages SET sender_id='another-student' WHERE message_id=?",(self.target.message_id,))
        self.assertIsNone(self.cached())
        with self.store.connect() as db:
            db.execute('UPDATE messages SET sender_id=? WHERE message_id=?',(self.origin.sender_id,self.target.message_id))
            db.execute("UPDATE message_media SET status='DERIVATIVE_ONLY'")
        self.assertIsNone(self.cached())

    def test_account_room_or_local_original_hash_change_stops(self):
        for scope in ({'account_id':'other'},{'room_id':'200@chatroom'}):
            with self.assertRaisesRegex(ValueError,'SOURCE_SCOPE_CHANGED'):self.cached(**scope)
        self.file.write_bytes(b'corrupted fixture')
        with self.assertRaisesRegex(ValueError,'CONTENT_CHANGED'):self.cached()

    def test_plain_or_external_entity_metadata_is_not_a_cache_reference(self):
        for text in ('not XML','<!DOCTYPE msg [<!ENTITY data SYSTEM "file:///forbidden">]><msg><img md5="'+'ab'*16+'" /></msg>'):
            with self.store.connect() as db:
                db.execute('UPDATE messages SET raw_content=? WHERE message_id=?',(text,self.target.message_id))
            self.assertIsNone(self.cached())

    def test_missing_original_file_does_not_promote_preview(self):
        self.file.unlink()
        self.assertIsNone(self.cached())

    def test_cli_persists_cache_link_without_inventing_a_new_download(self):
        self._cli_cache_link(False)

    def test_after_ack_original_enrichment_keeps_raw_source_and_does_not_overwrite_origin_receipt(self):
        before=dict(self.store.get_message(self.target.message_id))
        self._cli_cache_link(True)
        self.assertEqual(dict(self.store.get_message(self.target.message_id)),before)
        from helpdesk.personal_media import client_attachment
        attachment=client_attachment(self.store,self.store.get_message(self.target.message_id))
        self.assertTrue(attachment['original_archive_verified'])
        self.assertNotEqual(attachment['path'],str(self.file))
        self.assertFalse(self.file.with_suffix('.source.json').exists())

    def _cli_cache_link(self,preserve):
        from tools import personal_wechat_replica_cli as cli
        class LocalMedia:
            def __init__(self,*args,**kwargs):pass
        process=Mock();process.name.return_value='Weixin.exe';process.create_time.return_value=10
        module=Mock();module.extract_master_key_from_cfg.return_value=(None,None,'wxid_self')
        database=Mock(wxid='wxid_self');database.extract_master_key.return_value=(None,None,'wxid_self')
        config=dict(private_root=str(self.private),prototype_only=True,upstream='fixture',process_id=7,
            process_create_time=10,account_id='wxid_self',account_directory='unused',db_root='unused',
            groups_reviewed=True,rooms=self.rooms,test_room_ids=['100@chatroom'],collector_database=str(self.store.path))
        with patch.object(cli,'ROOT',self.root),patch.dict(sys.modules,{'psutil':SimpleNamespace(
                Process=lambda pid:process,NoSuchProcess=ProcessLookupError,AccessDenied=PermissionError)}), \
             patch.object(cli,'load_read_modules',return_value=(module,SimpleNamespace(MediaDownloader=LocalMedia))), \
             patch.object(cli,'strict_database',return_value=database),patch.object(cli,'ReplicaSnapshotReader') as reader:
            reader.return_value.read_image.return_value={'status':'ORIGINAL_NOT_LOCAL','reason':'mid_only'}
            first=cli.run(config,'media',message_id=self.target.message_id,preserve_raw_source=preserve)
            receipt=Path(first['media']['cache_receipt_path']);saved=receipt.read_bytes()
            second=cli.run(config,'media',message_id=self.target.message_id,preserve_raw_source=preserve)
        self.assertEqual(first['status'],'CACHED_ORIGINAL_REUSED');self.assertEqual(first,second)
        self.assertEqual(receipt.read_bytes(),saved)
        self.assertEqual(json.loads(saved)['cache_origin_message_id'],self.origin.message_id)
        with self.store.connect() as db:
            media=db.execute('SELECT * FROM message_media WHERE message_id=?',(self.target.message_id,)).fetchone()
            self.assertEqual(media['status'],'CACHED_ORIGINAL')
            self.assertEqual(media['downloaded_at'],'2026-10-21T01:00:00+00:00')
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT sum(auto_reply_allowed) FROM events').fetchone()[0],0)
        self.assertEqual(self.store.get_message(self.target.message_id)['media_hash'],None if preserve else self.hash)


if __name__=='__main__':unittest.main()
