# syntax=docker/dockerfile:1

# ---- Stage 1: Base ----
ARG APP_BASE_IMAGE=node:22-alpine
FROM ${APP_BASE_IMAGE} AS base

ARG ALPINE_MIRROR=""
ARG NPM_REGISTRY=""

RUN if [ -n "$ALPINE_MIRROR" ] && command -v apk >/dev/null; then \
      sed -i "s|dl-cdn.alpinelinux.org|$ALPINE_MIRROR|g" /etc/apk/repositories; \
    fi && \
    if command -v apk >/dev/null; then apk add --no-cache libc6-compat; fi

RUN npm_registry="$NPM_REGISTRY"; \
    while [ "${npm_registry%/}" != "$npm_registry" ]; do \
      npm_registry="${npm_registry%/}"; \
    done; \
    if [ -n "$npm_registry" ]; then \
      export COREPACK_NPM_REGISTRY="$npm_registry"; \
    fi && \
    corepack enable && \
    corepack prepare pnpm@10.28.0 --activate

WORKDIR /app

# ---- Stage 2: Dependencies ----
FROM base AS deps

ARG NPM_REGISTRY

# Native build tools for sharp, @napi-rs/canvas
RUN if command -v apk >/dev/null; then \
      apk add --no-cache python3 build-base g++ cairo-dev pango-dev jpeg-dev giflib-dev librsvg-dev; \
    else \
      apt-get update && apt-get install -y --no-install-recommends \
        python3 build-essential pkg-config libcairo2-dev libpango1.0-dev libjpeg-dev libgif-dev librsvg2-dev && \
      rm -rf /var/lib/apt/lists/*; \
    fi

COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY packages/ ./packages/
COPY scripts/ ./scripts/

RUN --mount=type=cache,id=pnpm-store,target=/root/.local/share/pnpm/store \
    npm_registry="$NPM_REGISTRY"; \
    while [ "${npm_registry%/}" != "$npm_registry" ]; do \
      npm_registry="${npm_registry%/}"; \
    done; \
    if [ -n "$npm_registry" ]; then \
      pnpm config set registry "$npm_registry"; \
    fi && \
    pnpm install --frozen-lockfile

# ---- Stage 3: Builder ----
FROM base AS builder

ARG ALLOWED_FRAME_ANCESTORS
ARG NEXT_PUBLIC_PERSISTENCE
ARG NEXT_PUBLIC_PERSISTENCE_TOKEN
ARG NEXT_PUBLIC_PRO_WORKBENCH_ENABLED
ARG NEXT_PUBLIC_MAIC_EDITOR_ENABLED
ARG NEXT_PUBLIC_FEATURE_COURSE_NARRATION_SWITCHING
ARG NEXT_PUBLIC_MAIC_EDITOR_RENDERER_ENABLED
ARG NEXT_PUBLIC_MAIC_PLAYBACK_RENDERER_ENABLED
ARG NEXT_PUBLIC_PI_CHAT_ENABLED
ARG NEXT_PUBLIC_COURSEWARE_REFERENCE_ENABLED
ARG NEXT_PUBLIC_SHOW_VOCATIONAL_TEST_UI
ARG NEXT_PUBLIC_ENABLE_VIDEO_EXPORT
ARG NEXT_PUBLIC_VIDEO_EXPORT_BURN_IN_CAPTIONS
ARG NEXT_PUBLIC_VIDEO_EXPORT_CTA_DESTINATION
ARG NEXT_PUBLIC_ENABLE_PPTX_IMPORT
ARG NEXT_PUBLIC_FEATURE_GENERATED_CLASSROOM_AGENTS
ARG NEXT_PUBLIC_FEATURE_COMPANION_SELECTOR
ARG NEXT_PUBLIC_FEATURE_CLASSROOM_CHAT
ARG NEXT_PUBLIC_FEATURE_VOICE_CLONING
ARG NEXT_PUBLIC_FEATURE_STATIC_VOICE
ARG NEXT_PUBLIC_FEATURE_PROMPT_PERSONALIZATION
ARG NEXT_PUBLIC_FEATURE_WEB_SEARCH
ARG NEXT_PUBLIC_FEATURE_CLASSROOM_IMPORT
ARG NEXT_PUBLIC_FEATURE_WHITEBOARD
ARG NEXT_PUBLIC_FEATURE_INTERACTIVE_SCENES
ARG NEXT_PUBLIC_FEATURE_DETERMINISTIC_INTERACTIVES=true
ARG NEXT_PUBLIC_FEATURE_DISCUSSION_SCENES
ARG NEXT_PUBLIC_FEATURE_WORKSPACE_SCENES
ARG NEXT_PUBLIC_FEATURE_FLOW_SCENES
ARG NEXT_PUBLIC_INTERACTIVE_CAPABILITY_TRACE
ARG NEXT_PUBLIC_VIDEO_SPOTLIGHT_PARITY_TRACE
ENV ALLOWED_FRAME_ANCESTORS=$ALLOWED_FRAME_ANCESTORS
ENV NEXT_PUBLIC_PERSISTENCE=$NEXT_PUBLIC_PERSISTENCE
ENV NEXT_PUBLIC_PERSISTENCE_TOKEN=$NEXT_PUBLIC_PERSISTENCE_TOKEN
ENV NEXT_PUBLIC_PRO_WORKBENCH_ENABLED=$NEXT_PUBLIC_PRO_WORKBENCH_ENABLED
ENV NEXT_PUBLIC_MAIC_EDITOR_ENABLED=$NEXT_PUBLIC_MAIC_EDITOR_ENABLED
ENV NEXT_PUBLIC_FEATURE_COURSE_NARRATION_SWITCHING=$NEXT_PUBLIC_FEATURE_COURSE_NARRATION_SWITCHING
ENV NEXT_PUBLIC_MAIC_EDITOR_RENDERER_ENABLED=$NEXT_PUBLIC_MAIC_EDITOR_RENDERER_ENABLED
ENV NEXT_PUBLIC_MAIC_PLAYBACK_RENDERER_ENABLED=$NEXT_PUBLIC_MAIC_PLAYBACK_RENDERER_ENABLED
ENV NEXT_PUBLIC_PI_CHAT_ENABLED=$NEXT_PUBLIC_PI_CHAT_ENABLED
ENV NEXT_PUBLIC_COURSEWARE_REFERENCE_ENABLED=$NEXT_PUBLIC_COURSEWARE_REFERENCE_ENABLED
ENV NEXT_PUBLIC_SHOW_VOCATIONAL_TEST_UI=$NEXT_PUBLIC_SHOW_VOCATIONAL_TEST_UI
ENV NEXT_PUBLIC_ENABLE_VIDEO_EXPORT=$NEXT_PUBLIC_ENABLE_VIDEO_EXPORT
ENV NEXT_PUBLIC_VIDEO_EXPORT_BURN_IN_CAPTIONS=$NEXT_PUBLIC_VIDEO_EXPORT_BURN_IN_CAPTIONS
ENV NEXT_PUBLIC_VIDEO_EXPORT_CTA_DESTINATION=$NEXT_PUBLIC_VIDEO_EXPORT_CTA_DESTINATION
ENV NEXT_PUBLIC_ENABLE_PPTX_IMPORT=$NEXT_PUBLIC_ENABLE_PPTX_IMPORT
ENV NEXT_PUBLIC_FEATURE_GENERATED_CLASSROOM_AGENTS=$NEXT_PUBLIC_FEATURE_GENERATED_CLASSROOM_AGENTS
ENV NEXT_PUBLIC_FEATURE_COMPANION_SELECTOR=$NEXT_PUBLIC_FEATURE_COMPANION_SELECTOR
ENV NEXT_PUBLIC_FEATURE_CLASSROOM_CHAT=$NEXT_PUBLIC_FEATURE_CLASSROOM_CHAT
ENV NEXT_PUBLIC_FEATURE_VOICE_CLONING=$NEXT_PUBLIC_FEATURE_VOICE_CLONING
ENV NEXT_PUBLIC_FEATURE_STATIC_VOICE=$NEXT_PUBLIC_FEATURE_STATIC_VOICE
ENV NEXT_PUBLIC_FEATURE_PROMPT_PERSONALIZATION=$NEXT_PUBLIC_FEATURE_PROMPT_PERSONALIZATION
ENV NEXT_PUBLIC_FEATURE_WEB_SEARCH=$NEXT_PUBLIC_FEATURE_WEB_SEARCH
ENV NEXT_PUBLIC_FEATURE_CLASSROOM_IMPORT=$NEXT_PUBLIC_FEATURE_CLASSROOM_IMPORT
ENV NEXT_PUBLIC_FEATURE_WHITEBOARD=$NEXT_PUBLIC_FEATURE_WHITEBOARD
ENV NEXT_PUBLIC_FEATURE_INTERACTIVE_SCENES=$NEXT_PUBLIC_FEATURE_INTERACTIVE_SCENES
ENV NEXT_PUBLIC_FEATURE_DETERMINISTIC_INTERACTIVES=$NEXT_PUBLIC_FEATURE_DETERMINISTIC_INTERACTIVES
ENV NEXT_PUBLIC_FEATURE_DISCUSSION_SCENES=$NEXT_PUBLIC_FEATURE_DISCUSSION_SCENES
ENV NEXT_PUBLIC_FEATURE_WORKSPACE_SCENES=$NEXT_PUBLIC_FEATURE_WORKSPACE_SCENES
ENV NEXT_PUBLIC_FEATURE_FLOW_SCENES=$NEXT_PUBLIC_FEATURE_FLOW_SCENES
ENV NEXT_PUBLIC_INTERACTIVE_CAPABILITY_TRACE=$NEXT_PUBLIC_INTERACTIVE_CAPABILITY_TRACE
ENV NEXT_PUBLIC_VIDEO_SPOTLIGHT_PARITY_TRACE=$NEXT_PUBLIC_VIDEO_SPOTLIGHT_PARITY_TRACE

COPY --from=deps /app/node_modules ./node_modules
COPY --from=deps /app/packages ./packages
COPY . .
COPY --from=deps /app/public/vendor ./public/vendor

RUN pnpm build

# Optional glibc app with the existing in-process enhancement worker.
# Build the standalone application with APP_BASE_IMAGE=node:22.22.3-bookworm-slim.
FROM docker.io/pytorch/pytorch:2.6.0-cuda12.4-cudnn9-devel@sha256:0cf3402e946b7c384ba943ee05c90b4c5a4a05227923921f2b0918c011cfaf56 AS runner-enhance
ARG NEXT_PUBLIC_ENABLE_VIDEO_EXPORT
LABEL org.sahaya.voice-instances="1" org.sahaya.enhancement="true" org.sahaya.video-export="${NEXT_PUBLIC_ENABLE_VIDEO_EXPORT}"
WORKDIR /app
ENV NODE_ENV=production HOSTNAME=0.0.0.0 PORT=3000 \
    RESEMBLE_ENHANCE_PYTHON=/opt/conda/bin/python \
    RESEMBLE_ENHANCE_RUN_DIR=/models/resemble-enhance \
    HOME=/home/nextjs
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl ffmpeg git wget libcairo2 libpango-1.0-0 libpangocairo-1.0-0 \
      libjpeg8 libgif7 librsvg2-2 libsndfile1 && rm -rf /var/lib/apt/lists/*
COPY services/resemble-enhance/requirements.txt services/resemble-enhance/container-constraints.txt /tmp/resemble/
RUN DS_BUILD_OPS=0 /opt/conda/bin/python -m pip install --no-cache-dir \
      -c /tmp/resemble/container-constraints.txt -r /tmp/resemble/requirements.txt && \
    /opt/conda/bin/python -m pip check
COPY --from=builder /usr/local/bin/node /usr/local/bin/node
RUN groupadd --gid 1001 nodejs && useradd --uid 1001 --gid 1001 --create-home nextjs && \
    install -d -o 1001 -g 1001 /app/data
COPY --from=builder /app/public ./public
COPY --from=builder --chown=1001:1001 /app/.next/standalone ./
COPY --from=builder --chown=1001:1001 /app/.next/static ./.next/static
COPY --chmod=0644 services/resemble-enhance/worker.py ./services/resemble-enhance/worker.py
USER 1001:1001
RUN test -r services/resemble-enhance/worker.py && node --version && /opt/conda/bin/python -c \
      'import torch, torchaudio; from resemble_enhance.enhancer.inference import load_enhancer'
EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=10 \
  CMD wget -q -O /dev/null http://127.0.0.1:3000/api/health || exit 1
CMD ["node", "server.js"]

# ---- Standard Alpine runner ----
FROM node:22-alpine AS runner
ARG NEXT_PUBLIC_ENABLE_VIDEO_EXPORT
LABEL org.sahaya.voice-instances="1" org.sahaya.enhancement="false" org.sahaya.video-export="${NEXT_PUBLIC_ENABLE_VIDEO_EXPORT}"

ARG ALPINE_MIRROR=""

WORKDIR /app

ENV NODE_ENV=production
ENV HOSTNAME=0.0.0.0
ENV PORT=3000

RUN if [ -n "$ALPINE_MIRROR" ]; then \
      cp /etc/apk/repositories /tmp/apk.repositories; \
      sed -i "s|dl-cdn.alpinelinux.org|$ALPINE_MIRROR|g" /etc/apk/repositories; \
    fi && \
    apk add --no-cache libc6-compat cairo pango jpeg giflib librsvg ffmpeg && \
    if [ -n "$ALPINE_MIRROR" ]; then \
      mv /tmp/apk.repositories /etc/apk/repositories; \
    fi

RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs && \
    mkdir -p /app/data && \
    chown -R nextjs:nodejs /app/data

COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs

EXPOSE 3000

HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=10 \
  CMD wget -q -O /dev/null http://127.0.0.1:3000/api/health || exit 1

CMD ["node", "server.js"]
