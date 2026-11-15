"""Upload explicitly selected question images directly, keeping no bank checkout."""
import argparse
import hashlib
import json
from pathlib import Path
from helpdesk.question_bank import QuestionBank, BankError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--approved-root', type=Path, required=True)
    parser.add_argument('--image', type=Path, action='append', required=True)
    parser.add_argument('--question-type', default='reading')
    args = parser.parse_args()
    images = [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()} for path in args.image]
    try:
        result = QuestionBank([args.approved_root]).upload({'question_type': args.question_type, 'attachments': images})
    except (BankError, OSError, ValueError) as error:
        parser.exit(2, str(error) + '\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
