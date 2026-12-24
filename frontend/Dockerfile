# Stage 1 — build the React app
FROM node:20-slim AS builder
WORKDIR /app
ARG VITE_TASK_POLL_INTERVAL_MS=2000
ARG APP_VERSION=""
ENV VITE_TASK_POLL_INTERVAL_MS=${VITE_TASK_POLL_INTERVAL_MS}
ENV VITE_APP_VERSION=${APP_VERSION}
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build

# Stage 2 — serve with unprivileged nginx (runs as UID 101, listens on 8080)
FROM nginxinc/nginx-unprivileged:alpine
USER root
# gettext provides envsubst for the startup config generation below. The
# runtime writes rendered config to /etc/nginx/conf.d and nginx needs
# /var/cache/nginx, /var/run and /tmp writable (all emptyDir-mounted in the
# Helm chart when the root filesystem is read-only).
RUN apk add --no-cache gettext && \
    chown -R 101:101 /etc/nginx/conf.d /var/cache/nginx /var/run /tmp
USER 101
COPY --from=builder /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/templates/default.conf.template
EXPOSE 8080
CMD ["/bin/sh", "-c", "if [ \"${NGINX_ACCESS_LOG:-0}\" = \"1\" ]; then ACCESS_LOG_DIRECTIVE='access_log /var/log/nginx/access.log main;'; else ACCESS_LOG_DIRECTIVE='access_log off;'; fi; BACKEND_HOST=\"${BACKEND_HOST:-backend:8000}\"; if [ \"${MCP_PROXY_ENABLED:-0}\" = \"1\" ]; then MCP_PROXY_BLOCK=$(printf 'location /mcp {\n        proxy_pass         http://%s/mcp;\n        proxy_http_version 1.1;\n        proxy_buffering    off;\n        proxy_cache        off;\n        proxy_set_header   Host              $host;\n        proxy_set_header   X-Real-IP         $remote_addr;\n        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;\n        proxy_set_header   X-Forwarded-Proto $proxy_x_forwarded_proto;\n        proxy_set_header   X-Forwarded-Host  $proxy_x_forwarded_host;\n        proxy_read_timeout 300s;\n        proxy_connect_timeout 10s;\n    }' \"$BACKEND_HOST\"); else MCP_PROXY_BLOCK=''; fi; export ACCESS_LOG_DIRECTIVE BACKEND_HOST MCP_PROXY_BLOCK; envsubst '$ACCESS_LOG_DIRECTIVE $BACKEND_HOST $MCP_PROXY_BLOCK' < /etc/nginx/templates/default.conf.template > /etc/nginx/conf.d/default.conf; exec nginx -g 'daemon off;'"]
