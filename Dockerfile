# Echo-VC server image: Python + ffmpeg (checks and converts uploads). The voice models run on the GPU PC, not here.
# The base image is fixed by digest; take the new digest when you update (README, "Updating the pinned versions").
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# Exact versions with checksums: a changed package on the index fails the build
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY app /app
ENV ECHO_VC_DATA=/data HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /app
# Never root. The /data mount must be writable for this user
USER 99:100
EXPOSE 8797
# http.client goes straight to the app (urllib would use a proxy set for the container)
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["python", "-c", "import http.client as h; c=h.HTTPConnection('127.0.0.1', 8797, timeout=8); c.request('GET', '/api/status'); r=c.getresponse(); r.read(); c.close(); raise SystemExit(r.status != 200)"]
# --no-proxy-headers: the app itself decides which proxy to believe (ECHO_VC_TRUSTED_PROXIES)
CMD ["uvicorn", "echo_vc:app", "--host", "0.0.0.0", "--port", "8797", "--no-access-log", "--no-proxy-headers"]
