import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const mobileDir = path.resolve(__dirname, "..");
const androidDir = path.join(mobileDir, "android");
const task = process.argv[2] || "assembleDebug";

const javaHome = process.env.AGENTCHAT_JAVA_HOME || process.env.JAVA_HOME || "";
const sdkRoot =
  process.env.AGENTCHAT_ANDROID_SDK ||
  process.env.ANDROID_HOME ||
  process.env.ANDROID_SDK_ROOT ||
  "";
const gradleHome = process.env.AGENTCHAT_GRADLE_HOME || process.env.GRADLE_USER_HOME || "";

const env = { ...process.env };
if (javaHome) {
  if (!fs.existsSync(javaHome)) {
    console.warn(`Warning: JAVA_HOME path does not exist: ${javaHome}`);
  } else {
    env.JAVA_HOME = javaHome;
    env.PATH = `${path.join(javaHome, "bin")}${path.delimiter}${env.PATH || ""}`;
  }
}
if (sdkRoot) {
  if (!fs.existsSync(sdkRoot)) {
    console.warn(`Warning: Android SDK path does not exist: ${sdkRoot}`);
  } else {
    env.ANDROID_HOME = sdkRoot;
    env.ANDROID_SDK_ROOT = sdkRoot;
  }
}
if (gradleHome) {
  fs.mkdirSync(gradleHome, { recursive: true });
  env.GRADLE_USER_HOME = gradleHome;
}

if (!env.ANDROID_HOME && !env.ANDROID_SDK_ROOT) {
  const localProps = path.join(androidDir, "local.properties");
  if (!fs.existsSync(localProps)) {
    console.error(
      "Android SDK not configured. Set ANDROID_HOME (or AGENTCHAT_ANDROID_SDK) or create mobile/android/local.properties with sdk.dir=..."
    );
    process.exit(1);
  }
}

const gradleArgs = [task, "--no-daemon"];
const extraOpts = [];
const proxyRaw = env.HTTPS_PROXY || env.https_proxy || env.HTTP_PROXY || env.http_proxy || "";
if (proxyRaw) {
  try {
    const u = new URL(proxyRaw);
    if (u.hostname && u.port) {
      extraOpts.push(
        `-Dhttp.proxyHost=${u.hostname}`,
        `-Dhttp.proxyPort=${u.port}`,
        `-Dhttps.proxyHost=${u.hostname}`,
        `-Dhttps.proxyPort=${u.port}`
      );
      if (env.NO_PROXY || env.no_proxy) {
        const nonProxy = String(env.NO_PROXY || env.no_proxy)
          .split(",")
          .map((s) => s.trim())
          .filter((s) => s && !s.includes(":"))
          .join("|");
        if (nonProxy) {
          extraOpts.push(`-Dhttp.nonProxyHosts=${nonProxy}`);
        }
      }
    }
  } catch {
    // Ignore malformed proxy env
  }
}
if (extraOpts.length) {
  env.JAVA_TOOL_OPTIONS = [env.JAVA_TOOL_OPTIONS || "", ...extraOpts].filter(Boolean).join(" ");
}

const gradlew = path.join(androidDir, process.platform === "win32" ? "gradlew.bat" : "gradlew");
if (!fs.existsSync(gradlew)) {
  console.error(`gradlew not found at ${gradlew}`);
  process.exit(1);
}

console.log(
  `Running Gradle task '${task}' with JAVA_HOME=${env.JAVA_HOME}, ANDROID_HOME=${env.ANDROID_HOME}, GRADLE_USER_HOME=${env.GRADLE_USER_HOME || "(default)"}`
);
const res = spawnSync(gradlew, gradleArgs, {
  cwd: androidDir,
  env,
  stdio: "inherit",
  shell: process.platform === "win32",
});
process.exit(res.status ?? 1);
