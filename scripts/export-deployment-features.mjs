#!/usr/bin/env node

import { readFileSync } from 'node:fs';
import { parseEnv } from 'node:util';

const [scope, ...inputs] = process.argv.slice(2);
if (!['build', 'runtime'].includes(scope) || inputs.length === 0) {
  console.error('Usage: node scripts/export-deployment-features.mjs build|runtime ENV_FILE...');
  console.error('       node scripts/export-deployment-features.mjs runtime --pid PID');
  process.exit(2);
}

let values;
try {
  if (inputs[0] === '--pid') {
    if (scope !== 'runtime' || inputs.length !== 2 || !/^[1-9]\d*$/.test(inputs[1])) {
      throw new Error('Invalid process selection');
    }
    const entries = readFileSync(`/proc/${inputs[1]}/environ`, 'utf8')
      .split('\0')
      .filter((entry) => entry.includes('='))
      .map((entry) => {
        const separator = entry.indexOf('=');
        return [entry.slice(0, separator), entry.slice(separator + 1)];
      });
    values = Object.fromEntries(entries);
  } else {
    values = Object.assign(
      Object.create(null),
      ...inputs.map((file) => parseEnv(readFileSync(file, 'utf8'))),
    );
  }
} catch {
  console.error('Could not read the supplied deployment configuration.');
  process.exit(1);
}

const profile = readFileSync(new URL('../deploy/production.features.env', import.meta.url), 'utf8');
const report = [];
let invalid = false;
for (const [, key] of profile.matchAll(/^(?:# )?([A-Z][A-Z0-9_]+)=.*$/gm)) {
  if (key.startsWith('NEXT_PUBLIC_') !== (scope === 'build')) continue;
  if (!Object.hasOwn(values, key)) {
    report.push(`# ${key}= (unset)`);
    continue;
  }
  const value = values[key];
  if (!/^(?:true|false|yes|no|on|off|0|1)?$/i.test(value)) {
    console.error(`Unexpected feature value in ${key}; review it privately.`);
    invalid = true;
    continue;
  }
  report.push(`${key}=${value}`);
}
if (invalid) process.exit(1);
console.log(report.join('\n'));
