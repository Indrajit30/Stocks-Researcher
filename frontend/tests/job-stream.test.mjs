import test from 'node:test';
import assert from 'node:assert/strict';
import { parseFrames, acceptSequence } from '../src/lib/job-stream.ts';

test('partial frames, multiline data, CRLF and heartbeat preserve reconnect cursor', () => {
  const initial = parseFrames(': heartbeat\r\n\r\nid: 12\r\nevent: stage\r\ndata: {"seq":12}\r\n\r\nid: 13\ndata: par');
  assert.deepEqual(initial.events, [{ id: '12', event: 'stage', data: '{"seq":12}' }]);
  const final = parseFrames(initial.rest + 'tial\ndata: next\n\n');
  assert.equal(final.events[0].data, 'partial\nnext');
  assert.equal(final.events[0].id, '13');
  assert.equal(final.rest, '');
});
test('duplicate and out-of-order events never replace newer progress', () => {
  assert.equal(acceptSequence(12, 12), false);
  assert.equal(acceptSequence(12, 11), false);
  assert.equal(acceptSequence(12, NaN), false);
  assert.equal(acceptSequence(12, 13), true);
});
test('event JSON with escaped source newlines stays one data record', () => {
  const payload = { text: 'Source excerpt\nsecond line', seq: 1 };
  const parsed = parseFrames(`id: 1\nevent: section\ndata: ${JSON.stringify(payload)}\n\n`);
  assert.deepEqual(JSON.parse(parsed.events[0].data), payload);
});
