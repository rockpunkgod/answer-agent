"""Re-read red letters spanning adjacent printed reading questions on otherwise unmarked answer sheets."""
import json
from pathlib import Path
import re
import time

import numpy as np
from PIL import Image, ImageDraw

from .vision import ocr


def rows_for_review(record):
    materials = (record or {}).get('materials') or []
    if len(materials) != 1 or materials[0].get('type') != '阅读理解':
        return []
    rows = materials[0].get('items') or []
    if (not any(re.fullmatch('[A-D]{2,}', r.get('joined_margin_letters') or r.get('correction') or '') for r in rows)
            or any(r.get('student') or r.get('paired_mark_verified') for r in rows)):
        return []
    return rows


def keep_unlocated(record):
    """Keep a fused reading available for a later crop without calling it one question's choice."""
    rows = rows_for_review(record)
    if not rows or all(not re.fullmatch('[A-D]{2,}', r.get('correction') or '') for r in rows):
        return record
    items = [dict(r, joined_margin_letters=r['correction'], mark='看不清', correction='',
                  correction_unclear=True, evidence='红笔候选连到相邻题，需按题干分行核实。')
             if re.fullmatch('[A-D]{2,}', r.get('correction') or '') else r for r in rows]
    return dict(record, materials=[dict(record['materials'][0], items=items)])


def panels(image, mask, rows, boxes):
    """Use the actual printed stem for each row, even when red ink covers its number."""
    def words(value):
        return re.findall('[a-z0-9]+', value.lower())
    lines = [(box, ' '.join(words(t))) for box, t, _ in ocr(image, upright=True)]
    anchors = []
    for row in rows:
        fragments = words((row.get('before') or '') + ' ' + (row.get('after') or ''))
        if len(fragments) < 4 or not str(row['number']).isdigit():
            return
        cue = ' ' + ' '.join(fragments) + ' '
        matches = [box for box, text in lines if cue in ' ' + text + ' ']
        if len(matches) != 1:
            return
        anchors.append((int(row['number']), matches[0]))
    anchors.sort()
    numbers = [n for n, _ in anchors]
    centers = [(y+b)//2 for _, (_,y,_,b) in anchors]
    if (len(numbers)<2 or numbers != list(range(numbers[0], numbers[-1]+1))
            or any(v<=u for u,v in zip(centers,centers[1:]))):
        return
    # A joined margin box must really cross both printed baselines.
    if not any(sum(y < cy < b and right <= rect[0]+(rect[3]-rect[1])*2
                   for cy,(_,rect) in zip(centers,anchors)) >= 2 for _,y,right,b in boxes):
        return
    cuts = [(u+v)//2 for u,v in zip(centers,centers[1:])]
    top = max(0, centers[0] - (centers[1]-centers[0]))
    bottom = min(image.height, centers[-1] + centers[-1]-centers[-2])
    strips = []
    for (number,(left,y,_,b)),start,end in zip(anchors,[top,*cuts],[*cuts,bottom]):
        h = b-y
        x0,x1 = max(0,left-5*h),min(image.width,left+h)
        tile = mask[start:end,x0:x1]
        if not tile.any():
            return
        isolated = Image.fromarray(np.where(tile,0,255).astype('uint8')).convert('RGB')
        original = image.crop((x0,start,min(image.width,left+8*h),end))
        strips.append((number,original,isolated))
    outputs = []
    for col in (1,2):
        sheet = Image.new('RGB',(50+max(v[col].width for v in strips),sum(v[col].height+12 for v in strips)), 'white')
        draw = ImageDraw.Draw(sheet)
        pos = 0
        for row in strips:
            draw.text((5,pos+row[col].height//2),str(row[0]),fill='black')
            sheet.paste(row[col],(46,pos));pos+=row[col].height+12
        outputs.append(sheet)
    return outputs


def review(record, path, key, settings, *, allow_model, deadline=None):
    from . import grading as grade
    rows = rows_for_review(record)
    if not rows:
        return False
    receipt = Path(settings.data_dir)/'u2-margin'/(key+'.rows.json')
    numbers = [str(r['number']) for r in rows]
    try:
        observations = json.loads(receipt.read_text(encoding='utf8'))
    except (FileNotFoundError, ValueError):
        if not allow_model:
            return False
        image = grade._upright(path)
        mask,colour = grade.mark_ink(image)
        if colour != '红':
            return False
        views = panels(image,mask,rows,grade.red_marks(mask))
        if not views:
            return False
        end = min(deadline if deadline is not None else float('inf'),time.time()+settings.u2_timeout_seconds)
        observations = []
        for view in views:
            left = end-time.time()
            if left<=0:
                return False
            prompt = ('左栏是对应原卷题号。每行只抄该行中央的手写英文字母，忽略印刷题干、选项和其他行。'
                      '这是笔迹辨认，不做题。看不清填 ?。只输出 JSON 对象，键为左栏题号，值为一个大写字母或 ?。')
            reply = grade._json(grade._ask_grade(settings,prompt,grade._url(view),effort='low',timeout=left,attempts=1))
            if not isinstance(reply,dict) or set(reply)!=set(numbers):
                return False
            observations.append({n:str(reply[n]).strip().upper() for n in numbers})
        grade._save_cache(receipt,observations)
    if (not isinstance(observations,list) or len(observations)!=2
            or any(not isinstance(s,dict) or set(s)!=set(numbers) for s in observations)):
        return False
    for row in rows:
        n = str(row['number'])
        a,b = (s[n] for s in observations)
        row.update(mark='看不清',correction='',ids=[],paired_mark_verified=False)
        if a==b and isinstance(a,str) and re.fullmatch('[A-D]',a):
            row.pop('correction_unclear',None)
            row.pop('joined_margin_letters',None)
            row.update(margin_letter=a,evidence=f'按印刷题干分行，两个视角均读到红字 {a}；本图无对应黑笔原选。')
        else:
            row.update(correction_unclear=True,evidence='两次分行读字未能确认红字，保留两份读数。')
    record['margin_row_observations']=observations
    return True

