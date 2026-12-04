# syntax=docker/dockerfile:1
# AI Demo Studio shell. Build from the repository root on the release branch.
# The process inside listens on 127.0.0.1. This image publishes that on 0.0.0.0:9090.
# STUDIO_PREVIEW=1 serves the recorded libraries and does not start use-case stacks.

# Package engines accept Node >=22.18. .nvmrc prefers 24.
ARG NODE_IMAGE=node:22-slim
FROM ${NODE_IMAGE}

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build && mkdir -p /tmp/wrangler

ENV STUDIO_PREVIEW=1 \
    STUDIO_START_SERVICES=0 \
    STUDIO_PORT=4200 \
    FRONTEND_PORT=4201 \
    LISTEN_PORT=9090 \
    WRANGLER_LOG_PATH=/tmp/wrangler/wrangler.log

EXPOSE 9090

COPY <<'EOF' /usr/local/bin/studio-entry.mjs
import { spawn } from "node:child_process";
import http from "node:http";

const studioPort = process.env.STUDIO_PORT || "4200";
const listenPort = Number(process.env.LISTEN_PORT || 9090);
const child = spawn(process.execPath, ["scripts/start-studio.mjs"], {
  stdio: "inherit",
  env: process.env,
});

const proxy = http.createServer((request, response) => {
  const upstream = http.request(
    {
      hostname: "127.0.0.1",
      port: studioPort,
      path: request.url,
      method: request.method,
      headers: request.headers,
    },
    (incoming) => {
      response.writeHead(incoming.statusCode ?? 502, incoming.headers);
      incoming.pipe(response);
    },
  );
  upstream.on("error", () => {
    if (response.headersSent) {
      response.destroy();
      return;
    }
    response.writeHead(502, { "content-type": "text/plain; charset=utf-8" });
    response.end("studio starting\n");
  });
  request.pipe(upstream);
});

proxy.listen(listenPort, "0.0.0.0");

function stop() {
  child.kill("SIGTERM");
  proxy.close();
}

process.on("SIGTERM", stop);
process.on("SIGINT", stop);
child.on("exit", (code) => {
  proxy.close();
  process.exit(code ?? 1);
});
EOF

CMD ["node", "/usr/local/bin/studio-entry.mjs"]
