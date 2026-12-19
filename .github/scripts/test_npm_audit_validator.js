'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { validateAuditPolicy } = require('./validate_npm_audit');

function fixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-audit-policy-'));
  fs.mkdirSync(path.join(root, 'collections'), { recursive: true });
  fs.mkdirSync(path.join(root, 'node_modules/postman-collection/lib/superstring'), {
    recursive: true,
  });
  fs.writeFileSync(path.join(root, 'collections/test.json'), '{"name":"safe"}\n');
  fs.writeFileSync(path.join(root, 'postman_environment.json'), '{"values":[]}\n');
  fs.writeFileSync(
    path.join(root, 'package.json'),
    JSON.stringify({ devDependencies: { newman: '6.2.2' } }, null, 2)
  );
  fs.writeFileSync(
    path.join(root, 'package-lock.json'),
    JSON.stringify(
      {
        packages: {
          'node_modules/newman': { version: '6.2.2' },
          'node_modules/postman-collection': { version: '4.4.0' },
          'node_modules/@faker-js/faker': { version: '5.5.3' },
        },
      },
      null,
      2
    )
  );
  fs.writeFileSync(
    path.join(root, 'node_modules/postman-collection/lib/superstring/dynamic-variables.js'),
    "var faker = require('@faker-js/faker/locale/en');\nconst city = faker.address.city;\n"
  );

  const config = {
    schemaVersion: 1,
    exceptions: [
      {
        id: 'GHSA-qxc2-j82w-r537',
        package: '@faker-js/faker',
        severity: 'high',
        expiresOn: '2026-10-02',
        exactVersions: {
          newman: '6.2.2',
          'postman-collection': '4.4.0',
          '@faker-js/faker': '5.5.3',
        },
        directDependency: { name: 'newman', version: '6.2.2' },
        installedSource: {
          path: 'node_modules/postman-collection/lib/superstring/dynamic-variables.js',
          requiredMarkers: ["require('@faker-js/faker/locale/en')", 'faker.address.city'],
          forbiddenPatterns: ['helpers.fake'],
        },
        forbiddenAssetPatterns: ['{{$random', 'helpers.fake'],
      },
    ],
  };

  const rootAdvice = {
    source: 1158500,
    name: '@faker-js/faker',
    dependency: '@faker-js/faker',
    title: 'Faker RCE',
    url: 'https://github.com/advisories/GHSA-qxc2-j82w-r537',
    severity: 'high',
    range: '<=10.4.0',
  };
  const audit = {
    auditReportVersion: 2,
    vulnerabilities: {
      '@faker-js/faker': {
        name: '@faker-js/faker',
        severity: 'high',
        via: [rootAdvice],
      },
      'postman-collection': {
        name: 'postman-collection',
        severity: 'high',
        via: ['@faker-js/faker'],
      },
      'postman-runtime': {
        name: 'postman-runtime',
        severity: 'high',
        via: ['postman-collection'],
      },
      newman: {
        name: 'newman',
        severity: 'high',
        via: ['postman-runtime'],
      },
    },
    metadata: {
      vulnerabilities: {
        info: 0,
        low: 0,
        moderate: 0,
        high: 4,
        critical: 0,
        total: 4,
      },
      dependencies: {
        prod: 0,
        dev: 20,
        optional: 0,
        peer: 0,
        peerOptional: 0,
        total: 20,
      },
    },
  };
  return { root, config, audit };
}

function nodeForgeFixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'npm-audit-node-forge-'));
  fs.mkdirSync(path.join(root, 'collections'), { recursive: true });
  fs.mkdirSync(path.join(root, 'node_modules/postman-runtime/lib/authorizer'), { recursive: true });
  fs.writeFileSync(path.join(root, 'collections/test.json'), '{"name":"safe"}\n');
  fs.writeFileSync(path.join(root, 'postman_environment.json'), '{"values":[]}\n');
  fs.writeFileSync(
    path.join(root, 'package.json'),
    JSON.stringify({ devDependencies: { newman: '6.2.2' } }, null, 2)
  );
  fs.writeFileSync(
    path.join(root, 'package-lock.json'),
    JSON.stringify(
      {
        packages: {
          'node_modules/newman': { version: '6.2.2' },
          'node_modules/postman-runtime': { version: '7.39.1' },
          'node_modules/node-forge': { version: '1.4.0' },
        },
      },
      null,
      2
    )
  );
  fs.writeFileSync(
    path.join(root, 'node_modules/postman-runtime/lib/authorizer/asap.js'),
    [
      "nodeForge = require('node-forge')",
      'nodeForge.asn1.fromDer(buffer)',
      'nodeForge.pki.privateKeyFromAsn1(asn1)',
      'nodeForge.pki.privateKeyToPem(key)',
      'new jose.SignJWT(claims)',
    ].join('\n') + '\n'
  );

  const config = {
    schemaVersion: 1,
    exceptions: [
      {
        id: 'GHSA-86w9-cpqp-85rv',
        package: 'node-forge',
        severity: 'high',
        expiresOn: '2026-10-18',
        exactVersions: {
          newman: '6.2.2',
          'postman-runtime': '7.39.1',
          'node-forge': '1.4.0',
        },
        directDependency: { name: 'newman', version: '6.2.2' },
        installedSource: {
          path: 'node_modules/postman-runtime/lib/authorizer/asap.js',
          requiredMarkers: [
            "nodeForge = require('node-forge')",
            'nodeForge.asn1.fromDer',
            'nodeForge.pki.privateKeyFromAsn1',
            'nodeForge.pki.privateKeyToPem',
            'new jose.SignJWT',
          ],
          forbiddenPatterns: ['.verify(', 'publicKeyFrom', 'certificateFrom'],
        },
        forbiddenAssetPatterns: ['asap'],
      },
    ],
  };

  const advice = {
    name: 'node-forge',
    severity: 'high',
    url: 'https://github.com/advisories/GHSA-86w9-cpqp-85rv',
  };
  const audit = {
    auditReportVersion: 2,
    vulnerabilities: {
      'node-forge': { name: 'node-forge', severity: 'high', via: [advice] },
      'postman-runtime': { name: 'postman-runtime', severity: 'high', via: ['node-forge'] },
    },
    metadata: {
      vulnerabilities: { info: 0, low: 0, moderate: 0, high: 2, critical: 0, total: 2 },
      dependencies: {
        prod: 0,
        dev: 20,
        optional: 0,
        peer: 0,
        peerOptional: 0,
        total: 20,
      },
    },
  };
  return { root, config, audit };
}

function expectFailure(fn, pattern) {
  assert.throws(fn, pattern);
}

{
  const { root, config, audit } = fixture();
  const result = validateAuditPolicy({
    audit,
    config,
    root,
    now: new Date('2026-09-02T12:00:00Z'),
    auditStatus: 1,
  });
  assert.equal(result.waivedRootAdvisories, 1);
  assert.deepEqual(result.waivedAffectedNodes, [
    '@faker-js/faker',
    'newman',
    'postman-collection',
    'postman-runtime',
  ]);
}

{
  const { root, config, audit } = fixture();
  config.exceptions = [];
  audit.vulnerabilities = {};
  audit.metadata.vulnerabilities = {
    info: 0,
    low: 0,
    moderate: 0,
    high: 0,
    critical: 0,
    total: 0,
  };
  const result = validateAuditPolicy({
    audit,
    config,
    root,
    now: new Date('2026-09-08T12:00:00Z'),
    auditStatus: 0,
  });
  assert.equal(result.waivedRootAdvisories, 0);
  assert.deepEqual(result.waivedAffectedNodes, []);
  assert.deepEqual(result.exceptions, []);
}

{
  const { root, config, audit } = fixture();
  audit.metadata.vulnerabilities.high += 1;
  audit.metadata.vulnerabilities.total += 1;
  audit.vulnerabilities.evil = {
    name: 'evil',
    severity: 'high',
    via: [
      {
        name: 'evil',
        severity: 'high',
        url: 'https://github.com/advisories/GHSA-evil-0000',
      },
    ],
  };
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-09-02T12:00:00Z'),
        auditStatus: 1,
      }),
    /unwaived HIGH\/CRITICAL/
  );
}

{
  const { root, config, audit } = fixture();
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-10-03T00:00:00Z'),
        auditStatus: 1,
      }),
    /expired/
  );
}

{
  const { root, config, audit } = fixture();
  config.exceptions[0].exactVersions['postman-collection'] = '4.4.1';
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-09-02T12:00:00Z'),
        auditStatus: 1,
      }),
    /expected postman-collection@4\.4\.1/
  );
}

{
  const { root, config, audit } = fixture();
  fs.writeFileSync(path.join(root, 'collections/test.json'), '{"value":"{{$randomCity}}"}\n');
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-09-02T12:00:00Z'),
        auditStatus: 1,
      }),
    /forbidden execution-surface pattern/
  );
}

{
  const { root, config, audit } = fixture();
  fs.appendFileSync(
    path.join(root, 'node_modules/postman-collection/lib/superstring/dynamic-variables.js'),
    '\nfaker.helpers.fake("{{system.filePath}}")\n'
  );
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-09-02T12:00:00Z'),
        auditStatus: 1,
      }),
    /forbidden upstream source pattern/
  );
}

