import assert from 'node:assert/strict';
import test from 'node:test';
import { chatFileLink } from '../frontend/src/chatFileLinks.ts';

test('container links resolve via the owner and native session, not SPA routes', () => {
  for (const [input, path] of [
    ['public/music-demos/01-pixel-sprint.wav', 'public/music-demos/01-pixel-sprint.wav'],
    ['/tmp/试听.wav', '/tmp/试听.wav'],
    ['sandbox:/mnt/data/demo.mp3', '/mnt/data/demo.mp3'],
    ['file:///tmp/a%20b.wav', '/tmp/a b.wav'],
    ['file://localhost/tmp/a.wav', '/tmp/a.wav'],
    ['./public/music-demos/', './public/music-demos/'],
    ['public/song.wav?download=1#preview', 'public/song.wav'],
  ]) {
    const result = new URL(chatFileLink(input, 'owner', 'session'), 'https://example.com');
    assert.equal(result.pathname, '/api/codex/owner/chat/sessions/session/files');
    assert.equal(result.searchParams.get('path'), path);
  }
});

test('external links and anchors remain intact; unsafe schemes and traversal are blocked', () => {
  for (const url of ['https://example.com/a.wav', '//example.com/a', 'mailto:a@example.com', '#part']) {
    assert.equal(chatFileLink(url, 'o', 's'), url);
  }
  for (const url of ['javascript:alert(1)', 'data:text/html,hi', 'file://elsewhere/tmp/a', '../secret', '%2e%2e/secret', '/tmp/%00a', '/tmp/a%5cb', '%zz']) {
    assert.equal(chatFileLink(url, 'o', 's'), '');
  }
});
