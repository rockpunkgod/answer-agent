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

log = logging.getLogger('autopilot')

PAIN_PROMPT = """你在帮高考英语答疑老师整理学生的问题档案。根据学生的提问原话、讲解计划里的疑问、看图读出的错题和老师的讲解，
概括这位学生在这道题上的痛点。只输出 JSON：
{"pain_point": "一句话，学生卡在哪里（用学生能认出来的说法）",
 "knowledge_points": ["涉及的知识点或方法，例如 定语从句关系副词 where", "..."],
 "error_types": ["错因类型，例如 先行词判断、非谓语主被动、词性转换、审题、方法不会用"],
 "advice": "一句话，以后遇到同类题怎么做"}"""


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
    originals, cleaned = [], []
    for record in search.get('images', []):
        matched = {m.get('candidate_id') for m in record.get('matches', [])}
        for candidate in record.get('candidates', []):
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


def collect(store, after_id, limit=500):
    """Questions sent (or answered by a teacher) after `after_id`, with what a page needs."""
    rows = store.all("SELECT * FROM questions WHERE id>? AND status IN ('SENT','HUMAN') ORDER BY id LIMIT ?",
                     (after_id, limit))
    entries = []
    for row in rows:
        parts = store.all('SELECT id, kind, text, image_path, role FROM messages WHERE question_id=? ORDER BY id', (row['id'],))
        source, original = original_text(row, parts)
        grading = _json(row.get('grading'), {})
        wrong = [dict(image=r.get('image'), material=m.get('material'), **i)
                 for r in grading.get('images', []) if r.get('status') == 'GRADED'
                 for m in r.get('materials', []) for i in m.get('items', []) if i.get('mark') == '错']
        entries.append(dict(
            id=row['id'], group=row['group_name'], student=row['student'], kind=row['kind'] or '其他',
            targets=row['targets'] or '', created_at=row['created_at'] or '', sent_at=row.get('sent_at') or '',
            status=row['status'], asked=[p['text'] for p in parts if p['kind'] == 'text' and p.get('text')],
            images=[p['image_path'] for p in parts if p['kind'] == 'image' and p.get('image_path')],
            plan=_json(row.get('plan'), []), summary=row['summary'] or '', answer=row['answer'] or '',
            original_source=source, original=original, wrong=wrong))
    return entries


def pain_points(entry, brain):
    """DeepSeek condenses the student's difficulty; on failure fall back to their own words."""
    material = '\n'.join([
        '学生原话：' + ' / '.join(entry['asked']),
        '讲解计划的疑问：' + '；'.join(t.get('focus', '') for t in entry['plan'] if t.get('focus')),
        '看图读出的错题：' + '；'.join(f'{w["number"]} 学生写 {w.get("student")}，订正 {w.get("correction")}'
                               for w in entry['wrong']),
        '老师讲解（节选）：' + entry['answer'][:2500]])
    try:
        raw = brain._chat(brain.settings.classify_model, [
            {'role': 'system', 'content': PAIN_PROMPT}, {'role': 'user', 'content': material}],
            json_mode=True, timeout=120, attempts=2)
        value = json.loads(raw)
        return dict(pain_point=str(value.get('pain_point') or ''),
                    knowledge_points=[str(v) for v in value.get('knowledge_points') or []][:6],
                    error_types=[str(v) for v in value.get('error_types') or []][:4],
                    advice=str(value.get('advice') or ''))
    except Exception as error:
        log.warning('pain points for #%s failed: %s', entry['id'], error)
        return dict(pain_point=' / '.join(entry['asked'])[:200], knowledge_points=[], error_types=[], advice='')


# ---- rendering (refine freely) --------------------------------------------------------
def _safe(name):
    return re.sub(r'[\\/:*?"<>|]+', '_', name).strip() or '未命名'


