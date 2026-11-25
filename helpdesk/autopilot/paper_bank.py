"""Local bank of papers whose print is known: printed text, answers with their standing, and the photos that showed them.

Sources today:
- verified_papers.json: answers checked item by item against the original photo (level 'verified');
- Zuoyebang originals that search.confirm matched letter for letter on a student's photo; their
  answer key is that version's key (level 'original_key').
search.enrich asks the bank before Zuoyebang (`settings.paper_bank_mode`): FTS5 picks the few papers
sharing the most distinctive words with the photo's text, then search.confirm decides with the same
verbatim bar a Zuoyebang candidate must pass. 'shadow' (default) only records what the bank would
have matched; 'supplement' adds to the originals and on-photo mappings found through Zuoyebang.

Why the bank is kept, measured 11-24 on the photos of 11-17..24: of about 185 printed pages only 2-3
came back in a later question (1 from another student), so it saves few searches. What it holds that
nothing else does is the standing of an answer: a verified answer outranks a matched version's key,
which outranks a red-pen correction, a student's claim and a model's opinion (LEVELS). A new checked
paper is a data entry, not a new function (AGENTS.md 4.5c).
"""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
import threading
import time

LEVELS = ('verified', 'original_key', 'red_pen', 'student', 'model')
LEVEL_NOTES = {
    'verified': '已核实：对照原卷逐题核定',
    'original_key': '匹配版本的原题答案',
    'red_pen': '老师红笔订正，待核实',
    'student': '学生自述，待核实',
    'model': '模型意见',
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL, kind TEXT, title TEXT,
  candidate TEXT NOT NULL, analysis TEXT, source TEXT NOT NULL, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS items(
  paper_id INTEGER NOT NULL, number TEXT NOT NULL, level TEXT NOT NULL, answer TEXT NOT NULL,
  explanation TEXT, source TEXT, updated_at REAL, PRIMARY KEY(paper_id, number, level));
CREATE TABLE IF NOT EXISTS photos(sha256 TEXT NOT NULL, paper_id INTEGER NOT NULL, how TEXT, at REAL,
  PRIMARY KEY(sha256, paper_id));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(body);
"""
STOP = {'which', 'what', 'their', 'there', 'these', 'those', 'would', 'could', 'should', 'about', 'after',
        'before', 'other', 'people', 'because', 'following', 'according', 'passage', 'paragraph', 'author'}
_ready, _lock = set(), threading.Lock()


def _open(settings):
    path = settings.data_dir / 'paper-bank.db'
    db = sqlite3.connect(path, timeout=10)
    if str(path) not in _ready:
        with _lock:
            if str(path) not in _ready:
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(SCHEMA)
                _seed(db)
                _ready.add(str(path))
    return closing(db)


def _upsert(db, key, candidate, *, kind='', title='', analysis='', source):
    body = candidate.get('text') or ''
    now = time.time()
    row = db.execute('SELECT id FROM papers WHERE key=?', (key,)).fetchone()
    if row:
        paper_id = row[0]
        db.execute('UPDATE papers SET candidate=?, analysis=?, kind=?, title=?, updated_at=? WHERE id=?',
                   (json.dumps(candidate, ensure_ascii=False), analysis, kind, title, now, paper_id))
        db.execute('DELETE FROM papers_fts WHERE rowid=?', (paper_id,))
    else:
        paper_id = db.execute('INSERT INTO papers(key, kind, title, candidate, analysis, source, created_at, updated_at)'
                              ' VALUES(?,?,?,?,?,?,?,?)', (key, kind, title, json.dumps(candidate, ensure_ascii=False),
                                                           analysis, source, now, now)).lastrowid
    db.execute('INSERT INTO papers_fts(rowid, body) VALUES(?, ?)', (paper_id, body))
    return paper_id


def _items(db, paper_id, answers, level, source):
    for number, (answer, explanation) in answers.items():
        db.execute('INSERT OR REPLACE INTO items(paper_id, number, level, answer, explanation, source, updated_at)'
                   ' VALUES(?,?,?,?,?,?,?)', (paper_id, str(number), level, answer, explanation, source, time.time()))


def verified_candidates(data):
    """verified_papers.json sections in Zuoyebang's candidate shape (text, passage, questions)."""
    out = []
    for name, section in data['sections'].items():
        passage = '\n'.join(data['printed'].get(name) or [])
        questions, lines = [], []
        for number, row in section['items'].items():
            options = row['options']
            labeled = ({chr(65 + i): v for i, v in enumerate(options)} if options
                       else dict(data['gap_bank']) if section['type'] == '七选五' else {})
            questions.append(dict(number=number, stem=row['stem'], options=labeled))
            lines.append(f'{number}. {row["stem"]}')
            if options:
                lines.extend(f'{k}. {v}' for k, v in labeled.items())
        if section['type'] == '七选五':
            lines.extend(f'{k}. {v}' for k, v in data['gap_bank'].items())
        text = '\n'.join([name, passage, *lines]).strip()
        candidate = dict(text=text, passage=passage, questions=questions,
                         text_sha256=sha256(text.encode('utf-8')).hexdigest())
        # A section can cover only selected questions or share a photo with another exercise.
        # Only a separately checked whole-page transcription can stand in for clean OCR.
        if section.get('full_print_pages') and passage:
            candidate['full_print_pages'] = sorted(set(section['full_print_pages']) & set(section.get('pages') or []))
        answers = {n: (r['answer'], r['explanation']) for n, r in section['items'].items()}
        out.append((name, section['type'], candidate, answers, section.get('pages') or []))
    return out


def _seed(db):
    from .config import bundle_dir
    raw = (bundle_dir() / 'verified_papers.json').read_bytes()
    digest = sha256(raw).hexdigest()
    if (db.execute("SELECT value FROM meta WHERE key='seed'").fetchone() or [''])[0] == digest:
        return
    for name, kind, candidate, answers, pages in verified_candidates(json.loads(raw)):
        paper_id = _upsert(db, 'verified:' + name, candidate, kind=kind, title=name, source='verified_papers.json')
        _items(db, paper_id, answers, 'verified', 'verified_papers.json')
        for page in pages:
            db.execute('INSERT OR IGNORE INTO photos(sha256, paper_id, how, at) VALUES(?,?,?,?)',
                       (page, paper_id, 'verified_papers.json', time.time()))
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('seed', ?)", (digest,))
    db.commit()


def _query(text):
    words = sorted({w.lower() for w in re.findall(r'[A-Za-z]{6,}', text or '')} - STOP, key=lambda w: (-len(w), w))[:24]
    return ' OR '.join(f'"{w}"' for w in words)


def best_answers(db, paper_id):
    """{number: (answer, level)}: the highest standing answer per question (LEVELS order)."""
    best = {}
    for number, level, answer in db.execute('SELECT number, level, answer FROM items WHERE paper_id=?', (paper_id,)):
        if number not in best or LEVELS.index(level) < LEVELS.index(best[number][1]):
            best[number] = (answer, level)
    return best


def find(settings, text, photo_sha='', *, keywords=None, include_public=False):
    """Bank papers confirmed on this photo's text, in search.enrich's shapes (candidates, keys, analyses)."""
    from .search import confirm
    with _open(settings) as db:
        ids = [r[0] for r in db.execute('SELECT paper_id FROM photos WHERE sha256=?', (photo_sha,))] if photo_sha else []
        by_photo = list(ids)
        query = _query(text if keywords is None else keywords)
        if query:
            sql = ('SELECT papers_fts.rowid FROM papers_fts JOIN papers ON papers.id=papers_fts.rowid '
                   'WHERE papers_fts MATCH ?' + ('' if include_public else " AND papers.source<>'public_print'") +
                   ' ORDER BY rank, papers_fts.rowid LIMIT 5')
            ids += [r[0] for r in db.execute(sql, (query,)) if r[0] not in ids]
        candidates, keys, analyses, levels = [], {}, {}, {}
        for paper_id in ids:
            row = db.execute('SELECT candidate, analysis, source, kind, title FROM papers WHERE id=?', (paper_id,)).fetchone()
            if not row or (row[2] == 'public_print' and not include_public):
                continue
            hint = f'bank:{paper_id}'
            candidate = dict(json.loads(row[0]), hint_id=hint, bank_source=row[2])
            if row[2] == 'verified_papers.json':
                candidate.update(verified_kind=row[3], verified_title=row[4])
            candidates.append(candidate)
            answers = best_answers(db, paper_id)
            if answers:
                keys[hint] = '；'.join(f'{n}.{a}' for n, (a, _) in sorted(answers.items(), key=lambda x: int(x[0])
                                                                           if x[0].isdigit() else 0))
                levels[hint] = sorted({lv for _, lv in answers.values()}, key=LEVELS.index)
            if row[1]:
                analyses[hint] = row[1]
    matches, longest = confirm(text, candidates) if candidates else ([], 0)
    # The very photo a paper was confirmed or checked on (same bytes): its OCR may never pass the
    # verbatim bar (ink over the print is why some papers were checked by hand), the page is still that paper.
    for paper_id in by_photo:
        hint = f'bank:{paper_id}'
        if hint not in {m['candidate_id'] for m in matches} and any(c['hint_id'] == hint for c in candidates):
            matches.append(dict(candidate_id=hint, mapping='同一张照片此前已确认为此卷',
                                reason='照片内容哈希与库中此卷的原图一致'))
    exact = {f'bank:{paper_id}' for paper_id in by_photo}
    printed = {c['hint_id'] for c in candidates if c['bank_source'] == 'verified_papers.json' and c.get('passage')
               and photo_sha in (c.get('full_print_pages') or [])}
    for match in matches:
        if match['candidate_id'] in exact:
            match['exact_photo'] = True
            if match['candidate_id'] in printed:
                match['verified_print'] = True
    return dict(matches=matches, candidates=candidates, keys=keys, analyses=analyses, levels=levels, longest=longest)


def remember(settings, candidate, *, raw_key='', analysis='', photo_sha='', how='zyb'):
    """Keep a Zuoyebang original confirmed on a photo; its key is that version's key, not a verified answer."""
    from .search import parse_key
    key = 'zyb:' + (candidate.get('text_sha256') or sha256((candidate.get('text') or '').encode('utf-8')).hexdigest())
    clean = {k: v for k, v in candidate.items() if k not in ('hint_id', 'bank_source')}
    with _open(settings) as db:
        paper_id = _upsert(db, key, clean, analysis=analysis or '', source='zyb')
        _items(db, paper_id, {n: (a, '') for n, a in parse_key(raw_key).items()}, 'original_key', 'zyb')
        if photo_sha:
            db.execute('INSERT OR REPLACE INTO photos(sha256, paper_id, how, at) VALUES(?,?,?,?)',
                       (photo_sha, paper_id, how, time.time()))
        db.commit()
    return paper_id



def remember_public(settings, hit, *, raw, second='', photo_sha='', previously_verified=False):
    """Store a separately identified complete exercise, not a search result or answer."""
    from .keyword_search import _excerpt, _allowed, _verified_body
    body = hit.get('printed_body')
    url = hit.get('url') or ''
    if not _verified_body(body) or not _allowed(url) or not _excerpt(body, raw, second, corroborated=previously_verified):
        return None
    # Source identity includes the version, document, question and page metadata.
    provenance = {k: hit[k] for k in ('url', 'document', 'page', 'question_id', 'pdf_sha') if hit.get(k) is not None}
    digest = sha256(body.encode('utf8')).hexdigest()
    identity = sha256(json.dumps(provenance, sort_keys=True).encode('utf8')).hexdigest()
    candidate = dict(text=body, text_sha256=digest, printed_body=body, **provenance)
    with _open(settings) as db:
        paper_id = _upsert(db, 'public:'+identity+':'+digest, candidate, source='public_print')
        if photo_sha:
            db.execute('INSERT OR REPLACE INTO photos(sha256,paper_id,how,at) VALUES(?,?,?,?)',
                       (photo_sha, paper_id, '公开印刷原文逐字确认', time.time()))
        db.commit()
    return paper_id


def link_photo(settings, photo_sha, paper_id, how):
    with _open(settings) as db:
        db.execute('INSERT OR REPLACE INTO photos(sha256, paper_id, how, at) VALUES(?,?,?,?)',
                   (photo_sha, paper_id, how, time.time()))
        db.commit()


def stats(settings):
    with _open(settings) as db:
        papers = dict(db.execute('SELECT source, COUNT(*) FROM papers GROUP BY source').fetchall())
        items = dict(db.execute('SELECT level, COUNT(*) FROM items GROUP BY level').fetchall())
        photos = db.execute('SELECT COUNT(*) FROM photos').fetchone()[0]
    return dict(papers=papers, items=items, photos=photos)
