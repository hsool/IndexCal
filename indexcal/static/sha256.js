(() => {
  'use strict';

  const INITIAL = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const ROUND = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
    0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
    0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
    0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
    0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
    0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
    0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
    0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
    0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);
  // FIPS 180-4 / RFC 6234 SHA-256 public conformance vectors.
  const VECTORS = Object.freeze([
    Object.freeze({
      message: '',
      digest: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    }),
    Object.freeze({
      message: 'abc',
      digest: 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    }),
    Object.freeze({
      message: 'abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq',
      digest: '248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1',
    }),
  ]);
  const encoder = new TextEncoder();

  function rotateRight(value, amount) {
    return (value >>> amount) | (value << (32 - amount));
  }

  function bytes(value) {
    if (value instanceof Uint8Array) return value;
    if (value instanceof ArrayBuffer) return new Uint8Array(value);
    if (ArrayBuffer.isView(value)) {
      return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
    }
    throw new TypeError('SHA-256 input must be bytes');
  }

  function hex(value) {
    return [...value]
      .map(part => part.toString(16).padStart(2, '0'))
      .join('');
  }

  function digestFallback(input) {
    const source = bytes(input);
    const paddedLength = Math.ceil((source.length + 9) / 64) * 64;
    const padded = new Uint8Array(paddedLength);
    padded.set(source);
    padded[source.length] = 0x80;
    const view = new DataView(padded.buffer);
    const bitLength = source.length * 8;
    view.setUint32(paddedLength - 8, Math.floor(bitLength / 0x100000000));
    view.setUint32(paddedLength - 4, bitLength >>> 0);

    const hash = new Uint32Array(INITIAL);
    const words = new Uint32Array(64);
    for (let offset = 0; offset < paddedLength; offset += 64) {
      for (let index = 0; index < 16; index += 1) {
        words[index] = view.getUint32(offset + index * 4);
      }
      for (let index = 16; index < 64; index += 1) {
        const prior15 = words[index - 15];
        const prior2 = words[index - 2];
        const sigma0 = rotateRight(prior15, 7) ^ rotateRight(prior15, 18) ^ (prior15 >>> 3);
        const sigma1 = rotateRight(prior2, 17) ^ rotateRight(prior2, 19) ^ (prior2 >>> 10);
        words[index] = (words[index - 16] + sigma0 + words[index - 7] + sigma1) >>> 0;
      }

      let [a, b, c, d, e, f, g, h] = hash;
      for (let index = 0; index < 64; index += 1) {
        const sum1 = rotateRight(e, 6) ^ rotateRight(e, 11) ^ rotateRight(e, 25);
        const choice = (e & f) ^ (~e & g);
        const temporary1 = (h + sum1 + choice + ROUND[index] + words[index]) >>> 0;
        const sum0 = rotateRight(a, 2) ^ rotateRight(a, 13) ^ rotateRight(a, 22);
        const majority = (a & b) ^ (a & c) ^ (b & c);
        const temporary2 = (sum0 + majority) >>> 0;
        h = g;
        g = f;
        f = e;
        e = (d + temporary1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (temporary1 + temporary2) >>> 0;
      }
      hash[0] = (hash[0] + a) >>> 0;
      hash[1] = (hash[1] + b) >>> 0;
      hash[2] = (hash[2] + c) >>> 0;
      hash[3] = (hash[3] + d) >>> 0;
      hash[4] = (hash[4] + e) >>> 0;
      hash[5] = (hash[5] + f) >>> 0;
      hash[6] = (hash[6] + g) >>> 0;
      hash[7] = (hash[7] + h) >>> 0;
    }

    const result = new Uint8Array(32);
    const resultView = new DataView(result.buffer);
    hash.forEach((value, index) => resultView.setUint32(index * 4, value));
    return hex(result);
  }

  function selfTest() {
    return VECTORS.every(vector => digestFallback(encoder.encode(vector.message)) === vector.digest);
  }

  async function verifyNative() {
    if (!globalThis.crypto?.subtle) return null;
    for (const vector of VECTORS) {
      const input = encoder.encode(vector.message);
      const native = hex(new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', input)));
      if (native !== vector.digest || native !== digestFallback(input)) return false;
    }
    return true;
  }

  async function compareNative(value) {
    if (!globalThis.crypto?.subtle) return null;
    const input = value instanceof Blob ? new Uint8Array(await value.arrayBuffer()) : bytes(value);
    const native = hex(new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', input)));
    return native === digestFallback(input);
  }

  async function digest(value) {
    const input = value instanceof Blob ? new Uint8Array(await value.arrayBuffer()) : bytes(value);
    if (globalThis.crypto?.subtle) {
      try {
        return hex(new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', input)));
      } catch {
        // WebCrypto may be exposed but reject digest outside a secure origin.
      }
    }
    return digestFallback(input);
  }

  if (!selfTest()) throw new Error('IndexCal SHA-256 self-test failed');
  globalThis.IndexCalSHA256 = Object.freeze({
    digest,
    digestFallback,
    selfTest,
    verifyNative,
    compareNative,
    vectors: VECTORS,
  });
})();