{
  const { root, config, audit } = fixture();
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-09-02T12:00:00Z'),
        auditStatus: 2,
      }),
    /operationally/
  );
}

{
  const { root, config, audit } = nodeForgeFixture();
  const result = validateAuditPolicy({
    audit,
    config,
    root,
    now: new Date('2026-10-04T12:00:00Z'),
    auditStatus: 1,
  });
  assert.equal(result.waivedRootAdvisories, 1);
  assert.deepEqual(result.waivedAffectedNodes, ['node-forge', 'postman-runtime']);
}

{
  const { root, config, audit } = nodeForgeFixture();
  fs.writeFileSync(path.join(root, 'collections/test.json'), '{"auth":{"type":"asap"}}\n');
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-10-04T12:00:00Z'),
        auditStatus: 1,
      }),
    /forbidden execution-surface pattern/
  );
}

{
  const { root, config, audit } = nodeForgeFixture();
  fs.appendFileSync(
    path.join(root, 'node_modules/postman-runtime/lib/authorizer/asap.js'),
    '\nnodeForge.pki.rsa.verify(signature)\n'
  );
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-10-04T12:00:00Z'),
        auditStatus: 1,
      }),
    /forbidden upstream source pattern/
  );
}

{
  const { root, config, audit } = nodeForgeFixture();
  config.exceptions[0].expiresOn = '2026-10-03';
  expectFailure(
    () =>
      validateAuditPolicy({
        audit,
        config,
        root,
        now: new Date('2026-10-04T12:00:00Z'),
        auditStatus: 1,
      }),
    /expired/
  );
}

{
  // The real policy's manifest-bound scope supports signed 6.x patch upgrades,
  // but never relaxes exact postman-runtime / node-forge pins or ASAP guards.
  const { root, config, audit } = nodeForgeFixture();
  const exception = config.exceptions[0];
  exception.exactVersions.newman = '$manifest-devDependency';
  exception.directDependency.version = '$manifest-devDependency';
  const packageFile = path.join(root, 'package.json');
  const lockFile = path.join(root, 'package-lock.json');
  const pack = JSON.parse(fs.readFileSync(packageFile, 'utf8'));
  const lock = JSON.parse(fs.readFileSync(lockFile, 'utf8'));
  pack.devDependencies.newman = '6.2.3';
  lock.packages['node_modules/newman'].version = '6.2.3';
  fs.writeFileSync(packageFile, JSON.stringify(pack));
  fs.writeFileSync(lockFile, JSON.stringify(lock));
  const good = validateAuditPolicy({
    audit, config, root, now: new Date('2026-10-13T12:00:00Z'), auditStatus: 1,
  });
  assert.equal(good.waivedRootAdvisories, 1);

  lock.packages['node_modules/newman'].version = '6.2.2';
  fs.writeFileSync(lockFile, JSON.stringify(lock));
  expectFailure(() => validateAuditPolicy({
    audit, config, root, now: new Date('2026-10-13T12:00:00Z'), auditStatus: 1,
  }), /expected newman@6\.2\.3/);

  lock.packages['node_modules/newman'].version = '7.0.0';
  pack.devDependencies.newman = '7.0.0';
  fs.writeFileSync(lockFile, JSON.stringify(lock));
  fs.writeFileSync(packageFile, JSON.stringify(pack));
  expectFailure(() => validateAuditPolicy({
    audit, config, root, now: new Date('2026-10-13T12:00:00Z'), auditStatus: 1,
  }), /reviewed 6\.x major/);

  lock.packages['node_modules/newman'].version = '6.2.3';
  pack.devDependencies.newman = '6.2.3';
  lock.packages['node_modules/postman-runtime'].version = '7.39.2';
  fs.writeFileSync(lockFile, JSON.stringify(lock));
  fs.writeFileSync(packageFile, JSON.stringify(pack));
  expectFailure(() => validateAuditPolicy({
    audit, config, root, now: new Date('2026-10-13T12:00:00Z'), auditStatus: 1,
  }), /expected postman-runtime@7\.39\.1/);
}


{
  // A scoped HIGH exception must never also waive a lower-severity advisory.
  const { root, config, audit } = fixture();
  audit.vulnerabilities['postman-collection'].via.push({
    name: 'uuid', severity: 'moderate',
    url: 'https://github.com/advisories/GHSA-unwaived-moderate',
  });
  expectFailure(() => validateAuditPolicy({
    audit, config, root, now: new Date('2026-09-02T12:00:00Z'), auditStatus: 1,
  }), /unwaived HIGH\/CRITICAL or lower-severity/);
}

console.log('npm audit exception and lower-severity isolation self-test: ok');
