import { existsSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { isManagedCallerPiBaseUrl } from "./caller-auth.mjs";
import { protectPrivateFile } from "./file-security.mjs";
import { PORTS } from "./paths.mjs";

// 仅用于恢复旧版在 Pi models.json 中写入的 OpenAI 端点。

export function piAgentDir() {
  return (
    process.env.PI_CODING_AGENT_DIR?.trim() || path.join(os.homedir(), ".pi", "agent")
  );
}

export function piModelsPath() {
  return path.join(piAgentDir(), "models.json");
}

function readModelsFile() {
  const file = piModelsPath();
  if (!existsSync(file)) return {};
  const text = readFileSync(file, "utf8");
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new Error(`无法解析 ${file}：JSON 无效。`);
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(`无法解析 ${file}：顶层必须是 JSON 对象。`);
  }
  return parsed;
}

function writeModelsFile(value) {
  const file = piModelsPath();
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.tmp.${process.pid}`;
  writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`, {
    encoding: "utf8",
    mode: 0o600,
  });
  try {
    // models.json 同时承载用户自己的 provider 密钥与带 secret 的本地
    // router URL，写入后立即收紧到仅当前用户可读。
    protectPrivateFile(temporary);
    renameSync(temporary, file);
    protectPrivateFile(file);
  } catch (error) {
    if (existsSync(temporary)) unlinkSync(temporary);
    throw error;
  }
}

function deleteModelsFileIfEmpty(value) {
  if (Object.keys(value).length > 0) return false;
  try {
    unlinkSync(piModelsPath());
    return true;
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    return false;
  }
}

export function disablePiConfig() {
  const file = piModelsPath();
  if (!existsSync(file)) return { path: file, changed: false, managed: false };
  const models = readModelsFile();
  const openai = models.providers?.openai;
  const existing = openai?.baseUrl;
  if (typeof existing !== "string" || !isManagedCallerPiBaseUrl(existing, PORTS.router)) {
    return { path: file, changed: false, managed: false };
  }
  delete openai.baseUrl;
  if (Object.keys(openai).length === 0) {
    delete models.providers.openai;
    // Pi 要求保留下来的 models.json 始终包含 providers 对象。
    if (Object.keys(models.providers).length === 0 && Object.keys(models).length === 1) {
      delete models.providers;
    }
  }
  if (deleteModelsFileIfEmpty(models)) return { path: file, changed: true, managed: true };
  writeModelsFile(models);
  return { path: file, changed: true, managed: true };
}

export function piConfigStatus() {
  const file = piModelsPath();
  const base = { retired: true, configured: false, managed: false, path: file };
  if (!existsSync(file)) return base;
  let models;
  try {
    models = readModelsFile();
  } catch (error) {
    return { ...base, configured: true, error: error instanceof Error ? error.message : String(error) };
  }
  const existing = models.providers?.openai?.baseUrl;
  if (typeof existing !== "string" || !existing) return base;
  return {
    ...base,
    configured: true,
    managed: isManagedCallerPiBaseUrl(existing, PORTS.router),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2).filter((argument) => argument !== "--json");
  const command = args[0] || "status";
  const jsonOutput = process.argv.slice(2).includes("--json");
  if (command === "enable") {
    console.error("Pi 路由已退役。如需移除旧的 Pi 接入配置，请运行 pi disable。");
    process.exitCode = 2;
  } else if (args.length > 1 || !["disable", "status"].includes(command)) {
    console.error("用法：pi disable|status [--json]（旧配置恢复）");
    process.exitCode = 2;
  } else {
    try {
      if (command === "disable") {
        const result = disablePiConfig();
        if (jsonOutput) process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
        else console.log(result.changed ? "Pi models.json 已恢复默认 OpenAI 端点。" : "Pi models.json 未由本路由器管理，保持不变。");
      } else {
        const status = piConfigStatus();
        if (jsonOutput) process.stdout.write(`${JSON.stringify(status, null, 2)}\n`);
        else {
          console.log(
            `Pi 路由已退役。models.json：${status.managed ? "存在旧 Router 端点，可运行 pi disable 移除" : status.configured ? "存在用户自有配置" : "未配置端点"}。`,
          );
          if (status.error) console.log(`  ${status.error}`);
        }
      }
    } catch (error) {
      console.error(error instanceof Error ? error.message : String(error));
      process.exitCode = 1;
    }
  }
}
