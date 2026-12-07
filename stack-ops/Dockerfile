FROM python:3.12-alpine
RUN apk add --no-cache docker-cli docker-cli-compose
WORKDIR /app
COPY stack_ops.py services.json ./
# Baked fallback for _load_conf — survives a poisoned/empty bind mount of
# services.json after a Docker Desktop engine restart.
COPY services.json services.default.json
EXPOSE 8787
CMD ["python", "-u", "stack_ops.py"]
