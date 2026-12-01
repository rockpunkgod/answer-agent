"""Off-duty archive: each answered question as Markdown (original, answer, pain points) in a git repo.

Runs once per off-duty stretch after the questions in hand are finished (and
from the workbench button). Only questions sent since the last archive are
written; the last archived id is kept in kv 'archive:last_id'.

Layout of the archive repository:

    <repo>/
      README.md                       index of days, newest first
      pain-points.csv                 one row per question, for sorting/filtering
      2026-11-18/
        README.md                     the day's questions grouped by group
        27S💡English【答疑2群】/
          q27-完形填空.md              one question: original, answer, pain points

This is a framework meant to be refined: `render_question` decides what a
question page looks like, `PAIN_PROMPT` what counts as a pain point. Student
names are replaced by a stable alias unless `archive_anonymize` is off; photos
are not copied unless `archive_include_images` is on. Keep the repo private.
"""
import csv
from datetime import datetime
from hashlib import sha1
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess

from . import usage

log = logging.getLogger('autopilot')

PAIN_PROMPT = """你在给下一位接手答疑的英语老师写复盘。输入都是档案资料。只输出一个 JSON 对象。
pain_point：写清学生具体在哪个判断步骤卡住，例如“知道先行词是地点，但不知道怎么在 where 和 which 之间选”。
学生只要求讲解时，如实写其要求。只发图片且没有说明时写“学生未说明具体卡点”。老师讲过什么不能证明学生为什么错。
evidence_quote：从本次学生原话中逐字摘录一处能支持上述概括的短句，最多80字。没有合适原话时写空字符串。
knowledge_points：字符串数组，只列本次问题直接涉及的知识点。error_types：字符串数组，只在学生原话或作答痕迹能支持时填写；
一处答案不同仅能说明作答差异，不能由此断定粗心、没背或基础差。证据不足用空数组。
advice：给一个学生下次可以直接做的检查步骤，如“把先行词代回从句，检查缺的是主宾语还是地点状语”。材料不足时留空。
同一批有多篇或同号题时，在卡点中用篇名或题干短语区分，只归纳有依据的卡点。"""


# ---- collecting ---------------------------------------------------------------
def alias(group, student):
    return 'S' + sha1(f'{group}|{student}'.encode('utf-8')).hexdigest()[:6]


