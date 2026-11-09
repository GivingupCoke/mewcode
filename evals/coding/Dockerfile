# Build on an official task image so its repository and test dependencies persist.
ARG TASK_IMAGE
FROM ghcr.io/astral-sh/uv:0.13.1 AS uv
FROM ${TASK_IMAGE}
USER root
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/mewcode-python
COPY mewcode /opt/mewcode-src/mewcode
COPY pyproject.toml uv.lock /opt/mewcode-src/
RUN cd /opt/mewcode-src && uv sync --frozen --no-dev --python 3.12
ENV BASH_ENV=/root/.bashrc
WORKDIR /testbed
