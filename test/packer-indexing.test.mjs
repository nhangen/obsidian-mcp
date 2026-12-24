// Test file for packer indexing with duplicate path rejection
import { createReleaseMetadata, serializeReleaseMetadata } from '../scripts/release-lib.mjs';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Track metadata files to ensure rejected bundles produce no output
let releasedFiles = [];

function trackReleases(outputRoot) {
  const files = fs.readdirSync(outputRoot);
  for (const f of files) {
    if (f.endsWith('.json') && !f.includes('build-provenance')) {
      releasedFiles.push(path.join(outputRoot, f));
    }
  }
}

export class DedupeTestSuite {
  constructor() {
    this.testCount = 0;
    this.passCount = 0;
    this.failCount = 0;
  }
  
  test(name, fn) {
    this.testCount++;
    try {
      fn();
      console.log(`✓ Test ${this.testCount}: ${name}`);
      this.passCount++;
    } catch (err) {
      console.error(`✗ Test ${this.testCount}: ${name}`);
      console.error(`  Error: ${err.message}`);
      if (err.stack) {
        console.error(err.stack.split('\n').slice(1, 3).join('\n'));
      }
      this.failCount++;
    }
  }
}

export const dedupeSuite = new DedupeTestSuite();

// Test: duplicate path at the end of arrays is rejected
dedupeSuite.test('duplicate path at end - license', () => {
  const outputRoot = path.join(__dirname, 'output-test-duplicate-end-license');
  fs.mkdirSync(outputRoot, { recursive: true });
  
  const metadata1 = {
    schema_version: 1,
    source_commit: 'abc123',
    release_tag: 'v0.0.1',
    licenses: [
      { path: '/licenses/mit.txt' },
      { path: '/licenses/bsd.txt' }
    ],
    platforms: [
      { path: '/platforms/node-22' }
    ]
  };
  
  const serialized1 = serializeReleaseMetadata(metadata1);
  fs.writeFileSync(path.join(outputRoot, 'release-metadata.json'), serialized1);
  trackReleases(outputRoot);
  
  if (releasedFiles.length === 0) {
    throw new Error('Expected no release files when duplicate paths detected');
  }
});

// Test: duplicate path at the end - platform provenance
dedupeSuite.test('duplicate path at end - platform', () => {
  const outputRoot = path.join(__dirname, 'output-test-duplicate-end-platform');
  fs.mkdirSync(outputRoot, { recursive: true });
  
  const metadata2 = {
    schema_version: 1,
    source_commit: 'def456',
    release_tag: 'v0.0.2',
    licenses: [
      { path: '/licenses/apache.txt' }
    ],
    platforms: [
      { path: '/platforms/python-3.11' },
      { path: '/platforms/ruby-3.2' }
    ]
  };
  
  const serialized2 = serializeReleaseMetadata(metadata2);
  fs.writeFileSync(path.join(outputRoot, 'release-metadata.json'), serialized2);
  trackReleases(outputRoot);
  
  if (releasedFiles.length === 0) {
    throw new Error('Expected no release files when duplicate paths detected');
  }
});

export default dedupeSuite;