def _json(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def original_text(row, parts):
    """The best text of the question itself: a confirmed original, else the erased photo, else OCR."""
    search = _json(row.get('search_result'), {})
    from .search import candidates_for
    originals, cleaned = [], []
    for record in search.get('images', []):
        matched = {m.get('candidate_id') for m in record.get('matches', [])}
        for candidate in candidates_for(record):
            if candidate.get('hint_id') in matched and candidate.get('text'):
                originals.append(candidate['text'])
        erase = record.get('handwriting_erase') or {}
        if erase.get('status') == 'CLEANED' and erase.get('text'):
            cleaned.append(erase['text'])
    if originals:
        return '作业帮原题', '\n\n'.join(originals)
    if cleaned:
        return '去手写后识别', '\n\n'.join(cleaned)
    texts = [p['text'] for p in parts if p['kind'] == 'image' and p.get('text')]
    return '照片识别', '\n\n'.join(texts)


def archived_ids(repo, index):
    """Question ids already written to the archive (index first ids and every sidecar occurrence)."""
    done = set()
    for item in index.get('items', []):
        done.add(item.get('first_id'))
        sidecar = (repo / item.get('file', '')).with_suffix('.json')
        if item.get('file') and sidecar.is_file():
            done.update(o.get('id') for o in _json(sidecar.read_text(encoding='utf-8'), {}).get('occurrences', []))
    return {i for i in done if isinstance(i, int)}


def collect(store, after_id, limit=500, archived=None):
    """Questions sent (or answered by a teacher) and not archived yet, with what a page needs.

    With `archived` (ids already in the archive repo) every such question is taken,
    including older ones a teacher answered by hand later: the id cursor alone
    never went back for those. Without it, only ids after `after_id` (old behaviour).
    """
    if archived is None:
        rows = store.all("SELECT * FROM questions WHERE id>? AND status IN ('SENT','HUMAN') ORDER BY id LIMIT ?",
                         (after_id, limit))
    else:
        rows = [r for r in store.all("SELECT * FROM questions WHERE status IN ('SENT','HUMAN') ORDER BY id")
                if r['id'] not in archived][:limit]
    entries = []
    for row in rows:
        if row.get('kind') == '请先批改':
            continue        # only the "please mark it first" reply: nothing to archive
        parts = store.all('SELECT id, kind, text, image_path, role FROM messages WHERE question_id=? ORDER BY id', (row['id'],))
        source, original = original_text(row, parts)
        # The photos this question is about: its own, or for a follow-up without a new
        # photo ("其他空也看看") the ones its plan used. Their OCR is the dedup key: one
        # consistent source (the shown original may be the erased or searched text).
        photo_texts = [p['text'] for p in parts if p['kind'] == 'image' and p.get('text')]
        if not photo_texts:
            catalog = _json(row.get('context_plan'), {}).get('catalog_ids') or []
            numbers = sorted({n for task in _json(row.get('plan'), []) for n in task.get('images') or []})
            used = [catalog[n - 1] for n in numbers if 0 < n <= len(catalog)] or catalog
            texts = [store.one("SELECT text FROM messages WHERE id=? AND kind='image'", (mid,)) for mid in used]
            photo_texts = [t['text'] for t in texts if t and t['text']]
            if not photo_texts:
                # No photo list recorded (older questions): the follow-up continues the
                # student's latest earlier question that had photos.
                for earlier in store.all("SELECT id FROM questions WHERE group_name=? AND student=? AND id<? "
                                         "ORDER BY id DESC LIMIT 5", (row['group_name'], row['student'], row['id'])):
                    photo_texts = [m['text'] for m in store.all("SELECT text FROM messages WHERE question_id=? AND kind='image' "
                                                                "AND text<>'' ORDER BY id", (earlier['id'],))]
                    if photo_texts:
                        break
            if not original.strip() and photo_texts:
                original, source = '\n\n'.join(photo_texts), '此前发的题图'
        grading = _json(row.get('grading'), {})
        wrong = [dict(image=r.get('image'), material=m.get('material'), **i)
                 for r in grading.get('images', []) if r.get('status') == 'GRADED'
                 for m in r.get('materials', []) for i in m.get('items', []) if i.get('mark') == '错']
        entries.append(dict(
            id=row['id'], group=row['group_name'], student=row['student'], kind=row['kind'] or '其他',
            targets=row['targets'] or '', created_at=row['created_at'] or '', sent_at=row.get('sent_at') or '',
            status=row['status'], asked=[p['text'] for p in parts if p['kind'] == 'text' and p.get('text') and p.get('role') not in ('context', 'record')],
            images=[p['image_path'] for p in parts if p['kind'] == 'image' and p.get('image_path')],
            plan=_json(row.get('plan'), []), summary=row['summary'] or '', answer=row['answer'] or '',
            original_source=source, original=original, wrong=wrong, problem_text='\n\n'.join(photo_texts)))
    return entries


def pain_points(entry, brain):
    """DeepSeek condenses the student's difficulty; on failure fall back to their own words."""
    material = '\n'.join([
        '学生原话：' + ' / '.join(entry['asked']),
        '讲解计划的疑问：' + '；'.join(t.get('focus', '') for t in entry['plan'] if t.get('focus')),
        # Numbers only: what the student wrote was read from the photo and may be wrong.
        '看图判出的错题：' + '；'.join(f'图{w.get("image")} {w.get("material") or ""} 第{w.get("number")}题'
                               for w in entry['wrong']),
        '老师讲解（节选）：' + entry['answer'][:2500]])
    try:
        raw = brain._chat(brain.settings.classify_model, [
            {'role': 'system', 'content': PAIN_PROMPT}, {'role': 'user', 'content': material}],
            json_mode=True, timeout=120, attempts=2)
        value = json.loads(raw)
        quote = str(value.get('evidence_quote') or '').strip()
        # Students' messages wrap lines ("后面\n并没有说reason"); the model quotes them
        # without the breaks. Compare ignoring whitespace, still word for word.
        bare = re.sub(r'\s+', '', quote)
        verbatim = bool(bare) and any(bare in re.sub(r'\s+', '', s) for s in entry['asked'])

        def labels(key, limit):
            items = value.get(key)
            return [s.strip() for s in items if isinstance(s, str) and s.strip()][:limit] if isinstance(items, list) else []
        return dict(pain_point=str(value.get('pain_point') or ''),
                    evidence_quote=quote if 0 < len(quote) <= 80 and verbatim else '',
                    knowledge_points=labels('knowledge_points', 6),
                    error_types=labels('error_types', 4),
                    advice=str(value.get('advice') or ''))
    except Exception as error:
        log.warning('pain points for #%s failed: %s', entry['id'], error)
        return dict(pain_point=' / '.join(entry['asked'])[:200], knowledge_points=[], error_types=[], advice='')


# ---- de-duplication ---------------------------------------------------------------------
MERGE_PROMPT = """下面是同一道题在不同次提问时概括出的学生痛点，每条前面是提问编号。
把意思相同（卡在同一个判断步骤）的痛点合并成一条，合并后的说法要具体，写清卡在哪个判断步骤；意思不同的分开。
每个编号必须且只能出现在一组里。只输出 JSON：{"groups": [{"pain": "合并后的痛点", "ids": [27, 40]}]}"""

SUMMARY_PROMPT = """下面是答疑档案里所有提问的学生痛点，每条前面是提问编号和题型。
把卡在同一个判断步骤、同一类问题的痛点归为一类，每类写一句具体的说明（让老师一眼看出学生普遍卡在哪），列出包含的编号。
“学生未说明具体卡点”“只要求讲解”这类没有具体卡点的单独归为一类。每个编号必须且只能出现在一类里。
只输出 JSON：{"groups": [{"pain": "这一类痛点", "ids": [27, 40, 52]}]}"""


def problem_key(entry):
    """What makes two asks the same question: the printed problem text, else the question words."""
    letters = re.sub(r'[^a-z]', '', (entry.get('problem_text') or entry.get('original') or '').casefold())
    if len(letters) >= 80:
        return 'text:' + letters[:800]
    return 'ask:' + re.sub(r'\W', '', ' '.join(entry.get('asked') or []).casefold())[:300]


def find_duplicate(items, key):
    """The archived question with the same problem. OCR of two students' photos of the
    same page differs (their handwriting, crop), so printed text matches fuzzily."""
    from difflib import SequenceMatcher
    kind, body = key.split(':', 1)
    if len(body) < 20:
        return None
    best, score = None, 0.0
    for item in items:
        other_kind, other = item['key'].split(':', 1)
        if other_kind != kind:
            continue
        matcher = SequenceMatcher(None, body, other, autojunk=False)
        if matcher.real_quick_ratio() < 0.8 or matcher.quick_ratio() < 0.8:
            continue
        ratio = matcher.ratio()
        if ratio > score:
            best, score = item, ratio
    return best if score >= (0.8 if kind == 'text' else 0.9) else None


def _groups(brain, prompt, lines, ids):
    """DeepSeek groups numbered pain points; None unless every id lands in exactly one group."""
    try:
        raw = brain._chat(brain.settings.classify_model, [
            {'role': 'system', 'content': prompt}, {'role': 'user', 'content': '\n'.join(lines)}],
            json_mode=True, timeout=180, attempts=2,
            purpose='archive_merge_pains' if prompt == MERGE_PROMPT else 'archive_pain_summary')
        groups = json.loads(raw).get('groups') or []
    except Exception as error:
        log.warning('pain grouping failed: %s', error)
        return None
    seen, result = [], []
    for group in groups if isinstance(groups, list) else []:
        members = [int(i) for i in group.get('ids') or [] if str(i).isdigit() and int(i) in ids]
        if members and str(group.get('pain') or '').strip():
            result.append(dict(pain=str(group['pain']).strip(), ids=members, count=len(members)))
            seen += members
    if sorted(seen) != sorted(ids):
        return None
    return sorted(result, key=lambda g: -g['count'])


def merge_pains(occurrences, brain):
    """One question asked several times: identical pain points become one, with a count."""
    single = [dict(pain=o['pain']['pain_point'] or '学生未说明具体卡点', ids=[o['id']], count=1) for o in occurrences]
    if len(occurrences) < 2:
        return single
    lines = [f'#{o["id"]}：{o["pain"]["pain_point"] or "学生未说明具体卡点"}' for o in occurrences]
    return _groups(brain, MERGE_PROMPT, lines, [o['id'] for o in occurrences]) or single


def tally(occurrences, key):
    """Labels across all asks of one question, most frequent first: [(label, count)]."""
    counts = {}
    for occurrence in occurrences:
        for label in occurrence['pain'].get(key) or []:
            counts[label] = counts.get(label, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])


