"""Read-only recovery of an ACK whose original submission is still uncertain.

The original submission journal is never rewritten. A fresh checked conversation,
an actual unique own-message bubble, and its native history timestamp must all
agree with the original bounded submission interval. This adapter has no send,
input, clipboard, navigation or retry method.
"""
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from .storage import now
from .wecom_window_delivery import WindowConversation


def timestamp_in_attempt(label, submitted_at, finished_at, ui_timezone):
    """The year is bounded by the original attempt, never the capture clock."""
    from .message_sources import business_zone
    normalized = re.sub(r'\s+', '', label).replace('：', ':')
    match = re.fullmatch(r'(\d{1,2})/(\d{1,2})(\d{2}):(\d{2}):(\d{2})', normalized)
    if not match:
        raise ValueError('NATIVE_HISTORY_SECOND_PRECISION_REQUIRED')
    start, end = datetime.fromisoformat(submitted_at), datetime.fromisoformat(finished_at)
    if start.utcoffset() is None or end.utcoffset() is None or not 0 <= (end-start).total_seconds() <= 10:
        raise ValueError('ORIGINAL_BOUNDED_SUBMISSION_INTERVAL_REQUIRED')
    zone = business_zone(ui_timezone)
    # A second-precision UI timestamp denotes [second, second+1). No fabricated
    # millisecond or capture time is used as the actual historical send time.
    candidates = []
    for year in {start.astimezone(zone).year, end.astimezone(zone).year}:
        try:
            value = datetime(year, *(int(v) for v in match.groups()), tzinfo=zone)
        except ValueError:
            continue
        if value <= end and value + timedelta(seconds=1) > start:
            candidates.append(value)
    if len(candidates) != 1:
        raise ValueError('HISTORY_TIME_OUTSIDE_ORIGINAL_SUBMISSION')
    return candidates[0].isoformat()


