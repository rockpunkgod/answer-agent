"""Enrich original native receipts from already-local cache, after independent ACK.

The source row and its capture stay immutable. All full-size encodings remain
explicit candidates; no clipboard, client input, download or camera-file claim.
"""
from hashlib import sha256
import json
from pathlib import Path

from .collector_storage import CollectorStore
from .personal_wechat_replica import media_source_digest
from .storage import now
from .wecom_native_history import checked_file,validate_observation

READY='NATIVE_CACHE_READY'


def _source(root,row):
    raw=json.loads(row['raw_payload'])
    evidence=raw.get('observation') or {};item=raw.get('item') or {}
    if (row['source_type']!='windows_gui' or row['message_type']!='image'
            or evidence.get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY'
            or item.get('position')!=row['media_id'] or raw.get('is_self') is True
            or raw.get('sender_role')!='student'):
        raise ValueError('ORIGINAL_NATIVE_IMAGE_RECEIPT_REQUIRED')
    validate_observation(dict(room_id=row['room_id'],room_name=row['room_name'],
        evidence=evidence,messages=[item]),root)
    return evidence,item


def attachments(root,collector,row):
    """Only a complete, source-bound media transaction can enrich an ACK receipt."""
    with collector.connect() as db:
        media=db.execute('SELECT * FROM message_media WHERE message_id=? AND status=? ORDER BY hash',
            (row['message_id'],READY)).fetchall()
    if not media:return []
    evidence,item=_source(root,row)
    approved=(Path(root)/'data/private/production/attachments').resolve(strict=True)
    folder=approved/sha256(item['position'].encode()).hexdigest()
    receipt=folder/'native-media.json'
    if receipt.is_symlink():raise ValueError('NATIVE_MEDIA_RECEIPT_REDIRECTED')
    saved=json.loads(receipt.read_text(encoding='utf8'))
    if (saved.get('message_id')!=row['message_id'] or saved.get('source_sha256')!=media_source_digest(row)
            or saved.get('frame_sha256')!=evidence['frame']['sha256']
            or saved.get('acquisition')!='LOCAL_NATIVE_CACHE_ENRICHMENT'
            or saved.get('original_archive_verified') is not False):
        raise ValueError('NATIVE_MEDIA_SOURCE_CHANGED')
    match=json.loads(checked_file(saved['match_path'],saved['match_sha256'],root).read_text(encoding='utf8'))
    candidates=saved['candidates']
    hashes={v['sha256'] for v in match['matches'] if max(v['width'],v['height'])>=1000}
    if (not 1<=len(candidates)<=4 or match['frame_sha256']!=evidence['frame']['sha256']
            or {v['sha256'] for v in candidates}!=hashes or {v['hash'] for v in media}!=hashes):
        raise ValueError('NATIVE_MEDIA_CANDIDATE_SET_CHANGED')
    indexed={v['sha256']:v for v in candidates}
    for record in media:
        candidate=indexed[record['hash']]
        path=Path(candidate['path']).resolve(strict=True)
        if (not path.is_relative_to(folder) or str(path)!=record['local_path']
                or path.stat().st_size!=record['size'] or path.stat().st_size>25_000_000
                or sha256(path.read_bytes()).hexdigest()!=record['hash']
                or candidate.get('source_position')!=item['position']
                or candidate.get('original_archive_verified') is not False):
            raise ValueError('NATIVE_MEDIA_ARCHIVE_CHANGED')
    return candidates