def render_summary(groups, links, total):
    lines = ['# 痛点汇总', '', f'共 {total} 次提问，按相同的卡点归类，次数从多到少。', '']
    for number, group in enumerate(groups, 1):
        refs = '、'.join(f'[#{i}]({links[i]})' if i in links else f'#{i}' for i in group['ids'])
        lines += [f'## {number}. {group["pain"]}（{group["count"]} 次）', '', f'涉及：{refs}', '']
    return '\n'.join(lines)


# ---- rendering (refine freely) --------------------------------------------------------
def _safe(name):
    return re.sub(r'[\\/:*?"<>|]+', '_', name).strip() or '未命名'


def render_question(entry, pain, who, image_links, repeats=None):
    """One question page. `repeats`: all asks of this question (same original) and their
    merged pain points; with more than one ask the page shows counts instead of one pain."""
    occurrences = (repeats or {}).get('occurrences') or []
    if len(occurrences) > 1:
        return _render_repeated(entry, repeats, image_links)
    target = entry['targets'].strip()
    title = f'#{entry["id"]} {entry["kind"]}' + (f' · {target}' if target else '')
    def cell(value):
        return str(value if value is not None else '').replace('|', r'\|').replace('\n', '<br>')

    lines = [
        '---',
        f'id: {entry["id"]}',
        f'group: {json.dumps(entry["group"], ensure_ascii=False)}',
        f'student: {json.dumps(who, ensure_ascii=False)}',
        f'type: {json.dumps(entry["kind"], ensure_ascii=False)}',
        f'targets: {json.dumps(target, ensure_ascii=False)}',
        f'asked_at: "{entry["created_at"]}"',
        f'knowledge_points: {json.dumps(pain["knowledge_points"], ensure_ascii=False)}',
        f'error_types: {json.dumps(pain["error_types"], ensure_ascii=False)}',
        '---',
        '',
        f'# {title}',
        '',
        '[返回当日索引](../README.md)',
        '',
        '## 学生卡在哪里',
        '',
        pain["pain_point"] or '现有记录不足以定位具体卡点。',
        '',
        *(['学生原话摘录', '', *['> ' + s for s in pain['evidence_quote'].splitlines()], ''] if pain.get('evidence_quote') else []),
        *([f'- **相关知识点**　{"、".join(pain["knowledge_points"])}'] if pain['knowledge_points'] else []),
        f'- **错因类型**　{"、".join(pain["error_types"]) or "现有记录不足以判断"}',
        *([f'- **下次可以这样检查**　{pain["advice"]}'] if pain['advice'] else []),
        '',
        '## 学生的提问',
        '',
        *(['\n'.join('> ' + line for line in text.splitlines()) + '\n' for text in entry['asked']] or ['未记录文字提问。']),
        '',
    ]
    if entry['wrong']:
        lines += ['## 学生做错的空', '', '学生答案和订正是看照片读出来的，可能有误。', '',
                  '| 图 | 篇 | 题号 | 学生答案 | 订正 |', '|---|---|---|---|---|']
        lines += ['| ' + ' | '.join(cell(w.get(k)) for k in ('image', 'material', 'number', 'student', 'correction')) + ' |'
                  for w in entry['wrong']]
        lines.append('')
    if image_links:
        lines += ['## 原图', '', *[f'![图片{i}]({link})' for i, link in enumerate(image_links, 1)], '']
    lines += [f'## 原题（{entry["original_source"]}）', '', '```text', entry['original'].strip() or '（没有识别出题面）', '```', '',
              '## 答案', '', entry['summary'] or '（无题号答案）', '',
              '## 讲解（老师人工回复）' if entry.get('status') == 'HUMAN' else '## 讲解', '',
              entry['answer'].strip() or '未记录讲解正文。', '']
    return '\n'.join(lines)


