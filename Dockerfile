# The base image is fixed by digest; take the new digest when you update (README, "Updating the pinned versions").
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY app /app
ENV ECHO_VC_DATA=/data HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /app
USER 99:100
EXPOSE 8797
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8797/api/status')"
CMD ["uvicorn", "echo_vc:app", "--host", "0.0.0.0", "--port", "8797", "--no-access-log", "--no-proxy-headers"]
