'use strict';

const Module = require('node:module');
const path = require('node:path');

let installed = false;

// Preserve only Newman's legacy callable CSV API; other consumers keep csv-parse's native exports.
function installCsvCompatibility() {
  if (installed) return;
  const loader = path.join(path.dirname(require.resolve('newman/package.json')), 'lib/run/options.js');
  const modern = require('csv-parse');
  if (typeof modern.parse !== 'function') {
    throw new Error('Patched csv-parse must expose its native parse function');
  }
  const legacyParse = (...args) => {
    const options = args[1];
    if (options && typeof options === 'object' && !Array.isArray(options) &&
        Object.hasOwn(options, 'relax')) {
      if (typeof options.relax !== 'boolean' ||
          (Object.hasOwn(options, 'relax_quotes') && options.relax_quotes !== options.relax)) {
        throw new Error('Conflicting or invalid Newman CSV quote-relaxation options');
      }
      const normalized = { ...options, relax_quotes: options.relax };
      delete normalized.relax;
      args[1] = normalized;
    }
    return modern.parse(...args);
  };
  const originalLoad = Module._load;
  Module._load = function newmanCsvLoad(request, parent, isMain) {
    if (request === 'csv-parse' && parent?.filename === loader) return legacyParse;
    return originalLoad.call(this, request, parent, isMain);
  };
  installed = true;
}

module.exports = { installCsvCompatibility };
