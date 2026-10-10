# Ubuntu 26.04 LTS (Python 3.14) 기반.
# Rocky Linux 이미지는 Dockerfile.rocky 를 쓴다. 둘 다 같은 requirements.txt 핀을 설치한다.
#
#   docker build -t mndrag:ubuntu .
#   docker build -t mndrag:ubuntu --build-arg INSTALL_BROWSER=0 .     # 수집 안 할 때(이미지 ~400MB 절약)
#   docker build -t mndrag:ubuntu --build-arg INSTALL_LIBREOFFICE=1 . # HWP/Office → PDF (+약 1GB)
#
# 실행은 docker-compose.yml 을 권장한다. data/·dataset/·vectordb/ 는 반드시 volume 으로 붙인다.

FROM ubuntu:26.04

# 수집(crawler)을 안 하면 0 으로 두어 Chromium 과 X/GTK 라이브러리를 생략한다.
ARG INSTALL_BROWSER=1
# HWP/Office → PDF 변환(rag.convert_office_to_pdf). 없어도 원본 다운로드는 된다.
ARG INSTALL_LIBREOFFICE=0
# 1 이면 pytest/reportlab 까지 넣어 컨테이너 안에서 tests/ 를 돌릴 수 있다.
ARG INSTALL_DEV=0

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    # bind mount 소유자와 맞추려고 임의의 uid 로 띄울 수 있다(docker-compose.yml 의 user:).
    # 그 uid 는 /etc/passwd 에 없어 HOME 이 비므로 캐시 경로를 미리 고정한다.
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache

# Ubuntu 24.04+ 는 time_t 64bit 전환으로 일부 런타임 패키지에 t64 접미사가 붙는다.
# 아래 목록은 Chromium 이 ldd 로 실제 요구하는 것만 담았다(gtk3 전체는 필요 없다).
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        python3 python3-venv python3-dev \
        build-essential ca-certificates; \
    if [ "$INSTALL_BROWSER" = "1" ]; then \
        apt-get install -y --no-install-recommends \
            libasound2t64 libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0t64 \
            libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 \
            libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
            libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 libexpat1 \
            fonts-liberation fonts-noto-cjk; \
    fi; \
    if [ "$INSTALL_LIBREOFFICE" = "1" ]; then \
        apt-get install -y --no-install-recommends \
            libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress; \
    fi; \
    rm -rf /var/lib/apt/lists/*

# Ubuntu 26.04 는 PEP 668 로 시스템 python 에 직접 설치할 수 없다. venv 를 쓴다.
RUN python3 -m venv "$VIRTUAL_ENV" && pip install --upgrade pip wheel

# 의존성을 먼저 깔아 캐시를 살린다. requirements*.txt 가 안 바뀌면 이 레이어는 재사용된다.
COPY requirements.txt requirements-dev.txt ./
RUN if [ "$INSTALL_DEV" = "1" ]; then pip install -r requirements-dev.txt; \
    else pip install -r requirements.txt; fi

# 브라우저는 /opt 에 두어 비 root 사용자도 읽을 수 있게 한다.
RUN set -eux; \
    if [ "$INSTALL_BROWSER" = "1" ]; then \
        playwright install chromium; \
        chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH"; \
    fi

WORKDIR /app
COPY . .

# 산출물 폴더는 volume 마운트 전제. 마운트가 없을 때도 쓰기 가능해야 한다.
# a+rX/a+rwX 를 주는 이유: compose 가 호스트 uid 로 컨테이너를 띄워도(bind mount 권한 때문)
# 코드를 읽고 산출물을 쓸 수 있어야 한다.
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/data/runs /app/dataset /app/vectordb /app/eval \
    && chown -R app:app /app \
    && chmod -R a+rX /app \
    && chmod -R a+rwX /app/data /app/dataset /app/vectordb /app/eval /tmp
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
