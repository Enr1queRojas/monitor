# Solo se toma el binario del CLI de Docker (estático); el daemon es el del host
FROM docker:27.5.1-cli AS dockercli

FROM python:3.12-slim

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY static/ static/

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin monitor \
 && mkdir -p /data && chown monitor:monitor /data
# Historia persistente (SQLite); el volumen nombrado hereda este dueño la primera vez
VOLUME /data
USER monitor

ENV PYTHONUNBUFFERED=1
EXPOSE 8004

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8004/health', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8004"]
