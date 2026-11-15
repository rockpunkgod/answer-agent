"""Read actual small bilingual UI rows, including visible answer blank strokes.

The recognizer's coordinates and pixel gaps select crops, never expected text.
All returned scores are measured recognizer scores; blank strokes are geometry.
"""
import re

BLANK='\ufff0'


def read_spans(ocr,pixel):
    import cv2
    import numpy as np
    from rapidocr import RapidOCR,OCRVersion,ModelType,LangRec
    rgb=pixel[:,:,::-1]
    bg=np.median(rgb.reshape(-1,3),axis=0)
    ink=np.max(bg-rgb.astype(float),axis=2)>35
    height,width=ink.shape
    count,_,stats,_=cv2.connectedComponentsWithStats(ink.astype('uint8'),8)
    blanks=[]
    for x,y,w,h,area in stats[1:]:
        if w>=18 and h<=3 and y>=height*.65 and area>=w*h*.8:
            blanks.append((int(x),int(x+w)))
    previous=ocr.engine.return_word_box
    try:
        ocr.engine.return_word_box=True
        raw=ocr.engine.recognize_txt([pixel])
    finally:ocr.engine.return_word_box=previous
    if len(raw.word_results)!=1:return None
    info=raw.word_results[0]
    chars=[(char,col) for word,cols in zip(info.words,info.word_cols) for char,col in zip(word,cols)]
    if not chars:return None
    kinds=[]
    for char,_ in chars:
        kinds.append('EN' if re.fullmatch('[A-Za-z]',char) else
            'CN' if '\u4e00'<=char<='\u9fff' or char in '，。；：？！、' else None)
    for i,(char,_) in enumerate(chars):
        if kinds[i] is not None:continue
        before=next((k for k in kinds[:i][::-1] if k),None)
        after=next((k for k in kinds[i+1:] if k),None)
        # A long horizontal glyph beside Chinese must be reread with that
        # actual Chinese span. It is never replaced with an expected character.
        kinds[i]=after if char in '—–' and after=='CN' else before or after or 'CN'
    boundaries=[0]
    empty=~ink.any(axis=0)
    for i in range(1,len(chars)):
        if kinds[i]==kinds[i-1]:continue
        center=round((chars[i-1][1]+chars[i][1])/2/info.line_txt_len*width)
        gaps=[x for x in range(max(boundaries[-1]+1,center-6),min(width,center+7)) if empty[x]]
        boundary=min(gaps,key=lambda x:abs(x-center)) if gaps else center
        if boundaries[-1]<boundary<width:boundaries.append(boundary)
    boundaries+= [edge for blank in blanks for edge in blank]
    boundaries=sorted(set([*boundaries,width]))
    segments=[]
    for left,right in zip(boundaries,boundaries[1:]):
        if any(left>=a and right<=b for a,b in blanks):
            segments.append(dict(left=left,right=right,kind='BLANK',text=BLANK,pixel_stroke=True));continue
        xs=np.flatnonzero(ink[:,left:right].any(axis=0))
        if not len(xs):continue
        l=left+int(xs[0]);r=left+int(xs[-1])+1
        middle=(l+r)/2
        nearest=min(range(len(chars)),key=lambda i:abs(chars[i][1]/info.line_txt_len*width-middle))
        kind=kinds[nearest]
        # Keep native row height and actual surrounding whitespace. Adding
        # vertical padding shrinks this 15px font inside the Latin recognizer.
        crop=pixel[:,left:right].copy()
        # Own bubbles are green. Normalize that measured flat background to
        # white without changing geometry or introducing expected glyphs.
        background=bg[::-1]
        crop=np.clip(crop.astype(float)*255/np.maximum(background,1),0,255).astype('uint8')
        if kind=='EN':
            if getattr(ocr,'english_engine',None) is None:
                ocr.english_engine=RapidOCR(params={'Rec.ocr_version':OCRVersion.PPOCRV5,
                    'Rec.model_type':ModelType.MOBILE,'Rec.lang_type':LangRec.EN,
                    'EngineConfig.onnxruntime.intra_op_num_threads':2,'EngineConfig.onnxruntime.inter_op_num_threads':1})
            engine=ocr.english_engine
        else:engine=ocr.engine
        recognized=engine.recognize_txt([crop])
        if len(recognized.txts)!=1 or not recognized.txts[0]:return None
        part=dict(left=l,right=r,kind=kind,text=recognized.txts[0],confidence=float(recognized.scores[0]))
        if part['confidence']<.98:
            from PIL import Image
            def literal(value):
                return re.sub(r"(?<=[A-Za-z])\s*['’‘]\s*(?=[A-Za-z])","'",value.strip())
            for scale in (2,3):
                enlarged=Image.fromarray(crop[:,:,::-1]).resize((crop.shape[1]*scale,crop.shape[0]*scale),Image.Resampling.LANCZOS)
                reread=engine.recognize_txt([np.asarray(enlarged)[:,:,::-1].copy()])
                if (len(reread.txts)==1 and literal(reread.txts[0])==literal(part['text'])
                        and reread.scores[0]>part['confidence']):
                    part.update(native_text=recognized.txts[0],native_confidence=float(recognized.scores[0]),
                        text=reread.txts[0],confidence=float(reread.scores[0]),recognition_scale=scale)
                if part['confidence']>=.98:break
        segments.append(part)
    scores=[part['confidence'] for part in segments if part['kind']!='BLANK']
    if not scores:return None
    measured=[s for s in segments if s['kind']!='BLANK']
    # RapidOCR's line score is a character mean, not a minimum over arbitrarily
    # sized crops. Preserve that definition and retain every raw crop score.
    score=sum(s['confidence']*len(s['text']) for s in measured)/sum(len(s['text']) for s in measured)
    return dict(text=' '.join(s['text'] for s in segments),confidence=score,
        confidence_aggregation='CHARACTER_WEIGHTED_RECOGNIZER_MEAN',minimum_span_confidence=min(scores),native_spans=segments)
