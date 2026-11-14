"""Opt-in replica DB/media access, only inside an isolated read-only worker.

Avoid package __init__: it imports GUI, sending and interactive message models.
Upstream remains unmodified; these are explicit answer-agent restrictions.
"""
from hashlib import sha256
import importlib.util
import importlib.abc
from pathlib import Path
import sys
import types

UPSTREAM_COMMIT='d322c4a9b1124228820bab363e5676016f188fc6'
HASHES={'db.py':'9d4eba69e868dea8000d8acdbaed723149cf8732c52e097f23fb3b07fa5ddc55',
        'media.py':'ef2c2943e0b9f3a707900ee7eb08b58839a1d1e1d8eddf87a7942869bc4da221'}


def media_source_digest(row):
    """Hash original source facts independently of processing/media enrichment."""
    import json
    return sha256(json.dumps({k:v for k,v in dict(row).items() if k not in
        ('updated_at','processed_at','answered_at','local_media_path','media_hash')},
        ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def verify_local_image(file):
    """Decode the saved copy before treating cached media as usable evidence."""
    import warnings
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(file) as image:
                image.verify()
            # JPEG verify() alone does not decode scan data or detect truncation.
            with Image.open(file) as image:
                image.load()
                return {'format':image.format,'width':image.width,'height':image.height}
    except (OSError,ValueError,SyntaxError,Image.DecompressionBombWarning,Image.DecompressionBombError):
        return None


def cached_personal_original(store, message_id, approved_directory, *, account_id, room_id):
    """Reuse an already verified original for an identical image declaration.

    Local cache filenames are transfer-specific; the full image declaration is
    the reuse key. Its md5 is not claimed to be the saved file's byte digest.
    No decryption, GUI, database mutation, download or cross-student reuse.
    """
    import json
    import re
    import xml.etree.ElementTree as ET
    from .personal_wechat_source import digest

    def reference(text):
        if (not isinstance(text, str) or len(text)>200000 or '<!DOCTYPE' in text.upper()
                or '<!ENTITY' in text.upper() or '<' not in text):
            return None
        try:
            root=ET.fromstring(text[text.index('<'):])
        except ET.ParseError:
            return None
        images=list(root.iter('img'))
        if len(images)!=1 or not re.fullmatch('[0-9a-fA-F]{32}',images[0].get('md5','')):
            return None
        def tree(node):
            return [node.tag,sorted(node.attrib.items()),node.text or '',[tree(child) for child in node]]
        return sha256(json.dumps(tree(images[0]),ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

    def source(row):
        payload=json.loads(row['raw_payload']);locator=payload.get('locator')
        if (row['source_type']!='personal_wechat_local' or row['message_type']!='image'
                or payload.get('account_id')!=account_id or payload.get('room_username')!=room_id
                or not isinstance(locator,list) or len(locator)!=7 or locator[:2]!=[account_id,room_id]
                or row['message_id']!='personal-wechat-local:'+digest(locator)
                or row['room_id']!='personal-wechat-room:'+digest([account_id,room_id])):
            raise ValueError('CACHED_MEDIA_SOURCE_SCOPE_CHANGED')
        return locator

    raw_root=Path(approved_directory).absolute()
    root=raw_root.resolve(strict=True)
    if root!=raw_root or not root.is_dir():raise ValueError('CACHED_MEDIA_ROOT_REDIRECTED')
    with store.connect() as db:
        db.execute('BEGIN')
        target=db.execute('SELECT * FROM messages WHERE message_id=?',(message_id,)).fetchone()
        if not target:raise ValueError('STORED_PERSONAL_IMAGE_MESSAGE_REQUIRED')
        locator=source(target)
        if db.execute('SELECT 1 FROM message_conflicts WHERE message_id=?',(message_id,)).fetchone():
            raise ValueError('CACHED_MEDIA_SOURCE_CONFLICT')
        key=reference(target['raw_content'])
        if key is None:return None
        candidates=db.execute('''SELECT m.*,mm.downloaded_at AS original_downloaded_at
            FROM messages m JOIN message_media mm ON mm.message_id=m.message_id AND mm.media_id=m.media_id
            WHERE m.source_type='personal_wechat_local' AND m.message_type='image'
            AND m.room_id=? AND m.sender_id=? AND m.message_id!=? AND mm.status='READY'
            AND m.local_media_path=mm.local_path AND m.media_hash=mm.hash
            AND NOT EXISTS(SELECT 1 FROM message_conflicts c WHERE c.message_id=m.message_id)
            ORDER BY m.message_id''',(target['room_id'],target['sender_id'],message_id)).fetchall()
    verified=[]
    for row in candidates:
        origin_locator=source(row)
        if reference(row['raw_content'])!=key:continue
        if not row['local_media_path'] or not row['media_hash'] or not row['original_downloaded_at']:continue
        path=Path(row['local_media_path']).absolute()
        try:
            resolved=path.resolve(strict=True)
            if (not path.is_relative_to(root) or not resolved.is_relative_to(root) or resolved!=path
                    or path.parent.name!=digest(origin_locator)+'-original'):
                raise ValueError('CACHED_MEDIA_PATH_OUTSIDE_APPROVED_ORIGINAL')
            if any(part.is_symlink() or (hasattr(part,'is_junction') and part.is_junction())
                   for part in (path,*path.parents) if part.is_relative_to(root)):
                raise ValueError('CACHED_MEDIA_PATH_REDIRECTED')
            if not path.is_file() or path.stat().st_size>25_000_000:continue
            actual=sha256(path.read_bytes()).hexdigest()
            if actual!=row['media_hash']:raise ValueError('CACHED_ORIGINAL_CONTENT_CHANGED')
            image=verify_local_image(path)
            if image is None:raise ValueError('CACHED_ORIGINAL_DECODE_FAILED')
        except FileNotFoundError:
            continue
        verified.append(dict(status='CACHED_ORIGINAL_REUSED',message_id=message_id,source_locator=locator,
            tier='original',original_attachment=True,path=str(path),sha256=actual,size=path.stat().st_size,image=image,
            cache_origin_message_id=row['message_id'],cache_origin_locator=origin_locator,
            cache_origin_downloaded_at=row['original_downloaded_at'],source_reference_sha256=key,
            new_original_downloaded=False))
    if len({item['sha256'] for item in verified})>1:
        raise ValueError('CACHED_ORIGINAL_CONTENT_NOT_UNIQUE')
    return verified[0] if verified else None


class StrictReadLogger:
    def debug(self,*args,**kwargs):pass
    def info(self,*args,**kwargs):pass
    def warning(self,*args,**kwargs):
        # Upstream can fall back to stale main DB or omit a broken shard.
        raise RuntimeError('UPSTREAM_READ_WARNING_REQUIRES_REVIEW')
    error=warning


def load_read_modules(upstream,*,include_media=True):
    root=Path(upstream).resolve(strict=True)
    if any(name=='wechatauto' or name.startswith('wechatauto.') for name in sys.modules):
        raise RuntimeError('FRESH_ISOLATED_REPLICA_PROCESS_REQUIRED')
    names=('db','media') if include_media else ('db',)
    for filename,digest in HASHES.items():
        if filename.removesuffix('.py') not in names:continue
        if sha256((root/'wechatauto'/filename).read_bytes()).hexdigest()!=digest:
            raise ValueError('UPSTREAM_CONTENT_CHANGED')
    package=types.ModuleType('wechatauto');package.__path__=[str(root/'wechatauto')]
    sys.modules['wechatauto']=package
    logger=types.ModuleType('wechatauto.logger');logger.wxlog=StrictReadLogger()
    sys.modules['wechatauto.logger']=logger
    class ReadOnlyImports(importlib.abc.MetaPathFinder):
        def find_spec(self,fullname,path=None,target=None):
            if fullname.startswith('wechatauto.') and fullname not in tuple('wechatauto.'+name for name in names)+('wechatauto.logger',):
                raise ImportError('INTERACTIVE_REPLICA_MODULE_FORBIDDEN')
            return None
    sys.meta_path.insert(0,ReadOnlyImports())
    modules=[]
    for name in names:
        spec=importlib.util.spec_from_file_location('wechatauto.'+name,root/'wechatauto'/(name+'.py'))
        module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module
        spec.loader.exec_module(module);setattr(package,name,module);modules.append(module)
    return (modules[0],modules[1] if include_media else None)


def resolve_read_process(module, config, *, process_api=None):
    """Reconnect a restarted client only after verifying the same approved account.

    No config rewrite, account fallback, desktop activation or cursor reset.
    An existing pinned session with a changed login must stop, not search elsewhere.
    """
    if process_api is None:
        import psutil as process_api
    errors=(process_api.NoSuchProcess,process_api.AccessDenied)
    expected=config['account_id']
    try:
        pinned=process_api.Process(config['process_id'])
        current=(pinned.name().lower()=='weixin.exe'
                 and pinned.create_time()==config['process_create_time'])
    except errors:
        current=False
    if current:
        account=module.extract_master_key_from_cfg(pinned.pid)
        if not account or account[2]!=expected:
            raise ValueError('LIVE_ACCOUNT_NOT_VERIFIED')
        return pinned,pinned.create_time()
    candidates=[]
    try:
        processes=[p for p in process_api.process_iter(['name'])
                   if (p.info.get('name') or '').lower()=='weixin.exe']
    except errors:
        raise ValueError('WECHAT_PROCESS_UNAVAILABLE') from None
    if len(processes)>16:
        raise ValueError('WECHAT_PROCESS_NOT_UNIQUE')
    for process in processes:
        try:
            created=process.create_time()
            account=module.extract_master_key_from_cfg(process.pid)
            if (account and account[2]==expected and process.is_running()
                    and process.create_time()==created):
                candidates.append((process,created))
        except errors:
            continue
    if len(candidates)!=1:
        raise ValueError('WECHAT_PROCESS_NOT_UNIQUE' if candidates else
                         'WECHAT_ACCOUNT_NOT_VERIFIED' if processes else 'WECHAT_NOT_RUNNING')
    return candidates[0]


def strict_database(module, *, db_root, account, cache, pid):
    """Pin one account/PID; do not allow upstream account self-healing."""
    root=Path(db_root).resolve(strict=True);work=Path(cache).resolve(strict=True)
    if Path(account).name!=account or not (root/account/'db_storage').is_dir():
        raise ValueError('EXPLICIT_ACCOUNT_DIRECTORY_REQUIRED')
    class PinnedDB(module.WeChatDB):
        def _find_weixin_pids(self):return [pid]
        def _try_other_accounts(self):return False
        def _select_account_by_keys(self,*args):return False
        def _all_key_candidates(self):return set()
        def _stable_key_dirs(self):return [str(work/'keys')]
    module._find_account_dirs=lambda directory:[str(root/account)]
    db=PinnedDB(db_dir=str(root),account=account,workdir=str(work),keys_file=str(work/'keys.json'))
    if db.account!=account:
        raise RuntimeError('ACCOUNT_CHANGED')
    return db


class ReplicaSnapshotReader:
    """Strict SELECTs over every shard; never use upstream skip-on-error merges."""
    def __init__(self,db,*,account_id,rooms,guard=lambda:None):
        self.db,self.account,self.rooms,self.guard=db,account_id,dict(rooms),guard

    def snapshot(self,room_id,max_rows):
        import hashlib
        import re
        from .personal_wechat_source import CursorExpired
        if room_id not in self.rooms:raise ValueError('ROOM_OUTSIDE_READ_ALLOWLIST')
        self.guard()
        shards={};rows=[]
        table='Msg_'+hashlib.md5(room_id.encode()).hexdigest()
        available=self.db._message_dbs()
        if not available:raise CursorExpired('MESSAGE_SHARDS_UNAVAILABLE')
        for rel in available:
            shard=Path(rel).name
            if not re.fullmatch(r'message_\d+\.db',shard):raise CursorExpired('UNKNOWN_MESSAGE_SHARD')
            original=Path(self.db._db_path(rel))
            with original.open('rb') as stream:generation=sha256(stream.read(16)).hexdigest()
            shards[shard]=generation
            connection=self.db._open(rel)
            try:
                connection.execute('PRAGMA query_only=ON')
                exists=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone()
                if not exists:continue
                mapping=self.db._name2id_map(connection)
                raw_rows=connection.execute('SELECT * FROM "'+table+'"').fetchmany(max_rows-len(rows)+1)
                if len(raw_rows)+len(rows)>max_rows:raise CursorExpired('PERSONAL_WECHAT_SNAPSHOT_LIMIT')
                for raw_row in raw_rows:
                    raw=dict(raw_row)
                    sender=mapping.get(raw.get('real_sender_id'),'') or ''
                    kind=self.db._msg_type_name(raw.get('local_type'))
                    content=raw.get('message_content')
                    if isinstance(content,bytes):content=self.db._friendly_content(content,kind)
                    if not content and isinstance(raw.get('compress_content'),bytes):
                        content=self.db._friendly_content(raw['compress_content'],kind)
                    rows.append(dict(local_id=raw.get('local_id'),local_type=raw.get('local_type'),
                        sort_seq=raw.get('sort_seq'),server_id=raw.get('server_id'),shard=shard,
                        sender_username=sender,sender_display_name=self.db.get_nickname(sender) if sender else '',
                        create_time=raw.get('create_time'),content=content or '',raw_row=raw))
            finally:connection.close()
            with original.open('rb') as stream:
                if sha256(stream.read(16)).hexdigest()!=generation:raise CursorExpired('SHARD_CHANGED_DURING_READ')
        self.guard()
        return {'account_id':self.account,'room_id':room_id,'complete':True,'shards':shards,'rows':rows}

    def original_image(self,message,media,approved_directory):
        return self.read_image(message,media,approved_directory,tier='original')

    def read_image(self,message,media,approved_directory,*,tier='original'):
        """Explicit local tier only; derivatives never become original evidence."""
        from .personal_wechat_source import digest
        if tier not in ('original','mid','thumb'):raise ValueError('EXPLICIT_LOCAL_IMAGE_TIER_REQUIRED')
        self.guard()
        payload=message.raw_payload;locator=payload['locator']
        if (payload['account_id']!=self.account or payload['room_username'] not in self.rooms
                or locator[:2]!=[self.account,payload['room_username']]
                or message.message_id!='personal-wechat-local:'+digest(locator)):
            raise ValueError('MEDIA_OUTSIDE_READ_ALLOWLIST')
        room=payload['room_username'];shard,local_id,kind,seq,server=locator[2:]
        # Source IDs use the physical shard name. Upstream media APIs instead
        # expect the decrypted cache basename (message__message_N.db).
        matches=[rel for rel in self.db._message_dbs() if Path(rel).name==shard]
        if len(matches)!=1:raise ValueError('MEDIA_SHARD_NOT_UNIQUE')
        connection=self.db._open(matches[0])
        try:api_shard=self.db._shard_label(connection)
        finally:connection.close()
        if not isinstance(api_shard,str) or not api_shard:raise ValueError('MEDIA_SHARD_ALIAS_UNVERIFIED')
        row=self.db.get_message_row(room,local_id,local_type=3,shard=api_shard)
        if (kind!=3 or not row or row['sort_seq']!=seq or str(row.get('server_id') or '')!=server):
            raise ValueError('MEDIA_MESSAGE_LOCATOR_CHANGED')
        state=media.image_status(room,local_id,verify=False,shard=api_shard)
        if not isinstance(state,dict) or not isinstance(state.get('tiers'),dict):
            raise ValueError('MEDIA_STATUS_NOT_VERIFIED')
        reason=state.get('reason')
        if reason in ('no_message_row','not_image','no_md5'):
            return {'status':'MEDIA_REFERENCE_REQUIRES_REVIEW','message_id':message.message_id,'reason':reason,'tier':tier}
        if tier not in state['tiers'] or (tier=='original' and state.get('available') is not True):
            return {'status':'ORIGINAL_NOT_LOCAL' if tier=='original' else 'REQUESTED_IMAGE_TIER_NOT_LOCAL',
                    'message_id':message.message_id,'tier':tier,'reason':reason}
        root=Path(approved_directory).resolve(strict=True)
        output=root/(digest(locator)+'-'+tier)
        if not output.resolve().is_relative_to(root):raise ValueError('MEDIA_PATH_NOT_ALLOWED')
        output.mkdir(exist_ok=True)
        path=media.download_image(room,local_id,save_dir=str(output),tier=tier,shard=api_shard)
        if path is None:return {'status':'MEDIA_READ_UNVERIFIED','message_id':message.message_id,'tier':tier}
        file=Path(path).resolve(strict=True)
        if not file.is_relative_to(root) or file.stat().st_size>25_000_000:
            raise ValueError('MEDIA_PATH_OR_SIZE_NOT_ALLOWED')
        image=verify_local_image(file)
        if image is None:
            return {'status':'MEDIA_READ_UNVERIFIED','message_id':message.message_id,'tier':tier,
                    'reason':'LOCAL_IMAGE_DECODE_FAILED','path':str(file),
                    'sha256':sha256(file.read_bytes()).hexdigest()}
        self.guard()
        return {'status':'LOCAL_ORIGINAL_READ' if tier=='original' else 'LOCAL_DERIVATIVE_READ',
                'message_id':message.message_id,'source_locator':locator,'tier':tier,'original_attachment':tier=='original',
                'path':str(file),'sha256':sha256(file.read_bytes()).hexdigest(),'size':file.stat().st_size,
                'image':image}
