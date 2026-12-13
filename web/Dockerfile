# ============================================================
# E-Commerce Agents — Frontend Dockerfile
# Multi-stage build: deps → build → runtime
# ============================================================

# deps and builder run on the build machine's own platform, never under QEMU: Node under
# emulation hits "Illegal instruction" and `pnpm install` then hangs until the job times out.
# The JavaScript output is the same for every target; native packages are handled in deps.
# The fallback is for the classic builder (`az acr build`), which leaves BUILDPLATFORM empty.
FROM --platform=${BUILDPLATFORM:-linux/amd64} node:26-alpine AS base

# Install pnpm (pin v10.x; v11 errors on ignored build scripts). Corepack is not bundled
# with Node 25+, so pnpm comes from npm.
RUN npm install -g pnpm@10.15.0

# ── Dependencies ─────────────────────────────────────────────
FROM base AS deps
WORKDIR /app
COPY package.json pnpm-lock.yaml ./
# Native packages (sharp) for both published architectures, whichever one this stage runs on.
RUN pnpm install --frozen-lockfile --ignore-scripts --cpu=x64 --cpu=arm64

# ── Build ────────────────────────────────────────────────────
FROM base AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

ENV NEXT_TELEMETRY_DISABLED=1
ENV CI=true

# No NEXT_PUBLIC_API_URL build arg. The browser calls this server's own origin
# and src/app/api/[...path]/route.ts forwards to ORCHESTRATOR_URL at runtime,
# so this image is not built against a particular backend. That is what lets
# one image be promoted from compose to Azure without a rebuild.
RUN pnpm build

# ── Runtime ──────────────────────────────────────────────────
# The target platform's image. Nothing here runs Node at build time.
FROM node:26-alpine AS runner
WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1

RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs

COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs

EXPOSE 3000

ENV PORT=3000
ENV HOSTNAME="0.0.0.0"

# Where the server-side /api/* proxy forwards to. Override per environment:
# a compose service name locally, an internal FQDN on Container Apps.
ENV ORCHESTRATOR_URL="http://localhost:8080"

CMD ["node", "server.js"]