class HistoryAckReceipt:
    simulated = False

    def __init__(self, root, store, recipe, *, ocr=None):
        self.root = Path(root).resolve()
        self.store = store
        self.recipe = recipe
        self.lock_path = str(self.root / 'data/windows-interactive-desktop.lock')
        self.conversation = WindowConversation(self.root, recipe, ocr=ocr)

    def reconcile(self, message):
        from PIL import Image
        from .wecom_tools import classify_names
        row = self.store.one('SELECT * FROM outbox WHERE id=?', (message.outbox_id,))
        if (not row or row['state'] not in ('SEND_UNKNOWN', 'SENDING') or row['purpose'] != 'ACK'
                or row['simulated'] != 0 or row['body'] != '收到'
                or message.body_hash != sha256(row['body'].encode()).hexdigest()
                or self.recipe.get('unknown_outbox_id') != message.outbox_id
                or classify_names(self.recipe['target_name'], 'identity-check')['group_key'] != message.group_key):
            raise ValueError('ORIGINAL_UNCERTAIN_ACK_ONLY')
        journal_path = Path(self.recipe['original_submission_journal']).resolve(strict=True)
        if not journal_path.is_relative_to(self.root / 'data/private/native-group-ack'):
            raise ValueError('ORIGINAL_NATIVE_ACK_JOURNAL_REQUIRED')
        journal_bytes = journal_path.read_bytes()
        journal = json.loads(journal_bytes)
        if (journal.get('state') != 'SUBMISSION_UNCONFIRMED'
                or any(journal.get(k) != getattr(message, k) for k in
                       ('outbox_id', 'binding_id', 'group_key', 'student_key', 'body_hash'))
                or journal['before']['outgoing'] != []):
            raise ValueError('ORIGINAL_ACK_ATTEMPT_DOES_NOT_MATCH')
        before = Path(journal['before']['path']).resolve(strict=True)
        if (not before.is_relative_to(self.root / 'data/private/wecom-native')
                or sha256(before.read_bytes()).hexdigest() != journal['before']['sha256']):
            raise ValueError('ORIGINAL_BEFORE_FRAME_CHANGED')
        starts = self.store.all("SELECT created_at FROM audit WHERE outbox_id=? AND event='SEND_STARTED'",
                                (message.outbox_id,))
        checks = self.store.all('SELECT created_at FROM delivery_checks WHERE outbox_id=? ORDER BY rowid',
                                (message.outbox_id,))
        if len(starts) != 1 or not checks:
            raise ValueError('ONE_ORIGINAL_SEND_ATTEMPT_REQUIRED')
        submitted = journal['submission_started_at']
        if not 0 <= (datetime.fromisoformat(submitted)-datetime.fromisoformat(starts[0][0])).total_seconds() <= 10:
            raise ValueError('ORIGINAL_SEND_INTENT_CHANGED')
        frame = self.conversation.observe()
        # Read every outgoing bubble. A same-text duplicate is ambiguous even
        # when one occurrence's history timestamp appears to fit the attempt.
        outgoing = [self.conversation.read_bubble(frame, index) for index in range(len(frame['boxes']))]
        matching = [i for i, (text, confidence) in enumerate(outgoing) if text == row['body'] and confidence >= .99]
        if len(matching) != 1:
            raise ValueError('UNIQUE_ACTUAL_OWN_ACK_BUBBLE_REQUIRED')
        header_box = self.recipe['history_header_box']
        body_box = self.recipe['history_body_box']
        author_box = self.recipe['history_author_box']
        time_box = self.recipe['history_time_box']
        if (not header_box[0] <= author_box[0] < author_box[2] <= time_box[0] < time_box[2] <= header_box[2]
                or author_box[1] != time_box[1] or author_box[3] != time_box[3]
                or not header_box[1] <= author_box[1] < author_box[3] <= header_box[3]
                or not body_box[1] >= header_box[3]):
            raise ValueError('AUTHOR_TIME_AND_BODY_MUST_BE_ADJACENT_HISTORY_FIELDS')
        with Image.open(frame['path']) as image:
            for box in (header_box, body_box, author_box, time_box):
                if (not isinstance(box, list) or len(box) != 4 or any(type(v) is not int for v in box)
                        or not 0 <= box[0] < box[2] <= image.width or not 0 <= box[1] < box[3] <= image.height):
                    raise ValueError('REVIEWED_HISTORY_REGIONS_REQUIRED')
            header_path = Path(frame['path']).with_suffix('.history-header.png')
            body_path = Path(frame['path']).with_suffix('.history-body.png')
            author_path = Path(frame['path']).with_suffix('.history-author.png')
            time_path = Path(frame['path']).with_suffix('.history-time.png')
            # Small native metadata uses 13px glyphs. Enlarge only this evidence
            # crop for OCR; preserve and hash the unchanged actual frame.
            for box, target in ((header_box, header_path), (body_box, body_path),
                                (author_box, author_path), (time_box, time_path)):
                image.crop(box).resize(((box[2]-box[0])*4, (box[3]-box[1])*4)).save(target)
        headers = self.conversation.ocr.read(header_path)
        bodies = self.conversation.ocr.read(body_path)
        authors = self.conversation.ocr.read(author_path)
        times = self.conversation.ocr.read(time_path)
        if (len(authors) != 1 or len(times) != 1
                or min(authors[0]['confidence'], times[0]['confidence']) < .99):
            raise ValueError('ONE_ACTUAL_HISTORY_AUTHOR_AND_TIME_REQUIRED')
        author = re.sub(r'\s+', '', authors[0]['text']).rstrip('(')
        if (author != self.recipe['history_author_prefix'] or len(bodies) != 1
                or bodies[0]['text'] != row['body'] or bodies[0]['confidence'] < .99):
            raise ValueError('HISTORY_AUTHOR_BODY_OR_TIME_MISMATCH')
        actual_time = timestamp_in_attempt(times[0]['text'], submitted, checks[0][0], self.recipe['ui_timezone'])
        if journal_path.read_bytes() != journal_bytes:
            raise ValueError('ORIGINAL_ACK_JOURNAL_CHANGED_DURING_READBACK')
        evidence = dict(confirmed=True, simulated=False, body_hash=message.body_hash,
            outbox_id=message.outbox_id, binding_id=message.binding_id, group_key=message.group_key,
            student_key=message.student_key, confirmed_at=actual_time, observed_at=now(),
            verification_method='NATIVE_HISTORY_AND_UNIQUE_OWN_BUBBLE',
            server_receipt=False, send_performed=False, input_performed=False,
            original_journal=str(journal_path), original_journal_sha256=sha256(journal_bytes).hexdigest(),
            original_before_frame_sha256=journal['before']['sha256'],
            current_frame=frame, history_header=headers, history_body=bodies[0],
            history_author=authors[0], history_time=times[0],
            outgoing_bubble_index=matching[0], recipe_sha256=sha256(json.dumps(self.recipe, sort_keys=True).encode()).hexdigest())
        path = Path(frame['path']).with_suffix('.ack-history-receipt.json')
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf8')
        evidence['evidence_path'] = str(path)
        return evidence