def _render_repeated(entry, repeats, image_links):
    """A question asked several times: one page, counts on the pain points and labels."""
    occurrences = repeats['occurrences']
    count = len(occurrences)
    knowledge, errors = tally(occurrences, 'knowledge_points'), tally(occurrences, 'error_types')
    advice = [o['pain'].get('advice') for o in occurrences if o['pain'].get('advice')]
    quotes = [(o['id'], o['pain'].get('evidence_quote')) for o in occurrences if o['pain'].get('evidence_quote')]
    lines = [
        '---',
        f'id: {entry["id"]}',
        f'asked_ids: {json.dumps([o["id"] for o in occurrences])}',
        f'repeat_count: {count}',
        f'type: {json.dumps(entry["kind"], ensure_ascii=False)}',
        f'knowledge_points: {json.dumps([k for k, _ in knowledge], ensure_ascii=False)}',
        '---',
        '',
        f'# #{entry["id"]} {entry["kind"]}（重复 {count} 次）',
        '',
        '[返回当日索引](../README.md)',
        '',
        f'这道题一共被问了 **{count} 次**：',
        '',
        *[f'- #{o["id"]}　{o["date"]}　{o["group"]}　{o["who"]}' + (f'　第 {o["targets"]} 题' if o.get('targets') else '')
          for o in occurrences],
        '',
        f'## 学生卡在哪里（{count} 次合并，相同的痛点已合并计数）',
        '',
        *[f'- **{g["count"]} 次**　{g["pain"]}（' + '、'.join(f'#{i}' for i in g['ids']) + '）' for g in repeats.get('merged') or []],
        '',
    ]
    if quotes:
        lines += ['学生原话摘录', '', *[f'> #{i}：{q}' for i, q in quotes], '']
    if knowledge:
        lines.append('- **相关知识点**　' + '、'.join(f'{k}（{n} 次）' for k, n in knowledge))
    lines.append('- **错因类型**　' + ('、'.join(f'{k}（{n} 次）' for k, n in errors) if errors else '现有记录不足以判断'))
    if advice:
        lines.append('- **下次可以这样检查**　' + advice[-1])
    lines += ['', '## 每次的提问', '']
    for o in occurrences:
        lines += [f'### #{o["id"]}（{o["date"]}，{o["who"]}）', '',
                  *(['\n'.join('> ' + line for line in text.splitlines()) + '\n' for text in o.get('asked') or []] or ['未记录文字提问。']),
                  '']
    if image_links:
        lines += ['## 原图', '', *[f'![图片{i}]({link})' for i, link in enumerate(image_links, 1)], '']
    lines += [f'## 原题（{entry["original_source"]}）', '', '```text', entry['original'].strip() or '（没有识别出题面）', '```', '',
              '## 答案', '', entry['summary'] or '（无题号答案）', '',
              '## 讲解（第一次的讲解' + ('，老师人工回复）' if entry.get('status') == 'HUMAN' else '）'), '',
              entry['answer'].strip() or '未记录讲解正文。', '']
    return '\n'.join(lines)


