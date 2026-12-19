'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { validateAuditPolicy } = require('./validate_npm_audit');

const severities = ['info', 'low', 'moderate', 'high', 'critical'];
function report() {
  return {
    auditReportVersion: 2, vulnerabilities: {},
    metadata: {
      dependencies: { total: 143, dev: 143 },
      vulnerabilities: { info: 0, low: 0, moderate: 0, high: 0, critical: 0, total: 0 },
    },
  };
}
function validate(audit, auditStatus = 0) {
  return validateAuditPolicy({ audit, auditStatus, root: '.', config: { schemaVersion: 1, exceptions: [] } });
}
test('accepts complete zero-advisory graph with empty exception policy', () => {
  const result = validate(report());
  assert.equal(result.waivedRootAdvisories, 0);
  assert.equal(result.rawCounts.total, 0);
});
for (const severity of severities) {
  test('rejects unwaived ' + severity + ' findings', () => {
    const audit = report();
    audit.metadata.vulnerabilities[severity] = 1;
    audit.metadata.vulnerabilities.total = 1;
    audit.vulnerabilities.example = {
      severity, via: [{ name: 'example', severity, url: 'https://github.com/advisories/GHSA-fixture' }],
    };
    assert.throws(() => validate(audit, 1), /unwaived/);
  });
}
for (const severity of [...severities, 'total']) {
  for (const invalid of [undefined, null, '0', false, -1, 0.5, Number.MAX_SAFE_INTEGER + 1]) {
    test('rejects malformed ' + severity + ' count ' + String(invalid), () => {
      const audit = report();
      audit.metadata.vulnerabilities[severity] = invalid;
      assert.throws(() => validate(audit));
    });
  }
}
for (const change of [
  audit => { audit.error = { code: 'E401' }; },
  audit => { audit.error = null; },
  audit => { audit.auditReportVersion = '2'; },
  audit => { audit.auditReportVersion = 3; },
  audit => { audit.vulnerabilities = []; },
  audit => { audit.vulnerabilities = null; },
  audit => { audit.vulnerabilities.example = { severity: 'unknown', via: [] }; },
  audit => { audit.vulnerabilities.example = { severity: 'low', via: [] }; },
  audit => { audit.metadata.vulnerabilities.total = 1; },
  audit => { audit.metadata.vulnerabilities.low = 1; audit.metadata.vulnerabilities.total = 1; },
  audit => { audit.metadata.dependencies.total = 0; },
  audit => { audit.metadata.dependencies.total = '143'; },
  audit => { audit.metadata.dependencies.dev = 144; },
  audit => { delete audit.metadata.dependencies.dev; },
]) {
  test('rejects contradictory or incomplete evidence ' + String(change), () => {
    const audit = report();
    change(audit);
    assert.throws(() => validate(audit));
  });
}
for (const status of [1, 2, null, '0', undefined]) {
  test('rejects empty evidence with non-success command status ' + String(status), () => {
    assert.throws(() => validateAuditPolicy({
      audit: report(), auditStatus: status, root: '.', config: { schemaVersion: 1, exceptions: [] },
    }));
  });
}
