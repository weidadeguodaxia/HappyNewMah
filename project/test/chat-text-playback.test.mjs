import test from 'node:test';
import assert from 'node:assert/strict';
import { ChatTextPlayback } from '../frontend/src/chatTextPlayback.ts';

function animation() {
  let now = 0, next = 0;
  const scheduled = new Map();
  globalThis.requestAnimationFrame = (callback) => { scheduled.set(++next, callback); return next; };
  globalThis.cancelAnimationFrame = (id) => scheduled.delete(id);
  return {
    step(ms) {
      now += ms;
      const callbacks = [...scheduled.values()];
      scheduled.clear();
      callbacks.forEach((callback) => callback(now));
    },
    get pending() { return scheduled.size; },
  };
}

test('buffers bursts, adapts speed, and finishes only after display catches up', async () => {
  const clock = animation(), frames = [];
  const player = new ChatTextPlayback((text) => frames.push(text));
  const full = '字😀'.repeat(600);
  player.update(full, true);
  let done = false;
  const drained = player.drain().then(() => { done = true; });
  clock.step(0); clock.step(200);
  assert.equal(done, false);
  assert.ok(frames[0].length <= 72 && frames[0].length > 0);
  while (clock.pending) {
    clock.step(16);
    if (frames.length > 1) assert.ok(frames.at(-1).length - frames.at(-2).length <= 72);
    assert.doesNotMatch(frames.at(-1) || '', /[\uD800-\uDBFF]$/);
  }
  await drained;
  assert.equal(player.displayed, full);
  assert.equal(done, true);
});

test('replayed prefixes and segmented finals do not erase displayed history', async () => {
  const clock = animation(), frames = [];
  const player = new ChatTextPlayback((text) => frames.push(text));
  player.seed('已经显示的文字');
  player.update('已经');
  assert.equal(player.displayed, '已经显示的文字');
  player.update('已经显示的文字，继续', true);
  const drained = player.drain();
  clock.step(0);
  while (clock.pending) clock.step(100);
  await drained;
  assert.equal(player.displayed, '已经显示的文字，继续');
  assert.ok(frames.every((frame) => frame.startsWith('已经显示的文字')));
});

test('corrected final replaces the diverging suffix and cancellation releases waiters', async () => {
  const clock = animation(), frames = [];
  const player = new ChatTextPlayback((text) => frames.push(text));
  player.seed('前缀错误');
  player.update('前缀正确', true);
  assert.equal(player.displayed, '前缀');
  const drained = player.drain();
  clock.step(0); clock.step(100);
  player.cancel();
  await drained;
  assert.equal(clock.pending, 0);
  assert.ok(frames.every((frame) => frame.startsWith('前缀')));
});