def acquire(root,collector_config,message_id,require_running):
    """One local cache pass over the frozen actual source frame; no GUI access."""
    from PIL import Image
    from .wecom_image_cache import WeComImageCache
    from .wecom_native_history import NativeHistoryReader,archive_pool,refine_thumbnail
    root=Path(root).resolve()
    collector=CollectorStore.__new__(CollectorStore)
    collector.path=str(Path(collector_config['collector']['database']).resolve(strict=True))
    row=collector.get_message(message_id)
    if not row:return None
    evidence,item=_source(root,row)
    existing=attachments(root,collector,row)
    if existing:return existing
    require_running()
    recipe=evidence['recipe'];frame=evidence['frame'];proof=evidence['message_proofs'][item['position']]
    cache=WeComImageCache(recipe['cache_root'],recipe.get('cache_index',root/'data/private/production/cache-index'))
    cache.refresh(month=evidence['selected_date'][:7])
    with Image.open(frame['path']) as image:
        box=refine_thumbnail(cache,image,proof['image_box'])
        match=cache.match(frame['path'],box,frame_sha256=frame['sha256'])
        if match['status'] in ('NO_MATCH','LOW_RESOLUTION_ONLY'):
            try:match=NativeHistoryReader(root,recipe).main_image(image,frame,cache,box,item['sender_display_name']+'@微信')
            except ValueError as error:
                if str(error)!='UNIQUE_NATIVE_SAME_SENDER_DUAL_VIEW_IMAGE_REQUIRED':raise
    if match['status'] not in ('MATCHED_FULL_SIZE_CACHE','MATCHED_EQUIVALENT_CACHE_VARIANTS','AMBIGUOUS_CONTENT_VERSIONS'):
        with collector.connect() as db:
            db.execute('INSERT OR IGNORE INTO message_media(message_id,media_id,media_type) VALUES(?,?,?)',
                (message_id,row['media_id'],'image'))
            db.execute('UPDATE message_media SET attempts=attempts+1,last_error=? WHERE message_id=? AND status=?',
                ('NATIVE_CACHE_'+match['status'],message_id,'PENDING'))
        raise ValueError('NATIVE_CACHE_NOT_READY')
    require_running()
    # Every distinct encoding goes forward together, even when render-equivalent.
    if match['full_size_content_groups']>1:
        pool=dict(match,status='AMBIGUOUS_CONTENT_VERSIONS')
        candidates=archive_pool(cache,pool,item['position'],root/'data/private/production/attachments')
    else:
        archived=cache.archive(match,observation_id=item['position'],group_name=row['room_name'],
            student_name=row['sender_display_name'],output_root=root/'data/private/production/attachments')
        candidates=[dict(path=archived['path'],sha256=archived['sha256'],provenance=archived['provenance'],
            original_archive_verified=False,source_position=item['position'])]
    folder=Path(candidates[0]['path']).parent
    match_path=folder/'native-cache-match.json'
    receipt=folder/'native-media.json'
    if receipt.exists():
        saved=json.loads(receipt.read_text(encoding='utf8'))
        if saved['source_sha256']!=media_source_digest(row) or saved['candidates']!=candidates:
            raise ValueError('NATIVE_MEDIA_RECEIPT_ALREADY_CHANGED')
    else:
        # Stage both immutable files before the one original media transaction.
        match_path.write_text(json.dumps(match,ensure_ascii=False,indent=2),encoding='utf8')
        saved=dict(acquisition='LOCAL_NATIVE_CACHE_ENRICHMENT',message_id=message_id,
            source_sha256=media_source_digest(row),frame_sha256=frame['sha256'],candidates=candidates,
            match_path=str(match_path),match_sha256=sha256(match_path.read_bytes()).hexdigest(),
            original_archive_verified=False,input_performed=False,clipboard_accessed=False,acquired_at=now())
        with receipt.open('x',encoding='utf8') as stream:json.dump(saved,stream,ensure_ascii=False,indent=2)
    with collector.connect() as db:
        for candidate in candidates:
            path=Path(candidate['path'])
            db.execute('''INSERT INTO message_media(message_id,media_id,media_type,size,hash,local_path,downloaded_at,status)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(message_id,media_id) DO NOTHING''',
                (message_id,row['media_id']+':'+candidate['sha256'],'image',path.stat().st_size,
                 candidate['sha256'],str(path),saved['acquired_at'],READY))
    return attachments(root,collector,row)
