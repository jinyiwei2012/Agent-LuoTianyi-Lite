const fs = require('node:fs');
const path = require('node:path');
const {withProjectBuildGradle, withAppBuildGradle} = require('expo/config-plugins');

// 生成的工程只保留环境变量名。正式版没有签名凭据时不能沿用开发证书。
const signing = `        liteRelease {
            def store = System.getenv("LITE_SIGNING_STORE")
            if (store) storeFile file(store)
            storePassword System.getenv("LITE_SIGNING_PASSWORD")
            keyAlias (System.getenv("LITE_TEST_SIGNING") == "1" ? "agentluo-lite-test" : "agentluo-lite")
            keyPassword System.getenv("LITE_SIGNING_PASSWORD")
            storeType "PKCS12"
        }`;

module.exports = config => {
  config = withProjectBuildGradle(config, result => {
    const file = result.modResults;
    if (!file.contents.includes('com.chaquo.python:gradle:')) {
      file.contents = file.contents.replace(/dependencies\s*\{/, "$&\n    classpath('com.chaquo.python:gradle:17.2.0')");
    }
    if (!file.contents.includes('com.chaquo.python:gradle:17.2.0')) throw Error('Chaquopy plugin missing');
    return result;
  });

  return withAppBuildGradle(config, result => {
    // React Native 只检查依赖锁文件，切换包名时不会主动更新这个缓存。
    const cache = path.join(result.modRequest.platformProjectRoot, 'build/generated/autolinking/autolinking.json');
    fs.rmSync(cache, {force:true});

    const file = result.modResults;
    // React Native 头文件中的 __FILE__ 会把构建机的绝对路径写入发布版原生库。
    // 在 Gradle 执行时取路径，预生成的工程可换目录复用。
    const pathMap = `        externalNativeBuild {
            cmake {
                [gradle.gradleUserHomeDir, rootDir.parentFile].each { dir ->
                    def prefix = dir.absolutePath.replace(File.separator, '/')
                    cppFlags '"-ffile-prefix-map=' + prefix + '=."'
                }
            }
        }`;
    if (!file.contents.includes(pathMap)) {
      if (!/^\s*defaultConfig\s*\{/m.test(file.contents)) throw Error('无法识别 Android 默认配置');
      file.contents = file.contents.replace(/^\s*defaultConfig\s*\{/m, match => match+'\n'+pathMap);
    }
    // Metro 会收集条件 require 的两端。直接选择原生构建入口，让验证页不进入正式 JS 包。
    const probeEntry = '    if (System.getenv("LITE_VARIANT") == "probe") entryFile = file("../../index.probe.js")';
    if (!file.contents.includes(probeEntry)) {
      if (!/^ +entryFile = file\(.+$/m.test(file.contents)) throw Error('无法识别 React Native 入口');
      file.contents = file.contents.replace(/^ +entryFile = file\(.+$/m, line => line+'\n'+probeEntry);
    }
    if (file.contents.includes('liteRelease {')) {
      // Expo 默认复用 android/，旧工程仍写死正式签名别名。
      file.contents = file.contents.replace(/^ +liteRelease \{[^{}]*\}/m, signing);
    } else {
      file.contents = file.contents.replace(/signingConfigs\s*\{/, match => match+'\n'+signing);
    }
    const releaseSigning = /(\brelease\s*\{\s*(?:\/\/[^\n]*\n\s*)*signingConfig signingConfigs\.)(debug|liteRelease)\b/;
    const developer = ['com.sheepliu712.agentluolite.probe','com.sheepliu712.agentluolite.qa']
      .includes(result.android.package);
    if (!file.contents.includes(signing) || !releaseSigning.test(file.contents)) {
      throw Error('无法识别 Android 签名配置，请检查 Expo 工程模板');
    }
    file.contents = file.contents.replace(releaseSigning, '$1'+(developer ? 'debug' : 'liteRelease'));
    return result;
  });
};
