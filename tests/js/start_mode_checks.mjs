import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { loadApp } from './load-app.mjs';

const root = process.argv[2] || process.cwd();
const page = fs.readFileSync(path.join(root, 'frontend/index.html'), 'utf8');
const app = loadApp(root);

// The two workspace buttons follow the deployment mode from /config.
const ctfStart = page.indexOf('data-testid="ctf-workspace"');
const pentestStart = page.indexOf('data-testid="pentest-workspace"');
assert.ok(ctfStart > 0 && pentestStart > 0);
const ctfButton = page.slice(page.lastIndexOf('<button', ctfStart), page.indexOf('>', ctfStart) + 1);
const pentestButton = page.slice(page.lastIndexOf('<button', pentestStart), page.indexOf('>', pentestStart) + 1);
assert.ok(ctfButton.includes('x-show="modeEnabled(\'ctf\')"'));
assert.ok(pentestButton.includes('x-show="modeEnabled(\'pentest\')"'));
assert.ok(page.includes('x-for="c in availableCategories()"'));

// Default page state keeps both for standalone checks; /config narrows it.
assert.equal(app.modeEnabled('ctf'), true);
assert.equal(app.modeEnabled('pentest'), true);

app.applyStartMode({ start_mode: 'pentest', workspace_modes: ['pentest'] });
assert.equal(app.workspaceMode, 'pentest');
assert.equal(app.modeEnabled('ctf'), false);
assert.equal(app.modeEnabled('pentest'), true);
assert.ok(app.availableCategories().includes('pentest'));

app.applyStartMode({ start_mode: 'ctf', workspace_modes: ['ctf'] });
assert.equal(app.workspaceMode, 'ctf');
assert.equal(app.modeEnabled('ctf'), true);
assert.equal(app.modeEnabled('pentest'), false);
assert.ok(!app.availableCategories().includes('pentest'));
assert.ok(app.availableCategories().includes('web'));

// A hidden mode cannot be reached by a programmatic switch either.
app.selectedId = 'keep';
await app.switchWorkspace('pentest');
assert.equal(app.workspaceMode, 'ctf');
assert.equal(app.selectedId, 'keep');

// ALL shows both again; existing switch behavior still selects the workspace.
app.applyStartMode({ start_mode: 'all', workspace_modes: ['ctf', 'pentest'] });
assert.equal(app.modeEnabled('ctf'), true);
assert.equal(app.modeEnabled('pentest'), true);
assert.ok(app.availableCategories().includes('pentest'));
globalThis.localStorage = { setItem() {} };
app.stopEdgeFlow = () => {};
app.openProject = async id => { app.selectedId = id; };
app.projects = [];
await app.switchWorkspace('pentest');
assert.equal(app.workspaceMode, 'pentest');

// A missing or malformed mode list falls back to the historical both-modes UI.
app.applyStartMode({});
assert.deepEqual(app.workspaceModes, ['ctf', 'pentest']);
app.applyStartMode({ workspace_modes: ['bogus'] });
assert.deepEqual(app.workspaceModes, ['ctf', 'pentest']);
console.log('start mode checks passed');
