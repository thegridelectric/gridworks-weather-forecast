# syntax=docker/dockerfile:1
#
# The weather service as one image. CI publishes it as
# ghcr.io/thegridelectric/gwwf:<YYYYMMDD>__<short sha> (image.yml); a local
# build takes the same tag with a __dirty suffix (README "The image").
#
# The image holds the gwwf package with its locked dependencies, the
# alembic migrations, the dev records and the service's dev-universe
# identity, and runs `gwwf`. Its command picks the process: `api` (the
# read façade, the default), `rabbit` (fetch and publish; the only writer
# of the service's database) or `create` (mint one record from
# dev-records/). The schema is created with alembic from the same image:
#
#     docker run --env-file weather.env --entrypoint alembic <image> upgrade head
#
# Every setting is a GWWF_ environment variable (template.env lists them);
# no .env is baked in. The service's state is its database, so the image
# has no volume.

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable && rm -rf /root/.cache/uv

FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY alembic/ alembic/
COPY dev-records/ dev-records/
COPY dev-universe/d1.weather-g.node.gt-006.json /weather/g.node.gt.json
RUN groupadd --gid 1000 gwwf \
    && useradd --uid 1000 --gid 1000 --create-home gwwf
USER gwwf
ENV PATH="/app/.venv/bin:$PATH" \
    GWWF_G_NODE_PATH=/weather/g.node.gt.json
ENTRYPOINT ["gwwf"]
CMD ["api"]