def render_question(entry, pain, who, image_links):
    lines = [
        '---',
        f'id: {entry["id"]}',
        f'group: "{entry["group"]}"',
        f'student: "{who}"',
        f'type: "{entry["kind"]}"',
        f'targets: "{entry["targets"]}"',
        f'asked_at: "{entry["created_at"]}"',
        f'knowledge_points: {json.dumps(pain["knowledge_points"], ensure_ascii=False)}',
        f'error_types: {json.dumps(pain["error_types"], ensure_ascii=False)}',
        '---',
        '',
        f'# #{entry["id"]} {entry["kind"]} · 第 {entry["targets"]} 题',
        '',
        '## 学生痛点',
        '',
        f'- **卡在哪里**：{pain["pain_point"] or "（待补）"}',
        f'- **知识点**：{"、".join(pain["knowledge_points"]) or "（待补）"}',
        f'- **错因类型**：{"、".join(pain["error_types"]) or "（待补）"}',
        f'- **以后怎么做**：{pain["advice"] or "（待补）"}',
        '',
        '## 学生的提问',
        '',
        *([f'> {text}' for text in entry['asked']] or ['> （只发了图片）']),
        '',
    ]
    if entry['wrong']:
        lines += ['## 学生做错的空', '', '| 图 | 篇 | 题号 | 学生答案 | 订正 |', '|---|---|---|---|---|']
        lines += [f'| {w.get("image")} | {w.get("material") or ""} | {w["number"]} | {w.get("student") or ""} | {w.get("correction") or ""} |'
                  for w in entry['wrong']]
        lines.append('')
    if image_links:
        lines += ['## 原图', '', *[f'![图片{i}]({link})' for i, link in enumerate(image_links, 1)], '']
    lines += [f'## 原题（{entry["original_source"]}）', '', '```text', entry['original'].strip() or '（没有识别出题面）', '```', '',
              '## 答案', '', entry['summary'] or '（无题号答案）', '',
              '## 讲解', '', entry['answer'].strip(), '']
    return '\n'.join(lines)


CSV_HEADER = ['日期', '题目ID', '群', '学生', '题型', '题号', '痛点', '知识点', '错因类型', '建议', '文件']


def render_day(day, rows):
    """The day's page from its rows in pain-points.csv (regenerated each run, never duplicated)."""
    lines = [f'# {day}', '']
    for group in sorted({r['群'] for r in rows}):
        lines += [f'## {group}', '', '| 题目 | 学生 | 题型 | 痛点 | 知识点 |', '|---|---|---|---|---|']
        for r in [x for x in rows if x['群'] == group]:
            link = r['文件'].split('/', 1)[1] if '/' in r['文件'] else r['文件']
            cells = [f'[#{r["题目ID"]}]({link})', r['学生'], r['题型'], r['痛点'], r['知识点']]
            lines.append('| ' + ' | '.join(c.replace('|', '/').replace('\n', ' ') for c in cells) + ' |')
        lines.append('')
    return '\n'.join(lines)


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
    if not settings.archive_repo_dir:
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
    repo = Path(settings.archive_repo_dir)
    ensure_repo(repo, settings.archive_remote.strip())
    after = int(store.get('archive:last_id', 0))
    entries = collect(store, after)
    store.activity('archive', f'整理归档：{len(entries)} 道新题')
    index_rows = []
    for entry in entries:
        pain = pain_points(entry, brain)
        who = alias(entry['group'], entry['student']) if settings.archive_anonymize else entry['student']
        day = (entry['created_at'] or datetime.now().isoformat())[:10]
        folder = repo / day / _safe(entry['group'])
        folder.mkdir(parents=True, exist_ok=True)
        links = []
        if settings.archive_include_images:
            for n, source in enumerate(entry['images'], 1):
                if Path(source).is_file():
                    target = folder / f'q{entry["id"]}-{n}{Path(source).suffix or ".jpg"}'
                    shutil.copyfile(source, target)
                    links.append(target.name)
        name = f'q{entry["id"]}-{_safe(entry["kind"])}.md'
        (folder / name).write_text(render_question(entry, pain, who, links), encoding='utf-8')
        index_rows.append([day, entry['id'], entry['group'], who, entry['kind'], entry['targets'], pain['pain_point'],
                           '、'.join(pain['knowledge_points']), '、'.join(pain['error_types']), pain['advice'],
                           f'{day}/{_safe(entry["group"])}/{name}'])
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
        (repo / 'README.md').write_text('# 答疑题目档案\n\n' + '\n'.join(f'- [{d}]({d}/README.md)' for d in all_days) + '\n',
                                        encoding='utf-8')
    result = dict(count=len(entries), committed=False, pushed=False, at=datetime.now().astimezone().isoformat(timespec='seconds'))
    if entries:
        _git(repo, 'add', '-A')
        if _git(repo, 'status', '--porcelain'):
            _git(repo, 'commit', '-m', f'答疑归档：{len(entries)} 道题（#{entries[0]["id"]}–#{entries[-1]["id"]}）')
            result['committed'] = True
        store.put('archive:last_id', entries[-1]['id'])
    if settings.archive_push and settings.archive_remote.strip() and (result['committed'] or manual):
        try:
            _git(repo, 'push', '-u', 'origin', 'HEAD')
            result['pushed'] = True
        except RuntimeError as error:
            result['error'] = str(error)
    store.put('archive:last_run', result)
    return result
