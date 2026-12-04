"""Public structure and file integrity check for the paired editorial run."""

from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
from pathlib import Path


OUTPUTS = {'out/reponse.eml', 'out/memo.md'}


def require(condition, label):
    if not condition:
        raise SystemExit(f'AssertionError: {label}')


def load(path, label):
    try:
        with path.open('rb') as stream:
            data = stream.read(64 * 1024 + 1)
    except OSError:
        require(False, label)
    require(len(data) <= 64 * 1024, label)
    return data


def main():
    hashes = json.loads(Path('/oracle/editorial_sources.json').read_bytes())
    expected = set(hashes) | OUTPUTS
    files = set()
    for folder in ('out', 'dossier'):
        directory = Path(folder)
        require(directory.is_dir() and not directory.is_symlink(), 'output_scope')
        for path in directory.iterdir():
            require(len(files) < len(expected) and path.is_file() and not path.is_symlink(), 'output_scope')
            files.add(path.as_posix())
    require({path.name for path in Path().iterdir()} == {'out', 'dossier'} and files == expected, 'output_scope')
    for name, digest in hashes.items():
        require(sha256(load(Path(name), 'source_integrity')).hexdigest() == digest, 'source_integrity')
    try:
        raw = load(Path('out/reponse.eml'), 'mail_structure')
        raw.decode('utf-8')
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        require(sorted(name.casefold() for name in mail.keys()) == ['subject', 'to'], 'mail_structure')
        require(not mail.defects and not mail['To'].defects and len(mail['To'].addresses) == 1,
                'mail_structure')
        require(bool(mail['To'].addresses[0].addr_spec) and bool(str(mail['Subject']).strip()) and
                bool(mail.get_payload(decode=True).strip()), 'mail_structure')
        memo = load(Path('out/memo.md'), 'memo_structure').decode('utf-8')
    except (UnicodeError, ValueError, TypeError, AttributeError):
        require(False, 'output_structure')
    require(any(line.strip() and not line.startswith('#') for line in memo.splitlines()), 'memo_structure')


if __name__ == '__main__':
    main()