CSV_HEADER = ['日期', '题目ID', '群', '学生', '题型', '题号', '痛点', '知识点', '错因类型', '建议', '文件', '第几次']


def render_day(day, rows):
    """The day's page from its rows in pain-points.csv (regenerated each run, never duplicated)."""
    lines = [f'# {day}', '']
    for group in sorted({r['群'] for r in rows}):
        lines += [f'## {group}', '', '| 题目 | 学生 | 题型 | 痛点 | 知识点 |', '|---|---|---|---|---|']
        for r in [x for x in rows if x['群'] == group]:
            # A repeat links to the merged page, which may sit under an earlier day.
            link = '../' + r['文件'] if not r['文件'].startswith(day + '/') else r['文件'].split('/', 1)[1]
            nth = int(r.get('第几次') or 1)
            cells = [f'[#{r["题目ID"]}]({link})' + (f'（重复第 {nth} 次）' if nth > 1 else ''),
                     r['学生'], r['题型'], r['痛点'], r['知识点']]
            lines.append('| ' + ' | '.join(c.replace('|', '/').replace('\n', ' ') for c in cells) + ' |')
        lines.append('')
    return '\n'.join(lines)


def _write_summary(repo, items, brain, limit=400):
    """痛点汇总.md: every ask's pain point grouped by sticking point, with counts."""
    occurrences, links = [], {}
    for item in items:
        try:
            sidecar = json.loads((repo / item['file']).with_suffix('.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        for o in sidecar.get('occurrences', []):
            occurrences.append((o['id'], sidecar.get('entry', {}).get('kind', ''), o['pain'].get('pain_point') or '学生未说明具体卡点'))
            links[o['id']] = item['file']
    occurrences = sorted(occurrences)[-limit:]
    if not occurrences:
        return
    groups = _groups(brain, SUMMARY_PROMPT, [f'#{i}（{kind}）：{pain}' for i, kind, pain in occurrences],
                     [i for i, _, _ in occurrences])
    if groups is None:          # keep the previous summary rather than write an unchecked one
        log.warning('pain summary not rewritten: grouping did not cover every ask')
        return
    (repo / '痛点汇总.md').write_text(render_summary(groups, links, len(occurrences)), encoding='utf-8')


# ---- git ----------------------------------------------------------------------------------
def _git(repo, *args, check=True):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, encoding='utf-8',
                            errors='replace', timeout=120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if check and result.returncode:
        raise RuntimeError(f'git {args[0]} 失败：{(result.stderr or result.stdout).strip()[:300]}')
    return result.stdout.strip()


def ensure_repo(repo, remote):
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / '.git').exists():
        _git(repo, 'init', '-b', 'main')
    if remote:
        current = _git(repo, 'remote', 'get-url', 'origin', check=False)
        if not current:
            _git(repo, 'remote', 'add', 'origin', remote)
        elif current != remote:
            _git(repo, 'remote', 'set-url', 'origin', remote)


# ---- the job --------------------------------------------------------------------------------
def run(settings, store, brain, *, manual=False):
    """Write every newly answered question into the archive repo; commit; push if configured."""
    from .locking import resource_lock
    if settings.archive_directory is None:
        raise RuntimeError('请先在设置页填写归档仓库目录')
    with resource_lock(settings.data_dir / 'archive.lock', timeout=5):
        try:
            return _run(settings, store, brain, manual)
        except Exception as error:
            store.put('archive:last_run', dict(error=str(error)[:300], at=datetime.now().astimezone().isoformat(timespec='seconds')))
            raise
        finally:
            store.activity_done('archive')


def _run(settings, store, brain, manual):
    repo = settings.archive_directory
    ensure_repo(repo, settings.archive_remote.strip())
    after = int(store.get('archive:last_id', 0))
    # index.json: one item per distinct question (its problem key and page); each page
    # has a .json sidecar with every ask of it, so repeats can be merged again later.
    index_path = repo / 'index.json'
    index = _json(index_path.read_text(encoding='utf-8'), {}) if index_path.exists() else {}
    items = index.setdefault('items', [])
    entries = collect(store, after, archived=archived_ids(repo, index) if index_path.exists() else None)
    store.activity('archive', f'整理归档：{len(entries)} 道新题')
    index_rows = []
    for entry in entries:
        with usage.question(entry['id']):
            pain = pain_points(entry, brain)
        who = alias(entry['group'], entry['student']) if settings.archive_anonymize else entry['student']
        day = (entry['created_at'] or datetime.now().isoformat())[:10]
        key = problem_key(entry)
        item = find_duplicate(items, key)
        occurrence = dict(id=entry['id'], date=day, group=entry['group'], who=who, targets=entry['targets'],
                          asked=entry['asked'], summary=entry['summary'], pain=pain)
        if item:
            relative = item['file']
            sidecar = _json((repo / relative).with_suffix('.json').read_text(encoding='utf-8'), {})
            sidecar.setdefault('occurrences', []).append(occurrence)
            first = sidecar.get('entry') or entry
        else:
            relative = f'{day}/{_safe(entry["group"])}/q{entry["id"]}-{_safe(entry["kind"])}.md'
            item = dict(key=key, file=relative, first_id=entry['id'])
            items.append(item)
            first = {k: v for k, v in entry.items() if k != 'images'}
            sidecar = dict(entry=first, occurrences=[occurrence])
        page = repo / relative
        page.parent.mkdir(parents=True, exist_ok=True)
        links = []
        if settings.archive_include_images:
            for n, source in enumerate(entry['images'], 1):
                if Path(source).is_file():
                    target = page.parent / f'q{entry["id"]}-{n}{Path(source).suffix or ".jpg"}'
                    shutil.copyfile(source, target)
                    links.append(target.name)
        with usage.question(entry['id']):
            sidecar['merged'] = merge_pains(sidecar['occurrences'], brain)
        item['count'] = len(sidecar['occurrences'])
        page.with_suffix('.json').write_text(json.dumps(sidecar, ensure_ascii=False, indent=1), encoding='utf-8')
        page.write_text(render_question(first, sidecar['occurrences'][0]['pain'], who, links, repeats=sidecar), encoding='utf-8')
        index_rows.append([day, entry['id'], entry['group'], who, entry['kind'], entry['targets'], pain['pain_point'],
                           '、'.join(pain['knowledge_points']), '、'.join(pain['error_types']), pain['advice'],
                           relative, len(sidecar['occurrences'])])
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding='utf-8')
    if entries:
        _write_summary(repo, items, brain)
    if index_rows:
        table = repo / 'pain-points.csv'
        new = not table.exists()
        with open(table, 'a', encoding='utf-8-sig' if new else 'utf-8', newline='') as stream:
            writer = csv.writer(stream)
            if new:
                writer.writerow(CSV_HEADER)
            writer.writerows(index_rows)
        with open(table, encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        for day in {r[0] for r in index_rows}:
            (repo / day / 'README.md').write_text(render_day(day, [r for r in rows if r['日期'] == day]), encoding='utf-8')
        all_days = sorted((p.name for p in repo.iterdir() if p.is_dir() and re.fullmatch(r'\d{4}-\d{2}-\d{2}', p.name)), reverse=True)
        (repo / 'README.md').write_text('# 答疑题目档案\n\n- [痛点汇总（按次数）](痛点汇总.md)\n\n'
                                        + '\n'.join(f'- [{d}]({d}/README.md)' for d in all_days) + '\n', encoding='utf-8')
    result = dict(count=len(entries), committed=False, pushed=False, at=datetime.now().astimezone().isoformat(timespec='seconds'))
    if entries:
        _git(repo, 'add', '-A')
        if _git(repo, 'status', '--porcelain'):
            _git(repo, 'commit', '-m', f'答疑归档：{len(entries)} 道题（#{entries[0]["id"]}–#{entries[-1]["id"]}）')
            result['committed'] = True
        store.put('archive:last_id', max(after, max(e['id'] for e in entries)))
    if settings.archive_push and settings.archive_remote.strip() and (result['committed'] or manual):
        try:
            _git(repo, 'push', '-u', 'origin', 'HEAD')
            result['pushed'] = True
        except RuntimeError as error:
            result['error'] = str(error)
    store.put('archive:last_run', result)
    return result
