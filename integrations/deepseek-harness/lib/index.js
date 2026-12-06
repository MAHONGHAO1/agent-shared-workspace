import { existsSync, statSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'agent-shared-workspace';
export const PACKAGE_NAME = 'dsh-agent-shared-workspace';

function normalizeRequireAnchor(profileBaseUrl) {
  let fsPath;
  if (profileBaseUrl instanceof URL) {
    fsPath = fileURLToPath(profileBaseUrl);
  } else if (typeof profileBaseUrl === 'string' && profileBaseUrl.startsWith('file:')) {
    fsPath = fileURLToPath(profileBaseUrl);
  } else if (typeof profileBaseUrl === 'string') {
    fsPath = resolve(profileBaseUrl);
  } else {
    throw new TypeError('dsh-agent-shared-workspace: profileBaseUrl must be a string or URL');
  }

  if (
    fsPath.endsWith('/') ||
    fsPath.endsWith('\\') ||
    (existsSync(fsPath) && statSync(fsPath).isDirectory())
  ) {
    return join(fsPath, '__dsh_anchor__.cjs');
  }
  return fsPath;
}

export function resolveSharedWorkspaceSkillRoot(profileBaseUrl) {
  if (!profileBaseUrl) {
    throw new Error('dsh-agent-shared-workspace: missing DSH profile baseUrl for package resolution');
  }
  let manifestPath;
  try {
    const anchor = normalizeRequireAnchor(profileBaseUrl);
    manifestPath = createRequire(anchor).resolve(`${PACKAGE_NAME}/package.json`);
  } catch (error) {
    throw new Error(
      `dsh-agent-shared-workspace: cannot resolve ${PACKAGE_NAME}/package.json from the DSH profile`,
      { cause: error },
    );
  }
  return join(dirname(manifestPath), 'skills');
}

export function apply() {}

export default {
  name,
  apply,
};
