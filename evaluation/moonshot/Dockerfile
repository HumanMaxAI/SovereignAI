ARG MOONSHOT_BUILD_IMAGE=docker.io/library/python:3.11-slim-trixie@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
ARG MOONSHOT_RUNTIME_IMAGE=docker.io/library/python:3.11-slim-trixie@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
FROM ${MOONSHOT_BUILD_IMAGE} AS build
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --require-hashes --no-deps --only-binary=:all: --target /deps -r /tmp/requirements.txt
ADD --checksum=sha256:a146d05d9fe43eea3fcff8fa0ce6c3f07d1422ce3f2cec27f09cff420ce9513b https://raw.githubusercontent.com/aiverify-foundation/moonshot-data/30fac12375476ac1eb9f47e5872ea5d379c1aa4c/connectors/openai-connector.py /deps/openai_connector.py
RUN PYTHONPATH=/deps python3 -c "import annotated_types, anyio, certifi, distro, h11, httpcore, httpx, idna, jiter, moonshot.src.connectors.connector, moonshot.src.connectors_endpoints.connector_endpoint_arguments, openai, openai_connector, pydantic, pydantic_core, sniffio, tenacity, tqdm, typing_extensions, xxhash"
FROM ${MOONSHOT_RUNTIME_IMAGE}
COPY --from=build --chown=65532:65532 /deps /deps
ENV PYTHONPATH=/deps PYTHONDONTWRITEBYTECODE=1 HOME=/tmp HF_HUB_OFFLINE=1
WORKDIR /tmp
USER 65532:65532
ENTRYPOINT ["python3", "/app/runner.py"]
COPY runner.py /app/runner.py
