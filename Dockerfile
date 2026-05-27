# syntax=docker/dockerfile:1
# Official tags use "slim-bookworm", not "bookworm-slim".
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
  && apt-get install -y --no-install-recommends curl ca-certificates unzip groff less \
  && rm -rf /var/lib/apt/lists/*

ARG TARGETARCH
RUN set -eux; \
  if [ "$TARGETARCH" = "arm64" ]; then AWS_ARCH="aarch64"; SM_UBUNTU="ubuntu_arm64"; \
  else AWS_ARCH="x86_64"; SM_UBUNTU="ubuntu_64bit"; fi; \
  curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-${AWS_ARCH}.zip" -o /tmp/awscliv2.zip; \
  unzip -q /tmp/awscliv2.zip -d /tmp; \
  /tmp/aws/install; \
  rm -rf /tmp/aws /tmp/awscliv2.zip; \
  curl -fsSL "https://s3.amazonaws.com/session-manager-downloads/plugin/latest/${SM_UBUNTU}/session-manager-plugin.deb" -o /tmp/smp.deb; \
  apt-get update; \
  apt-get install -y --no-install-recommends /tmp/smp.deb; \
  rm -f /tmp/smp.deb; \
  rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
