# syntax=docker/dockerfile:1
ARG NODE_IMAGE=node:24-bookworm-slim
FROM ${NODE_IMAGE} AS build
WORKDIR /build/frontend
ENV NEXT_TELEMETRY_DISABLED=1 MLSTUDIO_STANDALONE_BUILD=1 NEXT_PUBLIC_API_BASE_URL=/api/v1
COPY frontend/package.json frontend/package-lock.json ./
COPY frontend/scripts ./scripts
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM ${NODE_IMAGE} AS runtime
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000
RUN groupadd --gid 10001 mlstudio && useradd --uid 10001 --gid 10001 --no-create-home mlstudio
COPY --from=build --chown=10001:10001 /build/frontend/.next/standalone ./
COPY --from=build --chown=10001:10001 /build/frontend/.next/static ./.next/static
COPY --from=build --chown=10001:10001 /build/frontend/public ./public
RUN mkdir -p .next/cache .next/server/route-cache && chown -R 10001:10001 .next
USER 10001:10001
EXPOSE 3000
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=6 \
    CMD ["node", "-e", "fetch('http://127.0.0.1:3000/',{signal:AbortSignal.timeout(3000)}).then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
CMD ["node", "server.js"]
