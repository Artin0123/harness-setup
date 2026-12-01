// Upstream drift battery for the two OpenCode plugins.
//
//   node opencode/tests/upstream-drift/index.mjs
//
// Both plugins pin behavior against OpenCode internals that no config
// surface can change: the hardcoded PowerShell argument vector (the reason
// pwsh-profile-loader exists) and the two env-paragraph lead-in sentences
// (chat-trim-context's removal anchors). Those assumptions do not follow an
// opencode upgrade by themselves, so this suite searches the host binary
// that is ACTUALLY installed for literals that survive minification. It
// never depends on symbol names or file offsets; every result names the
// opencode version it compared against. When no host is installed the
// checks are SKIPPED, never reported as passed (set OC_DRIFT_ROOT to the
// @opencode/cli package dir to point at a specific install).
//
// This is layer 1 of the re-verification route in docs/spec.md §4. The
// deeper layers (bundle disassembly, load check, E2E) stay manual and are
// documented there.
//
// Verdict semantics, mirroring the pi retirement-condition checks:
//   - arg vector absent      -> upstream may have stopped hardcoding
//     -NoProfile (or changed the vector): re-evaluate whether the plugin
//     should shrink or retire. Not necessarily a malfunction.
//   - a lead-in sentence differs -> opencode reworded the env paragraph:
//     the plugin's anchors and this battery need re-confirmation.
//   - a surface literal absent   -> the mechanism may have moved: manual
//     re-verification per spec §4 layer 3. Never reported as "plugin broken".
import {readFileSync, existsSync} from 'node:fs';
import {join, dirname} from 'node:path';
import {fileURLToPath} from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, '..', '..', '..');

let pass = 0;
let skippedCount = 0;
const failures = [];
const skips = [];
const check = (name, ok, detail) => {
  if (ok) {
    pass++;
    console.log(`  ok   ${name} (${detail})`);
  } else failures.push(`${name} -> ${detail}`);
};
const skip = (name, detail) => {
  skippedCount++;
  skips.push(`${name} (${detail})`);
};

// ---------- locating the installed @opencode/cli -------------------------------
// Nothing is read from a hardcoded path: candidates come from OC_DRIFT_ROOT,
// from the npm prefix in the environment, from the directories around the
// Node executable (covers the shim-beside-node_modules layout used by
// scoop-managed npm), and from the repository itself.
function findHostPackage() {
  const hasPkg = (dir) => existsSync(join(dir, 'package.json'));
  if (process.env.OC_DRIFT_ROOT && hasPkg(process.env.OC_DRIFT_ROOT)) return process.env.OC_DRIFT_ROOT;
  const at = (nodesRoot) => {
    const candidate = join(nodesRoot, '@opencode', 'cli');
    return hasPkg(candidate) ? candidate : null;
  };
  const nodesRoots = [];
  if (process.env.OC_DRIFT_ROOT) nodesRoots.push(process.env.OC_DRIFT_ROOT);
  for (const prefix of [
    process.env.npm_config_global_prefix,
    process.env.npm_config_prefix,
    process.env.APPDATA && join(process.env.APPDATA, 'npm'),
  ]) {
    if (prefix) nodesRoots.push(join(prefix, 'node_modules'));
  }
  let base = dirname(process.execPath);
  for (let level = 0; level < 4 && base !== dirname(base); level += 1) {
    nodesRoots.push(join(base, 'node_modules'), join(base, 'bin', 'node_modules'));
    base = dirname(base);
  }
  nodesRoots.push(join(repoRoot, 'node_modules'));
  for (const nodesRoot of nodesRoots) {
    const found = at(nodesRoot);
    if (found) return found;
  }
  return null;
}

// The package's bin field maps names to the bundled executable; take the
// first entry whose file exists (single-file Bun builds, e.g. bin/opencode.exe).
function resolveHostBinary(pkgDir) {
  let pkg;
  try {
    pkg = JSON.parse(readFileSync(join(pkgDir, 'package.json'), 'utf8'));
  } catch {
    return {error: `unreadable package.json in ${pkgDir}`};
  }
  const entries = typeof pkg.bin === 'string' ? [pkg.bin] : Object.values(pkg.bin ?? {});
  for (const rel of entries) {
    const candidate = join(pkgDir, rel);
    if (existsSync(candidate)) return {path: candidate, version: pkg.version ?? 'unknown'};
  }
  return {error: `no bin entry exists under ${pkgDir}`};
}

