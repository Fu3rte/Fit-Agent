import { spawn, spawnSync } from "node:child_process";

const MAX_TIMEOUT_SECONDS = 300;
const argv = process.argv.slice(2);

if (argv.length < 2) {
    process.stderr.write(
        "用法: node scripts/run-with-timeout.mjs <timeoutSec> <cmd> [args...]\n",
    );
    process.exit(2);
}

const [timeoutRaw, cmd, ...args] = argv;
const timeoutSec = Number(timeoutRaw);

if (
    timeoutRaw.trim() === "" ||
    !Number.isFinite(timeoutSec) ||
    timeoutSec <= 0 ||
    timeoutSec > MAX_TIMEOUT_SECONDS
) {
    process.stderr.write(
        `timeout=${timeoutRaw} 超出允许范围 (0, ${MAX_TIMEOUT_SECONDS}]\n`,
    );
    process.exit(2);
}

const child = spawn(cmd, args, {
    stdio: "inherit",
    shell: process.platform === "win32",
    detached: process.platform !== "win32",
});

let timedOut = false;

function killTree() {
    if (!child.pid) {
        return;
    }
    if (process.platform === "win32") {
        spawnSync("taskkill", ["/F", "/T", "/PID", String(child.pid)], {
            stdio: "ignore",
            timeout: 10_000,
        });
        return;
    }
    try {
        process.kill(-child.pid, "SIGKILL");
    } catch {
        child.kill("SIGKILL");
    }
}

const timer = setTimeout(() => {
    timedOut = true;
    killTree();
    process.stderr.write(
        `命令执行超时（>${timeoutSec}s）：${[cmd, ...args].join(" ")}\n`,
    );
    process.exit(124);
}, timeoutSec * 1000);

child.on("error", (err) => {
    clearTimeout(timer);
    process.stderr.write(`命令启动失败：${err.message}\n`);
    process.exit(1);
});

child.on("close", (code) => {
    clearTimeout(timer);
    if (timedOut) {
        process.exit(124);
    }
    process.exit(code ?? 1);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
    process.on(signal, () => {
        clearTimeout(timer);
        killTree();
        process.exit(130);
    });
}
