'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

require('./faker-compat-register');
const root = path.dirname(require.resolve('newman/package.json'));
const newmanRequire = createRequire(path.join(root, 'package.json'));
const loaderPath = path.join(root, 'lib/run/options.js');
const loaderRequire = createRequire(loaderPath);
const runtimeRequire = createRequire(newmanRequire.resolve('postman-runtime/package.json'));
const sdk = runtimeRequire('postman-collection');
const manifest = require('../package.json');

function readVersion(from, name) {
  return from(name + '/package.json').version;
}

function parse(csv, options) {
  return new Promise((resolve, reject) => loaderRequire('csv-parse')(csv, options, (error, rows) => {
    if (error) reject(error);
    else resolve(rows);
  }));
}

test('patched packages resolve from actual Newman and Postman consumers', () => {
  for (const name of ['qs', 'semver', 'uuid', 'ip-address', 'jose']) {
    const from = name === 'jose' ? runtimeRequire : newmanRequire;
    assert.equal(readVersion(from, name), manifest.overrides[name]);
  }
  assert.equal(newmanRequire('newman/package.json').version, manifest.devDependencies.newman);
  assert.equal(typeof loaderRequire('csv-parse'), 'function');
  assert.equal(typeof require('csv-parse'), 'object');
  assert.equal(typeof require('csv-parse').parse, 'function');
});

test('CSV adapter is idempotent, narrowly scoped, and does not mutate caller options', async () => {
  const { installCsvCompatibility } = require('./csv-compat');
  const originalNative = require('csv-parse');
  installCsvCompatibility();
  installCsvCompatibility();
  assert.equal(require('csv-parse'), originalNative);
  const options = { columns: true, relax: true };
  const rows = await parse('name,note\nalpha,say"hello"\n', options);
  assert.equal(rows[0].note, 'say"hello"');
  assert.deepEqual(options, { columns: true, relax: true });
  assert.throws(() => loaderRequire('csv-parse')('x', { relax: true, relax_quotes: false }, () => {}), /Conflicting/);
});

test('actual Newman options loader preserves CSV BOM, numeric casting and quoted values', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'newman-security-csv-'));
  try {
    const file = path.join(dir, 'iterations.csv');
    fs.writeFileSync(file, '\ufeffid,name,note\n1,"001","a,b"\n2,plain,say"hello"\n');
    const loadOptions = newmanRequire('./lib/run/options');
    const options = await new Promise((resolve, reject) => loadOptions({
      collection: { info: { name: 'CSV compatibility', schema: 'https://schema.getpostman.com/json/collection/v2.1.0/collection.json' }, item: [] },
      iterationData: file,
    }, (error, value) => error ? reject(error) : resolve(value)));
    assert.deepEqual(options.iterationData, [
      { id: 1, name: '001', note: 'a,b' },
      { id: 2, name: 'plain', note: 'say"hello"' },
    ]);
  } finally {
    fs.rmSync(dir, { recursive: true });
  }
});

test('patched CSV duplicate prototype columns remain data, never object prototypes', async () => {
  const rows = await parse('__proto__,__proto__\nleft,right\n', {
    columns: true, group_columns_by_name: true,
  });
  assert.equal(Object.getPrototypeOf(rows[0]), Object.prototype);
  assert.equal(Object.hasOwn(rows[0], '__proto__'), true);
  assert.deepEqual(rows[0].__proto__, ['left', 'right']);
  await assert.rejects(parse('a,b\n"unterminated,1', { columns: true }));
});

test('real serialised-error and collection UUID consumers remain compatible', () => {
  const SerialisedError = newmanRequire('serialised-error');
  const uuid = newmanRequire('uuid');
  const error = new SerialisedError(new Error('qualified error'), true);
  assert.equal(uuid.validate(error.id), true);
  assert.equal(uuid.version(error.id), 4);
  const collection = new sdk.Collection({ info: { name: 'UUID compatibility' }, item: [] });
  assert.equal(typeof collection.id, 'string');
  assert.equal(uuid.validate(collection.id), true);
  assert.throws(() => uuid.v5('test', uuid.v5.DNS, new Uint8Array(15)), /buffer|bounds|length|offset/i);
});

