const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const withPython = require('./withPython');

const appId = 'com.sheepliu712.agentluolite';
const template = `react {
    entryFile = file("index.js")
}
android {
    defaultConfig {
        minSdkVersion 24
    }
    signingConfigs {
        debug {}
    }
    buildTypes {
        release {
            signingConfig signingConfigs.debug
        }
    }
}`;

test('旧工程在主应用和技术验证包之间切换后仍按各自证书签名', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'lite-android-'));
  t.after(() => fs.rmdirSync(root));
  async function generate(id, contents) {
    const config = withPython({android: {package: id}});
    const result = await config.mods.android.appBuildGradle({
      ...config, modRequest: {platformProjectRoot: root}, modResults: {contents},
    });
    return result.modResults.contents;
  }

  const clean = await generate(appId, template);
  const previous = template.replace('debug {}', 'liteRelease { keyAlias "agentluo-lite" }\n        debug {}');
  const upgraded = await generate(appId, previous);
  assert.equal(upgraded, clean);
  assert.match(clean, /gradle\.gradleUserHomeDir/);
  assert.match(clean, /cppFlags .*?-ffile-prefix-map/);
  assert.equal((clean.match(/-ffile-prefix-map/g) || []).length, 1);
  assert.match(upgraded, /keyAlias .*LITE_TEST_SIGNING.*"agentluo-lite-test" : "agentluo-lite"/);
  assert.match(upgraded, /signingConfig signingConfigs\.liteRelease/);
  const probe = await generate(appId + '.probe', upgraded);
  assert.match(probe, /signingConfig signingConfigs\.debug/);
  assert.equal(await generate(appId, probe), clean);
});
