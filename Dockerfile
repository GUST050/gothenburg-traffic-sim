# Gothenburg traffic simulation: the map, the scenario API and SUMO in one image.
#
#   docker build -t gothenburg-traffic-sim .
#   docker run --rm -p 127.0.0.1:8000:8000 gothenburg-traffic-sim
#   → http://localhost:8000
#
# Or `docker compose up --build`. See the Docker section in README.md.
#
# The image does what start-wsl.sh does on first run: install the declared
# environment (SUMO comes from the eclipse-sumo wheel), then build the two local
# intermediates serve.py needs and git does not track — sumo/net.net.xml from
# the committed graph snapshot, and sumo/direction_split.json from the tracked
# training table. Both are deterministic from tracked files and need no network.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# libgomp1: OpenMP runtime for lightgbm. libexpat1/libatomic1 and the X11/GL
# libraries: the eclipse-sumo wheel's binaries link them dynamically — even the
# headless sumo and duarouter, measured with ldd (no display is ever opened).
# procps: `ps`, which the monthly closure search requires for its process-tree
# memory census — without it the search ends INCONCLUSIVE rather than running.
# tini: PID 1 that forwards signals and reaps the SUMO processes the server starts.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libgomp1 libexpat1 libatomic1 \
        libgl1 libx11-6 libxext6 libxrender1 \
        procps tini \
    && rm -rf /var/lib/apt/lists/*

# The server writes sumo/, runs/ and web/data/scenarios/ under the app root.
RUN useradd --create-home --uid 1000 app && install -d -o app -g app /app
WORKDIR /app

# Dependencies first, so editing code does not reinstall the scientific stack.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=app:app . .
USER app

# A Windows checkout is CRLF; give the image the repository's own LF bytes
# before anything is built or hashed from them (see docker/normalize_eol.py).
RUN python docker/normalize_eol.py . \
    && python build_sumo_net.py \
    && python -m dirsplit.predict \
    && test -s sumo/net.net.xml \
    && test -s sumo/network_metadata.json \
    && test -s sumo/direction_split.json

# Inside a container 127.0.0.1 is the container's own loopback, which a
# published port cannot reach, so the image opts in to all interfaces. Keep the
# API local on the host by publishing on its loopback (-p 127.0.0.1:8000:8000):
# the mutating endpoints have no authentication.
ENV TRAFFIC_SIM_BIND_HOST=0.0.0.0
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/ping', timeout=4)"

ENTRYPOINT ["tini", "--"]
CMD ["python", "serve.py", "--no-open", "--port", "8000"]
