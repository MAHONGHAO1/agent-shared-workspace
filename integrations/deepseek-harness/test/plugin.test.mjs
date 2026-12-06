import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

import pluginDefault, {
  apply,
  name,
  PACKAGE_NAME,
  resolveSharedWorkspaceSkillRoot,
} from '../lib/index.js';

const pkgRoot = dirname(dirname(fileURLToPath(import.meta.url)));

test('package metadata, Cordis apply export, and cordis patch are aligned', () => {
  const pkg = JSON.parse(readFileSync(join(pkgRoot, 'package.json'), 'utf8'));
  assert.equal(pkg.name, PACKAGE_NAME);
  assert.equal(name, 'agent-shared-workspace');
  assert.equal(typeof apply, 'function');
  assert.doesNotThrow(() => apply({}));
  assert.equal(pluginDefault.name, name);
  assert.equal(pluginDefault.apply, apply);
  assert.equal(pkg.dsh?.bundle?.patch, './cordis.patch.yml');

  const patch = readFileSync(join(pkgRoot, 'cordis.patch.yml'), 'utf8');
  assert.match(patch, /@deepseek-ai\/dsh-skill-filesystem/);
  assert.match(patch, /dsh-agent-shared-workspace\/package\.json/);
});

test('bundled shared-workspace skill and CLI script exist', () => {
  const skillMd = join(pkgRoot, 'skills', 'shared-workspace', 'SKILL.md');
  const toolPy = join(pkgRoot, 'skills', 'shared-workspace', 'scripts', 'workspace_tool.py');
  assert.equal(existsSync(skillMd), true);
  assert.equal(existsSync(toolPy), true);

  const md = readFileSync(skillMd, 'utf8');
  assert.match(md, /^---\r?\nname:\s*shared-workspace/m);
});

test('resolveSharedWorkspaceSkillRoot resolves directory path, file URL, and file path', () => {
  const fakeProfile = mkdtempSync(join(tmpdir(), 'dsh-profile-'));
  try {
    const installedPkgDir = join(fakeProfile, 'node_modules', PACKAGE_NAME);
    const installedSkillsDir = join(installedPkgDir, 'skills');
    mkdirSync(installedSkillsDir, { recursive: true });
    writeFileSync(
      join(installedPkgDir, 'package.json'),
      JSON.stringify({ name: PACKAGE_NAME, version: '0.2.1' }),
      'utf8',
    );

    // 1. Directory path without trailing slash
    assert.equal(resolveSharedWorkspaceSkillRoot(fakeProfile), installedSkillsDir);

    // 2. Directory file:// URL
    assert.equal(resolveSharedWorkspaceSkillRoot(pathToFileURL(fakeProfile)), installedSkillsDir);

    // 3. File path inside the profile directory
    const profileConfigFile = join(fakeProfile, 'cordis.yml');
    writeFileSync(profileConfigFile, '', 'utf8');
    assert.equal(resolveSharedWorkspaceSkillRoot(profileConfigFile), installedSkillsDir);
  } finally {
    rmSync(fakeProfile, { recursive: true, force: true });
  }
});

test('resolveSharedWorkspaceSkillRoot throws on missing or unresolvable baseUrl', () => {
  assert.throws(() => resolveSharedWorkspaceSkillRoot(''), /missing DSH profile baseUrl/);

  const emptyProfile = mkdtempSync(join(tmpdir(), 'dsh-empty-'));
  try {
    assert.throws(
      () => resolveSharedWorkspaceSkillRoot(emptyProfile),
      /cannot resolve dsh-agent-shared-workspace\/package\.json/,
    );
  } finally {
    rmSync(emptyProfile, { recursive: true, force: true });
  }
});
