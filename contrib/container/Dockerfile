# The InvenTree dockerfile provides two build targets:
#
# production:
# - Required files are copied into the image
# - Runs InvenTree web server under gunicorn
#
# dev:
# - Expects source directories to be loaded as a run-time volume
# - Runs InvenTree web server under django development server
# - Monitors source files for any changes, and live-reloads server

# Base image last bumped 2026-06-16
FROM python:3.14.7-slim-trixie@sha256:cad9a2c871761c413caa6fdd6441c783451e740a48aaeba60ae62a8b53525ef6 AS inventree_base

# Build arguments for this image
ARG data_dir="data"
ARG NODE_VERSION=24.21.0

ENV PYTHONUNBUFFERED=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV INVOKE_RUN_SHELL="/bin/bash"

ENV INVENTREE_DOCKER="true"

# InvenTree paths
ENV INVENTREE_HOME="/home/inventree"
ENV INVENTREE_DATA_DIR="${INVENTREE_HOME}/${data_dir}"
ENV INVENTREE_STATIC_ROOT="${INVENTREE_DATA_DIR}/static"
ENV INVENTREE_MEDIA_ROOT="${INVENTREE_DATA_DIR}/media"
ENV INVENTREE_BACKUP_DIR="${INVENTREE_DATA_DIR}/backup"
ENV INVENTREE_PLUGIN_DIR="${INVENTREE_DATA_DIR}/plugins"

ENV INVENTREE_BACKEND_DIR="${INVENTREE_HOME}/src/backend"

# M1 (GR-26 / plan §9.7): tiktoken fetches its o200k_base vocabulary from the
# internet on first use. The builder stage warms this cache; the production
# stage inherits it through /root/.local, so a no-egress deployment never
# reaches out at runtime (asserted offline in .github/workflows/docker.yaml).
ENV TIKTOKEN_CACHE_DIR="/root/.local/share/tiktoken"
ENV MEM0_TELEMETRY="false"
ENV MEM0_DIR="/tmp/mem0"

# InvenTree configuration files
ENV INVENTREE_CONFIG_FILE="${INVENTREE_DATA_DIR}/config.yaml"
ENV INVENTREE_SECRET_KEY_FILE="${INVENTREE_DATA_DIR}/secret_key.txt"
ENV INVENTREE_OIDC_PRIVATE_KEY_FILE="${INVENTREE_DATA_DIR}/oidc.pem"
ENV INVENTREE_PLUGIN_FILE="${INVENTREE_DATA_DIR}/plugins.txt"

# Worker configuration (can be altered by user)
ENV INVENTREE_GUNICORN_WORKERS="4"
ENV INVENTREE_BACKGROUND_WORKERS="4"

# Default web server address:port
ENV INVENTREE_WEB_ADDR=0.0.0.0
ENV INVENTREE_WEB_PORT=8000

LABEL org.opencontainers.image.vendor="inventree" \
      org.opencontainers.image.title="InvenTree backend server" \
      org.opencontainers.image.description="InvenTree is the open-source inventory management system" \
      org.opencontainers.image.url="https://inventree.org" \
      org.opencontainers.image.documentation="https://docs.inventree.org" \
      org.opencontainers.image.source="https://github.com/inventree/InvenTree" \
      org.opencontainers.image.licenses="MIT"

