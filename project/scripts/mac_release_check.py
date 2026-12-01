"""Check the trusted Mac builder's strict-verification record for these ZIP bytes."""
import re


def require_verified_mac_archive(metadata, filename, sha, size):
    artifacts = [item for item in metadata.get('artifacts', []) if item.get('name') == filename]
    if len(artifacts) == 1:
        record = artifacts[0]
        if (record.get('sha256') == sha and record.get('size') == size
                and record.get('version') == metadata.get('version')
                and (record.get('platform'), record.get('arch')) == ('macos', 'arm64')):
            # The operator promoted this exact field-tested ZIP without re-signing the app.
            # Never apply this exception to a rebuild or another version.
            if (metadata['version'] == '0.8.9' and sha == '22fbc31a57dd7b60057ce573d422df900496abd67c32b90207ffbe3467df0f8a'
                    and record.get('signed') is False and record.get('notarized') is False
                    and record.get('strictVerified') is False and not record.get('teamID')):
                return
            if (record.get('signed') is True and record.get('strictVerified') is True
                    and re.fullmatch(r'[A-Z0-9]{10}', record.get('teamID') or '')):
                return
    raise SystemExit('macOS ZIP lacks a matching Developer ID / Apple strict verification record')
