"""WeCom window-message delivery primitives for the existing durable Outbox.

The small operator probe uses Workflow's existing OPERATOR_AUTHORIZED PROGRESS
contract. It never qualifies as a student reply, answer, or performance unit.
"""
from hashlib import sha256
import json
from pathlib import Path
import time

from .delivery import PreflightFailure, NotSubmitted
from .mcp_test_delivery import pixel_hash
from .storage import now
from .wecom_background import capture, DirectedWindow, LocalOCR


class WindowConversation:
    def __init__(self, root, recipe, *, guard=lambda: None, ocr=None):
        self.root, self.recipe, self.guard = Path(root).resolve(), recipe, guard
        self.ocr = ocr or LocalOCR()

    def observe(self):
        from PIL import Image, ImageOps
        from .wecom_visible import incoming_bubbles
        self.guard()
        record = capture(self.root, self.recipe['window']['handle'])
        if record['window'] != self.recipe['window']:
            raise PreflightFailure('WECOM_BOUND_WINDOW_CHANGED')
        with Image.open(record['path']) as image:
            for field in ('header', 'account'):
                if pixel_hash(image, self.recipe[field + '_box']) != self.recipe[field + '_hash']:
                    raise PreflightFailure('WECOM_BOUND_' + field.upper() + '_CHANGED')
            view = self.recipe['outgoing_viewport']; width = image.width
            boxes = incoming_bubbles(ImageOps.mirror(image), dict(
                viewport=[width-view[2], view[1], width-view[0], view[3]],
                incoming_left=width-self.recipe['outgoing_right'],
                bubble_color=self.recipe['outgoing_color']))
            boxes = sorted(([width-b[2], b[1], width-b[0], b[3]] for b in boxes), key=lambda b: b[1])
            record['boxes'] = boxes
            record['outgoing'] = [sha256(json.dumps([b[2]-b[0], b[3]-b[1]]).encode() +
                                 image.crop(b).convert('RGB').tobytes()).hexdigest() for b in boxes]
            crop = Path(record['path']).with_suffix('.editor.png')
            image.crop(self.recipe['editor_box']).save(crop)
        words = self.ocr.read(crop)
        record['editor_text'] = '\n'.join(line['text'] for line in words)
        record['editor_confidence'] = min((line['confidence'] for line in words), default=1.)
        return record

    def read_bubble(self, record, index=-1):
        from PIL import Image
        path = Path(record['path']).with_suffix('.bubble.png')
        with Image.open(record['path']) as image:
            image.crop(record['boxes'][index]).save(path)
        words = self.ocr.read(path)
        return '\n'.join(line['text'] for line in words), min((line['confidence'] for line in words), default=0.)

    @staticmethod
    def appended(before, after):
        old, new = before['outgoing'], after['outgoing']
        if new[:-1] == old and len(new) == len(old) + 1:
            return True
        # A single automatic viewport scroll may remove old top bubbles. Keep
        # a nonempty unique unchanged suffix as an independent continuity anchor.
        anchor = new[:-1]
        return bool(anchor and len(anchor) < len(old) and old[-len(anchor):] == anchor
                    and sum(old[i:i+len(anchor)] == anchor for i in range(len(old)-len(anchor)+1)) == 1)


class OperatorWindowProbe:
    simulated = False
    test_only = True
    def __init__(self, root, store, recipe, outbox_id):
        self.root, self.store, self.recipe = Path(root).resolve(), store, recipe
        self.outbox_id = outbox_id
        self.lock_path = str(self.root / 'data/windows-interactive-desktop.lock')
        self.path = self.root / 'data/private/wecom-background' / ('probe-' + outbox_id + '.json')
        self.conversation = WindowConversation(root, recipe, guard=self._guard)

    def _guard(self):
        row = self.store.one('SELECT * FROM outbox WHERE id=?', (self.outbox_id,))
        binding = self.store.one('SELECT * FROM bindings WHERE id=?', (row['binding_id'],)) if row else None
        if (not row or row['purpose'] != 'PROGRESS' or row['review_status'] != 'OPERATOR_AUTHORIZED'
                or row['simulated'] != 0 or row['answer_id'] or row['turn_id']
                or row['state'] not in ('PENDING', 'SENDING', 'SEND_UNKNOWN', 'SENT_UI_CONFIRMED')
                or not binding or not binding['verified']
                or (binding['group_key'], binding['student_key']) != ('OPERATOR_TEST_ONLY', self.recipe['target_key'])
                or self.recipe.get('authorized_test') is not True):
            raise PreflightFailure('AUTHORIZED_OPERATOR_PROBE_REQUIRED')

    def preflight(self, message):
        self._guard()
        if message.outbox_id != self.outbox_id or self.path.exists():
            raise PreflightFailure('EXISTING_PROBE_REQUIRES_READ_ONLY_RECONCILIATION')
        frame = self.conversation.observe()
        if frame['editor_text'] != message.body or frame['editor_confidence'] < .98:
            raise PreflightFailure('PROBE_DRAFT_READBACK_MISMATCH')

    def send(self, message):
        self._guard()
        before = self.conversation.observe()
        if before['editor_text'] != message.body or before['editor_confidence'] < .98:
            raise NotSubmitted('DRAFT_VERIFICATION_FAILED')
        record = dict(outbox_id=message.outbox_id, body_hash=message.body_hash, before=before,
                      state='SUBMISSION_INTENT', recipe=self.recipe, intent_at=now())
        # Persist exclusive intent before dispatch. Never replay this gesture.
        with self.path.open('x', encoding='utf-8') as file: json.dump(record, file, ensure_ascii=False)
        DirectedWindow(self.root, before, guard=self._guard).click(self.recipe['send_point'])
        return self.reconcile(message)

    def reconcile(self, message):
        try:
            self._guard()
            record = json.loads(self.path.read_text(encoding='utf-8'))
            if record['outbox_id'] != message.outbox_id or record['body_hash'] != message.body_hash:
                raise ValueError('PROBE_ATTEMPT_CHANGED')
            after = self.conversation.observe()
            text, confidence = self.conversation.read_bubble(after)
            confirmed = bool(not after['editor_text'] and self.conversation.appended(record['before'], after)
                             and text == message.body and confidence >= .98)
            evidence = dict(confirmed=confirmed, simulated=False, body_hash=message.body_hash,
                            outbox_id=message.outbox_id, transport='WECOM_WINDOW_MESSAGES',
                            evidence=str(self.path), source_student_delivered=False,
                            formal_statistics_eligible=False, server_receipt=False,
                            verification='new outgoing bubble + exact local OCR text + empty composer',
                            text_confidence=confidence)
            if confirmed: evidence['confirmed_at'] = now()
            record.update(state='UI_CONFIRMED' if confirmed else 'SEND_UNKNOWN', after=after, receipt=evidence)
            self.path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
            return evidence
        except Exception:
            return dict(confirmed=False, simulated=False, reason='PROBE_READBACK_UNCONFIRMED',
                        source_student_delivered=False, formal_statistics_eligible=False)