# Install basic system level packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    git gettext libldap2 wget curl ssh \
    # Weasyprint requirements : https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#alpine-3-12
    weasyprint libpango-1.0-0 libcairo2 poppler-utils \
    # XML security runtime
    libxmlsec1t64-openssl \
    # Database client libraries
    postgresql-client mariadb-client \
    # font support
    fontconfig fonts-freefont-ttf fonts-terminus fonts-noto-core fonts-noto-cjk \
    # Video segmentation (attachment-RAG R4): ffmpeg + ffprobe
    ffmpeg \
    # Cleanup
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Remove heavy python packages installed by weasyprint (that we don't need)
RUN rm -rf /usr/lib/python3/dist-packages/numpy \
    && rm -rf /usr/lib/python3/dist-packages/scipy \
    && rm -rf /usr/lib/python3/dist-packages/sympy

EXPOSE 8000

# Fix invoke command path for InvenTree environment check
RUN python -m pip install --no-cache-dir -U invoke

RUN mkdir -p ${INVENTREE_HOME}
WORKDIR ${INVENTREE_HOME}

COPY contrib/container/requirements.txt base_requirements.txt

COPY tasks.py \
     src/backend/requirements.txt \
     contrib/container/gunicorn.conf.py \
     contrib/container/init.sh \
     ./
RUN chmod +x init.sh

ENTRYPOINT ["/bin/bash", "./init.sh"]

# Multi-stage build to compile project requirements
FROM inventree_base AS backend_dependencies

# Install backend build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    pkg-config build-essential \
    libldap2-dev libsasl2-dev libssl-dev \
    libmariadb-dev libxmlsec1-dev \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Build and install python dependencies
RUN /usr/bin/mariadb_config --cc_version && \
    MARIADB_CONFIG=/usr/bin/mariadb_config pip install --user --require-hashes -r base_requirements.txt --no-cache-dir && \
    pip install --user --require-hashes -r requirements.txt --no-cache-dir && \
    python -m pip check && \
    pip cache purge && \
    rm -rf /root/.cache/pip

FROM backend_dependencies AS builder_stage

ARG NODE_VERSION=24.21.0
ENV INVENTREE_FRONTEND_FROZEN_LOCKFILE=True

COPY src ${INVENTREE_HOME}/src
COPY tasks.py ${INVENTREE_HOME}/tasks.py

# Bake the tokenizer vocabulary into the image (no runtime egress).
RUN mkdir -p "$TIKTOKEN_CACHE_DIR" \
    && python -c "import tiktoken; tiktoken.get_encoding('o200k_base')" \
    && test -n "$(ls -A "$TIKTOKEN_CACHE_DIR")"

# Install frontend build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    nodejs npm \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g n --ignore-scripts
RUN n "${NODE_VERSION}"
RUN npm install -g yarn --ignore-scripts && \
    yarn config set network-timeout 600000 -g
ARG commit_hash=""
ARG NODE_BUILD_MAX_OLD_SPACE_SIZE=6144
RUN cd "${INVENTREE_HOME}" && NODE_OPTIONS="--max-old-space-size=${NODE_BUILD_MAX_OLD_SPACE_SIZE}" INVENTREE_COMMIT_HASH="${commit_hash}" invoke int.frontend-compile --extract && \
    python -c 'import json, sys; from pathlib import Path; expected = sys.argv[1]; data = json.loads(Path("src/backend/InvenTree/web/static/web/build-info.json").read_text()); assert not expected or data == {"commit": expected, "dirty": False, "ui_contract": 1}, "Frontend build identity does not match commit_hash"' "${commit_hash}"

# InvenTree production image:
# - Copies required files from local directory
# - Starts a gunicorn webserver
FROM inventree_base AS production

ARG commit_hash=""
ARG commit_date=""
ARG commit_tag=""

LABEL org.opencontainers.image.revision=${commit_hash} \
      org.opencontainers.image.version=${commit_tag}

ENV INVENTREE_DEBUG=False

# As .git directory is not available in production image, we pass the commit information via ENV
ENV INVENTREE_COMMIT_HASH="${commit_hash}"
ENV INVENTREE_COMMIT_DATE="${commit_date}"

# Copy source code
COPY src/backend/InvenTree ${INVENTREE_BACKEND_DIR}/InvenTree
COPY src/backend/tasks ${INVENTREE_BACKEND_DIR}/tasks
COPY src/backend/requirements.txt ${INVENTREE_BACKEND_DIR}/requirements.txt

# GCP WIF executable credential source (attachment-RAG R3): ACA has no IMDS,
# so external_account JSONs point google-auth at this helper instead.
COPY contrib/container/gcp-entra-token.sh /usr/local/bin/gcp-entra-token
RUN chmod +x /usr/local/bin/gcp-entra-token
# The station estate manifest and its reviewed dictionary. A deployment given
# only the code and the telemetry draws nothing: the mapping between them is
# data, and lives in a database until it is exported. Shipping the packs means
# the bootstrap is `manage.py apply_dictionary_review --review <path>` inside
# the running container, rather than copying a file into it first.
COPY contrib/cosmos/review ${INVENTREE_HOME}/contrib/cosmos/review

# The reviewed alarm limits, for the same reason and one more: a deployment
# without this file has no limits, so `classify()` returns `unknown` for every
# signal and no anomaly can ever be raised. The dashboard would draw correctly
# and annunciate nothing, which is the failure mode hardest to notice.
COPY contrib/cosmos/limits ${INVENTREE_HOME}/contrib/cosmos/limits

# Copy compiled dependencies from prebuild image
ENV PATH=/root/.local/bin:$PATH

COPY --from=builder_stage ${INVENTREE_BACKEND_DIR}/InvenTree/web/static/web ${INVENTREE_BACKEND_DIR}/InvenTree/web/static/web
COPY --from=builder_stage /root/.local /root/.local

# Compile Django backend translations during image build
RUN bash -c "cd '${INVENTREE_HOME}' && invoke int.backend-compilemessages"

# Generate license information for installed python packages
RUN pip-licenses --format=json --with-license-file --no-license-path > "${INVENTREE_BACKEND_DIR}/InvenTree/InvenTree/licenses.txt" \
    && test -s "${INVENTREE_BACKEND_DIR}/InvenTree/InvenTree/licenses.txt"

# Launch the production server
CMD ["sh", "-c", "exec gunicorn -k uvicorn.workers.UvicornWorker -c ./gunicorn.conf.py InvenTree.asgi:application -b 0.0.0.0:8000 --chdir ${INVENTREE_BACKEND_DIR}/InvenTree"]

# The private wheelhouse is supplied in the build context, never committed.
FROM python:3.13-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS palantir_sdk_runtime

COPY contrib/palantir/requirements-sdk-3.13.txt /tmp/requirements-sdk.txt
COPY contrib/palantir/wheelhouse /tmp/wheelhouse
RUN python3.13 -m venv /opt/aimms-palantir-sdk \
    && /opt/aimms-palantir-sdk/bin/python -m pip install \
        --no-index --find-links=/tmp/wheelhouse --require-hashes \
        --only-binary=:all: -r /tmp/requirements-sdk.txt \
    && /opt/aimms-palantir-sdk/bin/python -m pip check

FROM production AS production-palantir

COPY --from=palantir_sdk_runtime /usr/local/bin/python3.13 /usr/local/bin/python3.13
COPY --from=palantir_sdk_runtime /usr/local/lib/libpython3.13.so.1.0 /usr/local/lib/libpython3.13.so.1.0
COPY --from=palantir_sdk_runtime /usr/local/lib/python3.13 /usr/local/lib/python3.13
COPY --from=palantir_sdk_runtime /opt/aimms-palantir-sdk /opt/aimms-palantir-sdk
RUN /opt/aimms-palantir-sdk/bin/python -I -c "import importlib.metadata; from aimms_backend_staging_sdk.ontology.objects import AimmsMachineSensor, aimmsMachine; assert importlib.metadata.version('aimms_backend_staging_sdk') == '0.4.0'; assert AimmsMachineSensor.api_name() == 'AimmsMachineSensor'; assert aimmsMachine.api_name() == 'aimmsMachine'; assert aimmsMachine.primary_key() == 'machineKey'"

FROM builder_stage AS dev

ARG commit_hash=""
ARG commit_tag=""

LABEL org.opencontainers.image.revision=${commit_hash} \
      org.opencontainers.image.version=${commit_tag}

ENV PATH=/root/.local/bin:$PATH

# Vite server (for local frontend development)
EXPOSE 5173

# The development image requires the source code to be mounted to /home/inventree/
# So from here, we don't actually "do" anything, apart from some file management

ENV INVENTREE_DEBUG=True

# Location for python virtual environment
# If the INVENTREE_PY_ENV variable is set, the entrypoint script will use it!
ENV INVENTREE_PY_ENV="${INVENTREE_DATA_DIR}/env"

WORKDIR ${INVENTREE_HOME}

# Entrypoint ensures that we are running in the python virtual environment
ENTRYPOINT ["/bin/bash", "./init.sh"]

# Launch the development server
CMD ["sh", "-c", "exec gunicorn -k uvicorn.workers.UvicornWorker -c ./gunicorn.conf.py InvenTree.asgi:application -b 0.0.0.0:8000 --chdir ${INVENTREE_BACKEND_DIR}/InvenTree --reload"]
