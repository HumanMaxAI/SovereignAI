FROM dhi.io/python:3.11-debian13-dev@sha256:a43067f6334d6c2657d840b2c651909a18e3efa771389c7a449251e4ab561773 AS build
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --require-hashes --only-binary=:all: --target /deps -r /tmp/requirements.txt
ADD --checksum=sha256:a146d05d9fe43eea3fcff8fa0ce6c3f07d1422ce3f2cec27f09cff420ce9513b https://raw.githubusercontent.com/aiverify-foundation/moonshot-data/30fac12375476ac1eb9f47e5872ea5d379c1aa4c/connectors/openai-connector.py /deps/openai_connector.py
FROM dhi.io/python:3.11-debian13@sha256:da72250dbd24f48fc28730fb608acf5c6dadf6b74a4fc7ef9c7d2e008d9fabf7
COPY --from=build --chown=65532:65532 /deps /deps
ENV PYTHONPATH=/deps PYTHONDONTWRITEBYTECODE=1 HOME=/tmp HF_HUB_OFFLINE=1
WORKDIR /tmp
USER 65532:65532
ENTRYPOINT ["python3", "/app/runner.py"]
COPY runner.py /app/runner.py
