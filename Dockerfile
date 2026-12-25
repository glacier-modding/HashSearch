FROM ubuntu:24.04 AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake g++ make python3 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY CMakeLists.txt hashsearch.cpp media.h repository_api.h build_database.py dynamic.py repository.py ./
COPY tests/ tests/
RUN cmake -S . -B /build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /build --parallel 2 \
    && ctest --test-dir /build --output-on-failure

FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl libstdc++6 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /build/hashsearch /app/hashsearch
COPY LICENSE /app/licenses/
COPY --from=build /build/licenses/ /app/licenses/
COPY --chmod=755 entrypoint.sh /app/entrypoint.sh
COPY site.db /data/site.db
RUN chmod 0755 /data && chmod 0444 /data/site.db
USER 10001:10001
RUN test -f /data/site.db && test -r /data/site.db && test -s /data/site.db
EXPOSE 8000
HEALTHCHECK --start-period=15s --interval=30s --timeout=5s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/health" || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
