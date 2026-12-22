FROM python:3.13-slim AS dependencies
WORKDIR /build
COPY pyproject.toml .
# 只根据项目元数据缓存服务依赖，修改代码时无需重装。
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; p=tomllib.load(open('pyproject.toml','rb')); d=p['project']; e=d['optional-dependencies']; print(*p['build-system']['requires'], *d['dependencies'], *e['api'], *e['cli'], sep='\n')" > requirements.txt && \
    python -m pip install -r requirements.txt

FROM dependencies
COPY README.md LICENSE ./
COPY memhub/ memhub/
RUN python -m pip install --no-deps --no-build-isolation --no-cache-dir . && python -m pip check
WORKDIR /data
ENV MEMHUB_HUB_DIR=/data ANONYMIZED_TELEMETRY=False
EXPOSE 8765
ENTRYPOINT ["memhub","serve"]
CMD ["--host","0.0.0.0","--port","8765","--mode","system1"]
