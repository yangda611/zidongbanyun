import assert from 'node:assert/strict';
import { File } from 'node:buffer';
import { test } from 'node:test';
import { api } from '../src/api.js';

test('screenshot URLs use the encoded basename of Windows and POSIX paths', () => {
  const filename = '任务 #13.png';
  const expected = `/api/tasks/screenshots/${encodeURIComponent(filename)}`;
  assert.equal(api.screenshotUrl(`D:\\data\\screenshots\\${filename}`), expected);
  assert.equal(api.screenshotUrl(`/data/screenshots/${filename}`), expected);
  assert.equal(api.screenshotUrl(filename), expected);
  assert.equal(api.screenshotUrl(undefined), '');
  assert.equal(api.screenshotUrl('/data/screenshots/'), '');
  assert.equal(api.screenshotUrl('..'), '');
});

test('custom PiP upload posts the selected file and returns the backend presets', async (t) => {
  const file = new File(['video'], 'custom.mp4', { type: 'video/mp4' });
  const result = { filename: 'custom.mp4', preset: 'custom', pip_presets: ['auto', 'custom'] };
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/settings/upload-pip');
    assert.equal(options.method, 'POST');
    assert.ok(options.body instanceof FormData);
    assert.equal(options.body.get('file').name, file.name);
    return Response.json(result);
  });

  assert.deepEqual(await api.uploadCustomPip(file), result);
});
