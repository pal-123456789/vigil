/* chain.js — the `vigil-canon/2` profile and the trace hash chain, in JavaScript.
 *
 * This is a reimplementation of two Python modules that the whole audit trail rests on:
 *   src/vigil/util/canon.py     canonical JSON
 *   src/vigil/trace/writer.py   hash = sha256_hex(prev_ascii + canon(body)); verify_file()
 *   src/vigil/events.py         body_of() / link() / GENESIS
 *
 * It is loaded as a classic script by the page, and required as CommonJS by
 * site/verify_chain.mjs, so the browser and the verifier run exactly the same code.
 *
 * The three things a naive reimplementation gets wrong, and which are handled here:
 *
 *   1. Python writes 0.0 where it means a float and 0 where it means an int, and canon()
 *      keeps them distinct. `JSON.parse` collapses both to the number 0, which silently
 *      changes a hash. So this file has its own JSON parser that remembers, per token,
 *      whether it was a float.
 *   2. Python's repr() of a float and JavaScript's Number#toString disagree about when to
 *      use exponent notation, and Python appends `.0` to an integral float. canon() hashes
 *      the bytes, so the digits must match character for character.
 *   3. Python scrubs lone surrogates to U+FFFD and emits raw non-ASCII (ensure_ascii=False).
 *      JavaScript strings are UTF-16 and can hold a lone surrogate; canon() must not.
 */
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.VigilChain = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  /* ------------------------------------------------------------------ *
   * number-preserving JSON parser
   * ------------------------------------------------------------------ */

  /** A float token. `0.0` must stay a float; Python hashes `0.0`, not `0`. */
  function Flt(value) {
    this.value = value;
  }

  var ESCAPES = { '"': '"', '\\': '\\', '/': '/', b: '\b', f: '\f', n: '\n', r: '\r', t: '\t' };

  function JsonError(message, pos) {
    var err = new Error(message + ' (at offset ' + pos + ')');
    err.name = 'JsonError';
    return err;
  }

  function parseJson(text) {
    var i = 0;
    var n = text.length;

    function ws() {
      while (i < n) {
        var c = text.charCodeAt(i);
        if (c === 32 || c === 9 || c === 10 || c === 13) i++;
        else break;
      }
    }

    function fail(msg) {
      throw JsonError(msg, i);
    }

    function parseString() {
      // assumes text[i] === '"'
      i++;
      var out = '';
      var start = i;
      while (true) {
        if (i >= n) fail('unterminated string');
        var c = text.charCodeAt(i);
        if (c === 34) {
          out += text.slice(start, i);
          i++;
          return out;
        }
        if (c === 92) {
          out += text.slice(start, i);
          i++;
          var e = text[i];
          if (Object.prototype.hasOwnProperty.call(ESCAPES, e)) {
            out += ESCAPES[e];
            i++;
          } else if (e === 'u') {
            var hex = text.slice(i + 1, i + 5);
            if (!/^[0-9a-fA-F]{4}$/.test(hex)) fail('bad \\u escape');
            out += String.fromCharCode(parseInt(hex, 16));
            i += 5;
          } else {
            fail('bad escape \\' + e);
          }
          start = i;
          continue;
        }
        i++;
      }
    }

    function parseNumber() {
      var start = i;
      if (text[i] === '-') i++;
      while (i < n && text.charCodeAt(i) >= 48 && text.charCodeAt(i) <= 57) i++;
      var isFloat = false;
      if (text[i] === '.') {
        isFloat = true;
        i++;
        while (i < n && text.charCodeAt(i) >= 48 && text.charCodeAt(i) <= 57) i++;
      }
      if (text[i] === 'e' || text[i] === 'E') {
        isFloat = true;
        i++;
        if (text[i] === '+' || text[i] === '-') i++;
        while (i < n && text.charCodeAt(i) >= 48 && text.charCodeAt(i) <= 57) i++;
      }
      var raw = text.slice(start, i);
      if (!/^-?\d/.test(raw)) fail('bad number');
      if (isFloat) return new Flt(parseFloat(raw));
      var asNumber = Number(raw);
      if (Number.isSafeInteger(asNumber)) return asNumber;
      // Python ints are arbitrary precision. Match them with BigInt rather than lose digits.
      return BigInt(raw);
    }

    function parseValue() {
      ws();
      var c = text[i];
      if (c === '{') {
        i++;
        var obj = {};
        ws();
        if (text[i] === '}') {
          i++;
          return obj;
        }
        while (true) {
          ws();
          if (text[i] !== '"') fail('expected a key');
          var key = parseString();
          ws();
          if (text[i] !== ':') fail('expected :');
          i++;
          obj[key] = parseValue();
          ws();
          if (text[i] === ',') {
            i++;
            continue;
          }
          if (text[i] === '}') {
            i++;
            return obj;
          }
          fail('expected , or }');
        }
      }
      if (c === '[') {
        i++;
        var arr = [];
        ws();
        if (text[i] === ']') {
          i++;
          return arr;
        }
        while (true) {
          arr.push(parseValue());
          ws();
          if (text[i] === ',') {
            i++;
            continue;
          }
          if (text[i] === ']') {
            i++;
            return arr;
          }
          fail('expected , or ]');
        }
      }
      if (c === '"') return parseString();
      if (c === 't') {
        if (text.slice(i, i + 4) !== 'true') fail('bad literal');
        i += 4;
        return true;
      }
      if (c === 'f') {
        if (text.slice(i, i + 5) !== 'false') fail('bad literal');
        i += 5;
        return false;
      }
      if (c === 'n') {
        if (text.slice(i, i + 4) !== 'null') fail('bad literal');
        i += 4;
        return null;
      }
      return parseNumber();
    }

    var value = parseValue();
    ws();
    if (i !== n) fail('trailing data');
    return value;
  }

  /* ------------------------------------------------------------------ *
   * Python-compatible float formatting
   * ------------------------------------------------------------------ */

  function zeros(count) {
    var s = '';
    for (var k = 0; k < count; k++) s += '0';
    return s;
  }

  function pad2(value) {
    return value < 10 ? '0' + value : String(value);
  }

  /**
   * The string CPython's repr() gives for a float, which is what json.dumps writes.
   *
   * CPython uses shortest-round-trip digits, then chooses between fixed and exponent
   * notation with the rule `decpt <= -4 || decpt > 16`, and always writes a `.0` on an
   * integral value in fixed notation. JavaScript's own toString switches to exponent
   * notation at 1e21 and 1e-7 and never writes `.0`, so this cannot be delegated to it.
   */
  function formatFloat(value) {
    if (typeof value !== 'number' || !isFinite(value)) {
      throw new CanonError('non-finite float cannot be canonicalised: ' + String(value));
    }
    if (value === 0) return '0.0'; // collapses -0.0, per canon.py::_round_float

    var negative = value < 0;
    var abs = Math.abs(value);
    var m = /^(\d)(?:\.(\d+))?e([+-]\d+)$/.exec(abs.toExponential());
    if (!m) throw new CanonError('cannot format float: ' + String(value));
    var lead = m[1];
    var rest = m[2] || '';
    var digits = lead + rest;
    var exp = parseInt(m[3], 10);
    var decpt = exp + 1; // value === 0.digits * 10 ** decpt

    var out;
    if (decpt <= -4 || decpt > 16) {
      out = lead + (rest ? '.' + rest : '') + 'e' + (exp < 0 ? '-' : '+') + pad2(Math.abs(exp));
    } else if (decpt <= 0) {
      out = '0.' + zeros(-decpt) + digits;
    } else if (decpt >= digits.length) {
      out = digits + zeros(decpt - digits.length) + '.0';
    } else {
      out = digits.slice(0, decpt) + '.' + digits.slice(decpt);
    }
    return (negative ? '-' : '') + out;
  }

  /* ------------------------------------------------------------------ *
   * canonical serialisation
   * ------------------------------------------------------------------ */

  function CanonError(message) {
    this.name = 'CanonError';
    this.message = message;
    this.stack = new Error(message).stack;
  }
  CanonError.prototype = Object.create(Error.prototype);

  /** Python's `sorted()` on str, which orders by code point, not by UTF-16 code unit. */
  function codePointCompare(a, b) {
    if (a === b) return 0;
    var ia = 0;
    var ib = 0;
    while (ia < a.length && ib < b.length) {
      var ca = a.codePointAt(ia);
      var cb = b.codePointAt(ib);
      if (ca !== cb) return ca < cb ? -1 : 1;
      ia += ca > 0xffff ? 2 : 1;
      ib += cb > 0xffff ? 2 : 1;
    }
    return a.length - ia < b.length - ib ? -1 : a.length - ia > b.length - ib ? 1 : 0;
  }

  function scrub(text) {
    var needs = false;
    for (var k = 0; k < text.length; k++) {
      var c = text.charCodeAt(k);
      if (c >= 0xd800 && c <= 0xdfff) {
        // a high surrogate is only valid when a low surrogate follows it
        if (!(c <= 0xdbff && k + 1 < text.length && text.charCodeAt(k + 1) >= 0xdc00 && text.charCodeAt(k + 1) <= 0xdfff)) {
          needs = true;
          break;
        }
      }
    }
    if (!needs) return text;
    var out = '';
    for (var j = 0; j < text.length; j++) {
      var d = text.charCodeAt(j);
      if (d >= 0xd800 && d <= 0xdbff && j + 1 < text.length) {
        var low = text.charCodeAt(j + 1);
        if (low >= 0xdc00 && low <= 0xdfff) {
          out += text[j] + text[j + 1];
          j++;
          continue;
        }
      }
      out += d >= 0xd800 && d <= 0xdfff ? '\ufffd' : text[j];
    }
    return out;
  }

  /**
   * Quote a string the way `json.dumps(..., ensure_ascii=False)` does.
   * Non-ASCII is emitted raw; only `"`, `\` and the C0 controls are escaped.
   */
  function quote(text) {
    var safe = scrub(text);
    var out = '"';
    for (var k = 0; k < safe.length; k++) {
      var ch = safe[k];
      var code = safe.charCodeAt(k);
      if (ch === '"') out += '\\"';
      else if (ch === '\\') out += '\\\\';
      else if (ch === '\b') out += '\\b';
      else if (ch === '\f') out += '\\f';
      else if (ch === '\n') out += '\\n';
      else if (ch === '\r') out += '\\r';
      else if (ch === '\t') out += '\\t';
      else if (code < 0x20) out += '\\u' + ('000' + code.toString(16)).slice(-4);
      else out += ch;
    }
    return out + '"';
  }

  var FLOAT64 = new DataView(new ArrayBuffer(8));

  /** The exact value of a finite double as `mantissa * 2 ** exponent`, mantissa integral. */
  function doubleParts(value) {
    FLOAT64.setFloat64(0, value);
    var hi = FLOAT64.getUint32(0);
    var lo = FLOAT64.getUint32(4);
    var rawExp = (hi >>> 20) & 0x7ff;
    var mantissa = (BigInt(hi & 0xfffff) << 32n) | BigInt(lo);
    var exponent;
    if (rawExp === 0) {
      exponent = -1074; // subnormal
    } else {
      mantissa |= 1n << 52n;
      exponent = rawExp - 1075;
    }
    return { mantissa: mantissa, exponent: exponent };
  }

  /**
   * Python's `round(value, 6)`, which is correctly rounded on the exact binary value and
   * breaks an exact tie to even. `Number(value.toFixed(6))` is not the same function: V8
   * rounds a tie away from zero, so `0.0078125` would become `0.007813` where CPython
   * returns `0.007812`. The arithmetic below is exact, using BigInt.
   */
  function round6(value) {
    if (typeof value !== 'number' || !isFinite(value)) {
      throw new CanonError('non-finite float cannot be canonicalised: ' + String(value));
    }
    if (value === 0) return 0; // collapses -0.0
    var negative = value < 0;
    var parts = doubleParts(Math.abs(value));
    var numerator = parts.mantissa * 1000000n;
    var denominator = 1n;
    if (parts.exponent >= 0) numerator <<= BigInt(parts.exponent);
    else denominator <<= BigInt(-parts.exponent);

    var quotient = numerator / denominator;
    var remainder = numerator % denominator;
    if (remainder === 0n) return value; // already an exact multiple of 1e-6: no change, no re-rounding
    var twice = remainder * 2n;
    var rounded;
    if (twice > denominator) rounded = quotient + 1n;
    else if (twice < denominator) rounded = quotient;
    else rounded = quotient % 2n === 0n ? quotient : quotient + 1n; // half to even

    // A non-zero remainder implies |value| < 8.6e9, so `rounded` is below 2**53 and both the
    // conversion and the division below are correctly rounded exactly once.
    var out = Number(rounded) / 1e6;
    if (out === 0) return 0;
    return negative ? -out : out;
  }

  /**
   * Serialise a value to the canonical text: sorted keys, no whitespace, UTF-8 friendly.
   * This is `canon(value).decode("utf-8")` from src/vigil/util/canon.py.
   */
  function canon(value) {
    var out = write(value, 0);
    return out;
  }

  function write(value, depth) {
    if (depth > 200) throw new CanonError('canonicalisation is too deeply nested');
    if (value instanceof Flt) return formatFloat(round6(value.value));
    if (value === undefined) throw new CanonError('undefined is not canonicalisable');
    if (value === null) return 'null';
    var type = typeof value;
    if (type === 'boolean') return value ? 'true' : 'false';
    if (type === 'bigint') return value.toString();
    if (type === 'number') {
      // A bare JavaScript number is an int here: every float-like token from parseJson is
      // wrapped in Flt, because Python writes 0.0 and 0 for the same magnitude and canon()
      // must keep them apart.
      if (!Number.isInteger(value)) return formatFloat(round6(value));
      return String(value);
    }
    if (type === 'string') return quote(value);
    if (Array.isArray(value)) {
      var items = [];
      for (var k = 0; k < value.length; k++) items.push(write(value[k], depth + 1));
      return '[' + items.join(',') + ']';
    }
    if (type === 'object') {
      var keys = Object.keys(value);
      for (var j = 0; j < keys.length; j++) {
        if (typeof keys[j] !== 'string') throw new CanonError('object keys must be str');
      }
      keys.sort(codePointCompare);
      var pairs = [];
      for (var p = 0; p < keys.length; p++) {
        var item = value[keys[p]];
        if (item === undefined) throw new CanonError('undefined value for key ' + keys[p]);
        pairs.push(quote(keys[p]) + ':' + write(item, depth + 1));
      }
      return '{' + pairs.join(',') + '}';
    }
    throw new CanonError('cannot canonicalise ' + type);
  }

  /* ------------------------------------------------------------------ *
   * SHA-256
   * ------------------------------------------------------------------ */

  var K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);

  function rotr(x, n) {
    return ((x >>> n) | (x << (32 - n))) >>> 0;
  }

  function utf8Bytes(text) {
    if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(text);
    // minimal fallback for very old engines
    var bytes = [];
    for (var k = 0; k < text.length; k++) {
      var code = text.codePointAt(k);
      if (code > 0xffff) k++;
      if (code < 0x80) bytes.push(code);
      else if (code < 0x800) bytes.push(0xc0 | (code >> 6), 0x80 | (code & 63));
      else if (code < 0x10000) bytes.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 63), 0x80 | (code & 63));
      else bytes.push(0xf0 | (code >> 18), 0x80 | ((code >> 12) & 63), 0x80 | ((code >> 6) & 63), 0x80 | (code & 63));
    }
    var out = new Uint8Array(bytes.length);
    for (var j = 0; j < bytes.length; j++) out[j] = bytes[j];
    return out;
  }

  function toBytes(data) {
    if (typeof data === 'string') return utf8Bytes(data);
    if (data instanceof Uint8Array) return data;
    return new Uint8Array(data);
  }

  function toHex(bytes) {
    var hex = '';
    for (var k = 0; k < bytes.length; k++) hex += ('0' + bytes[k].toString(16)).slice(-2);
    return hex;
  }

  /**
   * SHA-256 in plain JavaScript. Used as the fallback when `crypto.subtle` is absent, and
   * by site/verify_chain.mjs as an independent cross-check of the WebCrypto result.
   */
  function sha256HexSync(data) {
    var bytes = toBytes(data);
    var length = bytes.length;
    var padded = new Uint8Array(((length + 9 + 63) >> 6) << 6);
    padded.set(bytes);
    padded[length] = 0x80;
    var view = new DataView(padded.buffer);
    view.setUint32(padded.length - 8, Math.floor(length / 536870912)); // high 32 bits of length*8
    view.setUint32(padded.length - 4, (length * 8) >>> 0);

    var h = new Uint32Array([
      0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ]);
    var w = new Uint32Array(64);
    for (var offset = 0; offset < padded.length; offset += 64) {
      var k;
      for (k = 0; k < 16; k++) w[k] = view.getUint32(offset + k * 4);
      for (k = 16; k < 64; k++) {
        var s0 = rotr(w[k - 15], 7) ^ rotr(w[k - 15], 18) ^ (w[k - 15] >>> 3);
        var s1 = rotr(w[k - 2], 17) ^ rotr(w[k - 2], 19) ^ (w[k - 2] >>> 10);
        w[k] = (w[k - 16] + s0 + w[k - 7] + s1) >>> 0;
      }
      var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
      for (k = 0; k < 64; k++) {
        var S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        var ch = (e & f) ^ (~e & g);
        var t1 = (hh + S1 + ch + K[k] + w[k]) >>> 0;
        var S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        var maj = (a & b) ^ (a & c) ^ (b & c);
        var t2 = (S0 + maj) >>> 0;
        hh = g; g = f; f = e; e = (d + t1) >>> 0;
        d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
      h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
    }
    var out = new Uint8Array(32);
    var outView = new DataView(out.buffer);
    for (var m = 0; m < 8; m++) outView.setUint32(m * 4, h[m]);
    return toHex(out);
  }

  function subtleAvailable() {
    return typeof crypto !== 'undefined' && crypto && crypto.subtle && typeof crypto.subtle.digest === 'function';
  }

  /** SHA-256 via WebCrypto when the context has it (https, localhost, file://). */
  function sha256HexAsync(data) {
    var bytes = toBytes(data);
    if (!subtleAvailable()) return Promise.resolve(sha256HexSync(bytes));
    return crypto.subtle.digest('SHA-256', bytes).then(function (buffer) {
      return toHex(new Uint8Array(buffer));
    });
  }

  /* ------------------------------------------------------------------ *
   * the chain, reimplemented from writer.py
   * ------------------------------------------------------------------ */

  var GENESIS = '847e4febfe1c429a14d7a66675ec721211b2e9487306986f7c1060f8d80766db';
  var BODY_KEYS = ['v', 'run_id', 'seq', 'ts', 'mono_ns', 'kind', 'phase', 'data'];

  function concatBytes(a, b) {
    var out = new Uint8Array(a.length + b.length);
    out.set(a, 0);
    out.set(b, a.length);
    return out;
  }

  /** body_of(event) — everything except the two chain-link fields. */
  function bodyOf(event, lineNumber) {
    var body = {};
    for (var k = 0; k < BODY_KEYS.length; k++) {
      var key = BODY_KEYS[k];
      if (!(key in event)) {
        throw new CanonError('line ' + lineNumber + ': event has no "' + key + '" field');
      }
      body[key] = event[key];
    }
    return body;
  }

  /** link(prev, body) — sha256_hex(prev.encode("ascii") + canon(body)). No separator. */
  function linkBytes(prev, body) {
    return concatBytes(utf8Bytes(prev), utf8Bytes(canon(body)));
  }

  function linkSync(prev, body) {
    return sha256HexSync(linkBytes(prev, body));
  }

  function link(prev, body) {
    return sha256HexAsync(linkBytes(prev, body));
  }

  /** Split a trace file into its lines, dropping the trailing newline exactly as Python does. */
  function splitLines(text) {
    var lines = text.split('\n');
    if (lines.length && lines[lines.length - 1] === '') lines.pop();
    return lines;
  }

  /**
   * verify_file(), line for line. Returns the same verdict keys, plus a per-line record so a
   * UI can show which link failed. The `reason` strings are the ones the CLI prints.
   */
  function verify(text, options) {
    var opts = options || {};
    var lines = splitLines(text);
    var verdict = {
      ok: false,
      n: 0,
      head_hash: GENESIS,
      first_bad_seq: null,
      reason: '',
      sealed: false,
      seal: null,
      seal_check: null,
      trace_sha256: '',
      lines: [],
    };
    var prev = GENESIS;
    var n = 0;
    var sealSeenAt = null;

    for (var i = 0; i < lines.length; i++) {
      var raw = lines[i];
      var obj;
      try {
        obj = parseJson(raw);
      } catch (err) {
        verdict.first_bad_seq = i;
        verdict.reason = 'line ' + i + ' is not valid JSON (torn or corrupted write)';
        return verdict;
      }
      var record = {
        index: i,
        seq: typeof obj.seq === 'number' ? obj.seq : i,
        kind: obj.kind,
        phase: obj.phase,
        hash: obj.hash,
        prev: obj.prev,
        body: obj,
        ok: false,
        expected: null,
        problem: null,
      };
      var expected;
      try {
        expected = linkSync(prev, bodyOf(obj, i));
      } catch (err) {
        verdict.first_bad_seq = record.seq;
        verdict.reason = 'line ' + i + ': ' + err.message;
        verdict.lines.push(record);
        return verdict;
      }
      record.expected = expected;
      if (opts.recomputeOnly) {
        record.ok = true;
        record.matches = obj.hash === expected;
        verdict.lines.push(record);
        prev = obj.hash;
        n += 1;
        continue;
      }
      if (obj.prev !== prev) {
        record.problem = 'prev does not match the previous hash';
        verdict.lines.push(record);
        verdict.first_bad_seq = record.seq;
        verdict.reason = 'line ' + i + ': prev does not match the previous hash';
        return verdict;
      }
      if (obj.hash !== expected) {
        record.problem = 'hash mismatch (content was altered)';
        verdict.lines.push(record);
        verdict.first_bad_seq = record.seq;
        verdict.reason = 'line ' + i + ': hash mismatch (content was altered)';
        return verdict;
      }
      record.ok = true;
      verdict.lines.push(record);
      prev = obj.hash;
      n += 1;
      if (obj.kind === 'seal') {
        verdict.sealed = true;
        verdict.seal = obj.data;
        sealSeenAt = i;
      }
    }

    verdict.ok = true;
    verdict.n = n;
    verdict.head_hash = prev;
    verdict.reason = '';
    verdict.trace_sha256 = sha256HexSync(utf8Bytes(text));
    verdict.seal_check = sealReport(verdict, sealSeenAt, n);
    return verdict;
  }

  /**
   * The seal's own claims, checked against the trace it sits in.
   *
   * This is deliberately separate from the chain walk, because the chain walk does not do it.
   * `verify_file()` in writer.py checks the links and records the seal; it never compares the
   * seal's recorded `head_hash` and `n_events` with the trace it is in. Measured at
   * ba45a11: an extra event appended with a correctly recomputed link makes `vigil audit
   * verify` print `OK ... events 58`, and this check is what notices.
   */
  function sealReport(verdict, sealIndex, n) {
    if (sealIndex === null || verdict.seal === null) {
      return { present: false, ok: false, notes: ['no seal event in this trace'] };
    }
    var seal = verdict.seal;
    var sealEvent = verdict.lines[sealIndex].body;
    var before = sealIndex; // events before the seal line
    var notes = [];
    var ok = true;
    if (seal.head_hash !== sealEvent.prev) {
      ok = false;
      notes.push(
        'the seal records head_hash ' + String(seal.head_hash).slice(0, 16) + '… but the event before it ' +
        'hashes to ' + String(sealEvent.prev).slice(0, 16) + '…'
      );
    }
    if (seal.n_events !== before) {
      ok = false;
      notes.push('the seal records n_events ' + seal.n_events + ' but ' + before + ' event(s) precede it');
    }
    if (sealIndex !== n - 1) {
      ok = false;
      notes.push(
        (n - 1 - sealIndex) +
          ' event(s) sit after the seal; the trace head is ' +
          String(verdict.head_hash).slice(0, 16) + '…' +
          ' and the seal recorded ' +
          String(seal.head_hash).slice(0, 16) + '…'
      );
    }
    if (seal.sig === '' || seal.key_kind === 'none') {
      notes.push(
        'the seal is unsigned (key_kind "' +
          seal.key_kind +
          '", empty sig), so there is no signature to verify -- only the recorded head and count above'
      );
    }
    return { present: true, ok: ok, notes: notes, index: sealIndex, event_seq: sealEvent.seq, seal: seal };
  }

  return {
    GENESIS: GENESIS,
    BODY_KEYS: BODY_KEYS,
    CanonError: CanonError,
    Flt: Flt,
    parseJson: parseJson,
    canon: canon,
    formatFloat: formatFloat,
    round6: round6,
    utf8Bytes: utf8Bytes,
    sha256Hex: sha256HexAsync,
    sha256HexSync: sha256HexSync,
    subtleAvailable: subtleAvailable,
    link: link,
    linkSync: linkSync,
    linkBytes: linkBytes,
    splitLines: splitLines,
    verify: verify,
    bodyOf: bodyOf,
  };
});
