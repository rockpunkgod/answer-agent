"""Read already-local WeCom images and associate them with captured bubbles.

No client input, clipboard, download, database decryption or timestamp inference.
A match identifies image content, never a student, platform message or original
camera file. Those facts must come from the caller's existing source evidence.
"""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import warnings

from PIL import Image, ImageOps

from .storage import now

MAX_BYTES = 25_000_000


def _stat(path):
    info=path.stat()
    # Files-on-demand placeholders are not already-local evidence. Reading
    # these could start a OneDrive download, which this adapter never requests.
    if getattr(info,'st_file_attributes',0) & (0x1000|0x40000|0x400000):
        raise ValueError('CACHE_FILE_NOT_ALREADY_LOCAL')
    if not 128<=info.st_size<=MAX_BYTES:raise ValueError('CACHE_IMAGE_SIZE_OUTSIDE_LIMIT')
    return info


def _decode(path):
    before=_stat(path)
    data=path.read_bytes()
    after=_stat(path)
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
        raise ValueError('CACHE_FILE_STILL_CHANGING')
    with warnings.catch_warnings():
        warnings.simplefilter('error',Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as image:
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
            fmt=image.format
            oriented=ImageOps.exif_transpose(image).convert('RGB')
    return data,oriented,dict(format=fmt,width=oriented.width,height=oriented.height,
        sha256=sha256(data).hexdigest(),size=len(data),mtime_ns=after.st_mtime_ns)


def _hash(image):
    import numpy as np
    values=np.asarray(image.convert('L').resize((17,8),Image.Resampling.LANCZOS))
    bits=(values[:,1:]>values[:,:-1]).reshape(-1)
    return hex(sum(int(bit)<<i for i,bit in enumerate(bits)))[2:].zfill(32)


def _gray(image,size):
    import numpy as np
    values=np.asarray(image.convert('L').resize(size,Image.Resampling.LANCZOS),dtype=np.float32)
    # Only rounded bubble corners are ignored. The complete interior, including
    # answer options and handwriting, is compared; no text is erased or redrawn.
    border=max(2,round(min(size)*.025))
    return values[border:-border,border:-border]


def similarity(first,second):
    import numpy as np
    aspect=abs((first.width/first.height)/(second.width/second.height)-1)
    if aspect>.025:return None
    size=(min(320,first.width),min(240,first.height))
    a,b=_gray(first,size),_gray(second,size)
    if min(a.std(),b.std())<8:return None
    corr=float(np.corrcoef(a.ravel(),b.ravel())[0,1])
    mae=float(np.abs(a-b).mean())
    distances=[]
    for ys in np.array_split(np.arange(a.shape[0]),4):
        for xs in np.array_split(np.arange(a.shape[1]),6):
            distances.append(float(np.abs(a[np.ix_(ys,xs)]-b[np.ix_(ys,xs)]).mean()))
    return dict(correlation=corr,mean_absolute_error=mae,max_tile_error=max(distances),aspect_error=aspect)


def rendering_equivalence(first,second):
    """Strict full-resolution noise bound; byte provenance remains unresolved.

    The bound cannot establish the sender's original file. Every equivalent
    encoding is retained, and no cache date is used to choose message identity.
    """
    import numpy as np
    if first.size!=second.size:return None
    a=np.asarray(first,dtype=np.int16);b=np.asarray(second,dtype=np.int16)
    difference=np.abs(a-b);maximum=int(difference.max());mean=float(difference.mean())
    fraction=float((difference.max(axis=2)>8).mean())
    if maximum>16 or mean>.05 or fraction>.00001:return None
    return dict(max_channel_difference=maximum,mean_channel_difference=mean,
                fraction_pixels_above_8=fraction,byte_identity_verified=False)


class WeComImageCache:
    def __init__(self,root,state_directory):
        original=Path(root).absolute()
        if str(original).startswith(('\\\\','//')) or original.is_symlink() or original.is_junction():
            raise ValueError('LOCAL_REVIEWED_CACHE_ROOT_REQUIRED')
        self.root=original.resolve(strict=True)
        if not self.root.is_dir():raise ValueError('CACHE_DIRECTORY_REQUIRED')
        self.directory=Path(state_directory).resolve()
        self.directory.mkdir(parents=True,exist_ok=True)
        self.index_path=self.directory/'index.local.json'

    def _path(self,value):
        candidate=self.root/value
        if candidate.is_symlink() or candidate.is_junction():raise ValueError('CACHE_LINK_NOT_ALLOWED')
        resolved=candidate.resolve(strict=True)
        if not resolved.is_relative_to(self.root):raise ValueError('CACHE_PATH_ESCAPES_ROOT')
        return resolved

    def refresh(self,*,month=None):
        # Scan explicit month directories only. No account databases, contacts,
        # browser storage, credentials, temp downloads or recursive drive search.
        import re
        folders=[p for p in self.root.iterdir() if p.is_dir() and re.fullmatch(r'\d{4}-\d{2}',p.name)
                 and (month is None or p.name==month)]
        previous=json.loads(self.index_path.read_text(encoding='utf-8')) if self.index_path.is_file() else {}
        old=previous.get('files',{}) if previous.get('root')==str(self.root) else {}
        files={k:v for k,v in old.items() if month and not k.startswith(month+'/')}
        counts=dict(indexed=0,reused=0,skipped=0)
        for folder in folders:
            if folder.is_symlink() or folder.is_junction():continue
            for original in folder.iterdir():
                if not original.is_file():continue
                key=original.relative_to(self.root).as_posix()
                try:
                    path=self._path(key);info=_stat(path);known=old.get(key)
                    if known and (known['size'],known['mtime_ns'])==(info.st_size,info.st_mtime_ns):
                        files[key]=known;counts['reused']+=1;continue
                    _,image,metadata=_decode(path)
                    files[key]=dict(metadata,dhash=_hash(image))
                    counts['indexed']+=1
                except (OSError,ValueError,SyntaxError,Image.DecompressionBombWarning,Image.DecompressionBombError):
                    counts['skipped']+=1
                if len(files)>30000:raise ValueError('CACHE_INDEX_LIMIT_REACHED')
        state=dict(root=str(self.root),files=files,observed_at=now(),cache_mtime_is_message_time=False)
        temporary=self.index_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state,ensure_ascii=False),encoding='utf-8');temporary.replace(self.index_path)
        return dict(counts,files=len(files),input_performed=False,clipboard_accessed=False)

    def match(self,frame,box,*,frame_sha256,minimum_long_edge=1000):
        data=Path(frame).read_bytes()
        if sha256(data).hexdigest()!=frame_sha256:raise ValueError('SOURCE_FRAME_CHANGED')
        with Image.open(BytesIO(data)) as image:
            if (not isinstance(box,list) or len(box)!=4 or any(type(v) is not int for v in box)
                    or not 0<=box[0]<box[2]<=image.width or not 0<=box[1]<box[3]<=image.height):
                raise ValueError('EXACT_IMAGE_BUBBLE_BOX_REQUIRED')
            bubble=image.crop(box).convert('RGB')
        if min(bubble.size)<60:raise ValueError('BUBBLE_TOO_SMALL_TO_COMPARE')
        state=json.loads(self.index_path.read_text(encoding='utf-8'))
        if state.get('root')!=str(self.root):raise ValueError('CACHE_INDEX_SCOPE_CHANGED')
        target_hash=int(_hash(bubble),16);matches=[];examined=0
        for key,metadata in state['files'].items():
            if abs((metadata['width']/metadata['height'])/(bubble.width/bubble.height)-1)>.025:continue
            distance=(int(metadata['dhash'],16)^target_hash).bit_count()
            if distance>28:continue
            path=self._path(key)
            try:
                _,candidate,current=_decode(path)
                if current['sha256']!=metadata['sha256']:continue
                examined+=1;score=similarity(bubble,candidate)
                if (score and score['correlation']>=.96 and score['mean_absolute_error']<=6
                        and score['max_tile_error']<=10):
                    matches.append(dict(metadata,relative_path=key,hash_distance=distance,**score))
            except (OSError,ValueError,SyntaxError):continue
        full=[m for m in matches if max(m['width'],m['height'])>=minimum_long_edge]
        # Duplicate files with identical bytes are one content candidate. Similar
        # full-size versions with different bytes are ambiguous, even if a score
        # happens to rank one first. Never choose a page by newest mtime.
        groups={}
        for candidate in full:groups.setdefault(candidate['sha256'],[]).append(candidate)
        status='MATCHED_FULL_SIZE_CACHE' if len(groups)==1 else 'AMBIGUOUS_CONTENT_VERSIONS' if groups else 'LOW_RESOLUTION_ONLY' if matches else 'NO_MATCH'
        result=dict(status=status,matches=sorted(matches,key=lambda m:(-m['width']*m['height'],m['relative_path'])),
            full_size_content_groups=len(groups),examined=examined,frame=str(Path(frame).resolve()),
            frame_sha256=frame_sha256,bubble_box=box,original_archive_verified=False,
            input_performed=False,clipboard_accessed=False,cache_mtime_is_message_time=False)
        if 1<len(groups)<=4:
            representatives=[v[0] for v in groups.values()]
            baseline=representatives[0];_,first,_=_decode(self._path(baseline['relative_path']))
            proofs=[]
            for variant in representatives[1:]:
                _,second,_=_decode(self._path(variant['relative_path']))
                equivalent=rendering_equivalence(first,second)
                if equivalent is None:break
                proofs.append(dict(first_sha256=baseline['sha256'],second_sha256=variant['sha256'],**equivalent))
            else:
                result.update(status='MATCHED_EQUIVALENT_CACHE_VARIANTS',rendering_equivalence=proofs,
                    selected=max(full,key=lambda m:(m['width']*m['height'],m['size'],m['sha256'])),
                    original_encoding_unresolved=True,preserve_all_full_size_variants=True)
        if len(groups)==1:
            copies=next(iter(groups.values()))
            # Path order is deterministic; it is not a claim about message time.
            result['selected']=min(copies,key=lambda m:m['relative_path'])
            result['identical_cached_copies']=[m['relative_path'] for m in copies]
        return result

    def archive(self,result,*,observation_id,group_name,student_name,output_root):
        if result.get('status') not in ('MATCHED_FULL_SIZE_CACHE','MATCHED_EQUIVALENT_CACHE_VARIANTS'):
            raise ValueError('UNAMBIGUOUS_FULL_SIZE_CACHE_MATCH_REQUIRED')
        if not all(isinstance(v,str) and v.strip() for v in (observation_id,group_name,student_name)):
            raise ValueError('ACTUAL_SOURCE_OBSERVATION_REQUIRED')
        if sha256(Path(result['frame']).read_bytes()).hexdigest()!=result['frame_sha256']:
            raise ValueError('SOURCE_FRAME_CHANGED')
        chosen=result['selected'];source=self._path(chosen['relative_path'])
        data,_,metadata=_decode(source)
        if metadata['sha256']!=chosen['sha256']:raise ValueError('CACHE_IMAGE_CHANGED')
        folder=Path(output_root).resolve()/sha256(observation_id.encode()).hexdigest()
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/(metadata['sha256']+{'JPEG':'.jpg','PNG':'.png','WEBP':'.webp'}.get(metadata['format'],'.image'))
        if target.exists():
            if sha256(target.read_bytes()).hexdigest()!=metadata['sha256']:raise ValueError('ARCHIVE_ALREADY_CHANGED')
        else:
            with target.open('xb') as output:output.write(data)
        variants=[]
        if result.get('preserve_all_full_size_variants'):
            for item in result['matches']:
                if max(item['width'],item['height'])<1000 or item['sha256']==metadata['sha256']:continue
                variant_data,_,variant_meta=_decode(self._path(item['relative_path']))
                if variant_meta['sha256']!=item['sha256']:raise ValueError('CACHE_VARIANT_CHANGED')
                variant_path=folder/(item['sha256']+{'JPEG':'.jpg','PNG':'.png'}.get(item['format'],'.image'))
                if variant_path.exists():
                    if sha256(variant_path.read_bytes()).hexdigest()!=item['sha256']:raise ValueError('ARCHIVE_ALREADY_CHANGED')
                else:
                    with variant_path.open('xb') as output:output.write(variant_data)
                variants.append(dict(path=str(variant_path),sha256=item['sha256']))
        evidence=dict(acquisition='LOCAL_WECOM_CACHE_VISUAL_MATCH',observation_id=observation_id,
            group_name=group_name,student_name=student_name,actual_message_id=None,original_sent_at=None,
            cached_source=str(source),path=str(target),sha256=metadata['sha256'],image=metadata,
            matching=result,original_archive_verified=False,acquired_at=now(),
            preserved_equivalent_encodings=variants,
            provenance='visually matched full-size local client cache; original tier unverified',
            automatic_student_send_authorized=False)
        receipt=folder/'cache-acquisition.json'
        if receipt.exists():
            saved=json.loads(receipt.read_text(encoding='utf-8'))
            if any(saved[k]!=evidence[k] for k in ('observation_id','group_name','student_name','sha256')):
                raise ValueError('EXISTING_CACHE_ASSOCIATION_CHANGED')
            return saved
        with receipt.open('x',encoding='utf-8') as output:json.dump(evidence,output,ensure_ascii=False,indent=2)
        return evidence