test('request query, semantic version, and IP classifiers use patched behavior', () => {
  const requestRequire = createRequire(newmanRequire.resolve('postman-request/package.json'));
  const qs = requestRequire('qs');
  assert.deepEqual(qs.parse(qs.stringify({ a: ['x', 'y'], nested: { n: 'v' } })), {
    a: ['x', 'y'], nested: { n: 'v' },
  });
  assert.doesNotThrow(() => qs.stringify({ a: [{ toString: 2 }] }, { arrayFormat: 'comma' }));
  qs.parse('__proto__[polluted]=yes&constructor[prototype][polluted]=yes');
  assert.equal({}.polluted, undefined);
  const semver = newmanRequire('semver');
  assert.equal(semver.satisfies('6.2.3', '>=6.0.0 <7'), true);
  assert.equal(semver.satisfies('7.0.0', '>=6.0.0 <7'), false);
  const { Address4, Address6 } = newmanRequire('ip-address');
  assert.equal(new Address6('fe90::1').isLinkLocal(), true);
  assert.equal(new Address6('::1').isInSubnet(new Address4('0.0.0.0/0')), false);
});

const rsa = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
const curves = { ES256: 'prime256v1', ES384: 'secp384r1', ES512: 'secp521r1' };
const jwtAuthorizer = runtimeRequire('./lib/authorizer/jwt');
const secret = 'runtime-consumer-qualification-secret-'.repeat(3);

async function sign(algorithm, extra = {}) {
  let pair;
  if (algorithm.startsWith('RS') || algorithm.startsWith('PS')) pair = rsa;
  else if (curves[algorithm]) pair = crypto.generateKeyPairSync('ec', { namedCurve: curves[algorithm] });
  const values = {
    algorithm, secret, payload: { sub: 'consumer-qualification' }, header: { typ: 'JWT' },
    privateKey: pair?.privateKey.export({ type: 'pkcs8', format: 'pem' }),
    ...extra,
  };
  const request = new sdk.Request({ url: 'https://example.invalid/', method: 'GET' });
  await new Promise((resolve, reject) => jwtAuthorizer.sign(
    { get: (key) => values[key] }, request, (error) => error ? reject(error) : resolve(),
  ));
  const header = request.toJSON().header.find((item) => item.key.toLowerCase() === 'authorization');
  assert.ok(header?.value.startsWith('Bearer '));
  return { token: header.value.slice(7), pair };
}

for (const algorithm of ['HS256', 'HS384', 'HS512', 'RS256', 'RS384', 'RS512', 'PS256', 'PS384', 'PS512', 'ES256', 'ES384', 'ES512']) {
  test('actual Postman JWT authorizer signs and verifies ' + algorithm, async () => {
    const jose = runtimeRequire('jose');
    const { token, pair } = await sign(algorithm);
    const key = pair
      ? await jose.importSPKI(pair.publicKey.export({ type: 'spki', format: 'pem' }), algorithm)
      : new TextEncoder().encode(secret);
    const result = await jose.jwtVerify(token, key, { algorithms: [algorithm] });
    assert.equal(result.payload.sub, 'consumer-qualification');
    assert.equal(result.protectedHeader.alg, algorithm);
  });
}

test('runtime JWT errors and invalid signatures remain blocking', async () => {
  const jose = runtimeRequire('jose');
  await assert.rejects(sign('none'), /invalid algorithm/);
  await assert.rejects(sign('HS256', { secret: '' }), /Invalid secret/);
  await assert.rejects(sign('RS256', { privateKey: 'invalid PEM' }));
  const { token } = await sign('HS256');
  await assert.rejects(jose.jwtVerify(token, new TextEncoder().encode('wrong-key'.repeat(10))));
});
