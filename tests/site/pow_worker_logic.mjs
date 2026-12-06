// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import assert from 'node:assert/strict';
import { createHash, webcrypto } from 'node:crypto';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(process.argv[2], 'utf8');
const vectors = JSON.parse(readFileSync(new URL('../../worker/test/fixtures/pow-encoding.json', import.meta.url), 'utf8'));
for (const forbidden of ['localStorage', 'sessionStorage', 'document.cookie', 'fetch', 'XMLHttpRequest', 'importScripts', 'navigator']) {
  assert(!source.includes(forbidden), forbidden);
}
// Reimplementation of worker/src/pow.ts proofEncoding: TypeScript cannot be
// imported directly without a build. The fixed digest anchors the protocol.
function encoding(token, solution) {
  return Buffer.concat(['reach-around-beacon-pow-v1', token, solution].flatMap(s => {
    const bytes = Buffer.from(s, 'utf8');
    const length = Buffer.alloc(4);
    length.writeUInt32BE(bytes.length);
    return [length, bytes];
  }));
}
const hash = bytes => createHash('sha256').update(bytes).digest();
for (const v of vectors) { assert.equal(encoding(v.token, v.solution).toString('hex'), v.encoded); assert.equal(hash(encoding(v.token, v.solution)).toString('hex'), v.sha256); }
assert.equal(vectors[1].token + vectors[1].solution, vectors[2].token + vectors[2].solution);
assert.notEqual(vectors[1].encoded, vectors[2].encoded);
assert.equal(hash(encoding('fixed-token', '42')).toString('hex'), 'a78eac69d6e237c23697e68334d715628a050cdc27615e34108bf4817f192831');
function leadingZeroBits(bytes) {
  let bits = 0;
  for (const byte of bytes) {
    for (let mask = 128; mask; mask >>= 1) {
      if (byte & mask) return bits;
      bits++;
    }
  }
  return bits;
}
async function run(message, options = {}) {
  const posts = [];
  const inputs = [];
  const subtle = options.noCrypto ? undefined : { digest: async (algorithm, bytes) => {
    inputs.push(Buffer.from(bytes));
    if (options.reject) throw Error('digest failure');
    return webcrypto.subtle.digest(algorithm, bytes);
  }};
  let now = 0;
  const sandbox = { TextEncoder, Uint8Array, DataView, crypto: { subtle }, Date: { now: () => options.clock ? now++ : 0 }, setTimeout, clearTimeout, postMessage: x => posts.push(x) };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  const first = sandbox.onmessage({ data: message });
  sandbox.onmessage({ data: { token: 'second' } });
  await first;
  return { posts: JSON.parse(JSON.stringify(posts)), inputs };
}
for (const v of vectors) {
  const solution = Number(v.solution);
  const result = await run({ token: v.token, deadlineMs: 1000, maxAttempts: solution + 1 });
  assert.equal(result.inputs[solution].toString('hex'), v.encoded);
  assert.equal(hash(result.inputs[solution]).toString('hex'), v.sha256);
}
const sample = await run({ token: 'fixed-token', deadlineMs: 1000, maxAttempts: 43 });
assert.deepEqual(sample.inputs[42], encoding('fixed-token', '42'));
assert.equal(hash(sample.inputs[42]).toString('hex'), 'a78eac69d6e237c23697e68334d715628a050cdc27615e34108bf4817f192831');
const solved = await run({ token: 'fixed-token', deadlineMs: 1000, maxAttempts: 1000000 });
assert.equal(solved.posts.length, 1);
assert.match(solved.posts[0].solution, /^\d{1,10}$/);
assert(leadingZeroBits(hash(encoding('fixed-token', solved.posts[0].solution))) >= 12);
assert.deepEqual((await run({ token: 'fixed-token', maxAttempts: 0 })).posts, [{ failed: true }]);
assert.deepEqual((await run({ token: 'fixed-token', deadlineMs: 1 }, { clock: true })).posts, [{ failed: true }]);
for (const token of [null, 1, '', 'a'.repeat(601), 'a\n', 'é', {}, []]) {
  assert.deepEqual((await run({ token })).posts, [{ failed: true }]);
}
assert.deepEqual((await run(null)).posts, [{ failed: true }]);
assert.deepEqual((await run({ token: 'x' }, { noCrypto: true })).posts, [{ failed: true }]);
assert.deepEqual((await run({ token: 'x' }, { reject: true })).posts, [{ failed: true }]);
