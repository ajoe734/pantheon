// Read the candidate BFF projection through the existing FE normalizer/card.
// Usage: node read-ui.mjs <execute-plans checkout> <python with BFF test deps>
// No FE files, credentials, product writes or hosted requests.
import { createRequire } from 'node:module';
import { execFileSync } from 'node:child_process';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';
const frontend = resolve(process.argv[2]);
const require = createRequire(frontend + '/package.json');
const { build } = require('esbuild');
const { chromium } = require('@playwright/test');
const fixture = JSON.parse(execFileSync(process.argv[3], ['-c', `
import json
from services.control_plane.bff.meetings.test_client_execution_state import anonymous_reference_meeting
from services.control_plane.bff.meetings.client import shape_meeting_detail
raw = anonymous_reference_meeting()
print(json.dumps({role: shape_meeting_detail(raw, is_operator=role=='operator', caller_user_id='reader', snapshot_at='t') for role in ('viewer','operator')}))
`], {encoding: 'utf8'}));
const bundle = await build({
  absWorkingDir: frontend, bundle: true, write: false, platform: 'browser', format: 'iife',
  alias: {'@': frontend + '/src'}, jsx: 'automatic',
  define: {'process.env.NODE_ENV': '"test"', 'import.meta.env': JSON.stringify({MODE:'test', DEV:false, VITE_BFF_MODE:'live', VITE_BFF_FALLBACK:'strict', VITE_BFF_REAL_WRITES:'false'})},
  stdin: {resolveDir: frontend, sourcefile: 'anonymous-reference-read.js', contents: `
import React from 'react';
import {createRoot} from 'react-dom/client';
import {MemoryRouter} from 'react-router-dom';
import {I18nextProvider} from 'react-i18next';
import i18n from './src/i18n';
import {normalizeMeetingAction} from './src/lib/bff-v1/meetings';
import {MeetingActionRow} from './src/management/pages/meetings/MeetingActionCards';
window.renderRead = async (meeting, language) => {
  await i18n.changeLanguage(language);
  const action = normalizeMeetingAction(meeting.actions[0]);
  window.normalizedRead = action;
  window.readRoot ||= createRoot(document.getElementById('root'));
  window.readRoot.render(React.createElement(I18nextProvider, {i18n},
    React.createElement(MemoryRouter, null, React.createElement('ul', null,
      React.createElement(MeetingActionRow, {action, meeting})))));
};
`},
});
const browser = await chromium.launch({headless:true});
const results = [];
try {
  const page = await browser.newPage();
  const errors = [];
  let requests = 0;
  page.on('pageerror', error => errors.push(String(error)));
  await page.route('**/*', route => { requests++; return route.abort(); });
  await page.route('http://projection.local/', route => route.fulfill({contentType:'text/html', body:'<div id="root"></div>'}));
  await page.goto('http://projection.local/');
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  assert.deepEqual(errors, []);
  for (const language of ['en-US','zh-TW']) for (const role of ['viewer','operator']) {
    const meeting = fixture[role];
    await page.evaluate(async ({meeting, language}) => window.renderRead(meeting, language), {meeting, language});
    const card = page.getByTestId('meeting-action-rt-action-synthetic');
    await card.waitFor();
    const expected = role === 'viewer' ? 'Next MT-1 pool evolution review for #?.' : meeting.actions[0].next_review;
    await page.waitForFunction(expected => document.querySelector('[data-testid="meeting-action-technical"]')?.textContent.includes(expected), expected);
    await card.getByTestId('meeting-action-technical').evaluate(node => node.open = true);
    const text = await card.textContent();
    assert(text.includes('rt-action-synthetic') && text.includes('pool evolution'), 'ticket/review lost');
    if (role === 'viewer') {
      assert(!text.includes('persona-synthetic-chair'), 'identity in visible or technical text');
      assert(!JSON.stringify(meeting.actions[0]).includes('pool:persona-synthetic-chair:v7'), 'actor source ref survived');
    } else {
      assert(text.includes('persona-synthetic-chair'), 'operator source identity lost');
    }
    const links = await card.locator('a').evaluateAll(nodes => nodes.map(node => node.getAttribute('href')));
    assert(links.includes('/management/evidence/evidence-safe'), 'permitted evidence target lost');
    assert(links.includes('/management/human-inbox/meeting_action%3Art-action-synthetic'), 'original ticket link lost');
    if (role === 'viewer') assert(links.every(link => !link.includes('persona-synthetic-chair')), 'actor link survived');
    results.push({role,language,technicalDetailsOpened:true,reviewRetained:true,evidenceTargetRetained:true,ticketTargetRetained:true});
  }
  assert.deepEqual(errors, []);
  assert.equal(requests, 0);
  console.log(JSON.stringify({frontendCommit:execFileSync('git',['-C',frontend,'rev-parse','HEAD'],{encoding:'utf8'}).trim(),results,productRequests:requests,browserErrors:errors}, null, 2));
} finally {
  await browser.close();
}
