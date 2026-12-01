"""Durable per-image search intent and real response, without another database.

The original image digest is the idempotency scope across runs and restarts.
An interrupted POST is never automatically repeated. A fully saved response can
recover an intent interrupted immediately before its completion marker.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from .locking import resource_lock


def _save(path, value):
    # The cache may live behind a Windows directory junction after storage maintenance.
    # Create and publish the temporary file in the same physical directory.
    path = path.parent.resolve() / path.name
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf8') as output:
        json.dump(value, output, ensure_ascii=False, sort_keys=True)
        output.flush()
        import os
        os.fsync(output.fileno())
    temporary.replace(path)


def _validate(result, image_sha256):
    if (not isinstance(result, dict) or result.get('metadata', {}).get('imageSha256') != image_sha256
            or result['metadata'].get('protocolVersion') != '14.53.0'
            or not isinstance(result.get('decoded'), dict)
            or type(result.get('summary', {}).get('matchCount')) is not int
            or result['summary']['matchCount'] < 0):
        raise ValueError('ZYB_RESPONSE_IMAGE_OR_PROTOCOL_MISMATCH')


def forget(directory, image_sha256):
    """Set aside a finished response that turned out to be noise, so the next call searches again.

    Kept beside the journal as <key>.degraded.json for later inspection.
    """
    directory = Path(directory).resolve()
    key = sha256(('zyb:14.53.0:' + image_sha256).encode()).hexdigest()
    marker = directory/(key + '.intent.json')
    response = directory/(key + '.response.json')
    with resource_lock(directory/(key + '.lock'), timeout=5):
        if not marker.exists():
            return False
        prior = json.loads(marker.read_text(encoding='utf8'))
        if prior.get('image_sha256') != image_sha256 or prior.get('state') != 'FINISHED':
            return False
        if response.exists():
            response.replace(directory/(key + '.degraded.json'))
        marker.unlink()
        return True


def adopt_capture(directory, image, response_path, request_receipt_path):
    """Recover a prior actual CLI capture after verifying its immutable receipt.

    This never resolves an existing uncertain journal or changes the original
    capture. It only imports a FINISHED request with matching image/response
    hashes, preserving its actual original network timestamps.
    """
    receipt_path = Path(request_receipt_path).resolve(strict=True)
    response_path = Path(response_path).resolve(strict=True)
    receipt_bytes = receipt_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    raw = response_path.read_bytes()
    image_digest = sha256(image).hexdigest()
    if (receipt.get('state') != 'FINISHED' or receipt.get('image_sha256') != image_digest
            or receipt.get('response_sha256') != sha256(raw).hexdigest()
            or receipt.get('server') != 'http://127.0.0.1:8080/v1/search'
            or not receipt.get('started_at') or not receipt.get('finished_at')):
        raise ValueError('ZYB_FINISHED_CAPTURE_RECEIPT_REQUIRED')
    result = json.loads(raw)
    _validate(result, image_digest)
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    key = sha256(('zyb:14.53.0:' + image_digest).encode()).hexdigest()
    marker = directory/(key + '.intent.json')
    response = directory/(key + '.response.json')
    with resource_lock(directory/(key + '.lock'), timeout=.1):
        if marker.exists():
            existing = json.loads(marker.read_text(encoding='utf8'))
            if (existing.get('state') != 'FINISHED' or existing.get('image_sha256') != image_digest
                    or not response.exists() or sha256(response.read_bytes()).hexdigest() != existing.get('response_sha256')):
                raise ValueError('ZYB_EXISTING_REQUEST_CANNOT_BE_REPLACED')
            return
        _save(response, result)
        _save(marker, dict(state='FINISHED', protocol='14.53.0', image_sha256=image_digest,
            started_at=receipt['started_at'], finished_at=receipt['finished_at'],
            response_sha256=sha256(response.read_bytes()).hexdigest(),
            imported_from=str(response_path), imported_request_receipt=str(receipt_path),
            imported_request_receipt_sha256=sha256(receipt_bytes).hexdigest(),
            imported_at=datetime.now(timezone.utc).isoformat(), import_performed_network_request=False))


def call_once(directory, image, request, *, cached_only=False):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    image_digest = sha256(image).hexdigest()
    key = sha256(('zyb:14.53.0:' + image_digest).encode()).hexdigest()
    marker = directory/(key + '.intent.json')
    response = directory/(key + '.response.json')
    reused = False
    with resource_lock(directory/(key + '.lock'), timeout=.1):
        prior = json.loads(marker.read_text(encoding='utf8')) if marker.exists() else None
        if prior and (prior.get('image_sha256') != image_digest or prior.get('protocol') != '14.53.0'):
            raise ValueError('ZYB_SEARCH_JOURNAL_CHANGED')
        if prior and response.exists():
            raw = response.read_bytes()
            digest = sha256(raw).hexdigest()
            if len(raw) > 6*1024*1024 or prior.get('response_sha256', digest) != digest:
                raise ValueError('ZYB_SAVED_RESPONSE_CHANGED')
            result = json.loads(raw)
            _validate(result, image_digest)
            if prior['state'] != 'FINISHED':
                prior.update(state='FINISHED', response_sha256=digest,
                             recovered_saved_response_at=datetime.now(timezone.utc).isoformat())
                _save(marker, prior)
            reused = True
        else:
            if cached_only:
                raise ValueError('ZYB_RESULT_NOT_CACHED')
            # A search is a read-only lookup: repeating it costs one more request
            # and nothing else. Retry a failed one up to three times about a
            # minute apart, then once an hour; never give up on an image forever.
            attempts = int((prior or {}).get('attempts') or (1 if prior else 0))
            if prior:
                try:
                    last = datetime.fromisoformat(prior.get('started_at')).timestamp()
                except (TypeError, ValueError):
                    last = 0
                wait = 60 if attempts < 3 else 3600
                if datetime.now(timezone.utc).timestamp() - last < wait:
                    raise ValueError('ZYB_RETRY_WAIT')
            prior = dict(state='INTENT', protocol='14.53.0', image_sha256=image_digest, attempts=attempts + 1,
                         started_at=datetime.now(timezone.utc).isoformat())
            _save(marker, prior)
            try:
                result = request(image)
                _validate(result, image_digest)
                _save(response, result)
                prior.update(state='FINISHED', response_sha256=sha256(response.read_bytes()).hexdigest(),
                             finished_at=datetime.now(timezone.utc).isoformat())
                _save(marker, prior)
            except BaseException as error:
                prior.update(state='UNKNOWN', error_type=type(error).__name__)
                _save(marker, prior)
                raise
    return result, dict(journal=str(marker), response_sha256=prior['response_sha256'],
                        reused=reused, state=prior['state'])