// The plugin's own anchors are read from the plugin source instead of being
// duplicated here, so this suite always compares what the plugin ships
// against what the host renders. (The byte-exact pin of the two sentences
// against their historical wording lives in tests/chat-trim-context.)
function extractLeadInSentences() {
  try {
    const src = readFileSync(join(repoRoot, 'opencode', 'chat-trim-context', 'index.ts'), 'utf8');
    const block = src.match(/const ENV_PARAGRAPHS = \[([\s\S]*?)\]/);
    if (!block) return [];
    return [...block[1].matchAll(/"((?:[^"\\]|\\.)*)"/g)].map((m) => JSON.parse(`"${m[1]}"`));
  } catch {
    return [];
  }
}

const LITERALS = {
  argVector: '["-NoLogo","-NoProfile","-NonInteractive","-Command",',
  hooksService: '@opencode/PluginHooks',
  shellFireSite: '"shell","create.before"',
};

const CHECK_NAMES = [
  'H[args]: PowerShell arg vector still hardcoded (pwsh-profile-loader still needed)',
  'H[trim]: env lead-in sentence (initial) byte-exact in host',
  'H[trim]: env lead-in sentence (changed) byte-exact in host',
  'H[hooks]: @opencode/PluginHooks registry identifier present',
  'H[shell]: "shell","create.before" firing site present',
];

const pkgDir = findHostPackage();
let bin = null;
let version = 'unknown';
if (pkgDir === null) {
  for (const name of CHECK_NAMES) skip(name, 'no installed @opencode/cli found (set OC_DRIFT_ROOT)');
} else {
  const resolved = resolveHostBinary(pkgDir);
  if (resolved.error) {
    for (const name of CHECK_NAMES) skip(name, resolved.error);
  } else {
    bin = resolved;
    version = resolved.version;
    let buf = null;
    try {
      // Single-file builds are large (hundreds of MB); one full read, reused
      // by every literal search below.
      buf = readFileSync(resolved.path);
    } catch (error) {
      for (const name of CHECK_NAMES) skip(name, `binary unreadable: ${error}`);
      bin = null;
    }
    if (bin !== null && buf !== null) {
      const at = (needle) => buf.indexOf(needle);

      // 1. The problem statement itself. Absence is a retirement condition,
      //    not necessarily a malfunction.
      const vec = at(LITERALS.argVector);
      check(
        CHECK_NAMES[0],
        vec !== -1,
        vec !== -1
          ? `found at byte ${vec} (opencode ${version})`
          : `arg vector absent in opencode ${version} — upstream may have stopped hardcoding -NoProfile; re-evaluate shrinking or retiring pwsh-profile-loader (docs/spec.md §4)`,
      );

      // 2–3. The env lead-in sentences, taken from the plugin's own source.
      const sentences = extractLeadInSentences();
      if (sentences.length !== 2) {
        check(CHECK_NAMES[1], false, `expected 2 lead-in sentences in plugin source, found ${sentences.length} — maintain this battery`);
        check(CHECK_NAMES[2], false, 'same as above');
      } else {
        for (const [idx, name] of [CHECK_NAMES[1], CHECK_NAMES[2]].entries()) {
          const pos = at(sentences[idx]);
          check(
            name,
            pos !== -1,
            pos !== -1
              ? `byte-exact at ${pos} (opencode ${version})`
              : `sentence ${JSON.stringify(sentences[idx])} absent from opencode ${version} — the env paragraph wording changed; re-confirm the plugin anchors (docs/spec.md §4)`,
          );
        }
      }

      // 4–5. Mechanism-presence indicators. These are heuristics: absence
      // means "re-verify manually", never "plugin broken".
      const svc = at(LITERALS.hooksService);
      check(
        CHECK_NAMES[3],
        svc !== -1,
        svc !== -1
          ? `found at byte ${svc} (opencode ${version})`
          : `registry identifier absent from opencode ${version} — mechanism may have moved; manual re-verification required (docs/spec.md §4 layer 3)`,
      );
      const fire = at(LITERALS.shellFireSite);
      check(
        CHECK_NAMES[4],
        fire !== -1,
        fire !== -1
          ? `found at byte ${fire} (opencode ${version})`
          : `firing-site literal absent from opencode ${version} — event name or call shape changed; manual re-verification required (docs/spec.md §4 layer 3)`,
      );
    }
  }
}

for (const f of failures) console.log(`  FAIL ${f}`);
for (const s of skips) console.log(`  SKIP ${s}`);
console.log(
  `=== oc upstream-drift battery: ${pass} passed, ${skippedCount} skipped, ${failures.length} failed (compared against opencode ${version}) ===`,
);
process.exit(failures.length === 0 ? 0 : 1);
